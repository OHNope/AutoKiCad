# PCB generation contracts

[中文](README.zh-CN.md)

This directory holds the executable contracts of `pcb generation`.

- `adapter-contract.md`: KiCad mutation, round-trip, object rebinding and publication boundaries.
- `schemas/common.v1.schema.json`: shared artifact, object reference and hash definitions.
- `schemas/pcb_graph.v1.schema.json`: PCB file facts, role-separated footprint envelopes, exact polygons, state and provenance.
- `schemas/pcb_generation_input.v2.schema.json`: the generation input closure, plus the placement-facing
  board boundary, required components, component-local geometry, source pose, netlist, safe-center
  hints, rotation codes, resolved placement constraints and previous checker context.
- `schemas/power_tree.v1.schema.json`: direction-aware source/sink rails, decoupling ownership,
  independent same-voltage domains, evidence, and forbidden bridges. It is carried optionally by
  `pcb_generation_input.v2` and must be validated before placement or routing consumes power nets.
- `schemas/netclass.v1.schema.json`: netclasses and the provenance of their fields.
- `schemas/placement_candidate.v1.schema.json`: placement candidates and legalization results.
- `schemas/placement_receipt.v2.schema.json`: the compact conversational receipt of placement; the full candidate, constraints, acceptance and DRC are read only through an artifact ref + JSON Pointer.
- `schemas/placement_constraints.v1.schema.json`: UUID/evidence-backed antenna edge, relative placement,
  functional block and semantic compiler diagnostics; the workspace additionally stores a hash-bound `placement-constraints.json`.
- `schemas/pcb_board_constraints.v1.schema.json`: the Edge.Cuts outer contour used by routing (which may be generated after routing is complete),
  cutouts, keepouts, antenna/semantic keep-out areas and non-relaxable board-edge copper clearance; without an outline a bounded pre-board search window is used,
  and the workspace additionally stores a hash-bound `board_constraints.json`.
- `schemas/routing_context.v1.schema.json`: structured-first routing context.
- `schemas/route_candidate.v1.schema.json`: route geometry, rules, metrics and search results.
- `schemas/pcb_layout_feedback.v1.schema.json`: local layout repair input compiled from coarse planning's channel overflow, pad escape and blocking
  clusters (clusters of over-used cells, with the footprints that enclose them).
- `schemas/pcb_local_displacement_plan.v1.schema.json`: trust-region footprint displacement,
  incident-net copper closure and reroute input for the affected ordinary nets.
- `schemas/pcb_joint_displacement_plan.v1.schema.json`: joint multi-footprint translation, rotation and position-swap candidates.
- `schemas/pcb_placement_repair_loop.v1.schema.json`: congestion-driven multi-round displacement,
  blocking-cluster escalation, no-improvement judgement and best-snapshot rollback results.
- `schemas/style_profile.v1.schema.json`: a versioned design-intent profile; it accepts only bounded factors
  registered in `routing_factor_registry.v1`, and hard constraints are not allowed in it.
- `schemas/pcb_route_quality.v1.schema.json`: whole-board metrics, scoring items and
  review reasons with `maps_to` factor mappings for a routed candidate.
- `schemas/pcb_diff_pair_quality.v1.schema.json`: differential pair identification tiers (declared / netclass /
  name_convention), excluded power/plane nets and why, skew, coupled and uncoupled lengths, spacing statistics, via/layer/bend
  symmetry, and review items that only a declared tolerance can block on.
- `schemas/special_routing_profile.v1.schema.json`: source-bound constraints for differential, length-matched, impedance, RF, clock, sensitive analog and high-current
  routing.
- `schemas/special_routing_profile.v2.schema.json`: on top of the v1 dedicated constraints, declares
  one-to-one `pair_nodes` and N-1 matching `pair_legs` for multi-pad differential pairs, and `pair_ends` (the two nodes length and skew are measured between; required when the legs branch); an optional `topology` block further declares
  `fanout_waypoints`, `layer_handoffs`, `via_reservations`, `route_waypoints` and per-leg layer constraints;
  `route_waypoints` support `hard`/`hint`/`candidate`, and the topology search keeps at most 3 successful candidates;
  `coupled_regions`/`escape_regions` unify the coupled-range semantics of planner and evaluator. With this block enabled, fanout, via sites
  and the layered trunk are searched jointly as one candidate state, with bounded backtracking over earlier candidates when a later leg fails. Topology layer fields may use any
  non-plane signal copper layer on the board (including inner layers); plane layers are rejected with `PlaneLayerReservedError`, and the layers at the two ends of a via reservation determine the via class.
  A hop that is feasible only at neck width narrows to `minimum_track_width_mm` only inside the escape area (`escape_regions` and the `escape_radius_mm` of the pair's own pads);
  outside it is re-solved at full width, and reported in `routing.necked_spans`.
- `schemas/pcb_postfill_analysis.v2.schema.json`: filled polygon, island, copper neck, pad coverage and sampled return path evidence.
- `schemas/pcb_generation_workspace_status.v1.schema.json`: workspace freshness, resume, checkpoint and publication status.
- `schemas/sch_review_gate_override.v3.schema.json`: the user's confirmation record for an exact-hash schematic/review; it overrides only the preflight gap of `semantic.design_intent` (a worker result of failed/partial/unknown, or an explicit skip by the user via `decline-preflight`), `scope.semantic_gaps` lists them item by item, `reason` keeps the user's words verbatim, and the original review is not modified. `inputs.equivalence_basis` records whether the review and the current schematic are byte-identical (`exact`), have equivalent worker inputs (`field_projection`), or differ only by added mechanical parts with no net connections (`mechanical_additions`) or revised fields on existing pinless parts (`mechanical_revisions`).
- `schemas/pcb_manual_copper_justification.v2.schema.json` records typed evidence bound to the region and nets. Routing intents cite a failed/partial plan or a current check or review finding. Return/stitching via intents require an unmet stitching target and admit only vias. Patches lock the copper. `list_pcb_manual_copper` reports live geometry and missing object IDs.
- `schemas/graph_patch.v1.schema.json`: controlled mutation intent.
- `schemas/patch_receipt.v3.schema.json`: workspace transaction receipt; states the base snapshot, preconditions, affected objects, risks and required rechecks.
- `schemas/pcb_layout_plan.v1.schema.json`: hash-bound placement plan; apply only validates parameters/hashes and replays the operations.
- `schemas/pcb_generation_operation.v1.schema.json`: durable operation status, progress, timeout/cancel and abort receipt.
- `schemas/pcb_generation_artifact_list.v1.schema.json` / `schemas/pcb_generation_artifact_read.v1.schema.json`: scoped artifact inventory and JSON Pointer read envelope.
- `schemas/board_snapshot.v1.schema.json`: immutable board checkpoint.
- `schemas/pcb_generation_bundle.v2.schema.json`: the generation publication bundle and gate.

A PCB generation placement apply must pass the `plan_id`, `expected_base_board_sha256` and
`expected_constraints_sha256` produced by the dry run; when the plan or a hash is missing, the apply
must not be reinterpreted as a new legalization. The workspace manifest binds the `pcb_layout_plan.v1`
by hash; after reading the plan, apply also checks that binding and fails closed if the plan file was
replaced or edited. Every JSON artifact in the workspace is read with bounds through
`list_pcb_generation_artifacts` / `read_pcb_generation_artifact` by
`artifact_id + JSON Pointer + max_items`; a compact receipt keeps at least the artifact id, schema
version, hash and workspace-relative path. When `checkpoint_pcb_generation_workspace` has no hash-bound
review evidence, it sets `review_vector_status` to `unknown` and uses null for the counts, never all
zeros to stand for "not yet checked".

These schemas are currently fixed at major version v1. Fields the implementation does not yet depend
on may be added as optional in a minor version; incompatible changes to object identity, gates, field
semantics or mutation operations must bump the major version.
