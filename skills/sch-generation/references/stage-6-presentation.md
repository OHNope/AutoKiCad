# Stage 6: Presentation Transaction, Lint, and Coverage

Enter with a fresh semantic handoff and presentation token. Exit with unchanged topology plus a
passed presentation receipt, lint hard constraints, and semantic presentation coverage.

## Sequence

1. Resolve the already-persisted semantic block scope and anchor ownership. Only top-level blocks
   with a real IC/module, power-converter, or external-interface anchor may become peer
   groups/frames. A user-requested test-point block is an exception only when Stage 4 has placed
   its test points in one compact, non-overlapping region; a dispersed collection of test points
   must not be framed by its whole-sheet bounding box. Do not recover or redefine membership in
   this stage.
   Stage 4 laid out one row region per top-level anchor block, so each group's members are already
   contiguous. If a top-level block's members are spread across unrelated regions, the Stage 4
   block model and the semantic partition disagree: report that defect instead of treating a
   whole-sheet reflow as ordinary presentation work.
2. Treat the Stage 4 pin-side placement, local routing, boundary labels, power symbols, and NCs as
   frozen topology/presentation input. Stage 6 must not recreate or normalize those objects.
3. Call `compile_semantic_presentation_transaction` once. Consume its top-level groups, readable
   final members (`R1`, `C1`, `U1`, and scoped aliases for non-symbol objects), subfunction
   `merge_into_parent` policy, single transaction, and coverage preview; do not hand-assemble group
   members or translate semantic object refs into UUIDs. The compiled
   transaction must resolve the complete rigid scope automatically from each logical core-member
   declaration, then create/materialize all top-level native groups and their persistent visible
   KiCad rectangle/title frames. The resulting native group includes directly attached local
   wires, labels, junctions, no-connects and power/PWR_FLAG symbols; the AI must not enumerate
   those helper objects one by one. A boundary conflict or derived-scope overlap is a stop, not an
   excuse to absorb a neighboring block. A native group remains the
   machine-readable membership record; it is never the sole visual representation of a semantic
   block. Perform any required
   rigid whole-block movement through its topology-preserving block API before freezing the
   transaction snapshot. Do not create groups through per-block calls or multiple presentation
   transactions. Symbol-by-symbol placement is not a Stage 6 fallback.
   Existing groups are updated only through compiler-emitted `replace_group_members` with a
   complete `expected_members` CAS precondition. A deliberately retired group is removed through
   `remove_group` with the same model-facing group/member-set CAS. The normal model form accepts
   component references such as `U1` and readable scoped aliases for wires, labels, and graphics;
   legacy exact UUID strings or UUID-bearing `mcp_ref` objects remain accepted for compatibility but
   must not be reconstructed or copied into the conversation.
4. If visual lint exposes a bounded existing local-wire/label geometry defect, use
   `apply_topology_preserving_local_routing_transaction` once for that selected block scope. It is
   the only generation-phase API allowed to reconstruct local wires/labels; it keeps every symbol
   fixed and excludes power, boundary, and cross-block nets. Dry-run the semantic scope against
   one expected snapshot SHA-256, then apply its returned `plan_id`. The one exception is the advisory
   `label_only_local_net` finding (same-name labels inside one framed block):
   `join_block_local_labels` takes `{block_members, net}` requests, draws the joining wires
   itself, keeps exactly one label and fails closed on any netlist change; dry-run for a
   `plan_id`, then apply by that `plan_id`. It may run before or after the presentation
   transaction: the same batch moves deleted labels/stubs out of, and the new wires/junctions into,
   the native group that holds `block_members`, so coverage stays complete without a recompile. The join tool is the connection decision: a request
   it cannot route (no collision-free path, or over `max_route_mm`) keeps its labels. That is an
   accepted result, not a blocker. Apply only the requests it joined, without raising
   `max_route_mm` into long cross-block runs.
   The join tool only draws wires; it never moves a part. A part placed far from the pin it
   serves is a Stage 4 placement matter for `place_block_attached_parts`, not a reason to raise
   `max_route_mm` here.
5. `compile_semantic_presentation_transaction` always returns `transaction.operations`; an empty
   list means nothing to apply and carries no `plan_id`. Otherwise pass its `plan_id` with the
   unchanged phase token to `apply_presentation_transaction`: first `dry_run=true`, then once
   with `dry_run=false`. Do not resend the operations or a snapshot; the plan is bound to the
   snapshot it was compiled on.
   Frames are fitted to the real symbol graphics, visible fields, pin names and label text, with
   the title in its own band. An existing frame that clips its content is refit through
   `set_graphic_geometry` (listed in `frame_refits`); `frame_conflicts` names fitted frames closer
   than 5.08 mm, which need a whole-block reflow before the transaction, not a bigger frame.
   Require the transaction's
   authoritative topology fingerprint match and stop on any mismatch.
6. Run presentation lint after the bounded batch. Hard geometry findings block
   `presentation_ok`; score and the spatial findings (`frame_crosses_symbol`,
   `frame_crosses_text`, `frame_spacing`, `symbol_body_overlap`, `wire_through_symbol_body`,
   `text_overlap`, `text_over_symbol_body`) remain advisory. Fix a field finding with
   `autoplace_schematic_fields` scoped by `references` or `block_id`, not a whole-sheet pass that
   disturbs regions that were already clean; then recompile so frames refit around the fields.
7. Materialize native groups from complete rigid scope, not symbol-only membership. Require
   semantic presentation coverage for every owned model alias; the UUID/mcp_ref binding remains
   backend evidence and is not a model selector.
8. Render the whole sheet and changed regions. Repair only the bounded problem region when safe.
9. Treat the semantic handoff as provisional until the next stage. Presentation changes alter the
   schematic byte hash even when the normalized topology fingerprint is unchanged; do not pass the
   pre-presentation handoff to final verification or publish.
10. Run `bundle.py validate-artifact --staging <staging>` before completing `presentation`.

## Visible-frame proof

Do not report semantic frames as complete merely because native KiCad `group` objects exist.
The compiler must emit the public `add_rectangle` presentation operation (or a transaction that
contains that operation) for every top-level block.  After applying it, read the schematic graph
and require one top-level KiCad `rectangle` graphic per framed top-level block, with the rectangle
and its title recorded as members of that block's native group.  Render the sheet to confirm that
the lines are visible without selecting a group.  A rectangle inside a symbol library definition,
a group-only block, or a rectangle hidden by a fill/visibility setting does not satisfy this rule.
Every frame and placed object must also lie inside the drawing page. When the extent outgrows the
current page, the compiler prepends a `set_paper` operation (smallest landscape ISO size that fits,
A4–A0); apply it with the transaction rather than editing the page size by hand.

Use `presentation.md` for the frozen-topology boundary, fields, whole-block movement, the exceptional
local-routing transaction, group/frame, and readability rules. If deterministic tools cannot
preserve topology, publish the verified subset with `presentation_capability_gap`; never simulate
completion with extra labels, power symbols, per-symbol movement, or raw graphics.
