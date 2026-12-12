# PCB Generation Tool Semantics

This document holds only what spans more than one tool: how their outputs chain, what a field
means in domain terms, which sequences are legal, and where the capability boundary is. It does not
list tools or restate their parameters: the MCP server publishes each tool's description and
complete input schema (a loaded tool definition is the full schema; `get_tool_input_schema` is only
for a tool the profile or workflow phase hides). Every failure is one error envelope (`success:
false`, `error_code`, `message`, `reason`, and a structured `recovery_action`).

## Discovery order

Read the tool's own published input schema rather than probing payload variants; the two generic
patch tools publish a discriminated union for every allowed `op`, and that union is the authority
for fields such as `move_footprint.target.kicad_uuid` and `move_footprint.arguments.position`.

Every board mutation that solves something is a **plan/apply pair**: the `plan_*` tool owns every
planning argument and returns a stored plan `plan` (`plan_id` of the form `plan:<kind>:<digest>`,
`kind`, `status`, `applicable_when_planned`, `complete`, `open_count`, `freshness`), and the
matching apply (`route_*`, `repair_*`, `refine_pcb_workspace_pad_distance`,
`stitch_pcb_workspace_vias`, `fanout_pcb_workspace_plane_vias`, `layout_pcb_workspace`,
`apply_pcb_power_distribution_rules`) takes only that `plan_id` plus apply-time arguments,
revalidates the bindings and replays it. Solve the planner against the workspace candidate so the
plan binds the workspace's own constraints. Plan first, inspect the result, then apply.
`pcb_generation_capabilities` lists the pairs under `plan_apply.pairs`. A plan survives other
applies while its neighbourhood holds (`routing-tool-semantics.md` "Plan
freshness"); a plan refused as stale is re-planned.

## Capability and graph

Normal MCP responses expose a short `snapshot_ref` for file-snapshot chaining; the graph-slice tool
takes it as `expected_board_ref` (a full `sha256:<hex>` digest is accepted too). Workspace artifact
refs retain `artifact_id`, `schema_version`, `sha256` and a workspace-relative path for the
scoped-read tool. Compact/summary artifact reads require an explicit non-root JSON Pointer and a
bounded `max_items`; `full` is only for explicit local debugging or artifact reconstruction. When
one object under a pointer is still too large, project its fields (`fields`, `drop_fields`,
`projection="field_names"`) instead of reading the file off disk.

Never guess a JSON Pointer. Call `list_pcb_generation_artifacts` once for artifact ids, hashes and
the pointer index (`include_json_pointers=false` when only ids and hashes are needed), or probe one
artifact with `read_pcb_generation_artifact(json_pointer="/", projection="field_names")` and descend
one level at a time. A refused root read is about leaf content: add the projection rather than
switching to `full`. A read of a nonexistent pointer returns `suggested_json_pointers`.

`read_pcb_generation_graph_slice` defaults to `projection="object_ref"`. Use
`footprint_pose_compact` for poses, `pad_pose_compact` for pad alias/net/position/layers, and
`placement_envelope_compact` for exact occupancy geometry. Set `include_pads`, `include_envelopes` or
`include_geometry` only for a named evidence gap no projection covers; `projection="full",
include_geometry=true` emits every pad polygon twice. Raw DRC, patch operations, nested
pads/envelopes, full graphs and complete semantic review JSON are debugging reads, not workflow
defaults. Workspace freshness comes from `inspect_pcb_generation_workspace`, not from walking
`workspace.json`.

The workspace `generation_input` artifact uses `pcb_generation_input.v2`. Its placement projection
contains `board_boundary`, `required_components`, `component_blocks` (including local
pad/SMD/hole geometry and dimensions), `source_rotation_operations`, `netlist`, `pad_bridging`,
`pad_distance_priority`, `safe_center_range_hints`, `allowed_rotation_codes`, the resolved inline
`placement_constraints`, `previous_context`, and `solver_parameters`.

`netlist[].nodes` holds one node per merged terminal: same-net pads on one footprint that share a
copper layer are one terminal joined by on-footprint copper. The collapsed duplicates stay visible
in `netlist[].bridged_nodes` and carry `bridge_role="bridged_duplicate"` in
`component_blocks[].pads`; they are not unconnected pads, and the router still owes the bridge
listed in `pad_bridging.owed_bridge_connections`. `pad_distance_priority` projects the longest
required pad-to-pad connections first. The merge, ranking and shortening pass belong to
`placement.md`.
The packet is hash-bound to the graph and placement constraints; the layout plan records the exact
`generation_input_artifact_ref` used. Safe-center ranges are hints only when the outline is absent
or non-rectangular.

## Workspace and mutation

All PCB mutation tools accept `response_profile=compact|summary|full` and `artifact_backed=true`;
`compact` is the default. Placement plan/apply returns one `placement_receipt.v2` (counts, timing,
gate, warnings); the compact envelope keeps the hash-binding fields `plan_id`, `candidate_id`,
`base_board_sha256`, `constraints_sha256`, `constraints_source`, resolved clearance provenance and
operation status. Candidate, constraints, acceptance, operations, graph, patch and raw DRC stay
artifact-backed.

### Mutation receipts

The receipt checks are SKILL operating rule 5. `validation.checks` lists what the operation's policy
judged on the staged board (routing: `drc` and `connectivity`, both required; edits: `drc`
advisory, run when `run_drc=true`); read the DRC delta at `/detail/drc_delta` from `detail_artifact` with `read_pcb_generation_artifact`.

In `drc_phase="intermediate"` (a filled zone predates the new copper) only the zone-citing
clearance/unconnected findings are deferred; every other finding still gates. Refill once, then
judge DRC in `drc_phase="final"`, where nothing is deferred. A zone cited against itself in
`unconnected_items` is a pour split into islands of its net and counts as an open
(`drc_delta.zone_fragment_unconnected_count`, `drc_delta.zone_fragments`; `routing-tool-semantics.md`
"Zone-fragment opens").

A `patch-NNNN.json` records what one apply wrote, bound to that workspace's base board hash; it is
an audit receipt, not an apply input. Records are never replayed into another workspace: an older
record whose targets no longer match the current operation schema (a footprint `target.object_id`
beside `kicad_uuid`) is refused as an extra input, and planner copper bypasses its `plan_id`
bindings. To carry work into a new workspace, plan it again against that candidate.

### DRC schedule

DRC runs at checkpoints, not after every mutation. Placement rounds (`apply_pcb_placement_patch`)
default `run_drc=False`. Zone creation/refill, board-outline changes and the generic workspace patch
default DRC on; routing, stitching, fan-out and manual-copper applies always run it as a required
check. Read `/detail/drc_delta` from their `detail_artifact` instead of calling `read_pcb_drc_report`
again. The flow ends in one full DRC verify on the routed, filled candidate; never skip it because
the routine mutations skipped DRC. DRC only runs on a real apply. Never shell out to `kicad-cli` or
parse a `.rpt` file yourself.

Every DRC first proves the `.kicad_dru` custom rules load (`checks.drc.custom_rules`, `status`
`loaded` or `none`), because kicad-cli silently drops every rule of a file it cannot load. A
rejected file fails the call closed with `drc_custom_rules_not_loaded` (KiCad's message, `line`,
`column`), and `drc_custom_rules_unverified` when the proof cannot run (KiCad IPC unavailable). Fix the
`.kicad_dru` and rerun.

### Workspace entry

`plan_pcb_update_from_schematic` stages KiCad's native import against a passing review and fresh
semantic handoff. Its immutable plan binds the hierarchy, library closure and exact proposed board
and project. `apply_pcb_update_from_schematic(plan_id)` checks freshness and journals the board,
project and receipt together. `create_pcb_generation_workspace_from_schematic_update` binds that
receipt and uses the same semantic placement compiler as manual entry; `preboard=true` opens the
relative-placement path before a board outline exists.

`create_pcb_generation_workspace_from_manual_update` exports the current schematic netlist, checks
exact reference + pin/pad + net correspondence, binds both file hashes and the semantic handoff,
and refuses to create a workspace on mismatch. A handoff that is not `pcb_ready` is refused
(`pcb_readiness`) unless its only blockers and unresolved items are PCB facts the board now
carries: `pcb.mechanical.board_outline` (a closed Edge.Cuts outline) and
`pcb.stackup.differential_pair_geometry` (stackup core/prepreg layers with thickness and
epsilon_r, plus a diff-pair preset with width and gap in the `.kicad_pro`). Entry then lists each
item and its evidence in `input_closure.resolved_by_board`; nothing else is lifted. A published
partial handoff opens only its declared covered scopes and preserves degraded and blocked scopes.
The pre-board entry is `placement-entry.md`.

The `sch_review_path` entry check runs before any other work: `gate_result.status="pass"`,
`gate_result.sch2pcb_allowed=true`, `required_check_coverage=1.0`, and a review that still holds for
the current schematic. Same bytes hold trivially. Otherwise the review's `schematic_projection.json`
is diffed against the current schematic: a circuit change (connectivity, net names,
a semantic worker field) returns `sch_review_gate` with a `diff`; a presentation-only change is admitted once
the deterministic ERC, static and presentation checks pass again. Added parts that join no net
(pinless `Mechanical:MountingHole`) are admitted the same way and named in
`sch_review_equivalence.mechanical_additions`; a hole with a pad pin (`MountingHole_Pad`) is a
circuit change. A missing review returns `sch_review_required`; a failing, incomplete or
electrically different one returns `sch_review_gate`; neither creates a workspace.
`input_closure.json` records the basis as `sch_review_equivalence.basis` (`exact`,
`field_projection`, `mechanical_additions` or `mechanical_revisions`). For revisions to existing
pinless parts, pass the rebound handoff with its current footprint contracts. Netclasses belong
to project rules. The semantic handoff stays fresh across the same
addition (`freshness_basis="semantic_core_plus_mechanical_additions"`) when the core is bound to the
final schematic and the added symbols are the only change; with other presentation edits the
objects are bound from the current snapshot (`freshness_basis="field_projection"`). The
accepted review is bound into `input_closure`, so replacing it later makes the workspace stale for
`inspect_pcb_generation_workspace` and any further apply.

For BOM or position-file changes, rebase the workspace, review the synchronized candidate, then publish.

### Lifecycle

Workspace lifecycle uses `inspect_pcb_generation_workspace`, `resume_pcb_generation_workspace`,
`checkpoint_pcb_generation_workspace` (also a dry run unless `dry_run=false`),
`publish_pcb_generation_bundle`, and the separately confirmed `publish_pcb_candidate_to_active`.

Workspace creation copies the sibling `.kicad_pro` and `.kicad_dru` next to the candidate, because
KiCad resolves netclasses, clearances and custom rules from files beside the board, and writes the
project's `fp-lib-table` / `sym-lib-table` with `${KIPRJMOD}` (and bare relative URIs) pinned to
the active project directory (`manifest.library_tables`); a `refill_zones` DRC copy carries them
too. `manifest.design_rules` records `source` (`project` or `kicad_defaults`), the bound source
hashes, and, when the active board has no `.kicad_pro`, an explicit limitation that DRC is only
checking KiCad defaults.

Freshness compares content, not bytes. A bound rule file whose parsed content (ignoring
`meta.filename`) still equals the workspace's `entry.kicad_pro` baseline stays fresh; a changed one
stales the workspace for inspect and any further apply. A rule sidecar that appears beside the
active board after binding (typically a new `.kicad_dru`) is reported as `.kicad_dru:added` and is
stale. Freshness binds the active project, not the candidate's copy, so the sanctioned candidate
rule writes (`set_netclass_fields`, `add_local_clearance_rule`) never make the workspace stale.
A `rebase_active_changes=true` merge keeps the candidate's own footprint poses (footprint text
merges field by field), resets the DRC baseline to `pending`, and records `rebase-NNNN.json` under
`candidate_rule_changes`.

Custom rule values need explicit units (`0.2mm`, `8mil`); KiCad 10 silently ignores a bare `0.2`.
The compact workspace-entry receipt exposes `candidate_project.path` when a `.kicad_pro` was copied.
For manual editing of project settings such as Board Setup predefined sizes, open that project file
with KiCad Project Manager, then the paired candidate board; opening the `.kicad_pcb` directly can
leave the editor outside project context ("Project is missing or read-only.").
Preset lists use KiCad's mandatory leading zero sentinel: `0.0` for tracks, zero diameter/drill for
vias, and zero width/gap/via-gap for differential pairs. Keep the ordinary netclass sizes and each
profile-backed MIPI dimension after that sentinel; a positive-only array can be normalized by KiCad to
the sentinel alone and appear blank in Board Setup.

**Active publication.** Both publication tools read a published `pcb_review.v1` manifest. Release
is granted only by `gate_result.status="pass"` plus `gate_result.release_allowed=true`, with the
reviewed board in `gate_result.input_hashes.board` equal to the candidate hash, and with
`gate_result.dependencies` (a manifest without it is rejected) equal to the candidate's recomputed
fingerprint: the board, the design rules (canonical digest of the `.kicad_pro` `net_settings` and
`board.design_settings` plus the `.kicad_dru` file hash), the semantic handoff, its `signal_paths`,
the stackup and the review policy digest. Rule writes such as `add_local_clearance_rule`
(`.kicad_dru`) and `apply_pcb_power_distribution_rules` (`.kicad_pro`) leave the board hash
unchanged but still stale the review. KiCad rewriting `meta` when it opens the project does not.

The compact receipt summarizes rule changes and conflicts. In the publication artifact or full
response, `project_rules_diff` carries every `.kicad_pro` JSON path the candidate changed since the entry
copy, with no key list; `.kicad_dru` is one whole-file value. Lists compare as whole values, except
`net_settings.classes` (keyed by `name`, merged field by field), `net_settings.netclass_patterns`
and the `board.design_settings` size presets (sets), so additions on both sides do not collide.
Paths only the active side changed are kept. When the active board already equals the candidate
(for example after a publication whose rules merge dropped settings), the same call with
`include_project_rules=true` is still accepted under the same review and confirmation checks: it
skips the board copy (`board_already_published: true`) and merges only the rules, keeping backup,
post-publish DRC, rollback and audit. Republishing a candidate whose native re-save changed its
hash is recognised the same way. Generation bundles include the candidate `.kicad_pro` and
`.kicad_dru`.

`apply_pcb_fabrication_profile` also refuses with `kicad_project_open` while KiCad holds a lock
(`~<file>.lck`). Each publication records the rule paths it wrote, before and after, in
`<project>/.kicad-auto/pcb-publications.json`. Workspace creation compares the active `.kicad_pro`
with that ledger (`published_project_rules`): a path back at a pre-publication value is a
stale-save revert and is restored into the candidate, so the next reviewed publication writes it
back; a path changed to anything else is the user's edit and is only reported under `changed`.
Workspace creation also records the last ledger entry as the manifest's `predecessor` (`null`
before any publication): its `generation_id`, `workspace`, `candidate_sha256`, the generation
`bundle` that published the same candidate (`null` if none), and `active_board_unchanged`, false
when the active board was edited or re-saved since.

### Low-level operations

The `apply_pcb_workspace_patch` union is the authority for allowed ops and their fields. Semantics
the schema does not carry:

- `add_keepout_area` writes a KiCad rule area. Routers and plane fan-out treat it as an obstacle,
  the placement gate reports footprints inside a `footprints` area as `keepout_collisions`, and
  KiCad DRC reports copper inside it as `items_not_allowed`. Use it for mechanical keep-free regions
  a footprint cannot carry (a mezzanine overhang, copper under a module); remove it with
  `remove_zone` and its UUID.
- `assign_fine_vias`: writes gate-required and explicitly user-elected nets to the candidate rule.
  `confirm_pcb_fine_via_use` returns the patch operation. Power, clearance and netclass rule
  writers settle the assignment in their own transaction. After a footprint move, swap or new
  confirmation, follow the via planner's `fine_via_assignment_unverified` recovery.
- Zone fill requires KiCad IPC with explicit-zone refill support; it is never simulated by writing
  `filled_polygon` expressions.

## Project record maintenance

Cleanup always preserves sources, confirmations, waivers, profiles, design-data, the active
generation closure, and the latest published schematic review bound to that active generation;
`include_published_history=true` still cannot delete protected closure data. Use
`reset_kicad_auto_history` when the active pointer itself is stale or should not influence a new
workflow. It fails closed if the active handoff has no retainable semantic artifacts or an artifact
hash does not match.

## Placement

Placement inputs include clearance, grid, deterministic seed, bounded iteration counts,
authoritative board-outline source, and optional `edge_anchor`, source-backed
`antenna_edge_anchor`, `functional_block`, `proximity`, or UUID/evidence-backed
`relative_placement` constraints. Omit inline constraints when the workspace already binds
`placement-constraints.json`, or pass `constraints_artifact_ref` from the artifact API. An explicit
`anneal_iterations=0` disables refinement and is reported distinctly from the production default.
Inspect the placement receipt first; read legalization/conflict results, per-net objective
contributions, per-constraint errors, acceptance, or limitation details only by scoped JSON Pointer
when a concrete decision requires them.

Automatic placement (`layout_pcb_workspace`) and the shortening pass keep movable bodies out of the
blocking routing corridors the placement gate reserves: differential pairs named by the workspace
semantic handoff (`pcb_guidance.special_net_classification`) or last declared to the gate
(`declared_pairs`, kept in the workspace's `declared-pairs.json`). Warning corridors (fine-pitch
escape regions, power trunks) are a soft cost there, not a reject. See `placement.md` and
`docs/pcb-placement-fanout.md`.

## Footprint locks, fields and silkscreen

Op fields are in the patch union; these are the usage rules:

- `set_footprint_locked`: placement refinement freezes locked footprints; lock mating connectors
  once their pose is fixed.
- `set_footprint_attributes` flags must match the schematic symbol
  (`set_schematic_symbol_attributes`); `$pcb-review` checks that against the workspace's bound
  schematic (`pcb.schematic.parity`, `footprint_symbol_mismatch` blocks release).
- `set_footprint_side` is for a part whose side is a mechanical fact, such as a stacking connector
  under the board; lock it afterwards. `placement.md` places front-side parts only and treats
  the locked back-side footprint as a fixed obstacle on its own side (front-side parts may sit above
  it; only its drilled pads reach the front).
- `update_board_text` / `remove_board_text` need the exact UUID, which `plan_pcb_silkscreen_cleanup`
  reports in `board_texts`.
- `plan_pcb_silkscreen_labels` is read-only. It avoids existing silk but may cross it
  (`crosses_silk`); it never covers a pad or another part's body. Place `unresolved` labels by hand
  with `add_board_text`, or report them.
- `plan_pcb_silkscreen_cleanup` is read-only. Summary returns `operations` and `board_texts`
  whole and previews eight `moves` / `unresolved` rows. Apply the operations unchanged with
  `apply_pcb_workspace_patch`, then read the apply's DRC delta: its "after" counts are an estimate
  until then.

## Stackup and layer count

Both project-setup tools act on the active board under operating rule 1, dry-run first.
`export_pcb_fabrication_profile` and `plan_pcb_power_distribution` (which reads copper thickness)
both need a declared stackup; on a four-layer board without one (`stackup_declared: false`), apply
the fabrication profile first. Seeding refuses a profile that lists a silkscreen or soldermask layer
the board does not enable. Build the profile from the export's `profile_patch`, replace its
material placeholder (the import refuses it), and save it in the project as
`pcb-fabrication-profile.json`; its whole shape is `FabricationProfileV1` in the
`apply_pcb_fabrication_profile` input schema.

## Power distribution

`plan_pcb_power_distribution` sizes track-carried rails from explicit `PowerRailBudget` entries
(schema). List an inner layer in `layers` only when the rail is routed there. On a board without a
stackup pass `copper_thickness_mm` for every copper layer (1 oz = 0.035 mm); passing it for a board
that has a stackup is refused. `width_overrides_mm` is the only way to add design margin.
`apply_pcb_power_distribution_rules(plan_id=plan.plan_id, dry_run=false)` writes the rail
netclasses; never hand-edit or re-send the distribution. The calculated width only raises an
existing `PWR_*` width; to set one below it, override that rail
(`netclass_track_widths[].source` says which applied). A changed board or project returns
`plan_stale` naming what `changed`; the fix is a new plan.

For electrical sizing and signoff, `source_limit` is the rated output of the regulator driving
that rail. Never sum downstream regulator ratings into an upstream rail. For a connector-fed rail with no
documented load, ask for the load or take the sum of the sinks' datasheet maxima, and mark the basis
`estimated`. Look for sink datasheets in the project's `sources/`, `.kicad-auto/sources/` and
`.kicad-auto/sources/private/registry.json` before choosing a basis; if none exists, fetch it with
the `datasheets` skill. If a datasheet gives only total power, bound each rail by P_total / V_min of
that rail. A regulator's `source_limit` sizes only the trunk of a rail whose load is unknown, never
every branch. A plane-carried rail needs track width only for its fan-out stubs. Oversizing a rail
costs routability.

## Netclass rules

Inside a workspace, edit netclasses with the `apply_pcb_workspace_patch` op `set_netclass_fields`
(fields and floors: the op schema). Change a budgeted rail width through its power distribution
plan (`width_overrides_mm`). The netclass patch refuses a candidate project that resolves outside
the workspace (`not_a_candidate_project`). Several ops in one patch chain in order.
Without `create=true` the class must already exist (`netclass_not_found`); with it the class must
not (`netclass_exists`) and gets `priority` 0. A pattern matching no candidate net warns
`pattern_matches_no_net`. Net names keep their leading `/`.

The floor check runs on each class's final values, so a via pair may be completed by a later op in
the same patch; any value below its floor refuses the whole patch, dry run or not. A floor the
project does not state as a positive value is `netclass_floor_unknown`. Floors change only in the
active project's Board Setup (the fabrication profile), followed by a workspace rebase
(`rebase_active_changes`). Values the patch did not set are never refused:
`candidate_rules.kicad_pro.below_floor` lists every value still under a floor in any class. New
sizes are added to the selectable presets (`presets_added`).

A write records `rules-NNNN.json` and a `candidate_rule_changes` manifest entry (`change_id`, the
board `patch_id` when the patch also carried board ops, netclasses, file hashes, receipt hash);
`add_local_clearance_rule` writes are recorded the same way, each receipt with its `scope`. A rules patch gets the workspace
freshness checks even without a board op. Route plans bind the rules they were solved under, so a
replay planned before the change is refused at apply and must be planned again, and the next
DRC-running apply does not take its DRC delta from a state recorded under the old rules. Changing a
high-risk netclass needs confirmation (SKILL rule 7). Microvia fields, `priority` and colours are
not settable here.

## Routing

Copper semantics live in `routing-tool-semantics.md`; read its section for the routing output
you are interpreting. The concern here is the boundary around that stage: zone
creation and fill go through this skill's mutation and verification contract, and a routed
candidate is verified by this skill's round-trip, DRC, connectivity and active-hash audit. A
routing stage reporting success is not that evidence.

## Current unsupported boundary

- Curves use deterministic bounded polygonization; analytic exact curved placement and 3D mechanical
  accessibility remain unsupported.
- Joint displacement is bounded and exact-scope. Unbounded global displacement remains an explicit
  placement retry, never an implicit routing fallback.
- There is no routing strategy search; style is stated through a `style_profile.v1`. The other
  routing-side boundaries are in `routing-tool-semantics.md`.
- Route quality is deterministic track/via geometry. It is not field solving, impedance proof,
  thermal analysis, an aesthetic judgement, or a DRC verdict.
- If the native zone-fill provider is unavailable, `zone_fill` is also unsupported.

If a requested task crosses this boundary, return `unsupported` and retain the candidate; do not
invent a raw-file mutation fallback.

KiCad 11 footprint transforms are read in their native coordinate frame. Footprint transforms
with non-unit scale or unrecognized components are refused until their geometry can be evaluated
correctly. Legacy boards are normalized by KiCad on an isolated copy before board mutations.
