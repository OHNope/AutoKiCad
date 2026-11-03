# Stage 5: Semantic Analysis and Provisional Binding

Enter with topology verification complete after the passed power-flag receipt and the interface
intent frozen in the requirements receipt. Exit with a fresh
`sch_semantic_analysis_handoff.v1` whose `coverage.readiness.schematic_ready=true`, bound to the
verified topology and required schematic evidence. `pcb_ready` is not an exit condition here.

## Sequence

1. Initialize `$sch-semantic-analysis` with `--mode generated`. Bind each of the six generated
   inputs explicitly with
   `semantic_bundle.py bind-input --staging <semantic-staging> --kind <kind> --artifact <path>`:
   `project_spec`, `parameter_results`, `connectivity_contract`, `source_refs`,
   `footprint_assignment`, and `placement_analysis_evidence`. No additional or guessed kind may
   substitute for one of them.
2. Run its deterministic `compile-generated` entry. It creates the direct `input_hashes`
   bindings and completes `object_refs.json` from the analysed snapshot: every placed symbol gets
   one row with ID `object.<reference>` (case kept, e.g. `object.C1`), so object refs are never
   hand-authored. A footprint row whose `object_ref_id` is not `object.<its reference>` is
   reported in `object_ref_convention_errors` and as the schematic blocker
   `semantic.object_ref_convention`; regenerate that footprint assignment rather than adding alias
   rows.
3. Consume the compiler's `compiled_scopes` and `gap_scopes`. Map only listed gaps onto
   `$sch-semantic-analysis`'s top-level anchor worker plan ([concurrency.md](concurrency.md)). Do
   not create separate semantic-category workers or re-recover a fresh generated source,
   footprint, block, interface, service relation, or placement fact that already compiled and
   uniquely rebound.
4. Require unique object binding and explicit schematic coverage for functional blocks,
   interfaces, service relations, footprint pin-pad contracts, required-pin intent, and
   source/footprint bindings. PCB-only mechanics remain in `pcb_blockers`.
   AI records only each block's kind, anchor kind and title in a `semantic_block_intent.v1`
   document; `semantic_bundle.py derive-blocks` (or `compile-generated --block-intent`) takes the
   members from the Stage 4 partition and derives the complete rigid scope from the current graph.
   The derived UUID set, not a symbol-only AI list, is the expected native group membership.
   Reject a cross-block wire conflict or an overlap between two derived scopes; never absorb
   remote same-name labels or an adjacent block. A failure remains in Stage 5 and never advances
   to presentation.
5. Compare the recovered top-level partition with the Stage 4 `placement_intent.block_id`
   partition; the two must group the same members. Report any difference as a Stage 4 defect
   together with the affected blocks; do not silently hand Stage 6 a partition its rows cannot
   express.
6. Keep the analysis-snapshot hash as provenance and the normalized topology fingerprint as the
   presentation freshness key. Do not treat the schematic hash in this provisional handoff as the
   final generation hash.
7. Resolve the interface intent into signal paths; never re-infer intent here. `compile-generated`
   copies `signal_intent.json` into the semantic staging. Write one `pcb_guidance.v3`
   `signal_paths[]` entry per intent signal, with the intent's `series_parts` as
   `series_elements` in order from the driver side (a direct signal declares
   `series_elements: []`). Every other two-pin passive between two non-power signal nets goes
   into `non_series_passives` with its reason. Differential pairs stay in
   `special_net_classification`. Then run
   `signal_paths.py check --staging <semantic-staging> --schematic <schematic>`;
   `pcb_placement.signal_paths` is `complete` only when the check passes, and the handoff cannot
   be `pcb_ready` before. On a conflict follow its `return_to`: `stage_4_topology` (reopen
   topology and redraw the declared series part) or `requirements` (revise `signal_intent.json`
   and rebuild from there). Never change a part's owner or rewrite the intent silently in Stage 5.
8. Publish in this order:
   1. Run `bundle.py attach-semantic --staging <generation-staging> --handoff <semantic-handoff> --explain`
      and require it to pass. Fix a `footprint_assignment.json:` error with
      `refresh_library_contract_artifacts`, rerun `compile-generated`, republish the semantic
      handoff so it binds the new hash, and explain again.
   2. Run `bundle.py validate-artifact --staging <staging>`, then call
      `validate_and_publish_semantic_handoff` with the `semantic_analysis` token. It completes
      `semantic_analysis` itself and advances to `presentation`; do not call
      `complete_schematic_generation_phase` afterwards.
   3. Do not run the mutating `attach-semantic` here: `finalize-and-publish` attaches the handoff
      in Stage 7.
9. Do not regenerate a second semantic manifest inside sch-generation.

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

## Existing handoff

When `validate_existing_semantic_handoff` reports `fresh` or `rebind_needed`, the circuit is
unchanged: do not rerun semantic recovery. Run `rebind_semantic_handoff` only for
`rebind_needed`; never edit the provisional handoff in place. `reanalysis_needed` (a
connectivity, net-name or part-field change, MPN included) returns to normal semantic analysis;
its `affected_object_refs` name the objects that changed.

Stop when a schematic-required scope is partial, blocked, stale, or `needs_user`. Missing
PCB-only mechanics such as board outline, final button location, stackup, antenna keepout geometry,
or a production MPN for a generic passive does not block schematic publication when recorded under
`pcb_blockers`. Such a handoff may remain globally `partial` while allowing generation
`candidate_ready` through `schematic_ready=true`; PCB generation later requires `pcb_ready=true`.
