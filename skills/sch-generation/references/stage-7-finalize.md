# Stage 7: Evidence Closure, Verification, Publish, and Review

Enter with a passed presentation receipt and stable topology. Exit with one immutable generation
bundle, one independent review bundle/decision, and closed revision state when applicable.

## Evidence closure

1. The provisional handoff stays `fresh` through presentation and later ERC fixes
   (`freshness_basis: "electrical_projection"`): the projection proves the analysed circuit is the
   one on disk, and every reader binds its objects to the current snapshot itself. Do not call
   `rebind_semantic_handoff` or `bind-final` for a presentation edit; a circuit change classifies as
   `reanalysis_needed` and returns to Stage 5.
2. In `erc_static_roundtrip`, call `audit_generation_evidence_closure` with the workflow's handoff
   and the current phase token. Require a passed `evidence_closure_receipt.v1`; it hashes the
   current schematic, the handoff, all semantic artifact files, workflow receipt outputs, source
   evidence, and confirmation projection. A schematic change in this phase
   (`add_no_connects_to_unused_pins`, `apply_safe_erc_fix`) only needs the closure audit and final
   verification re-run on the new bytes. Do not reopen `power_flags`.

## Final verification

In the normal `erc_static_roundtrip` phase, call `finalize_schematic_verification` with its default
compact artifact-backed response, the Stage 4 preparation receipt ID, the workflow's handoff path,
and the closure receipt path. Never pass an inline manifest. On one snapshot it must rerun:

- the complete typed connectivity manifest and PWR_FLAG policy;
- project ERC suppression/waiver audit and KiCad CLI ERC;
- static integrity, library/footprint, grid, required-pin, and presentation checks;
- save/re-read/parse/netlist/object-remap and KiCad round-trip;
- final semantic-handoff freshness and unchanged topology fingerprint.

The response is `success: true` when the verifier ran; whether the gate passed is
`validation.verdict == "verified"`, with one `validation.checks` entry per generation check. The
persisted `verification_receipt` keeps its single `gate_passed` verdict.

The verifier never repairs. A failure returns to the owning topology, semantic, or presentation
stage with one aggregate diagnostic and fresh workflow authority.

Do not call `roundtrip_schematic(response_profile=full)` before the final verifier. The verifier's
receipt already closes ERC, static, presentation, remap and round-trip evidence. Use detailed
`roundtrip_schematic` only after a verifier failure when its bounded diagnostic preview cannot
identify the failing check; normal success must not return the complete graph or netlist.

Store disk snapshot hash, CLI ERC result, library result, GUI reload state, and GUI diagnostics
separately. Without reload/reopen evidence for the exact disk hash, GUI diagnostics are `unknown`.
ERC clean does not prove protocol roles, source evidence, parameter correctness, footprint
correctness, semantic coverage, or presentation.

For `revise`, verify the before/after normalized topology fingerprint using the documented resume
and topology-guard commands. Component, per-net pin-set, NC-set, rename, possible-open, or
possible-short differences block a presentation-only revision even when ERC is clean.

## Bind and publish

1. On the normal `candidate_ready` path, call `bundle.py finalize-and-publish` once with the
   workflow's semantic handoff, the verification receipt, and the current `immutable_publish` phase
   token. Omit `--binding-receipt`: it binds the semantic objects to the final bytes itself and
   names any object that no longer binds uniquely. It
   retains the individual receipts, performs attach/finalize/validate internally, and atomically
   publishes the immutable bundle. The individual attach/finalize/publish commands remain diagnostic
   entry points. Treat its returned `terminal_receipt` as the sole successful
   workflow completion receipt; do not call `complete_schematic_generation_phase` after publish.
   Run `bundle.py validate-artifact --staging <staging>` first; finalize-and-publish adds the cross-artifact
   closure on top. Do not copy Stage 1--4 artifacts, hand-write generation checks, or
   resynchronize verification evidence.
2. Pass `--export-reports` unless the user asked to keep the report local. The published bundle
   lives under `.kicad-auto/`, which is hidden and Git-excluded, so without the export the user
   finds no output in the project. The flag copies `generation_report.md` to
   `<project>/reports/<generation-id>/` and commits exactly that file. The result always carries
   `project_root` (absolute), `git_branch` and `git_worktree`, and `exported_reports` when exported.

Read `handoff.md` for artifact closure, state definitions, and supported CLI entry points.

## Independent review and closure

Invoke `$sch-review` with the published handoff and current schematic. The generation verification
and evidence-closure receipts may be supplied as hash-bound hints, but review independently checks
the current snapshot, netlist, ERC/static findings, and presentation evidence. Review writes a
separate bundle and decides `sch2pcb_allowed`; it never edits the immutable generation bundle. Do
not call an MCP `sch2pcb` tool. Ask the user to update/save the PCB manually only after review allows
it.

After review publishes, add its summary beside the exported report:
`bundle.py export-reports --project-root <root> --generation-id <gen-id> --review-id <review-id>`
writes `reports/<generation-id>/review_summary.md` (gate, `sch2pcb_allowed`, blocking items, open
confirmations, residual risks) from that review's `sch_review.json` and commits the exported files.

## Final message to the user

End the run by telling the user where the output is, using the `project_root`, `git_branch` and
`git_worktree` that `finalize-and-publish`/`export-reports` printed:

- the absolute project path and the `.kicad_sch` path inside it;
- the branch, and when `git_worktree` is a separate worktree (for example under
  `.claude/worktrees/`), that the work is on that branch in that directory, not in their main
  checkout, so they can open or merge it;
- the exported report paths under `reports/<generation-id>/`, the generation ID and the review
  decision (`sch2pcb_allowed`).

For `resume`/`revise`, close the revision workspace only after both generation and review publish.
