# Resume and Revise

Use this workflow for an existing `.kicad-auto` project.

## Modes

- `new`: create a project without a prior generation.
- `resume`: continue an explicit unfinished revision workspace or a matching unpublished staging
  bundle. Do not select a directory by modification time.
- `revise`: derive a new generation from a published base. Use for placement, labels, power
  symbols, fields, orthogonal wiring, notes, and functional-block presentation when connectivity
  must remain unchanged.
- `regenerate`: permit topology or core-structure changes. Require explicit user intent.

## Session startup

Run:

```bash
python3 scripts/resume.py inspect --project-root <root> [--netlist <current.net>]
```

Inspect `.kicad-auto/state.json`, the active handoff, current schematic hash, revision workspaces,
staging bundles, confirmations, and reviews. Stop on ambiguous active state or unsafe paths.

For a new revision, generate a fresh KiCad netlist and run:

```bash
python3 scripts/resume.py start --project-root <root> --mode revise \
  --objective "Improve presentation without topology changes" --netlist <current.net>
```

The workspace lives under `.kicad-auto/workspaces/revision-<id>/resume.json`; published generation
bundles remain immutable.

## Topology fingerprint

The fingerprint includes normalized component identity and each net's connected `(reference,pin)`
set. It includes unconnected-pin nets, so the NC set is protected. It excludes coordinates, wire
paths, label and field positions, text, and timestamps.

Before and after any presentation edit:

1. Export a fresh KiCad netlist from the current schematic.
2. Run `scripts/resume.py verify --project-root <root> --workspace <id> --netlist <file>`.
3. If `topology_match=false`, stop, preserve both netlists, and report the changed components,
   nets, or NC membership. ERC cleanliness does not override a mismatch.
4. If matched, perform the normal save, re-read, parse, netlist, remap, and ERC sequence.

Use `checkpoint` after meaningful steps and `close` only after generation and review publish.

## Recovery decisions

- `resume` continues the phase recorded by the active generation workflow; it does not implicitly
  rewind authoring permissions. When validation discovers a real connectivity error, resume for a
  fresh phase token and explicitly reopen `topology_write` before changing wires or labels.
- When `topology_write` preflight rejects expired footprint-resolution receipts before any
  schematic write, resume for a fresh token and explicitly reopen `library_contract`. The server
  permits this transition only when the current schematic hash still matches the original
  library-contract input snapshot. Re-resolve and persist the complete library contract, complete
  that phase normally, then continue `topology_write` with its newly issued token. If the
  schematic hash has changed, do not use this recovery; restore the bound snapshot or use an
  appropriate topology recovery route. Confirm the transition first in
  `get_generation_phase_contract.allowed_api_ids` and
  `transition_rules.reopenable_phases`; do not infer it from this reference alone.
- After a `topology_write` receipt exists, an expired or malformed library contract (for example
  `footprint_assignment.json` errors found at stage 5 or by `finalize-and-publish`) is repaired with
  `refresh_library_contract_artifacts`, named in `transition_rules.library_contract_refresh_api`.
  It needs an unchanged bound topology, rebinds the library_contract receipt, discards
  `semantic_analysis` and later receipts and returns a fresh token; redo stage 5 onward.
- Current schematic hash equals active generation: safe base for `revise`.
- File hash differs but topology matches the workspace: safe presentation continuation.
- File and topology differ without a matching workspace: report `external_changes_detected` and
  create a deliberate new revision only after rebuilding evidence.
- Multiple in-progress workspaces or staging bundles: `ambiguous`; do not guess.
- Blocked generation: load its blocking items and confirmation queue before continuing.
- An active unpublished generation workflow protects its referenced staging from cleanup and
  blocks project-history reset. History reset is not a substitute for abandoning or rewinding one
  workflow.
