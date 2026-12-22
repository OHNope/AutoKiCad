# Stage 4: Atomic Topology and Connectivity Gates

Enter with complete library/source receipt closure and a persisted topology draft. Exit only when
one final topology snapshot—including NC closure and every required `PWR_FLAG`—produces one
reusable connectivity preparation receipt, passes the workflow/static gate, and closes PWR_FLAG
policy.

## Prepare one atomic topology unit

Build the complete ordinary symbol set and all explicit pin-level connectivity before applying any
part of the prepared unit:

- every physical symbol carries the exact table-resolved `footprint` and matching fresh
  `footprint_resolution_id`;
- every symbol carries live-schema-complete semantic `placement_intent`, including stable
  `block_id`, integer row/order/member ordering, and no caller-authored coordinate;
- every required connection names exact pins/terminals and intended net membership;
- GND attachments use `power:GND`; boundary labels bind exact pin or UUID-backed wire endpoints;
- required-pin allowlist and conservative no-connect exclusions are complete;
- `connectivity_contract.v1` declares every block plus exact rail/pin-set assertions. Its optional
  `power_tree` is a complete `power_tree.v1` document (schema
  `docs/contracts/pcb-generation/schemas/power_tree.v1.schema.json`); `prepare_connectivity_contract` rejects any other shape and checks every endpoint
  pin against the snapshot.

For every IC-local decoupling capacitor, place the capacitor in this topology unit and wire its
rail pin to the served IC power pin with an explicit wire; a pair of labels does not make it local.
Its `decoupling_capacitors` entry carries the served IC `consumer_pin`, and the contract adds a
`local_connection_requirements` entry with `connectivity_mode: direct_local_wires` naming both pins,
which the connectivity gate checks against the drawn wires. Do not infer ownership from capacitor
value, reference, or shared named net.

Plan each block's pin-attached parts in one `place_block_attached_parts` call. Declare the
relation in the request (`part`, `owner_pin`, `role`), never by value, reference or shared net.
Before the call, the part's near pin shares the owner's net (rail symbol or label); a decoupling
capacitor's other pin and a pull-down's or shunt's far pin carry a ground symbol, a pull-up's far
pin a rail symbol, and a series part's far pin reaches its net through labels of one name. A
result that would leave a label on a collinear wire joint fails with
`label_on_collinear_wire_joint` (the KiCad editor merges such wires and orphans the label). On a
dense pin row the planner may redraw an owner pin's label stub so the part can join
(`owner_label_moved`: the label on the pin tip or at the end of a longer stub); that is the planned
result, not a repair target. A
decoupling capacitor the planner itself wired to one owner pin can be re-requested with another
owner pin on the same net, and its recorded wire is replaced (`rehomed_from`); a capacitor wired by
hand to another pin fails with `near_pin_shared`. List one block's parts per call, never a pin of
another block, with one exception: a series part declared in `signal_intent.json`. Add every
`local_connection_requirements` entry it returns to the contract. Its `advisories`
(`pin_attachment_budget_exceeded`, `no_legal_local_placement`) keep their labels and are accepted
results, not repairs: record them in the stage result and do not retry with a larger
`search_radius_mm`.

Series parts follow the interface intent written at requirements, already on the first topology
pass. A part in some signal's `series_parts` belongs to the block its `placement` names:
`near_driver` to the block of the driving side (the `driver_side` refs: host or device; a
bidirectional signal's host), `near_receiver` to the block of the receiving side. Its
`place_block_attached_parts` request (`role: series`) goes into that block's call, and its
`owner_pin` is the pin it serves on that side even when that pin's symbol anchors another block
(SD_CLK: `R1` is `near_driver`, so it joins U1's block with `owner_pin` `U1.27`, never J2's). Never
place a declared series part by "the anchor it serves" when it sits between two anchors, and never
move it to the other side later: if the drawn topology cannot follow the intent, stop and revise
the intent at requirements instead.

Passive parts in this unit come from the Stage 2 preference lookup
([functional-blocks.md](functional-blocks.md)); a passive added here for the first time is looked
up with `resolve_component_preferences` (value, package, voltage, tolerance) before it is authored.

Use the live batch/preflight dimensions to assign rows. Isolate tall modules, connectors, and
multi-pin ICs unless the full preflight proves a shared row legal. A later batch that adds a
member to an existing `block_id` (for example a test pad in a reopened `topology_write`) is placed
beside that block's region: keep the block's `row`/`order` unchanged and give the new member the
next `member_order`.

Run one complete symbol/topology dry-run or public preflight. Repair blockers by changing semantic
relations, ordering, membership, spacing intent, contracts, or exact anchors—not coordinates. Apply
the validated unit once with fresh concurrency authority and re-read authoritative
object/pin/net membership on the final snapshot.

## Labels and power symbols

- Every GND connection uses the standard `power:GND` symbol, including a local capacitor, switch,
  connector, ESD, regulator, or MCU pin. Never place a `GND` net label.
- A real project rail without its own `power:<rail>` symbol (`+3V3_EXT`) still uses power
  symbols, never labels: `rail` is the net name and `lib_id` names the graphic (`power:+3V3`).
- Keep a named label only when no standard symbol preserves the required net name or when the
  label is an intentional block port. Interface labels (`USB_D+`, `EN`, `IO0`) appear only where
  they cross a block boundary; wire their local pull-ups, buttons, capacitors, and protection
  parts directly.
- Never rename a rail solely to obtain a library power symbol during `revise`; that is a topology
  change unless explicitly confirmed.
- Anchor labels, power symbols and `PWR_FLAG` to pin `mcp_ref`s (or a wire `mcp_ref` with
  `start`/`end`); the server picks the pose and the stub. If a label directly on a pin is
  explicitly required, express the exact wire/label objects through a dry-run structured patch.
- `power_attachment_no_clear_slot` means no overlap-free pose exists; its `alternative_pins`
  lists other pins on the same net where the symbols fit (anchor there instead), and an empty list
  means no pin on that net has room. `pin_power_attachment_conflict` means the pin already has a
  rail symbol or flag of that kind. Neither is repaired by supplying coordinates, and never by
  deleting neighbouring power symbols to make room.

## The actual `topology_write` write sequence

No single MCP call applies a whole topology unit, so the prepared unit is written by this fixed
sequence under one `topology_write` token. Each step is one batched call (dry-run, then apply by
`plan_id`); expect about 8–15 writes for a real board. Intermediate writes get fast
structural/grid checks only; they earn no block receipt and do not advance the gate. Report the
sequence as one stage result.

1. `batch_add_schematic_symbols`: every physical symbol with footprint receipt and
   `placement_intent`. Use a second batch only when the preflight splits out tall modules or
   connectors.
2. `reflow_schematic_blocks`: at most one audited pre-authoring pass, only when the layout crowds
   the sheet origin or another block. Run it before any power symbol or label so no stub is
   stranded.
3. `batch_add_standard_power_symbols`: every rail and `GND` attachment, together with every
   declared `PWR_FLAG` (see below).
4. `batch_add_schematic_net_labels`: block-boundary signals, anchored to pins or wire endpoints.
5. `place_block_attached_parts`, once per block: the block's IC-local decoupling capacitors and
   its declared pull-ups, pull-downs, shunts, series parts and chains. It runs before NC closure.
6. `add_no_connects_to_unused_pins`: NC closure (see below).
7. `add_schematic_symbol` with `lib_id=power:PWR_FLAG`: only for a declared flag that step 3 could
   not carry.
8. `../datasheets/scripts/design_rules.py check --schematic <root .kicad_sch>`: fix every violation
   and answer every question now, while the topology can still change; the final verifier and
   `$sch-review` judge the same rules. Answers and the user's exceptions go in
   `schematic-rule-answers.json` (`../../sch-review/references/design-rules.md`), never in the drawing.
9. Write the connectivity contract, starting from
   [examples/connectivity_contract.json](examples/connectivity_contract.json), not from another
   project, and validate it: `bundle.py validate-artifact --staging <staging> --artifact
   connectivity_contract --path <contract>`. The `devices[].kind` values the validator knows and
   their required role keys are in the `$defs.device` description of
   `references/schemas/connectivity_contract.v1.schema.json`. Then complete `topology_write` with
   the `output_artifacts` of `build_topology_write_receipt`.

A delete (`batch_delete_schematic_symbols`, `delete_schematic_objects`) that retracts an object
written by steps 1–7 is a repair and counts against the two-repair budget.

## Use one block model for placement and presentation

`placement_intent.block_id` names the top-level block that Stage 5 anchor recovery will derive, not
a free-form circuit name. Create exactly one block per primary anchor—an IC, MCU, SoC, module,
power converter, LDO, external-interface connector, or the transistor of a discrete level
shifter—and build its id from that anchor's schematic
reference, for example `block.u1` for the MCU. Every dependent part joins the block of the anchor
it serves.

A subfunction such as reset/boot, an indicator, or a decoupling group is not a peer block. Stage 5
merges each subfunction into its parent's rigid scope, so a subfunction must occupy one contiguous
`member_order` band inside its parent block and must never claim its own `block_id`, `row`, or
`order`. A part serving two anchors is a shared-boundary item: assign it to exactly one anchor
block and record the reason in the block contract.

If the Stage 4 rows and the Stage 5 partition disagree, Stage 6 would have to reflow before it can
create one native group per top-level block; that reflow is a Stage 4 defect, not presentation
work.

## One connection per repeated signal pin

A part that brings one signal out on several pins gives them the same pin name (Stamp-P4 pads 36
and 48 are both `G35_BOOT_RMII_TXD1`). The part already joins them inside, so the contract wires one
of them, the pad nearest the rest of that circuit, and leaves the rest to NC closure. A brief that
lists both pads says where the signal is available, not that both are connected.

Wire every pin only when the datasheet asks for it. The connectivity gate blocks
`repeated_signal_pin_undeclared` on same-name bidirectional pins of one part sharing a non-rail net;
when such a group must stay fully wired, give one of its pins a `required_pins` item with
`expected_net` and a `repeated_pin_reason` citing the datasheet. Supply and ground pins are not
repeated signals: each one reaches its rail. Connector contacts (reference `J`/`P`) are exempt.

## Freeze NCs with the topology snapshot

Before completing `topology_write`, connect every required pin and call
`add_no_connects_to_unused_pins` under the same topology token. Add NC markers only to resolved
ordinary non-power unused pins. Hidden pins, power pins, unsupported units, ambiguity, and
passive/connector class exclusions remain skipped or blocking. Re-read to prove no required pin
was marked NC.

An unused `power_out` pin, such as a module's spare supply output, is the one power pin that may
take an NC. Declare it in the contract as `required_pins` `{reference, pin, expected_nc: true}`
and pass the same pins as `expected_nc_pins`. The static gate then reports the marker as
non-blocking `expected_nc_power_out_pin` instead of `required_pin_marked_no_connect`. A `power_in`
pin is never waived. Never add a test pad or a dummy wire to keep an unused power output off the
NC list.

The `topology_write` output snapshot must therefore already be the final ordinary topology. Do not
complete topology first and reopen `connectivity_contract` merely to add NC markers.

## Place every declared PWR_FLAG in that same snapshot

Model each rail from source boundary through protection and conversion, then place the required
flags while `topology_write` authority is still active:

1. Add `PWR_FLAG` only to a rail whose exact source object is on that rail and which has no real
   `power_out` pin of its own, typed by `source_kind`:
   - `external_supply`: the rail enters from off-board; the source is the connector pin.
   - `passive_conversion_output`: a converter or switch drives the rail only through a passive
     part, such as the buck inductor after a `power_out` SW pin or a load-switch MOSFET after a
     supplied rail. The source is that part's rail-side pin, and its other pin must sit on a net a
     real `power_out` pin (or an existing flag) drives.
   Place it in the step-3 power batch as `{rail: "PWR_FLAG", anchor, power_flag_intent}`, anchored
   to the declared source pin; a flag added later uses `add_schematic_symbol` with
   `lib_id=power:PWR_FLAG` and the same intent and anchor. Never pass a literal `position`.
2. Never use `PWR_FLAG` to repair a missing wire, `pin_not_connected`, or an LDO/converter output
   that has its own `power_out` pin on the rail.
3. For USB-powered designs, evaluate the connector's VBUS input and GND return separately. A USB
   connector normally exposes passive/power-in pins rather than a real `power_out`; therefore both
   VBUS and GND may need a typed `PWR_FLAG` at their exact external-source objects. This is an
   evidence-based evaluation, not a rule to add both flags unconditionally.
4. `connectivity_contract.power_flags` then declares exactly the flags that already exist in that
   snapshot, each with its rail, source objects, and reason.
5. A flag is a non-visual ERC declaration; the writer hides its Reference and Value. Never clear,
   relabel, or omit a correct flag to reduce duplicate voltage text.

## Power tree

Compile `power_tree.v1` into `connectivity_contract.power_tree` before the semantic handoff: every
rail with its source and sink pins and roles, decoupling, and evidence. Same-voltage independent
domains get distinct nets and an explicit `forbidden_bridges` entry.

## Persist the as-built topology spec

`topology_draft.json` stays a draft. The as-built `topology_spec.json` has one producer:
`build_topology_write_receipt` writes it from the final `topology_write` snapshot and binds it. It
is the only version whose hash enters a receipt and the published bundle. Never write it by hand
(from a `kicad-cli` netlist export or the draft), never promote the draft in place, and never
rewrite the as-built spec afterwards.

## Prepare once, then commit by receipt

Do not call `validate_schematic_functional_block_connectivity` per block in atomic topology mode,
and do not submit the complete manifest to multiple validators. After `topology_write` completes:

1. Call `prepare_connectivity_contract` once with the schematic path, persisted contract path, and
   exact file SHA-256. Keep its `receipt_id`: it is the `receipt_id` of
   `commit_connectivity_gate`, `precheck_power_flags` and `close_power_flags` and the
   `contract_receipt_id` of `finalize_schematic_verification`. Never pass the receipt path. Do not
   send the manifest again.
2. Call `commit_connectivity_gate` with that `receipt_id` and the fresh `connectivity_contract`
   token. Require `gate_passed=true`.
3. A failed preparation or static commit returns to `topology_write` with one aggregate
   diagnostic; never query or retry per block.

The `power_flags` phase then only proves the closure that already exists:

1. Call `precheck_power_flags` with the same `receipt_id` and current phase token. It is expected
   to pass on its first call.
2. `pwr_flag_symbol_not_yet_placed` with `outstanding_work_only=true` means a declared flag was
   missed in the topology snapshot. Place exactly that flag with `add_schematic_symbol` under the
   `power_flags` token and re-run; this is outstanding work, not a failed attempt against the
   failure budget.
3. `pwr_flag_rail_mismatch`, `undeclared_pwr_flag`, and `missing_power_flag_candidate` mean the
   contract and the topology disagree. A flag the precheck discovers late stays undeclared until
   the contract is amended and re-committed through the documented reopen route; do not close the
   phase around it.
4. Only after the precheck passes, call `close_power_flags` with the same `receipt_id` and current
   phase token. A non-empty `missing_power_flag_candidates` blocks the gate. Its passed receipt
   freezes topology and issues semantic authority.

## Failure budget

Record every preflight/compile failure with `record_schematic_generation_compile_failure`. The
budget counts per `failure_class` within the current phase, whatever the input digest: the second
failure of a class sets `diagnosis_required`. A tweaked input is not a fresh attempt. Then
aggregate all endpoint collisions, grid/bounds, missing/duplicate terminals, footprint/symbol,
constraint, and provider errors, and resume with
`resume_schematic_generation_after_batch_diagnosis` only after the diagnosis produces a digest
none of the recorded failures used. Reopening or leaving the phase resets its classes. Never issue
a blind third attempt.

ERC and presentation lint are not per-block validators. Do not add an initial-topology milestone to
the three gates above. Use a milestone only after a bounded critical repair when required, and use
the dedicated final verifier at publication.
