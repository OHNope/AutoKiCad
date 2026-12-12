---
name: pcb-generation
description: Generate a KiCad PCB candidate for the kicad-auto project end to end — isolated workspace entry from a reviewed schematic or existing .kicad_pcb, input closure and capability discovery, footprint placement (agent-decided poses, ranked pad distances, legal shortening pass), copper (negotiated and special routing, differential pairs, plane fan-out, power rails, blocked-connection diagnosis, rip-up and routing-feedback repair, zones), hash-bound mutation transactions, DRC/connectivity verification, checkpointing and publication. Release judgement is pcb-review. Use when an agent needs to create, resume, place, route, repair, verify, checkpoint or publish a PCB generation workspace candidate.
---

# PCB Generation

## Purpose

Generate a reviewable PCB candidate inside an isolated workspace. Keep the active `.kicad_pcb`
unchanged (operating rule 1 names the one gated exception). Treat every mutation as a hash-bound
transaction and hand the result to `$pcb-review`; generation never grants release by itself.

This skill is the whole pipeline except release judgement. Each stage's detail lives in one
reference, read only when the run reaches that stage; a run that skips a stage never reads it.

| Stage | Where | Owns |
|---|---|---|
| Entry, closure, verification, publication | this file, `references/tool-semantics.md` | workspace entry, input closure, capability discovery, the mutation/verification contract, checkpointing and publication |
| Placement | `references/placement.md` | where footprints sit and why, before any copper exists |
| Copper | `references/routing.md` | every track, via and zone, and every footprint move a routing failure drives (it destroys and rebuilds copper in the same transaction) |
| Release judgement | `$pcb-review` (separate skill) | the read-only review bundle and the only gate that can grant release |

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

Design data is not implementation: `.kicad_pcb`, `.kicad_sch`, `.kicad_pro`, `.kicad_dru` and
footprint library files may be read directly, and reading the board to cross-check a geometric
number is expected.

## References (read the section when you reach the step)

Tools and parameters come from the live MCP schemas (`get_tool_input_schema` only for a tool the
profile or phase hides). By stage:

- Entry and every mutation: `references/tool-semantics.md` — "Discovery order" (plan/apply pairs)
  when you first plan a mutation; "Capability and graph" (JSON Pointer and projection rules, the
  `generation_input` packet) when you read an artifact or graph slice; "Workspace and mutation"
  ("Mutation receipts", "DRC schedule") when you interpret an apply receipt or decide when DRC runs;
  "Workspace entry" at steps 1 and 3; "Lifecycle" at resume and at rule 9; "Low-level operations",
  "Footprint locks, fields and silkscreen", "Stackup and layer count", "Power distribution",
  "Netclass rules" when you run the matching patch op or setup tool; "Current unsupported boundary"
  when a task may exceed the capability set.
- Placement (step 4): `references/placement.md`; its output fields are in
  `references/placement-tool-semantics.md`. The pre-board path, `plan_pcb_initial_layout` and
  `layout_pcb_workspace`: `references/placement-entry.md`.
- Copper (step 5): `references/routing.md`; its cross-tool semantics are in
  `references/routing-tool-semantics.md`.
- Delegation: `references/concurrency.md`.
- `../../docs/contracts/pcb-generation/adapter-contract.md` before implementing or changing
  mutation, transaction, freshness, object binding or publication behaviour; the schemas under
  `../../docs/contracts/pcb-generation/schemas/` when creating or validating a generation artifact.

## Operating rules

1. Never mutate the active board, with one exception. Project-setup tools documented to target it
   (`apply_pcb_fabrication_profile`, `migrate_pcb_to_default_four_layer`) may run only on explicit
   user request, before creating the workspace, dry-run first and then applied with
   `expected_board_ref`. Freshness is by content: a KiCad re-save or a refill of the active board
   keeps a workspace fresh. A rule change (stackup, layer roles, rule floors, presets) or a
   presentation edit (non-copper graphics, title block, footprint text fields) is carried into a
   workspace with `resume_pcb_generation_workspace(rebase_active_changes=true)` after its preview;
   any other active change needs a new workspace. Never re-save the active board through
   pcbnew/KiCad scripting, even to fix formatting.
2. Call `pcb_generation_capabilities(response_profile="compact")` before planning. A missing
   capability is `unsupported`; do not fall back to arbitrary S-expression rewriting. Request `full`
   only for an explicit capability/debug gap.
3. Schematic-to-board synchronization uses KiCad's native plan/apply tools. For board-aware placement, routing or
   release work on a schematic-derived board, require a fresh semantic-analysis handoff and a
   passing `sch-review` before updating the PCB; invoke
   `$sch-semantic-analysis` first when the `.kicad_sch` has no fresh handoff. The only exception is
   pre-board relative placement (`references/placement-entry.md`); it never opens routing or release
   scope. Bind the board hash, semantic coverage, constraints, rules, correspondence and
   confirmations at entry. A handoff whose `pcb_placement.component_roles` scope is open (a part
   without a role record, or a record still waiting for the user) is not `pcb_ready`; a handoff
   without `component_roles.json` is refused outright. Re-run semantic analysis instead of placing
   connectors freely. Pass the handoff's `component_roles.json` to pcb-review as
   `--component-roles`. Manual-update entry lifts only `pcb.mechanical.board_outline` and
   `pcb.stackup.differential_pair_geometry` when the board itself carries them
   (`resolved_by_board`); every other blocker needs a new semantic analysis.
4. Use exact UUID-backed object IDs or the published aliases. Reject missing, ambiguous,
   fingerprint-only destructive, or locked targets.
5. **Dry run is the default; an apply must prove it applied.** Every workspace mutation tool
   defaults to `dry_run=true` and still returns `success: true`. A preview is
   `status: "previewed"`, `applied: false`, with projected `effects` and `detail.projected_counts`,
   and leaves the candidate unchanged. Every apply runs on a staged copy of the candidate, commits only what its
   policy accepted, and consumes the exact inspected plan artifact. On every intended apply:
   - pass `dry_run=false` explicitly;
   - before reading anything else, assert `applied is true` (`status: "committed"`) and that
     `effects.written.board` moved;
   - a refused apply is an error envelope (`validation_rejected` / `validation_unavailable` /
     `plan_not_applicable`) and leaves the candidate unchanged; its `validation` and `failure_evidence` say why;
   - read `/detail/drc_delta` from `detail_artifact` for the DRC delta. In the
     `intermediate` phase, refill before judging its deferred zone findings.
   Every apply takes where it writes (`workspace_path`, or `board_path` for the project-file
   applies such as `apply_pcb_power_distribution_rules`) and the planner's `plan_id`, plus
   `dry_run`, the response profile, and `run_drc` where DRC only advises; never a solver argument.
   It never re-solves or rebuilds operations from a compact
   receipt. A plan refused as stale is re-planned, never edited. A failed plan's artifact says
   `applicable: false` and carries no sha256; applying it returns `plan_not_applicable`; re-plan.
6. After every apply, require save/reopen/parse, candidate board hash, and active-board before/after
   hash. In routed or board-aware scope, also require the applicable DRC and connectivity evidence;
   in pre-board placement they are deferred (`references/placement-entry.md`). Process success
   alone is not mutation success. DRC is checkpoint-scheduled, not run after every mutation; the
   schedule and the one final unfiltered DRC are in `references/tool-semantics.md` "DRC schedule".
7. Do not relax clearance, change layer count, replace footprints, move hard-locked objects, approve
   waivers, or alter high-risk netclasses without an approved confirmation — including when a
   stage reports that doing so would unblock it.
8. Placement and copper follow their references (`references/placement.md`,
   `references/routing.md`); this file selects the scope, supplies the hard rules, and verifies and
   records what those stages produced. For a local route, use the “Manual copper” transaction in
   `references/routing.md` step 4. Identify the locked copper by its record ID in the close-out.
9. Do not publish or replace the active board merely because a candidate is connected or DRC-clean.
   Independent `pcb-review` decides the gate; active-board publication must be explicit and audited:
   show the user the `publish_pcb_candidate_to_active` dry run, record their approval with
   `confirm_pcb_active_publication`, then publish with the returned `confirmation_id`. Pass
   `include_project_rules=true` (after confirmation) when candidate rules such as local clearances,
   netclasses or presets must reach the active project; read the dry-run artifact’s `plan.project_rules_diff` first. On
   `project_rules_conflict`, stop and report the conflicting paths; do not overwrite either side.
   Close the project in KiCad before publishing (`kicad_project_open` otherwise): an open KiCad
   writes its stale project back on the next save. When a new workspace reports
   `published_project_rules.restored`, earlier published rules had been reverted; review and
   publish the candidate with `include_project_rules=true` to put them back. On `review_stale`,
   re-run `pcb-review` on the candidate, then publish with that review.
10. Delegation: delegate a read-only scope to a fresh-context sub-agent when it will digest more than
    one plan artifact or DRC transcript; otherwise run it inline. Never delegate a mutation,
    publication, freshness decision or confirmation. The serial-only list, the scopes of every
    stage, the worker return contract and the serial fallback are in `references/concurrency.md`.

## Context Reset Between Workflow Steps

Authoritative state is `workspace.json`, the candidate board and the workspace artifacts on disk.
Between workflow steps you may drop the history and re-derive from the workspace; never compress it
into a prose summary first. A remembered hash, distance, DRC verdict, connectivity result,
corridor or congestion map is not evidence.

Carry across a reset only, verbatim: the user's request and scope; project root, `.kicad_pcb` path,
run root, workspace ID and `workspace.json` path; the active-board and candidate hashes; `path` +
`sha256` of the semantic handoff, `sch_review.v1`, patch artifacts, the refinement plan, the style
profile and any worker findings packet; the `plan_id` of the global and routing plans; open
confirmation IDs; the placement round consumed; the repair-loop round consumed and the
no-improvement count; the routing run ledger path; and, after a partial commit, the
`unrouted_connections` list.

Re-derive everything else with `inspect_pcb_generation_workspace` (or
`resume_pcb_generation_workspace` after an interruption) and `pcb_generation_capabilities`; read
plan payloads, distance reports, capacity maps and DRC transcripts back from their artifacts (a
distance report's `board_hash` must equal the candidate hash).

Do not reset mid-transaction, between an apply and its save/reopen/DRC/connectivity audit, or inside
the repair loop unless the consumed round and no-improvement count were first written through
`checkpoint_pcb_generation_workspace(dry_run=false)`.

### Workspace artifact read budget

After workspace creation the persisted artifacts and their hashes are authoritative. The normal path
retains only the workspace compact summary (with its artifact refs), one placement or routing
receipt per plan/apply, one footprint pose projection when a target decision needs it, and the
final checkpoint receipt.

The default `compact`/`summary` envelope does not inline ordinary artifact paths or full integrity
receipts and never exposes native `pad:<uuid>` identities; pads and objects appear as aliases such
as `J1.1`. `response_profile="full"` is the explicit raw escape hatch. Never copy an artifact SHA
into the conversation; plans are content-addressed by their `plan_id`.

Do not reread the full graph or semantic-review evidence, do not expand
`placement-constraints.json` into an MCP payload (use the bound artifact, or
`constraints_artifact_ref` on the planner), and never read an artifact off disk. Use
`list_pcb_generation_artifacts` once, then scoped `read_pcb_generation_artifact` /
`read_pcb_generation_graph_slice` reads. A changed input hash, stale workspace or missing artifact
is a reason to re-enter the workflow, not to repeat full reads. For a long layout keep the
`operation_id`, poll `get_pcb_generation_operation_status`, and stop it with
`cancel_pcb_generation_operation`; a transport timeout alone does not stop the worker.

## Workflow

### 1. Resolve input closure

- Locate `.kicad_pcb`, optional `.kicad_pro`, schematic review bundle, semantic-analysis handoff,
  constraints, netclasses, footprint assignments, confirmations, and prior generation workspace.
- If a `.kicad_sch` exists but no topology-fresh semantic core is available, invoke
  `$sch-semantic-analysis`. Presentation-only schematic changes need no regeneration or rebind:
  the entry binds the objects to the current snapshot itself
  (`freshness_basis="field_projection"`). A `final_object_binding_receipt.json` is accepted
  when one exists. Never republish or rewrite semantic core artifacts. Preserve partial coverage.
- For a schematic-derived board, verify the bound review says `sch2pcb_allowed=true`, then call
  `plan_pcb_update_from_schematic` with the review and semantic handoff. Review its proposal,
  apply its `plan_id` with `apply_pcb_update_from_schematic`, and retain the receipt. Apply any
  project-setup change (rule 1) before that review starts: the review binds `.kicad_pro`.
- A failed review enters only through `confirm_sch_review_gate_override`, and only when the user
  explicitly accepts skipping the semantic design-intent review (eligibility: the tool
  description). Fix every other blocker; never override it. When the user says to skip the
  semantic review:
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
- For resume, call `resume_pcb_generation_workspace` (it previews an active rule or presentation
  edit as `rebase`). A changed candidate is always stale.
- **Board size is the user's decision, settled before placement.** Look for
  `pcb-board-outline.json` beside the project (`check_pcb_board_outline_intent` reads it). Without
  one, ask the user, never pick a size yourself, and record the answer with
  `record_pcb_board_outline_intent`:
  - shape and size given: `mode="fixed"`; draw that outline in the workspace, then place against it;
  - a maximum width × height given: `mode="max_envelope"`; place and route without an outline,
    then draw one (step 6);
  - user unsure: recommend a size and ask. Before placement base it on the parts, connectors and
    enclosure; after a pre-board placement use the `suggestion.size_mm` of
    `check_pcb_board_outline_intent`. Offer it as fixed or as a maximum, whichever the user
    prefers, recorded with `decided_by="user_confirmed_recommendation"`.
  Drawing an outline that breaks the decision is refused before anything is written. Record the
  user's mounting holes (reference, corner inset or position, drill) in the same decision: the
  outline draw places and locks them, never place them by hand.

### 2. Preflight and discover capability

- **Harness preflight.** If `pcb_generation_capabilities` is not a callable MCP tool in this
  session, stop and ask the user to attach the kicad-auto MCP server. Do not import the server
  in-process or call its functions from scripts. Schemas you cannot see are the gap to report.
- Compare the capabilities' declared operations, layers, via types, layout legalization, routing
  mode, DRC and connectivity against the task. State unsupported features before mutation.
  Analytic exact curves, 3D mechanical access and field-solver proof are explicit boundaries;
  meanders exist only as differential skew bumps and match-group length tuning.

### 3. Create the isolated workspace

- After a native update, call `create_pcb_generation_workspace_from_schematic_update` with its
  receipt and the same semantic handoff. Set `preboard=true` before board framing. After a reviewed
  manual schematic-to-board update, call
  `create_pcb_generation_workspace_from_manual_update` with the schematic, semantic handoff,
  optional `final_object_binding_receipt_path`, saved active board and run root. Use
  `create_pcb_generation_workspace` only for a board-only entry where cross-file correspondence is
  intentionally unavailable. When a bound handoff turns invalid mid-run and a newer handoff of the
  same circuit exists, re-enter through the manual entry with `seed_workspace` set to the
  in-progress workspace (it carries the candidate; never replay patch records), then re-plan and
  run pcb-review again. To restart placement from an old placed board, pass
  `reset={"copper": true, "outline": true}` to the manual entry instead of stripping copper and
  Edge.Cuts by hand. Use `create_pcb_generation_preboard_workspace` for the pre-board path.
- Use the creation/inspect compact summary and its artifact refs as the correspondence and graph
  receipt. Read a bounded graph slice only when a specific target or ambiguity needs verification.
- For manual KiCad work on the candidate, open the receipt's `candidate_project.path` in KiCad
  Project Manager, not the bare board (`references/tool-semantics.md` "Lifecycle").
- The workspace's `generation_input` artifact (`pcb_generation_input.v2`) is the placement-facing
  packet; read it through the artifact tools. A missing outline is
  `board_boundary.status="missing"`, and `power_tree_status="missing"` is a visible unknown, never
  confirmed power semantics.
- Preserve `workspace.json`, candidate board, PCB graph, input hashes and patch artifacts. Verify
  candidate and active hashes match their initial manifest bindings.

### 4. Placement

Place by `references/placement.md`, every round. Do not start copper until it ends
`placement_ready` at the current hash; `source_envelope` escape findings are `blocking: false` and
do not prevent it (their pad aliases are routing escape work). Seeding from a prior candidate's
poses is allowed as round 0, never as the result. A bulk deterministic starting arrangement
(`plan_pcb_initial_layout` / `layout_pcb_workspace`) is not a placement round
(`references/placement-entry.md`).

### 5. Copper

For ordinary copper, the agent chooses the connection order, search grid, and which editable
paths to keep or reroute. Use the two-pad or single-net planner for individual paths, or
compute local paths in memory and submit the selected batch through the manual copper
transaction. Use the negotiated planner when you choose to solve a group jointly.

After a partial pass, compare the pairs touching the top endpoint footprints with the total
unrouted pairs. For a local solver, print that breakdown alongside its routed count using the
endpoint geometry already in memory. Use the distribution to choose what to inspect next.

Read "Before the first copper" in `references/routing.md` for plane roles, power rail widths
and Board Setup rules. Its copper order covers fan-out through the final refill. A committed partial
(`complete: false`, open connections in `remaining`) is not a routed board: keep the copper and
treat the candidate as blocked for release. While selected connections are open after refill, work
on those connections. If progress is blocked, report the remaining opens and their causes. Start
via-count optimization once the selected scope is connected and passes the project rules.

### 6. Verify the mutation

`check_pcb_workspace` runs the L1 deterministic checks — the same suite pcb-review reruns as gate evidence (DRC, connectivity, parity, assembly spacing, style gate, board checks). Run it after copper changes. Resolve all L1 blockers on the candidate.

- Keep every mutation on `response_profile=compact` and `artifact_backed=true`. The post-apply read
  sequence is the compact receipt (rule 5 checks first), one footprint-pose projection for the
  affected set, and the final checkpoint receipt. Read patch, graph, DRC and connectivity artifacts
  through explicit non-root JSON Pointers.
- When routing was performed or the workflow is board-aware, require target-pad or target-net
  connectivity evidence and DRC evidence. Every zone mutation is verified the same way: save/reopen,
  KiCad DRC, `analyze_pcb_postfill`.
- In `max_envelope` mode, after copper and before zones that need the board edge (outer pours,
  stitching), draw the outline: pass the `suggestion.outline` from
  `check_pcb_board_outline_intent` (or a deliberate shape inside the limit) to
  `draw_pcb_workspace_board_outline`. When `suggestion.verdict` is `outline_exceeds_max_envelope`,
  compact the placement (`references/placement.md`) or ask the user; never draw past the limit.
  Re-run DRC, because copper may now violate edge clearance.
- Confirm the active board hash is unchanged. If a required connectivity or DRC check fails outside
  the pre-board exception, mark the candidate blocked and keep the evidence. If DRC fails but the
  workspace is fresh and repairable, hand findings to `pcb-review` for repair intent.

### 7. Review and iterate

Start pcb-review only after L1 returns `status: pass`. Record each L1 `must` that review
finds as a generation miss in the close-out, fix it in generation and rerun L1.

- If the user requests release review, run `$pcb-review` on the immutable candidate. If the user
  requests only one candidate, stop after the candidate result and final checkpoint; include the
  candidate path, plan/apply receipt refs, pose digest and all deferred checks, and label it
  `not release-ready`. The close-out also lists `evaluate_pcb_route_quality` and, when any pair was
  routed, `evaluate_pcb_differential_pairs` evidence.
- Once routing is done, label the silkscreen with `plan_pcb_silkscreen_labels`: the pin names of every
  wire-to-board connector (short forms via `net_labels`, such as `C_H` for `/CAN_H`) and a `title` naming
  the interface. Owner, task id or other free text goes in `texts` only with wording the user gave; ask
  once, and print no name when there is none. Run it once per board and apply its operations unchanged.
- Silkscreen text below the Board Setup text floor (DRC `text_height` / `text_thickness`) is a
  manufacturing finding, not a cosmetic one. Before the release review run
  `plan_pcb_silkscreen_cleanup` and apply its operations unchanged. Resolve every `board_texts` entry with `update_board_text` / `remove_board_text`; that is a content decision, so state it in
  the result. Over-copper and edge warnings stay cosmetic, and so does a silk overlap between
  parts whose bodies are far enough apart. A `silk_overlap` between two footprints whose bodies
  fail `pcb.assembly.body_spacing` (default 0.2 mm, JLCPCB's minimum) blocks review and
  publication; the fix is a footprint move (`references/placement.md`), not silk cleanup.
- Route object-scoped `repair_intent` to the owning stage: copper-scoped (segment/net reroute,
  rip-up, via, zone) to `references/routing.md` step 4; pose-scoped on a candidate with no incident
  copper to `references/placement.md`. No MCP tool consumes `repair_intent`, so translate it by the
  mapping table in `../../docs/contracts/pcb-review/README.md`, and first recheck that the review's
  bound board hash equals the candidate hash.
- Recheck freshness before every repair. Re-run only the directly affected checks unless the
  repository `AGENTS.md` breaking-change conditions require more.
- Stop on stale input, unsupported required capability, ambiguous object identity, hard lock,
  confirmation requirement, exhausted search budget, or no-improvement limit.

### 8. Dataset extraction

After `publish_pcb_generation_bundle`, or after the final checkpoint of a candidate-only run, and
before the final message, extract the run, blocked runs included, with the
[dataset-extraction](../dataset-extraction/SKILL.md) skill.

## Status semantics

- `candidate_ready`: the requested-scope transaction and evidence are complete. A candidate-only
  result may stop before independent PCB review, but it is never a release grant.
- `blocked`: retain candidate and evidence, but do not continue or publish without resolving cause.
- `stale`: an input hash changed; discard or recreate the plan/workspace.
- `unsupported`: required geometry, layer, zone, special-net, or mutation capability is absent.
- `needs_user`: a locked/high-risk decision requires confirmation.

Stage statuses (`placement_ready`, `routed`, `capacity_limited`, `budget_limited`, …) are defined in
their references. None of them, nor connectivity pass or DRC clean, is a synonym for
`release_ready`. Only a published `pcb_review.v1` whose `gate_result.release_allowed` is true and
whose `gate_result.input_hashes.board` equals the candidate hash can grant release.
