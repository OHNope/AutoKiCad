# PCB review contracts

[中文](README.zh-CN.md)

This directory holds the executable contracts of `pcb review`.
`skills/pcb-review/references/report-schema.md` is the prose description of the same contract; where
fields differ, the schemas in this directory win.

- `schemas/pcb_review.v1.schema.json`: the published review bundle, gate, check results, review items
  and repair intents.
- `schemas/pcb_review_check_registry.v2.schema.json`: the required check registry and the
  dependency fingerprint bound at `init`.

Generation runs shared deterministic checks (L1) after copper changes and starts review on a passing candidate. At review (L2), the runner invokes the same suite on the frozen board with the settings bound at init. Only this fresh review evidence enters the release gate. The run summary identifies L1 must items as generation misses.

## Publication interface with pcb generation

The two publish entry points of `pcb generation` accept only these three things:

1. Release is granted only when `gate_result.release_allowed` is true and `gate_result.status` is
   `pass`. The historical `release_ready` serves only as a compatibility alias.
2. `gate_result.input_hashes.board` must exist and equal the publish's `expected_candidate_sha256`.
   A passing review does not by itself prove that "the review was of this candidate board".
3. `gate_result.dependencies` must exist and equal the candidate's recomputed dependency
   fingerprint: the hashes of the board, the design rules (the canonical digest of `net_settings`
   and `board.design_settings` in the sibling `.kicad_pro`, plus the file hash of the sibling
   `.kicad_dru`), the semantic handoff, its `signal_paths` and the stackup, plus the review policy
   digest (required checks, check versions and thresholds). Any drift fails closed with
   `review_stale`, naming the drifted kinds. Rule writes do not change the board hash and a policy
   upgrade changes no file, so this is what blocks publication when "the rules, the signal intent
   or the policy changed after the review". KiCad rewriting `meta` when opening the project does
   not affect the fingerprint. A review without this field is rejected outright.

The first two once disagreed: the review published `release_allowed` while publish read only
`release_ready`, and never checked the board hash. The lack of an executable schema is the direct
reason this gap went unnoticed for so long, so this directory must evolve in step with the
implementation.

## repair_intent feedback convention

`pcb_review.v1`'s `repair_intents` currently have no MCP consumer: automatic repair inside generation
goes through `pcb_layout_feedback.v1`, and the two do not interoperate. Until a consumer is
implemented, the agent must translate a review's repair intent into generation tool calls according to
the table below, with no improvisation.

| `scope` / `operation` | Receiving stage (`pcb-generation`) | Entry point | Must carry |
|---|---|---|---|
| `net` / `reroute` | routing | `plan_pcb_negotiated_routes` → `route_pcb_workspace_negotiated` | The net's complete ordinary-signal pad group; existing copper enters the rip-up closure by exact UUID |
| `segment` / `reroute` | routing | `plan_pcb_signal_route` / `plan_pcb_multi_pad_route` and their workspace applies | Exact object IDs of the two pads or the multiple pads |
| `local_placement` / `move_footprint` | routing | `plan_pcb_local_displacement` → `repair_pcb_workspace_local_displacement` | Trust region, footprint UUID, pad groups of every incident net |
| `global_layout` / `move_footprint` | routing | `plan_pcb_joint_displacement` → `repair_pcb_workspace_joint_displacement` | Complete footprint UUID set and incident-net closure |
| `net` / `merge_collinear_tracks` | routing | `cleanup_pcb_workspace_track_overlaps` (dry-run first) | The net name from the review item; locked copper is untouched, and only collinear overlapping segments on the same net and layer are merged |
| `zone` / `zone_repair` | routing | `update_pcb_workspace_zone` (explicit `fill_zones` when needed) | Exact zone UUID |
| `segment`, `net` / `add_return_via` | routing | `plan_pcb_stitching_vias` (its L1 reference-plane transition targets) → `stitch_pcb_workspace_vias`; cite the plan’s unserved target ID for a manual return via (`add_via` of `apply_pcb_workspace_patch` under a justification, `references/routing.md` "Manual copper") | Legal via diameter/drill/layer span and its source; allowed only by a special profile or an explicitly sourced requirement, never triggered by a heuristic return-path preference |
| `adjust_rule`, `manual`, `requires_user_confirmation=true` | — | No automatic entry point | Goes into the confirmation queue; automatic application is forbidden |

Repairs that involve copper always go to the routing stage (`references/routing.md`): although
`local_placement` / `global_layout` move footprints, they are driven by routing failures and rebuild
the incident nets' copper in the same transaction, so they do not belong to placement. Only when the
candidate board has no incident copper at all does a pose-level repair go to the placement stage
(`references/placement.md`). Orchestration, freshness and
post-apply verification always belong exclusively to `pcb-generation`.

Freshness must be rechecked before translating: the `gate_result.input_hashes.board` the review is
bound to must still equal the current candidate hash, otherwise the intent has expired. The object IDs
in `targets` must rebind uniquely in the current `pcb_graph`; missing or ambiguous ones fail closed and
must not be fuzzy-matched by net name or region.

These mappings are a contract, not an implementation: a new consuming MCP tool must satisfy the
semantics of this table first, and only then extend it.

## Gate integrity

`required_checks` are owned by `check_registry.json` and are not decided by an agent-written
`review_inputs.json`; `gate_result.registry_hash` records that registry's hash. A check result with
`provider_mode="qualified"` counts toward coverage only when its `evidence_refs` point at an artifact
that really exists in staging and its `artifact_hash` matches that file's current hash.

When init has bound a schematic, the registry always contains `pcb.schematic.parity`,
`gate_result.input_hashes` gains `schematic` and `schematic_hierarchy`, and any change to the schematic
or any sub-sheet makes it `stale`. `drc.schematic_parity_count` is an optional new field (backward
compatible within v1); parity entries do not count toward `drc.error_count`/`warning_count`.

Every check result carries one of four statuses (`pass`, `fail`, `unknown`, `not_applicable`),
a `level` (`must`/`should`/`null`) and a `reason`; a required check blocks exactly when it is
`fail` or `unknown` at `must`, and `not_applicable` needs a reason. The report also carries
`triage`, the region ranking whose top regions are rendered for the model; it never changes the
gate.

The report schema stays `pcb_review.v1` with these fields required; the registry moved to
`pcb_review_check_registry.v2` and a v1 registry is rejected. Incompatible changes to gates, field
semantics or object identity bump the major version.
