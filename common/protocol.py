"""Application-level protocol: message types, encoding, framing, validation.

Framing: one message = one line of UTF-8 JSON ending in "\n".
TCP is a byte stream, so one recv() may return half a message or several
messages. FrameReader buffers the bytes and hands back complete lines only.
json.dumps escapes newlines inside strings, so a raw "\n" byte always means
"end of message".
"""

import json
import threading
import time

MAX_LINE = 1024 * 1024       # longest allowed message, in bytes (1 MB)
MAX_TEXT = 64 * 1024         # longest allowed text field, in characters
MAX_NAME = 32
MAX_FILE_NAME = 64
MAX_DOCUMENT = 500_000       # longest file, in characters
MAX_MISSED_TEXT = 200_000    # most text in the missed operations of a SNAPSHOT
# A SNAPSHOT holds a whole file, and JSON can need 12 bytes for one character
# (an emoji), so clients accept longer lines from the server than it accepts.
# The extra 2 MB is for the fields around the missed operations.
MAX_SERVER_LINE = 12 * (MAX_DOCUMENT + MAX_MISSED_TEXT) + 2 * 1024 * 1024

# Message types used so far. Later phases add theirs here.
HELLO = "HELLO"              # client -> server
CHAT = "CHAT"                # both ways: the simple broadcast message
BYE = "BYE"                  # client -> server
OPEN_FILE = "OPEN_FILE"
SYNC_REQ = "SYNC_REQ"
INSERT = "INSERT"
DELETE = "DELETE"
PING = "PING"
CREATE_FILE = "CREATE_FILE"
REQUEST_EDIT = "REQUEST_EDIT"
GRANT = "GRANT"              # GRANT, DENY and REVOKE: owner only
DENY = "DENY"
REVOKE = "REVOKE"
MODE = "MODE"                # both ways: the owner sets it, the server announces it
CURSOR = "CURSOR"            # both ways
WELCOME = "WELCOME"          # server -> client
SNAPSHOT = "SNAPSHOT"
OP = "OP"
ACK = "ACK"
NACK = "NACK"
PONG = "PONG"
FILE_CREATED = "FILE_CREATED"
ROLE = "ROLE"
EDIT_REQUEST = "EDIT_REQUEST"  # to the owner only
EDIT_DENIED = "EDIT_DENIED"  # to the viewer who asked
USER_JOINED = "USER_JOINED"
USER_LEFT = "USER_LEFT"
ERROR = "ERROR"

# What a client may send: type -> {required field: python type}
CLIENT_MESSAGES = {
    HELLO: {"name": str},
    CHAT: {"text": str},
    BYE: {},
    PING: {},
    CREATE_FILE: {"file": str},
    REQUEST_EDIT: {},
    GRANT: {"user": str},
    DENY: {"user": str},
    REVOKE: {"user": str},
    MODE: {"mode": str},
    CURSOR: {"file": str, "pos": int},
    OPEN_FILE: {"file": str},
    SYNC_REQ: {"file": str},
    INSERT: {"file": str, "baseVersion": int, "pos": int, "text": str},
    DELETE: {"file": str, "baseVersion": int, "pos": int, "length": int},
}

# Fields that may be left out, but must have the right type if present
OPTIONAL_FIELDS = {
    HELLO: {"token": str},              # present = reconnect attempt
    OPEN_FILE: {"sinceVersion": int},   # "I have this version, tell me what I missed"
    SYNC_REQ: {"sinceVersion": int},
}


class ProtocolError(Exception):
    """A message we refuse. `code` is sent back to the peer.

    `msg_id` is set when the bad message had a usable msgId, so the reply can
    be a NACK for that message instead of a general ERROR.
    """

    def __init__(self, code, detail, msg_id=None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.msg_id = msg_id


class MessageFactory:
    """Builds messages with a unique msgId (<prefix>-<counter>) and timestamp."""

    def __init__(self, prefix):
        self.prefix = prefix
        self._counter = 0
        self._lock = threading.Lock()

    def make(self, msg_type, **fields):
        with self._lock:
            self._counter += 1
            msg_id = f"{self.prefix}-{self._counter}"
        return {"type": msg_type, "msgId": msg_id, "ts": time.time(), **fields}


def encode(message):
    """dict -> bytes ready to send."""
    return json.dumps(message).encode("utf-8") + b"\n"


def decode(line):
    """One line of bytes -> dict. Raises ProtocolError if it isn't a JSON object."""
    try:
        message = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError) as exc:   # bad UTF-8 and bad JSON are ValueErrors
        raise ProtocolError("BAD_JSON", str(exc)) from None
    if not isinstance(message, dict):
        raise ProtocolError("BAD_JSON", "message must be a JSON object")
    return message


def validate_client_message(message):
    """Check a client's message before the server acts on it."""
    msg_id = message.get("msgId")
    if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 64:
        raise ProtocolError("BAD_FIELD", "msgId must be a string of 1-64 characters")

    msg_type = message.get("type")
    if not isinstance(msg_type, str) or msg_type not in CLIENT_MESSAGES:
        raise ProtocolError("UNKNOWN_TYPE", f"unknown message type {msg_type!r:.50}", msg_id)

    ts = message.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        raise ProtocolError("BAD_FIELD", "ts must be a number", msg_id)

    fields = dict(CLIENT_MESSAGES[msg_type])
    for field, field_type in OPTIONAL_FIELDS.get(msg_type, {}).items():
        if field in message:
            fields[field] = field_type
    for field, field_type in fields.items():
        value = message.get(field)
        if not isinstance(value, field_type) or isinstance(value, bool):  # True is an int in Python
            raise ProtocolError(
                "BAD_FIELD", f"{msg_type} needs {field} ({field_type.__name__})", msg_id)

    text = message.get("text", "")
    if len(text) > MAX_TEXT:
        raise ProtocolError("TOO_LARGE", f"text is over {MAX_TEXT} characters", msg_id)
    if not is_clean_text(text):
        raise ProtocolError("BAD_FIELD", "text contains half of a surrogate pair", msg_id)


def is_clean_text(text):
    """False if the text has half an emoji (a lone surrogate). JSON would join
    two halves into one character, and positions would stop matching."""
    return not any("\ud800" <= char <= "\udfff" for char in text)


def clean_name(name):
    """Return a usable user name, or raise. Control characters are refused
    because they could forge or break log lines."""
    name = name.strip()
    if not 0 < len(name) <= MAX_NAME or not name.isprintable():
        raise ProtocolError("BAD_NAME", f"name must be 1-{MAX_NAME} printable characters")
    return name


def check_file_name(name):
    """Raise unless this is a plain file name. No folders: a client may save the
    file to disk, and a name like "../../x" must not decide where."""
    if (not 0 < len(name) <= MAX_FILE_NAME or not name.isprintable() or name != name.strip()
            or name.startswith(".") or any(char in '\\/:*?"<>|' for char in name)):
        raise ProtocolError("BAD_NAME", f"file name must be 1-{MAX_FILE_NAME} printable characters, "
                                        "without folders or special characters")


class FrameReader:
    """Turns a stream of recv() chunks into complete lines.

        frames.feed(sock.recv(65536))
        while (line := frames.next_line()) is not None:
            ...
    """

    def __init__(self, max_line=MAX_LINE):
        self._buffer = bytearray()
        self._max_line = max_line

    def feed(self, data):
        self._buffer += data

    def next_line(self):
        """The next complete line without its "\\n", or None if there isn't one yet."""
        end = self._buffer.find(b"\n")
        length = end if end != -1 else len(self._buffer)
        if length > self._max_line:
            raise ProtocolError("BAD_FRAME", f"line is over {self._max_line} bytes")
        if end == -1:
            return None
        line = bytes(self._buffer[:end])
        del self._buffer[:end + 1]
        return line
