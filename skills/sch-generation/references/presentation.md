# Schematic Presentation

Treat presentation as a topology-preserving compilation stage after semantic connectivity exists.

Apply the live-schema, dry-run/apply, failure-budget, single-writer, and coordinate boundaries from
`SKILL.md`. This reference adds only presentation-specific rules.

## Core policy

For a freshly generated schematic, Stage 4 already owns pin-side placement, short orthogonal local
wires, explicit boundary labels, standard power symbols, and NC closure. Stage 6 consumes those
objects as frozen input. Its ordinary writes are limited to rigid whole-block movement, visible
field placement, group/frame/title materialization, and visual lint/render verification.

Do not use presentation to recover semantic intent, place individual dependent symbols, create or
replace boundary labels, add power symbols, or invent connectivity. A `revise` run that needs local
wire/label geometry repair must use the single transaction described below; a topology change must
reopen `topology_write`.

## Frozen labels and power

- Stage 4 replaces repeated `GND`, `+3V3`, `+5V`, `VCC`, `VDD`, and similar rail labels with
  matching standard power symbols when the symbol preserves the exact net name. Stage 6 verifies
  that result but does not repeat it.
- `GND` has no label exception: every GND connection must be expressed with the standard
  `power:GND` symbol, including a local capacitor, switch, connector, ESD, regulator, or MCU pin.
  Never call `add_schematic_net_label` with `GND`; return to Stage 4 if the required
  `add_standard_power_symbol(rail="GND")` object is missing.
- Keep a named label when no standard symbol preserves the required net name, such as a
  project-specific `VBUS_5V`, or when the label is an intentional block port.
- Keep interface labels such as `USB_D+`, `USB_D-`, `EN`, and `IO0` only where they cross a block
  boundary. Wire their local pullups, buttons, capacitors, and protection parts directly.
- Never rename a rail solely to obtain a library power symbol during `revise`; that is a topology
  change unless explicitly confirmed.
- Detect duplicate labels, floating labels, labels attached to more than one wire, and nearby
  same-name labels during lint and after the exceptional local-routing transaction.

## Frozen stub labels

- Do not place ordinary named signal labels directly on chip pin endpoints by default. Pin text and
  label text frequently overlap even when the electrical connection is valid.
- In Stage 4, block-boundary signals explicitly draw a short orthogonal wire from the pin and place
  the label at the wire endpoint. Pass the exact pin `mcp_ref` to `add_schematic_net_label`; its
  deterministic resolver uses a 2.54 mm default stub (two grid intervals), the pin's outward
  direction, and the 1.27 mm grid. AI selects the electrical anchor but never submits the final
  endpoint coordinate. For an existing wire, pass its UUID-backed `mcp_ref` and `start` or `end`.
- Before a compiled topology/layout plan or a stub batch is applied, check all existing and proposed
  pin, wire, label, no-connect and stub endpoints together. A shared coordinate is illegal unless
  it is an explicitly declared junction; symbol-body non-overlap alone is insufficient.
- After Stage 4 writes a stub-label pair, require floating-label, orphan-wire, netlist, and ERC checks.
  Overlap and render inspection are optional, non-blocking readability feedback. They can motivate
  a later presentation pass but never turn an electrically valid result into an error by themselves.
- If a directly pin-attached label is explicitly required, express the exact wire/label objects
  through a dry-run structured patch and verify them through the normal round-trip.

## Pin-attached power symbols and PWR_FLAG

When to add a `PWR_FLAG` is decided in [stage-4-topology.md](stage-4-topology.md); this section
owns only how flags and rail symbols look.

- A `PWR_FLAG` is an ERC-only source declaration, not a second visible voltage label. Where a
  standard power symbol already names the rail, keep the flag electrically attached but hide both
  its Reference and Value fields by default. Retain its native `power:PWR_FLAG` lib ID and Value;
  clearing text content is not an acceptable substitute for field visibility. If the active
  public API cannot control visibility, keep the flag and report the presentation capability gap.
- Anchor standard power symbols and `PWR_FLAG` to the pin `mcp_ref`; the server picks the pose.
  The direction back into the owner body is never used.
- A rail symbol (VCC, +3V3) faces the pin's side: up on a top pin, left on a left pin. GND faces
  down, or up on a top pin. A lone GND whose downward pose would hit a neighbouring pin keeps the
  outward pose, and the placement reports `fallback: "outward"`.
- When a rail symbol and a `PWR_FLAG` share one pin, the server moves both to the end of a short
  outward stub (2.54 mm first, longer when blocked), re-posing the existing symbol under the same
  reference. The rail symbol keeps its rule above; the flag takes up, else left.
- A `PWR_FLAG` added beside symbols already on a pin may instead take a free perpendicular side
  of their point and leave them in place (reported with `action: "unchanged"` for the kept
  symbols); this is how a flag fits on a connector pin whose capacitor wire leaves outward. A
  group already on a stub moves to a longer stub (`stub_extended: true`) when the flag cannot fit
  beside it, and a lone flag whose outward pose is blocked takes a free perpendicular side of the
  tip (`fallback: "perpendicular"`).
- The placement is reported under `attachment` (`pin_side`, `pose`, `stub_length_mm`, per-symbol
  `direction` and `action`). `power_attachment_no_clear_slot` means no overlap-free pose exists;
  its `alternative_pins` lists other pins already on the same net where the symbols fit (anchor
  there instead), and an empty list means no pin on that net has room.
  `pin_power_attachment_conflict` means the pin already has a rail symbol or flag of that kind.
  Neither is repaired by supplying coordinates.

## Exceptional topology-preserving local routing

Ordinary presentation never routes a local net. When a frozen, already-correct local connection has
a bounded geometry defect, call `apply_topology_preserving_local_routing_transaction`. It derives
the exact wholly-owned local terminals from the fresh semantic handoff and authoritative netlist,
keeps symbols fixed, excludes power/boundary/cross-block nets, and applies all wire deletion,
replacement, and label preservation atomically. Dry-run it against `expected_snapshot_sha256`,
then apply the returned `plan_id`; require milestone validation and an unchanged authoritative
topology fingerprint.

Do not call `route_block_internal_nets`, `layout_and_route_functional_block`,
`layout_and_route_semantic_blocks`, or `reroute_schematic_net` in an active generation presentation
phase. They remain compatibility surfaces, not allowed workflow APIs.

The transaction follows these geometry rules:

- Use the 1.27 mm schematic grid.
- Draw horizontal and vertical segments only. Avoid diagonal wires.
- Prefer zero to two bends and avoid wire crossings through symbols or fields.
- Preserve the Stage 4 placement of pullups and their power symbols.
- Preserve the Stage 4 placement of ground symbols below served parts.
- Place decoupling capacitors near their logical device/rail group; physical-distance claims remain
  deferred to PCB.
- Do not reuse a nearby label to justify a slanted or long wire.
- Use left-to-right signal flow by default. Use top-to-bottom or left-to-right power flow, with one
  direction kept consistent inside a block.
- Orient ground symbols downward. Keep pullup resistors vertical when practical, with their power
  symbol above them.
- Keep a local wire to zero, one, or two bends. More bends require a reported routing conflict or
  a bounded relayout; they are not accepted merely because the path is connected.
- Preserve configured whitespace between functional blocks. A block frame must not cross a symbol,
  visible field, label, note, or another frame.
- An existing diagonal wire may enter only the dedicated transaction through its derived local-net
  scope. Apply only when the deterministic plan preserves terminal membership and reports no
  incidental-junction risk. This is local geometry cleanup, not permission to infer a whole net.

## Fields

- Show Reference and Value unless a project policy says otherwise.
- Keep Manufacturer, MPN, Datasheet, sourcing IDs, and provenance fields persisted but hidden.
- Run field auto-placement after any rigid whole-block movement and after the optional local-routing
  transaction. Scope it with `references` (`["U3"]`) or `block_id` (a native group name) to the
  region that needs it; fields outside the scope stay put and are treated as obstacles.
- Prefer visible fields to clear symbol bodies, pins, wires, labels, notes, and other fields.
- Re-read field positions after auto-placement; a successful command is not overlap proof.

## Functional blocks

Record semantic block membership before layout. Give each block a title, preferred flow direction,
members, local nets, and boundary ports. AI selects this semantic grouping from requirements,
datasheets, and connectivity; deterministic layout tools execute coordinates and collision rules.
Native group identity is independent of its display name. Creation accepts only current-schematic
model-facing component references such as `R1`, `C1`, and `U1`, plus scoped aliases for non-symbol
objects. Update and deletion use a model-facing group alias plus the complete expected current
member set as a CAS precondition; the backend resolves them to exact native UUIDs immediately before
the freshness-guarded write. Legacy UUID/mcp_ref input remains compatible but is not the normal model
contract. The compiled transaction uses `replace_group_members` for changed groups and `remove_group`
only when the semantic workflow explicitly retires an owned group.
Every top-level semantic block also materializes a persistent KiCad `rectangle` and title text
inside its native group. Groups are selectable membership containers, not a substitute for a
visible functional-block frame.

Before declaring this materialized, inspect the post-write schematic graph: the count of top-level
`rectangle` graphics must cover the framed top-level blocks, and each rectangle/title must belong
to its corresponding native group. Then render the whole sheet and verify that every frame is
visible without a group selection. The public presentation operation is `add_rectangle`; there is
no requirement for a separate tool literally named `draw_rectangles`.
If a future compiled-presentation implementation is reintroduced, it may derive the exact in-block
terminal set for a non-power net from frozen topology plus explicit block membership. This is
endpoint resolution, not connectivity inference from a net name; every derived terminal is
returned in plan evidence before apply.

Typical ordering is input/protection on the left, regulation below or downstream, controller in the
center, reset/boot adjacent to its pins, and expansion on the right. This is a preference, not an
electrical rule.

`reflow_schematic_blocks` items are `{block_id, members, row?, order?, title?, padding?,
block_level?, parent_block_id?}`; unknown keys are rejected. Give `row` on every block or on none.
With no `row`, blocks wrap left-to-right in `order` (else list order) within `sheet_bounds`
`[left, top, right, bottom]`, or within the page width when no bounds are given; the result reports
`row_mode`, and `response_profile="full"` adds each placement's `row`.

Milestone-validated writers (`reflow_schematic_blocks`, `apply_presentation_transaction` and the
other presentation transactions) report `checks.delta` counts, and `checks.erc`,
`checks.static_checks` and `checks.presentation_lint` as totals plus at most five of the findings
the candidate introduced (`new_violations`, `new_findings`, `new_hard_findings`, each with its
`*_count`). The complete KiCad ERC, static and lint reports are in the file at
`checks.full_report.path`. `reflow_schematic_blocks`, `apply_presentation_transaction` and
`place_block_attached_parts` default to `response_profile="compact"`, which also omits the
plan and changed refs; `full` returns them.

Stage 4 assigns every semantic block a row and stable order before routing, using one block per
primary anchor and contiguous `member_order` bands for subfunctions, so its rows already match the
top-level partition semantic analysis recovers. Stage 6 may move only the resulting complete rigid
regions. Frame fitting draws around already-legal members; reject frame
intersections and do not compensate for them by making one giant overlapping rectangle.

Test points do not normally provide a primary functional anchor. If the requirements explicitly
ask for a test-point frame, Stage 4 must first place all of its members as one compact region;
otherwise keep them as individually owned diagnostics or merge them into the relevant interface
block. Never create a large test-point frame solely by fitting a bounding box around dispersed
probes.

### Frozen pin-side placement intent

Stage 4 must not reduce membership to a symbol-centroid attraction. For each dependent part, it
records:

- the served symbol and exact pin or pin group;
- preferred side relative to those pins (`left`, `right`, `above`, or `below`);
- preferred signal or power-flow direction;
- alignment target, ordering, and maximum desired local-wire length;
- whether the relation is hard, strongly preferred, or advisory.

Examples: CC pulldowns belong beside the connector's CC1/CC2 exit side; a USB ESD array belongs
between the connector D+/D- side and the controller-side boundary; an LDO input capacitor belongs
at the VIN side and its output capacitor at the VOUT side; reset and boot networks belong beside
the EN/strap pin side rather than merely above the MCU centroid. Infer exact pins and electrical
roles from the authoritative graph and persisted evidence, not from visual proximity alone.

### Layout execution after connectivity is fixed

Use a deterministic constraint-based layout pipeline only for whole-block movement and decoration:

1. Freeze connectivity, locks, sheet bounds, block ordering, and required boundary ports.
2. Preserve functional-block membership, internal symbol placement, ports, and connectivity.
3. Pack or move only complete rigid scopes, including their UUID-bound local geometry.
4. Legalize field/frame/title geometry deterministically: grid snap, block bounds, alignment,
   whitespace, and collision removal.
5. If and only if a bounded local wire/label defect remains, run the dedicated transaction above;
   never use it to improve pin-side placement or create a boundary/power object.
6. Render and score the whole sheet plus changed regions. AI may diagnose readability and revise
   semantic constraints, but does not select among stochastic coordinate seeds.

Minimum hard constraints include unchanged connectivity, locked internal symbol placement,
supported sheet bounds, 1.27 mm grid, no symbol-body collision, valid pin attachment, and no wire
passing through an unrelated symbol. Stage 6 optimization is limited to whole-block spacing,
field/label overlap, frame clearance, and excess whitespace, with stable project-owned priorities.

Apply layout repair in bounded local regions first. Preserve satisfactory blocks and release only
the problem block plus a small context halo. A poorly placed resistor is a Stage 4 defect, not
permission for Stage 6 to relayout that symbol.

## Electrical checks

Before publish, require:

- normalized topology fingerprint unchanged for `revise`;
- ERC clean and no orphaned wires or floating labels;
- power symbols resolve to the intended exact net names;

## Readability advisories

- diagonal or duplicate-looking wires;
- duplicate or stacked labels;
- visible field/label/symbol overlap;
- whole-sheet render aesthetics.

Use `run_schematic_presentation_lint` for deterministic first-pass evidence. It reports diagonal
wires, symbol-body collision and wire-through-body checks from the embedded library graphics,
estimated visible-text overlap (fields, pin names, labels, notes), frame/content crossing,
inter-frame spacing, and a stable 0-100 cleanup score. Each code lists at most 40 findings;
`counts` keeps the totals. The score is
not a release gate. Its medium-confidence text/body boxes do not replace a KiCad render; only its
separately reported hard-constraint findings may contribute to `presentation_ok`.

These advisories should be reported compactly and may trigger a bounded presentation improvement
pass. They do not block `candidate_ready`, do not count as ERC/design bugs, and do not justify
changing connectivity.

If available tools cannot safely move a rigid block or reconstruct one bounded local wire/label
scope while preserving topology, complete only the verified cleanup subset and report
`presentation_capability_gap`; do not simulate success with more labels.
