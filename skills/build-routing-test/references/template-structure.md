# routing-test template directory layout

Every file a routing test template should contain, and what it is for. Reference implementation:
`~/Documents/routing-test-template-v2` (small board) and `~/Documents/routing-test-c06r-controlboard`
(dense real board).

```
routing-test-<board>/
  <Board>.kicad_pcb                ENTRY: placed-but-unrouted, copper stripped, source Edge.Cuts outline preserved
  <Board>.kicad_pro / .kicad_prl   project rules / local settings snapshot. The .kicad_pro carries the
                                   source project's netclasses with power/signal widths applied by
                                   scripts/apply_netclasses.py (Default + Power), so it DIFFERS from the
                                   source .kicad_pro; the manifest/README record the shipped pro hash.
  <Board>.kicad_sch                immutable schematic snapshot
  README.md                        where it came from, fixed hashes, entry state, how to start a run, invariants
  ROUTING-BRIEF.md                 board facts, design rules, routable-net table, owed bridges, scope gates,
                                   known anomalies, the fixed "what a run must report" list
  PLACEMENT-INTENT.md              why each zone/component is where it is; layout traps routing must not "fix"
  template-manifest.json           all hashes, entry state, design rules, scope, invariants, future_work
  facts.json                       WORKING file (build-time only) consumed by the scripts; delete before shipping
  .kicad-auto/design-data/semantics/sem-<board>-<sha8>/    cached semantic handoff (partial)
  inputs/
    semantic-handoff-closure.json  routing_test_semantic_closure.v1: hash-bound proof that the cached handoff came from sch-semantic-analysis
    placed-pcb-graph.json          pcb_graph.v1 of the entry board
    pad-distance-report.json       per-net MST connections + owed bridge groups
    placement-gate.json            validate_pcb_placement result (may legitimately FAIL on as-shipped layout)
    placement-summary.json         per-footprint pose / bbox / pad count
    net-inventory.json             per-net pads / role / owed bridges
    placement-constraints.json     design-intent constraints (soft)
    routing-entry-input-closure.json  pcb_generation_input.v2 from create_pcb_generation_workspace
    schematic-review-evidence.v1.json  collect_schematic_review_evidence output
    entry-drc-report.json          DRC baseline of the entry (unconnected expected; rest is footprint noise)
    entry-workspace.json           entry-validate workspace receipt
    special-routing-plan.json      per-pair ordered calls with exact two-pad-per-polarity groups
    special-routing-profile-*.json evidence-bound special_routing_profile.v1 files
    manual-reference.kicad_pcb     optional hash-bound routed reference copied into inputs when a profile
                                   declares a reference_board feasibility floor
  preview/
    entry-board.png / .svg         rendered entry (55-footprint labels)
    manual-reference.kicad_pcb     the original ROUTED board (human reference) + .pro/.prl
    manual-reference-top.png / .svg
  runs/                            routing run directories (empty in the template; one per experiment)
```

## Key facts that must appear in ROUTING-BRIEF.md

1. copper layers, footprint / pad / net counts, tracks/vias/zones (= 0), and board_edges/outline_geometry
   equal to the source board;
2. design rules (netclasses; do not tune them while building);
3. the routable-net table: per net — role, pads, MST edge count, total length, longest segment, the
   longest segment's pad pair; mark plane candidates and differential-pair candidates separately;
4. owed on-footprint bridge groups (same-footprint same-net pad merges the router still must draw);
5. board-scope boundaries (allowed / blocked / degraded), with the preserved outline and its edge
   clearance included in routing scope;
6. known file-level anomalies (custom-lib footprint noise, EAGLE-import refs like `1.K`, label-only
   power nets, the update-from-sch incomplete-import trap);
7. executable special-routing profiles and exact pad-bound route-group order; distinguish
   geometry-only source-board replay from a stackup-backed impedance claim;
8. the fixed "what a run must report" list: hash chain, tools+params, route completion (X of N nets /
   bridges), geometry (total length, via count, per-net longest vs MST), DRC delta vs baseline,
   failures + reasons, differential-pair deviation notes, displacement-attempt record.

## What a run copies — and what it must NOT copy

A routing run copies the template to `runs/<run-id>/`, verifies the four source hashes against
`template-manifest.json`, then creates its own generation workspace from the copied entry board. The
template root is never mutated. Routing proceeds per `$pcb-routing`.

**It is a filtered copy, never a bare `cp -R`.** The template root accumulates MCP profiling
records while it is being built and whenever anything is run against it, and those records survive
into every copy:

```sh
rsync -a \
  --exclude '.kicad-auto/profiling/' \
  --exclude 'runs/' \
  --exclude 'preview/' \
  --exclude 'benchmarks/' \
  <template-root>/ runs/<run-id>/
```

- `.kicad-auto/profiling/` — **mandatory**. `mcp-calls.jsonl` in the template root holds calls from
  the template *build*, dated long before the run. A run's mandatory profiling aggregate reads every
  record under its own root, so a copied file silently inflates the run's call count and server
  time. This actually happened: `routing-test-template-v2` shipped two stale records (2026-08-07 /
  08-11, one of them a 3 509 ms `read_pcb_drc_report`) that landed in every run copied from it.
- `runs/` — otherwise each run recursively embeds every previous run (and `cp -R` nests into itself).
- `preview/` — renders plus the routed manual-reference board; megabytes a run never reads. A special-route
  feasibility floor must instead be copied into `inputs/` and referenced relative to the workspace candidate
  (for example `../inputs/manual-reference.kicad_pcb`) so filtered run copies remain self-contained.
- `benchmarks/` — unrelated comparison experiments, when the template has them.

The README this skill writes must carry this exclusion list verbatim in its "how to start a run"
section, plus the post-copy check `find runs/<run-id> -name mcp-calls.jsonl` returning nothing.
