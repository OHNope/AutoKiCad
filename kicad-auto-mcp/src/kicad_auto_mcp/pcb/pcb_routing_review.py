"""JSON bridge to the read-only review binary (``routing-review``).

Routing itself is the routing engine (:mod:`pcb_routing`, :mod:`pcb_routing_engine`).  This is
the review half: ``check_pad_connectivity``, ``evaluate_route_quality``,
``evaluate_differential_pairs`` and ``evaluate_candidate``, served by
``routing-review`` over line-delimited JSON-RPC on stdin/stdout.

Failure policy: **hard fail, no fallback.**  When the binary is missing, :func:`require_review`
raises :class:`~kicad_auto_mcp.core.errors.ProviderUnavailable` with the build command; when it
was built from other sources than the workspace's, ``routing_binary_stale``
(:func:`pcb_routing_engine.require_current`).

Binary resolution: ``KICAD_AUTO_ROUTING_REVIEW_BIN``, then as for the engine
(:func:`pcb_routing_engine.locate_binary`).
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .pcb_board import load_board, read_pcb_graph
from ..core.errors import ProviderUnavailable, provider_error
from ..core.sexpr_lite import (atom as _atom, child as _child, children as _children,
                               number as _number)
from .pcb_style import compile_style_profile
from ..core.profiling import count as profile_count, stage as profile_stage
from .pcb_design_rules import project_sibling, read_netclasses
from .pcb_routing_engine import locate_binary, require_current, routing_timeout_s
from .pcb_timing_budget import board_delays, pair_review_budget

# The review vector's schemas and constants, next to the bridge that computes it.
ROUTE_QUALITY_SCHEMA = "pcb_route_quality.v1"
DIFF_PAIR_SCHEMA = "pcb_diff_pair_quality.v1"
DIFF_PAIR_TIERS = ("declared", "netclass", "name_convention")
PARALLEL_CRITERIA = ("fixed", "stackup_relative")

REVIEW_ENV = "KICAD_AUTO_ROUTING_REVIEW_BIN"
REVIEW_BUILD_HINT = "cargo build --release   (in the repository root)"


def review_binary_path() -> Path | None:
    return locate_binary("routing-review", REVIEW_ENV)


def require_review(context: str = "review") -> Path:
    """The ``routing-review`` binary, or ``ProviderUnavailable`` with the build command."""
    binary = review_binary_path()
    if binary is None:
        raise ProviderUnavailable(
            "routing-review",
            f"{context} requires the routing review binary, which is not built. "
            f"Build it with:  {REVIEW_BUILD_HINT}   (or point {REVIEW_ENV} at an existing binary)",
            reason_code="provider_missing")
    require_current("routing-review", binary, context)
    return binary


class _Client:
    """One line-delimited JSON-RPC session over a long-lived subprocess.

    A reader thread queues stdout lines and each write runs on a short-lived thread, so every
    request is bounded by the response timeout with plain pipes on every platform.
    """

    def __init__(self, binary: Path, response_timeout_s: float | None = None) -> None:
        self._proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._next_id = 0
        self._lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._read_lines, daemon=True).start()
        if response_timeout_s is None:
            response_timeout_s = routing_timeout_s()
        if response_timeout_s <= 0:
            raise ValueError("review response timeout must be positive")
        self._response_timeout_s = response_timeout_s

    def _read_lines(self) -> None:
        assert self._proc.stdout is not None
        for line in iter(self._proc.stdout.readline, b""):
            self._lines.put(line)
        self._lines.put(b"")  # end of stream

    def _abort(self) -> None:
        """Stop a review process that cannot complete a bounded request."""
        if self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _write_payload(self, payload: bytes, deadline: float) -> None:
        assert self._proc.stdin is not None
        stdin = self._proc.stdin
        failure: list[BaseException] = []

        def write() -> None:
            try:
                stdin.write(payload)
                stdin.flush()
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                failure.append(exc)

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        writer.join(max(0.0, deadline - time.monotonic()))
        if writer.is_alive():
            self._abort()
            raise ProviderUnavailable(
                "routing-review",
                f"routing-review request write timed out after {self._response_timeout_s:g}s")
        if failure:
            raise failure[0]

    def _read_response_line(self, deadline: float) -> bytes:
        try:
            line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            self._abort()
            raise ProviderUnavailable(
                "routing-review",
                f"routing-review response timed out after {self._response_timeout_s:g}s"
            ) from None
        if not line:
            raise ProviderUnavailable(
                "routing-review", "routing-review closed its stdout")
        return line.rstrip(b"\n")

    def call(self, method: str, params: dict[str, Any],
             preencoded: dict[str, str] | None = None) -> dict[str, Any]:
        """Send one request.  ``preencoded`` maps extra param names to JSON text that is
        spliced in verbatim, so a large value shared by N requests (a board graph) is
        serialized once rather than N times."""
        profile_count("review_request")
        with profile_stage("routing_review"):
            return self._call(method, params, preencoded)

    def _call(self, method: str, params: dict[str, Any],
              preencoded: dict[str, str] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        deadline = time.monotonic() + self._response_timeout_s
        if preencoded:
            body = json.dumps(params, separators=(",", ":"))
            spliced = ",".join(f"{json.dumps(key)}:{value}" for key, value in preencoded.items())
            body = "{" + spliced + ("," + body[1:] if body != "{}" else "}")
            encoded = (f'{{"id":{request_id},"method":{json.dumps(method)},"params":{body}}}'
                       "\n").encode("utf-8")
        else:
            payload = {"id": request_id, "method": method, "params": params}
            encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._write_payload(encoded, deadline)
        line = self._read_response_line(deadline)
        if not line:
            raise ProviderUnavailable(
                "routing-review", "routing-review closed its stdout")
        response = json.loads(line.decode("utf-8"))
        if response.get("id") != request_id:
            raise ProviderUnavailable(
                "routing-review", "routing-review response id mismatch")
        if "error" in response:
            error = response["error"]
            raise provider_error("routing-review",
                                 str((error.get("data") or {}).get("error_code") or "invalid_request"),
                                 f"routing-review {method}: {error.get('message', 'unknown error')}")
        return response.get("result") or {}

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._write_payload(
                    (json.dumps({"id": 0, "method": "shutdown"}) + "\n").encode("utf-8"),
                    time.monotonic() + 1.0,
                )
            except (BrokenPipeError, OSError, ProviderUnavailable):
                pass
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def __enter__(self) -> "_Client":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _review_client() -> _Client:
    return _Client(require_review())


#: Validation-error prefixes the review binary returns that the Python review API
#: raises as ``ValueError``.  The bridge translates those back so callers and
#: tests keep the documented exception contract.


def _review_call(method: str, request: dict[str, Any],
                 client: "_Client | None" = None,
                 preencoded: dict[str, str] | None = None) -> dict[str, Any]:
    """Call a read-only review method, translating validation errors to ValueError.

    ``client`` reuses an open session (one process for N requests); without it the call
    spawns and closes its own process.
    """
    if client is not None:
        return client.call(method, request, preencoded)
    with _review_client() as owned:
        return owned.call(method, request)


# ---------------------------------------------------------------------------
# Scoring surface.  Each call reads the board graph once and hands it to the review binary;
# there is no Python implementation.
# ---------------------------------------------------------------------------


def _drop_none(params: dict[str, Any]) -> dict[str, Any]:
    """Omit unset optionals so the Rust decoder applies its own defaults."""
    return {key: value for key, value in params.items() if value is not None}


def evaluate_candidate(board_graph: dict[str, Any], operations: list[dict[str, Any]],
                       net_pad_groups: list[list[str]],
                       style_profile: dict[str, Any] | None = None,
                       verify_connectivity: bool = True,
                       **quality_options: Any) -> dict[str, Any]:
    """Score one routed candidate: connectivity gate plus
    review vector, computed on the in-memory projection of ``operations`` onto
    ``board_graph``."""
    request = {
        "board_graph": board_graph, "operations": operations,
        "net_pad_groups": net_pad_groups, "style_profile": style_profile,
        "verify_connectivity": verify_connectivity,
        **_drop_none(quality_options),
    }
    with _review_client() as client:
        return client.call("evaluate_candidate", request)


def _stackup_entries(board: Path) -> tuple[str, list[dict[str, Any]] | None]:
    """Extract the board's raw stackup ``(name, kind, thickness)`` entries.

    Returns ``(status, entries)`` where status is ``absent`` (no stackup
    section), ``unreadable`` (file parse failure) or ``read``.  This is pure
    file parsing (the review binary does not read ``.kicad_pcb`` files); the
    stackup-relative *window derivation* happens in the review binary.
    """
    try:
        root = load_board(board)
    except (OSError, ValueError):
        return "unreadable", None
    setup = _child(root, "setup")
    stackup = _child(setup, "stackup") if setup else None
    if stackup is None:
        return "absent", None
    entries: list[dict[str, Any]] = []
    for layer in _children(stackup, "layer"):
        name = str(layer[1]) if len(layer) > 1 else ""
        kind = str(_atom(layer, "type")).lower()
        thickness = _number(_atom(layer, "thickness")) \
            if _child(layer, "thickness") is not None else None
        entries.append({"name": name, "kind": kind, "thickness_mm": thickness})
    return "read", entries


def board_style_gate(graph: dict[str, Any]) -> dict[str, Any]:
    """All failing segments and junctions under the hard board-wide angle contract."""
    return _review_call("board_style_gate", {"board_graph": graph})


def evaluate_route_quality(
    board: Path, style_profile: dict[str, Any] | None = None,
    nets: list[int] | None = None,
    fragment_threshold_mm: float = 0.5,
    parallel_min_overlap_mm: float = 2.0,
    length_ratio_threshold: float = 1.6,
    exempt_differential_pairs: bool = True,
    differential_pairs: list[list[int]] | None = None,
    parallel_criterion: str = "fixed",
    parallel_height_multiplier: float = 2.0,
) -> dict[str, Any]:
    """Score one routed board and explain the score through registered factors."""
    require_review("route quality evaluation")
    compiled = compile_style_profile(style_profile) if style_profile is not None \
        else compile_style_profile()
    stackup_status = "not_requested"
    stackup_entries = None
    if parallel_criterion == "stackup_relative":
        stackup_status, stackup_entries = _stackup_entries(board)
    request = {
        "board_graph": read_pcb_graph(Path(board)), "style_profile": compiled,
        "nets": nets, "fragment_threshold_mm": fragment_threshold_mm,
        "parallel_min_overlap_mm": parallel_min_overlap_mm,
        "length_ratio_threshold": length_ratio_threshold,
        "exempt_differential_pairs": exempt_differential_pairs,
        "differential_pairs": differential_pairs,
        "parallel_criterion": parallel_criterion,
        "parallel_height_multiplier": parallel_height_multiplier,
        "stackup_entries": stackup_entries,
        "stackup_status": stackup_status,
        "profile_applied": style_profile is not None,
    }
    return _review_call("evaluate_route_quality", request)


def check_pad_connectivity(board: Path, start_pad_id: str, end_pad_id: str,
                           layer: str | None = None,
                           operations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Verify same-net target pads are joined by tracks, arc tracks and via spans."""
    require_review("pad connectivity check")
    request = {
        "board_graph": read_pcb_graph(Path(board)),
        "start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
        "layer": layer,
        "operations": operations or [],
    }
    return _review_call("check_connectivity", request)


def check_pad_connectivity_many(board: Path, pairs: list[tuple[str, str]],
                                layer: str | None = None,
                                operations: list[dict[str, Any]] | None = None,
                                board_graph: dict[str, Any] | None = None,
                                ) -> list[dict[str, Any]]:
    """:func:`check_pad_connectivity` for N pad pairs over one board state.

    The board is parsed once (or ``board_graph`` is used as given) and every check runs in one
    review session, instead of one parse plus one process spawn per pair.  Returns the same
    per-pair result dicts, in ``pairs`` order.
    """
    pairs = [(str(start), str(end)) for start, end in pairs]
    if not pairs:
        return []
    require_review("pad connectivity check")
    graph = board_graph if board_graph is not None else read_pcb_graph(Path(board))
    shared = {"board_graph": json.dumps(graph, separators=(",", ":"))}
    shared_operations = operations or []
    results: list[dict[str, Any]] = []
    with _review_client() as client:
        for start_pad_id, end_pad_id in pairs:
            request = {"start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
                       "layer": layer, "operations": shared_operations}
            results.append(_review_call("check_connectivity", request, client=client,
                                        preencoded=shared))
    return results


def evaluate_differential_pairs(
    board: Path, declared_pairs: list[dict[str, Any]] | None = None,
    project_path: Path | None = None, design_rules_path: Path | None = None,
    nets: list[int] | None = None, sample_step_mm: float = 0.1,
    coupling_window_mm: float | None = None,
    assumed_max_skew_mm: float = 1.0,
    assumed_uncoupled_span_mm: float = 5.0,
) -> dict[str, Any]:
    """Identify the board's differential pairs and review each one's geometry.

    A declared pair's skew is judged in time against its profile's ``skew.timing``
    (``pcb_timing_budget``); ``assumed_max_skew_mm`` only observes an undeclared pair."""
    require_review("differential-pair evaluation")
    board = Path(board)
    if declared_pairs:
        delays = board_delays(board)
        declared_pairs = [{**entry, "skew_budget": pair_review_budget(entry["profile"], delays)}
                          for entry in declared_pairs]
    project = Path(project_path).expanduser().resolve() if project_path is not None \
        else project_sibling(board, ".kicad_pro")
    dru_path = Path(design_rules_path).expanduser().resolve() if design_rules_path is not None \
        else project_sibling(board, ".kicad_dru")
    netclasses = read_netclasses(project)
    dru_text = None
    if dru_path is not None:
        try:
            dru_text = dru_path.read_text(encoding="utf-8")
        except OSError:
            dru_text = None
    request = {
        "board_graph": read_pcb_graph(board),
        "declared_pairs": declared_pairs or [],
        "netclasses": netclasses,
        "dru_text": dru_text,
        "dru_path": str(dru_path) if dru_path is not None else None,
        "nets": nets,
        "sample_step_mm": sample_step_mm,
        "coupling_window_mm": coupling_window_mm,
        "assumed_max_skew_mm": assumed_max_skew_mm,
        "assumed_uncoupled_span_mm": assumed_uncoupled_span_mm,
    }
    return _review_call("evaluate_differential_pairs", request)
