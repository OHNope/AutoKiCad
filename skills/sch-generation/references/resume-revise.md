# Resume, Revise, and Recovery

Use this route for an existing `.kicad-auto` project: `resume`, `revise`, an additive request on a
completed or paused schematic, or a recovery decision. A Git commit is the immutable baseline; do
not copy the design into a separate directory solely to preserve it.

## Session startup

```bash
python3 scripts/resume.py inspect --project-root <root> [--netlist <current.net>]
```

Inspect `.kicad-auto/state.json`, the active handoff, current schematic hash, revision workspaces,
staging bundles, confirmations, and reviews. Record the base commit, current schematic hash,
published handoff/receipt IDs, and the exact requested delta. Never infer a workflow from the
newest file or an unqualified staging directory. Stop on ambiguous active state or unsafe paths.

For a new revision, generate a fresh KiCad netlist and run:

```bash
python3 scripts/resume.py start --project-root <root> --mode revise \
  --objective "Improve presentation without topology changes" --netlist <current.net>
```

The workspace lives under `.kicad-auto/workspaces/revision-<id>/resume.json`; published generation
bundles remain immutable. Use `resume.py checkpoint` after meaningful steps and `close` only after
generation and review publish.

## Classify the delta

1. Presentation-only, bounded additive topology, or regeneration. If the requested change can
   alter existing pin membership, power domains, named-net intent, component identity, or sheet
   structure, use `regenerate` and obtain the user's explicit authority.
2. Reuse only source, datasheet, symbol, and footprint evidence whose recorded hash still matches.
   Refresh only the stale evidence; do not repeat project-wide index acquisition or exhaustive
   analysis for unchanged objects.
3. For a bounded topology addition, reopen the owning topology phase, make one atomic semantic
   transaction, run delta-scoped connectivity/power/static checks, then prepare a fresh contract.
   A grid-recovery reflow is topology-preserving and belongs here when it repairs off-grid rigid
   geometry. Do not use presentation reflow as a substitute for electrical repair.
4. Run presentation only if the added objects or recovery changed readability. Otherwise preserve
   the existing presentation receipt and avoid a no-op reflow/lint cycle.
5. Finish with the normal evidence closure, final verification, immutable publish, and
   independent `$sch-review`.

If classification, base binding, or public API authority is uncertain, stop with the compact state
and exact missing contract. Do not do exploratory writes or replay unchanged full schemas.

## Topology fingerprint

The fingerprint covers normalized component identity and each net's connected `(reference,pin)`
set, unconnected-pin nets included, so the NC set is protected. It excludes coordinates, wire
paths, label and field positions, text, and timestamps.

Before and after any presentation edit:

1. Export a fresh KiCad netlist from the current schematic.
2. Run `scripts/resume.py verify --project-root <root> --workspace <id> --netlist <file>`.
3. If `topology_match=false`, stop, preserve both netlists, and report the changed components,
   nets, or NC membership. Component, per-net pin-set, NC-set, rename, possible-open, or
   possible-short differences block a presentation-only revision even when ERC is clean.
4. If matched, perform the normal save, re-read, parse, netlist, remap, and ERC sequence.

## Recovery decisions

- `resume` continues the phase recorded by the active workflow; it does not rewind authoring
  permissions. When validation discovers a real connectivity error, resume for a fresh phase
  token and explicitly reopen `topology_write` before changing wires or labels; that truncates
  topology and downstream receipts without discarding the requirements, source, or library
  contracts.
- Library contract wrong or receipts expired before any `topology_write` receipt exists: resume
  for a fresh token and reopen `library_contract` (allowed only while the schematic still matches
  that phase's input snapshot; confirm it in `get_generation_phase_contract`
  `transition_rules.reopenable_phases`). Re-resolve and complete the library contract, then
  continue `topology_write` with its new token. If the schematic hash changed, restore the bound
  snapshot or use a topology recovery route instead.
- After a `topology_write` receipt exists, an expired or malformed library contract (for example
  `footprint_assignment.json` errors at Stage 5 or in `finalize-and-publish`) is repaired with
  `refresh_library_contract_artifacts` (`transition_rules.library_contract_refresh_api`) using the
  same rows and a reason. It needs an unchanged bound topology and discards `semantic_analysis`
  and later receipts; redo Stage 5 from `compile-generated`.
- Current schematic hash equals active generation: safe base for `revise`.
- File hash differs but topology matches the workspace: safe presentation continuation.
- File and topology differ without a matching workspace: report `external_changes_detected` and
  create a deliberate new revision only after rebuilding evidence.
- Multiple in-progress workspaces or staging bundles: `ambiguous`; do not guess.
- Blocked generation: load its blocking items and confirmation queue before continuing.
- An active unpublished generation workflow protects its referenced staging from cleanup and
  blocks project-history reset. History reset is not a substitute for abandoning or rewinding one
  workflow.
