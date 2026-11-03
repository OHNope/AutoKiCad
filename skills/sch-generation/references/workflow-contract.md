# Workflow contract and recovery

Resolve one project root containing the target `.kicad_pro`; its `.kicad-auto/`, staging, reports,
and workflow state are project-scoped. Project initialization, preflight, staging and binding
follow [stage-1-bootstrap.md](stage-1-bootstrap.md) steps 4 and 7–8. Do not create placeholders or
touch sibling subprojects.

Before authoring or completing a phase, fetch `get_generation_phase_contract` in compact form and
read the full contract only when its content hash changes. It defines the allowed tool IDs,
required artifact schemas, and transition rules. A token rotates on every ordinary completion;
re-read affected schemas after rotation. Tool withdrawal is a gate, not an error to probe around.

Use producer-returned artifact bindings when available. Otherwise pass only `kind` and `path` to
completion so the server records SHA-256; supply a hash only as an explicit stale/tamper guard.
Every phase receipt has one producer, also named as `producer_api` in the phase contract:

| Phase | Artifact kind | Producer |
| --- | --- | --- |
| `requirements` | `requirements_receipt` | `build_requirements_receipt` (frozen copies of `project_spec.json` and `signal_intent.json`) |
| `source_mpn_evidence` | `source_mpn_evidence_receipt` | `validate_source_evidence_closure` with the phase token (passed closure only) |
| `library_contract` | `library_contract_receipt` | `build_footprint_assignment` |
| `topology_write` | `topology_write_receipt`, `topology_spec` | `build_topology_write_receipt` |

Never bind a working staging file such as `project_spec.json` or `source_refs.json` as a receipt.
The phase gate validates every artifact kind that has a registered content schema (the four
producer kinds above) against it, in addition to the path and SHA-256. For every other staging
artifact, run `bundle.py validate-artifact --staging <staging>` before the completion.

Every completion re-verifies the whole receipt chain, including the bytes of every artifact an
earlier phase bound. A bound artifact rewritten in place fails the next completion with
`workflow receipt chain is broken`; restore it, or reopen/refresh the phase that owns it. Never
edit a bound artifact after its phase completed.

The workflow records the kicad-auto build (`build.git_sha`) at begin. When a later process runs
different executed code, gated calls fail with `build_changed`; stop and report it, and continue
only after the user accepts the newer build, through
`resume_generation_workflow(acknowledge_build=<current build git SHA>)`. The earlier build stays
in `build_history`. A workflow with a pending Git checkpoint retries only that checkpoint first; a `complete`
workflow with one is accepted by `resume_generation_workflow` for exactly that retry
(`references/git-checkpoints.md`).

On interruption, call `inspect_and_classify_generation_state`. Resume `resumable` or
`diagnosis_required` state through `resume_generation_workflow`; treat `corrupt` as a hard stop.
Reopen topology only through its documented recovery route and use the fresh token. Refresh
library-contract artifacts after topology only with `refresh_library_contract_artifacts`; it
discards the semantic-analysis and later receipts and returns a fresh token. Never complete
`immutable_publish` with an ordinary phase API: `bundle.py finalize-and-publish` is its sole
terminal transition.
