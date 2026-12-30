"""Client networking core, used by both the CLI client and the GUI.

on_event(kind, data) is called for:
    "connection"   {"state": "connected" | "reconnecting" | "lost", "detail": str}
                   "lost" is final: the server refused to take us back
    "users"        {"users": [{"clientId", "user", "role"}, ...]}
    "text_changed" {"file": str, "ops": [ops] or None}   changes made by others;
                   None = the whole text was replaced, use get_text()
    "edits_dropped" {"file": str, "count": int}          our unconfirmed edits were lost
    "cursor"       {"file": str, "user": str, "pos": int}
    "files"        {"files": [names]}
    "role"         {"user": str, "role": str}            someone's role changed, maybe ours
    "mode"         {"mode": "open" | "restricted"}
    "edit_request" {"user": str}                         we are the owner: grant() or deny()
    "edit_denied"  {}                                    the owner said no to request_edit()
    "chat"         {"user": str, "text": str}
    "error"        {"code": str, "detail": str}

Callbacks run on a background thread. A GUI must pass them on to its own main
thread, and must not block in them.

Threads: every connection has a reader and a writer. A heartbeat thread and a
retransmit thread live as long as the client. After a lost connection a
reconnect thread runs until there is a new one.
"""

import queue
import socket
import threading
import time

from client.client_document import ClientDocument, VersionGap
from common import ot, protocol
from common.logger import Logger
from common.protocol import ProtocolError

CONNECT_TIMEOUT = 5          # seconds, for the TCP connect and then for WELCOME
CLOSE_TIMEOUT = 2            # seconds close() waits for unsent edits
MAX_RETRIES = 3              # retransmissions before the connection counts as dead
MAX_RECONNECT_DELAY = 30     # seconds
FAULTS = ("skip-op", "stop-ping", "kill")

# Messages the server answers with an ACK or NACK, and that we send again
# without one. (HELLO is answered by WELCOME, and after BYE nothing matters.)
FILE_MESSAGES = (protocol.OPEN_FILE, protocol.SYNC_REQ, protocol.INSERT, protocol.DELETE)
RELIABLE = FILE_MESSAGES + (
    protocol.CHAT, protocol.CREATE_FILE, protocol.REQUEST_EDIT, protocol.GRANT,
    protocol.DENY, protocol.REVOKE, protocol.MODE)


class JoinRefused(ConnectionError):
    """The server answered, but doesn't want us. Trying again won't help."""


class _Link:
    """One TCP connection with its outgoing queue and writer thread."""

    def __init__(self, sock):
        self.sock = sock
        self.last_received = time.monotonic()
        self.reason = None                # why it ended
        self.refused = None               # ERROR text received instead of WELCOME
        self.join_done = threading.Event()  # set by WELCOME or by the end of the link
        self._outgoing = queue.Queue()
        self._send_lock = threading.Lock()  # one message on the wire at a time
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()

    def send(self, message):
        self._outgoing.put(protocol.encode(message))

    def _write_loop(self):
        while (data := self._outgoing.get()) is not None:
            try:
                with self._send_lock:
                    self.sock.sendall(data)
            except OSError:
                return                    # the reader notices too and reports it

    def finish(self):
        """Send what is queued, then tell the server that nothing more comes."""
        self._outgoing.put(None)
        self._writer.join(timeout=2)
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def kill(self, reason):
        """End the connection now. The reader thread wakes up and reports it."""
        self.reason = self.reason or reason
        self._outgoing.put(None)
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()                 # on Windows only this wakes a blocked recv()


class _Pending:
    """A message waiting for its ACK."""

    def __init__(self, message):
        self.message = message
        self.first_sent = self.last_sent = time.monotonic()
        self.retries = 0


class CollabClient:
    def __init__(self, host, port, name, on_event=None, logger=None,
                 ack_timeout=3, reconnect_delay=1, debug_faults=False):
        self.host = host
        self.port = port
        self.name = name
        self.client_id = None
        self.token = None                 # lets us get our identity back after a reconnect
        self.role = None
        self.mode = None
        self.owner = None
        self.files = []                   # names of the files on the server
        self.state = "closed"             # "connected", "reconnecting", "lost" or "closed"
        self.rtt_ms = None                # round trip of the last PING, None before the first
        self._on_event = on_event or (lambda kind, data: None)
        self._log = logger or Logger(f"CLIENT {name}")
        self._messages = protocol.MessageFactory("new")  # real prefix comes with WELCOME
        self._ack_timeout = ack_timeout
        self._reconnect_delay = reconnect_delay          # doubles after every failure
        self._heartbeat = 5               # seconds; the server's values come with WELCOME
        self._timeout = 15
        self._server_id = None
        self._link = None                 # the current _Link
        self._closed = threading.Event()

        self._docs = {}                   # file name -> ClientDocument
        self._doc_lock = threading.Lock()  # guards _docs; taken before _lock, never after
        self._users = {}                  # name -> {"clientId", "user", "role"}
        self._pending = {}                # msgId -> _Pending
        self._lock = threading.Lock()     # guards _users and _pending

        self._ping = (None, 0)            # msgId and send time of the last PING
        self._debug_faults = debug_faults
        self._skip_ops = 0                # test hook: ignore this many OPs
        self._pings_stopped = False       # test hook

    # ---- public API ----

    @property
    def connected(self):
        return self.state == "connected"

    def connect(self):
        """Connect and join. Raises ConnectionError if that fails. Later
        interruptions are handled in the background."""
        self._open_link()
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()
        threading.Thread(target=self._retransmit_loop, daemon=True).start()

    def send_chat(self, text):
        self._send(protocol.CHAT, text=text)

    def create_file(self, file):
        """Everybody gets a "files" event. Call open_file() to edit it."""
        self._send(protocol.CREATE_FILE, file=file)

    def request_edit(self):
        """As a viewer, ask the owner for edit rights."""
        self._send(protocol.REQUEST_EDIT)

    def grant(self, user):
        self._send(protocol.GRANT, user=user)

    def deny(self, user):
        self._send(protocol.DENY, user=user)

    def revoke(self, user):
        self._send(protocol.REVOKE, user=user)

    def set_mode(self, mode):
        self._send(protocol.MODE, mode=mode)

    def move_cursor(self, file, pos):
        """Show others where we are. Not repeated if lost, the next one follows soon."""
        if self.connected:
            self._send(protocol.CURSOR, file=file, pos=pos)

    def open_file(self, file):
        """Ask for a file. "text_changed" is reported when its content arrives."""
        with self._doc_lock:
            if file not in self._docs:
                self._docs[file] = ClientDocument(file)
                self._send(protocol.OPEN_FILE, file=file)

    def is_open(self, file):
        with self._doc_lock:
            return file in self._docs and self._docs[file].loaded

    def get_text(self, file):
        with self._doc_lock:
            return self._opened(file).text

    def get_version(self, file):
        """The last server version that our text includes."""
        with self._doc_lock:
            return self._opened(file).server_version

    def attach_view(self, file):
        """For a GUI: get the text, and let insert() and delete() take positions
        as the window shows them, even if newer operations have arrived since.
        Call take_unseen() after every "text_changed" to keep the window current."""
        with self._doc_lock:
            return self._opened(file).attach_view()

    def take_unseen(self, file):
        """Returns (text, ops): show `text` if it isn't None, else apply `ops`."""
        with self._doc_lock:
            return self._opened(file).take_unseen()

    def insert(self, file, pos, text):
        """Insert locally right away and send it, or keep it for later while
        disconnected. Raises ValueError if the edit is not possible, and
        PermissionError for viewers."""
        if not text:
            return
        if not protocol.is_clean_text(text):
            raise ValueError("text contains half of a surrogate pair")
        self._require_editor()
        with self._doc_lock:
            doc = self._opened(file)
            # A big paste goes out in pieces, since one message has a size limit.
            for start in range(0, len(text), protocol.MAX_TEXT):
                piece = text[start:start + protocol.MAX_TEXT]
                doc.edit(ot.Insert(pos + start, piece, self.name))
            self._send_next_edit(doc)

    def delete(self, file, pos, length):
        """Like insert(), for removing `length` characters."""
        self._require_editor()
        with self._doc_lock:
            doc = self._opened(file)
            doc.edit(ot.Delete(pos, length, self.name))
            self._send_next_edit(doc)

    def _require_editor(self):
        """Only so the user gets a quick answer. The server checks for itself."""
        if self.role == "VIEWER":
            raise PermissionError("you are a viewer, ask the owner for edit rights")

    def is_settled(self, file):
        """True when the server has confirmed every local edit of this file."""
        with self._doc_lock:
            return self._opened(file).settled

    def users(self):
        with self._lock:
            return [dict(u) for u in self._users.values()]

    def close(self):
        """Send what is left, say BYE and close. Safe to call twice."""
        if self._closed.is_set():
            return
        self._wait_for_edits()
        self._closed.set()                # stops the background threads
        link, was_connected = self._link, self.connected
        self.state = "closed"
        if link is None:
            return
        if was_connected:
            link.send(self._messages.make(protocol.BYE))
            link.finish()
            # The server closes its side when it has read everything.
            deadline = time.monotonic() + 2
            while link.reason is None and time.monotonic() < deadline:
                time.sleep(0.01)
        link.kill("closed by us")
        self._log.log("CONN", "connection closed")

    def inject_fault(self, kind):
        """Test hook for the demo. Needs debug_faults=True."""
        if not self._debug_faults:
            raise ValueError("faults are off, start with --debug-faults")
        if kind not in FAULTS:
            raise ValueError(f"unknown fault, use one of: {', '.join(FAULTS)}")
        self._log.log("WARN", f"debug fault: {kind}")
        if kind == "skip-op":
            self._skip_ops += 1
        elif kind == "stop-ping":
            self._pings_stopped = True    # until the next reconnect
        elif self._link:
            self._link.kill("debug fault: socket killed")

    def _wait_for_edits(self):
        """Edits go out one at a time, so give the last ones time to be ACKed."""
        deadline = time.monotonic() + CLOSE_TIMEOUT
        while self.connected and time.monotonic() < deadline:
            with self._doc_lock:
                if not any(d.inflight_id or d.buffer for d in self._docs.values()):
                    return
            time.sleep(0.01)

    # ---- connecting and reconnecting ----

    def _open_link(self):
        """One attempt to connect and join. Raises ConnectionError."""
        self._log.log("CONN", f"connecting to {self.host}:{self.port}")
        try:
            sock = socket.create_connection((self.host, self.port), CONNECT_TIMEOUT)
        except (OSError, OverflowError) as exc:
            raise ConnectionError(f"cannot reach {self.host}:{self.port}: {exc}") from None
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # send small messages at once
        local_ip, local_port = sock.getsockname()
        self._log.log("CONN", f"TCP connected from {local_ip}:{local_port}")

        link = _Link(sock)
        threading.Thread(target=self._read_loop, args=(link,), daemon=True).start()
        token = {"token": self.token} if self.token else {}
        link.send(self._messages.make(protocol.HELLO, name=self.name, **token))
        if not link.join_done.wait(CONNECT_TIMEOUT):
            link.kill("no WELCOME from server")
        if self._link is not link:        # WELCOME would have made it the current one
            link.kill("join failed")
            if link.refused:
                raise JoinRefused(link.refused)
            raise ConnectionError(link.reason)

    def _on_welcome(self, link, message):
        reconnected = self.token is not None
        same_server = message["serverId"] == self._server_id
        self.client_id = message["clientId"]
        self.token = message["token"]
        self.role = message["role"]
        self.mode = message["mode"]
        self.owner = message["owner"]
        self.files = message["files"]
        self._server_id = message["serverId"]
        self._heartbeat = message["heartbeat"]
        self._timeout = message["timeout"]
        self._messages.prefix = self.client_id
        for user in message["users"]:
            if user["clientId"] == self.client_id:
                # The server may have trimmed the name. Ours must be identical,
                # because it decides who goes first when two users type at one spot.
                self.name = user["user"]
        self._pings_stopped = False
        with self._doc_lock:
            with self._lock:
                self._users = {u["user"]: u for u in message["users"]}
                waiting = [p.message for p in self._pending.values()]
                self._pending.clear()
            self._link = link
            self.state = "connected"
            self._log.log("INFO", f"{'re' if reconnected else ''}joined as {self.name} "
                                  f"(clientId {self.client_id}, role {self.role}, mode {self.mode}, "
                                  f"{len(message['users'])} user(s) online)")
            for old in waiting:
                if old["type"] not in FILE_MESSAGES and message["resumed"]:
                    self._log.log("RETRY", f"sending {old['msgId']} again after the reconnect")
                    self._transmit(old)
                # Edits are sent again by _on_snapshot, once the file is up to date.
            for doc in self._docs.values():
                # Versions only mean the same thing if the server wasn't restarted.
                since = {"sinceVersion": doc.server_version} if doc.loaded and same_server else {}
                self._send(protocol.OPEN_FILE, file=doc.name, **since)
        link.join_done.set()
        self._emit("connection", state="connected", detail="reconnected" if reconnected else "")
        self._emit("users", users=self.users())
        self._emit("files", files=list(self.files))
        self._emit("mode", mode=self.mode)
        self._emit("role", user=self.name, role=self.role)

    def _on_link_end(self, link):
        """Called by the reader thread as its last action."""
        with self._doc_lock:
            lost = self._link is link and self.connected
            if lost:
                self.state = "reconnecting"
                for doc in self._docs.values():
                    doc.syncing = True    # from now on edits wait in the buffer
        link.join_done.set()              # in case we never got a WELCOME
        if lost:
            self._log.log("WARN", f"connection lost: {link.reason}")
            self._emit("connection", state="reconnecting", detail=link.reason)
            threading.Thread(target=self._reconnect_loop, daemon=True).start()

    def _reconnect_loop(self):
        delay = self._reconnect_delay
        while True:
            self._log.log("RETRY", f"reconnecting in {delay:g} s")
            if self._closed.wait(delay):
                return
            try:
                self._open_link()
            except JoinRefused as exc:
                self.state = "lost"
                self._log.log("ERROR", f"the server refused the reconnect: {exc}")
                self._emit("connection", state="lost", detail=str(exc))
                return
            except ConnectionError as exc:
                self._log.log("WARN", f"reconnect failed: {exc}")
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
                continue
            if self._closed.is_set():     # close() was called while we were connecting
                self.state = "closed"
                self._link.kill("closed by us")
            return

    # ---- background threads ----

    def _heartbeat_loop(self):
        """Send PING regularly, and notice when nothing comes back."""
        while not self._closed.wait(self._heartbeat):
            link = self._link
            if not self.connected or self._pings_stopped:
                continue
            silent = time.monotonic() - link.last_received
            if silent > self._timeout:
                link.kill(f"heartbeat timeout, no PONG for {silent:.0f} s")
                continue
            ping = self._messages.make(protocol.PING)
            self._ping = (ping["msgId"], time.monotonic())
            link.send(ping)

    def _retransmit_loop(self):
        """Send messages again that got no ACK or NACK in time."""
        while not self._closed.wait(min(0.25, self._ack_timeout / 4)):
            if not self.connected:
                continue                  # the reconnect takes care of them
            link, now = self._link, time.monotonic()
            with self._lock:
                overdue = [p for p in self._pending.values()
                           if now - p.last_sent > self._ack_timeout]
                for pending in overdue:
                    pending.retries += 1
                    pending.last_sent = now
            for pending in overdue:
                msg_id = pending.message["msgId"]
                if pending.retries > MAX_RETRIES:
                    link.kill(f"no ACK for {msg_id} after {MAX_RETRIES} retries")
                    break
                self._log.log("RETRY", f"no ACK for {msg_id} in {self._ack_timeout:g} s, "
                                       f"sending it again ({pending.retries}/{MAX_RETRIES})")
                link.send(pending.message)

    # ---- documents (call these with _doc_lock held) ----

    def _opened(self, file):
        doc = self._docs.get(file)
        if doc is None or not doc.loaded:
            raise ValueError(f"{file} is not open yet")
        return doc

    def _send_next_edit(self, doc):
        """Send the next local edit, unless one is still waiting for its ACK."""
        op = doc.next_to_send()
        if op is None:
            return
        if isinstance(op, ot.Insert):
            message = self._send(protocol.INSERT, file=doc.name, baseVersion=doc.server_version,
                                 pos=op.pos, text=op.text)
        else:
            message = self._send(protocol.DELETE, file=doc.name, baseVersion=doc.server_version,
                                 pos=op.pos, length=op.length)
        doc.sent(message)

    def _resync(self, doc, reason, keep_edits):
        """Our copy can't be trusted: ask for a snapshot, ignore the file until then."""
        self._log.log("SYNC", f"{doc.name}: {reason}. Asking for a resync")
        doc.syncing = True
        since = {"sinceVersion": doc.server_version} if keep_edits else {}
        self._send(protocol.SYNC_REQ, file=doc.name, **since)

    # ---- sending ----

    def _send(self, msg_type, **fields):
        """Build and queue a message. Returns it."""
        message = self._messages.make(msg_type, **fields)
        self._transmit(message)
        return message

    def _transmit(self, message):
        if message["type"] in RELIABLE:
            with self._lock:
                self._pending[message["msgId"]] = _Pending(message)
        if self._link:
            self._link.send(message)

    # ---- receiving ----

    def _read_loop(self, link):
        frames = protocol.FrameReader(protocol.MAX_SERVER_LINE)
        reason = "server closed the connection"
        try:
            while data := link.sock.recv(65536):
                link.last_received = time.monotonic()
                frames.feed(data)
                while (line := frames.next_line()) is not None:
                    self._handle(link, protocol.decode(line))
        except OSError as exc:
            reason = exc.strerror or str(exc)
        except (ProtocolError, KeyError, TypeError, ValueError) as exc:
            reason = f"bad data from server ({exc!r})"
        link.kill(reason)
        self._on_link_end(link)

    def _handle(self, link, message):
        msg_type = message.get("type")
        if msg_type == protocol.WELCOME:
            self._on_welcome(link, message)
        elif msg_type == protocol.OP:
            self._on_op(message)
        elif msg_type == protocol.ACK:
            self._on_ack(message)
        elif msg_type == protocol.NACK:
            self._on_nack(message)
        elif msg_type == protocol.SNAPSHOT:
            self._on_snapshot(message)
        elif msg_type == protocol.PONG:
            ping_id, sent_at = self._ping
            if message["ackOf"] == ping_id:
                self.rtt_ms = (time.monotonic() - sent_at) * 1000
                self._log.log("HB", f"PONG (rtt {self.rtt_ms:.0f} ms)")
        elif msg_type == protocol.CURSOR:
            self._emit("cursor", file=message["file"], user=message["user"], pos=message["pos"])
        elif msg_type == protocol.ROLE:
            self._on_role(message["user"], message["role"])
        elif msg_type == protocol.MODE:
            self.mode = message["mode"]
            self._log.log("PERM", f"mode is now {self.mode}")
            self._emit("mode", mode=self.mode)
        elif msg_type == protocol.EDIT_REQUEST:
            self._log.log("PERM", f"{message['user']} asks for edit rights")
            self._emit("edit_request", user=message["user"])
        elif msg_type == protocol.EDIT_DENIED:
            self._log.log("PERM", "the owner denied our request for edit rights")
            self._emit("edit_denied")
        elif msg_type == protocol.FILE_CREATED:
            self.files = sorted(self.files + [message["file"]])
            self._log.log("INFO", f"{message['user']} created {message['file']}")
            self._emit("files", files=list(self.files))
        elif msg_type == protocol.CHAT:
            self._log.log("INFO", f"CHAT from {message['user']}: {message['text']!r:.80}")
            self._emit("chat", user=message["user"], text=message["text"])
        elif msg_type == protocol.USER_JOINED:
            user = {"clientId": message["clientId"], "user": message["user"],
                    "role": message["role"]}
            with self._lock:
                self._users[user["user"]] = user
            self._log.log("INFO", f"{user['user']} joined ({user['role']})")
            self._emit("users", users=self.users())
        elif msg_type == protocol.USER_LEFT:
            with self._lock:
                self._users.pop(message["user"], None)
            self._log.log("INFO", f"{message['user']} left")
            self._emit("users", users=self.users())
        elif msg_type == protocol.ERROR:
            text = f"{message['code']}: {message['detail']}"
            self._log.log("ERROR", f"server says {text}")
            if link is self._link:
                self._emit("error", code=message["code"], detail=message["detail"])
            else:
                link.refused = text       # an answer to HELLO, _open_link() raises it
        else:
            self._log.log("WARN", f"ignoring unknown message type {msg_type!r}")

    def _on_role(self, name, role):
        with self._lock:
            if name in self._users:
                self._users[name]["role"] = role
        if name == self.name:
            self.role = role
        if role == "OWNER":
            self.owner = name
        self._log.log("PERM", f"{'you are' if name == self.name else name + ' is'} now {role}")
        self._emit("role", user=name, role=role)
        self._emit("users", users=self.users())

    def _on_op(self, message):
        if self._skip_ops:
            self._skip_ops -= 1
            self._log.log("WARN", f"debug fault: ignoring {message['file']} v{message['version']}")
            return
        with self._doc_lock:
            doc = self._docs.get(message["file"])
            if doc is None or doc.syncing:
                return                    # the snapshot on its way includes this edit
            op = ot.from_dict(message["op"])
            try:
                ops = doc.remote_op(message["version"], op)
            except VersionGap as gap:
                self._resync(doc, f"missed an operation ({gap})", keep_edits=True)
                return
        self._log.log("OP", f"{doc.name} v{message['version']} {op!r} by {op.user}")
        self._emit("text_changed", file=doc.name, ops=[part.to_dict() for part in ops])

    def _on_ack(self, message):
        msg_id = message["ackOf"]
        with self._lock:
            pending = self._pending.pop(msg_id, None)
        if pending is None:
            return                        # a second ACK for a message we sent twice
        rtt = f"(rtt {(time.monotonic() - pending.first_sent) * 1000:.0f} ms)"
        if "version" not in message:      # not an edit
            self._log.log("ACK", f"msg {msg_id} accepted {rtt}")
            return
        self._log.log("ACK", f"msg {msg_id} -> v{message['version']} {rtt}")
        with self._doc_lock:
            doc = self._docs.get(message["file"])
            if doc is None or doc.syncing or doc.inflight_id != msg_id:
                return                    # if syncing, the snapshot tells us the same
            try:
                doc.acked(message["version"], len(message["ops"]))
            except VersionGap as gap:
                self._resync(doc, f"missed an operation ({gap})", keep_edits=True)
                return
            self._send_next_edit(doc)

    def _on_nack(self, message):
        msg_id = message["ackOf"]
        with self._lock:
            pending = self._pending.pop(msg_id, None)
        self._log.log("WARN", f"msg {msg_id} refused: {message['reason']}: {message['detail']}")
        with self._doc_lock:
            if pending and pending.message["type"] == protocol.OPEN_FILE:
                self._docs.pop(pending.message["file"], None)
            for doc in self._docs.values():
                if doc.inflight_id == msg_id and not doc.syncing:
                    # We already show an edit that the server refused. Later edits
                    # were made on top of it, so start again from the server's copy.
                    self._resync(doc, "an edit was refused", keep_edits=False)
        self._emit("error", code=message["reason"], detail=message["detail"])

    def _on_snapshot(self, message):
        """The server's copy, plus the operations we missed if it still has them."""
        version, content = message["version"], message["content"]
        ops, dropped = None, 0
        with self._doc_lock:
            doc = self._docs.get(message["file"])
            if doc is None or not doc.syncing:
                return
            if message["missed"] is not None:
                missed = [ot.from_dict(op) for op in message["missed"]]
                try:
                    ops = [part.to_dict() for part in doc.catch_up(missed)]
                    if doc.server_version != version or (doc.settled and doc.text != content):
                        raise ValueError("the result differs from the server's copy")
                except (VersionGap, ValueError) as exc:
                    self._log.log("ERROR", f"{doc.name}: could not catch up: {exc}")
                    ops = None
            if ops is None:
                dropped = doc.load_snapshot(version, content)
            pending_edits = len(doc.buffer) + (doc.inflight_id is not None)
            if doc.inflight_id is not None:
                # Not among the missed ops, so maybe the server never got it. Same
                # msgId: if it did, it repeats its answer and applies nothing twice.
                self._log.log("RETRY", f"sending unconfirmed edit {doc.inflight_id} again")
                self._transmit(doc.inflight_message)
            else:
                self._send_next_edit(doc)
        if dropped:
            self._log.log("WARN", f"{doc.name}: {dropped} unconfirmed local edit(s) dropped, "
                                  "replaced by the server's copy")
            self._emit("edits_dropped", file=doc.name, count=dropped)
        how = f"loaded ({len(content)} characters)" if ops is None else \
            f"caught up, {len(message['missed'])} missed op(s), {pending_edits} own edit(s) to send"
        self._log.log("SYNC", f"{doc.name} at v{version}: {how}")
        self._emit("text_changed", file=doc.name, ops=ops)

    def _emit(self, kind, **data):
        try:
            self._on_event(kind, data)
        except Exception as exc:          # a GUI bug must not kill the reader thread
            self._log.log("ERROR", f"on_event({kind}) failed: {exc!r}")
