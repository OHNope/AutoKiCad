"""Fail-closed proof that KiCad parses the project's custom DRC rules.

A private IPC server checks a deliberately invalid canary and the staged target.
KiCad's assertion-expression compiler has a known unchecked return value, so
assertion constraints remain unverified rather than receiving a false pass.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .errors import KicadAutoError
from .errors import ProviderUnavailable
from .kicad_ipc import custom_rules_status, kicad_runtime_identity
from .sexpr_lite import parse_sexpr, tag
from .hash_utils import sha256_ref

_CANARY_BOARD = '(kicad_pcb (version 20240108) (generator "kicad_auto"))\n'
_CANARY_RULES = ('(version 1)\n(rule "kicad_auto_rules_probe_canary"\n'
                 '  (constraint kicad_auto_rules_probe_canary))\n')
_LOCATION = re.compile(r"line (\d+), offset (\d+)")
_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LIMIT = 16


class DrcCustomRulesError(KicadAutoError):
    """KiCad does not load the custom rules, or kicad-auto could not prove that it does.

    ``code`` is ``drc_custom_rules_not_loaded`` (``drc_custom_rules.parse_error`` locates the
    problem) or ``drc_custom_rules_unverified`` (``drc_custom_rules.reason``).  Either way a DRC
    run under these rules is not evidence.
    """

    def __init__(self, evidence: dict[str, Any]) -> None:
        self.drc_custom_rules = evidence
        name = Path(str(evidence.get("kicad_dru"))).name
        if evidence["status"] == "not_loaded":
            code = "drc_custom_rules_not_loaded"
            message = (f"KiCad rejects the custom DRC rules in {name}: "
                       f"{evidence['parse_error']['message']} -- kicad-cli DRC would silently "
                       "drop every custom rule, so no DRC result counts until the file is fixed")
        else:
            code = "drc_custom_rules_unverified"
            message = (f"could not prove that KiCad loads the custom DRC rules in {name}: "
                       f"{evidence['reason']}")
        super().__init__(code, message, drc_custom_rules=evidence)


def form_end(text: str, start: int) -> int:
    """Index just past the parenthesized form opening at ``text[start]`` (quotes respected).

    Raises ``ValueError`` when the form never closes.
    """
    depth, quoted = 0, False
    for index in range(start, len(text)):
        char = text[index]
        if char == '"' and text[index - 1] != "\\":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    raise ValueError("unbalanced parentheses")


def _layer_table(board_text: str) -> str:
    match = re.search(r"\(layers[\s)]", board_text)
    if match is None:
        return ""
    try:
        return board_text[match.start():form_end(board_text, match.start())]
    except ValueError:
        return board_text[match.start():]


def _has_assertion(node: object) -> bool:
    if not isinstance(node, list):
        return False
    if len(node) > 1 and tag(node[0]) == "constraint" and tag(node[1]) == "assertion":
        return True
    return any(_has_assertion(item) for item in node)


def _probe(board: Path, rules_text: str) -> dict[str, Any]:
    # KiCad's rules parser currently ignores assertion compilation failures.  Do not
    # certify those rules until the provider can prove their expressions compiled.
    try:
        if _has_assertion(parse_sexpr(rules_text)):
            return {"status": "unverified", "reason": "KiCad IPC does not prove assertion expression compilation"}
    except ValueError:
        pass  # KiCad gives the authoritative parse error below.
    with tempfile.TemporaryDirectory(prefix="kicad-auto-dru-") as directory:
        scratch = Path(directory)
        canary = scratch / "canary" / "canary.kicad_pcb"
        target = scratch / "project" / board.name
        canary.parent.mkdir()
        target.parent.mkdir()
        canary.write_text(_CANARY_BOARD, encoding="utf-8")
        canary.with_suffix(".kicad_dru").write_text(_CANARY_RULES, encoding="utf-8")
        shutil.copyfile(board, target)
        project = board.with_suffix(".kicad_pro")
        if project.is_file():
            shutil.copyfile(project, target.with_suffix(".kicad_pro"))
        target.with_suffix(".kicad_dru").write_text(rules_text, encoding="utf-8")
        try:
            if custom_rules_status(canary)["status"] != "invalid":
                return {"status": "unverified", "reason": "KiCad IPC did not reject the canary rule"}
            response = custom_rules_status(target)
        except ProviderUnavailable as exc:
            return {"status": "unverified", "reason": str(exc)}
        if response["status"] == "invalid":
            message = response["error"].replace(str(target.with_suffix(".kicad_dru")),
                                                board.with_suffix(".kicad_dru").name)
            location = _LOCATION.findall(message)
            return {"status": "not_loaded", "parse_error": {"message": message,
                    "line": int(location[-1][0]) if location else None,
                    "column": int(location[-1][1]) if location else None}}
        if response["status"] != "valid":
            return {"status": "unverified", "reason": "KiCad IPC did not load the rules file"}
        return {"status": "loaded", "kicad_version": response["version"],
                "verified_by": "KiCad IPC custom rules parser"}


def verify_drc_custom_rules(board: Path, rules_text: str | None = None) -> dict[str, Any]:
    """Evidence that KiCad loads ``board``'s custom rules, or ``DrcCustomRulesError``.

    ``rules_text`` checks rules not yet on disk (a writer validating before it writes); omitted,
    the board's sibling ``.kicad_dru``.  Returns ``{"status": "none"}`` when there is no rule file
    and ``{"status": "loaded", ...}`` with the file's hash when KiCad loads it.
    """
    board = Path(board)
    dru = board.with_suffix(".kicad_dru")
    if rules_text is None:
        if not dru.is_file():
            return {"status": "none", "kicad_dru": None}
        rules_text = dru.read_text(encoding="utf-8")
    try:
        identity = kicad_runtime_identity()
    except ProviderUnavailable as exc:
        raise DrcCustomRulesError({"status": "unverified", "reason": str(exc),
                                   "kicad_dru": str(dru)}) from exc
    key = hashlib.sha256("\0".join((identity["cli"], identity["version"], board.name,
                                    _layer_table(board.read_text(encoding="utf-8")),
                                    rules_text)).encode("utf-8")).hexdigest()
    verdict = _CACHE.get(key)
    if verdict is None:
        verdict = _probe(board, rules_text)
        if verdict["status"] != "unverified":  # a missing provider or a timeout may later recover
            while len(_CACHE) >= _CACHE_LIMIT:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = verdict
    evidence = {**verdict, "kicad_dru": str(dru),
                "kicad_dru_sha256": sha256_ref(rules_text.encode("utf-8"))}
    if verdict["status"] != "loaded":
        raise DrcCustomRulesError(evidence)
    return evidence
