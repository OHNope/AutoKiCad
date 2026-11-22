# Stage 6: Presentation Transaction, Lint, and Coverage

Enter with a fresh semantic handoff and presentation token. Exit with unchanged topology plus a
passed presentation receipt, lint hard constraints, and semantic presentation coverage.

## Boundary

Presentation is a topology-preserving stage. Stage 4 already owns pin-side placement, short local
wires, boundary labels, standard power symbols, and NC closure; Stage 6 treats them as frozen and
must not recreate or normalize them. Its ordinary writes are rigid whole-block movement, visible
field placement, group/frame/title materialization, and lint/render verification. Do not use it to
recover semantic intent, place individual dependent symbols, create or replace boundary labels,
add power symbols, or invent connectivity; a topology change reopens `topology_write`. A poorly
placed part is a Stage 4 defect, not permission to relayout that symbol here.

## Sequence

1. Resolve the already-persisted semantic block scope and anchor ownership; do not recover or
   redefine membership here. Only top-level blocks with a real IC/module, power-converter, or
   external-interface anchor become peer groups/frames. A user-requested test-point block is an
   exception only when Stage 4 placed its test points in one compact, non-overlapping region;
   never frame dispersed test points with their whole-sheet bounding box (keep them individually
   owned or merge them into the relevant interface block). If a top-level block's members are
   spread across unrelated regions, report the Stage 4 / semantic partition defect instead of
   treating a whole-sheet reflow as presentation work.
2. Perform any required rigid whole-block movement through its topology-preserving block API
   before compiling. Symbol-by-symbol placement is not a Stage 6 fallback.
3. Call `compile_semantic_presentation_transaction` once. Check the returned group and coverage counts. Read the returned artifact with the schematic directory as `workspace_path` and `read_pcb_generation_artifact` for top-level groups, readable
   final members (`R1`, `C1`, `U1`, and scoped aliases for non-symbol objects), subfunction
   `merge_into_parent` policy, single transaction, and coverage preview. Do not hand-assemble
   group members, enumerate helper objects (wires, labels, junctions, NCs, power symbols), or
   reconstruct or copy UUIDs into the conversation; the compiler resolves the complete rigid
   scope. A boundary conflict or derived-scope overlap is a stop, not an excuse to absorb a
   neighboring block. Do not create groups through per-block calls or multiple presentation
   transactions. Existing groups change only through compiler-emitted `replace_group_members` /
   `remove_group` with their complete `expected_members` precondition.
4. An `operation_count` of zero means nothing to apply. Otherwise pass its `plan_id` with the
   unchanged phase token to `apply_presentation_transaction`, first `dry_run=true`, then once
   `dry_run=false`. Frames are fitted to the real symbol graphics, fields, pin names and label
   text, with the title in its own band; a clipping frame is refit through `set_graphic_geometry`
   (artifact pointer `/frame_refits`). When `frame_conflicts_count` is positive, `/frame_conflicts` names fitted frames closer than 5.08 mm, which
   need a whole-block move before the transaction, not a bigger frame; `/frame_conflict_moves/moves` gives
   a `move_schematic_block` `delta` per block; when `cleared` is true they clear all of them at
   once, so apply those moves and compile once more. Never make one giant
   overlapping rectangle. Require the transaction's topology fingerprint match and stop on any
   mismatch.
5. Run `run_schematic_presentation_lint` after the bounded batch. Summary previews eight findings. Request `response_profile="full"` for the complete per-code listing. Hard geometry findings block
   `presentation_ok`; the score and the spatial findings (`frame_crosses_symbol`,
   `frame_crosses_text`, `frame_spacing`, `symbol_body_overlap`, `wire_through_symbol_body`,
   `text_overlap`, `text_over_symbol_body`) are advisory: they may trigger one bounded
   improvement pass but never block `candidate_ready` or justify changing connectivity. Fix a
   field finding with `autoplace_schematic_fields` scoped by `references` or `block_id`, not a
   whole-sheet pass, then recompile so frames refit around the fields. Re-read field positions
   afterwards; a successful command is not overlap proof.
6. Local geometry repair, only when lint exposes a bounded defect in existing local wires/labels:
   - `apply_topology_preserving_local_routing_transaction`, once for the selected block scope: dry
     run against one expected snapshot, then apply its `plan_id`. It is the only generation-phase
     API that reconstructs local wires/labels, and the only route for an existing diagonal wire.
     Keep each local wire to zero, one or two bends; more bends are a reported routing conflict,
     not accepted merely because the path is connected.
   - The advisory `label_only_local_net` (same-name labels inside one framed block) goes to
     `join_block_local_labels` with `{block_members, net}` requests, before or after the
     presentation transaction. A request it cannot route keeps its labels; that is accepted, not a
     blocker. Apply only the requests it joined, and never raise `max_route_mm` into long
     cross-block runs or to compensate for a part placed far from its pin (a Stage 4 matter for
     `place_block_attached_parts`).
7. Render the whole sheet and changed regions. Repair only the bounded problem region when safe.
8. The pre-presentation handoff stays fresh by its electrical projection; do not rebind it for a
   presentation edit (see [stage-7-finalize.md](stage-7-finalize.md#evidence-closure)).
9. Run `bundle.py validate-artifact --staging <staging>`, then `validate_semantic_presentation_coverage`
   for every owned model alias, before completing `presentation`.

If deterministic tools cannot move a rigid block or reconstruct one bounded local wire/label scope
while preserving topology, publish the verified subset with `presentation_capability_gap`; never
simulate completion with extra labels, power symbols, per-symbol movement, or raw graphics.

## Visible-frame proof

Native KiCad `group` objects alone do not make semantic frames complete. The compiler must emit
the `add_rectangle` operation for every top-level block. After applying it, read the schematic
graph and require one top-level KiCad `rectangle` per framed top-level block, with the rectangle
and its title recorded as members of that block's native group. Render the sheet to confirm the
lines are visible without selecting a group. A rectangle inside a symbol library definition, a
group-only block, or a rectangle hidden by a fill/visibility setting does not satisfy this rule.
Every frame and placed object must lie inside the drawing page; when the extent outgrows the page,
apply the compiler's prepended `set_paper` operation with the transaction rather than editing the
page size by hand.

## Fields and layout preferences

- Show Reference and Value unless a project policy says otherwise. Keep Manufacturer, MPN,
  Datasheet, sourcing IDs, and provenance fields persisted but hidden.
- Run field auto-placement after any rigid whole-block movement and after the optional
  local-routing transaction.
- Typical ordering is input/protection on the left, regulation below or downstream, controller in
  the center, reset/boot adjacent to its pins, and expansion on the right. This is a preference,
  not an electrical rule.
- Milestone-validated writers keep the complete KiCad ERC, static and lint reports in the file at
  `checks.full_report.path`.
