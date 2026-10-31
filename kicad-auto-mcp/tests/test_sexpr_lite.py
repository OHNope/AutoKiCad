"""The S-expression data model and node accessors every reader of a design file shares.

Round-trips and graph hashes depend on the exact model: a bare atom stays a ``Symbol`` that never
equals a quoted string, ``int()``/``float()`` decide numbers, and ``t``/``nil``/``;``/``'``/``[]``
keep their Lisp meanings.  The accessors must read a ``loads`` tree and a ``parse_sexpr`` tree
alike, because skill scripts and the server share them.
"""

from __future__ import annotations

import math
import pickle

import pytest

from kicad_auto_mcp.core.sexpr_lite import (Brackets, Quoted, Symbol, atom, child, children, dumps, loads,
                                       number, parse_sexpr, point, tag, text, xy_mm)


def test_loads_keeps_atoms_strings_and_numbers_apart() -> None:
    tree = loads('(n at "at" 1 -2.5 1_000 inf t nil a\\ b "q\\x\\n" \'x [1] ; note\n)')
    assert tree[1] == Symbol("at") and tree[1] != "at" and tree[2] == "at" and type(tree[2]) is str
    assert tree[3:6] == [1, -2.5, 1000] and type(tree[3]) is int and math.isinf(tree[6])
    assert tree[7] is True and tree[8] == []
    assert tree[9] == Symbol("a b") and tree[10] == "q\\x\n"  # unknown string escapes stay
    assert tree[11] == Quoted(Symbol("x")) and tree[12] == Brackets([1]) and len(tree) == 13
    assert pickle.loads(pickle.dumps(tree[1])) == Symbol("at")


def test_dumps_writes_back_what_loads_read() -> None:
    text = '(kicad_pcb (at 1 -2.5) (net 0 "") (name "a \\"b\\"\\n\\\\") a\\ b\\#c \'x [y 1e-07] t)'
    assert dumps(loads(text)) == text
    assert dumps([Symbol("x"), True, False, None, 0.1, (1, 2)]) == "(x t () () 0.1 (1 2))"
    with pytest.raises(TypeError):
        dumps([{"x": 1}])


@pytest.mark.parametrize("bad", ["(a", "a)", "(a]", '"open', "(a ')", "(a) (b)", "", "x\\"])
def test_malformed_text_raises_value_error(bad: str) -> None:
    with pytest.raises(ValueError):
        loads(bad)


@pytest.mark.parametrize("reader", [loads, lambda raw: parse_sexpr(raw)[0]])
def test_accessors_read_either_tree_alike(reader) -> None:
    node = reader('(fp (at 1.5 x) (uuid "u1") (pad "1") (pad "2") ((nested)) (empty))')
    assert [str(item[1]) for item in children(node, "pad")] == ["1", "2"]
    assert child(node, "pad") is children(node, "pad")[0] and child(node, "nested") is None
    assert tag(child(node, "uuid")[0]) == "uuid" and atom(node, "uuid") == "u1"
    assert atom(node, "empty") == "" and atom(node, "missing", default=None) is None
    assert text(node, "uuid") == "u1" and text(node, "empty", None) is None
    assert text(None, "uuid", "none") == "none"
    assert xy_mm(node, "at") == {"x_mm": 1.5, "y_mm": 0.0}  # lenient: a bad coordinate reads 0.0
    assert number("2.5") == 2.5 and number(None, -1.0) == -1.0
    with pytest.raises(ValueError):
        point(node, "at")  # strict: a bad coordinate raises
    assert point(reader("(n (start 1 2))"), "start") == [1.0, 2.0]
