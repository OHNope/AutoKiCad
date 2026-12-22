"""Symbol field vocabulary and freshness contracts.

Evidence fields belong to the circuit: semantic workers receive every user field. New
non-field component tokens and library defaults are documentation until declared.
fingerprints.electrical hashes the semantic read set, so comparisons with electrical_fingerprint
values stored under the previous definition report stale.
"""
import re
from dataclasses import dataclass

from ..core.hash_utils import canonical_json_bytes, sha256_ref

PROJECTION_SCHEMA = "schematic_projection.v1"
RAW_FIELDS = {
    "ref": "Reference", "value": "Value", "footprint": "Footprint",
    "datasheet": "Datasheet", "description": "Description", "libsource": "lib_id",
    "property:dnp": "dnp", "property:exclude_from_bom": "in_bom",
    "property:exclude_from_board": "on_board", "property:exclude_from_pos_files": "in_pos_files",
    "property:exclude_from_sim": "exclude_from_sim",
}
USER_FIELDS = "all-user-fields"
_CIRCUIT = frozenset("Reference Value Footprint Datasheet Description lib_id units dnp on_board".split())
FIELD_CLASSES = {**dict.fromkeys(_CIRCUIT, "circuit"),
                 **dict.fromkeys(("in_bom", "in_pos_files", "exclude_from_sim"), "assembly"),
                 **dict.fromkeys(("ki_keywords", "ki_fp_filters", "Sheetname"), "documentation")}


def field_id(key: str) -> str:
    key = re.sub(r"#\d+$", "", key)
    return RAW_FIELDS.get(key, key.removeprefix("field:").removeprefix("property:"))


def user_field(key: str) -> bool:
    return key.startswith(("field:", "property:")) and field_id(key) not in FIELD_CLASSES


@dataclass(frozen=True)
class Consumer:
    reads: frozenset[str]
    modules: tuple[str, ...]
    kind: str

    def reads_key(self, key: str) -> bool:
        return field_id(key) in self.reads or (USER_FIELDS in self.reads and user_field(key))


_SEMANTIC = _CIRCUIT | {USER_FIELDS}
_STATIC = frozenset(("Reference", "Footprint", "Value", "lib_id", "Description", "in_bom", "in_pos_files"))
CONSUMERS = {
    "semantic_handoff": Consumer(_SEMANTIC, (
        "sch/component_roles.py", "sch/signal_paths.py", "sch/semantic_presentation.py",
        "pcb/semantic_placement.py", "sch/footprint_assignment_builder.py",
        "skills/sch-semantic-analysis/scripts/pcb_guidance.py",
        "skills/sch-semantic-analysis/scripts/semantic_bundle.py",
        "skills/sch-semantic-analysis/scripts/component_roles.py"), "worker"),
    "semantic.design_intent": Consumer(_SEMANTIC, ("sch/schematic.py", "skills/sch-review/scripts/review_runner.py",
                                                 "skills/sch-review/scripts/generation_facts.py"), "worker"),
    "netlist.compiles": Consumer(frozenset(("Reference", "Value", "Footprint", "lib_id")), ("core/cli.py",), "deterministic"),
    "gui.state_not_conflicting": Consumer(frozenset(), (), "deterministic"),
    "erc.gate_resolved": Consumer(_SEMANTIC | {"exclude_from_sim"}, ("core/cli.py",), "deterministic"),
    **{"schematic." + name: Consumer(_STATIC, ("sch/review.py",), "deterministic")
       for name in ("static_integrity", "library_resolution", "footprint_contracts",
                    "required_pin_nc_integrity", "grid_integrity", "assembly_attributes")},
    "schematic.design_rules": Consumer(
        _SEMANTIC, ("sch/rule_circuit.py", "sch/design_rules.py"), "deterministic"),
    "schematic.presentation_hard_constraints": Consumer(_SEMANTIC, ("sch/presentation.py",), "deterministic"),
    "pcb_workspace": Consumer((_SEMANTIC - {"units", "lib_id"}) |
                              {"in_bom", "in_pos_files", "ki_fp_filters"},
                              ("pcb/pcb_schematic_sync.py",), "sync"),
    "pcb_review.schematic_parity": Consumer((_SEMANTIC - {"units", "lib_id"}) |
                                            {"in_bom", "ki_fp_filters"},
                                            ("skills/pcb-review/scripts/schematic_parity.py",), "deterministic"),
}


def structural_parts(projection: dict) -> dict:
    if projection.get("schema_version") != PROJECTION_SCHEMA:
        raise ValueError(f"unsupported schematic projection schema: {projection.get('schema_version')}")
    parts = projection["parts"]
    return {**parts, "components": sorted(parts["components"]),
            "libparts": {name: [row for row in rows if row[0] not in
                                 {"description", "docs", "footprints", "fields"}]
                         for name, rows in parts["libparts"].items()}}


def consumer_parts(projection: dict, consumer: str) -> dict:
    reads = CONSUMERS[consumer]
    return {**structural_parts(projection), "components": {
        key: {raw: value for raw, value in record.items() if reads.reads_key(raw)}
        for key, record in projection["parts"]["components"].items()}}


def consumer_net_names(projection: dict, consumer: str) -> list[dict]:
    nets = projection["net_naming"]
    if "netclass" in CONSUMERS[consumer].reads:
        return nets
    return [{**net, "attributes": {key: value for key, value in net["attributes"].items()
                                   if key.partition("#")[0] != "class"}} for net in nets]


def component_libpart(record: dict) -> str:
    fields = dict(pair for pair in record.get("libsource", []) if isinstance(pair, list) and len(pair) == 2)
    return f"{fields.get('lib', '')}:{fields.get('part', '')}"


def mechanical_components(projection: dict) -> dict[str, str]:
    """Map pinless component identities to their declared library parts."""
    parts, connectivity = projection["parts"], projection["connectivity"]
    pins = set(parts["pin_attributes"]) | set(connectivity["no_connect_pins"])
    pins.update(pin for net in connectivity["nets"] for pin in net)
    pinned = {pin.partition(":")[0] for pin in pins}
    pinless = {name for name, rows in parts["libparts"].items()
               if not any(row[0] == "pins" and len(row) > 1 for row in rows)}
    result = {}
    for key, record in parts["components"].items():
        name = component_libpart(record)
        if key not in pinned and name in pinless:
            result[key] = name
    return result


def read_fingerprint(projection: dict, consumer: str) -> str:
    return sha256_ref(canonical_json_bytes([projection["connectivity"], consumer_net_names(projection, consumer),
                                            consumer_parts(projection, consumer)]))


def consumer_freshness(before: dict, after: dict, consumer: str) -> dict:
    structural = (structural_parts(before) != structural_parts(after) or
                  before["connectivity"] != after["connectivity"] or
                  consumer_net_names(before, consumer) != consumer_net_names(after, consumer))
    reads = CONSUMERS[consumer]
    read, unread, classes = {}, {}, {}
    old, new = (p["parts"]["components"] for p in (before, after))
    for key in sorted(old.keys() & new.keys()):
        a, b = old[key], new[key]
        changes = {}
        for raw in sorted(a.keys() | b.keys()):
            if raw not in a or raw not in b or a[raw] != b[raw]:
                changes.setdefault(field_id(raw), {})[raw] = [a.get(raw), b.get(raw)]
        for name, values in changes.items():
            raw = next(iter(values))
            # Retain all representations if repeated fields changed differently.
            pairs = list(values.values())
            pair = (pairs[0] if all(p == pairs[0] for p in pairs) else
                    [{raw: record[raw] for raw in values if raw in record} for record in (a, b)])
            target = read if any(reads.reads_key(k) for k in values) else unread
            target.setdefault(key, {})[name] = pair
            kind = FIELD_CLASSES.get(name, "circuit" if user_field(raw) else "documentation")
            classes.setdefault(kind, {}).setdefault(key, {})[name] = pair
    revisions = {}
    if not structural and read and (read.keys() <= mechanical_components(before).keys()
                                    and read.keys() <= mechanical_components(after).keys()):
        revisions = {new[key]["ref"]: fields for key, fields in read.items()}
        read = {}
    return {"consumer": consumer, "fresh": not structural and not (read or revisions),
            **({"mechanical_revisions": revisions} if revisions else {}),
            "structural_change": structural, "read_changes": read, "unread_changes": unread,
            "by_class": classes}
