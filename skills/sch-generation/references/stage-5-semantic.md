# Stage 5: Semantic Analysis and Provisional Binding

Enter with topology verification complete after the passed power-flag receipt and the interface
intent frozen in the requirements receipt. Exit with a fresh
`sch_semantic_analysis_handoff.v1` whose `coverage.readiness.schematic_ready=true`, bound to the
verified topology and required schematic evidence. This is the provisional semantic handoff;
`pcb_ready` is not an exit condition here and the handoff is rebound after presentation.

## Sequence

1. Initialize `$sch-semantic-analysis` with `--mode generated`. Bind every generated input
   explicitly before the semantic phase transition:
   `project_spec`, `parameter_results`, `connectivity_contract`, `source_refs`,
   `footprint_assignment`, and `placement_analysis_evidence`. Each binding uses
   `semantic_bundle.py bind-input --staging <semantic-staging> --kind <kind> --artifact <path>`;
   no additional or guessed kind may substitute for one of these six direct bindings.
2. Run its deterministic
   `compile-generated` entry over fresh Stage 2/3 source/MPN, topology, footprint, placement,
   object, constraint, and semantic artifacts. Before publication, require direct `input_hashes`
   bindings for `project_spec`, `parameter_results`, `connectivity_contract`, `source_refs`,
   `footprint_assignment`, and `placement_analysis_evidence`; `compile-generated` creates these
   direct bindings together with their `generation.*` provenance aliases.
   `compile-generated` also completes `object_refs.json` from the analysed schematic snapshot:
   every placed symbol gets one row with ID `object.<reference>` (case kept, e.g. `object.C1`),
   so object refs are never hand-authored. It reports any footprint row whose `object_ref_id` is
   not `object.<its reference>` in `object_ref_convention_errors` and as the schematic blocker
   `semantic.object_ref_convention`; regenerate that footprint assignment rather than adding alias
   rows, because bind-final, rebind and finalize all match objects by that exact ID.
3. Consume the compiler's `compiled_scopes` and `gap_scopes`. Map only listed gaps onto
   `$sch-semantic-analysis`'s top-level anchor worker plan. Reuse the shared `worker_dispatch.v1`
   lifecycle with `fork_turns="none"`, mandatory run records, ≤1 KB receipts, and hash-verified
   indexed JSON Pointer reads. Do not create separate semantic-category workers or re-recover a
   fresh generated source, footprint, block, interface, service relation, or placement fact that
   already compiled and uniquely rebound.
4. Require unique object binding and explicit schematic coverage for functional blocks,
   interfaces, service relations, footprint pin-pad contracts, required-pin intent, and
   source/footprint bindings. PCB-only mechanics remain in `pcb_blockers`.
   AI records only each block's kind, anchor kind and title in a `semantic_block_intent.v1`
   document; `semantic_bundle.py derive-blocks` (or `compile-generated --block-intent`) takes the
   members from the Stage 4 partition and derives the complete rigid scope from the current graph: directly attached local
   power/PWR_FLAG symbols, wire components, labels, junctions, no-connect markers, local text and
   existing frame graphics. The derived UUID set, not a symbol-only AI list, is the expected native
   group membership. Reject a cross-block wire conflict or an overlap between two derived scopes;
   never absorb remote same-name labels or an adjacent block. A failure remains in Stage 5 and
   never advances to presentation.
5. Compare the recovered top-level partition with the Stage 4 `placement_intent.block_id`
   partition. Stage 4 owes one block per primary anchor with subfunctions merged into their parent,
   so the two must group the same members. Report any difference as a Stage 4 defect together with
   the affected blocks; do not silently hand Stage 6 a partition its rows cannot express.
6. Keep the analysis-snapshot hash as provenance and the normalized topology fingerprint as the
   presentation freshness key. Do not treat the schematic hash in this provisional handoff as the
   final generation hash.
7. Publish in this order:
   1. Run generation
      `bundle.py attach-semantic --staging <generation-staging> --handoff <semantic-handoff> --explain`.
      Its read-only result must pass all six direct input bindings, topology/freshness, schema,
      placement-evidence closure and `footprint_assignment.json` content. It does not change
      staging. Fix a `footprint_assignment.json:` error with `refresh_library_contract_artifacts`
      (it rebinds the library_contract receipt in place), rerun `compile-generated`, republish
      the semantic handoff so it binds the new hash, and explain again.
   2. Then call `validate_and_publish_semantic_handoff` with the `semantic_analysis` token. It
      validates the handoff and its source-evidence closure, then completes `semantic_analysis`
      itself. That binds the handoff and the closure receipt, makes a Git checkpoint and advances
      the workflow to `presentation`. Do not call `complete_schematic_generation_phase`
      afterwards. The default response carries `gate_passed`, the next `phase` and
      `phase_token`, `semantic_handoff_receipt`, `source_evidence_closure_receipt`,
      `git_checkpoint` and closure `counts`; `response_profile="full"` adds the validated handoff,
      the closure and the workflow state.
   3. Do not run the mutating `attach-semantic` here. This handoff is provisional:
      `finalize-and-publish` attaches the rebound handoff in Stage 7.
8. Resolve the interface intent into signal paths; never re-infer intent here. `compile-generated`
   copies `signal_intent.json` into the semantic staging. Write one `pcb_guidance.v3`
   `signal_paths[]` entry per intent signal: `path_id`, `class`, `direction`, `driver`
   (unidirectional) or `host` (bidirectional) and `receivers` as pin aliases (`U1.27`), the
   intent's `series_parts` as `series_elements` in order from the driver side with each part's
   `driver_side_pin` (a direct signal declares `series_elements: []`), `branches` (pull-up,
   pull-down, test point), the `match_group` (`group_id`, `reference_path`, `window_mm`,
   `evidence_refs`) and `evidence_refs`. Every other two-pin passive between two non-power signal
   nets goes into `non_series_passives` with its reason. Differential pairs stay in
   `special_net_classification`. Then run
   `signal_paths.py check --staging <semantic-staging> --schematic <schematic>`: it fails on a
   path that does not resolve on the netlist and reports undeclared signals or passives as
   unknown. `pcb_placement.signal_paths` is `complete` only when the check passes, and the handoff
   cannot be `pcb_ready` before. When the check reports a conflict, follow its `return_to`:
   `stage_4_topology` (the netlist does not realise a declared series part: reopen topology and
   redraw it) or `requirements` (class, direction, placement or match window disagree with the
   intent: revise `signal_intent.json` and rebuild from there). Never change a part's owner or
   rewrite the intent silently in Stage 5.
9. Do not regenerate a second semantic manifest inside sch-generation.
10. After the attach mutation, run `bundle.py validate-artifact --staging <staging>` and fix every error
   before completing `semantic_analysis`.

## Request-time decisions

Every `project_spec.requirements[]` entry with a `decision_topic` and a `source_ref` is a user
decision already persisted in Stage 1 (see
[stage-1-bootstrap.md](stage-1-bootstrap.md#request-time-user-decisions)). Its `user_confirmation`
row is in the bound `source_refs.json`. Pass it to `$sch-semantic-analysis` as the answer; it must
not ask the user the same question again. For `connector_edge_access`, put the answer into the
`connector` object of every connector role record the sentence covers (`component_roles.json`),
with a `user_confirmed` source citing that row (`source_ref`, `reasoning`: the sentence). Ask
only about connectors the sentence does not cover, in the one batched question of the
`needs_user` records, and persist that answer the same way.

Fast-rebind branch: when `validate_existing_semantic_handoff` reports `rebind_needed`, or `fresh`
with `freshness_basis: "electrical_projection"` (a presentation-only edit), the circuit is
unchanged, so do not rerun semantic recovery. A `fresh` handoff needs nothing more: Stage 7
publication binds its objects to the final bytes. Run `rebind_semantic_handoff` only for
`rebind_needed`; never edit the provisional handoff in place. `reanalysis_needed` (a connectivity,
net-name or part-field change, MPN included) disables this branch and returns to normal semantic
analysis; its `affected_object_refs` name the objects that changed.

Stop when a schematic-required scope is partial, blocked, stale, or `needs_user`. Missing
PCB-only mechanics such as board outline, final button location, stackup, antenna keepout geometry,
or a production MPN for a generic passive does not block schematic publication when recorded under
`pcb_blockers`. Such a handoff may remain globally `partial` while allowing generation
`candidate_ready` through `schematic_ready=true`; PCB generation later requires `pcb_ready=true`.
