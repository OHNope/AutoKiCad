# PCB Generation Tool Semantics

This document holds only what spans more than one tool: how their outputs chain, what a field
means in domain terms, which sequences are legal, and where the capability boundary is.

It deliberately does **not** list the available tools or restate their parameters. That list is the
MCP server's, and it is the only copy that cannot go stale: the server publishes each tool's name,
description and complete input schema through `list_tools` (a loaded tool definition is the full
schema; do not re-fetch it) and gates visibility by skill profile; `get_tool_input_schema` is only
for a tool the profile or workflow phase hides. Every failure is one error envelope (`success:
false`, `error_code`, `message`, `reason`, and a structured `recovery_action` `{kind, operation,
arguments}`) returned as an `isError` result; a rejected argument's `recovery_action` names
`get_tool_input_schema`. Discover tools there, and read this file for
the semantics no single schema can carry.

## Discovery order

Call `pcb_generation_capabilities` before planning anything — it reports the exact supported
operations and limitations of the running build, which is what decides whether a task is in scope.
Then read the tool's own published input schema rather than probing payload variants; the two
generic patch tools in particular publish a discriminated union for every allowed `op`, and that
union is the authority for fields such as `move_footprint.target.kicad_uuid` and
`move_footprint.arguments.position`.

Every board mutation that solves something is a **plan/apply pair**: the `plan_*` tool owns every
planning argument and returns a stored plan `plan` (`plan_id` of the form `plan:<kind>:<digest>`, `kind`, `status`, `applicable_when_planned`, `complete`, `open_count`, `freshness`), and the matching apply (`route_*`, `repair_*`, `refine_pcb_workspace_pad_distance`,
`stitch_pcb_workspace_vias`, `fanout_pcb_workspace_plane_vias`, `layout_pcb_workspace`,
`apply_pcb_power_distribution_rules`) takes only that `plan_id` plus apply-time arguments, revalidates
the bindings and replays it. Solve the planner against the workspace candidate so the plan binds the
workspace's own constraints. Plan first, inspect the result, then apply; an apply tool is never the
first call and never re-solves. `pcb_generation_capabilities` lists the pairs under
`plan_apply.pairs`.

## Capability and graph

Normal MCP responses expose a short `snapshot_ref` for file-snapshot chaining; the backend retains
the full SHA; the graph-slice tool takes that reference as `expected_board_ref` (a full
`sha256:<hex>` digest is accepted too). Workspace artifact refs retain `artifact_id`, `schema_version`, `sha256` and a
workspace-relative path so they can be passed to the scoped-read tool. Compact/summary artifact
reads require an explicit non-root JSON Pointer and a bounded `max_items`; `full` is only for
explicit local debugging or artifact reconstruction.

`max_items` bounds list length, not item size, so a pointer that lands on one large object — a
single `component_blocks` entry, one review finding — can still exceed the response budget by
itself. Project the fields instead of falling back to reading the file off disk:

- `fields=["reference", "dimensions"]` keeps only those top-level keys;
- `drop_fields=["pads"]` removes the bulky ones and keeps the rest;
- both apply to the object the pointer lands on *and* to each element when it lands on an array;
- `projection="field_names"` returns the field names, kinds and per-field JSON byte counts with no
  leaf content, which is the read to make first when the field names are not known yet.

`fields` and `drop_fields` are mutually exclusive, and an unknown field name is rejected with the
available names rather than silently returning an empty object.

Never guess a JSON Pointer. Call `list_pcb_generation_artifacts` once for artifact ids, hashes and
the pointer index (`include_json_pointers=false` when only ids and hashes are needed), or probe one
artifact with `read_pcb_generation_artifact(json_pointer="/", projection="field_names")` and descend
one level at a time. A root pointer under the default `projection="value"` is refused by the
response budget on `compact`/`summary`; that refusal is about leaf content, so add the projection
rather than switching to `full`. A read of a nonexistent pointer returns `suggested_json_pointers`.

`read_pcb_generation_graph_slice` defaults to `projection="object_ref"`. Use
`footprint_pose_compact` for poses, `pad_pose_compact` for pad alias/net/position/layers, and
`placement_envelope_compact` for exact occupancy geometry. Set `include_pads`, `include_envelopes` or
`include_geometry` only for a named evidence gap no projection covers; `projection="full",
include_geometry=true` emits every pad polygon twice. Raw DRC, patch operations, nested
pads/envelopes, full graphs and complete semantic review JSON are debugging reads, not workflow
defaults. Workspace freshness comes from `inspect_pcb_generation_workspace`, not from walking
`workspace.json`.

The workspace `generation_input` artifact uses `pcb_generation_input.v2`. Its explicit placement
projection contains `board_boundary`, `required_components`, `component_blocks` (including local
pad/SMD/hole geometry and dimensions), `source_rotation_operations`, `netlist`, `pad_bridging`,
`pad_distance_priority`, `safe_center_range_hints`, `allowed_rotation_codes`, the resolved inline
`placement_constraints`, `previous_context`, and `solver_parameters`.

`netlist[].nodes` holds one node per merged terminal: same-net pads on one footprint that share a
copper layer (a USB-C receptacle's A4/A9, both sides of a push button) are one terminal joined by
on-footprint copper. The collapsed duplicates stay visible in `netlist[].bridged_nodes` and carry
`bridge_role="bridged_duplicate"` in `component_blocks[].pads`; they are not unconnected pads, and
the router still owes the bridge listed in `pad_bridging.owed_bridge_connections`.
`pad_distance_priority` projects the longest required pad-to-pad connections first. The merge,
ranking and the legal shortening pass belong to `$pcb-displacement`; see that skill's
`references/tool-semantics.md`.
The packet is hash-bound to the graph and placement constraints; the layout plan records the exact
`generation_input_artifact_ref` used for that dry-run. Safe-center ranges are hints only when the
outline is absent or non-rectangular.

## Workspace and mutation

All PCB mutation tools accept `response_profile=compact|summary|full` and
`artifact_backed=true`. `compact` is the default. Placement plan/apply returns one
`placement_receipt.v2` containing only counts, timing, gate and warnings. The surrounding
compact envelope retains the hash-binding fields `plan_id`, `candidate_id`, `base_board_sha256`,
`constraints_sha256`, `constraints_source`, resolved clearance provenance and operation status.
Candidate, constraints, acceptance, operations, graph, patch and raw DRC remain artifact-backed. Use artifact refs plus non-root JSON Pointer reads
for normal follow-up; use `full` only for local debugging or artifact reconstruction.

### Mutation receipts

Every workspace mutation tool defaults to `dry_run=true`; that includes the route/repair applies,
`apply_pcb_workspace_patch`, zone tools, `refine_pcb_workspace_pad_distance`, `stitch_pcb_workspace_vias`,
`fanout_pcb_workspace_plane_vias`, `apply_pcb_fabrication_profile`, power-rule application and
`checkpoint_pcb_generation_workspace`. A preview writes nothing and still returns `success: true`
with `status: "previewed"`, `applied: false`, projected `effects` and `detail.projected_counts`. A
real apply returns `status: "committed"`, `applied: true` and the `receipt`. After every intended
apply, assert `applied is true` and that `effects.written.board` moved before reading anything else.
`validation.checks` lists what the operation's policy judged on the staged board (routing: `drc` and
`connectivity`, both required; edits: `drc` advisory, run when `run_drc=true`); the DRC delta is
`detail.drc_delta`. A refused apply is an error envelope that wrote nothing.

Every apply changes the candidate hash, so every other plan solved against the previous hash is
stale; plan and apply one at a time. A plan whose solve failed is written with `applicable: false`
and no sha256; applying it returns `error_code: "plan_not_applicable"` and writes nothing.

An apply whose `detail.drc_delta.drc_phase` is `"intermediate"` ran while a filled zone predates the
new copper. Its DRC defers only the zone-citing clearance/unconnected findings (counted in
`detail.drc_delta.deferred_zone_violation_count`); every other finding still gates. Refill once, then judge DRC in
`drc_phase="final"`, where nothing is deferred. A zone cited against itself in `unconnected_items`
is a pour split into islands of its net: it is counted like any open
(`drc_delta.zone_fragment_unconnected_count` names how many) and, on a fresh fill,
`drc_delta.zone_fragments` locates each island with its pads and via count (pcb-routing
tool-semantics "Zone-fragment opens"). To inspect a stale board without mutating it,
`read_pcb_drc_report(refill_zones=true)` refills a temporary copy; that result is not recorded as
the board's DRC evidence.

### DRC schedule

DRC runs at checkpoints, not after every mutation. The single-track/via/arc tools
(`add_pcb_workspace_arc_track`, `add_pcb_workspace_advanced_via`) and placement rounds
(`apply_pcb_placement_patch`) default `run_drc=False`, because a `kicad-cli pcb drc` shell-out costs
4–5 s. Zone creation/refill, board-outline changes and the generic workspace patch default DRC on;
routing, stitching and fan-out applies always run it as a required check. Read their
`detail.drc_delta` instead of calling `read_pcb_drc_report` again. The flow ends in one full DRC
verify on the routed, filled candidate; never skip DRC because the routine mutations skipped it.
DRC only runs on a real apply. Never shell out to `kicad-cli` or parse a `.rpt` file yourself.

kicad-cli silently drops every custom rule of a `.kicad_dru` KiCad cannot load (exit 0, no
message, a report that looks authoritative). Every DRC therefore first proves the rules load
(`checks.drc.custom_rules`, `status` `loaded` or `none`); a rejected file fails the DRC-running
call closed with `error_code: drc_custom_rules_not_loaded` and `drc_custom_rules.parse_error`
(KiCad's message, `line`, `column`; nothing is applied), and `drc_custom_rules_unverified` when the
proof cannot run (no pcbnew Python). Fix the `.kicad_dru` and rerun.

### Lifecycle

Workspace lifecycle uses `inspect_pcb_generation_workspace`, `resume_pcb_generation_workspace`,
`checkpoint_pcb_generation_workspace`, `publish_pcb_generation_bundle`, and the separately confirmed
`publish_pcb_candidate_to_active`. The checkpoint's `checkpoint_id` input is recorded in the
manifest as `snapshot_id`; the checkpoint is also a dry run unless `dry_run=false`. Active publication requires a release-granting review, candidate
and active hash preconditions, a persisted confirmation, backup, round-trip, and post-publish DRC.
The dry run needs no confirmation. `confirm_pcb_active_publication(reason=...)` stores the user's
approval under `<project>/.kicad-auto/confirmations/pcb-active-publications/`, bound to the
workspace, candidate, review manifest, current active board and `include_project_rules`; the real
publication accepts that `confirmation_id` once and refuses anything else
(`publication_confirmation_invalid`). The compact receipt carries the hash binding
(`candidate_sha256`, `review_sha256`, `reviewed_board_sha256`, `active_before_sha256`,
`active_after_sha256`), `confirmation_id`, `backup`, `post_publish_drc`, `publication_ledger` and
`audit` (path + sha256 of `published/active-publication-audit.json`).
The active board is written in KiCad's own file format (`audit.native_format`): kicad-auto
serializes boards on one line, so publication re-saves the reviewed candidate through KiCad and
keeps that file only when every reviewed node survives unchanged; otherwise it publishes the
reviewed bytes and says why. The published hash (`active_after_sha256`) then differs from the
reviewed one; republishing the same candidate recognises it (`board_already_published`).
Publication refuses (`kicad_project_open`) while KiCad holds a lock (`~<file>.lck`) on the
project, board or schematic, and so does `apply_pcb_fabrication_profile`: KiCad keeps the project
settings in memory and writes them back on its next save, silently reverting what was written.
Each publication records the rule paths it wrote, before and after, in
`<project>/.kicad-auto/pcb-publications.json`. Workspace creation compares the active `.kicad_pro` with that ledger
(`published_project_rules`): a path back at a pre-publication value is a stale-save revert and is
restored into the candidate, so the next reviewed publication writes it back; a path changed to
anything else is the user's edit and is only reported under `changed`.
It always reports `project_rules_diff`, a three-way merge with base = the workspace's entry copy of
the project (taken at workspace creation), theirs = the candidate and ours = the active project.
Every `.kicad_pro` JSON path the candidate changed since base is carried over — netclasses, patterns,
track-width/via/diff-pair presets, design rules and anything else a generation tool wrote; there is
no key list. `project_rules_diff.kicad_pro.changes` lists each path the active file would change,
with `before`/`after`, grouped as `netclasses`, `presets`, `design_rules` and `other` (bounded,
`truncated` flags the cut). `meta.filename` is ignored. Lists compare as whole values, except
`net_settings.classes`, keyed by `name` and merged field by field, and
`net_settings.netclass_patterns`, treated as a set of `netclass`+`pattern` entries, and the
`board.design_settings` size presets (`track_widths`, `via_dimensions`, `diff_pair_dimensions`),
also sets. So a netclass or preset the user added in the active project and one the candidate
added do not collide. `.kicad_dru` is
one whole-file value in the same check. Paths only the active side changed are kept.
`include_project_rules=true` writes the merge, reports `project_rules_written` (paths per file),
and is rolled back with the board. It fails `project_rules_conflict` (`conflicts` lists the paths)
and writes nothing when both sides changed a path to different values. When the active board
already equals the candidate, for example after an earlier publication whose rules merge dropped
settings, the same call with `include_project_rules=true` is still accepted under the same review
and confirmation checks. It skips the board copy, reports `board_already_published: true`, merges
only the rules and keeps backup, post-publish DRC, rollback and audit. The receipt splits
`board_changed` from `project_rules_changed` (would write on a preview, wrote on apply), and
`changed` is true when either is. Generation bundles include
the candidate `.kicad_pro` and `.kicad_dru`.

Both publication tools read a published `pcb_review.v1` manifest. Release is granted only by
`gate_result.status="pass"` plus `gate_result.release_allowed=true`; the legacy `release_ready`
boolean is still accepted as an alias. The manifest must record the reviewed board in
`gate_result.input_hashes.board`, and that hash must equal `expected_candidate_sha256`. A manifest
with no board hash, or one that reviewed a different board, is rejected before any publication.
Rule writes leave the board hash unchanged, for example `add_local_clearance_rule` (candidate
`.kicad_dru`) and `apply_pcb_power_distribution_rules` (candidate `.kicad_pro`). So the manifest
must also record `gate_result.dependencies`, and the candidate's recomputed dependency fingerprint
must equal it: the board, the design rules (the canonical digest of the `.kicad_pro`
`net_settings` and `board.design_settings` plus the `.kicad_dru` file hash), the semantic handoff,
its `signal_paths`, the stackup and the review policy digest. A mismatch fails `review_stale`
(naming what drifted) before anything is written, with or without `include_project_rules`;
re-run pcb-review on the candidate and publish with the new manifest. KiCad rewriting `meta` when
it opens the project does not change the fingerprint. A manifest without `dependencies` is
rejected.

Workspace creation copies the sibling `.kicad_pro` and `.kicad_dru` next to the candidate, because
KiCad resolves netclasses, clearances, and custom rules from files beside the board. It also writes
the project's `fp-lib-table` / `sym-lib-table` into the workspace with `${KIPRJMOD}` (and bare
relative URIs) pinned to the active project directory (`manifest.library_tables`); without them DRC
on the candidate reports every project footprint library as missing (`lib_footprint_issues`).
`resume_pcb_generation_workspace` backfills the tables into a workspace created before this, and a
`refill_zones` DRC copy carries them too. `manifest.design_rules`
records `source` (`project` or `kicad_defaults`), the bound source hashes, and, when the active board has
no `.kicad_pro`, an explicit limitation that DRC is only checking KiCad defaults. Changing a bound rule
file makes the workspace stale for both `inspect_pcb_generation_workspace` and any further apply.
Freshness compares content, not bytes: KiCad rewrites the `.kicad_pro` whenever the project is
opened, so a source whose parsed content (ignoring `meta.filename`) still equals the workspace's
`entry.kicad_pro` baseline stays fresh. A rule sidecar that appears beside the active board after
binding — typically a new `.kicad_dru` — is reported as `.kicad_dru:added` and is stale.
The active board and the schematic are compared by content too. An active board whose content
equals the entry copy (a KiCad re-save, a zone refill) is fresh; a schematic whose circuit
(connectivity, net names, part fields) equals the one the bound semantic handoff analysed is fresh
however its presentation changed. When the only stale inputs are the active project's rules (rule
sidecars, and the active board's `general`/`layers`/`setup` forms such as stackup and layer roles)
or its presentation (non-copper graphics, the title block, footprint text fields),
`resume_pcb_generation_workspace` returns `rebase` (`eligible`, `board_forms`,
`presentation_items`, `project_rule_paths`, or `conflicts`/`blockers`).
`rebase_active_changes=true` merges those changes into the candidate with the same three-way merge
as publication (base = the entry copy; footprint text merges field by field, so the candidate keeps
its own footprint poses), re-takes the entry copy from the active project (the DRC baseline goes
back to `pending`), runs DRC on the candidate (`rebase.drc`), records `rebase-NNNN.json` under
`candidate_rule_changes` and resumes. A conflict, a changed circuit or handoff, or any other
active-board change writes nothing. The candidate's
rules fingerprint or hash changes, so re-run pcb-review before publishing.
Freshness binds the active project, not the candidate's copy, so the sanctioned candidate rule
writes (`set_netclass_fields`, `add_local_clearance_rule`) never make the workspace stale.
Custom rule values need explicit units (`0.2mm`, `8mil`); KiCad 10 silently ignores a bare `0.2`.
The compact workspace-entry receipt exposes `candidate_project.path` when a `.kicad_pro` was copied.
For manual editing of project settings such as Board Setup predefined sizes, open that project file
with KiCad Project Manager, then open the paired candidate board; opening the `.kicad_pcb` directly can
leave the editor outside project context and show “Project is missing or read-only.”
Preset lists use KiCad's mandatory leading zero sentinel: `0.0` for tracks, zero diameter/drill for
vias, and zero width/gap/via-gap for differential pairs. Keep the ordinary netclass sizes and each
profile-backed MIPI dimension after that sentinel; a positive-only array can be normalized by KiCad to
the sentinel alone and appear blank in Board Setup.

Zones follow the copper order in the SKILL: plane-role inner-layer zones right after placement,
outer pours and the final refill after routing. A zone is never a routing obstacle unless
`zones_block=true`. Re-run DRC after fill; do not build pre-fill, island, neck, thermal or
return-path optimization loops.

Allowed low-level operations (the `apply_pcb_workspace_patch` union) include track/arc/via add and
remove (with optional `locked`), `set_copper_locked`, `update_track_width`, `remove_net_copper`,
`add_local_clearance_rule` (writes the candidate `.kicad_dru`; a rules text KiCad would not load is
refused with `drc_custom_rules_not_loaded` and nothing is written), `assign_fine_vias {clearance_mm}`
(writes the placement gate's fine-via nets as the `kicad_auto_fine_via` rule of the candidate
`.kicad_dru`; the caller cannot name nets; recorded like any rule change and published with the
rules; via-planning tools refuse with `fine_via_assignment_pending`/`_unverified` until it
matches the current placement), `set_netclass_fields` (writes the
candidate `.kicad_pro`; see "Netclass rules"), footprint
place/move/rotate, `set_footprint_locked` and `move_footprint_field` (see "Footprint locks, fields
and silkscreen"), straight polygon board-outline add, exact board-edge removal, zone
add/update/remove, zone fill, and `add_keepout_area {outline, layers, forbid: {tracks, vias, pads,
copperpour, footprints}, name?}`. The last writes a KiCad rule area: no net, the listed copper
layers, at least one restriction. Routers and plane fan-out treat it as an obstacle, the
placement gate reports footprints inside a `footprints` area as `keepout_collisions`, and KiCad
DRC reports copper inside it as `items_not_allowed`. Use it for mechanical keep-free regions a
footprint cannot carry (a mezzanine overhang, copper under a module); remove it with
`remove_zone` and its UUID. Removal and footprint mutation require exact KiCad UUIDs or the
published aliases. The active board is never the target, except for rule 1's gated project-setup
tools. Zone fill requires a
discoverable KiCad Python/pcbnew provider and uses `ZONE_FILLER`; it is not simulated by writing
`filled_polygon` expressions.

There is no schematic-to-board MCP tool. After a fresh review permits the transition, the user must
update the PCB from the schematic in KiCad and save it. Then call
`create_pcb_generation_workspace_from_manual_update`; it exports the current schematic netlist,
checks exact reference + pin/pad + net correspondence, binds both file hashes and the semantic
handoff, and refuses to create a workspace on mismatch. A handoff that is not `pcb_ready` is
refused (`pcb_readiness`) unless its only blockers and unresolved items are PCB facts the board
now carries: `pcb.mechanical.board_outline` (a closed Edge.Cuts outline) and
`pcb.stackup.differential_pair_geometry` (stackup core/prepreg layers with thickness and
epsilon_r, plus a diff-pair preset with width and gap in the `.kicad_pro`). Then entry proceeds
with `input_closure.resolved_by_board` listing each item and its evidence; nothing else is lifted.

For the earlier imported-board placement phase, use
`create_pcb_generation_preboard_workspace`. It requires the fresh semantic handoff and exact
schematic/PCB correspondence, accepts a partial handoff when the requested work is limited to
relative placement, and creates an isolated workspace whose closure is explicitly scoped to
`pcb.preboard_global_layout` and `pcb.preboard_relative_displacement`. It does not assert
`pcb_ready`, board containment, edge access, routing, or release readiness.

Its default `response_profile="compact"` returns hash-bound references to the
`placement-constraints.json` and `input_closure.json` it just wrote, plus constraint counts by kind
and the scope lists, rather than inlining both documents. A **blocked** entry always returns full
detail regardless of profile, because there the detail is the answer.

The semantic core remains authoritative when presentation changes only the schematic SHA: the
handoff's `schematic_projection.json` is diffed against the current schematic, exactly as the
review's projection is for `sch_review`. When no electrical layer changed, the entry binds every
object the semantic artifacts name to the current snapshot (unique reference, same symbol UUID as
`object_refs`) and reports `freshness_basis="electrical_projection"`; no bind-final, rebind or
receipt is needed. A final `object_binding_receipt.v1` passed as
`final_object_binding_receipt_path` is still verified (analysis ID, semantic-handoff hash, final
schematic hash, unique bindings) and bound into workspace freshness. Do not republish or rewrite
semantic core artifacts. A handoff published before projections is admitted only on its exact
analysed bytes; migrate it with `rebind_semantic_handoff` (see sch-semantic-analysis's
artifact contract).

The initial-layout tools publish the complete `board_outline_source` enum in their input schemas.
Supply exactly one of `existing_saved_edge_cuts`, `project_mechanical_spec`,
`imported_enclosure_constraint`, or `user_confirmed_dimensions`. The value classifies provenance;
it does not submit geometry, and the saved board must already contain a closed usable outline.
Omission is fail-closed as `needs_user` / `board_outline_source_missing`; no default is inferred.
This requirement applies to initial board-aware layout and to edge-access/antenna anchors. The
local/joint displacement tools also support an explicit pre-board phase with no `Edge.Cuts`; they
continue exact relative/collision/keepout checks and defer mechanical containment.
The global placement tools expose the same phase through `preboard=true`; omit
`board_outline_source` and inspect `acceptance_report.containment_mode` plus
`preboard_relative_geometry_legality`.

Pass the published `sch_review.v1` as `sch_review_path`. The entry verifies it before any other
work: `gate_result.status="pass"`, `gate_result.sch2pcb_allowed=true`,
`required_check_coverage=1.0`, and a review that still holds for the current schematic. Same
bytes hold trivially. Otherwise the entry diffs the review's `schematic_projection.json` against the
current schematic: a circuit change (connectivity, net names or netclasses, any part field) returns
`sch_review_gate` with a `diff` naming what changed, and a presentation-only change is admitted once
the deterministic ERC, static and presentation checks pass again. Adding parts that join no net
(pinless `Mechanical:MountingHole` symbols: no pin, so no net node, no change to any existing part)
is admitted the same way and named in `sch_review_equivalence.mechanical_additions`; a hole with a
pad pin (`MountingHole_Pad`) is a circuit change. A missing review returns
`sch_review_required` and a failing, incomplete or electrically different review returns
`sch_review_gate`; neither creates a workspace. `input_closure.json` records the admitting basis
as `sch_review_equivalence.basis` (`exact`, `electrical_projection` or `mechanical_additions`).
The semantic handoff stays fresh across the same addition without re-analysis
(`freshness_basis="semantic_core_plus_mechanical_additions"`) when the core is bound to the final
schematic and the added symbols are the only change; if other presentation edits came with them,
the objects are bound from the current snapshot (`freshness_basis="electrical_projection"`). The
accepted review
is bound into `input_closure`, so replacing it later makes the workspace stale for both
`inspect_pcb_generation_workspace` and any further apply. When the schematic has no fresh semantic
handoff, run `$sch-semantic-analysis`; the verified manual-update entry returns
`semantic_analysis_required` instead of silently opening routing scope. A published partial handoff
may open only its declared covered scopes while preserving degraded and blocked scopes.

## Project record maintenance

Cleanup always preserves sources, confirmations, waivers, profiles, design-data, the active
generation closure, and the latest published schematic review bound to that active generation. Passing
`include_published_history=true` still cannot delete protected closure data.
Use `reset_kicad_auto_history` when the active pointer itself is stale or should not influence a new
workflow. It fails closed if the active handoff has no retainable semantic artifacts or an artifact
hash does not match, and it is also dry-run by default.

## Placement

Placement inputs include clearance, grid, deterministic seed, bounded iteration counts,
authoritative board-outline source, and optional `edge_anchor`, source-backed
`antenna_edge_anchor`, `functional_block`, legacy `proximity`, or UUID/evidence-backed
`relative_placement` constraints. Omit inline constraints when the workspace already binds
`placement-constraints.json`; alternatively pass `constraints_artifact_ref` from the artifact API.
An explicit `anneal_iterations=0` disables refinement and is reported distinctly from the production
default. Inspect the placement receipt first; read legalization/conflict results, per-net objective
contributions, per-constraint errors, acceptance, or limitation details only by scoped JSON Pointer
when a concrete decision requires them.

Automatic placement (`layout_pcb_workspace`) and the shortening pass keep movable bodies out of the
blocking routing corridors the placement gate reserves: differential pairs named by the workspace
semantic handoff (`pcb_guidance.special_net_classification`) or last declared to the gate
(`declared_pairs`, kept in the workspace's `declared-pairs.json`). Warning corridors (fine-pitch
escape regions, power trunks) are a soft cost there, not a reject. See `$pcb-displacement` and
`docs/pcb-placement-fanout.md`.

## Footprint locks, fields and silkscreen

- `set_footprint_locked {target: {reference}, locked}` (also accepted by
  `apply_pcb_placement_patch`) locks or unlocks a footprint. Placement refinement freezes locked
  footprints; lock mating connectors once their pose is fixed.
- `move_footprint_field {target: {reference}, field: "Reference"|"Value", position?,
  rotation_deg?, visible?, layer?, text_height_mm?, text_thickness_mm?}` moves, rotates, hides,
  re-layers or resizes one footprint text field; `layer` is `F.SilkS`, `B.SilkS`, `F.Fab` or
  `B.Fab`. `text_height_mm` sets the font height and scales the width with it (KiCad writes
  `(size HEIGHT WIDTH)`); `text_thickness_mm` sets the stroke.
- `update_board_text {target: {kicad_uuid} | {object_id: "board_text:<uuid>"}, text?, position?,
  rotation_deg?, layer?, text_height_mm?, text_thickness_mm?}` edits one board-level `gr_text`
  (a silkscreen title or label); moving it to a `B.` layer adds `justify mirror`, to an `F.` layer
  removes it. `remove_board_text {target}` deletes one. Both need the exact UUID, which
  `plan_pcb_silkscreen_cleanup` reports in `board_texts`.
- `set_footprint_attributes {target: {kicad_uuid} | {reference}, dnp?, exclude_from_bom?,
  exclude_from_pos_files?}` sets a footprint's assembly flags in KiCad's `attr` order. They must
  match the schematic symbol (`set_schematic_symbol_attributes`); `$pcb-review` checks that
  against the workspace's bound schematic (`pcb.schematic.parity`, `footprint_symbol_mismatch`
  blocks release).
- `set_footprint_side {target: {kicad_uuid} | {reference}, side: "front"|"back", position?,
  rotation_deg?}` moves one unlocked footprint to the other board side the way KiCad's
  top/bottom flip stores it (verified against pcbnew): layers trade sides, footprint-local y
  is mirrored, the footprint angle is negated and texts are mirrored. `rotation_deg` is the
  absolute angle after the flip; KiCad's left/right flip equals the top/bottom result turned
  180 degrees. A footprint already on that side only takes the pose (`flipped: false`). It refuses
  content it cannot mirror (custom-shape, chamfered or trapezoid pads, inner-layer pads,
  embedded zones, text boxes). Use it for a part whose side is a mechanical fact, such as a
  stacking connector under the board, then lock it; `$pcb-displacement` places front-side parts
  only and treats the locked back-side footprint as a fixed obstacle on its own side (front-side
  parts may sit above it; only its drilled pads reach the front).
- `remove_footprint {target}` removes a board-only footprint (`attr board_only`, no schematic
  symbol), such as an imported dimension holder. A footprint with a symbol is refused: delete the
  symbol and update the PCB from the schematic.
- `remove_board_graphics {layers, within_mm?, kicad_uuids?}` removes board-level lines, shapes,
  texts, text boxes, dimensions, tables and images on documentation layers (`User.N`, `Dwgs.User`,
  `Cmts.User`, `Eco1.User`, `Eco2.User`, `F.Fab`, `B.Fab`). `within_mm` `[x0, y0, x1, y1]` limits
  it to items wholly inside. `kicad_uuids` limits it to those exact items, and only with it may
  `layers` name `F.SilkS`/`B.SilkS` (for example redundant end-cap dots from an imported logo);
  every listed UUID must be found. Silkscreen is never cleared wholesale; copper, mask, paste and
  `Edge.Cuts` are always refused. Removed UUIDs leave their groups; a group left empty is
  removed. Finding nothing is an error.
- `plan_pcb_silkscreen_cleanup(board_path, clearance_mm=0.1, max_moves=100,
  fallback="fab"|"hide"|"none", normalize_text=true)` is read-only. With `normalize_text` it reads
  Board Setup `min_text_height` / `min_text_thickness` from the sibling `.kicad_pro`
  (`text_floors_mm`) and raises every visible silk text below them to the floor -- footprint
  fields through `move_footprint_field` size arguments, board texts through `update_board_text`
  -- before it searches positions, so each field is placed at the size it will print at. Board
  texts are obstacles for field placement and are never moved; any still conflicting is listed in
  `board_texts` with `action_needed`. A resized field with no free position falls back like any
  conflict (to Fab at its library size, since the floor binds silk only). It returns
  `counts_before`, `counts_after_estimated` (both with `text_below_floor`), `moves`, `operations`
  ready for `apply_pcb_workspace_patch`, `board_texts` and `unresolved`. Apply the returned
  `operations` unchanged, then read the apply's DRC delta; the "after" counts are an estimate
  until then.

## Stackup and layer count

Both project-setup tools act on the active board under operating rule 1, and both are dry-run first.

- `migrate_pcb_to_default_four_layer` only changes a two-layer `F.Cu`/`B.Cu` board. A board that
  already has four copper layers returns `changed: false, reason: "already_four_layer"` and is never
  rewritten, even when it has no `setup.stackup`. In that case the reply's `stackup_declared` is
  `false`.
- `apply_pcb_fabrication_profile` never changes the copper layer count. The copper rows of the
  profile's `stackup.layers` must name the board's enabled copper layers in stack order. If the
  board has no stackup, the tool seeds one from `stackup.layers` and the reply says
  `stackup_seeded: true`. Seeding writes rows for the paste layers the board enables, and it
  refuses a profile that lists a silkscreen or soldermask layer the board does not enable.
- `export_pcb_fabrication_profile` and `plan_pcb_power_distribution` (which reads copper
  thickness) both need a declared stackup. On a four-layer board without one, apply the profile
  first.
- The profile is the version-1 `pcb-fabrication-profile.json`; its whole shape is the
  `FabricationProfileV1` definition in `get_tool_input_schema("apply_pcb_fabrication_profile")`.
  The header is `format: "pcb-fabrication-profile"`, `format_version: 1`, `schema_id:
  "urn:kicad-auto:pcb-fabrication-profile:v1"`. `order_form` needs `layer_count` (= the
  copper rows), `finished_thickness_mm` (= `stackup.nominal_thickness_mm`), `surface_finish` and
  `impedance_control.enabled`. `kicad_project_settings.drc_manufacturing_floor` needs all ten
  floors. Optional `kicad_project_settings.via_tiers` `{standard: {diameter_mm, drill_mm}, fine:
  {...} | null}` declares the vias routing may drop. The standard via must meet every floor and
  becomes the Default netclass via. The fine via is smaller (diameter below, drill not above),
  meets the diameter and drill floors, and may sit under the annular floor. Apply records both in the
  project (`kicad_auto.via_tiers`) and adds them to the via presets. Only the placement gate gives
  the fine via to nets (`assign_fine_vias`); a profile without `via_tiers` keeps today's netclass
  vias and has no fine tier. Other keys (manufacturer, `stackup.code`, `source_url`, layer `role`, quantities) are
  kept for the order tools and ignored by the import. Start from the export's `profile_patch`,
  which already carries the header; replace its material placeholder (the import refuses it) and
  save the result in the project as `pcb-fabrication-profile.json`.

## Power distribution

`plan_pcb_power_distribution(rails: [PowerRailBudget])` sizes track-carried rails. Each rail:
`net_name`, `continuous_current_a`, `worst_case_length_mm`, `max_voltage_drop_mv`,
`current_basis` (`validated_load` | `source_limit` | `estimated` | `user_confirmed`; `estimated`
is a load the agent derived, e.g. the sum of sink datasheet maxima or a driver's current limit
from its sense resistor, with the derivation in `evidence_refs`), `evidence_refs`
(non-empty strings), optional `temperature_rise_c` and `layers` (default: the outer layers;
list an inner layer only when the rail is routed there). Copper thickness comes from the board's
`setup.stackup`; a board without one (a stripped or hand-drawn 2-layer board) takes
`copper_thickness_mm={layer: mm}` for every copper layer instead (1 oz = 0.035 mm), and passing it
for a board that has a stackup is refused. `width_overrides_mm={net: width}` is the
documented way to add design margin: each override must be ≥ the calculated width (a smaller one is
refused) and the excess is recorded as `design_margin`. It returns a `plan` summary.

`apply_pcb_power_distribution_rules(board_path, plan_id=plan.plan_id, dry_run=false)` writes the
rail netclasses. Never hand-edit or re-send the distribution. It checks board and project freshness
itself; a changed board or project returns `plan_stale` naming what `changed`, and the fix is a new
plan.

## Netclass rules

Inside a workspace, edit netclasses with the `apply_pcb_workspace_patch` op
`set_netclass_fields {netclass, fields, create?, copy_from?, patterns?}`. A power rail's track
width stays with the power distribution plan (`width_overrides_mm`), which keeps it bound
to its budget. Like every patch it is a dry run until `dry_run=false`. It writes only the
candidate's `.kicad_pro`. It never writes the active project or `entry.kicad_pro`, and refuses
(`not_a_candidate_project`) a candidate project that resolves outside the workspace. `fields` are mm
under KiCad's own names, the ones `read_pcb_design_rules` returns: `track_width`, `clearance`,
`via_diameter`, `via_drill`, `diff_pair_width`, `diff_pair_gap`, `diff_pair_via_gap`. Unstated
fields keep their values. Several ops in one patch chain in order, e.g. the CSI pairs to
`track_width`/`diff_pair_width` 0.2258, `diff_pair_gap` 0.2032 and via 0.6/0.3, plus `Default`
and `CS_0` via 0.6/0.3, all in one call. `create=true` adds a class copied from `copy_from`
(default `Default`) with `priority` 0; without it the class must already exist
(`netclass_not_found`), and with it the class must not (`netclass_exists`). `patterns` adds
`netclass_patterns` entries. A pattern another class holds moves to this one (`reassigned_from`),
and a pattern matching no candidate net warns `pattern_matches_no_net`. Net names keep their
leading `/`.

Every value the patch sets is checked against its Board Setup floor in
`board.design_settings.rules`:

- `track_width` and `diff_pair_width` against `min_track_width`;
- `clearance`, `diff_pair_gap` and `diff_pair_via_gap` against `min_clearance`;
- `via_diameter` against `min_via_diameter`;
- `via_drill` against `min_through_hole_diameter`;
- the class's resulting `(via_diameter − via_drill)/2` against `min_via_annular_width`.

The check runs on each class's final values, so a via pair may be completed by a later op in the
same patch. Any value below its floor refuses the whole patch with `netclass_below_fab_floor`,
dry run or not; `received` lists every violation. A floor the project does not state as a positive
value is `netclass_floor_unknown`. Floors change only in the active project's Board Setup (the
fabrication profile), followed by a workspace rebase (`rebase_active_changes`). Values the patch did not set are never refused:
`candidate_rules.kicad_pro.below_floor` lists every value still under a floor in any class, for
example an untouched `POWER` via of 0.762/0.5 (annular 0.131 < 0.15). New sizes are added to
the selectable presets (`presets_added`).

`macro_receipts` carries each op's per-field `before`/`after`. `candidate_rules` carries the
`design_rules_sha256` before/after and `invalidates_stored_route_plans`, and
`project_rules_changed` says whether the project changes (would change, on a preview). A write records `rules-NNNN.json` and a `candidate_rule_changes`
manifest entry (`change_id`, the board `patch_id` when the patch also carried board ops,
netclasses, file hashes, receipt hash); `add_local_clearance_rule` writes are recorded the same
way. A rules patch gets the workspace freshness checks even without a board op. A candidate-side
rules change does not make the workspace stale. Route plans bind the rules they were solved under,
so a replay planned before the change is refused at apply and must be planned again. The next
DRC-running apply does not take its DRC delta from a state recorded under the old rules. It is a
rule decision: changing a high-risk netclass needs confirmation (SKILL rule 7). It reaches the
active project only through `publish_pcb_candidate_to_active(include_project_rules=true)`, where
`project_rules_diff` lists each changed `net_settings.classes[<name>].<field>`. Microvia fields,
`priority` and colours are not settable here.

## Routing

Copper semantics live in `../../pcb-routing/references/tool-semantics.md`: routing parameters, the
global planner, negotiated detailed routing, locked copper and escape stubs, plane fan-out, failure
taxonomy and blocker attribution, partial commit, routing-feedback displacement repair, style
profiles, route quality, differential pairs, and zones. Read that file before interpreting any routing output; do
not reconstruct it from here.

What stays this skill's concern is the boundary around that stage:

- Zone creation and fill go through this skill's mutation and verification contract like any
  other copper mutation.
- A routed candidate is verified by this skill's round-trip, DRC, connectivity and active-hash
  audit. A routing stage reporting success is not that evidence.

## Current unsupported boundary

- Curves use deterministic bounded polygonization; analytic exact curved placement and 3D mechanical
  accessibility remain unsupported.
- Joint displacement is bounded and exact-scope. Unbounded global displacement remains an explicit
  placement retry, never an implicit routing fallback.

The routing-side boundary — special-net synthesis, field-solver proof, post-fill estimates, the
registered-factor rule, and whole-board style scope — is listed in
`../../pcb-routing/references/tool-semantics.md`.
- There is no routing strategy search (the GA/TPE search was removed); style is stated through a
  `style_profile.v1`.
- Route quality is deterministic track/via geometry. It is not field solving, impedance proof,
  thermal analysis, an aesthetic judgement, or a DRC verdict.

Third-party autorouter candidate providers are intentionally outside the project architecture; do
not integrate or fall back to Freerouting, KiCadRoutingTools, or similar runtimes.

If native pcbnew discovery fails, `zone_fill` is also unsupported. If a requested task crosses this
boundary, return `unsupported` and retain the candidate; do not invent a raw-file mutation fallback.
