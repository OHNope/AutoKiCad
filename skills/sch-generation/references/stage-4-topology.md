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
  `power_tree` is a complete `power_tree.v1` document, schema
  `docs/contracts/pcb-generation/schemas/power_tree.v1.schema.json`: `schema_version`, `status`,
  `ground_net`, `rails[]` with `rail_id`, `net`, `nominal_voltage`, `direction`, `source_pins` and
  `sink_pins` (`{reference, pin, role}`, role from that schema's enum), `decoupling`,
  `evidence_refs` (source IDs as strings), and `forbidden_bridges[]` with `from_rail_id`,
  `to_rail_id`, `reason`, `evidence_refs`. `prepare_connectivity_contract` rejects any other shape
  and checks every endpoint pin against the snapshot. `scripts/schema_validate.py` resolves the
  reference, so validate the contract file with it before preparing.

For every IC-local decoupling capacitor, place the capacitor in this topology unit and wire its
rail pin to the served IC power pin with an explicit wire; a pair of labels does not make it local.
Its `decoupling_capacitors` entry carries the served IC `consumer_pin`, and the contract adds a
`local_connection_requirements` entry with `connectivity_mode: direct_local_wires` naming both pins,
which the connectivity gate checks against the drawn wires. Do not infer ownership from capacitor
value, reference, or shared named net. `place_block_attached_parts` draws that wire, together with
every other part that serves one exact pin.

Plan each block's pin-attached parts in one `place_block_attached_parts` call. Declare the
relation in the request, never by value, reference or shared net: each request is
`{part, owner_pin: {reference, pin}, role}` with role `decoupling` (optional `ground`, default
`GND`), `pullup`, `pulldown`, `shunt` or `series`. Before the call the part's near pin shares the
owner's net (rail symbol or label); a decoupling capacitor's other pin and a pull-down's or shunt's
far pin carry a ground symbol, a pull-up's far pin a rail symbol, and a series part's far pin
reaches its net through labels of one name. A part chained behind a series part (series R → LED →
GND) is a request whose `owner_pin` is that series part's far pin. The planner reserves every
waiting pin's lane, orders the parts (chains, series, decoupling, then pull/shunt rows), retries a
part that finds no pose ahead of the few placed before it, moves each part beside its pin, wires it
to the pin or its wiring, re-poses the far power symbol or redraws the far label on a stub, and
re-poses a rail symbol on the owner tip onto the new wiring. The new wire joins on the pin side of
an owner label and never continues straight on from it: the label keeps its own stub end, because
the KiCad editor merges two collinear wires that meet only at a label and then leaves the label
unconnected. Nets stay identical, every written object must read back with the planned geometry,
a result that leaves a label on such a joint fails with `label_on_collinear_wire_joint`, and a
result that adds any text overlap fails with `new_text_overlap`. A part already wired to its pin is re-planned with
the block when that wiring holds nothing else. Placements stay inside the sheet frame. A
decoupling capacitor the planner itself wired to one owner pin can be re-requested with another
owner pin on the same net, and its recorded wire is replaced (`rehomed_from`); a capacitor wired by
hand to another pin fails with `near_pin_shared`. List one block's parts per call, never a pin of
another block, with one exception: a series part declared in `signal_intent.json`. Add every
`local_connection_requirements` entry it returns to the contract.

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

Two outcomes keep the labels and are accepted, not repairs: a signal pin carrying more than two
parts (already wired plus requested; `pin_attachment_budget_exceeded`; rail and ground pins are
not counted) is too dense to draw beside the pin, and a part with no legal pose
(`no_legal_local_placement`) stays label-joined. Both come back as `advisories` in a successful
result; record them in the stage result and do not retry with a larger `search_radius_mm`.

Passive parts in this unit come from the Stage 2 preference lookup
([functional-blocks.md](functional-blocks.md)); a passive added here for the first time is looked
up with `resolve_component_preferences` (value, package, voltage, tolerance) before it is authored.

Use the live batch/preflight dimensions to assign rows. Isolate tall modules, connectors, and
multi-pin ICs unless the full preflight proves a shared row legal. The layout keeps every outward
pin tip at least 12.7 mm inside the sheet frame (`placement_bounds`) so power symbols, labels and
local capacitors attached there stay on the sheet. A later batch that adds a member to an existing
`block_id` (for example a test pad in a reopened `topology_write`) is placed beside that block's
region, not in a new row elsewhere; keep the block's `row`/`order` unchanged and give the new
member the next `member_order`.

Run one complete symbol/topology dry-run or public preflight. Repair blockers by changing semantic
relations, ordering, membership, spacing intent, contracts, or exact anchors—not coordinates. Apply
the validated unit once with fresh concurrency authority and require `applied: true`, `changed`
and one final `snapshot.after`. Re-read authoritative object/pin/net membership on that snapshot.

When the dry-run or preflight returns a `plan_id`, apply with that `plan_id` and omit the payload:
the server writes the operations it validated and re-checks the plan's snapshot binding itself, so
`plan_stale` (the snapshot moved, including by this plan's own committed write, which the write
receipt records) replaces a claim that two payloads matched. Send
the payload a second time only for a tool that issues no `plan_id`.

## The actual `topology_write` write sequence

No single MCP call applies a whole topology unit, so the prepared unit is written by this fixed
sequence under one `topology_write` token. Each step is one batched call (dry-run, then apply by
`plan_id` where the tool issues one); expect about 8–15 writes for a real board. Intermediate
writes get fast structural/grid checks only; they earn no block receipt and do not advance the
gate. Report the sequence as one stage result.

1. `batch_add_schematic_symbols`: every physical symbol with footprint receipt and
   `placement_intent`. Use a second batch only when the preflight splits out tall modules or
   connectors.
2. `reflow_schematic_blocks`: at most one audited pre-authoring pass, only when the layout crowds
   the sheet origin or another block. Run it before any power symbol or label so no stub is
   stranded.
3. `batch_add_standard_power_symbols`: every rail and `GND` attachment, anchored to pin
   `mcp_ref`s, together with every declared `PWR_FLAG` (see below). A rail and the flag on the
   same pin are posed as one pair whatever their order in the request.
4. `batch_add_schematic_net_labels`: block-boundary signals, anchored to pins or wire endpoints.
5. `place_block_attached_parts`, once per block: the block's IC-local decoupling capacitors and
   its declared pull-ups, pull-downs, shunts, series parts and chains, planned together and wired
   beside their owner pins (see the next section). It runs before NC closure.
6. `add_no_connects_to_unused_pins`: NC closure (see below).
7. `add_schematic_symbol` with `lib_id=power:PWR_FLAG`: only for a declared flag that step 3 could
   not carry (see below).
8. Write the connectivity contract and validate it: `bundle.py validate-artifact --staging
   <staging> --artifact connectivity_contract --path <contract>`. The `devices[].kind` values the
   validator knows and their required role keys are in the `$defs.device` description of
   `references/schemas/connectivity_contract.v1.schema.json`. Then call
   `build_topology_write_receipt`, which writes `topology_spec.json` from the snapshot, and
   complete `topology_write` with its `output_artifacts`.

A delete (`batch_delete_schematic_symbols`, `delete_schematic_objects`) that retracts an object
written by steps 1–7 is a repair and counts against the two-repair budget. Start the contract from
[examples/connectivity_contract.json](examples/connectivity_contract.json), not from another
project.

## Use one block model for placement and presentation

`placement_intent.block_id` names the top-level block that Stage 5 anchor recovery will derive, not
a free-form circuit name. Create exactly one block per primary anchor—an IC, MCU, SoC, module,
power converter, LDO, or external-interface connector—and build its id from that anchor's schematic
reference, for example `block.u1` for the MCU. Every dependent part joins the block of the anchor
it serves.

A subfunction such as reset/boot, an indicator, or a decoupling group is not a peer block. Stage 5
merges each subfunction into its parent's rigid scope, so a subfunction must occupy one contiguous
`member_order` band inside its parent block and must never claim its own `block_id`, `row`, or
`order`. A part serving two anchors is a shared-boundary item: assign it to exactly one anchor
block and record the reason in the block contract.

This keeps the rows Stage 4 lays out identical to the partition Stage 5 recovers and Stage 6
groups. If they disagree, Stage 6 has to reflow before it can create one native group per top-level
block; that reflow is a Stage 4 defect, not presentation work.

## One connection per repeated signal pin

A part that brings one signal out on several pins gives them the same pin name: Stamp-P4 pads 36
and 48 are both `G35_BOOT_RMII_TXD1`. The part already joins them inside, so the contract wires one
of them and leaves the rest to NC closure; wiring both only makes the PCB route copper between pads
that are one node. A brief that lists both pads ("BOOT on G35, pads 36/48") says where the signal
is available, not that both are connected. Choose the pad nearest the rest of that circuit on the
part's outline.

Wire every pin only when the datasheet asks for it. The connectivity gate blocks
`repeated_signal_pin_undeclared` on same-name bidirectional pins of one part sharing a non-rail net;
when such a group must stay fully wired, give one of its pins a `required_pins` item with
`expected_net` and a `repeated_pin_reason` citing the datasheet. Supply and ground pins are not
repeated signals: each one reaches its rail. Connector contacts (reference `J`/`P`) are exempt,
since a USB-C receptacle's two D+ contacts are both wired.

## Freeze NCs with the topology snapshot

Before completing `topology_write`, connect every required pin and call
`add_no_connects_to_unused_pins` under the same topology token. Add NC markers only to resolved
ordinary non-power unused pins. Hidden pins, power pins, unsupported units, ambiguity, and
passive/connector class exclusions remain skipped or blocking. Re-read to prove no required pin
was marked NC.

An unused `power_out` pin, such as a module's spare supply output, is the one power pin that may
take an NC. Declare it in the contract as `required_pins` `{reference, pin, expected_nc: true}`
and pass the same pins as `expected_nc_pins` to `add_no_connects_to_unused_pins`, which marks them
even on a connector or passive. The static gate then reports the marker as non-blocking
`expected_nc_power_out_pin` instead of `required_pin_marked_no_connect`. A `power_in` pin is never
waived: declaring one `expected_nc` fails the NC plan, and its marker stays blocking. Never add a
test pad or a dummy wire to keep an unused power output off the NC list.

The `topology_write` output snapshot must therefore already be the final ordinary topology. Do not
complete topology first and reopen `connectivity_contract` merely to add NC markers.

## Place every declared PWR_FLAG in that same snapshot

Model each rail from source boundary through protection and conversion, then place the required
flags while `topology_write` authority is still active—after NC closure and before the receipt:

1. Add `PWR_FLAG` only to a rail whose exact source object is on that rail and which has no real
   `power_out` pin of its own, typed by `source_kind`:
   - `external_supply`: the rail enters from off-board; the source is the connector pin.
   - `passive_conversion_output`: a converter or switch drives the rail only through a passive
     part, such as the buck inductor after a `power_out` SW pin or a load-switch MOSFET after a
     supplied rail. The source is that part's rail-side pin, and its other pin must sit on a net a
     real `power_out` pin (or an existing flag) drives; the validator rejects it otherwise.
   Place it in the step-3 power batch as `{rail: "PWR_FLAG", anchor, power_flag_intent}`, with
   the typed `power_flag_intent` and an `anchor` pin mcp_ref on the declared source pin; the batch
   checks the intent against the topology it produces. A flag added later uses
   `add_schematic_symbol` with `lib_id=power:PWR_FLAG` and the same intent and anchor. Never pass
   a literal `position`: the anchor puts the flag pin exactly on that terminal. On a 2.54 mm-pitch
   connector the flag shares its rail's outward stub, lengthened past the neighbouring pins'
   power graphics when needed, or takes a free perpendicular side of the pin; a capacitor wire
   leaving the pin outward no longer blocks it. Do not delete neighbouring power symbols to make
   room.
2. Never use `PWR_FLAG` to repair a missing wire, `pin_not_connected`, or an LDO/converter output
   that has its own `power_out` pin on the rail.
3. For USB-powered designs, evaluate the connector's VBUS input and GND return separately. A USB
   connector normally exposes passive/power-in pins rather than a real `power_out`; therefore both
   VBUS and GND may need a typed `PWR_FLAG` at their exact external-source objects. This is an
   evidence-based evaluation, not a rule to add both flags unconditionally.
4. `connectivity_contract.power_flags` then declares exactly the flags that already exist in that
   snapshot, each with its rail, source objects, and reason. Preparation, the static commit, and
   the precheck all run against one stable topology, so no gate is expected to report a
   declared-but-absent flag.
5. A flag is a non-visual ERC declaration; its pose and hidden Reference/Value fields follow
   [presentation.md](presentation.md#pin-attached-power-symbols-and-pwr_flag). Never clear,
   relabel, or omit a correct flag to reduce duplicate voltage text.

## Power tree

Compile `power_tree.v1` into `connectivity_contract.power_tree` before the semantic handoff: every
rail with its source and sink pins and roles, decoupling, and evidence. Same-voltage independent
domains get distinct nets and an explicit `forbidden_bridges` entry.

A real project rail without its own `power:<rail>` symbol (for example `+3V3_EXT`) still uses
power symbols, never labels: pass `rail` as the net name and `lib_id` naming the graphic
(`power:+3V3`). KiCad names the net by the symbol's Value, which is the rail; later symbols on
that rail reuse the same graphic.

## Persist the as-built topology spec

`topology_draft.json` is the resumable Stage 1/2 draft and stays a draft. The as-built
`topology_spec.json` has one producer: `build_topology_write_receipt` writes it to the staging
root from the final `topology_write` snapshot and binds it into the receipt. It is the only
version whose hash enters a receipt and the published bundle. Never write it by hand (from a
`kicad-cli` netlist export or the draft), never promote the draft in place, and never rewrite the
as-built spec afterwards.

Its shape is `references/schemas/topology_spec.v1.schema.json` (`bundle.py schema --artifact
topology_spec`). `source` binds the schematic `sha256` and the projection's electrical
fingerprint; `items` are, in this order:

| `kind` | Fields | Meaning |
| --- | --- | --- |
| `component` | `object_ref_id`, `reference`, `lib_id`, `value`, `footprint`, `mpn` | Every placed part, by reference. Power symbols are not components. |
| `net` | `name`, `nodes[]` of `{reference, pin, pin_function?, pin_type?}` | Every KiCad net with all its pins, under KiCad's exported name; an unwired pin is a one-node `unconnected-(...)` net. |
| `no_connect` | `reference`, `pin` | A pin carrying a no-connect marker. |
| `power_flag` | `net` | A net that carries a `PWR_FLAG`. |

## Prepare once, then commit by receipt

Do not call `validate_schematic_functional_block_connectivity` per block in atomic topology mode,
and do not submit the complete manifest to multiple validators. After `topology_write` completes:

1. Call `prepare_connectivity_contract` once with the schematic path, persisted contract path, and
   exact file SHA-256. It performs contract-shape/schema checks plus aggregate connectivity,
   required-pin/NC, rail, functional-block, and local-connection validation on one snapshot. Keep
   its `receipt_id` (`sha256:<hash of the persisted preparation receipt file>`, returned even in
   compact responses); it is the `receipt_id` of `commit_connectivity_gate`, `precheck_power_flags`
   and `close_power_flags` and the `contract_receipt_id` of `finalize_schematic_verification`.
   Never pass the receipt path. Do not send the manifest again.
2. Call `commit_connectivity_gate` with that `receipt_id` and the fresh
   `connectivity_contract` token. It verifies receipt/snapshot/phase binding and runs only the
   static workflow gate. Require `gate_passed=true`.
3. A failed preparation returns to `topology_write` with one aggregate diagnostic. A failed static
   commit also reopens `topology_write`; never query or retry per block.

The `power_flags` phase then only proves the closure that already exists:

1. Call the read-only `precheck_power_flags` with the same preparation `receipt_id` and current
   phase token. It may inspect only the bounded KiCad ERC power-driver class plus declared/actual
   PWR_FLAG policy; it must not rerun the full connectivity contract or mutate/advance the
   workflow. It is expected to pass on its first call.
2. `pwr_flag_symbol_not_yet_placed` with `outstanding_work_only=true` means a declared flag was
   missed in the topology snapshot. Place exactly that flag with `add_schematic_symbol` under the
   `power_flags` token and re-run; this is outstanding work, not a failed attempt against the
   failure budget.
3. `pwr_flag_rail_mismatch`, `undeclared_pwr_flag`, and `missing_power_flag_candidate` mean the
   contract and the topology disagree. A flag the precheck discovers late stays undeclared until
   the contract is amended and re-committed through the documented reopen route; do not close the
   phase around it.
4. Only after the precheck passes, call `close_power_flags` with the same preparation `receipt_id`
   and current phase token. On the same schematic snapshot, close reuses the process-local
   precheck result bound to `(receipt_id, snapshot SHA)`; if the snapshot changed, it validates
   declared/actual PWR_FLAG policy and reruns the bounded KiCad ERC power-driver class. A non-empty
   `missing_power_flag_candidates` blocks the gate and
   identifies the rail plus candidate external source objects while Stage 4 authority is still
   active. Its passed receipt freezes topology and issues semantic authority.

## Failure budget

Record every preflight/compile failure with `record_schematic_generation_compile_failure`. The
budget counts per `failure_class` within the current phase, whatever the input digest:
`attempt_count` is the number of failures of that class so far, and the second one sets
`diagnosis_required` (the batch diagnostic lists every recorded `input_digests`). A tweaked input
is not a fresh attempt. Then aggregate all endpoint collisions, grid/bounds, missing/duplicate
terminals, footprint/symbol, constraint, and provider errors, and resume with
`resume_schematic_generation_after_batch_diagnosis` only after the diagnosis produces a digest
none of the recorded failures used. Reopening or leaving the phase resets its classes. Never issue
a blind third attempt.

ERC and presentation lint are not per-block validators. Do not add an initial-topology milestone to
the three gates above. Use a milestone only after a bounded critical repair when required, and use
the dedicated final verifier at publication.
