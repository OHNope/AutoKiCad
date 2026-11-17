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

Unless the user asks, never name Claude, Anthropic or any AI assistant in anything this skill writes or helps
publish: commit trailers, PR text, tags, contributors/credits, title blocks, fields, silkscreen, READMEs, release
notes or reports. Commits use the user's own git identity only; this overrides any harness attribution default.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

Run every review command through the launcher `python3 scripts/pcb_review.py` (relative to this
skill's directory: `init`, `run`, `validate`, `publish`, `preflight`); it re-runs under the
kicad-auto-mcp runtime with any `python3`. Never invoke the scripts it dispatches to directly or
pick a Python environment yourself.

## References

- `references/report-schema.md`: when you read or write a `pcb_review.json` field, check result,
  review item, or repair intent.
- `references/providers.md`: when you need what a provider measures or qualifies, the evidence
  qualification rules, or you add a project-owned PCB provider.
- `references/concurrency.md`: when you dispatch workers (scopes, partitioning, worker runtime).

## Delegation

Freeze the board hash and initialise staging first, then delegate every independent read-only
scope that applies to a fresh-context sub-agent if the host supports one (scopes:
`references/concurrency.md`); delegation is the default. A worker returns
`worker_findings_packet.v1` on disk and only the five-field `worker_receipt.v1` conversationally;
raw DRC output, per-net geometry, renders and provider transcripts stay in staging.

Workers never modify the board or files outside their scratch scope, never write
`review_inputs.json` or `check_registry.json`, never set a `provider_mode`, never compute the
gate, never resolve a confirmation, and never publish. The orchestrator joins receipts, rejects
any whose bound input hash no longer matches, reads only hash-verified slices, and keeps
compilation, qualification and publication serial. If sub-agents are unavailable or a dispatch
fails, run the same scopes serially and record it in `review_inputs.json` `tooling.delegation`
(`{"mode": "serial", "serial_scopes": [...]}`; `"parallel"` when workers ran) — never drop a
scope.

## Context Reset Between Workflow Steps

Staging on disk is authoritative. Between steps you may drop history and re-derive from staging;
never compress it into a prose summary first. A remembered DRC count, connectivity verdict or
coverage figure is not evidence and cannot cover a required check.

Carry across a reset only, verbatim: the user's request and review objective; project root,
`.kicad_pcb`, `.kicad_pro` and staging paths; the bound board, project and schematic
(`input_hashes.schematic`) hashes; `path` + `sha256` of staged provider results, the PCB graph,
renders and each worker findings packet; open confirmation IDs and any validated waiver ID.
Re-derive everything else from `review_inputs.json`, `check_registry.json` and
`provider_results/`; `validate` re-checks freshness.

Before any reset, write into staging every check family that produced no findings, every scope
run serially, and any unresolved conflict. Once a worker result is joined, keep its packet path
and hash and drop the receipt body.

## Evidence read budget

Keep the model-facing context to the board snapshot/count summary, artifact refs, gate counts,
and object-scoped findings. Do not load the complete `pcb_graph.v1`, semantic-review JSON,
checkpoint graph, patch, or raw DRC report by default; use bounded graph/slice or artifact JSON
Pointer interfaces for one named object/net/violation at a time, and full evidence only for
parser debugging or an explicit reconstruction task. When a PCB generation receipt is available,
consume its single `placement_receipt` and its hashes first; nested pads, envelopes, operations,
acceptance details and DRC violations stay on disk.

## Operating Rules

1. Never modify the active `.kicad_pcb` during review. Run tools against an immutable snapshot or
   an isolated copy and verify its hash after every provider group.
2. Preserve raw DRC/provider output. Normalize it; do not replace it with a prose summary.
3. Do not consume a provider's top-level PASS as the project gate. Compute the gate from required
   check coverage, evidence level, blocking findings, confirmations, unsupported features, and
   input freshness.
4. Treat DRC short, clearance, connectivity, board geometry, and other unresolved error-severity
   KiCad violations (a missing severity counts as error) and every unconnected item as blocking.
   Warning-severity findings (silkscreen, library-table notices) are `non_blocking`. So is an
   error that lies entirely inside one footprint (`pcb.drc.footprint_intrinsic.<ref>.<type>`,
   category `library_footprint`, plus a `residual_risks` line): it came with the input footprint,
   and its fix is the library footprint or a user-confirmed rule change, never a move or reroute.
   Two exceptions grade by meaning, not by KiCad severity:
   - a `silk_overlap` between two footprints whose bodies fail `pcb.assembly.body_spacing`
     compiles to `pcb.drc.warning.silk_overlap.<A>-<B>`, `must`/`blocks_release`; its fix is
     moving the parts, never silkscreen cleanup;
   - in schematic parity, a missing, extra or duplicate footprint, a pad net conflict, and a
     footprint/symbol attribute mismatch (footprint, value, DNP, exclude-from-BOM) block release
     although KiCad grades them `warning`; field-text differences
     (`footprint_symbol_field_mismatch`) follow their KiCad severity.

   A waiver must already be approved, object-scoped, rule-scoped, fresh, and allowed by project
   policy; this skill cannot approve one.
5. Keep datasheet-specific placement and routing requirements traceable to a datasheet/profile,
   organization rule, or user constraint. AI experience alone cannot create a `must` rule.
6. Do not auto-apply movement, rerouting, via, zone, footprint, netclass, or rule changes. Emit
   `repair_intent` and suggested fixes only.
7. When evidence is missing, emit `unknown`, `unsupported`, or an explicit residual risk. Never
   infer PASS from successful process exit, empty optional output, or tool installation.
8. When the schematic entered PCB generation through a `sch_review_gate_override` (the user
   skipped the semantic design-intent review), `init` binds it (workspace input closure, or
   `.kicad-auto/confirmations/sch-review-gate-overrides/` beside the bound schematic at its exact
   hash) and the runner adds it to `residual_risks` with the user's verbatim instruction. Report
   it in the release summary; it is never a passed schematic review.

## Workflow

1. Locate the project and board.
   - Resolve `.kicad_pcb` and its sibling `.kicad_pro`, schematic review handoff, semantic manifest,
     constraint set, datasheet/profile store, and confirmation/waiver state.
   - KiCad reads netclasses, clearances and custom `.kicad_dru` rules from files beside the board.
     Without the `.kicad_pro`, DRC only applies KiCad defaults, so `pcb.drc.clean` is
     `shadow`/`unknown` and cannot cover the required check. kicad-cli also silently drops every
     custom rule of a `.kicad_dru` it cannot load; the run proves the rules load first and
     otherwise records `pcb.drc.clean` `shadow`/`unknown` with the KiCad parse error
     (`tooling.drc_custom_rules`, review item `pcb.drc.custom_rules_not_loaded`).
   - `init` binds the dependency fingerprint (board, design rules, semantic handoff, its
     `signal_paths`, stackup, review policy digest; fields in `references/report-schema.md`).
     `run`, `validate`/`publish` and PCB publication recompute it; any drift makes the review
     `stale` and publication refuses with `review_stale`, even when the board and `.kicad_pro`
     did not move. A bound semantic handoff that is invalid fails the review outright; only a
     board with no handoff (board-only entry) reviews without one.
   - `init` binds the schematic the board must match: a PCB generation workspace's
     `input_closure.schematic_path` at its recorded `schematic_sha256`, else the `.kicad_sch`
     named like the board beside it, with every hierarchical sub-sheet and the circuit's
     electrical fingerprint; a board-only workspace binds none. A presentation-only edit keeps the
     review fresh; a changed circuit (connectivity, net names, part fields) makes it `stale`, and
     a workspace whose circuit changed after entry needs a new workspace, not another review.
   - When an earlier reviewed version exists (a prior board file or a git commit), call
     `diff_pcb_boards` to pick the nets and footprints to inspect first. It is orientation only:
     every required check still runs against the current board, and an empty diff never stands in
     for gate evidence.

2. Initialize an immutable review staging area.
   - Run `python3 scripts/pcb_review.py init --project-root ... --board ... --component-roles
     <semantic handoff component_roles.json>`. Without `--component-roles` the required
     `pcb.placement.component_roles` check fails with `component_roles_not_supplied`. Pass
     `--schematic <root .kicad_sch>` only when the schematic is neither bound by a workspace nor
     named like the board; it must agree with a workspace binding. `--min-body-gap-mm` (default
     0.2, JLCPCB's assembly minimum): use the assembler's figure when it differs.
     `--via-plating-mm` records the fab's via barrel plating; only with it (and a sourced rail
     budget and stackup) can `pcb.power.via_current` reach `must`.
   - Agents write only `provider_results/` artifacts and `review_inputs.json`; the compiler owns
     hashes, `check_registry.json` (the required-check list) and the final `pcb_review.json` gate.

3. Discover and preflight project-owned providers.
   - Run `python3 scripts/pcb_review.py preflight` and save its JSON.
   - Prefer a project-owned structured PCB evidence collector when one is available.

4. Run deterministic core checks.
   - Run `python3 scripts/pcb_review.py run --staging <path>`: it extracts `pcb_graph.v1`, runs
     KiCad CLI DRC, and captures raw reports, command metadata, versions, hashes and normalized
     check results.
   - The required set, written by `init` into `check_registry.json`: `pcb.file.parseable`,
     `pcb.drc.clean`, `pcb.connectivity.complete`, `pcb.placement.component_roles`, the ten board
     checks below, and `pcb.schematic.parity` whenever a schematic is bound.
   - Schematic parity runs in the same DRC (on a scratch copy with the bound schematic beside it,
     `references/providers.md`). Results: `pass`/`fail` (qualified); `unknown` (`must`, with the
     reason) when the schematic changed since binding, a sub-sheet could not be staged, kicad-cli's
     console count is missing, or the project's rule severities `ignore` a blocking parity type;
     `not_applicable` when no schematic is bound (with the reason, a residual risk and a
     `non_blocking` item, never a pass). Fix an attribute mismatch on the intended side with the
     `apply_pcb_workspace_patch` op `set_footprint_attributes` or
     `set_schematic_symbol_attributes`; fix anything else with Update PCB from Schematic. KiCad
     does not compare `exclude_from_pos_files`.
   - `pcb.connectivity.complete`: KiCad's `unconnected_items` is the authority (computed over the
     saved copper, persisted fill, no refill, so a stale or unfilled zone already reads as
     unconnected). The project-owned analyzer corroborates and supplies per-net islands for repair
     intent. When it reports a break KiCad does not see, the check is `unknown` (`must`) with a
     blocking `pcb.connectivity.provider_conflict` item, never `pass`, until the disagreement is
     explained. Without the board's own `.kicad_pro` the check rests on the analyzer alone, is
     `shadow`, and cannot cover the required check.
   - Attribute rule-configuration violations separately from layout defects. A clearance
     violation between two pads of one footprint (`root_cause.kind =
     footprint_intrinsic_pad_gap`) is footprint-intrinsic; its repair intent is a confirmed rule
     decision (footprint-local clearance at the measured gap, above the fabrication floor), never
     a move or reroute. When many clearance/width/drill errors share one required value equal to a
     KiCad default (0.2 mm clearance or width, 0.3 mm drill) while the copper sits at a consistent
     smaller value, suspect Board Setup/netclass values that were never set (common after
     importing another EDA's board) before suspecting the geometry.

5. Add scoped PCB checks when evidence exists.
   - Connectivity: ratsnest/unconnected pads and nets.
   - Placement: board-edge, keepout, courtyard, functional-block flow, connector/mechanical
     anchors, decoupling/clock/ESD/switching-loop placement.
   - Routing: width/clearance, via use, bend/fragment quality, unnecessary detours, congestion,
     differential-pair symmetry and length constraints. Run `evaluate_pcb_route_quality` for the
     deterministic part, passing the project `style_profile.v1` when one exists. Its
     `review_items` carry `maps_to` factor IDs. `right_angle_bend` and `non_octilinear_track` are
     `must`/`blocks_release` (routing style is a hard contract); every other item is
     `non_blocking`, and the score ranks candidates and never enters the gate. Its parallel-run
     count is a proximity proxy, not a coupling model.
   - Collinear overlap (`pcb.routing.collinear_overlap`, `pcb_track_overlap.json`): same-net,
     same-layer collinear segments whose spans overlap. DRC never flags them and every length sum
     over-counts. Items are `should`/`non_blocking` with a `merge_collinear_tracks` repair intent;
     read union length, not summed length, for any length or skew judgement while one is open.
   - Mechanical lands (`pcb.footprint.mechanical_pad_nets`): a land at least 3x a normal
     contact's area, or off the contact row, that shares the contact's pin number and sits on a
     non-ground, connected net is a `pcb.footprint.mechanical_pad.*` item: `must`/`blocks_release`
     when off-row (hold-down, mounting tab), `should`/`non_blocking` inside the contact envelope
     (exposed/drain pad). The router treats such a land as a legal connection point, so a supply
     stub and via may land on a connector tab. The fix is in the footprint library (renumber to a
     GND pin), not in copper; an electrical tab the datasheet ties to the net is waivable.
   - Assembly bodies (`pcb_assembly_bodies.json`, every assembled footprint; DNP, board-only and
     position/BOM-excluded parts are skipped, through-hole parts count). A body is the F.Fab
     outline, else the silk outline's footprint-frame box, else the courtyard, else the pads
     (`body_sources`).
     - `pcb.assembly.body_spacing`: a same-side pair closer than the minimum is a
       `pcb.assembly.body_spacing.<A>-<B>` item, `must`/`blocks_release`, with signed `gap_mm`
       (negative = overlap); a gap equal to the minimum passes. The fix is a footprint move, never silk cleanup. The silk proxy is
       conservative (silk drawn 0.075 mm outside a body reads 0.075 mm closer per side): when a
       part has no F.Fab and the gap comes from its silk, check the real body (datasheet or the
       assembler's 3D model) before waiving.
     - `pcb.footprint.courtyard_sanity`: one `pcb.footprint.courtyard.<library_id>` item per
       library footprint, `should`/`non_blocking`: `courtyard_missing`,
       `courtyard_excludes_pads`, `courtyard_excludes_fab_body`,
       `courtyard_excludes_silk_outline`, `courtyard_hugs_pads` (within 0.05 mm of the pad box on
       every side). KiCad's `courtyards_overlap` and the placement gate trust that outline; the fix
       is in the library.
   - Component roles (`pcb.placement.component_roles`, `pcb_component_roles.json`): reads only the
     AI-authored `component_roles.v1` records and never decides what a part is. A connector's
     opening is its record's `mating_face` turned into the board frame, compared with the
     record's access intent. Every `pcb.placement.component_roles.*` item is
     `must`/`blocks_release`:
     - `component_role_missing`: a board footprint has no record;
     - `component_role_needs_user`: all such questions are joined into one `user_question` (run
       output and `open_confirmations`); ask it once, record the answers in the semantic stage and
       re-derive the handoff;
     - `connector_record_invalid`;
     - `connector_opening_misoriented`: a perpendicular opening is `up` on the front side and
       `down` on the back side, so a back-side stacked header declared `up` fails here;
     - `connector_not_at_edge` (an outward opening farther than `max_edge_gap_mm`, default 2 mm);
     - `connector_insertion_zone_blocked`: another courtyard or a cutout in front of the opening
       (outward: up to the edge; inward/internal: `cable_keepout_mm` deep; `up`/`down`: the
       connector body outline on the side it opens to);
     - `antenna_not_facing_edge` / `antenna_not_at_edge`: an `onboard_antenna: true` record whose
       `antenna_side` does not face its nearest board edge, or whose antenna end is more than 1 mm
       inside it (overhang is fine).

     The fix is the part's pose or its record, not copper.
   - Unchecked pad arrays (`pcb.placement.pin_field_escape`, `pcb_pin_field_escape.json`): every
     3+-row (BGA/LGA) pad array, detected as the placement gate does, whether or not the board went
     through that gate; no check evaluates its escape capacity. With the user's still-matching
     `confirm_pcb_pin_field_escape` acceptance the `pcb.placement.pin_field_escape.<ref>` item is
     `should`/`non_blocking` plus a `residual_risks` entry (carry it into the report, never as a
     pass of that escape); otherwise it is `must`/`blocks_release`. Ask the user and record only
     their explicit acceptance; else the fix is a proven fan-out or a footprint/placement
     redesign. It is not waivable in the review.
   - Manual copper (`pcb_manual_copper.json`): every span pcb-generation drew by hand under a
     `pcb_manual_copper_justification.v1` that the board still carries becomes one
     `pcb.routing.manual_copper.<id>` item, `should`/`non_blocking`, plus a `residual_risks` entry
     with its reason and judgement. DRC and connectivity judge that copper like any other; the
     item never blocks by itself. Read the justification against its render and carry it into the
     report.
   - Differential pairs: run `evaluate_pcb_differential_pairs` and read `identification.tier`
     first. `name_convention` (KiCad's net-name suffix rule alone, which also matches supply rails,
     so those are excluded with a reason) items are observations against an assumed threshold the
     item names and never block. Only a `declared` tolerance (`special_routing_profile.v1`/`.v2` or a
     `.kicad_dru` rule) may raise a `must`, per rule 5. A declared pair's skew is time on its
     `pair_ends` trunk against `skew.timing` (the record's `skew`): `must` only for a `limit`
     basis, and an `undetermined` range is never a pass. Where a `.kicad_dru` rule already
     constrains the pair, KiCad DRC owns that gate and the item complements it. Arc copper, zone
     copper and half-routed pairs return `unknown` with a reason, never a pass. No item carries
     `maps_to`; the repair path is `plan_pcb_special_routes` with an evidence-bound profile.
   - Zones: actual post-fill islands, neckdowns, thermal spokes, connected pads, stitching vias,
     and refill freshness (`analyze_pcb_postfill`). Zone plan or pre-fill prediction is not final
     evidence. Several non-overlapping same-net zones on one layer are legal, not a defect by
     themselves. A neck below `minimum_neck_mm` is repaired by a zone or clearance change at
     `minimum_neck_at_mm`, never a reroute.
   - Board checks: `run` measures ten checks on the board's real copper (`pcb_board_checks.json`).
     Signal-intent checks read the semantic handoff's `pcb_guidance.signal_paths` and are
     `not_applicable` without a handoff: `pcb.signal_path.series_termination` (a series part's
     distance to the end it belongs at), `pcb.signal_path.xsignal_length` (length, vias and detour
     driver-to-receiver through series parts), `pcb.signal_path.match_group` (delay to the group's
     reference path, vias included, against the skew budget its `timing` gives; `must` only for a
     `setup_hold` or `limit` basis with evidence; `unknown` when the range straddles the budget),
     `pcb.signal_path.branch_stub`
     (pull-up/pull-down/test-point stub length). Reference-plane checks read filled copper on the
     adjacent layer, never layer roles: `pcb.reference_plane.adjacent_coverage`,
     `pcb.reference_plane.transition`, `pcb.reference_plane.split_crossing`,
     `pcb.reference_plane.via_slot` (narrow webs and slots between foreign antipads, plus post-fill
     islands and necks of every plane net). Once per board: `pcb.stackup.signal_over_power`. Power:
     `pcb.power.via_current` (vias per rail transition against the rail's `power_budget`) and
     `pcb.power.entry_current` (copper crossing a ring just outside each rail source pad, and an
     external supply's ground pad, against the budget; an unbudgeted source is `unknown`). A
     finding is `must` only for a clock or high-speed signal whose intent carries evidence, or
     with a datasheet/config/user value; every policy default backs `should`. Zones without a fill
     make the reference-plane checks `unknown`: refill first. Thresholds are provisional until
     calibrated on real boards.
   - Region triage (`pcb_review_triage.json`): open findings grouped into regions named by the
     Stage 4 block, regions holding a blocker first, the rest ranked by severity x signal class x
     exceedance plus per-net confidence. The top 3 are rendered (`renders/`, pads lettered with
     `U1.27` aliases) with a board overview and a small JSON slice each; the rest are reported only.
     A finding with no box is board-level and never placed in a region.
   - Visual/semantic review: read the triage renders first, then the region slice; pull more
     only with `read_pcb_region_slice` or `render_pcb_region`. A judgement from a render is at
     most `should`, cites object aliases, and never puts a coordinate read off the image into a
     repair. Do not send the full board raw text unless a schema gap requires a scoped fallback.

6. Normalize findings and repair intent.
   - Merge duplicate provider findings without deleting raw evidence.
   - Keep hard violations separate from scores; scores never dilute a DRC blocker.
   - Map each actionable item to the smallest repair scope: zone repair, segment/net reroute,
     local placement repair, then broader layout repair. Silkscreen warnings are informational
     and no footprint move (except the body-spacing `silk_overlap`, rule 4). Text below the Board
     Setup floor (`text_height` / `text_thickness`) is a fabrication-legibility finding: report it
     `should` with repair intent `plan_pcb_silkscreen_cleanup`; other silk cleanup is optional, on
     user request.
   - Carry `maps_to` on any item a registered routing factor can act on; read the factor IDs from
     `pcb_routing_style_registry` and never invent one.
   - Send footprint replacement, locked-object changes, rule relaxation, waiver, high-risk
     parameter changes, and unsatisfied constraints to the unified confirmation queue.

7. Compile and publish the result.
   - Run `python3 scripts/pcb_review.py validate --staging <path>`.
   - Run `python3 scripts/pcb_review.py publish --staging <path>` only after validation succeeds.
   - State separately whether another PCB generation iteration is allowed
     (`generation_iteration_allowed`, false only when `stale` or `unsupported`) and whether release
     is allowed (`release_allowed`).

## Gate Semantics

Use precedence: `stale`, `unsupported`, `needs_user`, `fail`, then `pass`.

A check result's `status` is one of four: `pass` (computed, within threshold), `fail`
(computed, over threshold), `unknown` (should be computed but cannot: missing input, undecidable
reference, unresolvable path, a provider error, conflict or stale input) and `not_applicable`
(the board legitimately lacks the input, with the `reason`). A required check blocks exactly when
it is `fail` or `unknown` at `level: must`; a `should` result is reported and ranks its region. A
check that cannot run at all is `unknown` at `must`. Unknown never counts as a pass.

- `pass`: inputs are fresh, required-check coverage is 100%, every required check has qualified
  sufficient evidence, DRC is clean, and no blocking finding or confirmation remains.
- `fail`: DRC fails, a required check is `fail` or `unknown` at `must`, required evidence is
  missing, or a blocking rule remains unresolved.
- `needs_user`: a permitted high-risk decision can resolve the blocker.
- `unsupported`: the board uses a relevant feature that the active providers cannot safely read or
  review.
- `stale`: the dependency fingerprint drifted, or the bound schematic or a sub-sheet changed.
