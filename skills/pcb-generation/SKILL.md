---
name: pcb-generation
description: Orchestrate isolated KiCad PCB candidate generation for the kicad-auto project — workspace entry from a reviewed schematic or existing .kicad_pcb, input closure and capability discovery, hash-bound mutation transactions, round-trip/DRC/connectivity verification, checkpointing and publication. Delegates placement to pcb-displacement, copper to pcb-routing, and release judgement to pcb-review. Use when an agent needs to create, resume, verify, checkpoint or publish a PCB generation workspace candidate, or to sequence the placement, routing and review stages over one.
---

# PCB Generation

## Purpose

Generate a reviewable PCB candidate inside an isolated workspace. Keep the active `.kicad_pcb`
unchanged (operating rule 1 names the one gated exception). Treat every mutation as a hash-bound
transaction and hand the result to `pcb-review`; generation never grants release by itself.

**This skill is the orchestrator, not the whole pipeline.** It owns workspace entry, input closure,
capability discovery, the mutation/verification contract, checkpointing and publication. Three
stages are separate skills and are invoked, never reimplemented here:

| Stage | Skill | Owns |
|---|---|---|
| Placement | `$pcb-displacement` | where footprints sit and why: merged same-footprint pads, pad-to-pad distances ranked longest-first, agent-decided poses, and a legal shortening pass. Runs before any copper exists. |
| Copper | `$pcb-routing` | global corridors, negotiated/two-pad/multi-pad routing, plane fan-out, power rails, style profiles, blocked-connection diagnosis, rip-up, routing-feedback displacement repair, special nets and differential pairs, and zones. |
| Release judgement | `$pcb-review` | the read-only review bundle and the only gate that can grant release. |

The boundary between the first two is copper: `$pcb-displacement` refuses any footprint that
already has incident copper, and `$pcb-routing` owns every move that a routing failure drives,
because that move destroys and rebuilds copper in the same transaction.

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

## Required references

- `references/tool-semantics.md` before calling generation tools or interpreting their output. It
  carries cross-tool semantics only; discover tools and parameters from the MCP server's published
  schemas (`get_tool_input_schema` only for a tool the profile or phase hides).
- `references/placement-entry.md` only on the pre-board path, the `plan_pcb_initial_layout` path, or
  a `layout_pcb_workspace` plan/apply question.
- `references/concurrency.md` before delegating read-only work.
- You do not need to pre-read the stage skills to sequence them: steps 4 and 5 below list the scope
  and handoff fields each stage consumes. Invoke the stage skill when you enter that stage.
- `../../docs/contracts/pcb-generation/adapter-contract.md` before implementing or changing
  mutation, transaction, freshness, object binding or publication behavior, and the schemas under
  `../../docs/contracts/pcb-generation/schemas/` when creating or validating a generation artifact.

## Operating rules

1. Never mutate the active board, with one exception. Project-setup tools documented to target it
   (`apply_pcb_fabrication_profile`, `migrate_pcb_to_default_four_layer`) may run only on explicit user request, before creating the workspace,
   dry-run first and then applied with `expected_board_ref`. Freshness is by content: a KiCad
   re-save or a refill of the active board keeps a workspace fresh. A rule change (stackup, layer
   roles, rule floors, presets) or a presentation edit (non-copper graphics, title block, footprint
   text fields) is carried into a workspace with
   `resume_pcb_generation_workspace(rebase_active_changes=true)` after its preview; any other
   active change needs a new workspace. Never re-save the active board through pcbnew/KiCad
   scripting, even to fix formatting.
2. Call `pcb_generation_capabilities(response_profile="compact")` before planning. A missing
   capability is `unsupported`; do not fall back to arbitrary S-expression rewriting. Request `full`
   only for an explicit capability/debug gap.
3. Schematic-to-board synchronization is a manual KiCad step. For board-aware placement, routing or
   release work on a schematic-derived board, require a fresh semantic-analysis handoff and a
   passing `sch-review` before asking the user to update and save the PCB; invoke
   `$sch-semantic-analysis` first when the `.kicad_sch` has no fresh handoff. The only exception is
   pre-board relative placement (`references/placement-entry.md`); it never opens routing or release
   scope. Bind the board hash, semantic coverage, constraints, rules, correspondence and
   confirmations at entry. A handoff whose `pcb_placement.component_roles` scope is open (a part
   without a role record, or a record still waiting for the user) is not `pcb_ready`; a handoff
   without `component_roles.json` is refused outright. Re-run semantic analysis instead of placing
   connectors freely. Pass the handoff's `component_roles.json` to pcb-review as
   `--component-roles`. Manual-update entry lifts
   only `pcb.mechanical.board_outline` (closed Edge.Cuts) and
   `pcb.stackup.differential_pair_geometry` (stackup dielectrics plus a sized diff-pair preset)
   when the board itself carries them (`resolved_by_board`); every other blocker needs a new
   semantic analysis.
4. Use exact UUID-backed object IDs or the published aliases. Reject missing, ambiguous,
   fingerprint-only destructive, or locked targets.
5. **Dry run is the default; an apply must prove it applied.** Every workspace mutation tool
   defaults to `dry_run=true` and still returns `success: true`. A preview is
   `status: "previewed"`, `applied: false`, with projected `effects` and `detail.projected_counts`,
   and writes nothing. Every apply runs on a staged copy of the candidate and commits only what its
   policy accepted, consuming the exact inspected plan artifact; apply must not re-solve or rebuild
   operations from a compact receipt. On every intended apply:
   - pass `dry_run=false` explicitly;
   - before reading anything else, assert `applied is true` (`status: "committed"`) and that
     `effects.written.board` moved;
   - a refused apply is an error envelope (`validation_rejected` / `validation_unavailable` /
     `plan_not_applicable`) and wrote nothing; its `validation` and `failure_evidence` say why;
   - if `detail.drc_delta.drc_phase` is `intermediate`, zone findings are deferred
     (`detail.drc_delta.deferred_zone_violation_count`): refill before judging them.
   Every apply takes only the planner's `plan_id` (plus `dry_run`, the response profile, and `run_drc` where DRC only advises); it has no planning argument to
   re-solve with. If an apply refuses
   a plan as stale, re-plan rather than editing anything. A failed plan's artifact says `applicable: false` and carries no sha256;
applying it returns `plan_not_applicable`; re-plan.
6. After every apply, require save/reopen/parse, candidate board hash, and active-board before/after
   hash. In routed or board-aware scope, also require the applicable DRC and connectivity evidence;
   in pre-board placement they are deferred (`references/placement-entry.md`). Process success
   alone is not mutation success. DRC is checkpoint-scheduled, not run after every mutation; the
   schedule and the one final unfiltered DRC are in `references/tool-semantics.md`.
7. Do not relax clearance, change layer count, replace footprints, move hard-locked objects, approve
   waivers, or alter high-risk netclasses without an approved confirmation — including when a
   delegated stage reports that doing so would unblock it.
8. Do not place footprints or draw copper here. Placement is `$pcb-displacement`; every track, via
   and zone is `$pcb-routing`. This skill selects the scope, supplies the hard rules, and verifies
   and records what those stages produced.
9. Do not publish or replace the active board merely because a candidate is connected or DRC-clean.
   Independent `pcb-review` decides the gate; active-board publication must be explicit and audited:
   show the user the `publish_pcb_candidate_to_active` dry run, record their approval with
   `confirm_pcb_active_publication`, then publish with the returned `confirmation_id` (bound to
   that candidate, review, active board and `include_project_rules`; single use).
   `publish_pcb_candidate_to_active` always reports `project_rules_diff` (three-way merge
   against the workspace entry, every changed path); pass `include_project_rules=true` (after
   confirmation) when candidate rules such as local clearances, netclasses or presets must reach
   the active project. On `project_rules_conflict`, stop and report the conflicting paths. Do not
   overwrite either side. An already-published board accepts a rules-only re-publish.
   Close the project in KiCad before publishing (the tool refuses with `kicad_project_open`
   otherwise): an open KiCad writes its stale project back on the next save. When a new
   workspace reports `published_project_rules.restored`, earlier published rules had been
   reverted; review and publish the candidate with `include_project_rules=true` to put them back. A candidate
   rule change after the review (local clearance, netclass, power rules), a changed semantic
   handoff or `signal_paths`, or a review-policy upgrade fails `review_stale`; re-run `pcb-review`
   on the candidate, then publish with that review.
10. Delegation: delegate a read-only scope to a fresh-context sub-agent when it will digest more than
    one plan artifact or DRC transcript (repair-intent translation, guidance-to-constraint drafting);
    otherwise run it inline. If the host has no sub-agent launcher, run the scope serially without
    dropping any of it and record that in the workspace record. Never delegate a mutation,
    publication, freshness decision or confirmation. Launcher specifics and the worker return
    contract are in `references/concurrency.md`; delegation inside placement and routing follows
    those skills' own `references/concurrency.md`.

## Context Reset Between Workflow Steps

Authoritative state is `workspace.json`, the candidate board, and the workspace artifacts on disk,
not this conversation. Between workflow steps you may drop the accumulated history and re-derive
from the workspace; never compress it into a prose summary first. A remembered board hash, DRC
verdict, or connectivity result is not evidence — operating rule 6 requires the artifacts.

Carry across a reset only these fields, verbatim:

- the user's request and the requested scope;
- project root, `.kicad_pcb` path, run root, workspace ID and `workspace.json` path;
- the active-board hash and the candidate hash bound at workspace creation;
- `path` + `sha256` for the semantic handoff, `sch_review.v1`, patch artifacts, and any worker
  findings packet;
- open confirmation IDs;
- the outer repair-loop round already consumed, plus the no-improvement count.

Re-derive everything else: run `inspect_pcb_generation_workspace`, or
`resume_pcb_generation_workspace` after an interruption, and re-read
`pcb_generation_capabilities`. Read plan payloads, capacity maps and DRC transcripts back from their
artifacts by path and hash.

Do not reset mid-transaction, between an apply and its save/reopen/DRC/connectivity audit, or
inside the repair loop unless the consumed round and no-improvement count have been written through
`checkpoint_pcb_generation_workspace(dry_run=false)` first (its `checkpoint_id` input is recorded as
`snapshot_id`). Once a worker result is joined, keep its packet path and hash and drop the receipt
body.

### Workspace artifact read budget

After workspace creation the persisted artifacts and their hashes are authoritative. The normal path
retains only:

1. the workspace compact summary, with artifact refs for `pcb_graph.json`,
   `placement-constraints.json`, correspondence evidence and the workspace manifest;
2. one `placement_receipt` (or routing receipt) per plan/apply;
3. one footprint pose projection only when a target decision needs it;
4. the final checkpoint receipt.

Do not reread the full graph or semantic-review evidence, do not expand
`placement-constraints.json` into an MCP payload (use the bound artifact, or
`constraints_artifact_ref` on the planner), and never read an artifact off disk.
Use `list_pcb_generation_artifacts` once, then scoped `read_pcb_generation_artifact` /
`read_pcb_generation_graph_slice` reads; the pointer, projection and field-projection rules are in
`references/tool-semantics.md`. A changed input hash, stale workspace or missing artifact is a
reason to re-enter the workflow, not to repeat full reads. For a long layout keep the
`operation_id`, poll `get_pcb_generation_operation_status`, and use
`cancel_pcb_generation_operation` to stop it; a transport timeout alone does not stop the worker.

## Workflow

### 1. Resolve input closure

- Locate `.kicad_pcb`, optional `.kicad_pro`, schematic review bundle, semantic-analysis handoff,
  constraints, netclasses, footprint assignments, confirmations, and prior generation workspace.
- If a `.kicad_sch` exists but no topology-fresh semantic core is available, invoke
  `$sch-semantic-analysis`. Presentation-only schematic changes do not require regenerating,
  rebinding or re-binding the core: its projection shows the circuit unchanged and the entry binds
  the objects to the current snapshot itself (`freshness_basis="electrical_projection"`). A
  `final_object_binding_receipt.json` is still accepted when one exists. Preserve partial
  coverage.
- For a new schematic-derived board entering board-aware scope, verify the bound review says
  `sch2pcb_allowed=true`, then stop for the user to update and save the PCB in KiCad. There is no
  MCP conversion or sync tool. Pass that `sch_review.v1` as `sch_review_path` at entry.
- A failed review enters only through `confirm_sch_review_gate_override`, and only when the user
  explicitly accepts skipping the semantic design-intent review. It is eligible when every
  blocker comes from the `semantic.design_intent` preflight scope: a failed, partial or unknown
  worker result, or a decline recorded by `sch-review --stage decline-preflight`. ERC, static,
  library, grid, netlist and round-trip blockers, semantic findings with a verdict, incomplete
  coverage and open confirmations are refused; fix those, never override them. When the user
  says to skip the semantic review:
  1. In `$sch-review`: `python3 ../sch-review/scripts/sch_review.py --staging <path> --stage decline-preflight
     --scope-kind semantic_review --reason "<user's words, verbatim>"`, then `--stage publish`.
  2. `confirm_sch_review_gate_override(schematic_path, sch_review_path,
     expected_schematic_sha256, expected_sch_review_sha256, reason="<same verbatim words>")`
     writes `sch_review_gate_override.v3` under `.kicad-auto/confirmations/`.
  3. `create_pcb_generation_workspace_from_manual_update(..., sch_review_path=...,
     sch_review_gate_override_path=<override path>)`. The workspace binds the override hash.
  `$pcb-review` then reports the override as a residual risk, so the release summary must name
  the unreviewed semantic scope. Never present it as a passed schematic review.
- For an imported `.kicad_sch` plus manually updated `.kicad_pcb` with no generation history,
  board-aware scope requires the fresh semantic handoff and the correspondence evidence produced by
  `create_pcb_generation_workspace_from_manual_update`. Missing or duplicate reference, pin/pad,
  footprint or net correspondence blocks creation; a missing handoff is
  `semantic_analysis_required`, not a routable degraded entry.
- For resume, call `resume_pcb_generation_workspace`; it judges freshness by content (a
  presentation-only schematic edit or an active-board re-save stays fresh) and previews a rule or
  presentation edit on the active board as `rebase`. A changed candidate is always stale.
- **Board size is the user's decision, settled before placement.** Look for
  `pcb-board-outline.json` beside the project (`check_pcb_board_outline_intent` reads it). Without
  one, ask the user, and never pick a size yourself. Record the answer with
  `record_pcb_board_outline_intent`. Three cases:
  - The user gives the shape and size: record `mode="fixed"`, draw that outline in the workspace,
    then place against it.
  - The user gives a maximum width × height: record `mode="max_envelope"`. Place and route
    without an outline, then draw one (step 6).
  - The user is unsure: recommend a size and ask. Before placement, base the recommendation on
    the parts, connectors and enclosure. After a pre-board placement, use the `suggestion.size_mm`
    that `check_pcb_board_outline_intent` returns. Offer it as a fixed size or as a maximum,
    whichever the user prefers, and record the answer with
    `decided_by="user_confirmed_recommendation"`.
  A recorded decision closes the semantic `pcb.mechanical.board_outline` blocker at
  manual-update entry. Publication fails closed with `board_outline_intent_missing`,
  `outline_exceeds_max_envelope` or `outline_dimensions_mismatch`, and drawing an outline that
  breaks the decision is refused before anything is written.

### 2. Preflight and discover capability

- **Harness preflight.** If `pcb_generation_capabilities` is not a callable MCP tool in this
  session, stop and ask the user to attach the kicad-auto MCP server. Do not import the server
  in-process or call its functions from scripts. Schemas you cannot see are the gap to report.
- Call `pcb_generation_capabilities` and compare declared operations, layers, via types, layout
  legalization, routing mode, DRC and connectivity against the task. State unsupported features
  before mutation. Analytic exact curves, automatic meander synthesis, 3D mechanical access and
  field-solver proof are explicit boundaries.

### 3. Create the isolated workspace

- After a reviewed manual schematic-to-board update, call
  `create_pcb_generation_workspace_from_manual_update` with the schematic, semantic handoff,
  optional `final_object_binding_receipt_path`, saved active board and run root. Use
  `create_pcb_generation_workspace` only for a board-only entry where cross-file correspondence is
  intentionally unavailable. Use `create_pcb_generation_preboard_workspace` for the pre-board path.
- Use the creation/inspect compact summary and its artifact refs as the correspondence and graph
  receipt. Read a bounded graph slice only when a specific target or ambiguity needs verification.
- For manual KiCad work on the candidate, open the receipt's `candidate_project.path` in KiCad
  Project Manager, not the bare board (details: `references/tool-semantics.md`).
- Workspace creation also persists `pcb_generation_input.v2` as `generation_input`, the
  placement-facing packet `$pcb-displacement` consumes. Read it through the artifact tools. A
  missing outline is `board_boundary.status="missing"` and `power_tree_status="missing"` is a
  visible unknown, never confirmed power semantics. Field list: `references/tool-semantics.md`.
- Preserve `workspace.json`, candidate board, PCB graph, input hashes and patch artifacts. Verify
  candidate and active hashes match their initial manifest bindings.

### 4. Placement

Invoke `$pcb-displacement` with this workspace for every placement round. It returns the candidate
hash, the final distance report, `owed_bridge_connections`, the `validate_pcb_placement` gate, and
every connection still long with the reason it is intended.

- **Do not start copper until `$pcb-displacement` has returned `placement_ready` at the current
  hash**. `source_envelope` escape findings are `blocking: false` and do not prevent it; their pad
  aliases are listed in the handoff as routing escape work.
- Seeding from a prior candidate's poses is allowed as round 0, never as the result; the
  displacement workflow still runs.
- A bulk deterministic starting arrangement (`plan_pcb_initial_layout` / `layout_pcb_workspace`)
  is not a placement round: see `references/placement-entry.md`.
- Routing-feedback repair (`plan_pcb_local_displacement`, `plan_pcb_joint_displacement`,
  `plan_pcb_placement_repair_loop`) runs after copper exists and belongs to `$pcb-routing`.

### 5. Copper

Invoke `$pcb-routing` with this workspace. It returns the candidate hash, applied patch receipts,
connectivity evidence per selected pad group, the route-quality summary, and every open
`unrouted_connections` entry with its `failure_kind` and named blockers.

Open the scope before handing over:

- **Net classes.** Differential, length-matched, impedance-controlled, RF and sensitive-analog
  nets take the special path; a clock is special only when a sourced constraint exists.
  Track-carried rails with an applied power netclass route through the negotiated router in their
  own batch. Plane-carried nets (a net that owns a pour on a plane-role layer) close through the
  zone plus `plan_pcb_plane_fanout` → `fanout_pcb_workspace_plane_vias`, never through pad-to-pad
  trees. Handing a net to the
  wrong path is a scope error made here.
- **Power closure before copper.** Classify every rail through `power_tree.v1`; a net name or
  nominal voltage does not supply a current. For each track or mixed rail require continuous
  current, worst-case length, maximum drop, allowed temperature rise, current basis and evidence,
  then run `plan_pcb_power_distribution` and apply its `plan.plan_id`
  with `apply_pcb_power_distribution_rules` (`dry_run=false`); add margin only through the
  planner's `width_overrides_mm`, never by editing the distribution (`references/tool-semantics.md` "Power
  distribution"). The routers refuse a rail still on `Default` with `needs_power_budget`.
  `source_limit` = the rated output of the regulator driving that rail, for that rail only. Never
  sum downstream regulator ratings into an upstream rail. For a connector-fed rail with no
  documented load, ask for the load or take the sum of the sinks' datasheet maxima, and mark the
  basis `estimated`. Look for sink datasheets in the project's `sources/`, `.kicad-auto/sources/`
  and `.kicad-auto/sources/private/registry.json` before choosing a basis; if none exists, fetch it
  with the `datasheets` skill. If a datasheet gives only total power, bound each rail by
  P_total / V_min of that rail. A regulator's `source_limit` sizes only the trunk of a rail whose
  load is unknown, never every branch. A plane-carried rail needs track width only for its fan-out stubs. Oversizing a
  rail costs routability, so record the basis in the workspace.
- **Board Setup rules.** Board-edge clearance (`min_copper_edge_clearance`) and netclass clearance
  are resolved by the tools and can only be tightened by arguments; a style profile never carries
  them. A netclass clearance above a footprint's own pad gap produces DRC errors no layout move can
  clear (`footprint_intrinsic_pad_gaps` in the workspace DRC summary). Resolve it as a confirmed
  footprint-local clearance equal to the measured gap, applied in the workspace with the patch op
  `add_local_clearance_rule {footprint, clearance_mm, layers?}` (refused below the project minimum
  with `local_clearance_below_fab_floor`) — never by relaxing the whole netclass and never as routing
  debt. `read_pcb_design_rules` lists it under `local_clearance_rules`. A netclass below the
  board floors (e.g. an imported reference design's via under `min_via_annular_width`) or without
  the stackup's pair geometry is corrected before routing, after confirmation. Use the patch op
  `set_netclass_fields` (refused below any floor with `netclass_below_fab_floor`;
  `references/tool-semantics.md` "Netclass rules"), never a hand edit of the `.kicad_pro`.

**Copper order** (each line is one or more hash-bound plan→apply rounds with `dry_run=false`):

1. Plane zones on the plane-role inner layers, created right after placement (`zones_block=false`).
   The zone net is what tells a GND plane from a power plane.
2. Differential pairs, one special plan→apply at a time. Every apply changes the board hash and
   stales every other open plan, so plan and apply one pair before planning the next.
3. Decoupling and plane fan-out: `plan_pcb_plane_fanout` → `fanout_pcb_workspace_plane_vias` per
   `plane_connected` net,
   before ordinary signals take the space next to the pads. It places dogbone vias, gives each
   decoupling cap its own via on the side facing the partner-net via, and lets other same-net pads
   within `cluster_mm` share one. Pass `high_speed_keepout` (`nets`: pair nets, globs allowed) here
   and on every later routing plan. Treat
   `degraded` (long stub) and `unserved` pads (with `reason`) as findings to fix.
4. Track-carried power rails (`power_track`, netclass applied first). The default topology gives a
   single-source rail `source_rooted_tree` (trunk at rail width, logic/pull-up branches at signal
   width); read `topology_resolution`. Route small local nets around small parts (oscillator, LDO
   EN, level shifter) before a many-pad rail that passes them.
5. Signals in negotiated batches as large as the time ceiling allows (default `time_budget_ms`
   100000), each passing `high_speed_keepout` once MIPI/USB pairs exist. Pin-access
   reservation keeps every unconnected pad an escape corridor, so large batches no longer seal
   foreign pads.
6. Outer GND pours, `plan_pcb_stitching_vias` → `stitch_pcb_workspace_vias`, one refill, final DRC.

Routing is incremental by default (`copper_mode="incremental"`): existing same-net copper stays and
only missing connections are routed. Locking is a rare designer-fixture tool, not a routine step.
For a connector pin field too narrow for the rail width, prefer `add_local_clearance_rule` over
hand stubs or neckdown.

**Stop rule.** If a tool refuses something the render and slice show is geometrically legal (a
blocked pair beside free space, a stub rejected by its own copper, a zero-blocker failure), that is
a tool defect, not a design fact. Record the call and plan artifact. If the user authorized
implementation fixes, fix and test the tool, then re-plan; otherwise report `unsupported`. Never
mirror, hand-draw or hand-edit copper to bypass a planner refusal. The only sanctioned hand copper is
a locked escape stub after both `add_local_clearance_rule` and the router's neck failed.

Before any exact edit, the visual-first precondition in `$pcb-routing` step 4 applies: coordinates
come from `read_pcb_region_slice`, never from an image.

Two results need an orchestrator decision rather than another routing round:

- `budget_limited` proved nothing about the layout. Raise the budget and route again; do not
  authorise a footprint move on it.
- A committed partial (`complete: false`, open connections in `remaining`) is **not** a routed board.
  Keep the copper (the patch record keeps the open connections) and treat the candidate as blocked
  for release.

Do not integrate or fall back to Freerouting, KiCadRoutingTools, or another third-party autorouter
candidate provider.

### 6. Verify the mutation

- Keep every mutation on `response_profile=compact` and `artifact_backed=true`. The post-apply read
  sequence is the compact receipt (rule 5 checks first), one footprint-pose projection for the
  affected set, and the final checkpoint receipt. Read patch, graph, DRC and connectivity artifacts
  through explicit non-root JSON Pointers.
- When routing was performed or the workflow is board-aware, require target-pad or target-net
  connectivity evidence and DRC evidence. Run `analyze_pcb_postfill` after native fill for filled-
  polygon membership, islands, neck estimates and sampled return-path evidence; arc connectivity is
  separate.
- In `max_envelope` mode, after copper and before zones that need the board edge (outer pours,
  stitching), draw the outline: pass the `suggestion.outline` from
  `check_pcb_board_outline_intent` (or a deliberate shape inside the limit) to
  `draw_pcb_workspace_board_outline`, then add corner arcs if wanted. When
  `suggestion.verdict` is `outline_exceeds_max_envelope`, the placement does not fit: compact it
  through `$pcb-displacement` or ask the user, never draw past the limit. Re-run DRC, because
  copper may now violate edge clearance.
- Confirm the active board hash is unchanged. If a required connectivity or DRC check fails outside
  the pre-board exception, mark the candidate blocked and keep the evidence. If DRC fails but the
  workspace is fresh and repairable, hand findings to `pcb-review` for repair intent.

### 7. Zones

Zones are copper and belong to `$pcb-routing`: plane-layer zones at copper-order line 1, outer pours
and the final refill at line 6. Each zone mutation is verified through step 6 like any other: save/
reopen, KiCad DRC, `analyze_pcb_postfill`. Repair only concrete DRC/unconnected failures or an
explicit sourced special requirement; do not authorise another routing round for a cosmetic island,
neck, thermal or inferred return-path preference.

### 8. Review and iterate

- If the user requests release review, run `pcb-review` on the immutable candidate. If the user
  requests only one candidate, stop after the candidate handoff and final checkpoint; include the
  candidate path, plan/apply receipt refs, pose digest and all deferred checks, and label the
  handoff `not release-ready`. The close-out also lists `evaluate_pcb_route_quality` and, when any
  pair was routed, `evaluate_pcb_differential_pairs` evidence from `$pcb-routing`.
- Silkscreen text below the Board Setup text floor (DRC `text_height` / `text_thickness`; the
  fabrication profile writes `min_text_height` / `min_text_thickness`) is a manufacturing finding,
  not a cosmetic one: an imported library's 0.635 mm / 0.127 mm reference text prints illegibly.
  Before the release review run `plan_pcb_silkscreen_cleanup` (it raises text to the floor by
  default, then re-places fields at that size and moves what no longer fits to Fab) and apply its
  `operations`. Resolve every `board_texts` entry (a board-level title or label that still
  conflicts, or whose content is stale after a re-layout) with `update_board_text` /
  `remove_board_text`; that is a content decision, so state it in the handoff. Over-copper and
  edge warnings stay cosmetic, and so does a silk overlap between parts whose bodies are far
  enough apart; the same pass clears most of them (`references/tool-semantics.md`). A
  `silk_overlap` between two footprints whose bodies fail `pcb.assembly.body_spacing` (default
  0.2 mm, JLCPCB's minimum) is not cosmetic. It blocks review and publication, and the fix is a
  footprint move through `$pcb-displacement`, not silk cleanup.
- Route object-scoped `repair_intent` to the owning stage: copper-scoped (segment/net reroute,
  rip-up, via, zone) to `$pcb-routing`; pose-scoped on a candidate with no incident copper to
  `$pcb-displacement`. No MCP tool consumes `repair_intent` yet, so translate it by the mapping
  table in `../../docs/contracts/pcb-review/README.md`, and recheck that the review's bound board
  hash equals the candidate hash first.
- Recheck freshness before every repair. Re-run only the directly affected checks unless the
  repository `AGENTS.md` breaking-change conditions require more.
- Stop on stale input, unsupported required capability, ambiguous object identity, hard lock,
  confirmation requirement, exhausted search budget, or no-improvement limit.

### 9. Dataset extraction

After `publish_pcb_generation_bundle`, or after the final checkpoint of a candidate-only run, and
before the final message, extract the run into the dataset store; a blocked run is extracted as a
`failure` case with its `failure_reason`, never as a quality label. A read-only worker drafts the
cases (`dataset_extraction_packet.v1`) and the orchestrator validates and stores them:
`references/dataset-extraction.md`.

## Status semantics

- `candidate_ready`: the requested-scope transaction and evidence are complete. A candidate-only
  handoff may stop before independent PCB review, but it is never a release grant.
- `blocked`: retain candidate and evidence, but do not continue or publish without resolving cause.
- `stale`: an input hash changed; discard or recreate the plan/workspace.
- `unsupported`: required geometry, layer, zone, special-net, or mutation capability is absent.
- `needs_user`: a locked/high-risk decision requires confirmation.

Do not use `candidate_ready`, routing completion, connectivity pass, or DRC clean as synonyms for
`release_ready`. Only a published `pcb_review.v1` whose `gate_result.release_allowed` is true and
whose `gate_result.input_hashes.board` equals the candidate hash can grant release.
