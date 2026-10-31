# Multiple Subprojects in One Repository

Use this route when one hardware repository contains more than one independently generated KiCad
design.

## Isolation boundary

Choose one directory as the subproject root before creating a workflow. It must contain that
subproject's `.kicad_pro` and all of its KiCad outputs. The subproject owns a private
`.kicad-auto/` tree, including `state.json`, `staging/`, `generations/`, `reviews/`, workspaces,
confirmations, and reports. A generation ID, workflow token, staging path, or published handoff
never crosses from one subproject root to another.

The parent repository may carry documentation and shared non-generated assets, but it is not a
KiCad workflow root. Never repair, reset, clean, move, or reuse a sibling's `.kicad-auto/` state to
unblock the selected subproject.

## Branch lifecycle

For a new functional subproject, begin from the current integration branch and create a dedicated
branch named exactly `<subproject-slug>` (for example `main-board`). Never prefix it with an agent
or tool name such as `codex/` or `claude/`. Do not repurpose an existing branch whose subproject root,
requirements, or active workflow differs. The selected child directory and branch name form a
single binding for the run; carry both in the orchestration record without inventing fields in a
typed generation artifact.

Work only inside the selected child directory. The Git checkpoint implementation stages that
directory's repository-relative pathspec and fails when another child already has staged changes;
uncommitted sibling changes remain untouched. A branch does not make a corrupt workflow safe: if
the selected child's state is `corrupt`, stop and recover it or create a genuinely new child
project rather than copying its control-plane artifacts.

## Merge admission

Merge a subproject branch into the integration branch only after all of the following hold:

1. The child has no active or corrupt generation/review workflow and its publish/review receipts
   are fresh for the current KiCad snapshot.
2. The required schematic gate is passed, including ERC, round-trip, source/evidence closure, and
   independent review when that workflow requires it.
3. `git status` has no staged or unstaged changes outside the intended child directory, and the
   merge result contains no control-plane files from a different child.
4. The user has requested or accepted the merge for that reviewed result.

Use the normal Git merge/review process; do not fast-forward, reset, or delete branches merely to
make a workflow look clean. A merge conflict involving generated KiCad files requires a fresh
parse, netlist, ERC, and review on the resolved merge commit.
