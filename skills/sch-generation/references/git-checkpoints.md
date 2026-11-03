# Git Checkpoints and Rollback

Treat Git commits as the rollback boundary for a successful schematic-generation stage.

## Initialization

For every new project, call `initialize_kicad_project`. It creates a Git repository only when the
project root is not already inside one, and commits `chore: initialize KiCad project` after the
valid `.kicad_pro` exists. A subproject may instead use an enclosing monorepo: the initializer
reports that repository root and the subproject-relative scope without creating a nested
repository, and commits the same baseline there with `git commit --only` on exactly the
`.kicad_pro` and `.kicad_pcb` it created (`git.checkpoint.paths`). Other files in the directory
and anything already staged in the parent repository stay uncommitted.
For an existing project outside any repository, call `initialize_project_git_repository` before
starting the workflow. Stop if the response does not contain either a newly committed baseline or
an existing `HEAD` checkpoint. Never use that initializer to commit pre-existing uncommitted work
in a project that already has a repository.

## Automatic stage commits

Every successful `complete_schematic_generation_phase`, `commit_connectivity_gate`,
`close_power_flags`, `validate_and_publish_semantic_handoff`, and
`finalize_schematic_verification` creates a local checkpoint using the target project's
repository-relative pathspec; it never stages a sibling subproject. A checkpoint fails closed when
unrelated staged changes already exist in the parent repository. The phase completion is final: a
failed checkpoint never undoes it. The response carries
`git_checkpoint: {committed: false, pending: true, phase, reason}` and the workflow records
`checkpoint_pending`. Only the checkpoint is retried, at two points:

1. the next governed call retries it first; on success it clears the pending record and proceeds,
   on failure it refuses with `error_code: "checkpoint_pending"` and does nothing else;
2. `resume_generation_workflow` retries it too. On a `complete` workflow (bundle publication is
   usually the last step) that is all it does: no token rotation, no other state change. On an
   active or diagnosis workflow it then revalidates and rotates the token as usual.

Fix the cause (unrelated staged changes, a missing identity) and retry through either point. Never
let workers write the schematic to manufacture their own commits.

Commit messages per phase, for finding a rollback target:

- `requirements`: `sch: confirm requirements`
- `source_mpn_evidence`: `sch: confirm component selection`
- `library_contract`: `sch: resolve symbols and footprints`
- `topology_write`: `sch: add schematic symbols and topology`
- `connectivity_contract`: `sch: verify schematic connectivity`
- `power_flags`: `sch: validate power flags`
- `semantic_analysis`: `sch: publish semantic analysis`
- `presentation`: `sch: complete schematic presentation`
- `erc_static_roundtrip`: `sch: verify ERC and round-trip`
- `immutable_publish`: `sch: publish schematic handoff`

## Rollback

Only roll back after the user explicitly requests it. Inspect the checkpoint history, identify the
target commit and state the affected later work. In a local unpublished project, reset the project
to that commit. If the history has been shared, use a revert commit instead. After rollback,
revalidate the workflow state and resume only from a fresh phase token; never reuse receipts or
tokens from the abandoned history.

Do not use project-history reset as an ordinary phase rollback: history reset fails closed while
an active unpublished generation workflow exists. Reopen and repair that workflow instead.
