"""Undo and redo for a shared text.

Undo must take back only our own edits, although others have changed the text
since. So we keep the opposite of every edit we make, and adjust it to each
operation of the others with the same transform rules the network code uses.
"""

from common import ot
from common.ot import Delete, Insert

MAX_STEPS = 300


def opposite(op, text):
    """The op that undoes `op`, which is about to be applied to `text`."""
    if isinstance(op, Insert):
        return Delete(op.pos, len(op.text), op.user)
    return Insert(op.pos, text[op.pos:op.end], op.user)


class UndoHistory:
    """Both stacks hold steps, and a step is a list of ops. The last step fits the
    current text, the one before it fits the text after that step, and so on."""

    def __init__(self):
        self._undo = []
        self._redo = []

    def clear(self):
        self._undo, self._redo = [], []

    def record(self, op, text, same_step=False):
        """Remember our own edit, before it is applied to `text`."""
        undo_op = opposite(op, text)
        self._redo.clear()
        if self._undo and (same_step or self._continues_word(op, text)):
            self._undo[-1] = [undo_op] + self._undo[-1]
        else:
            self._undo.append([undo_op])
            del self._undo[:-MAX_STEPS]

    def _continues_word(self, op, text):
        """Typing a word is one step, not one per letter."""
        last = self._undo[-1][0] if self._undo[-1] else None
        return (isinstance(op, Insert) and isinstance(last, Delete)
                and len(op.text) == 1 and not op.text.isspace()
                and last.end == op.pos and not text[op.pos - 1:op.pos].isspace())

    def remote(self, op):
        """Someone else changed the text."""
        for stack in (self._undo, self._redo):
            ops = [op]
            for i in reversed(range(len(stack))):
                ops, stack[i] = ot.transform_lists(ops, stack[i])

    def undo(self, text):
        """The ops to apply to `text` now, or [] if there is nothing to undo."""
        return self._step(self._undo, self._redo, text)

    def redo(self, text):
        return self._step(self._redo, self._undo, text)

    @staticmethod
    def _step(source, target, text):
        while source:
            ops = source.pop()
            if not ops:
                continue                  # others have deleted all of it already
            back = []
            for op in ops:
                back.insert(0, opposite(op, text))
                text = ot.apply(text, op)
            target.append(back)
            return ops
        return []
