# Continuation and revision route

Use this route when a completed or paused schematic receives an additive request. The commands
(`resume.py inspect|start`, topology guard) are in [resume-revise.md](resume-revise.md). A Git commit is
the immutable baseline; do not copy the design into a separate directory solely to preserve it.

1. Inspect and classify the selected workflow. Record the base commit, current schematic hash,
   published handoff/receipt IDs, and the exact requested delta. Never infer a new workflow from
   the newest file or an unqualified staging directory.
2. Classify the delta: presentation-only; bounded additive topology; or regeneration. If the
   requested change can alter existing pin membership, power domains, named-net intent, component
   identity, or sheet structure, use `regenerate` and obtain the user's explicit authority.
3. Reuse only source, datasheet, symbol, and footprint evidence whose recorded hash still matches.
   Refresh only the stale evidence; do not repeat project-wide index acquisition or exhaustive
   analysis for unchanged objects.
4. For a bounded topology addition, reopen the owning topology phase, make one atomic semantic
   transaction, run delta-scoped connectivity/power/static checks, then prepare a fresh contract.
   A grid-recovery reflow is topology-preserving and belongs here when it repairs off-grid rigid
   geometry. Do not use presentation reflow as a substitute for electrical repair.
5. Run presentation only if the added objects or recovery changed readability. Otherwise preserve
   the existing presentation receipt and avoid a no-op reflow/lint cycle.
6. Rebind semantic objects after any presentation change. Finish with the normal evidence closure,
   final verification, immutable publish, and independent `$sch-review`.

If classification, base binding, or public API authority is uncertain, stop with the compact state
and exact missing contract. Do not do exploratory writes or replay unchanged full schemas.
