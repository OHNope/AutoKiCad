---
name: build-routing-test
description: Build a new routing-test template from an existing complete KiCad project (placed board + schematic) — identify the complete board, strip its copper while always preserving the board outline, analyze the schematic for routing semantics, derive the routing inputs, and write README/ROUTING-BRIEF/PLACEMENT-INTENT/template-manifest, following routing-test-template-v2 and routing-test-c06r-controlboard. Use when an agent needs to turn a real board into a fixed cold-start input for routing experiments.
---

# Build Routing Test

## Purpose

Turn an **existing, complete KiCad project** (a schematic plus a placed-and-often-routed board) into a
new `routing-test-*` template directory under `~/Documents` — the fixed cold-start input every routing
experiment copies. This is the workflow that produced
`~/Documents/routing-test-c06r-controlboard` from a real manufactured board. The output is a
`placed-but-unrouted` board + a fresh cached schematic semantic handoff + derived routing inputs +
docs, ready for `$pcb-routing` runs. The schematic pass is part of building the fixed input: it
recovers service relations such as `decoupling_service` and the direction-aware power tree before
any PCB-derived routing facts are written.

Worked examples to copy from:
- `~/Documents/routing-test-template-v2/` — small tutorial board (28 connections, max 4.86 mm).
- `~/Documents/routing-test-c06r-controlboard/` — dense real board (105 connections, max 59.6 mm),
  custom-lib schema missing, as-shipped placement with a failing placement gate.

This skill never routes copper, including power nets. It only builds the immutable input. Routing
runs happen later in the new template's `runs/` (see `$pcb-routing`). The build still MUST recover
and carry the logical `power_tree.v1` handoff when the source schematic/netlist contains one.
Logical power-tree recovery and physical power implementation are separate contracts: a
`power_tree.status == "blocked"` result means the semantic authority is incomplete, not that the
tree was absent or that its plane candidates may be silently dropped.

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file — including `kicad-auto-mcp` source and this skill's `scripts/` — to discover or
reconstruct an API schema, payload, behavior, default, error semantic, capability, workflow order,
or requirement. Treat a documented Python script path as an executable public entry point, not as
API documentation.

Use only this skill, `$sch-semantic-analysis`, the project MCP surface (tool descriptions + input
schemas), and `scripts/` as public entry points. If these public surfaces are missing or
contradictory, stop and report the MCP/API/documentation gap; do not fill it by reading
implementation source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation.

## Hard Invariants

1. **The source project directory is READ-ONLY.** Never write/edit any file under the source dir
   (`.kicad_pcb`, `.kicad_sch`, `.kicad_pro`, `.kicad_prl`, `production/`). Copy out; build only
   under the new `~/Documents/<routing-test-*>` tree. Verify at the end that source file hashes are
   unchanged.
2. Every routing run must start from the template's entry board hash, never from a previous routing
   candidate.
3. The entry board's placement is **fixed as the source design placed it**. Do not move footprints
   while stripping copper. A routing run may later displace them (that is `$pcb-routing`'s call).
4. **The source board outline is mandatory.** Preserve every source `Edge.Cuts` primitive in the
   entry board. This workflow never creates a preboard template and never strips or synthesizes an
   outline. Board-edge clearance is therefore part of every routing test's scope.
5. **Carry the source design rules, don't invent them.** Extract the netclass/width config from the
   real project (`scripts/apply_netclasses.py`); do not tune netclasses or design rules as a side
   effect of building the test. A user-specified power/signal width is a recorded decision
   (`authority: user_spec`), not a silent tweak — and it must match what the source board actually
   routed, or be flagged as a deliberate deviation.
6. **Preserve the logical power tree independently of PCB implementation.** When the source
   schematic/netlist contains a power tree, publish the exact `power_tree.v1` rails, source/sink
   pins, decoupling ownership, net identities, evidence refs, and `forbidden_bridges` even when
   authority is incomplete. Preserve `status: "blocked"` plus the concrete gaps; never replace the
   tree with a name-only `plane_candidates` list. This skill does not physically route or pour
   those nets, but the template must state the intended implementation scope for each rail
   (`track`, `zone`, `mixed`, or `deferred`) so `$pcb-routing` cannot mistake a blocked semantic
   tree for an absent one.

## Workflow

### Step 0 — decide whether this task is in scope

In scope: a complete placed board exists (or a schematic + an `*_init`/original board). Out of
scope / needs a different skill: generating a new schematic (`$sch-generation`), placing from
scratch (`$pcb-displacement`), or routing an existing workspace (`$pcb-routing`).

### Step 1 — inventory the source project (read-only)

```
src/<project>.kicad_pcb     usually the CURRENT/edited board
src/<project>_init.kicad_pcb  often the ORIGINAL complete board (older format)
src/<project>.kicad_sch / .kicad_pro / .kicad_prl
src/production/             shipped gerbers / BOM / positions (if present)
```

Record the SHA-256 of every source file you will consume. Read the board graph with
`read_pcb_generation_graph` on each candidate board to learn footprints / pads / nets / tracks /
vias / zones / board_edges.

**Critical check: is the "current" board complete?** If the schematic references custom libraries
(`ControlLibrary`, `ILG`, `RTD`, `CREATE_Regulator`, `Akizuki_Parts`, `untitled`, …) that are not
installed on this machine, a "update pcb from sch" import silently drops every footprint whose library
doesn't resolve — you can end up with 8 of ~30 footprints and no error. Symptoms: `read_schematic_summary`
shows `unresolved_footprint_link: N` / `unresolved_symbol_library: N`, and the current board has far
fewer footprints than the BOM. The `*_init` board (or the one that was manufactured, per
`production/positions.csv`) is usually the complete one.

### Step 2 — choose the entry construction (ask the user if ambiguous)

- **Entry board**: the complete placed board with all copper stripped (tracks / arcs / vias /
  copper-pour zones; rule areas/keepouts stay), while retaining the complete source `Edge.Cuts` outline → placed-but-unrouted. Keep the original routed board as
  `preview/manual-reference.kicad_pcb` (the human reference).
- **Board outline**: always keep it. Copy every source `Edge.Cuts` primitive byte-for-byte into the
  entry board. If the source has no valid outline, stop with a source-input gap; do not invent one
  and do not fall back to a preboard template.
- The user may have a preferred board (e.g. "I just updated pcb from sch"); if that board is
  incomplete, surface the finding and get the decision before proceeding.

### Step 3 — strip the copper

Use `scripts/strip_copper.py <src_complete_board> <dst_entry_board>` — byte-preserving s-expression
surgery that removes every top-level `(segment …)`, copper `(arc …)`, `(via …)`, and copper-pour
`(zone …)`; a `(zone …)` with a `(keepout …)` child is a rule area and is kept byte-for-byte. It
must never remove or rewrite any `(gr_* …)` primitive on `Edge.Cuts`. Footprint poses, pads,
nets, the complete board outline, silkscreen and text are kept byte-for-byte. Then copy the
read-only snapshots into the template:
`.kicad_pcb` (stripped), `.kicad_pro`, `.kicad_prl`, `.kicad_sch`, and `preview/manual-reference.*`.

Validate the entry with `read_pcb_generation_graph`: expected `footprints`/`pads`/`nets` unchanged,
`tracks`/`arcs`/`vias`/`zones` all 0, `keepouts` equal to the source board, and `board_edges` plus `outline_geometry` equal the source
board. Also run `read_pcb_drc_report` for the baseline (unrouted → `unconnected` expected;
remaining violations are footprint/library properties).

### Step 4 — extract and apply the project's design rules (widths)

The template inherits the real project's track-width config, so a routing run auto-resolves the
right per-net widths without anyone re-stating them. `scripts/apply_netclasses.py` does this
deterministically:

```sh
scripts/apply_netclasses.py <src>/<project>.kicad_pro <src>/<project>.kicad_pcb \
    <template>/<project>.kicad_pro [--power-width MM] [--signal-width MM] [--power-patterns "A,B,C"]
```

Width resolution tiers (highest wins), reported in the summary as `width_sources`:

1. **project_netclass** — the source `.kicad_pro` declares a non-Default class (e.g. `Power` 0.5 mm)
   or per-net `netclass_patterns`; carried verbatim. The Default class's track width is the signal
   width.
2. **observed_tracks** — no wider class declared, but the routed board itself uses wider tracks on
   some nets. Those nets are the power nets; their modal width is the power width. Purely
   data-driven, no name guessing; GND drops out naturally when it is zone-poured.
3. **user_spec** — `--power-width` / `--signal-width` explicit overrides. Recorded with
   `authority: user_spec` and cross-checked against the source board's observed widths.

The script writes the classes + `netclass_patterns` into the template `.kicad_pro` and prints a JSON
summary (netclass_count, classes, patterns, `matched_nets_on_this_board`, width tiers). Record that
summary in the manifest's `design_rules` block and in `ROUTING-BRIEF.md` §2. GND is never pushed into
the Power class (it is expected to become a poured zone; its class width only governs leftover
stitching track).

⚠ The template `.kicad_pro` now **differs from the source** `.kicad_pro` (netclasses applied). The
manifest's `files` table records the *shipped* pro hash, not the source pro hash — the README "fixed
inputs" table must carry the shipped hash too, or a run's hash check fails.

### Step 5 — schematic semantic analysis

Follow `$sch-semantic-analysis` in `imported_recovery` mode, but scoped to what routing needs.
This is a required build phase, not an optional annotation. Do not derive capacitor ownership,
regulator direction, or service relationships from PCB distance, reference/value names, or copper.
The minimum sequence is:

0. Freeze the copied template schematic and initialize a standalone semantic staging bundle:

   ```sh
   python3 skills/sch-semantic-analysis/scripts/semantic_bundle.py init \
     --project-root <template-dir> --schematic <board>.kicad_sch \
     --analysis-id <analysis-id> --mode imported \
     --confirmation-state-sha256 <confirmation-state-sha256>
   ```

   Run the `$sch-semantic-analysis` collection/recovery/review workflow against that frozen copy.
   Bind every consumed evidence artifact with `semantic_bundle.py bind-input`; workers return
   hash-bound packets only. The serial owner merges `semantic_manifest.items`, including
   `decoupling_service`, `power_tree`, object refs, source refs, `signal_intent.json` and
   `pcb_guidance` (`pcb_guidance.v3`, written by `pcb_guidance.py recover`; its `signal_paths`
   are what routing reads for net class and series parts), then validates the staging bundle.
   Every handoff artifact is required, `signal_intent.json` included; a recover run writes the
   intent and the signal paths together, and `signal_paths.py check` must pass before
   `pcb_ready` can be true. `schematic_ready` must be true; `pcb_ready` may remain false for unrelated
   unresolved PCB mechanics or evidence, but never because this workflow removed the board outline.

1. `collect_schematic_review_evidence` on the template's `.kicad_sch` copy → the review evidence
   artifact (`inputs/schematic-review-evidence.v1.json`).
2. Read `read_schematic_summary` (counts, topology/check status, ERC/static) and slice the refs/nets
   you need. Extract the component table
   (ref → lib_id → footprint → value) — if `list_schematic_refs`
   returns counts only, parse the `.kicad_sch` text for `(property "Reference" ...)` /
   `(property "Footprint" ...)` / `(property "Value" ...)` blocks.
3. Classify nets for routing with evidence tiers:
   - **plane candidates**: power rail names from the netlist (`+3.3V`, `+5V`, `GND`, `VCC`, …);
   - **differential-pair candidates**: `*_m`/`*_p` or `*_n`/`*_p` or `CAN_H/CAN_L`, `D+/D-` naming +
     device roles. Classification alone is not routing authority: inspect the source `.kicad_pro`
     / `.kicad_dru`, stackup and routed manual-reference board for width, edge gap, length/skew and
     via evidence. A 2-layer board with no dielectric stackup gets no impedance claim;
   - **ordinary signals**: everything else with ≥ 2 distinct footprints;
   - ignore `unconnected-*` single-pad nets and mechanical no-net (mounting holes, np_thru_hole pads).
4. Close every special net explicitly. Each `diff_pairs[]` item in `facts.json` must contain either:
   - an evidence-bound `routing_profile`, `profile_path`, and `route_groups`; or
   - `routing_status: "blocked"` plus non-empty `gaps` explaining the missing authority.

   A route group is not optional when a polarity has duplicate or multi-drop pads. The special
   router requires exactly two pads per polarity per call, so decompose USB-C duplicated A/B pads,
   termination resistors and bus connectors into ordered groups of two pad object IDs. Never leave
   this choice for a cold routing run to guess. `target_spacing_mm` is centerline spacing; convert a
   KiCad edge gap with `diff_pair_width + diff_pair_gap`, and retain both values in the brief.
   Compare the positive/negative pad-centre pitch at both ends of every route group with the target
   band. If any endpoint lies outside it, the profile must declare `escape_radius_mm` and
   `minimum_track_width_mm`; the minimum may equal `trace_width_mm` when only spacing changes.

5. Write the routing-test projection in `facts.json` (see `references/semantic-facts.md`) and
   finalize it with:

   ```sh
   scripts/build_semantic.py <template-dir> facts.json \
     --semantic-staging <template-dir>/.kicad-auto/semantic-staging/<analysis-id>
   ```

   `build_semantic.py` calls the public semantic bundle publisher, verifies the schematic hash,
   the bound schematic projection, required artifact closure (every artifact is read through the
   one semantic reader, so a missing, stale or old-format artifact such as `pcb_guidance.v2`
   fails with `semantic_binding_invalid`; re-run the analysis, never edit the version), `schematic_ready`, requested service relation
   IDs, and exact `power_tree` equality, then writes
   `inputs/semantic-handoff-closure.json`. It never synthesizes `semantic_manifest.json` from PCB
   data. If the handoff was already published, use `--semantic-handoff <...>/handoff.json`.
   The resulting bundle may be `partial` only because PCB/mechanical scopes remain blocked or
   degraded; list those scopes explicitly. Geometry-ready special routing is covered separately
   from impedance and placement authority.

   An existing template whose handoff predates `pcb_guidance.v3` and `signal_intent.v1` no longer
   enters PCB generation: rebuild its semantic step.

   **Power is not a name heuristic.** When a source project has a power tree, preserve the
   `power_tree.v1` handoff: every rail carries its source/sink pins, exact net identity, decoupling
   ownership and evidence. Same-voltage rails with different domains must have different KiCad
   net names plus an explicit `forbidden_bridges` entry. If pin direction or exact-MPN evidence is
   missing, mark the power scope blocked; do not classify a device pin as a regulator output from
   `+3.3V`, `VDD`, or `OUT` text alone.

   **Do not conflate semantic recovery with physical routing.** The build phase is complete when
   it has either (a) a source-backed power tree or (b) a hash-bound provisional tree with explicit
   gaps and `status: "blocked"`. In both cases, carry every recovered rail into the routing
   projection and record a per-rail physical implementation policy (`track`, `zone`, `mixed`, or
   `deferred`) in `facts.json`, `ROUTING-BRIEF.md`, and the manifest's decision record. A
   `plane_candidate` is only a PCB implementation hint; it is not evidence that a zone is required
   or evidence that a power tree has been built.

### Step 6 — derive the routing inputs

1. `read_pcb_generation_graph` full → save `inputs/placed-pcb-graph.json` (copy the persisted
   artifact from `.kicad-auto/response-artifacts/`).
2. Run `scripts/build_special_routes.py <template_dir> <facts.json>`. It validates profile closure,
   checks every pad object ID and polarity against the graph, and emits the individual
   `inputs/special-routing-profile-*.json` files plus `inputs/special-routing-plan.json`. It fails
   closed on a silent candidate-only classification.
3. `report_pcb_pad_connection_distances` (use `max_connections` ≥ the connection count, profile
   `positions`) → save `inputs/pad-distance-report.json`.
4. `validate_pcb_placement` (scope board, clearance from the project netclass) → save
   `inputs/placement-gate.json`. **The gate may fail** on an as-shipped placement — record the
   collision count and whether it is the source design's own layout, not a defect.
5. `scripts/build_inventory.py <template_dir>` → derives
   `inputs/net-inventory.json` + `inputs/placement-summary.json` from the graph + pad-distance +
   semantic constraint set.
6. Build `inputs/placement-constraints.json` from the semantic `constraint_set.json` (design-intent
   constraints, all soft).
7. `create_pcb_generation_workspace` on the entry board → proves routing can start and yields the
   input closure (`inputs/routing-entry-input-closure.json` + `inputs/entry-workspace.json`).
   The standard workspace is board-scope because the entry retains the source outline. Do not use
   `create_pcb_generation_preboard_workspace` for this skill.
8. Call `plan_pcb_special_routes` once for every group in `inputs/special-routing-plan.json` using
   that group's exact `net_pad_groups`, profile, layer and via policy. Every group must reach
   `status: planned`; record a planner defect separately from missing benchmark information. Do not
   weaken a physical clearance target merely to make a planner's constraint check pass.

9. Preserve the power implementation handoff separately from ordinary-signal routing. The build
   must not feed plane candidates to the ordinary signal router merely because they have multiple
   pads, and must not omit them merely because `power_tree.status` is blocked. Record the per-rail
   policy and gate in the routing brief: a `deferred` rail must carry its exact semantic gaps and
   the next required evidence; a `track`/`zone`/`mixed` rail must name the later routing operation
   and its required verification (connectivity, DRC, thermal/return-path as applicable).

### Step 7 — write the docs

Four files, in the template root:

- **`README.md`** — where the board came from, fixed input hashes, entry state, directory layout,
  cached-semantic section, how to start a run, invariants. The "how to start a run" section must
  give the **filtered** copy command, not "copy the whole template": `.kicad-auto/profiling/`,
  `runs/`, `preview/` and `benchmarks/` are excluded, and profiling is the mandatory one — a copied
  `mcp-calls.jsonl` inflates the run's own profiling aggregate with calls from the template build.
  See `references/template-structure.md`, "What a run copies — and what it must NOT copy".
- **`ROUTING-BRIEF.md`** — board facts, design rules, the routable nets table (with MST segment
  lengths), owed on-footprint bridges, scope boundaries, known file-level anomalies, and the fixed
  "what a run must report" list (hash chain / tools+params / route-completion / geometry / DRC
  delta / failures / differential-pair deviation / displacement attempts).
  It must also list each special profile, its authority/claim boundary, exact route-group order,
  and any planner validation failure. “Differential candidate” without an executable profile and
  two-pad-per-polarity decomposition is not a ready routing input.
- **`PLACEMENT-INTENT.md`** — why each zone/component is where it is (from the source design), the
  layout traps (oversized courtyards, as-shipped gate failures, long-nets-are-intended), and what
  routing must not "fix".
- **`template-manifest.json`** — built by `scripts/build_manifest.py` (computes all hashes); carry
  the entry hash, entry state, design rules, scope gates, invariants, `future_work`.

### Step 8 — validate and render

1. `read_pcb_generation_graph` on the entry one more time (0 copper).
2. `create_pcb_generation_workspace` from the entry → `state: candidate_ready` proves the entry path.
3. `render_pcb_region` the entry board and the manual reference → `preview/entry-board.png` and
   `preview/manual-reference-top.png` (omit `output_dir`; copy from the returned temp path).
4. `find . -name '*.json' | xargs python3 -c 'import json,sys; [json.load(open(f)) for f in sys.argv[1:]]'`
   — every JSON in the template must parse.
5. Validate every `inputs/special-routing-profile-*.json` against
   `docs/contracts/pcb-generation/schemas/special_routing_profile.v1.schema.json`, and rerun the
   per-group special-route plans after the final entry hash is fixed.
6. **Delete the build's own profiling log before shipping the template**:
   `rm -rf <template-root>/.kicad-auto/profiling/`, then confirm with
   `find <template-root> -name mcp-calls.jsonl`. Every MCP call made while building the template
   lands there, and a shipped log is copied into every future run, where it corrupts that run's
   mandatory profiling aggregate. Same reason `facts.json` is deleted (see the layout reference).
7. Re-hash the source dir and confirm nothing changed.

## Decision record to keep in the manifest

- which board was the entry source and why (e.g. update-from-sch was incomplete);
- outline kept, source outline primitive count/geometry, and why board-scope routing is mandatory;
- the placement-gate result (pass/fail + collision count) and the note that an as-shipped layout may
  legitimately fail;
- the DRC baseline breakdown, separated into footprint/library noise vs real copper issues;
- the differential-pair / plane classification authority (candidate vs sourced);
- the logical `power_tree.v1` status and hash-bound gaps, plus the per-rail physical implementation
  policy (`track` / `zone` / `mixed` / `deferred`); plane classification must never stand in for
  the logical power-tree handoff;
- each differential pair's executable profile path, exact pad-bound route groups, geometry-only vs
  impedance claim boundary, and per-group planner result;
- the netclass width sources (project_netclass / observed_tracks / user_spec per tier), the power
  and signal widths, the power patterns and `matched_nets_on_this_board`, and any user override.

## Tool/known gaps (2026-08-11)

These make the workflow slower than it should be; fix them in kicad-auto-mcp so this skill gets
simpler:

- No bulk copper-strip MCP tool; `strip_copper.py` is the workaround.
- `create_pcb_generation_preboard_workspace` needs a confirmation-state-bound handoff; a bare
  imported `partial` handoff is rejected.
- `list_schematic_refs` summary returned counts only (ref→footprint→value had to be parsed from the
  `.kicad_sch` text). A flat component-inventory read would help.
- Board-outline geometry is in the graph artifact (`board.outline_geometry`) but not surfaced in the
  compact profile; reading it means opening the raw file or the artifact.
- `report_pcb_pad_connection_distances` / `validate_pcb_placement` are now `artifact_backed` (as of
  2026-08-19); copy the persisted artifacts into `inputs/` instead of re-transcribing them by hand.
