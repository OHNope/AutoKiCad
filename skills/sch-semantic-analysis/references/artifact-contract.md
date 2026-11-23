# Semantic Analysis Handoff

Publish one immutable `sch_semantic_analysis_handoff.v1` per analyzed schematic snapshot under:

```text
project/.kicad-auto/design-data/semantics/<analysis-id>/
```

The handoff manifest binds the analyzed source `.kicad_sch` path/hash, normalized topology fingerprint,
analysis inputs, artifact path/hash/schema, confirmation-state hash, producer/tool versions, and
coverage. Paths are project-relative or bundle-relative and must remain inside the project.

The analyzed file hash is provenance for the topology-bound semantic core; it is not required to
equal a later presentation-only serialization. Generated workflows publish a separate
`object_binding_receipt.v1` after presentation, binding the final file hash and final UUID/`mcp_ref`
map back to this immutable core.

When invoked by sch-generation, `input_hashes.placement_analysis_evidence` binds the generation-side
`placement_analysis_evidence.v1`. The analyzer consumes its exact-MPN datasheet result, footprint-local
convention, selected footprint, persisted source provenance, and user mechanical intent, then remains
the sole publisher of `pcb_guidance.v3`.

Required artifacts are:

- `semantic_manifest.json`: functional blocks, interfaces, endpoint roles, service relations, and
  evidence/confidence/provenance. Every functional block carries `anchor_object_ref`,
  `anchor_kind`, `parent_block_id`, `block_level`, and `service_relations`. A top-level block has
  a primary anchor; named dependent circuits are `subfunction` children of that anchor rather than
  passive-only peer blocks. Ambiguous multi-anchor passive ownership is recorded as a boundary or
  coverage gap, never fabricated as a top-level block.
- `object_refs.json` (`semantic_object_refs.v1`): stable logical refs and current binding status.
  This is a semantic binding view, not the generation object inventory.
- `source_refs.json` (`semantic_source_refs.v1`): persisted datasheet/profile/reference evidence
  with revision and hash. This schema may reference source metadata and is not a generation
  persisted-source contract. Rows use `source_id`, `local_path`, `sha256`, `mpn` (a family
  datasheet may list `mpns`).
  Publication requires every exact-MPN component to have evidence, either its own `source_refs`
  or a source row whose `mpn`/`mpns` names it. A `variant_status: "generic"` binding without an MPN
  (a plain pin header) needs no datasheet evidence. `validate` runs the same source-evidence
  closure that publication runs, and each closure error names the JSON path and offending value.
- MPN spelling. Every MPN comparison (source `mpn`/`mpns`, footprint assignment against the
  schematic and object refs, resolution receipts) and the `component-binding.v1` binding key use
  one normalized form: casefolded, with `/`, `\` and whitespace runs as `-`. `MCP2562-E/SN` on
  the schematic and `MCP2562-E-SN` in the global library or an LCSC datasheet name are the same
  part with the same `binding_key`; no `mpns` alias is needed for separator spellings.
- `constraint_set.json` (`constraint_set.v1`): sourced schematic and PCB constraints with scope
  and lock state.
- `footprint_assignment.json` (`semantic_footprint_assignment.v1`): the semantic
  symbol-to-footprint selection view. It intentionally does not claim generation candidate,
  contract-result, or resolution-receipt closure.
- `confidence_annotations.json` (`confidence_annotations.v1`): uncertainty bound to objects,
  relations, classifications, or constraints.
- `signal_intent.json` (`signal_intent.v1`): the interface intent, written before topology (see
  [Signal intent and signal paths](#signal-intent-and-signal-paths)). A generated run copies the
  one frozen at requirements; a recover run has the AI write it in the staging. `init` seeds no
  `signal_intent.json`, so a staging without one fails validation.
- `pcb_guidance.json`: `pcb_guidance.v3` device placement, directional relative placement,
  service proximity, mechanical anchors, physical/land-pattern/keepout envelopes, deferred PCB
  checks, explicit unsupported guidance, the declared `signal_paths` and `non_series_passives`,
  and `special_net_classification`. `special_net_classification` holds only differential pairs
  (`kind: "differential_pair"`): one entry naming both polarities plus the pair's sourced routing
  fields (target gap `target_spacing_mm`, copper edge to edge, the skew budget `skew.timing` in time
  with the same basis ladder as a special routing profile's, optional trace width). A
  single-ended signal's class lives on its signal path, never here.
- `coverage.json`: `coverage.v2` covered, degraded, blocked, unknown, confirmation-required, and
  placement scopes. Its placement scope entries must exactly match `pcb_guidance.v3`'s;
  `close-scopes` copies them from `pcb_guidance.json`.
- `analysis_errors.json` (`analysis_errors.v1`): explicit empty `items` array when no errors
  exist.
- `component_roles.json`: `component_roles.v1`, the AI's role record of every placed component
  (see [Component roles](#component-roles)).

The minimum manifest shape is:

```json
{
  "schema_version": "sch_semantic_analysis_handoff.v1",
  "analysis_id": "sem-...",
  "state": "ready | partial | blocked | failed",
  "project": {
    "schematic_path": "board.kicad_sch",
    "schematic_sha256": "sha256:...",
    "schematic_projection_sha256": "sha256:..."
  },
  "artifacts": [
    {
      "kind": "semantic_manifest",
      "path": "semantic_manifest.json",
      "sha256": "sha256:...",
      "schema_version": "semantic_manifest.v1"
    }
  ],
  "coverage": {
    "status": "complete | partial | blocked",
    "covered_scopes": [],
    "degraded_scopes": [],
    "blocked_scopes": [],
    "unresolved_items": [],
    "readiness": {
      "schematic_ready": true,
      "pcb_ready": false,
      "schematic_blockers": [],
      "pcb_blockers": ["pcb.mechanical.board_outline"]
    }
  },
  "input_hashes": {},
  "confirmation_state_sha256": "sha256:...",
  "confirmation_state_projection": {
    "schema_version": "confirmation_state_projection.v1",
    "items": [{"confirmation_id": "conf.sch.0001", "option_id": "keep_current", "object_scope": [], "input_hash": "sha256:..."}]
  },
  "confirmation_partition_dependencies": {
    "schema_version": "confirmation_partition_dependencies.v1",
    "unassigned_confirmation_ids": [],
    "partitions": {"requirements_traceability": {"confirmation_ids": [], "input_hashes": {}}}
  },
  "producer": {},
  "created_at": "ISO-8601"
}
```

Readiness is split deliberately:

- `schematic_ready` requires functional partitioning, interfaces, service relations, source and
  footprint binding, required-pin intent, and unique object binding needed by schematic
  presentation/review.
- `pcb_ready` additionally requires PCB mechanics and guidance such as board outline, mechanical
  locations, stackup-dependent constraints, antenna keepout geometry, and other required placement
  scopes.

`bound_inputs` maps input kinds to bundle-relative files verified against `input_hashes`.
`bind-input` accepts an external source and copies it into `inputs/`. Placement recovery
records `recover_input_kinds` for its auxiliary inputs, reusing staging artifacts in place.
Validation checks the source schematic against `project.semantic_core_schematic_sha256`
or, when absent, `project.schematic_sha256`.
Validate and publish reject an unbound kind, missing copy or hash mismatch.

`state=ready` requires both readiness booleans, `coverage.status=complete`, all required
artifacts, and complete hash/reference closure. Validate and publish derive the state.
A nonempty `analysis_errors.items` yields `failed`. With no analysis errors, blocked coverage
yields `blocked`, meeting all readiness conditions yields `ready`, and all other cases yield `partial`.

`confirmation_state_sha256` is computed from the normalized projection rather than the audit-log
file. `init` computes it from `.kicad-auto/confirmations/items.json` (or `--confirmation-state-json`)
when the queue exists. With no queue and no `--confirmation-state-sha256`, `init` binds the empty
projection `{"schema_version": "confirmation_state_projection.v1", "items": []}`, whose hash is
`sha256:cfb87643c33ec6fda76bc2e06f0a5f3ae8d3ea205a978266ca5d5476505a03e0`. Each projected item contains only its confirmation ID, selected option, object scope, and
creation-time `input_hash`; decision reason, timestamp, and append-only history do not invalidate
semantic work. The optional partition dependency map records which confirmation IDs and input
hashes each semantic partition consumed. `unassigned_confirmation_ids` records the explicit
`semantic_partitions: []` proof that an item is not consumed by any partition; a changed ID in that
list therefore requires only a topology-preserving rebind. A changed declared ID invalidates only
the affected partitions, and a changed ID that a partition consumes now also reanalyses that
partition even if the old map recorded it as unassigned. A decision the handoff never consumed and
whose current record still declares `semantic_partitions: []` -- one added after the handoff, such
as a PCB publication approval, or one unassigned on both sides -- needs only a rebind. So does
superseding an item the handoff had unassigned: the superseded item is consumed by no partition,
and its successor is judged on its own like any other changed ID. A
handoff without the map, or a changed ID with no explicit declaration, is treated as globally
dependent by freshness checks. Unknown partition names are likewise expanded to every registered
partition.

`project.schematic_projection_sha256` binds `schematic_projection.json` in the bundle: the
`schematic_projection.v1` of the analysed schematic, written by `semantic_bundle.py publish` and by
every rebind. It is the handoff's only circuit identity; publish fails when KiCad cannot export
the schematic. `fingerprints.electrical` hashes the semantic read set, so comparisons with
`electrical_fingerprint` values stored under the previous definition report stale.
`validate_existing_semantic_handoff` diffs it with the current schematic: a change in
connectivity, net naming or a semantic field (an MPN swap included) returns `reanalysis_needed` with
`circuit_diff` and `affected_object_refs` (the `object_ref_id`s whose symbol UUIDs the change
touches; `affected_unbound_references` lists references with no object ref, such as added parts).
Presentation, BOM and position-file edits keep the circuit, so the handoff stays `fresh` with
`freshness_basis: "field_projection"`: the inspector binds every object the artifacts name
to the current snapshot itself (as bind-final would, checking each symbol UUID against
`object_refs`), so no final object binding receipt and no rebind is needed. `rebind_needed`
also covers revised fields on existing pinless mechanical parts. Rebinding refreshes their
footprint assignments and object references. A stale confirmation with no affected partition
can likewise be rebound. Project-derived netclasses are excluded from circuit identity. The PCB entry refuses a
handoff whose projection no longer matches.

A handoff without `project.schematic_projection_sha256` binds no circuit: it is
`reanalysis_needed`; re-run semantic analysis (`rebind_semantic_handoff` does not migrate it).

## Schema enforcement

One registry maps every semantic artifact kind to the only schema it may carry:

| kind | schema |
|------|--------|
| `semantic_manifest` | `semantic_manifest.v1` |
| `object_refs` | `semantic_object_refs.v1` |
| `source_refs` | `semantic_source_refs.v1` |
| `constraint_set` | `constraint_set.v1` |
| `footprint_assignment` | `semantic_footprint_assignment.v1` |
| `confidence_annotations` | `confidence_annotations.v1` |
| `signal_intent` | `signal_intent.v1` |
| `pcb_guidance` | `pcb_guidance.v3` |
| `coverage` | `coverage.v2` |
| `analysis_errors` | `analysis_errors.v1` |
| `component_roles` | `component_roles.v1` |
| `object_binding_receipt` | `object_binding_receipt.v1` (not a handoff artifact) |
| `semantic_block_intent` | `semantic_block_intent.v1` (not a handoff artifact) |

Every handoff binds each of the first eleven kinds exactly once.
There is no second accepted version of any kind: an older version (`pcb_guidance.v2`), an
unregistered version, a document whose `schema_version` belongs to another kind, or a kind the
registry does not list is rejected. Every schema lives under `references/schemas/`, and a document
must validate against its kind's schema in full, including `additionalProperties: false` and
`uniqueItems`. An extra field on a `decoupling_service` item or a repeated `covered_scopes` entry
fails publication.

`semantic_bundle.py validate`, `publish` and the MCP `validate_and_publish_semantic_handoff` run
this check; `validate` also reports semantic presentation-contract errors in the same pass.

Every consumer reads a bound semantic artifact through one reader (the file exists, hashes to the
bound digest and satisfies its kind's schema). Anything else fails with `semantic_binding_invalid`
(category `stale`): a missing,
hash-mismatched, old-format or schema-violating artifact, or a handoff record that lacks a kind.
"No handoff" and "handoff invalid" are different outcomes: the PCB semantic inputs are empty only
when no handoff is bound (a board outside a generation workspace, or a workspace entered from the
board alone); a bound handoff that cannot be read fails the call, never reads as "no semantics".
Re-run semantic analysis to fix it. `rebind_semantic_handoff` reads the previous handoff through
the same reader, so it rejects an old-format artifact instead of copying it into the new bundle.

## Functional blocks and rigid scopes

<!-- semantic-worker-rules -->
`functional_block.kind` is one of:

| kind | use for |
|------|---------|
| `power_regulator` | LDO or converter with its input/output capacitors |
| `power_input` | external supply entry: input connector or jack, reverse-polarity/ESD/filter parts |
| `mcu_minimum_system` | MCU/SoC/module with decoupling, reset/boot and straps |
| `decoupling` | a decoupling subfunction (never a peer top-level block) |
| `reset_boot` | the reset/enable/boot/strap circuit of the device whose pins it drives; always a subfunction of that device's block |
| `usb_c_sink_native_usb` | USB-C sink connector feeding a native-USB endpoint |
| `esd_protection` | a protection subfunction owned by its connector (never top-level) |
| `test_points` | test-point groups |
| `external_interface` | cable, wire or board-to-board connector and its protection (I2C/UART/GPIO headers, IL-G, FFC) |
| `storage_interface` | memory-card socket or storage device with its pull-ups |
| `can_transceiver` | CAN transceiver with termination and mode control |
| `motor_driver` | motor driver or H-bridge with its sense resistors, VREF and motor-supply capacitors |
| `clock_source` | oscillator or crystal with its load capacitors, enable strap and decoupling, clocking another device; an active oscillator is top-level (anchor `ic`), a passive crystal on a device's XTAL pins is a subfunction of that device's block |
| `level_translator` | voltage-level translation between two domains: buffer/translator IC (SN74LVC1G07, TXS0108) or discrete MOSFET shifter (NXP AN10441), with its pull-ups/pull-downs and decoupling; anchor `ic`, or `discrete_transistor` for a discrete shifter's MOSFET |

`decoupling`, `reset_boot` and `esd_protection` are subfunctions only: `derive-blocks` rejects one
without `block_level: "subfunction"`. A reset/enable line that crosses a voltage domain through a
buffer is a `level_translator` block, not a top-level `reset_boot`.
<!-- /semantic-worker-rules -->

Never write rigid scopes by hand or by parsing the `.kicad_sch`. Author a
`semantic_block_intent.v1` document (`references/schemas/semantic_block_intent.v1.schema.json`)
and run:

```text
python3 scripts/semantic_bundle.py derive-blocks --staging <staging> --block-intent intent.json
```

```json
{"schema_version": "semantic_block_intent.v1", "blocks": [
  {"block_id": "block.u1", "kind": "mcu_minimum_system", "anchor_kind": "module",
   "presentation": {"title": "ESP32-P4 core"}},
  {"block_id": "block.j3", "kind": "storage_interface", "anchor_kind": "external_interface_connector"},
  {"block_id": "block.u1.boot", "kind": "reset_boot", "anchor_kind": "module",
   "block_level": "subfunction", "parent_block_id": "block.u1",
   "member_object_refs": ["object.SW1", "object.R4"]}
]}
```

- Members. In a generated run each top-level block takes its members from the Stage 4
  `placement_intent.block_id` partition (persisted on every symbol as the hidden
  `kicad_auto_layout_block_id` property). Every Stage 4 block needs an intent entry; listing
  different members fails as a Stage 4 defect. Without a partition (an imported schematic), list
  `member_object_refs`. A subfunction lists only its own members, a subset of its parent's.
- Imported runs and leftover Stage 4 properties. In an imported run (`init --mode imported`) the
  `kicad_auto_layout_block_id` properties are a hint left by an earlier generation, not a
  contract: a top-level entry without `member_object_refs` takes the Stage 4 members of the same
  `block_id`, listed members win over the property, and a Stage 4 block without an intent entry is
  reported in `unclaimed_stage4_blocks` instead of failing. Leaving the properties in place is
  fine; to remove them, use one `edit_schematic_symbol_properties` call with `edits` and
  `delete_properties: ["kicad_auto_layout_block_id"]` per symbol.
- Mechanical parts. A placed symbol whose library definition has no pins (`Mechanical:MountingHole`,
  `Mechanical:Fiducial`, logos) belongs to no functional block, in either mode, whatever its
  `kicad_auto_layout_block_id` says. derive-blocks reports such symbols in `mechanical_references`
  and never asks for an intent entry; there is no mechanical block kind. A mounting hole with a pad
  pin (`MountingHole_Pad`) is wired, so it belongs to the block that owns its net.
- Anchor. Defaults to the member named by the block ID suffix (`block.u1` → `object.U1`); a
  subfunction inherits its parent's anchor and anchor kind. Do not list the parent anchor in a
  subfunction's `member_object_refs`; derive-blocks adds it to the derived members and rigid scope,
  because every published block's anchor is one of its members. Anchor kind
  `discrete_transistor` is only for the MOSFET or BJT that is the active device of a discrete
  `level_translator` (`block.q1` → `object.Q1`).
- Derived, never authored: `rigid_scope`, `service_relations` for every manifest
  `decoupling_service` whose provider is a member (plus any extra relations in the intent, such as
  `{"kind": "esd_protection", "protected_object_ref": "object.U1", "downstream_endpoint": "USB_D+"}`),
  and `relation_refs`.
- The command replaces every functional block of the manifest, completes `object_refs.json`,
  closes `semantic.functional_blocks`, `semantic.interfaces`, `semantic.service_relations` and
  `semantic.semantic_manifest`, and recomputes readiness. Any error leaves the manifest untouched.
  `compile-generated --block-intent intent.json` runs it right after compilation.

A `rigid_block_scope.v2` holds UUID- and `mcp_ref`-bound objects (a `v1` scope is refused; derive
the blocks again):

- `movable_symbols`: exactly the logical members, each with `object_ref_id`; it must equal
  `member_object_refs`.
- `owned_power_symbols`: power and PWR_FLAG symbols on a member pin or on a wire the block owns.
  They move with the block. The rail they name is global, so it is never a boundary net. They never
  belong in `movable_symbols` or `owned_graphics`.
- `owned_wires`, `owned_labels`, `owned_junctions`, `owned_no_connects`, `owned_texts`,
  `owned_rectangles`: the local closure. A wire is owned only when no non-power pin outside the
  block touches it.
- `owned_graphics`: non-symbol graphics only.
- `boundary_ports`: one entry per member pin that carries a global/hierarchical label or touches a
  wire into another block:
  `{"reference": "U1", "pin": "12", "position": [x, y], "role": "boundary",
  "label_uuids": [...], "net_names": ["SD_CMD"], "boundary_wire_uuids": []}`.
- `boundary_nets`: one entry per label name published at the boundary:
  `{"name": "SD_CMD", "label_type": "global_label", "label_uuids": [...],
  "ports": [{"reference": "U1", "pin": "12"}]}`.
- `shared_rail_wires`: unowned wires under one rail's power symbol that other blocks' pins also
  hang on: `{"net_name": "DOVDD", "wire_uuids": [...], "power_symbol_uuids": [...],
  "member_pins": [{"reference": "C21", "pin": "1"}]}`. Each member pin on one is a boundary port
  with `"role": "rail"` and the rail in `net_names`; the rail is global, never a boundary net. A
  rigid block move splits the rail without changing the netlist.
- `provenance`: `resolver`, `schematic_sha256`, and `member_source`
  (`stage4_placement_intent` or `block_intent`).

A direct wire from a member to a symbol in another block fails derivation unless it is a shared
rail; join blocks with labels. A subfunction scope is the part of its parent's scope its members
own. A free text or rectangle that lies inside two top-level blocks' bounds is owned only by the
block whose members sit nearest to it; derive-blocks reports each such item in
`settled_shared_graphics`.

## Recording recovered scopes

`semantic_bundle.py close-scopes --staging <staging> --scope <scope> [--scope ...]` moves scopes
into `covered_scopes`, removes them from the degraded/blocked/unresolved lists and readiness
blockers, and recomputes `schematic_ready`, `pcb_ready` (still false until every placement scope,
including `pcb_placement.antenna`, is closed) and `status`. Add `--recovered-serially` when the
orchestrator recovered the scope itself instead of a worker; the scope is then also listed in
`coverage.recovered_serially`. Validation requires every `recovered_serially` entry to be a
covered, degraded or blocked scope.

## Recovery input formats

`scripts/semantic_manifest.py recover-blocks` (imported route) proposes an anchor-owned block
hierarchy before intent is written. Both inputs are JSON arrays:

```json
[{"object_ref_id": "object.U1", "reference": "U1", "anchor_kind": "mcu"},
 {"object_ref_id": "object.J1", "reference": "J1", "anchor_kind": "external_interface_connector"},
 {"object_ref_id": "object.R4", "reference": "R4"}]
```

`--objects` lists graph-rebound objects; `anchor_kind` is set only on primary-anchor candidates.

```json
[{"block_id": "boot", "member_object_refs": ["object.R4", "object.SW1"],
  "service_relations": [{"kind": "strap_service", "provider_object_refs": ["object.R4"],
                         "served_object_ref": "object.U1",
                         "served_pins": ["EN"]}]},
 {"block_id": "usb", "member_object_refs": ["object.J1", "object.D1"], "service_relations": []}]
```

`--candidates` lists member groups. A group containing exactly one anchor joins that anchor's
top-level block; an anchorless group serving exactly one anchor becomes its subfunction; anything
else is a `shared_boundary` finding. The output (`semantic_block_recovery.v1`, with
`top_level_blocks`, `subfunctions`, `shared_boundary`) feeds `semantic_partition.py plan-workers
--recovery` and is the starting point for the block intent.

## Identifier conventions

Every binding step matches objects by exact ID, so each kind has one spelling:

- Schematic symbol: `object.<reference>`, with the reference spelled exactly as in the schematic
  (`object.C1`, `object.U1`). The schema pattern is `^object\.`. Never write `ref:C1`, a bare
  `C1` or a lower-case alias.
  `compile-generated` completes `object_refs.json` from the analysed snapshot (one row per placed
  symbol, `binding_basis: "schematic_snapshot"`). It also reports any artifact row whose ID breaks
  this convention as `semantic.object_ref_convention`.
- Functional block: `block_id`. In a generated run, reuse the Stage 4
  `placement_intent.block_id` verbatim; generation compares the two partitions. In a standalone
  run, use the ID that `semantic_partition.py plan-workers` assigns. `relation_refs` and
  `parent_block_id` point at these IDs.
- Service relation: `relation_id` matches `^relation\.` and is unique in the manifest; use
  `relation.<kind>.<provider reference, lower case>`, e.g. `relation.decouple.c1`. A relation's
  `group_id` is free text that groups relations serving one consumer rail.
- Source: `source_id` exactly as persisted by `sch-generation/scripts/source_store.py`, e.g.
  `source.datasheet.<hash12>` or `source.private.<sha256>`.

### Evidence references

A `pcb_guidance.v3` evidence entry is an object rather than a source-ID string:

```json
{"source_ref": "source.private.f013…ee33", "source_sha256": "sha256:f013…ee33",
 "source_page": 1, "section": "Connector edge access", "confidence": "high",
 "provenance": "user_confirmed"}
```

- `source_ref`, `source_sha256`, `source_page` (an integer ≥ 1), `confidence`
  (`high|medium|low`) and `provenance` are required. `section` is optional.
- `provenance` is one of `datasheet|source|user_confirmed|organization_profile|ai_inference`.
- A plain string citation (`source_refs`, `source_ref`, or a `source.*` entry of
  `evidence_refs`, such as the `--evidence-ref` of `semantic_manifest.py add-decoupling`) may add
  a locator after `#`: `source.datasheet.c36b24e45446#pins/VDD`. The closure resolves the part
  before `#` against `source_refs.json`; the locator is free text.
- `source_ref` must be a row of this bundle's `source_refs.json`, and `source_sha256` must equal
  that row's `sha256`.
- Authoritative (`must`/hard) guidance needs a non-`ai_inference` provenance and a valid page.

Contrast this with `power_tree.v1`, whose `rails[].evidence_refs` and
`forbidden_bridges[].evidence_refs` are plain source-ID strings.

To record a user's decision as evidence:

```text
printf '%s\n' "<the user's decision, verbatim, with date>" | \
  python3 ../sch-generation/scripts/source_store.py ingest-private --project-root <root> \
    --kind user_confirmation --stdin --filename component-roles-<date>.md \
    --title "User decision: component roles"
python3 scripts/semantic_bundle.py add-source --staging <semantic-staging> \
  --source-id source.private.<sha256> --provenance user_confirmed
```

`ingest-private` prints the new ID as `item.source_id` and keeps the file machine-local; it is never exported
to `sources/`. `add-source` copies the persisted record into `source_refs.json` after re-checking
the file hash, and prints an `evidence_ref_template` to fill in. The record's `local_path` must
lie inside the project; a public source that `source_store.py materialize` wrote as a symlink into
the global library blob store (`project_materialization: "symlink"`, the default) is accepted, and
the hash is checked on the blob. A symlink to anywhere else is refused. Generation finalize accepts such a
`user_confirmation` row even though generation's own source refs never listed it.

## Placement guidance v3

`pcb_guidance.v3` is the authoritative device-level placement artifact. Each placement item binds
the exact schematic object (`object_ref_id`, symbol UUID or `mcp_ref`, reference), exact MPN, and
footprint ID. Antenna-module items additionally publish antenna variant/type/local side, preferred
board edge, a local anchor feature such as the feed point, allowed rotations, along-edge freedom,
body/pad containment, antenna overhang strength, keepout restrictions, evidence page/hash,
confidence/provenance, and PCB-time checks. The anchor is a named local feature, never the whole
footprint bounding box.

First-class kinds are `edge_antenna_module`, `human_accessible_control`, `relative_placement`, `service_proximity`, and `envelope`.
`relative_placement` preserves direction, preferred side, alignment, edge access, served pin/pad
group, hard/soft strength, and optional minimum/maximum distance. Envelope roles are `physical`,
`land_pattern`, and `keepout`, expressed in footprint-local coordinates; final PCB coordinates are
always deferred to PCB generation.

Every `pcb_placement.*` scope has a `complete`, `partial`, `blocked`, or `not_applicable` entry.
Missing MPN, variant conflict, ambiguous/missing binding, footprint mismatch, or stale evidence
blocks only affected scopes. A scope may appear in handoff `covered_scopes` only when its placement
entry is `complete` or `not_applicable`. Thus a schematic-only-ready handoff cannot accidentally
authorize antenna placement.

### Component roles

No program classifies a component. The AI writes one `component_roles.v1` record per placed
schematic component (`references/schemas/component_roles.v1.schema.json`), and the programs only
check closure. `pcb_placement.component_roles` is `complete` exactly when every placed reference
has one valid record and no record has an open `needs_user`; it carries no guidance items. Any
other state keeps `pcb_ready=false`.

```json
{"schema_version": "component_roles.v1", "analysis_id": "sem-...", "items": [
  {"reference": "J2", "object_ref_id": "object.J2", "role": "connector",
   "description": "JST XH 4-pin vertical header for the encoder cable",
   "sources": [{"kind": "datasheet", "source_ref": "source.datasheet.ab12cd34ef56", "page": 2,
                "reasoning": "B4B-XH-A is a top-entry header"}],
   "connector": {"mounting": "vertical", "mating_face": "up", "edge_access": "required",
                 "access_edge": "vertical", "opening_direction": "up"}},
  {"reference": "U2", "object_ref_id": "object.U2", "role": "module",
   "description": "ESP32-S3-WROOM-1 with PCB antenna",
   "sources": [{"kind": "ai_judgement", "reasoning": "the symbol description says onboard antenna"}],
   "onboard_antenna": true, "antenna_side": "-y"}]}
```

- `role`: `connector`, `module`, `ic`, `protection`, `power_conversion`, `passive`,
  `crystal_oscillator`, `switch`, `indicator`, `electromechanical`, `antenna`, `mechanical`,
  `test_point` or `other`. Consumers read only `connector` and `onboard_antenna`; the rest is
  vocabulary for people.
- `sources` (non-empty). `kind` is `datasheet`, `web_page`, `user_confirmed` (each cites a
  `source_refs.json` row in `source_ref`, optionally with a `#locator`), `footprint_geometry` or
  `ai_judgement` (no `source_ref`). This is how the role cites, not the source store's kind: a
  web page is stored with `source_store.py --kind product_page|application_note|...`. `reasoning` is always required; for `ai_judgement` it is the
  whole argument. There is no placeholder source ref.
- `connector` (only on a connector record):
  - `mounting`: `vertical|right_angle|stacked|edge_mount|panel_mount`;
  - `mating_face`: `+x|-x|+y|-y|up`, in the library (front-side) footprint frame with KiCad's
    +y down; `up` is out of the mounting face, so a back-side part opens `down`;
  - `edge_access`: `required|preferred|not_required` (`not_required` needs `justification`);
  - `access_edge`: `top|right|bottom|left|nearest|internal|stacked|vertical`, and
    `opening_direction`: `outward|inward|up|down`. Side edges and `nearest` take `outward` or
    `inward`; `internal` takes `inward`, `up` or `down`; `stacked` and `vertical` take `up` or
    `down`. A `mating_face` of `up` needs `up`/`down`, an in-plane face needs
    `outward`/`inward`;
  - optional `cable_keepout_mm` (default 5), `max_edge_gap_mm` (default 2), `edge_margin_mm`,
    `along_mm`.
- `onboard_antenna`: required on `module`, `ic`, `antenna` and `other` records; `true` requires
  `antenna_side` (`+x|-x|+y|-y`, library frame). Every `true` record needs an
  `edge_antenna_module` item before `pcb_placement.antenna` may be `complete`, and the scope can
  never be `not_applicable` while one exists.
- `needs_user`: a question only the user can answer. Ask every open question in one batch.

PCB placement compiles each connector record into a hard edge anchor with one rotation;
pcb-review checks every footprint has a record, each connector opens as its record says and each
onboard antenna faces and reaches its nearest board edge. Neither reads `libraries/manifest.json`
for a mating face: the library manifest refuses a `mating_face` key.

The footprint assignment must match the schematic it is bound to. Validation compares every
assignment row that has a `reference` with the schematic symbol. A different footprint or `MPN`
(for example, a footprint swapped on the symbol after the assignment was compiled) is a stale
assignment error. Recompile the assignment instead of reusing the previous one.

#### Recovery input for `pcb_guidance.py recover`

`--recovery-input` is a JSON object; every key is optional. The sources every component-role
`source_ref` and provenance hash resolves against come from `--source-refs` (`source_refs.json`):

- `components`: `[{"binding": <binding>, "value": <symbol value>}]`, one per graph-rebound
  exact-MPN component. `binding` uses the `pcb_guidance.v3` binding shape. Build each one from the
  `footprint_assignment.json` row and the `object_refs.json` row of the same `object_ref_id`:

  ```json
  {"binding": {"object_ref_id": "object.U1", "reference": "U1",
               "symbol_uuid": "<object_refs row uuid>",
               "exact_mpn": "ESP32-P4NRW32", "symbol_lib_id": "kicad-auto:ESP32-P4",
               "footprint_lib_id": "kicad-auto:ESP32-P4_QFN104",
               "binding_key": "component-binding.v1:<hex from the footprint assignment row>",
               "binding_status": "unique", "variant_status": "exact"},
   "value": "ESP32-P4NRW32"}
  ```

  `binding_key` is the assignment row's `binding_key`; `footprint_lib_id` is its
  `selected_footprint`.
- `placement_requirements`: `{<exact MPN>: <datasheet placement semantics>}`. `--placement-evidence`
  replaces it.
- `relative_placements`: `relative_placement` guidance items passed through.

`--signal-declaration` is a JSON object with the AI's
`signal_paths`, `non_series_passives` and `special_net_classification` (differential pairs) arrays;
`--semantic-manifest`'s `power_tree` names the power nets. Recover writes a complete
`pcb_guidance.v3` with the `pcb_placement.antenna`, `pcb_placement.component_roles` and
`pcb_placement.signal_paths` scopes to `<staging>/pcb_guidance.json`, merges those placement
scopes into `<staging>/coverage.json` (other scopes kept, readiness recomputed) and prints the
two paths, each scope's status and the readiness. Nothing is merged by hand.

Device-level items:

- A role record with `onboard_antenna: true` whose exact-MPN placement evidence has
  `antenna_type` `onboard_pcb|onboard_chip|integrated`: `edge_antenna_module` plus physical,
  land-pattern and keepout `envelope` items in `pcb_placement.antenna`. Without an exact-MPN
  binding or fresh paged evidence the scope is `blocked` with that gap; no item is published with
  placeholder evidence.
- Nothing else publishes items unless `relative_placements` supplies them.

Only fresh `datasheet`, other persisted `source`, `organization_profile`, or `user_confirmed`
evidence can support authoritative guidance. `must` additionally requires exact source hash and
page. `ai_inference` is always `candidate`. Validate with:

```text
python3 scripts/pcb_guidance.py validate --guidance pcb_guidance.json \
  --object-refs object_refs.json --source-refs source_refs.json \
  --footprint-assignment footprint_assignment.json --component-roles component_roles.json \
  --signal-intent signal_intent.json --semantic-manifest semantic_manifest.json \
  --schematic <kicad_sch>
```

See `references/examples/pcb_guidance.json` for a directional antenna/control example with an
SD card clock path. It is illustrative and contains no component-family matching logic.

## Signal intent and signal paths

Signal intent is written before topology and bound to pins after it. Programs never classify a
signal or a part; the AI declares, the programs check closure only.

`signal_intent.json` (`signal_intent.v1`, `references/schemas/signal_intent.v1.schema.json`)
lists `interfaces[]`. Each names `interface_id`, `host_refs` and `device_refs` (reference
designators), `signals[]` and `match_groups[]`, with `evidence_refs`. Each signal names its net
(`signal`, the net name on the receiver side, e.g. `SD_CLK`), `class`
(`clock|high_speed|data|low_speed|analog`), `direction` (`unidirectional|bidirectional`),
`driver_side` (`host|device`; a bidirectional signal names `host`), `series_parts[]`
(`{ref, role, placement}`) and an optional `match_group` id. Intent names parts by reference and
signals by net name only, never pin aliases. A generated run writes it at requirements (with
`generation_id`; `requirements_receipt.v2` freezes it) and `compile-generated` copies it into the
staging with the `analysis_id`; a recover run writes it in the staging together with the paths.

`pcb_guidance.v3` `signal_paths[]` resolves every intent signal to pins. Each path has `path_id`,
`class`, `direction`, `driver` (unidirectional only) or `host` (bidirectional only), `receivers`
(pin aliases `U1.27`), `series_elements[]` in order from the driver side
(`{ref, driver_side_pin, role, placement}`, role
`source_termination|damping|protection|ac_coupling`, placement `near_driver|near_receiver`; `[]`
for a direct path), `branches[]` (`{ref, role}`, role `pull_up|pull_down|test_point`), an optional
`match_group` (`{group_id, reference_path, timing, evidence_refs}`) and `evidence_refs`.
`non_series_passives[]` (`{ref, reason, note?}`, reason
`divider|filter|led_current_limit|differential_termination|bias|other`) lists the two-pin
passives between two signal nets that are in series on no path.

```json
{"path_id": "sd_clk", "class": "clock", "direction": "unidirectional",
 "driver": "U1.27", "receivers": ["J2.5"],
 "series_elements": [{"ref": "R1", "driver_side_pin": "2", "role": "source_termination",
                      "placement": "near_driver"}],
 "branches": [],
 "match_group": {"group_id": "sdio", "reference_path": "sd_clk",
                 "timing": {"basis": "clock", "clock_mhz": 40,
                            "note": "slot 1 is non-UHS, so at most High Speed; the layout guide's +-50 mil is not the limit here",
                            "internal_skew": {"ps": 100, "note": "module layout unpublished; assumed"}},
                 "evidence_refs": ["source.application_note.bf25340cc588#supported-speed-modes", "source.private.aaef…71c9"]},
 "evidence_refs": ["source.private.aaef…71c9", "source.hardware_design_guide.8ccee98cd077#sdio"]}
```

`match_group.timing` (the same object in the intent and on every path of the group) says how the
group's skew budget is computed. PCB review judges the group in picoseconds, vias included. Use the
best `basis` the sources support:

| `basis` | Fields | Budget for Δ (member minus reference) | Highest level |
|---|---|---|---|
| `setup_hold` | `clock_mhz`, `launch_min_ns`, `launch_max_ns`, `setup_ns`, `hold_ns` | `hold - launch_min <= Δ <= T - launch_max - setup` | `must` |
| `limit` | `skew_ps` or `window_mm` | a hard limit a datasheet or standard states at this speed | `must` |
| `clock` | `clock_mhz` | `abs(Δ) <= 1 %` of the period; an estimate | `should` |
| `guide_window` | `window_mm` | a design guide's number with no known clock | `should` |

- `clock_mhz` is the fastest clock this design runs, from its brief and the host's documentation,
  not the fastest the part supports. `launch_*` is when data is valid at the driver's pins after
  the clock edge one period before the capture edge; every timing number comes from
  `evidence_refs`. Missing a host's output timing means `clock`, never a guessed `setup_hold`.
- A guide's number with a known clock stays `clock`; record the number and why it does not bind in
  `note`.
- `internal_skew` (`{ps, note}`) is the unmatched delay this board's copper does not show, inside a
  module or package. It widens the verdict's range, so an assumed figure belongs here with `note`
  saying so; `0` with a note when the endpoints are bare parts.

Closure (`signal_path_closure`, `scripts/signal_paths.py check`) has two sides plus resolution:

- **Interface paths.** Every member signal of every intent interface is covered by a path that
  traverses its net. A direct path such as SD_DAT0 still needs a path with `series_elements: []`.
- **Suspect passives.** Every two-pin `passive` of `component_roles.json` between two different
  nets that are not power nets (the semantic `power_tree`) is a series element or branch of some
  path, or is listed in `non_series_passives`. Reference prefixes and values are never read.
- **Resolution.** Every pin alias resolves to exactly one schematic pin; driver → series chain →
  every receiver is connected on the analysed netlist; a branch has a pin on the path's nets;
  a match group's reference path is a declared path of the same group. A series part from another
  circuit or a receiver that does not exist is an error.

The result is `pass`, `fail` or `unknown`. Something undeclared (an interface signal without a
path, a suspect passive not declared, no `signal_intent`, no `power_tree`) is `unknown`, never a
pass. An unresolvable path is `fail`. A path that disagrees with the intent is a `fail` conflict
naming where to go back: `return_to: "stage_4_topology"` when the netlist does not realise the
intent (an intent series part that the netlist does not put in series on that signal),
`return_to: "requirements"` when the declared path and the intent disagree on class, direction,
placement or match timing.

`pcb_placement.signal_paths` carries no guidance items and is `complete` exactly when closure
passes; a ready handoff requires it. `recover` sets it `partial` with every open item as a gap
when the closure is `unknown`, and `blocked` when it fails.

On the PCB side each series element compiles to one soft served-pad proximity toward the end its
placement names (driver or host for `near_driver`, the first receiver for `near_receiver`), and a
pull-up or pull-down branch to one toward the receiver; netlist inference never pulls a declared
part toward another neighbour.

`semantic_manifest.v1` carries `analysis_id` or the producing run's `generation_id`. A generation
value is producer provenance only, never a freshness input.

Use `scripts/semantic_manifest.py add-decoupling` to add a source-backed decoupling relation
atomically. The command requires exact provider/consumer pin bindings, rail, evidence refs, and an
approved constraint-profile ID; it always preserves the complete set of checks deferred to PCB.

In a generated run `compile-generated` already writes one `decoupling_service` per
`connectivity_contract.decoupling_capacitors` row (relation ID `relation.decouple.<capacitor>`,
`provenance: "sch_generation"`, `constraint_profile_id: "connectivity_contract.v1.decoupling"`,
evidence `connectivity_contract#/decoupling_capacitors/<index>`) and copies the contract's
`power_tree` into the manifest when the manifest has none. A row naming a symbol that is not
placed is listed in the compiler receipt's `derived.skipped` instead. Use `add-decoupling` only
for relations the contract does not declare.
