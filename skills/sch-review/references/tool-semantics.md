# SCH Review Tool Semantics

Use this reference when calling KiCad MCP tools or handling runtime API gaps.

## Evidence Collection

The normal review runner calls `collect_schematic_review_evidence(include_roundtrip=false)` once so
graph, refs, pins, netlist, ERC and static checks share one immutable snapshot binding.
`roundtrip_schematic` owns an independent post-write round-trip check. Individual tools remain
available for scoped diagnostics and affected-check reruns.

The full graph is an artifact, not conversational output: persist it once per snapshot and read it
through `read_schematic_summary` and `read_schematic_slice`/`read_schematic_slices`. Do not request
the `full` profile in a normal review; the runner is the owner of complete evidence. Request explicit
full evidence only when a binding operation needs an exact topology fingerprint. Never emit the
same graph, refs and pins through multiple conversational tool calls.

`connectivity_contract_path` (on `collect_schematic_review_evidence` and
`run_schematic_static_checks`) is design intent, not provenance. An NC on a contract-declared
`expected_nc` `power_out` pin is the non-blocking `expected_nc_power_out_pin`; an NC on a
`power_in` pin, or on any pin the contract does not declare, stays blocking
`required_pin_marked_no_connect`. For a generation handoff the runner passes the
`connectivity_contract.json` beside the handoff, after checking it against the `contract_sha256` of
the handoff's hash-bound `verification_receipt`; a mismatch blocks collection. A semantic-analysis
handoff binds no contract, so its review applies none.

The default MCP envelope uses `snapshot_ref` instead of a full file SHA; pass it to
`read_schematic_slice(s)` as `expected_snapshot_ref` (a full `sha256:<hex>` digest is accepted too).
The runner may resolve the persisted collection artifact locally for staging, but the model still
receives only the compact summary and scoped slices.

Rendering/evidence is optional for the deterministic single-sheet gate. Use a qualified external
read-only provider or local KiCad export when visual ambiguity requires it; record the provider and
artifact hash. Do not treat missing rendering as ERC/static-check coverage.

Datasheet/source evidence is read from the persisted generation handoff or datasheet cache. The
MCP does not perform implicit source acquisition during review.

`apply_atomic_schematic_patch` needs the reviewed `expected_snapshot_ref` (or returned
`snapshot_ref`), a request ID, and a unique component reference/locator target for every
destructive/edit operation.

## Validation Envelope

`run_erc`, `run_schematic_static_checks`, `roundtrip_schematic`, `validate_schematic_milestone`
and `finalize_schematic_verification` return `success: true` whenever the check ran; the verdict is
`validation.verdict` (`verified`, `rejected` or `unavailable`) under `validation.policy_id`, with one
entry per check in `validation.checks` (`status`, `requirement`, `reason_code`, `counts`). A check
whose provider failed is `unavailable` with `reason_code: "provider_failed"` and never reads as a
pass; a check the caller turned off (`roundtrip_schematic(run_electrical_rules=false)` for ERC) is
`not_requested`. A malformed call is an error envelope (`success: false`, `error_code`).

## Runtime Gaps To Handle

- `run_erc` preserves raw KiCad JSON and maps pin violations by KiCad UUID. Non-pin items that
  cannot be uniquely mapped remain `ambiguous_target`.
- `run_schematic_static_checks` covers native format, placed-symbol/footprint effective-table
  resolution, pin-pad contracts, grid integrity, NC integrity, orphan/floating/duplicate labels and
  presentation-hard frame/body/wire crossings. Its pre-ERC graph gate also blocks multiple names
  on one connected component, power-rail merges, and a capacitor whose pins resolve to one graph.
  `label_on_collinear_wire_joint` blocks a label whose anchor is only the touching point of two
  collinear wires (no pin, no third wire): the KiCad editor merges those wires on load and leaves
  the label unconnected, so GUI Update PCB splits a net that `kicad-cli`, ERC and this review all
  see joined. Move the label to its own wire end, or join the other wire on the pin side of it.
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
  `schematic.footprint_contracts`. An empty result covers only the explicitly reported check set
  and never implies GUI editor diagnostics are clean.
- `server_info` must expose `kicad_auto_mcp_server_info.v2`, build git SHA, and a runtime capability
  manifest whose deployed tool list matches live discovery.

## Object Reference Policy

The model-facing selector is the canonical schematic reference. For symbols this is the KiCad
reference already visible on the sheet (`R1`, `C1`, `U1`); pins use a compact scoped form such as
`U1.3`; non-symbol objects use a deterministic scoped alias such as `wire:1` or `label:RESET#1`.
The backend maintains the alias-to-UUID/`mcp_ref` table for the current snapshot and resolves it
only at the guarded write boundary.

## Round-Trip After Writes

After any applied fix:

1. Run `roundtrip_schematic`.
2. Inspect its snapshot/check summary and artifact refs; do not automatically repeat stages already
   captured by the composite result.
3. Re-read only changed refs and affected net/block slices, then let the backend remap the model
   aliases. If an alias is ambiguous or stale, stop automatic fixes with
   `ambiguous_target`/`stale_snapshot` rather than selecting a different object.
4. Rerun a standalone graph/netlist/ERC stage only if the composite result omitted or failed it.
