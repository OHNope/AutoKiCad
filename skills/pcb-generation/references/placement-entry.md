# Placement Entry: Pre-board Exception and Initial Layout

Read this only on one of these paths: a pre-board workspace (imported board, no `Edge.Cuts` yet), a
bulk deterministic starting arrangement through `plan_pcb_initial_layout`, or a plan/apply binding
question about `layout_pcb_workspace`. An ordinary placement round is `$pcb-displacement` and does
not need this file.

## The pre-board exception

The exception covers relative placement after `sch2pcb` or a manual board update, before a board
outline exists. A fresh semantic handoff plus exact schematic/PCB reference, pin/pad and net
correspondence may open `pcb.preboard_global_layout` or `pcb.preboard_relative_displacement`. A
partial handoff opens only its declared scopes. Enter through
`create_pcb_generation_preboard_workspace`.

What it does not do:

- It does not open routing or release scope. It does not waive the full `sch-review` gate required
  before a later board-aware or release workflow.
- It is never promoted to routing, board-aware or release scope until the full `sch-review` gate is
  freshly satisfied and the board-aware scope is reopened and validated.
- If routing is then explicitly opened, it may run without `Edge.Cuts`. The router derives a padded
  search window from current footprint envelopes; that window is never a mechanical outline,
  edge-access proof or release geometry. A malformed or partial existing `Edge.Cuts` still fails
  closed.

Pre-board verification gates (step 6 of the SKILL for this scope):

- no exact footprint/courtyard/Fab/pad-envelope or footprint-keepout collision;
- all hard semantic constraints legal, with soft-constraint error retained as evidence;
- active-board hash isolation before/after apply;
- save/reopen/reparse round-trip and candidate object rebinding;
- explicit `containment_mode=deferred_until_board_outline` / board-edge deferred status.

In this scope `unconnected_net_count`, target-net connectivity and complete DRC are `deferred` or
`informative`. Keep raw `unconnected_items` and DRC warnings, but do not mark a placement candidate
blocked solely because it is unconnected or its expected pre-board DRC is not clean.

A placement-only pre-board candidate is reviewable for relative placement only. A candidate that was
later routed after the full gate is still not release-ready until the authoritative outline is
added and containment, edge access, DRC, connectivity and independent `pcb-review` are rerun.

Zone outlines: `create_pcb_workspace_zones` and `update_pcb_workspace_zone` derive the default
outline from line-defined `Edge.Cuts`. On a pre-board candidate pass an explicit `outline`.

## Initial layout (not an agent placement round)

`initial_layout` is a solver scope: `plan_pcb_initial_layout` plans it on the workspace candidate and
`layout_pcb_workspace` is the workspace apply boundary that replays that plan, not a second
displacement strategy. Neither replaces the `$pcb-displacement` round.

| Situation | Dry-run / apply entry | Boundary and expected handoff |
|---|---|---|
| `sch2pcb`/manual update done, no `Edge.Cuts`, no routing feedback | `plan_pcb_initial_layout(<candidate>, preboard=true)` then `layout_pcb_workspace(plan_id=..., dry_run=false)` | Pre-board workspace only. Enforce relative placement, collision, keepout and hard semantic constraints; defer containment and edge access. |
| A complete authoritative outline exists and the task is initial placement | `plan_pcb_initial_layout(<candidate>, board_outline_source=...)`, then `layout_pcb_workspace(plan_id=..., dry_run=false)` | Exactly one `board_outline_source`; board-aware containment and edge-access checks. |
| One candidate only, no release review requested | The entry above, then candidate handoff/checkpoint | Scope-limited `candidate_ready`, labelled `not release-ready`; no publication. |

Routing-feedback repair (`plan_pcb_local_displacement`, `plan_pcb_joint_displacement`,
`plan_pcb_placement_repair_loop`) consumes `pcb_layout_feedback.v1`, runs only after copper exists,
and belongs to `$pcb-routing`.

For the global pass before board framing, use the first row with `preboard=true` and omit
`board_outline_source`. The planner derives a padded virtual search window for bounded search only;
it still performs exact footprint/keepout/semantic relative legalization and reports containment as
deferred. Semantic `anchor_object_ref` identifies the reference member of a functional block; it is
not a mechanical lock unless the graph marks the object locked or anchored. Do not manufacture a
board outline just to run this phase.

## Plan/apply binding

Every placement or displacement planner publishes an immutable, hash-bindable plan artifact. For
initial layout on a workspace candidate that is `pcb_layout_plan.v1`, bound into the workspace (on
any other board `plan_pcb_initial_layout` is a preview only). Its compact envelope keeps `plan_id`, `candidate_id`,
`workspace_id`, artifact id/schema/hash/path, base-board hash, constraints hash/source and the
operation/candidate artifact closure, beside a `placement_receipt.v1` limited to counts, hashes,
timing, gate and warnings. The plan binds the workspace, `base_snapshot_id` where present, base
board hash, input-closure/constraint hashes, solver and algorithm version, exact target UUIDs,
incident-net closure where applicable, and the planned operation digest.

For `layout_pcb_workspace`, pass the planner's `plan_id` and `dry_run=false`; it takes no planning
argument. The server re-verifies the base board, constraints and generation-input hashes itself and
replays the stored operations. A changed board, feedback, constraint, semantic handoff, rule file or
plan hash makes the plan stale and requires a new plan. Apply must not re-enumerate candidates,
rerun the solver, or accept a hand-edited operation list in place of the plan artifact.

On apply, inspect the single `placement_receipt` and one footprint pose digest. Follow artifact refs
with scoped JSON Pointer reads only for a named blocker or repair decision.

## Constraints, envelopes and the outline source

Supply only sourced constraints:

- `edge_anchor` for an explicit connector/mechanical edge intent. Every connector record of the
  handoff's `component_roles.json` compiles automatically into a hard `edge_anchor`. The anchor
  carries a `connector_access` record, a single `rotation_deg` and `free_axis` along the edge.
  - The rotation comes from the record's `mating_face`; nothing reads a footprint name or the
    library manifest for it.
  - The rotation makes the opening face the declared edge (`outward`) or the interior (`inward`).
    An `inward` opening also gets a hard insertion-zone `edge_access` relation.
  - An `up`/`down` opening compiles no anchor; it fixes the board side instead (front for `up`,
    back for `down`). A footprint on the other side gets the warning diagnostic
    `connector_side_conflicts_intent`; pcb-review blocks it as `connector_opening_misoriented`.
  - The planner places the connector first and freezes it. It may only slide along the edge.
    Displacement, local/joint repair and routing feedback treat it as frozen.
  - `apply_pcb_placement_patch` and `apply_pcb_workspace_patch` reject a rotation, or a move off
    the edge, for such a connector. On the edge means its outer side within the intent's
    `max_edge_gap_mm` (default 2 mm) of the board edge, so a hand-placed connector a little in
    from the planner's flush position stays anchored and can be moved back onto the edge.
  - An invalid connector record is the critical diagnostic `connector_record_invalid`. Placement
    stops on it; never pick a rotation for routability instead.
- `antenna_edge_anchor` only with UUID binding, exact role envelopes, anchor feature, semantic
  keepout, controlled-overhang policy and non-empty evidence; keep the along-edge axis movable;
- `functional_block` for known block membership and optional row/column relation;
- `proximity` for a sourced or project-default service relationship;
- `relative_placement` for UUID/evidence-backed direction, alignment, accessibility, orientation,
  ordered groups and rotated-pad service distance. Hard relations must pass legalization; soft
  relations keep their measured errors.

Use the graph bbox only for broad-phase rejection. Closed straight courtyard/Fab contours keep local
and pose-rotated polygons for exact collision and containment; a missing courtyard may fall back to
Fab and then pads. An open, branching, arc or otherwise unsupported courtyard is explicitly
degraded/unsupported and must not silently become a large bbox. Keep footprint-file facts separate
from semantic-handoff keepouts; never infer which courtyard region is an antenna. Board cutouts,
curved geometry, exact mechanical holes, unreviewed zone interactions and pad-level datasheet layout
requirements remain limitations.

A board-aware `plan_pcb_initial_layout`, and any edge-access or antenna anchor, require exactly one
`board_outline_source`:

- `existing_saved_edge_cuts`: the saved, hash-bound `Edge.Cuts` geometry;
- `project_mechanical_spec`: dimensions/shape approved in the project mechanical specification;
- `imported_enclosure_constraint`: geometry imported from the selected enclosure constraint;
- `user_confirmed_dimensions`: dimensions confirmed by the user and recorded as `mode="fixed"` in
  `pcb-board-outline.json` (`record_pcb_board_outline_intent`).

The value classifies provenance, not geometry: the candidate must already contain one closed usable
outline. Omission returns `needs_user` / `board_outline_source_missing`; never infer the source from
the presence of `Edge.Cuts`. In the `preboard=true` phase omit it and expect
`containment_mode=deferred_until_board_outline`.

The board size itself is a separate user decision (`pcb-board-outline.json`, see SKILL step 1).
In `max_envelope` mode the whole placement and routing runs with containment deferred. The
outline is drawn after copper, and the publication gate checks its bounding box against the limit.
