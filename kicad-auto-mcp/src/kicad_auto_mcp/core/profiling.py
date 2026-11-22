"""Local-only performance records for material MCP calls.

Profiles are deliberately written outside MCP responses and workflow/review artifacts.  They are
diagnostic data for a person investigating latency, never evidence to inject into an AI review.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import functools
import hashlib
import inspect
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar
from .hash_utils import file_sha256


_STARTED_AT = time.perf_counter()
_CURRENT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "kicad_auto_mcp_profile", default=None,
)
_STAGE_KEYS = ("parse", "library_index", "write", "kicad_cli", "routing_review")
#: Event counters every record carries.  ``graph_parse`` counts real board parses and
#: ``graph_cache_hit`` the parses the in-process graph cache avoided, so a call that re-reads
#: the same board N times is visible in the profile instead of hiding inside ``total``.
_COUNTER_KEYS = ("graph_parse", "graph_cache_hit", "review_request")
F = TypeVar("F", bound=Callable[..., Any])


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


# One JSONL file accumulates every run against a project, so a record has to say which server
# process wrote it.  Without that, timing windows have to be guessed from timestamps and calls from
# unrelated sessions silently join the sample.
_SERVER_SESSION_ID = uuid.uuid4().hex
_SERVER_STARTED_AT = _utc_now()
_SERVER_PID = os.getpid()
_RUN_CONTEXT_CACHE: dict[str, tuple[int, dict[str, str]]] = {}

# A single server process serves many agent sessions, so its own id cannot separate them.  A client
# that knows its session sets this; the value is opaque here and is recorded verbatim.
_CLIENT_SESSION_ENV = "KICAD_AUTO_MCP_SESSION_ID"


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str,
                              sort_keys=True, separators=(",", ":")).encode())
    except (TypeError, ValueError):
        return 0


def _input_size(arguments: dict[str, Any]) -> dict[str, int]:
    collections = 0
    items = 0
    for value in arguments.values():
        if isinstance(value, (list, tuple, dict)):
            collections += 1
            items += len(value)
    return {"request_bytes": _json_size(arguments), "collection_count": collections,
            "collection_items": items, "operation_count": len(arguments.get("operations", []))
            if isinstance(arguments.get("operations"), list) else 0}


def _path_from_arguments(arguments: dict[str, Any]) -> Path | None:
    for key in ("schematic_path", "board_path", "project_path", "workspace_path", "project_dir"):
        value = arguments.get(key)
        if not isinstance(value, (str, Path)) or not str(value):
            continue
        path = Path(value).expanduser().resolve()
        return path.parent if path.suffix else path
    return None


def _newest_json(directory: Path) -> dict[str, Any] | None:
    newest: tuple[int, dict[str, Any]] | None = None
    try:
        candidates = list(directory.glob("*.json"))
    except OSError:
        return None
    for candidate in candidates:
        try:
            mtime = candidate.stat().st_mtime_ns
            if newest is not None and mtime <= newest[0]:
                continue
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(loaded, dict):
            newest = (mtime, loaded)
    return None if newest is None else newest[1]


def _read_run_context(root: Path) -> dict[str, str]:
    """Read the run identity the project itself records, for a call that carries no ids."""
    found: dict[str, str] = {}
    workflow = _newest_json(root / ".kicad-auto" / "generation-workflows")
    for key in ("workflow_id", "generation_id", "phase", "status"):
        value = (workflow or {}).get(key)
        if isinstance(value, str) and value:
            found["workflow_status" if key == "status" else key] = value
    try:
        manifest = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        manifest = None
    if isinstance(manifest, dict):
        # A PCB generation workspace is addressed by its directory, which is its durable id.
        found.setdefault("workspace_id", root.name)
        generation_id = manifest.get("generation_id")
        if isinstance(generation_id, str) and generation_id:
            found["generation_id"] = generation_id
    return found


def _run_context(root: Path | None) -> dict[str, str]:
    """Cache the derived run identity against the state directory's own mtime."""
    if root is None:
        return {}
    try:
        stamp = (root / ".kicad-auto" / "generation-workflows").stat().st_mtime_ns
    except OSError:
        stamp = 0
    try:
        stamp += (root / "workspace.json").stat().st_mtime_ns
    except OSError:
        pass
    key = str(root)
    cached = _RUN_CONTEXT_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    context = _read_run_context(root)
    _RUN_CONTEXT_CACHE[key] = (stamp, context)
    return context


def _correlation(arguments: dict[str, Any], project_root: Path | None) -> dict[str, str]:
    """Bind a record to the run it belongs to, without copying any secret token value.

    Most calls in a run carry no run id at all -- search_footprints and resolve_footprints_batch
    take a project path and nothing else -- so a record built only from arguments could not be
    attributed to the generation it served, and calls from unrelated runs against the same project
    joined one undifferentiated sample.  The project's own workflow state supplies the identity the
    arguments omit; an explicit argument always wins over it.
    """
    found: dict[str, str] = dict(_run_context(project_root))
    for key in ("generation_id", "analysis_id", "workspace_id", "receipt_id", "operation_id",
                "contract_receipt_id", "resolution_id", "block_id"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            found[key] = value
    token = arguments.get("phase_token")
    if isinstance(token, str) and token:
        found["phase_token_digest"] = hashlib.sha256(token.encode()).hexdigest()[:16]
    return found


def _snapshot_hash(arguments: dict[str, Any]) -> str | None:
    for key in ("schematic_path", "board_path"):
        value = arguments.get(key)
        if not isinstance(value, (str, Path)):
            continue
        path = Path(value).expanduser()
        try:
            return file_sha256(path)
        except OSError:
            return None
    return None


def _profile_path(project_root: Path | None) -> Path:
    if project_root is not None:
        return project_root / ".kicad-auto" / "profiling" / "mcp-calls.jsonl"
    return Path(tempfile.gettempdir()) / "kicad-auto-mcp" / "profiling" / "mcp-calls.jsonl"


def append_profile(project_root: Path | None, record: dict[str, Any]) -> Path:
    """Append one compact local diagnostic record without placing it in an MCP result."""
    target = _profile_path(project_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, encoded)
    finally:
        os.close(descriptor)
    return target


@contextmanager
def stage(name: str) -> Iterator[None]:
    """Accumulate a nested implementation stage when a material MCP call is active."""
    active = _CURRENT.get()
    if active is None or name not in _STAGE_KEYS:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        active["durations_ms"][name] += round((time.perf_counter() - started) * 1000, 3)


def count(name: str, amount: int = 1) -> None:
    """Increment a per-call event counter when a material MCP call is active."""
    active = _CURRENT.get()
    if active is None or name not in _COUNTER_KEYS:
        return
    counters = active.setdefault("counters", {key: 0 for key in _COUNTER_KEYS})
    counters[name] = counters.get(name, 0) + amount


def mark_cache_hit(hit: bool) -> None:
    """Record a hit *or a miss* on a cache this call actually consults.

    A tool that has no cache must not call this: leaving ``cache_hit`` null is what separates
    "not applicable" from "looked and missed".
    """
    active = _CURRENT.get()
    if active is not None:
        active["cache_hit"] = bool(hit)


def _result_cache_hit(result: Any, default: bool | None) -> bool | None:
    if hasattr(result, "model_dump"):
        result = result.model_dump()
    if not isinstance(result, dict):
        return default
    if isinstance(result.get("cache_hit"), bool):
        return result["cache_hit"]
    return default


#: A ``success: false`` result whose ``status`` is one of these is a *partial* outcome, not an
#: error: copper was committed and the call returned exactly what it was asked for.  Recording it
#: as ``error`` made every success-rate figure derived from these records wrong -- the negotiated
#: router's salvage pass, which is a designed-for path, counted as a failed call.
_PARTIAL_STATUSES = frozenset({"partially_routed", "partial"})

#: An apply its policy refused (nothing written): a designed verdict about the candidate, not a
#: crash, so it gets its own ``application_status`` instead of poisoning every success rate
#: derived from these records as ``error``.
_REJECTED_CODES = frozenset({"topology_changed", "validation_rejected", "validation_unavailable"})
_CANCELED_CODES = frozenset({"operation_canceled", "operation_timeout"})


def _application_diagnostics(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump"):
        result = result.model_dump()
    if not isinstance(result, dict):
        return {"application_status": "ok"}
    application_ok = result.get("success") is not False
    status = result.get("status")
    # A committed partial apply is ``success: true`` with ``complete: false``, and a partial plan
    # says ``status: partially_routed``: both are partial outcomes, not an ``ok``.
    partial = (str(status) in _PARTIAL_STATUSES
               or (result.get("applied") is True and result.get("complete") is False)
               or (not application_ok and result.get("partial") is True))
    rejected = not application_ok and not partial and result.get("error_code") in _REJECTED_CODES
    diagnostics: dict[str, Any] = {
        "application_status": "partial" if partial else (
            "ok" if application_ok else ("rejected" if rejected else "error")),
    }
    if rejected:
        diagnostics["result_status"] = str(result["error_code"])
    if partial:
        diagnostics["partial_outcome"] = True
        if isinstance(status, str):
            diagnostics["result_status"] = status
    if isinstance(result.get("operation_id"), str):
        diagnostics["operation_id"] = result["operation_id"]
    if isinstance(result.get("operation_status"), str):
        diagnostics["operation_status"] = result["operation_status"]
    if isinstance(result.get("abort_reason"), str):
        diagnostics["abort_reason"] = result["abort_reason"]
    if result.get("status") == "canceled" or result.get("operation_status") == "canceled" \
            or result.get("error_code") in _CANCELED_CODES:
        diagnostics["application_status"] = "canceled"
        diagnostics["operation_aborted"] = True
    if not application_ok and not partial and not rejected:
        # A planner verdict or a refused apply (``status: constraint_not_met`` /
        # ``not_applied``) is a returned answer, not a crash; without a code it was
        # indistinguishable from one in the profile.  Fall back to the result's own status,
        # then its failure_kind, and only then to a generic marker -- never null.
        failure_kind = result.get("failure_kind")
        diagnostics["error_code"] = result.get("error_code") or result.get("reason") or (
            result.get("error", {}).get("code")
            if isinstance(result.get("error"), dict) else None
        ) or (result.get("error") if isinstance(result.get("error"), str) else None) or (
            status if isinstance(status, str) and status else None
        ) or (
            failure_kind if isinstance(failure_kind, str) and failure_kind not in {"", "none"}
            else None
        ) or "unspecified_failure"
        if isinstance(status, str) and status:
            diagnostics["result_status"] = status
        diagnostics["json_pointer"] = result.get("json_pointer") or (
            result.get("error", {}).get("json_pointer")
            if isinstance(result.get("error"), dict) else None
        )
        diagnostics = {key: value for key, value in diagnostics.items() if value is not None}
    return diagnostics


def instrument_material_tool(fn: F) -> F:
    """Wrap every registered KiCad operation except metadata-only server discovery."""
    if fn.__name__ in {"server_info", "get_tool_input_schema"}:
        return fn
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind_partial(*args, **kwargs)
        arguments = dict(bound.arguments)
        project_root = _path_from_arguments(arguments)
        request_id = os.environ.pop("KICAD_AUTO_MCP_PROFILE_REQUEST_ID", None) or uuid.uuid4().hex
        try:
            retry_count = int(arguments.get("retry_count", 0) or 0)
        except (TypeError, ValueError):
            retry_count = 0
        record: dict[str, Any] = {
            "schema_version": "kicad_auto_mcp_profile.v4",
            "source": "server",
            "recorded_at": _utc_now(),
            "server_session_id": _SERVER_SESSION_ID,
            "server_started_at": _SERVER_STARTED_AT,
            "server_pid": _SERVER_PID,
            "client_session_id": os.environ.get(_CLIENT_SESSION_ENV) or None,
            "correlation": _correlation(arguments, project_root),
            "request_id": request_id,
            "snapshot_hash": _snapshot_hash(arguments),
            "api": fn.__name__,
            "input_size": _input_size(arguments),
            "cold_start": not bool(getattr(wrapped, "_has_run", False)),
            "startup_mode": "cold" if not bool(getattr(wrapped, "_has_run", False)) else "warm",
            "server_uptime_ms": round((time.perf_counter() - _STARTED_AT) * 1000, 3),
            "durations_ms": {key: 0.0 for key in _STAGE_KEYS},
            "counters": {key: 0 for key in _COUNTER_KEYS},
            # null, not False: only the tools that own a cache call mark_cache_hit(), so a
            # blanket False made every uninstrumented call -- the whole routing surface, which
            # has no cache at all -- read as "cache missed" instead of "not applicable".
            "cache_hit": None,
            "retry_count": retry_count,
        }
        started = time.perf_counter()
        token = _CURRENT.set(record)
        try:
            result = fn(*args, **kwargs)
            record["transport_status"] = "ok"
            record.update(_application_diagnostics(result))
            record["cache_hit"] = _result_cache_hit(result, record["cache_hit"])
            return result
        except Exception as exc:
            record["transport_status"] = "error"
            record["application_status"] = "not_returned"
            record["error_type"] = type(exc).__name__
            raise
        finally:
            _CURRENT.reset(token)
            record["total_ms"] = round((time.perf_counter() - started) * 1000, 3)
            record["durations_ms"]["total"] = record["total_ms"]
            record["graph_parse_count"] = record["counters"]["graph_parse"]
            if not record["correlation"]:
                # The call that opens a workflow runs before that workflow's state exists, so the
                # record that would otherwise be the run's only unattributed one reads it after.
                record["correlation"] = _correlation(arguments, project_root)
            try:
                append_profile(project_root, record)
            except OSError:
                # Diagnostics must not turn an otherwise valid MCP call into an error.
                pass
            setattr(wrapped, "_has_run", True)

    return wrapped  # type: ignore[return-value]
