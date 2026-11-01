# SCH Review Tool Semantics

Use this reference when calling KiCad MCP tools or handling runtime API gaps.

## Backend and Runtime Confirmation

Use only the project-owned `kicad-auto-mcp` for core KiCad schematic access. The required list below
is the stable route; confirm these names after a backend/configuration change instead of enumerating
unrelated tool surfaces. Do not call or reinstall the legacy KiCAD-MCP-Server as a fallback.
`konnect` belongs to another project, so no `mcp__konnect__*` function is valid here.

Required single-sheet review tools:

1. `server_info`
2. `collect_schematic_review_evidence`
3. `read_schematic_summary`
4. `read_schematic_slice`
5. `read_schematic_slices`
6. `read_schematic_graph`
7. `list_schematic_refs`
8. `get_schematic_pin_locations`
9. `generate_netlist`
10. `run_erc`
11. `validate_connectivity_contract`
12. `run_schematic_static_checks`
13. `roundtrip_schematic`
14. `run_schematic_presentation_lint`
15. `resolve_effective_library_tables`
16. `refresh_symbol_index`
17. `refresh_footprint_index`
18. `inspect_schematic_editor_state`

If a tool exists in source but not in live discovery, treat it as a build/restart gap. Do not claim the runtime supports it until live discovery confirms it.

## Essential Review Tools

Schematic structure:

- `read_schematic_graph`
- `list_schematic_refs`
- `get_schematic_pin_locations`
- Netlist: `generate_netlist`

Rules/static checks:

- ERC: `run_erc`
- Typed design-intent connectivity: `validate_connectivity_contract`
- Static checks: `run_schematic_static_checks`
- Presentation hard/advisory geometry: `run_schematic_presentation_lint`

The normal review runner calls `collect_schematic_review_evidence(include_roundtrip=false)` once so
graph, refs, pins, netlist, ERC and static checks share one immutable snapshot binding. The optional
round-trip stage view only aliases those collected results and does not rerun netlist or ERC;
`roundtrip_schematic` owns an independent post-write round-trip check. Individual tools remain
available for scoped diagnostics and affected-check reruns.

The full graph is an artifact, not normal conversational output. On a given snapshot, persist
it once and return a compact summary containing counts, topology/check status, check summaries,
unsupported features and artifact refs. Use `read_schematic_summary`/`read_schematic_slice` or
the `summary | scoped | full` response profiles now exposed by the project server. Scope
diagnostics by reference, net, kind, block, region, changed ref or violation. Until those queries
cover every required selector, do not request `full`; the runner is the normal owner of complete
evidence. Request explicit full evidence/receipt only when an exact topology fingerprint is needed
for a binding operation. Never emit the same graph, refs and pins through multiple conversational tool calls.
When generation verification or evidence-closure receipts are available, pass them as optional
receipt hints to `collect_schematic_review_evidence`; they are hash-checked provenance only and do
not replace independent review checks.

`connectivity_contract_path` (on `collect_schematic_review_evidence` and
`run_schematic_static_checks`) is design intent, not provenance: the static NC rule then treats an
NC marker on a contract-declared `expected_nc` `power_out` pin as non-blocking
`expected_nc_power_out_pin`, the same rule generation's connectivity and final gates apply. An NC on
a `power_in` pin, or on any pin the contract does not declare, stays blocking
`required_pin_marked_no_connect`. The evidence records the contract's `path` and `sha256` under
`connectivity_contract`. For a generation handoff the runner passes the
`connectivity_contract.json` beside the handoff, after checking it against the `contract_sha256` of
the handoff's hash-bound `verification_receipt`; a mismatch blocks collection. A semantic-analysis
handoff binds no contract, so its review applies none.

The default MCP envelope uses `snapshot_ref` instead of a full file SHA. `read_schematic_slice`
accepts that reference directly (the legacy `expected_snapshot_sha256` input remains compatible),
so the model does not need to copy a 64-character digest. The review runner may resolve the one
persisted collection artifact locally for staging, but the model still receives only the compact
summary and scoped slices; a full MCP response is not part of the normal review workflow.

Rendering/evidence is optional for the deterministic single-sheet gate. Use a qualified external
read-only provider or local KiCad export when visual ambiguity requires it; record the provider and
artifact hash. Do not treat missing rendering as ERC/static-check coverage.

Datasheet/source evidence is read from the persisted generation handoff or datasheet cache. The
MCP does not perform implicit source acquisition during review.

Safe suggested-fix targets:

- `add_no_connect`
- `apply_atomic_schematic_patch` with the reviewed `expected_snapshot_sha256` (or returned
  `snapshot_ref`), a request ID, and a unique component reference/locator target for every
  destructive/edit operation. Legacy UUID-backed `mcp_ref` targets remain accepted. The op
  names are published in its input schema; an unknown op is rejected with that list.
  `set_graphic_geometry` moves, resizes or grid-snaps a frame/rectangle (`start`/`end`) or a text
  (`position`), with `snap_to_grid: true` for the `off_grid_graphic` fix.
- `add_schematic_net_label`
- `edit_schematic_symbol_properties`
- `autoplace_schematic_fields`

This list is exhaustive. Connectivity is written explicitly, one wire and one label at a time;
no tool derives it from pin-to-net intent, so a fix that would need such a tool is a review item
for generation to repair, not a fix a review can apply.

## Validation Envelope

`run_erc`, `run_schematic_static_checks`, `roundtrip_schematic`, `validate_schematic_milestone`
and `finalize_schematic_verification` return `success: true` whenever the check ran; the verdict is
`validation.verdict` (`verified`, `rejected` or `unavailable`) under `validation.policy_id`, with one
entry per check in `validation.checks` (`status`, `requirement`, `reason_code`, `counts`). A check
whose provider failed is `unavailable` with `reason_code: "provider_failed"` and never reads as a
pass; a check the caller turned off (`roundtrip_schematic(run_electrical_rules=false)` for ERC) is
`not_requested`. A malformed call is an error envelope (`success: false`, `error_code`).

## Runtime Gaps To Handle

- Hierarchy, bus, unresolved multi-unit behavior, and unresolved hidden-power behavior are
  unsupported and fail closed.
- `run_erc` preserves raw KiCad JSON and maps pin violations by KiCad UUID. Non-pin items that
  cannot be uniquely mapped remain `ambiguous_target`.
- `run_erc` uses `kicad-cli`; even with all severities enabled it does not guarantee GUI editor-load
  or symbol-library-resolution diagnostics. Report `cli_erc_clean` separately.
- `run_schematic_static_checks` covers native format, placed-symbol/footprint effective-table
  resolution, pin-pad contracts, grid integrity, NC integrity, orphan/floating/duplicate labels and
  presentation-hard frame/body/wire crossings. Its pre-ERC graph gate also blocks multiple names
  on one connected component, power-rail merges, and a capacitor whose pins resolve to one graph.
  `label_on_collinear_wire_joint` blocks a label whose anchor is only the touching point of two
  collinear wires (no pin, no third wire): the KiCad editor merges those wires on load and leaves
  the label unconnected, so GUI Update PCB splits a net that `kicad-cli`, ERC and this review all
  see joined. Move the label to its own wire end, or join the other wire on the pin side of it.
  It also reports `schematic.flow_through.same_net` as a blocking `must` when same-name passive
  pins on opposite sides of one symbol are on one net; this is the schematic-side guard for
  flow-through ESD/common-mode/series parts and is separate from PCB direct-routing checks.
  `mechanical_pad_on_signal_net` flags a footprint land (hold-down, mounting tab, exposed pad) that
  is at least 3x a normal contact's area or lies off the contact row, shares that contact's pin
  number, and resolves to a net that is neither ground nor unconnected. An off-row land is a
  blocking `must`; a land inside the contact envelope (an exposed/drain pad) is a non-blocking
  `should` to confirm against the datasheet. Letter-only designators (`SH`, `MP`), identical
  duplicate pads, vias on a pad and KiCad `TabPin<N>` tabs are not flagged. When the project has
  `libraries/manifest.json` (`project_library_manifest.v1`), every
  `grounded_hold_down_lands[].mapped_schematic_gnd_pin` must number a footprint pad at the declared
  position/size (`grounded_hold_down_footprint_mismatch`) and resolve to a ground net for every
  placed symbol using that footprint (`grounded_hold_down_pin_not_ground`). Blocking ones fail
  `schematic.footprint_contracts`. `check_footprint_pad_nets` runs only this check.
  An empty result covers only the explicitly reported
  check set and never implies GUI editor diagnostics are clean.
- `server_info` must expose `kicad_auto_mcp_server_info.v2`, build git SHA, and a runtime capability
  manifest whose deployed tool list matches live discovery. Background progress/cancel, queue
  fencing, and trace spans remain unsupported whenever their contract fields are `false`.
- An open Eeschema session can hold a stale in-memory model. Bind disk checks to the snapshot hash,
  protect unsaved GUI state, and require reload/reopen evidence before claiming
  `gui_editor_diagnostics_clean`.
- Datasheet acquisition remains a source-ingestion responsibility, not an MCP review side effect.

## Object Reference Policy

The model-facing selector is the canonical schematic reference. For symbols this is the KiCad
reference already visible on the sheet (`R1`, `C1`, `U1`); pins use a compact scoped form such as
`U1.3`; non-symbol objects use a deterministic scoped alias such as `wire:1` or `label:RESET#1`.
The backend maintains the alias-to-UUID/mcp_ref table for the current snapshot and resolves it only
at the guarded write boundary. Do not copy UUIDs, fingerprints, absolute paths, or full `mcp_ref`
objects into normal model context.

Backend evidence may retain `mcp_ref`:

```json
{
  "kind": "symbol | pin | net | wire | label | no_connect | text | erc_item",
  "schematicPath": "project/main.kicad_sch",
  "sheetPath": "/",
  "uuid": "kicad-object-uuid-if-present",
  "locator": {},
  "human_ref": "U3 pin 12 / net 3V3",
  "position": {"x": 100.0, "y": 50.0, "unit": "mm"},
  "fingerprint": "stable-hash"
}
```

Fallback keys:

- Symbol: `reference`; fallback `reference + libId + value + position`
- Pin: `reference + pinNumber/pinName + unit`; fallback endpoint position + parent symbol
- Net: `netName`; fallback connected pin set hash
- Wire: UUID or normalized `start/end`; fallback endpoints + connected objects hash
- Label: UUID or `text + labelType + position`; fallback nearest wire/pin
- No-connect: UUID or `componentRef + pinNumber + position`; fallback nearest pin endpoint
- ERC item: raw ERC item hash + parsed object refs; fallback rule/message + nearest object refs

## Round-Trip After Writes

After any applied fix:

1. Run `roundtrip_schematic`.
2. Inspect its snapshot/check summary and artifact refs; do not automatically repeat stages already
   captured by the composite result.
3. Re-read only changed refs and affected net/block slices, then let the backend remap the model
   aliases by UUID, locator, and fingerprint. If the alias is ambiguous or stale, stop with
   `ambiguous_target`/`stale_snapshot` rather than selecting a different object.
4. Rerun a standalone graph/netlist/ERC stage only if the composite result omitted or failed it.
5. If remapping is ambiguous, stop automatic fixes and report `ambiguous_target`.
