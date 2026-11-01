"""Proof that KiCad loads a project's custom DRC rules (``.kicad_dru``) before any DRC counts.

KiCad 10.0.5 ``kicad-cli pcb drc`` drops every custom rule when the ``.kicad_dru`` does not
parse or a rule condition does not compile: exit 0, nothing on stderr, nothing in the JSON
report, and the board is checked against the Board Setup rules alone.  The courtyard clearance
rules (``add_local_clearance_rule``), the fine-via rule (``pcb_via_tiers``) and any user rule
vanish together, and the report still looks authoritative.

kicad-cli exposes no rule error, so the proof uses KiCad's own loader through the bundled
pcbnew: ``WriteDRCReport`` runs the same ``DRC_ENGINE::InitEngine`` (rule parse plus condition
compile) on the board's sibling ``.kicad_dru`` and, unlike kicad-cli, reports a failure with its
message, line and offset (``pcbnew_drc_rules_probe``).  A canary file that must be rejected runs
first in the same process, so a pcbnew that stops reporting rule errors fails the probe instead of
passing every file.  The probe runs on a scratch copy of the board, its ``.kicad_pro`` and the
rules text, so it can also check rules before they are written.

The verdict depends only on the rules text and the board's layer table (rules name layers), so
it is memoized on those and costs one pcbnew start (~2 s) per rule change.
"""

from __future__ import annotations

from .errors import KicadAutoError
import hashlib
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .kicad_install import KiCadCliError, pcbnew_python
from .hash_utils import sha256_ref
from .profiling import stage as profile_stage

_HELPER = Path(__file__).with_name("pcbnew_drc_rules_probe.py")
_MARKER = "@@kicad_auto_rules_probe"
_CANARY_BOARD = '(kicad_pcb (version 20240108) (generator "kicad_auto"))\n'
_CANARY_RULES = ('(version 1)\n(rule "kicad_auto_rules_probe_canary"\n'
                 '  (constraint kicad_auto_rules_probe_canary))\n')
_RULE_ERROR = re.compile(r"Init DRC engine: err <(.*?)>\r?\n", re.DOTALL)
_LOCATION = re.compile(r"line (\d+), offset (\d+)")
# The probe's own fault handler exits with the signal number (see pcbnew_drc_rules_probe); on
# Windows the fault surfaces as STATUS_ACCESS_VIOLATION.
_FAULT_EXITS = {int(signal.SIGSEGV), int(getattr(signal, "SIGBUS", signal.SIGSEGV)), 0xC0000005}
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


def _sections(stderr: str) -> dict[str, str]:
    parts = stderr.split(f"\n{_MARKER} ")
    return {part.split("\n", 1)[0].strip(): part.split("\n", 1)[-1] for part in parts[1:]}


def _tail(text: str) -> str:
    lines = [line for line in text.splitlines()
             if line.strip() and "Debug:" not in line and "assert" not in line.lower()]
    return " | ".join(lines[-3:])[-300:]


def _verdict(result: subprocess.CompletedProcess[str], scratch_rules: Path,
             rules_name: str, version: str) -> dict[str, Any]:
    sections = _sections(result.stderr)
    if (_RULE_ERROR.search(sections.get("canary", "")) is None
            or "canary returned False" not in result.stdout):
        return {"status": "unverified", "reason": (
            "the pcbnew rule loader did not reject the canary rule file, so its rule errors "
            f"cannot be read (exit {result.returncode}; {_tail(result.stderr) or 'no stderr'})")}
    error = _RULE_ERROR.search(sections.get("project", ""))
    if error is not None:
        message = error.group(1)
        for path in (str(scratch_rules.resolve()), str(scratch_rules)):  # /private/var first
            message = message.replace(path, rules_name)
        message = " ".join(message.split())
        location = _LOCATION.findall(message)
        line, column = (int(location[-1][0]), int(location[-1][1])) if location else (0, 0)
        # KiCad 10.0.5 reports file line n as 2n-1 (LF and CRLF alike) and the column 1-based;
        # a condition that does not compile is reported as line 0 with the rule's name.
        return {"status": "not_loaded",
                "parse_error": {"message": message, "line": (line + 1) // 2 if line else None,
                                "column": column if line else None}}
    if "project loaded" in result.stdout and ("project returned True" in result.stdout
                                              or result.returncode in _FAULT_EXITS):
        return {"status": "loaded", "kicad_version": version,
                "verified_by": "pcbnew WriteDRCReport rule load (DRC_ENGINE::InitEngine)"}
    return {"status": "unverified", "reason": (
        f"the pcbnew rule probe ended without a verdict (exit {result.returncode}; "
        f"{_tail(result.stderr) or 'no stderr'})")}


def _probe(board: Path, rules_text: str) -> dict[str, Any]:
    try:
        python, version = pcbnew_python()
    except KiCadCliError as exc:
        return {"status": "unverified", "reason": str(exc)}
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
        rules = target.with_suffix(".kicad_dru")
        rules.write_text(rules_text, encoding="utf-8")
        command = [python, str(_HELPER), str(canary), str(target), str(scratch / "drc.rpt")]
        try:
            with profile_stage("kicad_cli"):
                result = subprocess.run(command, capture_output=True, text=True, timeout=120,
                                        check=False)
        except subprocess.TimeoutExpired:
            return {"status": "unverified", "reason": "the pcbnew rule probe timed out"}
        return _verdict(result, rules, board.with_suffix(".kicad_dru").name, version)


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
    key = hashlib.sha256("\0".join((board.name, _layer_table(board.read_text(encoding="utf-8")),
                                    rules_text)).encode("utf-8")).hexdigest()
    verdict = _CACHE.get(key)
    if verdict is None:
        verdict = _probe(board, rules_text)
        if verdict["status"] != "unverified":  # a missing pcbnew or a timeout may pass
            while len(_CACHE) >= _CACHE_LIMIT:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = verdict
    evidence = {**verdict, "kicad_dru": str(dru),
                "kicad_dru_sha256": sha256_ref(rules_text.encode("utf-8"))}
    if verdict["status"] != "loaded":
        raise DrcCustomRulesError(evidence)
    return evidence
