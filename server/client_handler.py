"""One ClientHandler per connection: a reader thread and a writer thread.

reader (this thread): recv -> frames -> validate -> act on the session
writer:               takes bytes from the outgoing queue -> sendall

Other threads never touch the socket. They call send(), which only puts the
message on the queue, so one slow client cannot block a broadcast to the rest.
"""

import queue
import socket
import threading
import time

from common import protocol
from common.protocol import ProtocolError

HELLO_TIMEOUT = 10           # seconds a new connection has to say HELLO
SEND_QUEUE_MAX = 1000        # messages waiting for one client before we drop it


class ClientHandler(threading.Thread):
    def __init__(self, sock, address, session, logger, on_exit):
        super().__init__(daemon=True, name=f"client-{address[0]}:{address[1]}")
        self.address = f"{address[0]}:{address[1]}"
        self.user = None                  # set after a successful HELLO
        self._sock = sock
        self._session = session
        self._log = logger
        self._on_exit = on_exit
        self.last_seen = time.monotonic()  # when the client last sent anything
        self._said_bye = False
        self._reason = None               # why the connection ended, for the log
        self._outgoing = queue.Queue(maxsize=SEND_QUEUE_MAX)
        self._send_lock = threading.Lock()  # one message on the wire at a time
        self._writer = threading.Thread(target=self._write_loop, daemon=True,
                                        name=f"{self.name}-writer")

    # ---- called from any thread ----

    def send(self, message):
        """Queue a message for this client. Never blocks."""
        try:
            self._outgoing.put_nowait(protocol.encode(message))
        except queue.Full:
            self.abort("too slow, send queue is full")

    def abort(self, reason):
        """End the connection. The reader thread wakes up and cleans up."""
        self._reason = self._reason or reason
        try:
            self._sock.shutdown(socket.SHUT_RDWR)   # wakes recv() on Linux/macOS
        except OSError:
            pass                          # already closed
        # On Windows, shutdown() does not wake recv() while the writer is stuck
        # in sendall() to a client that stopped reading. close() wakes both.
        self._sock.close()

    # ---- reader thread ----

    def run(self):
        self._writer.start()
        try:
            self._sock.settimeout(HELLO_TIMEOUT)
            self._read_loop()
        except socket.timeout:
            self._reason = self._reason or f"no HELLO within {HELLO_TIMEOUT} s"
            self._send_error("HELLO_TIMEOUT", self._reason)
        except OSError as exc:            # connection reset, Wi-Fi gone...
            self._reason = self._reason or f"connection lost ({exc.strerror or exc})"
        except Exception as exc:          # a bug here must not hurt other clients
            self._reason = f"internal error {exc!r}"
            self._log.log("ERROR", f"handler for {self.address} failed: {exc!r}")
        finally:
            self._cleanup()

    def _read_loop(self):
        frames = protocol.FrameReader()
        while True:
            data = self._sock.recv(65536)
            if not data:
                self._reason = self._reason or "closed by client"
                return
            self.last_seen = time.monotonic()
            frames.feed(data)
            try:
                while (line := frames.next_line()) is not None:
                    if not self._handle_line(line):
                        return
            except ProtocolError as exc:  # BAD_FRAME: we can't find the next message
                self._reason = str(exc)
                self._send_error(exc.code, exc.detail)
                return

    def _handle_line(self, line):
        """Process one message. Returns False when the connection should end."""
        try:
            message = protocol.decode(line)
            protocol.validate_client_message(message)
        except ProtocolError as exc:
            self._reject(exc)
            return True                   # framing is intact, so keep the client

        if self.user is None:
            return self._handle_hello(message)
        if message["type"] == protocol.BYE:
            self._reason = "said BYE"
            self._said_bye = True
            return False
        if message["type"] == protocol.PING:
            self._log.log("HB", f"PING from {self._who()}")
            self.send(self._session.messages.make(protocol.PONG, ackOf=message["msgId"]))
            return True
        if message["type"] == protocol.CURSOR:
            self._session.cursor(self.user, message)
            return True
        return self._process_once(message)

    def _process_once(self, message):
        """Act on a message, unless it is a retransmission of an earlier one."""
        user, msg_id = self.user, message["msgId"]
        with user.lock:
            if user.handler is not self:  # the user has reconnected and sends it there again
                self._reason = "replaced by a new connection"
                return False
            reply = user.reply_to(msg_id)
            if reply is not None:
                self._log.log("RETRY", f"duplicate {msg_id} from {user.name} ignored, "
                                       f"sending the same {reply['type']} again")
                self.send(reply)
                return True
            try:
                self._dispatch(message)
            except ProtocolError as exc:  # the session refused it
                exc.msg_id = msg_id
                user.remember_reply(msg_id, self._reject(exc))
        return True

    def _dispatch(self, message):
        msg_type, msg_id = message["type"], message["msgId"]
        if msg_type in (protocol.INSERT, protocol.DELETE):
            self._session.edit(self.user, message)
        elif msg_type == protocol.OPEN_FILE:
            self._session.open_file(self.user, message)
        elif msg_type == protocol.SYNC_REQ:
            self._session.sync(self.user, message)
        elif msg_type == protocol.CHAT:
            self._session.chat(self.user, msg_id, message["text"])
        elif msg_type == protocol.CREATE_FILE:
            self._session.create_file(self.user, message)
        elif msg_type == protocol.REQUEST_EDIT:
            self._session.request_edit(self.user, msg_id)
        elif msg_type == protocol.GRANT:
            self._session.grant(self.user, msg_id, message["user"])
        elif msg_type == protocol.DENY:
            self._session.deny(self.user, msg_id, message["user"])
        elif msg_type == protocol.REVOKE:
            self._session.revoke(self.user, msg_id, message["user"])
        elif msg_type == protocol.MODE:
            self._session.set_mode(self.user, msg_id, message["mode"])
        elif msg_type == protocol.HELLO:
            raise ProtocolError("ALREADY_JOINED", "HELLO was already accepted")

    def _handle_hello(self, message):
        try:
            if message["type"] != protocol.HELLO:
                raise ProtocolError("NOT_JOINED", "the first message must be HELLO")
            self.user = self._session.join(message["name"], self, message.get("token"))
        except ProtocolError as exc:
            self._reason = f"join refused, {exc}"
            self._send_error(exc.code, exc.detail)
            return False
        self._sock.settimeout(None)       # joined: wait for messages without limit
        return True

    # ---- replies ----

    def _reject(self, exc):
        """NACK the message if we know its id, otherwise send a general ERROR.
        Returns the NACK."""
        if exc.msg_id is None or self.user is None:
            self._send_error(exc.code, exc.detail)
            return None
        self._log.log("WARN", f"NACK {exc.msg_id} to {self._who()}: {exc}")
        nack = self._session.messages.make(
            protocol.NACK, ackOf=exc.msg_id, reason=exc.code, detail=exc.detail)
        self.send(nack)
        return nack

    def _send_error(self, code, detail):
        self._log.log("WARN", f"ERROR to {self._who()}: {code}: {detail}")
        self.send(self._session.messages.make(protocol.ERROR, code=code, detail=detail))

    def _who(self):
        return f"{self.user.name} ({self.address})" if self.user else self.address

    # ---- writer thread ----

    def _write_loop(self):
        while (data := self._outgoing.get()) is not None:
            try:
                with self._send_lock:
                    self._sock.sendall(data)
            except OSError as exc:
                self.abort(f"send failed ({exc.strerror or exc})")
                return

    # ---- end of connection ----

    def _cleanup(self):
        if self.user:
            self._session.leave(self.user, self, self._reason, self._said_bye)
        else:
            self._log.log("CONN", f"{self.address} disconnected before joining: {self._reason}")
        try:
            self._outgoing.put_nowait(None)   # writer sends what is queued, then stops
            self._writer.join(timeout=2)
            # Say "no more data" and read until the client closes too. Closing
            # with unread input would reset the connection, and the client
            # could lose our last ERROR message.
            self._sock.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 1
            self._sock.settimeout(1)
            while time.monotonic() < deadline and self._sock.recv(65536):
                pass
        except (OSError, queue.Full):
            pass
        self._sock.close()
        self._on_exit(self)
