"""Project design rules and netclass resolution from a board's sibling ``.kicad_pro``.

Every routing, placement and fabrication path that needs a clearance, a track width, a
hole rule or a netclass assignment reads it through this module, so the project file
is parsed one way everywhere.  The kicad-auto courtyard clearance rules of the ``.kicad_dru``
(``local_clearance_regions``) are read here too.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from ..core.drc_custom_rules import form_end
from ..core.errors import KicadAutoError
from ..core.fileio import load_project_document, project_rules_document
from ..core.geometry import polygon_points
from ..core.hash_utils import canonical_json_sha256, file_sha256, sha256_hex
from .pcb_board import read_pcb_graph
from .pcb_net_selection import resolve_net_references


def project_sibling(board: Path, suffix: str) -> Path | None:
    """The board's project/design-rules file: the same basename, which is the only file KiCad
    (and so kicad-cli DRC) pairs with the board."""
    direct = board.with_suffix(suffix)
    return direct if direct.is_file() else None


def copy_board_with_rules(board: Path, target: Path) -> Path:
    """Copy ``board`` to ``target`` with its ``.kicad_pro`` and ``.kicad_dru``.

    A scratch board without them silently loses the project's netclasses, hole rules and
    fine-via nets: every planner run on it resolves those from files beside the board.
    """
    shutil.copy2(board, target)
    for suffix in (".kicad_pro", ".kicad_dru"):
        source = project_sibling(Path(board), suffix)
        if source is not None:
            shutil.copy2(source, Path(target).with_suffix(suffix))
    return Path(target)


def project_design_settings(document: dict[str, Any]) -> dict[str, Any]:
    """``board.design_settings`` of a project document (empty when absent)."""
    board = document.get("board")
    settings = board.get("design_settings") if isinstance(board, dict) else None
    return settings if isinstance(settings, dict) else {}


def project_net_settings(document: dict[str, Any]) -> dict[str, Any]:
    """``net_settings``, which KiCad writes at the top level of the project (empty when absent)."""
    settings = document.get("net_settings")
    return settings if isinstance(settings, dict) else {}


def read_netclasses(project: Path | None) -> dict[str, Any]:
    """Read a ``.kicad_pro`` design-rules subset (netclass definitions and net
    assignments) from the JSON file.  Pure file I/O; the netclass *logic* runs
    in the Rust sidecar."""
    if project is None:
        return {"status": "absent", "path": None, "classes": {},
                "assignments": {}, "patterns": []}
    try:
        document = load_project_document(project)
    except ValueError as exc:
        return {"status": "unreadable", "path": str(project), "reason": str(exc),
                "classes": {}, "assignments": {}, "patterns": []}
    net_settings = project_net_settings(document)
    classes = {str(item.get("name", "")): item
               for item in net_settings.get("classes", []) or []
               if isinstance(item, dict) and item.get("name")}
    raw_assignments = net_settings.get("netclass_assignments") or {}
    assignments: dict[str, str] = {}
    if isinstance(raw_assignments, dict):
        for net_name, value in raw_assignments.items():
            if isinstance(value, str):
                assignments[str(net_name)] = value
            elif isinstance(value, list) and value and isinstance(value[0], str):
                assignments[str(net_name)] = value[0]
    patterns = [{"pattern": str(item.get("pattern", "")), "netclass": str(item.get("netclass", ""))}
                for item in net_settings.get("netclass_patterns", []) or []
                if isinstance(item, dict) and item.get("pattern") and item.get("netclass")]
    return {"status": "read", "path": str(project), "classes": classes,
            "assignments": assignments, "patterns": patterns}


#: What a routing parameter falls back to when the project states no netclass.  These are the
#: historical hard-coded tool defaults, kept verbatim so a board with no ``.kicad_pro`` routes
#: exactly as it did before -- they are *not* recommendations, which is why the resolver reports
#: ``builtin_default`` as the source whenever it uses one.
ROUTING_BUILTIN_DEFAULTS: dict[str, float] = {
    "track_width_mm": 0.25,
    "clearance_mm": 0.25,
    "via_size_mm": 0.8,
    "via_drill_mm": 0.4,
}

#: The netclass key each routing parameter reads from ``net_settings.classes``.
_NETCLASS_KEYS: dict[str, str] = {
    "track_width_mm": "track_width",
    "clearance_mm": "clearance",
    "via_size_mm": "via_diameter",
    "via_drill_mm": "via_drill",
}


def board_design_rules(project: Path | None) -> dict[str, Any]:
    """Read ``board.design_settings.rules`` from a ``.kicad_pro`` project file.

    This is where fabrication rules that are *not* netclass parameters live --
    ``min_hole_to_hole``, ``min_hole_clearance``, ``min_via_diameter`` and friends.
    Absent/unreadable project falls back to an empty dict, so every caller gets a
    safe ``None`` lookup instead of raising.
    """
    if project is None:
        return {}
    try:
        rules = project_design_settings(load_project_document(project)).get("rules")
    except ValueError:
        return {}
    return rules if isinstance(rules, dict) else {}


def project_hole_rules(board: Path, project: Path | None = None) -> dict[str, float]:
    """Board Setup hole rules in mm; ``0.0`` when the project states none.

    * ``min_hole_to_hole_mm`` -- drill edge to drill edge, any nets;
    * ``min_hole_clearance_mm`` -- copper of another net to a drill edge (KiCad DRC
      ``hole_clearance``), independent of the copper clearance.
    """
    resolved = Path(project).expanduser().resolve() if project is not None \
        else project_sibling(Path(board), ".kicad_pro")
    rules = board_design_rules(resolved)

    def positive(key: str) -> float:
        value = rules.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return 0.0
        return float(value)

    return {"min_hole_to_hole_mm": positive("min_hole_to_hole"),
            "min_hole_clearance_mm": positive("min_hole_clearance")}


def drilled_keepout_mm(copper_radius_mm: float, drill_radius_mm: float, clearance_mm: float,
                       hole_clearance_mm: float) -> float:
    """How far another net's copper edge stays from a via's (or plated pad's) centre.

    The copper clearance binds the ring, ``min_hole_clearance`` binds the drill; with a
    thin ring (0.3/0.15 mm via: 0.075 mm) the drill term wins whenever the hole clearance
    exceeds the copper clearance by more than the ring.
    """
    return max(copper_radius_mm + clearance_mm, drill_radius_mm + hole_clearance_mm)


def default_netclass_of(netclasses: dict[str, Any]) -> dict[str, Any] | None:
    """The class a board-wide routing parameter inherits from: ``Default`` if present."""
    classes = netclasses.get("classes") or {}
    if not isinstance(classes, dict) or not classes:
        return None
    entry = classes.get("Default")
    if isinstance(entry, dict):
        return entry
    for name in sorted(classes):
        if isinstance(classes[name], dict):
            return classes[name]
    return None


def resolve_design_rules(board: Path, requested: dict[str, float | None],
                         project_path: Path | None = None) -> dict[str, Any]:
    """Resolve routing dimensions from the caller, then the project netclass, then constants.

    A router that hard-codes ``via_size_mm=0.8`` against a project whose netclass says 0.6 is a
    *silent* error: the board's ``min_via_diameter`` is a floor, not a ceiling, so an oversized
    via passes DRC and ships.  This is the single place that decides the number, and it always
    reports which of the three tiers produced it so the choice is auditable rather than assumed.

    ``requested`` maps a parameter name in :data:`ROUTING_BUILTIN_DEFAULTS` to the caller's value
    or ``None``.  An explicitly supplied value always wins -- netclass never overrides a caller,
    which is what keeps this backward compatible with every existing call site.
    """
    project = Path(project_path).expanduser().resolve() if project_path is not None \
        else project_sibling(Path(board), ".kicad_pro")
    netclasses = read_netclasses(project)
    entry = default_netclass_of(netclasses)
    values: dict[str, float] = {}
    sources: dict[str, str] = {}
    for name, fallback in ROUTING_BUILTIN_DEFAULTS.items():
        if name not in requested:
            continue
        supplied = requested[name]
        if supplied is not None:
            values[name] = float(supplied)
            sources[name] = "explicit"
            continue
        candidate = (entry or {}).get(_NETCLASS_KEYS[name])
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool) and candidate > 0:
            values[name] = float(candidate)
            sources[name] = "project_netclass"
            continue
        values[name] = fallback
        sources[name] = "builtin_default"
    return {
        "values": values,
        "sources": sources,
        "netclass_name": str((entry or {}).get("name", "")) or None,
        "netclass_status": netclasses.get("status"),
        "project_path": netclasses.get("path"),
    }


# ---------------------------------------------------------------------------
# Per-net track widths from the project netclass (auto netclass assignment).
#
# ``net_track_widths_mm`` lets a caller give a power net a wider track than the
# scalar ``track_width_mm``.  Until now that required the caller to know the
# board's net codes and pass the dict explicitly; the feature below makes the
# same thing happen *automatically* when the caller passes nothing: every board
# net is resolved to its netclass and a net whose class states a track width
# different from the scalar is emitted as ``{str(net_code): width}``.  The
# resolution is strictly additive -- nets at the scalar width, nets in no class,
# classes with no usable width, and a missing or unreadable ``.kicad_pro`` all
# produce no entry and fall back to the scalar, so an existing route never
# changes unless the project actually says a net is wider.
# ---------------------------------------------------------------------------


def _fnmatch(pattern: str, name: str) -> bool:
    """KiCad netclass-pattern wildcard match: ``*`` any run, ``?`` one character.

    This is a direct transliteration of the sidecar's ``fnmatch``
    (``diff_pair_quality.rs``), so the per-net width resolver and the diff-pair
    netclass tier can never disagree about which nets a ``netclass_patterns``
    entry assigns.
    """
    rows: list[list[bool]] = []
    first = [False] * (len(name) + 1)
    first[0] = True
    rows.append(first)
    for pc in pattern:
        row = [False] * (len(name) + 1)
        previous = rows[-1]
        if pc == "*":
            row[0] = previous[0]
            for j in range(1, len(name) + 1):
                row[j] = previous[j] or row[j - 1]
        else:
            for j in range(1, len(name) + 1):
                if (pc == "?" or pc == name[j - 1]) and previous[j - 1]:
                    row[j] = True
        rows.append(row)
    return rows[-1][len(name)]


def _netclass_name_for_net(net_name: str, netclasses: dict[str, Any]) -> str | None:
    """Resolve one net to its netclass, in the sidecar's ``netclass_of`` order.

    KiCad's assignment semantics, in priority order: an explicit
    ``netclass_assignments`` entry for the net name wins; otherwise the first
    ``netclass_patterns`` glob whose pattern matches the net name; otherwise the
    ``Default`` class when the project defines one.  This is deliberately the
    same order the Rust sidecar applies (``diff_pair_quality.rs``
    ``netclass_of``), because the width resolver and the diff-pair reviewer must
    agree about which class a net belongs to.
    """
    assignments = netclasses.get("assignments") or {}
    assigned = assignments.get(net_name)
    if isinstance(assigned, str) and assigned:
        return assigned
    for item in netclasses.get("patterns") or []:
        pattern = str(item.get("pattern") or "")
        if _fnmatch(pattern, net_name):
            return str(item.get("netclass") or "")
    classes = netclasses.get("classes") or {}
    if isinstance(classes, dict) and "Default" in classes:
        return "Default"
    return None


#: Env var that relocates (or, when empty/off/false, disables) the per-net width cache.
_NETCLASS_WIDTH_CACHE_ENV = "KICAD_AUTO_NETCLASS_WIDTH_CACHE"
# v2: every net in the board's net table is resolved, not only nets with a pad.
_NETCLASS_WIDTH_CACHE_SCHEMA = "netclass_width_cache.v2"


def _netclass_width_cache_root() -> Path | None:
    """Locate the cross-process per-net-width cache, or None when switched off.

    Mirrors ``library._index_cache_root``: an explicit env value wins, the
    sentinel off-words turn it off, and the default lives under
    ``~/.kicad-auto/cache/``.  Defaulting to on with a self-auditing re-hash
    every read (rather than a manual opt-in) is the project's preferred posture
    for a cache that can never serve stale data.
    """
    configured = os.environ.get(_NETCLASS_WIDTH_CACHE_ENV)
    if configured is not None:
        stripped = configured.strip()
        if not stripped or stripped.casefold() in {"0", "off", "false", "none"}:
            return None
        return Path(stripped).expanduser()
    return Path.home() / ".kicad-auto" / "cache" / "netclass-width"


def _netclass_width_cache_path(board_sha256: str, project_sha256: str) -> Path | None:
    """File path for one board/project resolution, or None when caching is off."""
    root = _netclass_width_cache_root()
    if root is None:
        return None
    digest = sha256_hex(f"{board_sha256}\0{project_sha256}".encode())[:32]
    return root / f"netclass-width-{digest}.json"


def _load_netclass_width_cache(board_sha256: str, project_sha256: str) -> dict[str, Any] | None:
    """Reuse a cross-process per-net resolution for this exact board/project pair.

    The payload is keyed by the SHA-256 of both the ``.kicad_pcb`` and the
    ``.kicad_pro``, and every read re-hashes both files, so a board or netclass
    edit rebuilds instead of serving stale widths.  Any mismatch, corruption or
    unreadable file reads as a miss and the caller rebuilds.
    """
    path = _netclass_width_cache_path(board_sha256, project_sha256)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != _NETCLASS_WIDTH_CACHE_SCHEMA
            or payload.get("board_sha256") != board_sha256
            or payload.get("project_sha256") != project_sha256):
        return None
    nets = payload.get("nets")
    return nets if isinstance(nets, dict) else None


def _store_netclass_width_cache(board_sha256: str, project_sha256: str,
                                nets: dict[str, Any]) -> None:
    """Best-effort atomic write; a read-only or full cache must never break routing."""
    path = _netclass_width_cache_path(board_sha256, project_sha256)
    if path is None:
        return
    payload = {
        "schema_version": _NETCLASS_WIDTH_CACHE_SCHEMA,
        "board_sha256": board_sha256, "project_sha256": project_sha256,
        "nets": nets,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def _resolve_per_net_widths(by_name: dict[str, int], netclasses: dict[str, Any]) -> dict[str, Any]:
    """Map every board net to its netclass track width, independent of the scalar.

    ``width`` is ``None`` for a net with no netclass or a class that states no
    positive track width.  The "different from the scalar" decision is made at
    serve time, so the cached payload stays valid across scalar-width changes
    (including an explicit caller ``track_width_mm``).
    """
    classes = netclasses.get("classes") or {}
    resolved: dict[str, Any] = {}
    for net_name, code in by_name.items():
        class_name = _netclass_name_for_net(net_name, netclasses)
        entry: dict[str, Any] = {"name": net_name, "netclass": class_name, "width": None}
        if class_name is not None and isinstance(classes, dict):
            class_def = classes.get(class_name)
            if isinstance(class_def, dict):
                width = class_def.get(_NETCLASS_KEYS["track_width_mm"])
                if isinstance(width, (int, float)) and not isinstance(width, bool) and width > 0:
                    entry["width"] = float(width)
        resolved[str(code)] = entry
    return resolved


def _board_net_codes(graph: dict[str, Any]) -> dict[str, int]:
    """Every named net in the board's net table by name: a netclass binds a net's
    copper whether or not the net reaches a pad."""
    codes: dict[str, int] = {}
    for net in graph.get("objects", {}).get("nets", []) or []:
        name, code = net.get("name"), net.get("code")
        if isinstance(name, str) and name and isinstance(code, int) and code > 0:
            codes[name] = code
    return codes


def _per_net_netclass_entries(board: Path, project_path: Path | None = None
                              ) -> tuple[dict[str, Any], str, Path] | None:
    """Every board net's netclass entry (cached by board+project hash), or None without a project."""
    board = Path(board)
    project = Path(project_path).expanduser().resolve() if project_path is not None \
        else project_sibling(board, ".kicad_pro")
    if project is None:
        return None
    try:
        board_sha256 = file_sha256(board)
        project_sha256 = file_sha256(project)
    except OSError:
        return None
    root = _netclass_width_cache_root()
    nets = None if root is None else _load_netclass_width_cache(board_sha256, project_sha256)
    if nets is not None:
        return nets, "hit", project
    by_name = _board_net_codes(read_pcb_graph(board))
    nets = _resolve_per_net_widths(by_name, read_netclasses(project))
    if root is not None:
        _store_netclass_width_cache(board_sha256, project_sha256, nets)
    return nets, "disabled" if root is None else "rebuilt", project


def resolve_net_clearances(board: Path, scalar_clearance: float,
                           caller_net_clearances_mm: dict[str, float] | None,
                           project_path: Path | None = None) -> dict[str, Any]:
    """Resolve the per-net clearance map a routing call must honor.

    A netclass clearance is a hard rule KiCad DRC enforces, so -- unlike a track-width
    target -- it is never left to the caller to remember: every net whose class clearance
    exceeds ``scalar_clearance`` is emitted as ``{str(net_code): clearance}``.  A caller map
    may only tighten it; each named net keeps the larger of the two values.  Nets at or
    below the scalar produce no entry because the scalar already bounds them.
    """
    caller: dict[str, float] = {}
    named = [key for key in (caller_net_clearances_mm or {})
             if not (isinstance(key, int) or str(key).strip().isdigit())]
    references: dict[str, list[int]] = {}
    if named:
        # Keys may be codes, net names or globs (``/CSI_*``); the sidecar speaks codes only,
        # so a name used to be dropped silently and its rule never reached the router.
        references = resolve_net_references(read_pcb_graph(Path(board)), named)
    for key, value in (caller_net_clearances_mm or {}).items():
        for code in references.get(str(key), [key]):
            caller[str(code).strip()] = max(float(value), caller.get(str(code).strip(), float("-inf")))
    resolved = _per_net_netclass_entries(board, project_path)
    per_net: dict[str, float] = {}
    sample: dict[str, float] = {}
    if resolved is not None:
        nets, _cache, project = resolved
        classes = read_netclasses(project).get("classes") or {}
        for code, entry in nets.items():
            class_def = classes.get(entry.get("netclass")) if isinstance(classes, dict) else None
            value = class_def.get("clearance") if isinstance(class_def, dict) else None
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and float(value) > float(scalar_clearance) + 1e-9):
                per_net[str(code)] = float(value)
                sample[str(entry.get("name") or code)] = float(value)
    tightened_by_caller = 0
    for code, value in caller.items():
        if value > per_net.get(code, float("-inf")):
            per_net[code] = value
            tightened_by_caller += 1
    if caller and sample:
        source = "explicit+project_netclass"
    elif caller:
        source = "explicit"
    else:
        source = "project_netclass_per_net" if per_net else "none"
    return {
        "net_clearances_mm": per_net or None,
        "source": source,
        "resolved_net_count": len(per_net),
        "caller_tightened_count": tightened_by_caller,
        "sample": dict(sorted(sample.items())[:5]),
    }


def resolve_net_track_widths(board: Path, scalar_width: float,
                             caller_net_track_widths_mm: dict[str, float] | None,
                             project_path: Path | None = None) -> dict[str, Any]:
    """Resolve the per-net track-width map a routing call should pass to the sidecar.

    The board's nets are resolved to their netclass (explicit assignment, then
    ``netclass_patterns``, then Default, matching the sidecar's ``netclass_of``), and a net whose
    class states a positive ``track_width`` different from ``scalar_width`` is emitted as
    ``{str(net_code): width}``.  A caller ``net_track_widths_mm`` overrides exactly the nets it
    names -- by code, net name or glob, like ``net_clearances_mm`` -- and every other net keeps its
    netclass width.  Nets at the scalar width, nets in no class, classes with no usable width,
    and a missing or unreadable ``.kicad_pro`` produce no entry and fall back to the scalar.

    The board net-code/net-name map is the expensive input (``read_pcb_graph``
    parses the whole ``.kicad_pcb``), so the per-net resolution is cached on
    disk keyed by the board's and project's SHA-256.  Every read re-hashes both
    files and rebuilds on any mismatch, so stale widths are never served; a
    cache write failure degrades to resolving fresh each call.

    Returns ``net_track_widths_mm`` (the map for the sidecar, or None when
    nothing applies) plus audit fields: ``source`` (``explicit``,
    ``explicit+project_netclass``, ``project_netclass_per_net`` or ``none``),
    ``resolved_net_count``, ``caller_override_count``, ``cache`` (``hit`` / ``rebuilt`` /
    ``disabled`` / ``n/a``) and ``sample`` (a bounded net-name -> width sample).
    """
    board = Path(board)
    caller: dict[str, float] = {}
    if caller_net_track_widths_mm:
        # The sidecar speaks codes only; a name used to fail there as "not a net code".
        references = resolve_net_references(read_pcb_graph(board),
                                            list(caller_net_track_widths_mm))
        for key, value in caller_net_track_widths_mm.items():
            for code in references[str(key)]:
                caller[str(code)] = float(value)
    resolved = _per_net_netclass_entries(board, project_path)
    per_net: dict[str, float] = {}
    sample: dict[str, float] = {}
    cache = "n/a"
    if resolved is not None:
        nets, cache, _project = resolved
        for code, entry in nets.items():
            width = entry.get("width")
            if isinstance(width, (int, float)) and not isinstance(width, bool) \
                    and float(width) != float(scalar_width):
                per_net[str(code)] = float(width)
                sample[str(entry.get("name") or code)] = float(width)
    per_net.update(caller)
    if caller and sample:
        source = "explicit+project_netclass"
    elif caller:
        source = "explicit"
    else:
        source = "project_netclass_per_net" if per_net else "none"
    return {
        "net_track_widths_mm": per_net or None,
        "source": source,
        "resolved_net_count": len(per_net),
        "caller_override_count": len(caller),
        "cache": cache,
        "sample": dict(sorted(sample.items())[:5]),
    }

def design_rules_fingerprint(board: Path) -> str:
    """Digest of the rules a board is routed under: its project's ``net_settings`` and board
    ``design_settings`` plus its ``.kicad_dru``.  UI state KiCad rewrites on open is excluded, so
    only a rule change moves it."""
    project = project_sibling(board, ".kicad_pro")
    document = (project_rules_document(project) if project is not None else None) or {}
    dru = project_sibling(board, ".kicad_dru")
    return rules_fingerprint(document,
                             file_sha256(dru) if dru is not None and dru.is_file() else None)


def rules_fingerprint(document: dict[str, Any], dru_sha256: str | None) -> str:
    """``design_rules_fingerprint`` of a project document and ``.kicad_dru`` hash not yet on disk."""
    return canonical_json_sha256({
        "net_settings": document.get("net_settings"),
        "design_settings": (document.get("board") or {}).get("design_settings"),
        "kicad_dru": dru_sha256,
    })


# --- kicad-auto local clearance rules ------------------------------------------------------
# ``add_local_clearance_rule`` (``pcb_patch_macros``) writes courtyard-scoped clearance rules into
# the candidate ``.kicad_dru``; the router and the route responses read them back from here.

LOCAL_RULE_PREFIX = "kicad_auto_local_clearance"


def project_min_resolved_spokes(board: Path) -> int | None:
    """Board Setup ``min_resolved_spokes``: the thermal spoke count DRC requires per pad."""
    value = board_design_rules(project_sibling(board, ".kicad_pro")).get("min_resolved_spokes")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def project_min_clearance(board: Path) -> float | None:
    value = board_design_rules(project_sibling(board, ".kicad_pro")).get("min_clearance")
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def courtyard_polygons(footprint: dict[str, Any]) -> list[list[tuple[float, float]]]:
    envelope = (footprint.get("envelopes") or {}).get("courtyard") or {}
    if envelope.get("status") in {None, "absent"}:
        return []
    geometry = envelope.get("placed_geometry") or {}
    return [polygon_points(polygon) for polygon in geometry.get("polygons") or []
            if len(polygon) >= 3]


def local_rule_name(reference: str, layer: str | None) -> str:
    return f"{LOCAL_RULE_PREFIX}:{reference}" + (f":{layer}" if layer else "")


def _quoted(name: str, what: str) -> str:
    """``name`` as a KiCad rule-condition string literal; a quote in it cannot be expressed."""
    if "'" in name or '"' in name:
        raise ValueError(f"{what} {name!r} cannot be named in a KiCad rule condition")
    return f"'{name}'"


def local_rule_condition(reference: str, scope: dict[str, Any]) -> str:
    """The KiCad condition of a courtyard rule on ``reference`` with ``scope``.

    KiCad evaluates a condition for both item orders, so each form is symmetric:

    - ``{"net": N, "items": "zone"}``: N's zone fill against any item in the courtyard.
    - ``{"nets": [...]}``: two non-zone items (pad, track, via, arc) both in the courtyard, one of
      them on a listed net.
    """
    courtyard = _quoted(reference, "footprint")
    if scope.get("items") == "zone":
        net = _quoted(str(scope["net"]), "net")
        return (f"A.Type == 'Zone' && A.NetName == {net} && "
                f"B.intersectsCourtyard({courtyard})")
    nets = " || ".join(f"A.NetName == {_quoted(str(name), 'net')}"
                       for name in scope["nets"])
    return (f"A.Type != 'Zone' && B.Type != 'Zone' && ({nets}) && "
            f"A.intersectsCourtyard({courtyard}) && B.intersectsCourtyard({courtyard})")


_LOCAL_RULE_HEAD_RE = re.compile(
    r'\(rule\s+"(' + re.escape(LOCAL_RULE_PREFIX) + r':([^":]+)(?::([^"]+))?)"')
_LOCAL_MIN_RE = re.compile(r"\(constraint\s+clearance\s+\(min\s+([0-9.]+)mm\)\)")
_LOCAL_CONDITION_RE = re.compile(r'\(condition\s+"([^"]*)"\)')
_ZONE_SCOPE_RE = re.compile(
    r"A\.Type == 'Zone' && A\.NetName == '([^']*)' && B\.intersectsCourtyard\('([^']*)'\)")
_NETS_SCOPE_RE = re.compile(
    r"A\.Type != 'Zone' && B\.Type != 'Zone' && \(((?:A\.NetName == '[^']*'(?: \|\| )?)+)\) && "
    r"A\.intersectsCourtyard\('([^']*)'\) && B\.intersectsCourtyard\('([^']*)'\)")


def _rule_scope(name: str, reference: str, condition: str) -> dict[str, Any]:
    """The scope of one kicad-auto courtyard rule, from its condition.

    Only the two forms :func:`local_rule_condition` writes are read.  Any other condition, the
    earlier unscoped ``A.intersectsCourtyard(..) && B.intersectsCourtyard(..)`` among them,
    is refused: it replaced the netclass clearance of every item pair in the courtyard.
    """
    zone = _ZONE_SCOPE_RE.fullmatch(condition)
    if zone and zone.group(2) == reference:
        return {"net": zone.group(1), "items": "zone"}
    nets = _NETS_SCOPE_RE.fullmatch(condition)
    if nets and nets.group(2) == nets.group(3) == reference:
        return {"nets": re.findall(r"A\.NetName == '([^']*)'", nets.group(1))}
    raise KicadAutoError(
        "local_clearance_rule_unscoped",
        f"the .kicad_dru rule {name} has no zone or net scope; write it again with "
        "add_local_clearance_rule and a scope, which replaces it", rule=name,
        condition=condition)


def local_clearance_rules(board: Path) -> list[dict[str, Any]]:
    """The kicad-auto courtyard clearance rules of ``board``'s ``.kicad_dru``.

    One ``{"rule", "footprint", "layers" (null = all copper), "clearance_mm", "scope"}`` per
    footprint, ``scope`` as :func:`local_rule_condition` takes it, so a router applies the
    region to exactly the item pairs DRC does.  A rule without a scope is refused
    (``local_clearance_rule_unscoped``).  :func:`clearance_regions_on` places them on a
    board's courtyards.
    """
    dru = Path(board).with_suffix(".kicad_dru")
    if not dru.is_file():
        return []
    text = dru.read_text(encoding="utf-8")
    rules: dict[str, dict[str, Any]] = {}
    for head in _LOCAL_RULE_HEAD_RE.finditer(text):
        name, reference, layer = head.group(1), head.group(2), head.group(3)
        body = text[head.start():form_end(text, head.start())]
        condition = _LOCAL_CONDITION_RE.search(body)
        rule = rules.setdefault(reference, {
            "rule": local_rule_name(reference, None), "footprint": reference, "layers": [],
            "clearance_mm": float(_LOCAL_MIN_RE.search(body).group(1)),
            "scope": _rule_scope(name, reference, condition.group(1) if condition else ""),
        })
        if layer is None:
            rule["layers"] = None
        elif rule["layers"] is not None:
            rule["layers"].append(layer)
    return list(rules.values())


_RULE_HEAD_RE = re.compile(r'\(rule\s+"([^"]*)"')
_CONSTRAINT_RE = re.compile(r'\(constraint\s+([a-z_]+)')


def unmodelled_dru_rules(board: Path) -> list[dict[str, Any]]:
    """The ``.kicad_dru`` rules kicad-auto did not write, which the rules model cannot express.

    The routing engine models netclass clearances and kicad-auto's own courtyard rules; a
    hand-written custom rule is enforced by KiCad DRC only.  Each is reported by name with its
    constraint kinds, so a DRC finding it causes is a known model gap, never a silent one.
    """
    dru = Path(board).with_suffix(".kicad_dru")
    if not dru.is_file():
        return []
    text = dru.read_text(encoding="utf-8")
    heads = list(_RULE_HEAD_RE.finditer(text))
    rules = []
    for index, head in enumerate(heads):
        if head.group(1).startswith("kicad_auto"):
            continue
        body = text[head.end():heads[index + 1].start() if index + 1 < len(heads) else len(text)]
        rules.append({"rule": head.group(1),
                      "constraints": sorted(set(_CONSTRAINT_RE.findall(body)))})
    return rules


def clearance_regions_on(rules: list[dict[str, Any]], graph: dict[str, Any]) -> list[dict[str, Any]]:
    """``rules`` (:func:`local_clearance_rules`) as router-ready regions on ``graph``.

    Shape (the sidecar request field ``local_clearance_regions``): each rule plus ``polygons``,
    its footprint's board-coordinate courtyard polygons.  The engine applies it to the item pairs
    its ``scope`` covers (:func:`local_rule_condition`).
    """
    by_reference = {str(item.get("reference") or ""): item
                    for item in graph.get("objects", {}).get("footprints", []) or []}
    return [{**rule, "layers": None if rule["layers"] is None else list(rule["layers"]),
             "polygons": [[{"x_mm": x, "y_mm": y} for x, y in polygon]
                          for polygon in courtyard_polygons(
                              by_reference.get(rule["footprint"]) or {})]}
            for rule in rules]


def local_clearance_regions(board: Path, graph: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The kicad-auto courtyard clearance rules of ``board`` as router-ready regions."""
    rules = local_clearance_rules(board)
    if not rules:
        return []
    return clearance_regions_on(rules, graph if graph is not None else read_pcb_graph(Path(board)))
