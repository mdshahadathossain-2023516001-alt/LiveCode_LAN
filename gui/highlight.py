"""Simple syntax colours for Python files."""

import builtins
import keyword
import re

COLORS = {
    "comment": "#6a737d",
    "string": "#0a6640",
    "keyword": "#8a2da5",
    "number": "#a04a00",
    "builtin": "#0b5cad",
    "name": "#0b5cad",                    # after def and class
}

_TOKEN = re.compile("|".join([
    r"(?P<comment>#[^\n]*)",
    r"(?P<string>[rbfuRBFU]{0,2}(?:'''(?:\\.|[^\\])*?(?:'''|\Z)|\"\"\"(?:\\.|[^\\])*?(?:\"\"\"|\Z)"
    r"|'(?:\\.|[^\\'\n])*'?|\"(?:\\.|[^\\\"\n])*\"?))",
    r"(?:(?<=\bdef )|(?<=\bclass ))(?P<name>\w+)",
    r"\b(?P<keyword>" + "|".join(keyword.kwlist) + r")\b",
    r"(?<!\.)\b(?P<builtin>" + "|".join(n for n in dir(builtins) if n.islower() and n[0] != "_") + r")\b",
    r"\b(?P<number>\d[\w.]*)",
]), re.DOTALL)


def tokens(text):
    """Yields (kind, start, end)."""
    for match in _TOKEN.finditer(text):
        kind = match.lastgroup
        yield kind, match.start(kind), match.end(kind)
