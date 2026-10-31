"""Backend-only pad alias resolution for model-facing PCB references.

Routing and placement tools speak ``pad:<uuid>`` object ids and ``footprint:<uuid>``
owner ids -- a poor conversation identifier, and exactly what a caller sees in
blocker evidence and DRC digests.  This module is the PCB analogue of
``object_aliases``: a snapshot-bound lookup whose human-facing aliases are
``reference.number`` such as ``U1.3`` and ``J1.A1``.  The table is never
serialized into normal MCP responses; callers use the short alias and the backend
resolves it against the current board graph immediately before a guarded call.

Two cases the alias model has to answer honestly rather than guess:

* A reference that exists in the schematic but has no footprint on this board
  (e.g. ``C1`` in the routing test board) has no pads to alias -- resolving
  ``C1.1`` raises ``no_footprint_on_board`` instead of fabricating a pad.
* A ``reference.number`` is not unique when a footprint repeats a pad number
  (U1's 13 GND pads all numbered ``41``, J1's four ``SH`` shield pads), so such
  an alias is ambiguous and fails closed with its candidates, mirroring the
  duplicate-reference rule in ``object_aliases``.
"""

from __future__ import annotations

from typing import Any

from ..sch.object_aliases import is_kicad_uuid

PAD_ID_PREFIX = "pad:"


class PadAliasError(ValueError):
    """A pad reference that cannot be resolved to exactly one pad on this board.

    ``error_code`` carries the machine-readable classification so the tool
    boundary can surface it without string-matching the message.
    """

    error_code = "pad_alias_error"

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = code


def _no_such_pad(message: str) -> PadAliasError:
    return PadAliasError("no_such_pad", message)


def build_pcb_pad_alias_registry(graph: dict[str, Any]) -> dict[str, Any]:
    """Build a snapshot-bound pad alias table from one ``pcb_graph.v1`` document.

    Returns backend data only: ``by_pad_alias`` (``reference.number`` -> object-id
    list; a key with more than one pad is recorded in ``ambiguous``), ``by_reference``
    (reference -> pad list, empty when the reference has no footprint on the board),
    ``by_object_id`` (object_id -> {reference, number, net_name, position}),
    ``by_uuid`` (kicad_uuid -> object_id), ``npth_aliases`` (object_id ->
    ``reference.NPTH<i>`` for pads with an empty ``number``) and ``obj_aliases``
    (object_id -> ``reference.obj<i>`` for pads whose ``reference.number`` repeats).

    A pad with an empty ``number`` (unmapped mounting/shield/NPTH pads) cannot use a
    ``reference.number`` alias, so it gets a deterministic per-reference ordinal
    ``reference.NPTH<i>`` instead.  A pad whose pin number repeats (U1's thirteen
    ``41`` GND pads) is ambiguous under ``reference.number``, so each of those pads
    gets a deterministic per-reference ordinal ``reference.obj<i>``.  Both schemes
    are round-trippable: ``resolve_pad_ref`` resolves them through ``by_pad_alias``.
    """
    pads = [item for item in graph.get("objects", {}).get("pads", []) if isinstance(item, dict)]
    by_pad_alias: dict[str, list[str]] = {}
    by_reference: dict[str, list[dict[str, Any]]] = {}
    by_object_id: dict[str, dict[str, Any]] = {}
    by_uuid: dict[str, str] = {}
    ambiguous: set[str] = set()
    for pad in pads:
        reference = str(pad.get("reference") or "").strip()
        number = str(pad.get("number") or "").strip()
        object_id = str(pad.get("object_id") or "")
        if reference:
            by_reference.setdefault(reference, []).append(pad)
        if not object_id:
            continue
        by_object_id.setdefault(object_id, {
            "reference": reference, "number": number,
            "net_name": str(pad.get("net_name") or ""),
            "position": pad.get("position") if isinstance(pad.get("position"), dict) else None,
        })
        uuid = pad.get("kicad_uuid")
        if is_kicad_uuid(uuid) and object_id not in by_uuid:
            by_uuid[str(uuid)] = object_id
        if reference and number:
            alias = f"{reference}.{number}"
            by_pad_alias.setdefault(alias, []).append(object_id)
            if len(by_pad_alias[alias]) > 1:
                ambiguous.add(alias)

    # Second pass: deterministic per-reference ordinals for every pad that cannot be
    # reached by a unique ``reference.number`` (empty number, or repeated number).
    npth_aliases: dict[str, str] = {}
    obj_aliases: dict[str, str] = {}
    per_reference: dict[str, list[dict[str, Any]]] = {}
    for pad in pads:
        reference = str(pad.get("reference") or "").strip()
        object_id = str(pad.get("object_id") or "")
        if reference and object_id:
            per_reference.setdefault(reference, []).append(pad)
    for reference, items in per_reference.items():
        ordered = sorted(items, key=lambda pad: str(pad.get("object_id") or ""))
        npth_index = 0
        obj_index = 0
        for pad in ordered:
            object_id = str(pad.get("object_id") or "")
            number = str(pad.get("number") or "").strip()
            if not number:
                npth_index += 1
                alias = f"{reference}.NPTH{npth_index}"
                npth_aliases[object_id] = alias
            elif f"{reference}.{number}" in ambiguous:
                obj_index += 1
                alias = f"{reference}.obj{obj_index}"
                obj_aliases[object_id] = alias
            else:
                continue
            by_pad_alias.setdefault(alias, []).append(object_id)
            if len(by_pad_alias[alias]) > 1:
                ambiguous.add(alias)
    return {
        "by_pad_alias": by_pad_alias,
        "by_reference": by_reference,
        "by_object_id": by_object_id,
        "by_uuid": by_uuid,
        "ambiguous": sorted(ambiguous),
        "npth_aliases": npth_aliases,
        "obj_aliases": obj_aliases,
    }


def pad_alias_for_object_id(registry: dict[str, Any], object_id: Any) -> str | None:
    """The unique human alias for an object id, or None.

    Ordinary pads alias to ``reference.number``.  Empty-number (NPTH/mounting) pads
    alias to ``reference.NPTH<i>`` and pads whose ``reference.number`` repeats alias
    to ``reference.obj<i>``, so every pad on a footprint is addressable by a
    deterministic, round-trippable alias.
    """
    if not isinstance(object_id, str) or not registry:
        return None
    entry = registry.get("by_object_id", {}).get(object_id)
    if not isinstance(entry, dict):
        return None
    reference, number = entry.get("reference"), entry.get("number")
    if not reference:
        return None
    if number:
        alias = f"{reference}.{number}"
        if alias in (registry.get("ambiguous") or []):
            return registry.get("obj_aliases", {}).get(object_id)
        return alias
    return registry.get("npth_aliases", {}).get(object_id)


def _canonical_object_id(graph: dict[str, Any], value: str) -> str | None:
    """Return value when it is already a pad object id present on this board."""
    for pad in graph.get("objects", {}).get("pads", []):
        if isinstance(pad, dict) and str(pad.get("object_id") or "") == value:
            return value
    return None


def _resolve_by_uuid(graph: dict[str, Any], value: str) -> str | None:
    """Map a bare KiCad uuid to its ``pad:<uuid>`` object id, when it is a pad."""
    for pad in graph.get("objects", {}).get("pads", []):
        if isinstance(pad, dict) and str(pad.get("kicad_uuid") or "") == value:
            return str(pad.get("object_id") or "")
    return None


def resolve_pad_ref(graph: dict[str, Any], value: Any) -> str:
    """Resolve one model pad reference to its canonical ``pad:<uuid>``.

    Accepts an existing ``pad:<uuid>`` object id, a bare KiCad pad uuid, or a
    ``reference.number`` alias such as ``U1.3``.  Raises :class:`PadAliasError`
    with a machine-readable ``error_code`` when the reference does not name
    exactly one pad on this board, so a routing call fails closed instead of
    routing copper to the wrong pad.
    """
    if not isinstance(value, str) or not value.strip():
        raise PadAliasError("unknown_pad_reference", "pad reference must be a non-empty string")
    text = value.strip()
    if text.startswith(PAD_ID_PREFIX):
        object_id = _canonical_object_id(graph, text)
        if object_id is None:
            raise _no_such_pad(f"{text} is not a pad on this board")
        return object_id
    if is_kicad_uuid(text):
        object_id = _resolve_by_uuid(graph, text)
        if object_id is None:
            raise _no_such_pad(f"{text} is not a pad uuid on this board")
        return object_id
    if "." not in text:
        raise PadAliasError(
            "unknown_pad_reference",
            f"{text} is not a pad reference; use reference.number (e.g. U1.3) or a pad: id",
        )
    reference, number = text.rsplit(".", 1)
    registry = build_pcb_pad_alias_registry(graph)
    pads = registry["by_reference"].get(reference)
    if pads is None:
        raise PadAliasError(
            "no_footprint_on_board",
            f"{reference} has no footprint on this board, so it has no pads to target",
        )
    alias = f"{reference}.{number}"
    object_ids = registry["by_pad_alias"].get(alias)
    if not object_ids:
        numbers = sorted({str(pad.get("number") or "") for pad in pads if str(pad.get("number") or "")})
        npth_count = sum(1 for pad in pads if not str(pad.get("number") or "").strip())
        available = numbers if numbers else []
        if npth_count:
            available.append(f"NPTH1..NPTH{npth_count}")
        raise _no_such_pad(
            f"{reference} has no pad numbered {number}; its pads are: "
            f"{', '.join(available) or 'none'}"
        )
    if alias in registry["ambiguous"] or len(object_ids) > 1:
        candidates = ", ".join(
            f"{pad.get('net_name') or 'no-net'} @({_position(pad)})"
            for pad in pads if str(pad.get("number") or "") == number
        )
        raise PadAliasError(
            "ambiguous_pad",
            f"{alias} matches {len(object_ids)} pads ({candidates}); disambiguate by pad: id",
        )
    return object_ids[0]


def resolve_pad_refs(graph: dict[str, Any], values: list[Any]) -> list[str]:
    """Resolve a list of pad references, in order, failing on the first bad one."""
    return [resolve_pad_ref(graph, value) for value in values]


def _position(pad: dict[str, Any]) -> str:
    position = pad.get("position") if isinstance(pad.get("position"), dict) else {}
    x, y = position.get("x_mm"), position.get("y_mm")
    return f"{x},{y}" if x is not None and y is not None else "unknown"


def resolve_pad_ref_results(graph: dict[str, Any], refs: list[Any]) -> list[dict[str, Any]]:
    """Per-reference resolution for the discovery tool: never raises per-item.

    Every input gets a row with ``requested`` and ``status``; successful rows
    carry the resolved ``object_id`` and the pad's ``reference``/``number``/
    ``net_name``/``position``, failed rows carry a typed ``error_code`` and
    ``message``.  A bare reference (``U1``) lists every pad on that footprint.
    """
    registry = build_pcb_pad_alias_registry(graph)
    rows: list[dict[str, Any]] = []
    for raw in refs:
        if not isinstance(raw, str) or not raw.strip():
            rows.append({"requested": raw, "status": "error",
                         "error_code": "unknown_pad_reference",
                         "message": "pad reference must be a non-empty string"})
            continue
        text = raw.strip()
        row: dict[str, Any] = {"requested": text}
        if text.startswith(PAD_ID_PREFIX) or is_kicad_uuid(text) or "." in text:
            try:
                object_id = resolve_pad_ref(graph, text)
            except PadAliasError as exc:
                rows.append({**row, "status": "error", "error_code": exc.error_code,
                             "message": str(exc)})
                continue
            entry = registry["by_object_id"].get(object_id) or {}
            rows.append({**row, "status": "ok", "object_id": object_id,
                         "reference": entry.get("reference"), "number": entry.get("number"),
                         "net_name": entry.get("net_name"), "position": entry.get("position"),
                         "alias": pad_alias_for_object_id(registry, object_id)})
            continue
        pads = registry["by_reference"].get(text)
        if not pads:
            rows.append({**row, "status": "error", "error_code": "no_footprint_on_board",
                         "message": f"{text} has no footprint on this board"})
            continue
        rows.append({
            **row, "status": "ok", "reference": text, "pad_count": len(pads),
            "pads": [{
                "object_id": pad.get("object_id"), "number": pad.get("number"),
                "net_name": pad.get("net_name"), "position": pad.get("position"),
                "alias": pad_alias_for_object_id(registry, str(pad.get("object_id") or "")),
            } for pad in pads],
        })
    return rows


# ---------------------------------------------------------------------------
# Board-wide compact aliases (pads, footprints, tracks, vias, zones, keepouts).
#
# The user-facing rule is "the AI only ever sees human aliases, never a long
# UUID".  Pads get ``reference.number`` (or ``reference.NPTH<i>`` /
# ``reference.obj<i>`` for empty/repeated numbers), footprints get ``reference``,
# and every other object kind gets a compact deterministic id built from its
# human facts (net, layer, geometry).  Each compact id is round-trippable:
# ``resolve_pcb_object_ref`` rebuilds the same index from the current board graph
# and looks the emitted id back up.
# ---------------------------------------------------------------------------

FOOTPRINT_ID_PREFIX = "footprint:"
SEGMENT_ID_PREFIX = "segment:"
ARC_ID_PREFIX = "arc:"
VIA_ID_PREFIX = "via:"
ZONE_ID_PREFIX = "zone:"
KEEPOUT_ID_PREFIX = "keepout:"
FOOTPRINT_KEEPOUT_ID_PREFIX = "footprint_keepout:"
BOARD_EDGE_ID_PREFIX = "board_edge:"
NET_ID_PREFIX = "net:"

#: Prefixes of the canonical object ids emitted by ``read_pcb_graph``.
_CANONICAL_PREFIXES = (
    PAD_ID_PREFIX, FOOTPRINT_ID_PREFIX, SEGMENT_ID_PREFIX, ARC_ID_PREFIX,
    VIA_ID_PREFIX, ZONE_ID_PREFIX, KEEPOUT_ID_PREFIX, FOOTPRINT_KEEPOUT_ID_PREFIX,
    BOARD_EDGE_ID_PREFIX, NET_ID_PREFIX,
)


def _fmt_coord(value: Any) -> str:
    try:
        return f"{float(value):.3f}"
    except (TypeError, ValueError):
        return "0.000"


def _track_compact_alias(item: dict[str, Any]) -> str:
    """``track:<net>:<layer>:<x1>,<y1>-><x2>,<y2>`` from a graph track/arc item."""
    net = str(item.get("net_name") or "no-net")
    layer = str(item.get("layer") or "?")
    start = item.get("start") if isinstance(item.get("start"), dict) else {}
    end = item.get("end") if isinstance(item.get("end"), dict) else {}
    return (f"track:{net}:{layer}:{_fmt_coord(start.get('x_mm'))},{_fmt_coord(start.get('y_mm'))}"
            f"->{_fmt_coord(end.get('x_mm'))},{_fmt_coord(end.get('y_mm'))}")


def _via_compact_alias(item: dict[str, Any]) -> str:
    """``via:<net>:<x>,<y>`` from a graph via item."""
    net = str(item.get("net_name") or "no-net")
    position = item.get("position") if isinstance(item.get("position"), dict) else {}
    return f"via:{net}:{_fmt_coord(position.get('x_mm'))},{_fmt_coord(position.get('y_mm'))}"


def _zone_compact_alias(item: dict[str, Any], index: int) -> str:
    """``zone:<net>:<layer>:<i>``: ``i`` counts the same-net+layer zones from 1, in object-id
    order, so the only GND pour on B.Cu is ``zone:GND:B.Cu:1``."""
    net = str(item.get("net_name") or "no-net")
    layer = str(item.get("layer") or "?")
    return f"zone:{net}:{layer}:{index}"


def _keepout_compact_alias(item: dict[str, Any], owner_reference: str | None, index: int) -> str:
    """``keepout:<reference>:<i>`` for footprint keepouts, else ``keepout:<layer>:<i>``."""
    if owner_reference:
        return f"keepout:{owner_reference}:{index}"
    layer = str(item.get("layer") or "?")
    return f"keepout:{layer}:{index}"


def _board_edge_compact_alias(index: int) -> str:
    return f"board_edge:{index}"


def build_pcb_object_alias_registry(graph: dict[str, Any]) -> dict[str, Any]:
    """Build a snapshot-bound board-wide alias table from one ``pcb_graph.v1``.

    Returns backend data only: ``by_object_id`` (object_id -> human alias),
    ``by_alias`` (human alias -> object_id; a key matching more than one object is
    ``None``), ``ambiguous`` (sorted alias list), ``kind_of`` (object_id -> kind)
    and the nested ``pads`` pad sub-registry.  Every object kind is covered: pads,
    footprints, tracks, arcs, vias, zones, keepouts (board and footprint-embedded),
    board edges and nets.  This table is never serialized into a model response;
    callers emit the short alias and the backend resolves it against the current
    board graph immediately before a guarded call.
    """
    pads = build_pcb_pad_alias_registry(graph)
    by_object_id: dict[str, str] = {}
    by_alias: dict[str, str | None] = {}
    kind_of: dict[str, str] = {}
    by_uuid: dict[str, str] = {}
    ambiguous: set[str] = set()

    def register(object_id: Any, alias: Any, kind: str,
                 kicad_uuid: Any = None) -> None:
        object_id = str(object_id or "")
        alias = str(alias or "").strip()
        if not object_id or not alias:
            return
        existing = by_alias.get(alias)
        if existing is None and alias in by_alias:
            return
        if existing is not None and existing != object_id:
            by_alias[alias] = None
            ambiguous.add(alias)
            return
        by_alias[alias] = object_id
        by_object_id.setdefault(object_id, alias)
        kind_of.setdefault(object_id, kind)
        if is_kicad_uuid(kicad_uuid) and object_id not in by_uuid:
            by_uuid[str(kicad_uuid)] = object_id

    # Pads already carry their own uuid map; seed the top-level one so a bare
    # pad uuid resolves the same way every other kind does.
    by_uuid.update(pads.get("by_uuid", {}))
    for object_id, entry in pads["by_object_id"].items():
        alias = pad_alias_for_object_id(pads, object_id)
        if alias:
            register(object_id, alias, "pad")
    # Ambiguous ``reference.number`` keys (U1's repeated pin numbers) must fail closed
    # with ``ambiguous_object_reference`` rather than ``unknown_object_reference``.
    for alias in pads.get("ambiguous", []):
        if "." in alias and alias not in by_alias:
            by_alias[alias] = None
            ambiguous.add(alias)
    for footprint in graph.get("objects", {}).get("footprints", []):
        register(footprint.get("object_id"), footprint.get("reference"), "footprint",
                 footprint.get("kicad_uuid"))
    for item in graph.get("objects", {}).get("tracks", []):
        register(item.get("object_id"), _track_compact_alias(item), "track",
                 item.get("kicad_uuid"))
    for item in graph.get("objects", {}).get("arcs", []):
        register(item.get("object_id"), _track_compact_alias(item), "arc",
                 item.get("kicad_uuid"))
    for item in graph.get("objects", {}).get("vias", []):
        register(item.get("object_id"), _via_compact_alias(item), "via",
                 item.get("kicad_uuid"))
    zones = graph.get("objects", {}).get("zones", [])
    zone_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in zones:
        key = (str(item.get("net_name") or "no-net"), str(item.get("layer") or "?"))
        zone_groups.setdefault(key, []).append(item)
    for items in zone_groups.values():
        for index, item in enumerate(sorted(items, key=lambda it: str(it.get("object_id") or "")), start=1):
            register(item.get("object_id"), _zone_compact_alias(item, index), "zone",
                     item.get("kicad_uuid"))
    keepout_groups: dict[tuple[str, str | None], list[tuple[str | None, dict[str, Any]]]] = {}
    for item in graph.get("objects", {}).get("keepouts", []):
        keepout_groups.setdefault((None, str(item.get("layer") or "?")), []).append((None, item))
    for footprint in graph.get("objects", {}).get("footprints", []):
        reference = str(footprint.get("reference") or "")
        for keepout in footprint.get("footprint_keepouts", []):
            keepout_groups.setdefault(("fp", reference), []).append((reference, keepout))
    for (_, reference), items in keepout_groups.items():
        for index, (owner, item) in enumerate(
                sorted(items, key=lambda pair: str(pair[1].get("object_id") or "")), start=1):
            register(item.get("object_id"), _keepout_compact_alias(item, owner, index), "keepout",
                     item.get("kicad_uuid"))
    for index, item in enumerate(
            sorted(graph.get("objects", {}).get("board_edges", []),
                   key=lambda it: str(it.get("object_id") or "")), start=1):
        register(item.get("object_id"), _board_edge_compact_alias(index), "board_edge",
                 item.get("kicad_uuid"))
    for item in graph.get("objects", {}).get("nets", []):
        name = str(item.get("name") or "").strip()
        if name:
            register(item.get("object_id"), f"{NET_ID_PREFIX}{name}", "net",
                     item.get("kicad_uuid"))
    return {
        "pads": pads,
        "by_object_id": by_object_id,
        "by_alias": by_alias,
        "by_uuid": by_uuid,
        "kind_of": kind_of,
        "ambiguous": sorted(ambiguous),
    }


def is_canonical_object_id(value: Any) -> bool:
    """True for a canonical *board* object id: a bare kicad uuid, or ``kind:<rest>``.

    The kind must be a real board object kind (``pad:``, ``segment:``, ``net:``, ...);
    a ``kind`` shape that is not an object id -- most importantly ``artifact:``, the
    artifact-ref id embedded in envelope refs -- returns False so the shaping walker
    never mistakes a backend locator for a board object.
    """
    if not isinstance(value, str):
        return False
    if is_kicad_uuid(value):
        return True
    kind, _, rest = value.partition(":")
    if not kind or not rest or ":" in rest:
        return False
    return f"{kind}:" in _CANONICAL_PREFIXES


def pcb_object_alias_for_object_id(registry: dict[str, Any], object_id: Any) -> str | None:
    """The compact human alias for one object id, or None when it is not on the board."""
    if not isinstance(object_id, str) or not registry:
        return None
    return registry.get("by_object_id", {}).get(object_id)


def pcb_object_alias_for_value(registry: dict[str, Any], value: Any) -> str | None:
    """The compact human alias for an object id or a bare KiCad uuid, else None.

    This is the lookup the response-shaping walker uses: it accepts either the
    canonical ``kind:<uuid>`` object id or the bare ``kicad_uuid`` and returns the
    model-facing alias (``U1.3``, ``track:...``, ``via:...``), so a raw id at any
    depth in an envelope can be rewritten to its human form.
    """
    if not isinstance(value, str) or not registry:
        return None
    alias = registry.get("by_object_id", {}).get(value)
    if alias:
        return alias
    object_id = registry.get("by_uuid", {}).get(value)
    if object_id:
        return registry.get("by_object_id", {}).get(object_id)
    return None


def _object_id_by_uuid(graph: dict[str, Any], uuid: str) -> str | None:
    """Map a bare KiCad uuid to its canonical object id across every object kind."""
    objects = graph.get("objects", {})
    for key in ("pads", "footprints", "tracks", "arcs", "vias", "zones",
                "keepouts", "board_edges", "nets"):
        for item in objects.get(key, []):
            if isinstance(item, dict) and str(item.get("kicad_uuid") or "") == uuid:
                return str(item.get("object_id") or "")
    for footprint in objects.get("footprints", []):
        if not isinstance(footprint, dict):
            continue
        for keepout in footprint.get("footprint_keepouts", []):
            if isinstance(keepout, dict) and str(keepout.get("kicad_uuid") or "") == uuid:
                return str(keepout.get("object_id") or "")
    return None


def resolve_pcb_object_ref(graph: dict[str, Any], value: Any,
                           registry: dict[str, Any] | None = None) -> str:
    """Resolve one model PCB object reference to its canonical ``kind:<uuid>``.

    Accepts a canonical object id (``pad:<uuid>``, ``footprint:<uuid>``,
    ``segment:<uuid>``, ...), a bare KiCad uuid of any kind, a pad alias
    (``reference.number``, ``reference.NPTH<i>``, ``reference.obj<i>``), a
    footprint reference (``U1``), and the compact ids emitted for tracks, vias,
    zones, keepouts, board edges and nets.  Raises :class:`PadAliasError` with a
    machine-readable ``error_code`` when the reference does not name exactly one
    object on this board, so a routing/mutation call fails closed instead of acting
    on the wrong object.
    """
    if not isinstance(value, str) or not value.strip():
        raise PadAliasError("unknown_object_reference",
                            "object reference must be a non-empty string")
    text = value.strip()
    if is_kicad_uuid(text):
        object_id = _object_id_by_uuid(graph, text)
        if object_id is None:
            raise PadAliasError("no_such_object", f"{text} is not an object uuid on this board")
        return object_id
    registry = registry or build_pcb_object_alias_registry(graph)
    if text in registry["by_object_id"]:
        return text
    if text in registry["by_alias"]:
        resolved = registry["by_alias"][text]
        if resolved is None:
            raise PadAliasError("ambiguous_object_reference",
                                f"{text} is ambiguous on this board; use an exact object id")
        return resolved
    # A bare id that is not a canonical-UUID shape (e.g. a test fixture) may still be
    # an object's kicad_uuid; resolve it by exact match as a last resort.
    object_id = _object_id_by_uuid(graph, text)
    if object_id is not None:
        return object_id
    raise PadAliasError(
        "unknown_object_reference",
        f"{text} does not name an object on this board; use a reference (U1), "
        f"reference.number (U1.3), or a compact track/via/zone id",
    )


def _uuid_for_object_id(graph: dict[str, Any], object_id: str) -> str | None:
    """The native KiCad uuid backing one object id, or None.

    The uuid is returned verbatim (the native apply path matches ``kicad_uuid``
    against the board file's ``(uuid ...)`` atom, which is not required to be a
    canonical UUID shape on every board), so no format check is applied.
    """
    objects = graph.get("objects", {})
    for key in ("pads", "footprints", "tracks", "arcs", "vias", "zones",
                "keepouts", "board_edges", "nets"):
        for item in objects.get(key, []):
            if isinstance(item, dict) and str(item.get("object_id") or "") == object_id:
                uuid = item.get("kicad_uuid")
                if isinstance(uuid, str) and uuid:
                    return uuid
    for footprint in objects.get("footprints", []):
        if not isinstance(footprint, dict):
            continue
        for keepout in footprint.get("footprint_keepouts", []):
            if isinstance(keepout, dict) and str(keepout.get("object_id") or "") == object_id:
                uuid = keepout.get("kicad_uuid")
                if isinstance(uuid, str) and uuid:
                    return uuid
    return None


def resolve_pcb_patch_operation_targets(
    graph: dict[str, Any], operations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Canonicalize alias/compact-id mutation targets to an exact ``kicad_uuid``.

    A target carrying ``reference`` (footprint) or an ``object_id``/``object_ref_id``
    that is a pad alias / footprint reference / compact track/via/zone id is
    resolved against the board graph and rewritten to ``kicad_uuid`` so the native
    apply path (which requires a KiCad UUID) never has to know about aliases.
    Targets that already carry ``kicad_uuid`` or a canonical ``kind:<uuid>`` object
    id pass through unchanged (the native path already handles those).
    """
    registry = build_pcb_object_alias_registry(graph)
    resolved: list[dict[str, Any]] = []
    for operation in operations:
        if not isinstance(operation, dict):
            resolved.append(operation)
            continue
        target = operation.get("target")
        if not isinstance(target, dict) or target.get("kicad_uuid"):
            resolved.append(operation)
            continue
        new_target = dict(target)
        reference = new_target.get("reference")
        object_value = new_target.get("object_id") or new_target.get("object_ref_id")
        if reference:
            object_id = resolve_pcb_object_ref(graph, str(reference), registry)
        elif object_value:
            try:
                object_id = resolve_pcb_object_ref(graph, str(object_value), registry)
            except PadAliasError:
                # Not an alias/compact id on this board -- leave it for the native
                # target resolver, which already understands canonical object ids.
                resolved.append(operation)
                continue
        else:
            resolved.append(operation)
            continue
        uuid = _uuid_for_object_id(graph, object_id)
        if not uuid:
            raise PadAliasError("no_such_object",
                                f"cannot resolve {reference or object_value} to a KiCad UUID")
        new_target["kicad_uuid"] = uuid
        new_target.pop("reference", None)
        new_target.pop("object_id", None)
        new_target.pop("object_ref_id", None)
        resolved.append({**operation, "target": new_target})
    return resolved
