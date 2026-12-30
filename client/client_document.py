"""The client's copy of one file. No networking here, only the bookkeeping that
lets a user type without waiting for the server.

    text = server text at server_version + inflight + buffer

inflight: the one edit that was sent and not ACKed yet
buffer:   later local edits, waiting for that ACK

A GUI shows its own copy of the text, the "view". It can only update it now and
then, from its main thread, while operations arrive here at any moment:

    text = view + unseen

unseen:   operations that the view doesn't show yet
"""

from common import ot, protocol


class VersionGap(Exception):
    """We missed an operation, so our copy can't be trusted any more."""


class ClientDocument:
    def __init__(self, name):
        self.name = name
        self.text = ""
        self.server_version = 0
        self.inflight = []                # one edit, but a remote insert may split it
        self.inflight_id = None           # msgId of the sent edit, None = nothing in flight
        self.inflight_message = None      # that message, to send it again after a reconnect
        self.buffer = []
        self.syncing = True               # waiting for a SNAPSHOT, nothing is sent until then
        self.loaded = False               # True once there was a first SNAPSHOT
        self.unseen = None                # a list as soon as there is a view
        self.view_outdated = False        # the whole text was replaced, the view must reload

    @property
    def settled(self):
        """True when the server has everything we typed."""
        return not self.syncing and self.inflight_id is None and not self.buffer

    def attach_view(self):
        """From now on edit() takes positions as the view shows them."""
        self.unseen = []
        self.view_outdated = False
        return self.text

    def take_unseen(self):
        """What the view must do to be up to date: (new text or None, ops)."""
        ops, self.unseen = self.unseen, []
        if self.view_outdated:
            self.view_outdated = False
            return self.text, []
        return None, ops

    def edit(self, op):
        """Apply the user's own edit."""
        if self.unseen is None:           # no view: positions are those of our text
            self.local_edit(op)
            return
        if self.view_outdated:
            raise ValueError("the file was just reloaded")
        # The user saw a slightly older text when pressing the key. The unseen
        # operations and this edit are concurrent, so transform them.
        ops, self.unseen = ot.transform_lists([op], self.unseen)
        for part in ops:
            self.local_edit(part)

    def local_edit(self, op):
        """Apply the user's own edit at once and queue it for sending."""
        self.text = ot.apply(self.text, op)
        merged = ot.merge(self.buffer[-1], op) if self.buffer else None
        if merged and (isinstance(merged, ot.Delete) or len(merged.text) <= protocol.MAX_TEXT):
            self.buffer[-1] = merged
        else:
            self.buffer.append(op)

    def next_to_send(self):
        """The edit to send now, or None. Follow up with sent()."""
        if self.syncing or self.inflight_id is not None or not self.buffer:
            return None
        return self.buffer[0]

    def sent(self, message):
        self.inflight = [self.buffer.pop(0)]
        self.inflight_id = message["msgId"]
        self.inflight_message = message

    def acked(self, version, op_count):
        """The server committed our edit as `op_count` ops, ending at `version`."""
        # With no ops (the text was already deleted) the version didn't change.
        # Such an ACK can be a repeated one, from before a catch_up().
        if op_count == 0 and version <= self.server_version:
            version = self.server_version
        elif version - op_count != self.server_version:
            raise VersionGap(f"have v{self.server_version}, ACK is for v{version}")
        self.server_version = version
        self._clear_inflight()

    def _clear_inflight(self):
        self.inflight, self.inflight_id, self.inflight_message = [], None, None

    def remote_op(self, version, op):
        """Apply another user's edit. Returns the ops as they apply to our text."""
        if version != self.server_version + 1:
            raise VersionGap(f"have v{self.server_version}, got v{version}")
        # The server applied `op` without our unsent edits, and we have them
        # already. So adjust `op` to them, and them to `op`.
        ops, self.inflight = ot.transform_lists([op], self.inflight)
        ops, self.buffer = ot.transform_lists(ops, self.buffer)
        for part in ops:
            self.text = ot.apply(self.text, part)
        if self.unseen is not None:
            self.unseen += ops
        self.server_version = version
        return ops

    def catch_up(self, missed):
        """Apply the operations we missed and keep our own pending edits.

        Our in-flight edit may be among them: the server committed it, but the
        ACK never reached us. Returns the ops as they apply to our text.
        """
        applied, confirmed = [], False
        for version, op in enumerate(missed, self.server_version + 1):
            if self.inflight_id is not None and op.op_id == self.inflight_id:
                self.server_version = version     # ours, so it is in our text already
                self.inflight = []
                confirmed = True
            else:
                applied += self.remote_op(version, op)
        if confirmed:
            self._clear_inflight()
        self.syncing = False
        return applied

    def load_snapshot(self, version, text):
        """Replace everything. Returns how many local edits were thrown away."""
        dropped = len(self.buffer) + (self.inflight_id is not None)
        self.text = text
        if self.unseen is not None:
            self.unseen, self.view_outdated = [], True
        self.server_version = version
        self._clear_inflight()
        self.buffer = []
        self.syncing = False
        self.loaded = True
        return dropped
