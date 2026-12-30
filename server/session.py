"""Shared state of the editing session: users, roles, mode and documents.

A user whose connection drops stays in the users table for a grace period
(60 s) with name and role, marked as away. HELLO with their token brings them
back. Only BYE or the end of the grace period removes them.

Roles: the OWNER decides who may edit. EDITORs can edit, VIEWERs can only read
and ask for permission. The server checks the role on every message, whatever
the client claims.

Locks: the session lock guards users, roles, mode and the documents dict. Each
Document has its own lock for its text and history. If both are needed, take
the session lock first, otherwise two threads could wait for each other forever.
A user's own lock (held while one of their messages is processed) comes before both.

Sending while holding a lock is safe because handler.send() only puts bytes on
that client's queue and never waits for the network. It also means every client
gets broadcasts in the same order.
"""

import threading
import time
import uuid

from common import ot, protocol
from common.protocol import ProtocolError
from server.document import Document

OWNER = "OWNER"
EDITOR = "EDITOR"
VIEWER = "VIEWER"

FIRST_FILE = "main.py"       # exists from the start, so there is something to open
MAX_FILES = 100
REPLIES_KEPT = 1000          # per user, for recognising retransmitted messages


class User:
    def __init__(self, client_id, name, role, handler):
        self.client_id = client_id
        self.name = name
        self.role = role
        self.handler = handler            # the ClientHandler that talks to this user
        self.token = uuid.uuid4().hex     # secret that proves who is reconnecting
        self.joined_at = time.time()
        self.wants_edit = False           # asked for edit rights, not answered yet
        self.away_until = None            # set while disconnected: when we give up on them
        # Held while a message is processed. After a reconnect the old and the
        # new connection could otherwise handle the same message at once.
        self.lock = threading.Lock()
        self._replies = {}                # msgId -> the ACK or NACK we sent

    def reply_to(self, msg_id):
        """The reply already given to this message, or None if it is new."""
        return self._replies.get(msg_id)

    def remember_reply(self, msg_id, reply):
        self._replies[msg_id] = reply
        if len(self._replies) > REPLIES_KEPT:
            del self._replies[next(iter(self._replies))]   # the oldest, dicts keep their order

    @property
    def can_edit(self):
        return self.role in (OWNER, EDITOR)

    def public(self):
        """What other users may know. Never includes the token."""
        return {"clientId": self.client_id, "user": self.name, "role": self.role}


class Session:
    def __init__(self, mode, logger, heartbeat=5, timeout=15, grace=60, debug_drop_acks=0,
                 owner_name=None):
        self.mode = mode                  # "open" or "restricted"
        self.heartbeat = heartbeat        # sent to clients, so everyone uses the same values
        self.timeout = timeout
        self.owner_id = None
        # With --owner NAME nobody else becomes owner until that user has joined.
        self._awaited_owner = owner_name.strip().lower() if owner_name else None
        self.users = {}                   # clientId -> User, including those who are away
        self.documents = {FIRST_FILE: Document(FIRST_FILE)}   # file name -> Document
        self.messages = protocol.MessageFactory("s")
        self.server_id = uuid.uuid4().hex  # lets clients notice that the server was restarted
        self._grace = grace
        self._log = logger
        self._next_client = 1
        self._lock = threading.Lock()
        self._debug_drop_acks = debug_drop_acks   # test hook: lose the ACK of every Nth edit
        self._edit_acks = 0

    # ---- joining and leaving ----

    def join(self, name, handler, token=None):
        """Add a user, or bring one back, send WELCOME and tell everyone else."""
        name = protocol.clean_name(name)
        with self._lock:
            for user in self.users.values():
                if token and user.token == token:
                    self._resume(user, handler)
                    return user

            # Names identify users in the protocol (GRANT, OP...), so they must be unique.
            for other in self.users.values():
                if other.name.lower() == name.lower():
                    why = "is reserved for a user who may reconnect" if other.away_until \
                        else "is already in use"
                    raise ProtocolError("NAME_TAKEN", f"the name {name} {why}")

            client_id = f"c{self._next_client}"
            self._next_client += 1
            if self.owner_id is None and self._awaited_owner in (None, name.lower()):
                role = OWNER
                self.owner_id = client_id
                self._awaited_owner = None
            else:
                role = EDITOR if self.mode == "open" else VIEWER
            user = User(client_id, name, role, handler)
            self.users[client_id] = user

            self._log.log("INFO", f"{name} connected from {handler.address} "
                                  f"(clientId {client_id}, role {role})")
            self._welcome(user, handler, resumed=False)
            self._announce(user)
            if role == OWNER:
                self._forward_requests()
            return user

    def _resume(self, user, handler):
        """Continue with a new connection. Call with the session lock held."""
        was_away = user.away_until is not None
        old_handler = user.handler
        user.away_until = None
        self._unsubscribe(user)           # the client opens its files again
        self._log.log("CONN", f"{user.name} reconnected from {handler.address} "
                              f"(clientId {user.client_id}, role {user.role} restored)")
        self._welcome(user, handler, resumed=True)
        user.handler = handler
        if was_away:
            self._announce(user)
        else:                             # the client noticed the broken connection before we did
            old_handler.abort("replaced by a new connection")
        if self.owner_id is None and self._awaited_owner is None:
            self._hand_over()             # everybody was away when the owner was removed
        elif user.role == OWNER:
            self._forward_requests()      # those made while the owner was away

    def _welcome(self, user, handler, resumed):
        # Queued before anyone can send to this handler, so it is always the
        # first thing the client receives.
        owner = self.users.get(self.owner_id)
        handler.send(self.messages.make(
            protocol.WELCOME,
            clientId=user.client_id, token=user.token, role=user.role, mode=self.mode,
            owner=owner.name if owner else None,
            users=[u.public() for u in self._connected()],
            files=sorted(self.documents),
            serverId=self.server_id, resumed=resumed,
            heartbeat=self.heartbeat, timeout=self.timeout))

    def _announce(self, user):
        self._broadcast(protocol.USER_JOINED, exclude=user.client_id,
                        clientId=user.client_id, user=user.name, role=user.role)

    def leave(self, user, handler, reason, said_bye):
        """The connection `handler` has ended."""
        with self._lock:
            if user.handler is not handler or user.client_id not in self.users:
                self._log.log("CONN", f"old connection {handler.address} of {user.name} "
                                      f"closed: {reason}")
                return
            self._unsubscribe(user)
            if said_bye:
                del self.users[user.client_id]
                kept = ""
            else:
                user.away_until = time.monotonic() + self._grace
                kept = f", name and role kept for {self._grace:g} s"
            self._log.log("CONN", f"{user.name} ({user.client_id}, {handler.address}) "
                                  f"disconnected: {reason}. {len(self._connected())} user(s) "
                                  f"left{kept}")
            self._broadcast(protocol.USER_LEFT, user=user.name, role=user.role)
            if said_bye and user.role == OWNER:
                self._hand_over()

    def forget_expired(self):
        """Remove users who did not come back in time. Called every second."""
        now = time.monotonic()
        with self._lock:
            for user in list(self.users.values()):
                if user.away_until is not None and now > user.away_until:
                    del self.users[user.client_id]
                    self._log.log("CONN", f"{user.name} ({user.client_id}) did not reconnect "
                                          f"within {self._grace:g} s, removed")
                    if user.role == OWNER:
                        self._hand_over()

    def _unsubscribe(self, user):
        for document in self.documents.values():
            with document.lock:
                document.subscribers.pop(user.client_id, None)

    def _connected(self):
        return [u for u in self.users.values() if u.away_until is None]

    # ---- roles and mode ----

    def request_edit(self, user, msg_id):
        with self._lock:
            if user.can_edit:
                raise ProtocolError("ALREADY_EDITOR", "you can edit already")
            self._ack(user, msg_id)
            user.wants_edit = True
            self._log.log("PERM", f"{user.name} asks for edit rights")
            self._forward_requests(user)

    def grant(self, user, msg_id, target_name):
        with self._lock:
            target = self._target(user, target_name)
            self._ack(user, msg_id)
            if target.role == VIEWER:
                self._set_role(target, EDITOR, f"granted by {user.name}")

    def deny(self, user, msg_id, target_name):
        with self._lock:
            target = self._target(user, target_name)
            if not target.wants_edit:
                raise ProtocolError("NO_REQUEST", f"{target.name} has not asked for edit rights")
            self._ack(user, msg_id)
            target.wants_edit = False
            self._log.log("PERM", f"{user.name} denied the request of {target.name}")
            if target.away_until is None:
                target.handler.send(self.messages.make(protocol.EDIT_DENIED))

    def revoke(self, user, msg_id, target_name):
        with self._lock:
            target = self._target(user, target_name)
            if target.role == OWNER:
                raise ProtocolError("NOT_ALLOWED", "the owner's rights can't be revoked")
            self._ack(user, msg_id)
            if target.role == EDITOR:
                self._set_role(target, VIEWER, f"revoked by {user.name}")

    def set_mode(self, user, msg_id, mode):
        """Decides the role of users who join later. Nobody's role changes now."""
        with self._lock:
            self._require_owner(user)
            if mode not in ("open", "restricted"):
                raise ProtocolError("BAD_FIELD", "mode must be open or restricted")
            self._ack(user, msg_id)
            self.mode = mode
            self._log.log("PERM", f"mode set to {mode} by {user.name}")
            self._broadcast(protocol.MODE, mode=mode)

    def _require_owner(self, user):
        if user.role != OWNER:
            raise ProtocolError("NOT_ALLOWED", "only the owner can do that")

    def _target(self, user, name):
        """The user an owner's command is about."""
        self._require_owner(user)
        for other in self.users.values():
            if other.name.lower() == name.strip().lower():
                return other
        raise ProtocolError("UNKNOWN_USER", f"there is no user {name!r:.50}")

    def _set_role(self, user, role, why):
        user.role = role
        user.wants_edit = False
        self._log.log("PERM", f"{user.name} is now {role} ({why})")
        self._broadcast(protocol.ROLE, user=user.name, role=role)

    def _forward_requests(self, only=None):
        """Tell the owner who is asking for edit rights, if the owner is here."""
        owner = self.users.get(self.owner_id)
        if owner is None or owner.away_until is not None:
            return                        # sent when there is an owner again
        for user in [only] if only else self.users.values():
            if user.wants_edit:
                owner.handler.send(self.messages.make(protocol.EDIT_REQUEST, user=user.name))

    def _hand_over(self):
        """The owner is gone for good: the longest-connected editor takes over.
        If only viewers are left, one of them does, or nobody could ever edit."""
        self.owner_id = None
        candidates = [u for u in self._connected() if u.role == EDITOR] or self._connected()
        if not candidates:
            return                        # the next user to join or reconnect becomes owner
        heir = min(candidates, key=lambda u: u.joined_at)
        self.owner_id = heir.client_id
        self._set_role(heir, OWNER, "the previous owner left")
        self._forward_requests()

    # ---- chat ----

    def chat(self, user, msg_id, text):
        """ACK the sender, then send the text to everyone, sender included."""
        with self._lock:
            self._ack(user, msg_id)
            count = self._broadcast(protocol.CHAT, user=user.name, text=text)
            self._log.log("INFO", f"CHAT {msg_id} from {user.name}: {text!r:.80} "
                                  f"-> broadcast to {count} client(s)")

    # ---- documents ----

    def create_file(self, user, message):
        name = message["file"]
        with self._lock:
            self._require_editor(user)
            protocol.check_file_name(name)
            # Not just "in": Windows can't store both a.py and A.py.
            if any(existing.lower() == name.lower() for existing in self.documents):
                raise ProtocolError("FILE_EXISTS", f"{name} exists already")
            if len(self.documents) >= MAX_FILES:
                raise ProtocolError("TOO_MANY_FILES", f"a session can have {MAX_FILES} files")
            self._ack(user, message["msgId"])
            self.documents[name] = Document(name)
            self._log.log("INFO", f"{user.name} created {name}")
            self._broadcast(protocol.FILE_CREATED, file=name, user=user.name)

    def cursor(self, user, message):
        """Pass a cursor position on. Cursors change all the time, so there is no
        ACK, and one that makes no sense is simply ignored."""
        with self._lock:
            document = self.documents.get(message["file"])
        if document is None:
            return
        with document.lock:
            if user.client_id in document.subscribers and message["pos"] >= 0:
                self._send_to_others(document, user, self.messages.make(
                    protocol.CURSOR, file=document.name, user=user.name,
                    pos=min(message["pos"], len(document.text))))

    def open_file(self, user, message):
        """Subscribe the user to a file and send its current content."""
        document = self._document(message["file"])
        with document.lock:
            document.subscribers[user.client_id] = user
            self._send_snapshot(user, document, message)
            self._log.log("INFO", f"{user.name} opened {document.name} at v{document.version}")

    def sync(self, user, message):
        """The client lost track of the file and wants a fresh copy."""
        document = self._document(message["file"])
        with document.lock:
            self._log.log("SYNC", f"{user.name} asked for a resync of {document.name}, "
                                  f"sending v{document.version}")
            self._send_snapshot(user, document, message)

    def edit(self, user, message):
        """Commit an INSERT or DELETE: ACK the sender, send OP to the others.

        All of it happens inside the document lock. That is what puts edits
        from different clients into one order that everybody sees.
        """
        document = self._document(message["file"])
        msg_id = message["msgId"]
        # The user name comes from the connection, never from the message.
        if message["type"] == protocol.INSERT:
            op = ot.Insert(message["pos"], message["text"], user.name, msg_id)
        else:
            op = ot.Delete(message["pos"], message["length"], user.name, msg_id)

        with document.lock:
            self._require_editor(user)
            if user.client_id not in document.subscribers:
                raise ProtocolError("NOT_OPEN", f"open {document.name} before editing it")
            ops, transformed = document.commit(op, message["baseVersion"])
            self._edit_acks += 1
            drop = self._debug_drop_acks and self._edit_acks % self._debug_drop_acks == 0
            self._ack(user, msg_id, drop=drop, file=document.name, version=document.version,
                      opId=msg_id, ops=[part.to_dict() for part in ops])

            base = f"by {user.name} (base v{message['baseVersion']}, transformed {transformed}x)"
            if not ops:
                self._log.log("OP", f"{document.name} v{document.version} {op!r} {base}: "
                                    "already deleted, nothing to do")
            first_version = document.version - len(ops) + 1
            for version, part in enumerate(ops, first_version):
                self._log.log("OP", f"{document.name} v{version} {part!r} {base}")
                self._send_to_others(document, user, self.messages.make(
                    protocol.OP, file=document.name, version=version, op=part.to_dict()))

    def _require_editor(self, user):
        if not user.can_edit:
            raise ProtocolError("NOT_ALLOWED", "viewers can't edit, ask the owner for edit rights")

    def _send_to_others(self, document, user, message):
        """To everyone who has the file open, except `user`. Call with the document lock held."""
        for client_id, other in document.subscribers.items():
            if client_id != user.client_id:
                other.handler.send(message)

    def _document(self, file):
        with self._lock:
            if file not in self.documents:
                raise ProtocolError("UNKNOWN_FILE", f"there is no file {file!r:.80}")
            return self.documents[file]

    def _send_snapshot(self, user, document, request):
        """Call with the document lock held, so no edit slips in between.

        `missed` holds the operations since the version the client has. With
        them it can keep its own unsent edits instead of throwing them away.
        """
        missed = document.ops_since(request.get("sinceVersion"))
        self._ack(user, request["msgId"])
        user.handler.send(self.messages.make(
            protocol.SNAPSHOT, file=document.name, version=document.version,
            content=document.text,
            missed=None if missed is None else [op.to_dict() for op in missed]))

    # ---- helpers ----

    def _ack(self, user, msg_id, drop=False, **fields):
        """Send an ACK and remember it, in case the message arrives again."""
        ack = self.messages.make(protocol.ACK, ackOf=msg_id, **fields)
        user.remember_reply(msg_id, ack)
        if drop:
            self._log.log("WARN", f"debug fault: ACK of {msg_id} to {user.name} dropped on purpose")
        else:
            user.handler.send(ack)

    def _broadcast(self, msg_type, exclude=None, **fields):
        """Queue one message for every connected user. Call with the lock held."""
        message = self.messages.make(msg_type, **fields)
        targets = [u for u in self._connected() if u.client_id != exclude]
        for target in targets:
            target.handler.send(message)
        return len(targets)
