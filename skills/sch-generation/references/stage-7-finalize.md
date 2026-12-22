# Stage 7: Evidence Closure, Verification, Publish, and Review

Enter with a passed presentation receipt and stable topology. Exit with one immutable generation
bundle, one independent review bundle/decision, and closed revision state when applicable.

## Evidence closure

1. The provisional handoff stays `fresh` through presentation and later ERC fixes
   (`freshness_basis: "field_projection"`). Do not call `rebind_semantic_handoff` or
   `bind-final` for a presentation edit; a circuit change classifies as `reanalysis_needed` and
   returns to Stage 5.
2. In `erc_static_roundtrip`, call `audit_generation_evidence_closure` with the workflow's handoff
   and the current phase token. Require a passed `evidence_closure_receipt.v1`. A schematic change
   in this phase (`add_no_connects_to_unused_pins`, `apply_safe_erc_fix`) only needs the closure
   audit and final verification re-run on the new bytes. Do not reopen `power_flags`.

## Final verification

Call `finalize_schematic_verification` with its default compact artifact-backed response, the
Stage 4 preparation receipt ID, the workflow's handoff path, and the closure receipt path. Never
pass an inline manifest. It reruns the complete connectivity manifest and PWR_FLAG policy, ERC
and waiver audit, static/library/grid/required-pin/presentation checks, save/re-read/netlist/remap
and KiCad round trip, the design rules, and handoff freshness on one snapshot.

The response is `success: true` when the verifier ran; the gate passed only when
`validation.verdict == "verified"`, with one `validation.checks` entry per generation check.

`design_rules_ok` fails while a design rule is violated or asks a question. Fix the drawing in Stage 4,
or record the answer in `schematic-rule-answers.json`
(`../../sch-review/references/design-rules.md`) and run the verifier again; the answers file is not
part of the schematic snapshot. Rules the program could not judge do not fail the check: `$sch-review`
settles them.

The verifier never repairs. A failure returns to the owning topology, semantic, or presentation
stage with one aggregate diagnostic and fresh workflow authority.

Do not call `roundtrip_schematic(response_profile=full)` before the final verifier. Use detailed
`roundtrip_schematic` only after a verifier failure whose bounded diagnostic preview cannot
identify the failing check.

For `revise`, run the before/after topology guard in
[resume-revise.md](resume-revise.md#topology-fingerprint).

## Bind and publish

1. Run `bundle.py validate-artifact --staging <staging>`, then call `bundle.py finalize-and-publish`
   once with the workflow's semantic handoff, the verification receipt, and the current
   `immutable_publish` phase token. Omit `--binding-receipt`: it binds the semantic objects to the
   final bytes itself and names any object that no longer binds uniquely. Its returned
   `terminal_receipt` is the sole successful workflow completion receipt; do not call
   `complete_schematic_generation_phase` after publish. Do not copy Stage 1–4 artifacts,
   hand-write generation checks, or resynchronize verification evidence.
2. Pass `--export-reports` unless the user asked to keep the report local: the published bundle
   lives under the hidden, Git-excluded `.kicad-auto/`, so without the export the user finds no
   output. The flag copies `generation_report.md` to `<project>/reports/<generation-id>/` and
   commits exactly that file. The result carries `project_root`, `git_branch`, `git_worktree`,
   and `exported_reports`.

## Independent review and closure

Invoke `$sch-review` with the published handoff and current schematic. The generation verification
and evidence-closure receipts may be supplied as hash-bound hints, but review independently checks
the current snapshot, netlist, ERC/static findings, and presentation evidence. Review writes a
separate bundle and decides `sch2pcb_allowed`; it never edits the immutable generation bundle. Ask
the user to update/save the PCB manually only after review allows it.

After review publishes, add its summary beside the exported report:
`bundle.py export-reports --project-root <root> --generation-id <gen-id> --review-id <review-id>`
writes `reports/<generation-id>/review_summary.md` and commits the exported files.

For `resume`/`revise`, close the revision workspace only after both generation and review publish.

## Final message to the user

End the run by telling the user where the output is, using the `project_root`, `git_branch` and
`git_worktree` that `finalize-and-publish`/`export-reports` printed:

- the absolute project path and the `.kicad_sch` path inside it;
- the branch, and when `git_worktree` is a separate worktree (for example under
  `.claude/worktrees/`), that the work is on that branch in that directory, not in their main
  checkout, so they can open or merge it;
- the exported report paths under `reports/<generation-id>/`, the generation ID and the review
  decision (`sch2pcb_allowed`).
