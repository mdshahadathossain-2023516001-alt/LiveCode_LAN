"""One shared file on the server: text, version and history.

The server's copy is the official one. Edits are put in a single order here,
and every client applies them in that same order.
"""

import threading

from common import ot, protocol
from common.protocol import ProtocolError

HISTORY_MAX = 5000           # operations kept per file


class Document:
    def __init__(self, name):
        self.name = name
        self.text = ""
        self.version = 0
        self.history = []                 # history[i] turned version first_version + i
        self.first_version = 0            # into the next one. Grows when old ops are cut off
        self.subscribers = {}             # clientId -> User, those who opened the file
        # Hold this for everything above, and while queueing the resulting
        # messages, so all clients get operations in exactly the same order.
        self.lock = threading.Lock()

    def commit(self, op, base_version):
        """Transform an edit made on `base_version` and apply it.

        Returns (ops that were applied, how many edits it was transformed
        against). The list is empty if there was nothing left to delete, and
        has two deletes if the edit was split. Each op gets its own version.
        Raises ProtocolError, with the document unchanged, if it is refused.
        Call with the lock held.
        """
        if not self.first_version <= base_version <= self.version:
            raise ProtocolError("BAD_VERSION", f"base v{base_version}, server has "
                                               f"v{self.first_version} to v{self.version}")
        # A nonsense position must be refused before transforming can hide it.
        if op.pos < 0 or (op.length < 1 if isinstance(op, ot.Delete) else not op.text):
            raise ProtocolError("BAD_RANGE", f"{op!r} is not a valid edit")

        concurrent = self.history[base_version - self.first_version:]
        ops, _ = ot.transform_lists([op], concurrent)
        text = self.text
        try:
            for part in ops:
                text = ot.apply(text, part)
        except ValueError as exc:
            raise ProtocolError("BAD_RANGE", str(exc)) from None
        if len(text) > protocol.MAX_DOCUMENT:
            raise ProtocolError("DOC_FULL", f"a file can have {protocol.MAX_DOCUMENT} characters")

        self.text = text
        self.history += ops
        self.version += len(ops)
        extra = len(self.history) - HISTORY_MAX
        if extra > 0:
            del self.history[:extra]
            self.first_version += extra
        return ops, len(concurrent)

    def ops_since(self, version):
        """The operations after `version`, or None if we can't provide them.
        Call with the lock held."""
        if version is None or not self.first_version <= version <= self.version:
            return None
        ops = self.history[version - self.first_version:]
        if sum(len(op.text) for op in ops if isinstance(op, ot.Insert)) > protocol.MAX_MISSED_TEXT:
            return None
        return ops
