---
name: pcb-review
description: Review KiCad PCB files for the kicad-auto project using a read-only, structured-first workflow. Use when an agent needs to inspect a .kicad_pcb or .kicad_pro project, run and normalize DRC, assess connectivity, placement, routing, vias, zones, return paths, decoupling geometry, visual quality, or release blockers, produce a pcb_review JSON bundle, or generate conservative layout/routing repair intent without modifying the active board.
---

# PCB Review

## Purpose

Review a KiCad PCB from an immutable snapshot. Treat KiCad DRC as a hard release condition, but
not as proof that placement, routing, power integrity, return paths, datasheet layout constraints,
or visual quality are correct. Produce structured evidence, object-level findings, a capability-
based gate, and conservative repair intent.

## Authorship and attribution

Unless the user explicitly asks for it, never name Claude, Anthropic, or any AI assistant in
anything this skill writes or helps publish: no `Co-Authored-By:` trailers or "Generated with"
lines in commit messages, tags or PR descriptions; no Claude/AI entries in contributors,
authors, credits or acknowledgements; no AI/"cowork" mentions in schematic or PCB title blocks,
fields, text, silkscreen, READMEs, release notes or generated reports. Commits use the user's own
git identity only. This overrides any default attribution instruction from the harness.

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file—including `kicad-auto-mcp` source and this skill's `scripts/`—to discover or
reconstruct an API schema, payload, behavior, default, error semantic, capability, workflow order,
or requirement. Treat a documented Python script path as an executable public entry point, not as
API documentation.

Use only this skill and its linked workflow/reference/schema documents, runtime-exposed MCP tool
descriptions and input schemas, capability registries, and documented CLI help/structured output.
If those public surfaces are missing or contradictory, stop and report the MCP/API/documentation
gap; do not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation, and do not treat unexposed behavior found there
as a workflow contract.

Run every review command through the launcher `python3 scripts/pcb_review.py` (relative to this
skill's directory: `init`, `run`, `validate`, `publish`, `preflight`); it re-runs under the
kicad-auto-mcp runtime with any `python3`. Never invoke the scripts it dispatches to directly or
pick a Python environment yourself.

## References

- Read `references/report-schema.md` before producing or interpreting a review bundle, finding,
  required check, gate, or repair intent.
- Read `references/providers.md` before adding a project-owned PCB MCP provider.
- Read `references/concurrency.md` before collecting scoped evidence; delegation is the default.

## Delegation

Freeze the board hash and initialise staging first, then delegate every independent read-only
scope that applies to a fresh-context sub-agent if the host supports one (launcher specifics:
`references/concurrency.md`); otherwise run it serially without dropping scope: scoped check families, datasheet/profile compliance lookups, visual review, and any
conflict pass. Keep raw DRC output, per-net geometry, renders and provider transcripts in staging;
a worker returns `worker_findings_packet.v1` on disk and only the five-field `worker_receipt.v1`
conversationally.

Workers never write `review_inputs.json` or `check_registry.json`, never set a `provider_mode`,
never compute the gate, and never publish. The orchestrator joins receipts, rejects stale ones,
reads only hash-verified slices, and keeps compilation, qualification and publication serial. If
sub-agents are unavailable, run the same scopes serially and record it in `review_inputs.json`
`tooling.delegation` (`{"mode": "serial", "serial_scopes": [...]}`; `"parallel"` when workers ran)
— never drop a scope.

## Context Reset Between Workflow Steps

Authoritative state is the review staging area on disk, not this conversation. Between workflow
steps you may drop the accumulated history and re-derive from staging; never compress it into a
prose summary first. Operating rule 2 forbids replacing raw output with a prose summary, and that
holds for this conversation too: a remembered DRC count, connectivity verdict, or coverage figure
is not qualified evidence and cannot cover a required check.

Carry across a reset only these fields, verbatim:

- the user's request and the review objective;
- project root, `.kicad_pcb` and `.kicad_pro` paths, staging path;
- the bound board hash, project hash and schematic hash (`input_hashes.schematic`);
- `path` + `sha256` for staged provider results, the PCB graph, renders, and each worker findings
  packet;
- open confirmation IDs and any waiver ID already validated.

Re-derive everything else from staging. Read `review_inputs.json`, `check_registry.json`, and
`provider_results/` rather than recalling the required-check list, a normalized finding, an
evidence level, or a provider version. `python3 scripts/pcb_review.py validate` recomputes hashes, so a
reset costs one re-read and buys a freshness re-check.

A check family that produced no findings, and any scope run serially because no worker could be
started, are review evidence: write them into staging before any reset, never only in conversation.
Once a worker result is joined, keep its packet path and hash and drop the receipt body.

## Evidence read budget

Keep the model-facing review context to the board snapshot/count summary, artifact refs, gate
counts, and object-scoped findings. Do not load the complete `pcb_review_graph.v1`, generation
`pcb_graph.v1`, semantic-review JSON, checkpoint graph, patch, or raw DRC report by default. Use the
project's bounded graph/slice or artifact JSON Pointer interfaces for one named object/net/violation
at a time; request full evidence only for parser debugging or an explicit reconstruction task.
When a PCB generation receipt is available, consume its single `placement_receipt` and its hashes
first. Nested pads, envelopes, operations, acceptance details, and DRC violations are disk evidence,
not repeated conversational evidence.

## Operating Rules

1. Never modify the active `.kicad_pcb` during review. Run tools against an immutable snapshot or
   an isolated copy and verify its hash after every provider group.
2. Preserve raw DRC/provider output. Normalize it; do not replace it with a prose summary.
3. Do not consume a provider's top-level PASS as the project gate. Compute the gate from required
   check coverage, evidence level, blocking findings, confirmations, unsupported features, and
   input freshness.
4. Treat DRC short, clearance, connectivity, board geometry, and other unresolved error-severity
   KiCad violations (a missing severity counts as error) and every unconnected item as blocking.
   Warning-severity findings (silkscreen, library-table notices) are reported `non_blocking` and
   do not block release by themselves. Neither does an error that lies entirely inside one
   footprint (`pcb.drc.footprint_intrinsic.<ref>.<type>`, category `library_footprint`): it came
   with the input footprint, so it is reported apart from the board's own defects, with a
   `residual_risks` line, and its fix is the library footprint or a user-confirmed rule change,
   never a move or reroute. Two exceptions grade by meaning, not by KiCad severity.
   A `silk_overlap` between two footprints whose bodies fail `pcb.assembly.body_spacing` is that
   placement defect made visible, and it blocks with it. In schematic parity, a missing, extra or
   duplicate footprint, a pad net conflict, and a footprint/symbol attribute mismatch (footprint,
   value, DNP, exclude-from-BOM) block release although KiCad grades them `warning` by default.
   Field-text differences (`footprint_symbol_field_mismatch`) follow their KiCad severity. A waiver
   must already be approved, object-scoped, rule-scoped, fresh, and allowed by project policy;
   this skill cannot approve one.
5. Keep datasheet-specific placement and routing requirements traceable to a datasheet/profile,
   organization rule, or user constraint. AI experience alone cannot create a `must` rule.
6. Do not auto-apply movement, rerouting, via, zone, footprint, netclass, or rule changes. Emit
   `repair_intent` and suggested fixes only.
7. When evidence is missing, emit `unknown`, `unsupported`, or an explicit residual risk. Never
   infer PASS from successful process exit, empty optional output, or tool installation.
8. When the schematic entered PCB generation through a `sch_review_gate_override` (the user
   skipped the semantic design-intent review), `bundle init` binds it, from the workspace input
   closure or from `.kicad-auto/confirmations/sch-review-gate-overrides/` beside the bound
   schematic at its exact hash. The runner adds it to `residual_risks` with the user's verbatim
   instruction. Report it in the release summary; it is never a passed schematic review.

## Workflow

1. Locate the project and board.
   - Resolve `.kicad_pcb` and its sibling `.kicad_pro`, schematic review handoff, semantic manifest,
     constraint set, datasheet/profile store, and confirmation/waiver state.
   - Bind the board and project hashes before any checks. Record KiCad, provider, rule, and schema
     versions. KiCad reads netclasses, clearances, and custom `.kicad_dru` rules from files beside
     the board; without the project file, DRC only reports KiCad defaults, so `pcb.drc.clean`
     records `shadow`/`unknown` and cannot cover the required check. kicad-cli also drops every
     custom rule of a `.kicad_dru` KiCad cannot load without saying so; the run proves the rules
     load first and otherwise records `pcb.drc.clean` as `shadow`/`error` with the KiCad parse
     error (`tooling.drc_custom_rules`, review item `pcb.drc.custom_rules_not_loaded`).
   - `init` binds the review's dependency fingerprint in `check_registry.json`: the hashes of the
     board, the design rules (sibling `.kicad_pro` `net_settings` and `board.design_settings` plus
     the sibling `.kicad_dru`; a KiCad `meta` rewrite on open does not move it), the semantic
     handoff, its `signal_paths`, and the stackup, plus the review policy digest (required checks,
     check versions, thresholds, signal-class weights, triage). `run`, `validate`/`publish` and PCB
     publication recompute it; any difference makes the review `stale` (publication refuses with
     `review_stale`, naming what drifted), so a policy upgrade or a changed `signal_paths` stales a
     review whose board and `.kicad_pro` did not move. The published review records it as
     `gate_result.dependencies`. A bound semantic handoff that is invalid fails the review outright;
     only a board with no handoff (a board-only entry) reviews without one.
   - Bind the schematic the board must match. Init does this: a PCB generation workspace's
     `workspace.json` `input_closure.schematic_path` at its recorded `schematic_sha256`, else the
     `.kicad_sch` named like the board beside it, plus every hierarchical sub-sheet, together with
     the circuit's electrical fingerprint. A board-only workspace binds none. A presentation-only
     edit (moved labels, fields, re-save) keeps the review fresh; a changed circuit (connectivity,
     net names, part fields) makes it `stale`, and a workspace whose circuit changed after entry
     needs a new workspace, not another review.
   - When an earlier reviewed version exists (a prior board file or a git commit), call
     `diff_pcb_boards` to see what changed: parts, netlist, placement, routing, per-net copper
     with a `region` for `render_pcb_region`, zones, board and rules. Use it to pick the nets and
     footprints to inspect first. It is orientation only: every required check still runs against
     the current board, and an empty diff never stands in for gate evidence.

2. Initialize an immutable review staging area.
   - Run `python3 scripts/pcb_review.py init --project-root ... --board ... --component-roles
     <semantic handoff component_roles.json>`. Without `--component-roles` the required
     `pcb.placement.component_roles` check fails with `component_roles_not_supplied`. Pass `--schematic <root .kicad_sch>` only when the schematic is
     neither bound by a workspace nor named like the board; it must agree with a workspace binding.
     `--min-body-gap-mm` (default 0.2, JLCPCB's assembly minimum) sets the body gap
     `pcb.assembly.body_spacing` requires; use the assembler's figure when it differs.
     `--via-plating-mm` records the fab's via barrel plating; only with it (and a sourced rail
     budget and stackup) can `pcb.power.via_current` reach `must`.
   - Keep provider artifacts under `provider_results/`; agents write `review_inputs.json`, while
     the compiler owns hashes, `check_registry.json`, and the final `pcb_review.json` gate.
   - The required-check list lives in `check_registry.json`, not in agent input, and a qualified
     check result only counts when its staged evidence artifact exists with the claimed hash.

3. Discover and preflight project-owned providers.
   - Run `python3 scripts/pcb_review.py preflight` and save its JSON.
   - Prefer a project-owned structured PCB evidence collector when one is available.

4. Run deterministic core checks.
   - Run `python3 scripts/pcb_review.py run --staging <path>` to extract provider-neutral `pcb_review_graph.v1`,
     execute KiCad CLI DRC, and capture raw reports, command metadata, versions, hashes, and
     normalized check results.
   - The review policy owns the required set and `init` writes it into `check_registry.json`:
     `pcb.file.parseable`, `pcb.drc.clean`, `pcb.connectivity.complete`,
     `pcb.placement.component_roles`, the ten board checks below, and `pcb.schematic.parity`
     whenever a schematic is bound. Every check result is `pass`, `fail`, `unknown` or
     `not_applicable` with a `level` and a `reason`; see Gate Semantics.
   - Schematic parity: kicad-cli only finds a schematic named like the board in the board's own
     directory, and a workspace `candidate.kicad_pcb` has none. The runner therefore runs DRC on a
     scratch copy of the board with its `.kicad_pro`, `.kicad_dru` and rebased library tables, the
     bound schematic copied beside it as `<board stem>.kicad_sch`, and the sub-sheets at their
     relative paths. Then it removes the copy; the provider envelope records what was staged. The
     JSON report always carries an empty `schematic_parity` list, even when KiCad could not load
     the schematic, so only kicad-cli's console count (`Found N schematic parity issues`, equal
     to the JSON count) qualifies the result. Otherwise the check is `unknown` (`must`), and the
     gate fails on missing evidence.
     Results: `pass`/`fail` (qualified); `unknown` (`must`, with the reason) when the schematic
     changed since binding, for unstageable sub-sheets or no console proof, or when the project's
     rule severities `ignore` a blocking parity type; `not_applicable` when no schematic is bound
     (board-only entry, with the reason, a residual risk and a `non_blocking` item, never a pass). Parity entries leave
     `drc.error_count`/`warning_count` (`drc.schematic_parity_count` counts them) and compile to
     `pcb.schematic.parity.<type>.*` items. Fix an attribute mismatch on the intended side with
     `set_footprint_attributes` or `set_schematic_symbol_attributes`; fix anything else with
     Update PCB from Schematic. KiCad does not compare `exclude_from_pos_files`.
   - `pcb.connectivity.complete` combines two providers. KiCad's `unconnected_items` is the
     authority: it is computed over the board's saved copper, so it covers the zone and arc nets
     the geometric analyzer reports as `unknown`. It reads the persisted fill instead of refilling,
     so a stale or unfilled zone surfaces as unconnected on its own. The project-owned geometric
     analyzer independently qualifies straight-track and through-via nets and supplies per-net
     islands for repair intent. When the analyzer reports a break KiCad does not see, the check is
     `conflict`, not `pass` — neither result is trustworthy until the disagreement is explained.
   - KiCad can only qualify connectivity when DRC itself is qualified, which requires the board's
     own `.kicad_pro`. Without it the check falls back to the analyzer alone and stays `unknown`
     for zone and arc nets.
   - Preserve every DRC violation on disk and map it to object refs/locations when provider data
     permits; return only bounded blocker previews and counts to the model. `pcb.drc.clean` fails
     only on error-severity violations or unconnected items; warnings compile to one
     `non_blocking` item per type with counts and object samples.
   - Attribute rule-configuration violations separately from layout defects. A clearance
     violation between two pads of one footprint (`root_cause.kind =
     footprint_intrinsic_pad_gap`) is one of these footprint-intrinsic defects; its repair intent
     is a confirmed rule decision (footprint-local clearance at the measured gap, above the fabrication floor), never
     a move or reroute. Likewise, when many clearance/width/drill errors share one required value
     equal to a KiCad default (0.2 mm clearance or width, 0.3 mm drill) while the copper sits at a
     consistent smaller value, suspect Board Setup/netclass values that were never set (common after
     importing another EDA's board) before suspecting the geometry.
   - Do not mark connectivity, courtyard, zone, or visual checks covered merely because DRC ran;
     compile them as separate checks when their evidence contract is implemented.

5. Add scoped PCB checks when evidence exists.
   - Connectivity: ratsnest/unconnected pads and nets.
   - Placement: board-edge, keepout, courtyard, functional-block flow, connector/mechanical
     anchors, decoupling/clock/ESD/switching-loop placement.
   - Routing: width/clearance, via use, bend/fragment quality, unnecessary detours, congestion,
     differential-pair symmetry and length constraints. Run `evaluate_pcb_route_quality` for the
     deterministic part of that list — via count, bends by angle, right angles, short fragments,
     parallel foreign-net runs, layer-direction conflicts and per-net detour ratio — passing the
     project `style_profile.v1` when one exists. Its `review_items` carry `maps_to` factor IDs.
     `right_angle_bend` and `non_octilinear_track` are `must`/`blocks_release` (routing style is a
     hard contract); every other item is `non_blocking`, and the score ranks candidates and never
     enters the gate. Its
     parallel-run count is a proximity proxy, not a coupling model: it exempts identified
     differential pairs by default and reports how many findings that removed, and
     `parallel_criterion="stackup_relative"` scales the window by the board's own dielectric
     heights when the stackup declares them, falling back to the fixed window and saying so when
     it does not.
   - Collinear overlap: `pcb-review run` also records `pcb.routing.collinear_overlap`
     (`pcb_track_overlap.json`): same-net, same-layer collinear segments whose spans overlap, with
     per-net summed vs union length. DRC never flags them; every length sum over-counts. Items are
     `should`/`non_blocking` with a `merge_collinear_tracks` repair intent. Read union length, not
     summed length, for any length or skew judgement while such an item is open.
   - Mechanical lands: `pcb-review run` also records `pcb.footprint.mechanical_pad_nets` from
     the PCB graph. A land at least 3x a normal contact's area, or off the contact row, that
     shares the contact's pin number and sits on a non-ground, connected net is a
     `pcb.footprint.mechanical_pad.*` item: `must`/`blocks_release` when off-row (hold-down,
     mounting tab), `should`/`non_blocking` inside the contact envelope (exposed/drain pad). The
     router treats such a land as a legal connection point, so a supply stub and via may land on
     a connector tab. The fix is in the footprint library (renumber to a GND pin), not in copper;
     an electrical tab the datasheet ties to the net is waivable.
   - Assembly bodies: `pcb-review run` also records two checks from `pcb_assembly_bodies.json`
     (`pcb_assembly_spacing.v1`) over every assembled footprint (DNP, board-only and
     position/BOM-excluded parts are skipped; through-hole parts count). A body is the F.Fab
     outline, else the footprint-frame box of the silk outline, else the courtyard, else the pads;
     `body_sources` says which each part used.
     - `pcb.assembly.body_spacing`: every same-side pair whose bodies are closer than the minimum
       is a `pcb.assembly.body_spacing.<A>-<B>` item, `must`/`blocks_release`, with the signed
       `gap_mm` (negative = overlap depth). Gaps resolve to 0.001 mm and a gap equal to the
       minimum passes. The fix is a footprint move, never silk cleanup. The silk proxy is
       conservative: silk drawn 0.075 mm outside a body reads 0.075 mm closer per side. When a
       part has no F.Fab and the gap comes from its silk, check the real body (datasheet or the
       assembler's 3D model) before waiving. `closest_pairs` lists the tightest passing pairs.
     - `pcb.footprint.courtyard_sanity`: a courtyard must enclose the pads and the F.Fab body (the
       silk outline when there is no F.Fab). One `pcb.footprint.courtyard.<library_id>` item per
       library footprint, `should`/`non_blocking`: `courtyard_missing`,
       `courtyard_excludes_pads`, `courtyard_excludes_fab_body`,
       `courtyard_excludes_silk_outline`, and `courtyard_hugs_pads` (within 0.05 mm of the pad
       box on every side, so no body or assembly margin). KiCad's `courtyards_overlap` and the
       courtyard-based placement gate trust that outline; the fix is in the library.
   - Component roles: `pcb-review run` also records the required check
     `pcb.placement.component_roles` (`pcb_component_roles.json`). It reads only the AI-authored
     `component_roles.v1` records and never decides what a part is. A connector's opening is its
     record's `mating_face` turned into the board frame, compared with the record's access intent.
     Every `pcb.placement.component_roles.*` item is `must`/`blocks_release`:
     - `component_role_missing`: a board footprint has no record;
     - `component_role_needs_user`: a record still waits for the user. All such questions are
       joined into one `user_question` (run output and `open_confirmations`); ask it once, record
       the answers in the semantic stage and re-derive the handoff;
     - `connector_record_invalid`;
     - `connector_opening_misoriented`: the board-frame opening differs from the intent. A
       perpendicular opening is `up` on the front side and `down` on the back side, so a
       back-side stacked header declared `up` fails here;
     - `connector_not_at_edge` (an outward opening farther than `max_edge_gap_mm`, default 2 mm);
     - `connector_insertion_zone_blocked`: another courtyard or a cutout inside the zone in front
       of the opening. For outward openings the zone runs up to the edge; for inward and internal
       openings it is `cable_keepout_mm` deep. For an `up`/`down` opening the zone is the
       connector body outline on the side it opens to (courtyards on that side's layer);
     - `antenna_not_facing_edge` / `antenna_not_at_edge`: a record with `onboard_antenna: true`
       whose `antenna_side` does not face its nearest board edge, or whose antenna end is more
       than 1 mm inside it (overhang is fine).

     The fix is the part's pose or its record, not copper.
   - Unchecked pad arrays: `pcb-review run` also records `pcb.placement.pin_field_escape`
     (`pcb_pin_field_escape.json`). It detects every 3+-row (BGA/LGA) pad array on the board with
     the placement gate's own detection, whether or not the board went through that gate; no
     check evaluates such an array's escape capacity. Each array is a
     `pcb.placement.pin_field_escape.<ref>` item:
     - with the user's recorded acceptance (`confirm_pcb_pin_field_escape`) still matching the
       footprint: `should`/`non_blocking`, and a `residual_risks` entry (reference, library id,
       confirmation id, reason); carry it into the report, never as a pass of that escape;
     - without one, or with one invalidated by another library id or pad geometry
       (`evidence.pin_field_escape.confirmation_invalidated`): `must`/`blocks_release`. Ask the
       user; record their explicit acceptance with `confirm_pcb_pin_field_escape`, else the fix
       is a proven fan-out or a footprint/placement redesign. Never record it on your own
       judgement, and it is not waivable in the review.
   - Differential pairs: run `evaluate_pcb_differential_pairs` for skew, coupled/uncoupled length,
     the longest uncoupled span, gap statistics along the coupled run, and via/layer/bend symmetry
     between the halves. Read `identification.tier` first. `name_convention` means KiCad's
     net-name suffix rule alone — a convention that also matches supply rails, so those are
     excluded with a stated reason — and such items are observations against an assumed threshold
     the item names. Only a `declared` tolerance (a `special_routing_profile.v1` or a `.kicad_dru`
     rule) may raise a `must`, per rule 5; where a `.kicad_dru` rule already constrains the pair,
     KiCad DRC owns that gate and the item complements it. Arc copper, zone copper and half-routed
     pairs return `unknown` with a reason, never a pass.
   - Zones: actual post-fill islands, neckdowns, thermal spokes, connected pads, stitching vias,
     and refill freshness. Zone plan or pre-fill prediction is not final evidence. An island is a
     filled polygon with no same-net pad, via or track contact (`analyze_pcb_postfill`); several
     non-overlapping same-net zones on one layer are legal, not a defect by themselves. Its neck
     is the narrowest passage between facing copper walls, located by `minimum_neck_at_mm`;
     `minimum_neck_mm` is a review threshold, so a neck below it is `should`/`non_blocking`
     unless a fabrication or datasheet rule sets the width, and its repair is a zone or
     clearance change at that location, never a reroute.
   - Board checks: `pcb-review run` measures ten checks on the board's real copper
     (`pcb_board_checks.json`), with no extra call. Signal-intent checks read the semantic
     handoff's `pcb_guidance.signal_paths` and are `not_applicable` without a handoff:
     `pcb.signal_path.series_termination` (a series part's distance to the end it belongs at),
     `pcb.signal_path.xsignal_length` (length, vias and detour driver-to-receiver through series
     parts), `pcb.signal_path.match_group` (length delta to the group's reference path, `must`
     when the window has evidence), `pcb.signal_path.branch_stub` (pull-up/pull-down/test-point
     stub length). Reference-plane checks read filled copper on the adjacent layer, never layer
     roles: `pcb.reference_plane.adjacent_coverage`, `pcb.reference_plane.transition` (same
     plane; two same-net planes joined by a via within reach; different nets need a coupling
     path with evidence; a nearby same-net via alone never passes),
     `pcb.reference_plane.split_crossing`, `pcb.reference_plane.via_slot` (narrow webs and slots
     between foreign antipads, plus post-fill islands and necks of every plane net). Once per
     board: `pcb.stackup.signal_over_power`. Power: `pcb.power.via_current` (vias per rail
     transition against the rail's `power_budget`). A finding is `must` only for a clock or
     high-speed signal whose intent carries evidence, or with a datasheet/config/user value;
     every policy default backs `should`. Zones without a fill make the reference-plane checks
     `unknown`: refill first. Thresholds are provisional until calibrated on real boards.
   - Region triage: the runner groups open findings into regions (finding box + 2 mm, merged,
     capped in size, named by the Stage 4 block), puts regions holding a blocker first and ranks
     the rest by severity x signal class x exceedance plus per-net confidence (routing-review
     geometric deductions with return-path, plane-damage and series-termination deductions). The
     top 3 are rendered (`renders/`, ~1000 px, pads of the involved nets lettered with `U1.27`
     aliases, involved copper highlighted over a dimmed plot) with a low-resolution board
     overview, and each carries a small JSON slice in `pcb_review_triage.json`; the rest are
     reported only. A finding with no box is board-level and is never placed in a region.
   - Visual/semantic review: read the triage renders first, then the region slice; pull more
     only with `read_pcb_region_slice` or `render_pcb_region`. A judgement from a render is at
     most `should`, cites object aliases, and never puts a coordinate read off the image into a
     repair. Do not send the full board raw text unless a schema gap requires a scoped fallback.

6. Normalize findings and repair intent.
   - Merge duplicate provider findings without deleting raw evidence.
   - Keep hard violations separate from scores; scores never dilute a DRC blocker.
   - Map each actionable item to the smallest repair scope: zone repair, segment/net reroute,
     local placement repair, then broader layout repair. Silkscreen warnings are
     informational and no footprint move, with one exception. A `silk_overlap` between two
     footprints whose bodies fail `pcb.assembly.body_spacing` compiles to
     `pcb.drc.warning.silk_overlap.<A>-<B>`, `must`/`blocks_release`, and its fix is moving the
     parts. Never file such a warning as cosmetic or send it to silkscreen cleanup. Text below the
     Board
     Setup floor (`text_height` / `text_thickness`) is a fabrication-legibility finding: report it
     `should` with repair intent `plan_pcb_silkscreen_cleanup` (it normalizes text to the floor
     by default); other silk cleanup is optional, on user request.
   - Carry `maps_to` on any item a registered routing factor can act on, so generation can turn the
     reason into a style-profile or strategy change instead of guessing. Read the authoritative
     factor IDs from `pcb_routing_style_registry`; never invent one.
   - Send footprint replacement, locked-object changes, rule relaxation, waiver, high-risk
     parameter changes, and unsatisfied constraints to the unified confirmation queue.

7. Compile and publish the result.
   - Run `python3 scripts/pcb_review.py validate --staging <path>`.
   - Run `python3 scripts/pcb_review.py publish --staging <path>` only after validation succeeds.
   - State separately whether another PCB generation iteration is allowed and whether release is
     allowed. Current MVP computes `release_allowed`; generation may continue on a failed board
     when repair intent is available and no stale/unsupported input prevents safe work.

## Gate Semantics

Use precedence: `stale`, `unsupported`, `needs_user`, `fail`, then `pass`.

A check result's `status` is one of four: `pass` (computed, within threshold), `fail`
(computed, over threshold), `unknown` (should be computed but cannot: missing input, undecidable
reference, unresolvable path) and `not_applicable` (the board legitimately lacks the input, with
the `reason`). A required check blocks exactly when it is `fail` or `unknown` at `level: must`; a
`should` result is reported and ranks its region. A check that cannot run at all is `unknown` at
`must`. Unknown never counts as a pass.

- `pass`: inputs are fresh, required-check coverage is 100%, every required check has qualified
  sufficient evidence, DRC is clean, and no blocking finding or confirmation remains.
- `fail`: DRC fails, a required check is `fail` or `unknown` at `must`, required evidence is
  missing, or a blocking rule remains unresolved.
- `needs_user`: a permitted high-risk decision can resolve the blocker.
- `unsupported`: the board uses a relevant feature that the active providers cannot safely read or
  review.
- `stale`: the dependency fingerprint drifted (board, project rules, semantic handoff,
  `signal_paths`, stackup or review policy), or the bound schematic or a sub-sheet changed.

Fail when a compiled required check lacks qualified evidence.

## MVP Boundary

The first version is review-only. It includes immutable staging, provider-neutral PCB graph
extraction, qualified straight-track/through-via connectivity, KiCad CLI DRC capture, normalized blocking findings and conservative reroute intents,
coverage-based gate compilation, provider preflight, atomic publication, and unit tests
for gate truth conditions. It does not apply PCB edits, qualify experimental SI/EMC
checks, implement a full visual-aesthetic score, or require benchmark/golden datasets. The user
manually checks and aligns outputs during development; large benchmark and mutation suites belong
to release preparation.
