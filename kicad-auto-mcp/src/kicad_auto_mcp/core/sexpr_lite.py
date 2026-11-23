"""KiCad S-expressions: the package's one reader, writer and node-access module.

``loads`` and ``dumps`` read and write design files.  Their data model keeps every distinction a
file makes, so a tree written back is the text it was read from: a bare atom is a ``Symbol``, a
quoted string a plain ``str``, an atom ``int()`` or else ``float()`` accepts is that number, ``t``
is True and ``nil`` an empty list; ``;`` starts a line comment, ``'x`` reads as ``Quoted`` and
``[...]`` as ``Brackets``.  Graph hashes and round-trips depend on this model, so it does not
change.

``parse_sexpr`` is the dependency-free reader skill scripts run under a bare ``python3``: every
atom stays a plain string, quoted or not, and every top-level form is returned.

The accessors work on trees from either reader.  They compare heads through ``str`` because a
``Symbol`` never equals a ``str`` with the same characters.
"""

from __future__ import annotations

import re
import string
from collections import namedtuple
from typing import Any

# --- skill reader ---------------------------------------------------------------------------------

TOKEN = re.compile(r'\s*(?:(\()|(\))|"((?:\\.|[^"\\])*)"|([^\s()]+))')
_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}


def unescape_string(value: str) -> str:
    return re.sub(r"\\(.)", lambda match: _ESCAPES.get(match.group(1), match.group(1)), value)


def parse_sexpr(text: str) -> list:
    """Parse every top-level form in ``text``; returns the list of forms."""
    stack: list[list] = [[]]
    pos = 0
    while pos < len(text):
        match = TOKEN.match(text, pos)
        if not match:
            if text[pos:].strip():
                raise ValueError(f"invalid s-expression near byte {pos}")
            break
        pos = match.end()
        if match.group(1):
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif match.group(2):
            if len(stack) == 1:
                raise ValueError("unexpected closing parenthesis")
            stack.pop()
        elif match.group(3) is not None:
            stack[-1].append(unescape_string(match.group(3)))
        elif match.group(4) is not None:
            stack[-1].append(match.group(4))
    if len(stack) != 1:
        raise ValueError("unclosed parenthesis")
    return stack[0]


# --- design-file reader and writer ----------------------------------------------------------------

class Symbol(str):
    """A bare atom.  It equals only a Symbol with the same characters, never a ``str``."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        return self.__class__ == other.__class__ and str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = str.__hash__

    def __repr__(self) -> str:
        return f"Symbol({str.__repr__(self)})"

    def value(self) -> str:
        return str(self)


class Quoted(namedtuple("Quoted", "x")):
    """``'x``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return f"Quoted({self.x!r})"


#: ``[...]``; ``I`` is the list of items.
Brackets = namedtuple("Brackets", "I")

_SPACE = " \t\n\r\x0b\x0c"
_ESCAPED = r"\\[\s\S]"
_ATOM_CHAR = rf'[^{_SPACE}()\[\]";\\]'
_ATOM_START = rf"""[^{_SPACE}()\[\]";'\\]"""  # a leading quote mark reads as 'x instead
_LEXEME = re.compile(
    rf"[{_SPACE}]*(?:(?P<atom>(?:{_ATOM_START}|{_ESCAPED}){_ATOM_CHAR}*(?:{_ESCAPED}{_ATOM_CHAR}*)*)"
    rf'|"(?P<string>[^"\\]*(?:{_ESCAPED}[^"\\]*)*)"'
    r"|(?P<open>[(\[])|(?P<close>[)\]])|(?P<quote>')|(?P<comment>;[^\n]*)|(?P<end>\Z)"
    rf"|(?P<bad>[^{_SPACE}]))"
)
_ESCAPE = re.compile(r"\\([\s\S])")
_STRING_UNESCAPES = {"\\": "\\", '"': '"', "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_SYMBOL_UNESCAPED = frozenset("\\'`\"()[] ,?;#")
# No atom starting with one of these is a number to int() or float(); "iInN" start inf and nan.
_SYMBOL_START = frozenset(string.ascii_letters + string.punctuation) - frozenset("+-.iInN")
_STRING_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\b": "\\b", "\f": "\\f",
                                 "\n": "\\n", "\r": "\\r", "\t": "\\t"})
_SYMBOL_ESCAPES = str.maketrans({char: "\\" + char for char in _SYMBOL_UNESCAPED})


def _string(raw: str) -> str:
    if "\\" not in raw:
        return raw
    return _ESCAPE.sub(lambda match: _STRING_UNESCAPES.get(match.group(1), match.group(0)), raw)


def _atom(raw: str) -> Any:
    token = raw if "\\" not in raw else _ESCAPE.sub(
        lambda match: match.group(1) if match.group(1) in _SYMBOL_UNESCAPED else match.group(0), raw)
    if token == "nil":
        return []
    if token == "t":
        return True
    if token[0] in _SYMBOL_START:
        return Symbol(token)
    if "." not in token:  # int() never accepts a point
        try:
            return int(token)
        except ValueError:
            pass
    try:
        return float(token)
    except ValueError:
        return Symbol(token)


def loads(text: str) -> Any:
    """Read the one S-expression in ``text``; malformed text or another form count raises
    ValueError."""
    forms: list[Any] = []
    current = forms
    frames: list[tuple[list[Any], str, int]] = []
    quotes = 0
    for match in _LEXEME.finditer(text):
        kind = match.lastgroup
        if kind == "atom":
            value = _atom(match.group("atom"))
        elif kind == "string":
            value = _string(match.group("string"))
        elif kind == "open":
            frames.append((current, ")" if match.group("open") == "(" else "]", quotes))
            current, quotes = [], 0
            continue
        elif kind == "close":
            if not frames or frames[-1][1] != match.group("close"):
                raise ValueError(f"unexpected {match.group('close')!r} at offset {match.start('close')}")
            if quotes:
                raise ValueError(f"nothing follows a quote before offset {match.start('close')}")
            value = current if frames[-1][1] == ")" else Brackets(current)
            current, _, quotes = frames.pop()
        elif kind == "quote":
            quotes += 1
            continue
        elif kind == "comment" or kind == "end":
            continue
        else:
            raise ValueError(f"unterminated token at offset {match.start('bad')}")
        while quotes:
            value, quotes = Quoted(value), quotes - 1
        current.append(value)
    if frames:
        raise ValueError("unclosed parenthesis")
    if quotes:
        raise ValueError("nothing follows a quote")
    if len(forms) != 1:
        raise ValueError(f"expected one S-expression, found {len(forms)}")
    return forms[0]


def dumps(obj: Any) -> str:
    """``obj`` as one line of S-expression text: ``loads`` reads it back to an equal tree."""
    if isinstance(obj, Symbol):
        return obj.translate(_SYMBOL_ESCAPES)
    if isinstance(obj, str):
        return '"' + obj.translate(_STRING_ESCAPES) + '"'
    if isinstance(obj, bool):
        return "t" if obj else "()"
    if isinstance(obj, (int, float)):
        return str(obj)
    if obj is None:
        return "()"
    if isinstance(obj, list) or type(obj) is tuple:
        return "(" + " ".join([dumps(item) for item in obj]) + ")"
    if isinstance(obj, Quoted):
        return "'" + dumps(obj.x)
    if isinstance(obj, Brackets):
        return "[" + " ".join([dumps(item) for item in obj.I]) + "]"
    raise TypeError(f"{type(obj).__name__} is not an S-expression value: {obj!r}")


# --- node access ----------------------------------------------------------------------------------

def tag(value: Any) -> str:
    """An atom's text: a Symbol and a quoted string with the same characters read alike."""
    return str(value)


def children(node: list, name: str) -> list[list]:
    """Every sub-list of ``node`` whose head reads as ``name``, in order."""
    return [item for item in node[1:] if isinstance(item, list) and item and str(item[0]) == name]


def child(node: list, name: str) -> list | None:
    """The first sub-list of ``node`` whose head reads as ``name``."""
    return next((item for item in node[1:]
                 if isinstance(item, list) and item and str(item[0]) == name), None)


def atom(node: list, name: str, index: int = 1, default: Any = "") -> Any:
    """Item ``index`` of ``name``'s sub-list, as parsed; ``default`` when either is missing."""
    value = child(node, name)
    return value[index] if value and len(value) > index else default


def text(node: list | None, name: str, default: Any = "") -> Any:
    """``str`` of the first atom of ``name``'s sub-list; ``default`` when ``node`` is None or
    lacks it."""
    value = child(node, name) if node else None
    return str(value[1]) if value and len(value) > 1 else default


def number(value: Any, default: float = 0.0) -> float:
    """``float(value)``, or ``default`` for a missing or non-numeric atom."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def xy_mm(node: list, name: str) -> dict[str, float] | None:
    """``name``'s first two atoms as ``{"x_mm", "y_mm"}``, each read through ``number``."""
    value = child(node, name)
    if not value or len(value) < 3:
        return None
    return {"x_mm": number(value[1]), "y_mm": number(value[2])}


def point(node: list, name: str = "at") -> list[float] | None:
    """``name``'s first two atoms as ``[x, y]``; a non-numeric coordinate raises."""
    value = child(node, name)
    return [float(value[1]), float(value[2])] if value and len(value) >= 3 else None


def _form_head(text: str, index: int) -> str:
    cursor = index + 1
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    end = cursor
    while end < len(text) and not text[end].isspace() and text[end] not in "()":
        end += 1
    return text[cursor:end]


def find_form_span(text: str, name: str,
                   parent: tuple[int, int] | None = None) -> tuple[int, int] | None:
    """Locate one direct S-expression child without reserializing unrelated board data."""
    start, end = parent if parent is not None else (0, len(text))
    direct_depth = 1 if parent else 0
    depth = 0
    in_string = False
    escaped = False
    comment = False
    candidate: int | None = None
    i = start
    while i < end:
        ch = text[i]
        if comment:
            if ch == "\n":
                comment = False
        elif in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == ";":
            comment = True
        elif ch == '"':
            in_string = True
        elif ch == "(":
            if depth == direct_depth and _form_head(text, i) == name:
                candidate = i
            depth += 1
        elif ch == ")":
            depth -= 1
            if candidate is not None and depth == direct_depth:
                return candidate, i + 1
            if depth < 0:
                return None
        i += 1
    return None


_SYMBOL_BLOCK_RE = re.compile(r'\(symbol\s+"([^"]+)"')


def block_end(text: str, start: int) -> int:
    """Return the offset just past the s-expression opening at ``start``."""
    depth = 0
    index = start
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            index += 1
            while index < length and text[index] != '"':
                index += 2 if text[index] == "\\" else 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return length


def top_level_symbol_spans(text: str) -> dict[str, tuple[int, int]]:
    """Locate each library-level symbol block by name without parsing the whole file."""
    spans: dict[str, tuple[int, int]] = {}
    position = 0
    while True:
        match = _SYMBOL_BLOCK_RE.search(text, position)
        if match is None:
            return spans
        end = block_end(text, match.start())
        # Sub-unit definitions ("R_0_1") live inside their parent block, so resuming the search at
        # the end of each accepted block keeps this to the library's own symbols.
        spans.setdefault(match.group(1), (match.start(), end))
        position = end


__all__ = ["Brackets", "Quoted", "Symbol", "TOKEN", "atom", "block_end", "child", "children",
           "dumps", "find_form_span", "loads", "number", "parse_sexpr", "point", "tag", "text",
           "top_level_symbol_spans", "unescape_string", "xy_mm"]
