"""Operational Transformation: edits and how to adjust them to each other.

Two users edit the same version of a text at the same time: A makes edit a,
B makes edit b. Whoever applies a first must then apply an adjusted b, and the
other way round, so that both end with the same text:

    apply(apply(text, a), transform(b, a)) == apply(apply(text, b), transform(a, b))

transform() returns a LIST of ops, to be applied in order, because an edit can
  - stay one op (the usual case),
  - disappear: [] when the other user already deleted everything it would delete,
  - become two deletes: when the other user inserted text inside the deleted
    range. We delete the parts before and after it, so nobody's typing is lost.
"""


class Insert:
    def __init__(self, pos, text, user, op_id=None):
        self.pos = pos
        self.text = text
        self.user = user                  # also breaks ties between equal positions
        self.op_id = op_id                # msgId of the message that carried the edit

    def to_dict(self):
        return {"type": "INSERT", "pos": self.pos, "text": self.text,
                "user": self.user, "opId": self.op_id}

    def __repr__(self):
        return f"INSERT pos={self.pos} len={len(self.text)}"


class Delete:
    def __init__(self, pos, length, user, op_id=None):
        self.pos = pos
        self.length = length
        self.user = user
        self.op_id = op_id

    @property
    def end(self):
        return self.pos + self.length     # first position after the deleted range

    def to_dict(self):
        return {"type": "DELETE", "pos": self.pos, "length": self.length,
                "user": self.user, "opId": self.op_id}

    def __repr__(self):
        return f"DELETE pos={self.pos} len={self.length}"


def from_dict(data):
    if data["type"] == "INSERT":
        return Insert(data["pos"], data["text"], data["user"], data.get("opId"))
    return Delete(data["pos"], data["length"], data["user"], data.get("opId"))


def apply(text, op):
    """Return the text after one op. Raises ValueError if it doesn't fit."""
    if isinstance(op, Insert):
        if not 0 <= op.pos <= len(text):
            raise ValueError(f"position {op.pos} is outside 0..{len(text)}")
        return text[:op.pos] + op.text + text[op.pos:]
    if op.length < 1 or op.pos < 0 or op.end > len(text):
        raise ValueError(f"range {op.pos}..{op.end} is outside 0..{len(text)}")
    return text[:op.pos] + text[op.end:]


def transform(op, against):
    """Adjust `op` so it can be applied after `against`. Returns a list of ops.

    Both must have been made on the same version of the text.
    """
    if isinstance(op, Insert):
        if isinstance(against, Insert):
            return [_insert_vs_insert(op, against)]
        return [_insert_vs_delete(op, against)]
    if isinstance(against, Insert):
        return _delete_vs_insert(op, against)
    return _delete_vs_delete(op, against)


def _insert_vs_insert(op, against):
    # At the same position, the user whose name sorts first goes first. The rule
    # itself doesn't matter, only that every computer makes the same choice.
    other_first = against.pos < op.pos or (against.pos == op.pos and against.user < op.user)
    shift = len(against.text) if other_first else 0
    return Insert(op.pos + shift, op.text, op.user, op.op_id)


def _insert_vs_delete(op, against):
    if against.end <= op.pos:             # deleted range is completely before us
        pos = op.pos - against.length
    else:                                 # we were inside it -> its start; before it -> unchanged
        pos = min(op.pos, against.pos)
    return Insert(pos, op.text, op.user, op.op_id)


def _delete_vs_insert(op, against):
    size = len(against.text)
    if against.pos <= op.pos:             # inserted before our range
        return [Delete(op.pos + size, op.length, op.user, op.op_id)]
    if against.pos >= op.end:             # inserted after our range
        return [Delete(op.pos, op.length, op.user, op.op_id)]
    # Inserted inside our range: delete around it. The second position is what
    # it will be once the first part is gone.
    before = against.pos - op.pos
    return [Delete(op.pos, before, op.user, op.op_id),
            Delete(op.pos + size, op.length - before, op.user, op.op_id)]


def _delete_vs_delete(op, against):
    overlap = max(0, min(op.end, against.end) - max(op.pos, against.pos))
    length = op.length - overlap
    if length == 0:
        return []                         # the other user deleted it all already
    removed_before_us = max(0, min(against.end, op.pos) - against.pos)
    return [Delete(op.pos - removed_before_us, length, op.user, op.op_id)]


def transform_lists(ours, theirs):
    """Transform two sequences of ops against each other.

    `ours` and `theirs` both start from the same text. Returns (ours2, theirs2):
    ours2 can be applied after theirs, and theirs2 after ours.
    """
    ours2 = []
    for op in ours:
        parts = [op]
        next_theirs = []
        for other in theirs:
            parts, others = _cross(parts, [other])
            next_theirs += others
        ours2 += parts
        theirs = next_theirs              # the next op in `ours` is made after this one
    return ours2, theirs


def _cross(ours, theirs):
    """transform_lists for the tiny lists that splitting produces."""
    if not ours or not theirs:
        return ours, theirs
    if len(ours) == 1 and len(theirs) == 1:
        return transform(ours[0], theirs[0]), transform(theirs[0], ours[0])
    if len(ours) > 1:
        first, theirs = _cross(ours[:1], theirs)
        rest, theirs = _cross(ours[1:], theirs)
        return first + rest, theirs
    ours, first = _cross(ours, theirs[:1])
    ours, rest = _cross(ours, theirs[1:])
    return ours, first + rest


def merge(first, second):
    """Combine two edits made one after the other by the same user, or None.

    Typing "hello" makes five inserts. Merging those that are still waiting to
    be sent means one message instead of five.
    """
    if isinstance(first, Insert) and isinstance(second, Insert):
        offset = second.pos - first.pos
        if 0 <= offset <= len(first.text):
            text = first.text[:offset] + second.text + first.text[offset:]
            return Insert(first.pos, text, first.user)
    if isinstance(first, Delete) and isinstance(second, Delete):
        # The second range, in the text left by the first, touches the gap.
        if second.pos <= first.pos <= second.end:
            return Delete(second.pos, first.length + second.length, first.user)
    return None
