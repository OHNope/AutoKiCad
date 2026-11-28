---
name: build-routing-test
description: Build a new routing-test template from an existing complete KiCad project (placed board + schematic) — identify the complete board, strip its copper while always preserving the board outline, analyze the schematic for routing semantics, derive the routing inputs, and write README/ROUTING-BRIEF/PLACEMENT-INTENT/template-manifest, following routing-test-template-v2 and routing-test-c06r-controlboard. Use when an agent needs to turn a real board into a fixed cold-start input for routing experiments.
---

# Build Routing Test

## Purpose

Turn an **existing, complete KiCad project** (a schematic plus a placed-and-often-routed board) into a
new `routing-test-*` template directory under a templates root of your choice (`<templates>/`, outside
the source project) — the fixed cold-start input every routing
experiment copies. The output is a `placed-but-unrouted` board + a fresh cached schematic
semantic handoff + derived routing inputs + docs, ready for `$pcb-generation` routing runs.

Worked examples to copy from (maintainer-local templates, not shipped in this repository):
- `<templates>/routing-test-template-v2/` — small tutorial board (28 connections, max 4.86 mm).
- `<templates>/routing-test-c06r-controlboard/` — dense real board (105 connections, max 59.6 mm),
  custom-lib schema missing, as-shipped placement with a failing placement gate.

This skill never routes copper, including power nets. It only builds the immutable input. Routing
runs happen later in the new template's `runs/` (see `$pcb-generation` `references/routing.md`).

## References

- `references/template-structure.md` — read at Step 7 (template layout, ROUTING-BRIEF key facts, the
  filtered run copy).
- `references/semantic-facts.md` — read at Step 5 item 5, when writing `facts.json`.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## Hard Invariants

1. **The source project directory is READ-ONLY.** Never write/edit any file under the source dir
   (`.kicad_pcb`, `.kicad_sch`, `.kicad_pro`, `.kicad_prl`, `production/`). Copy out; build only
   under the new `<templates>/<routing-test-*>` tree. Verify at the end that source file hashes are
   unchanged.
2. Every routing run must start from the template's entry board hash, never from a previous routing
   candidate.
3. The entry board's placement is **fixed as the source design placed it**. Do not move footprints
   while stripping copper. A routing run may later displace them (that is the routing stage's call).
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
   (`track`, `zone`, `mixed`, or `deferred`) so routing cannot mistake a blocked semantic
   tree for an absent one.

## Workflow

### Step 0 — decide whether this task is in scope

In scope: a complete placed board exists (or a schematic + an `*_init`/original board). Out of
scope / needs a different skill: generating a new schematic (`$sch-generation`), placing from
scratch, or routing an existing workspace (both `$pcb-generation`).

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
that are not installed on this machine, a "update pcb from sch" import silently drops every footprint
whose library doesn't resolve, with no error. Symptoms: `read_schematic_summary`
shows `unresolved_footprint_link: N` / `unresolved_symbol_library: N`, and the current board has far
fewer footprints than the BOM. The `*_init` board (or the one that was manufactured, per
`production/positions.csv`) is usually the complete one.

### Step 2 — choose the entry construction (ask the user if ambiguous)

- **Entry board**: the complete placed board with all copper stripped → placed-but-unrouted. Keep
  the original routed board as `preview/manual-reference.kicad_pcb` (the human reference).
- **Board outline**: if the source has no valid outline, stop with a source-input gap; do not invent
  one and do not fall back to a preboard template.
- The user may have a preferred board (e.g. "I just updated pcb from sch"); if that board is
  incomplete, surface the finding and get the decision before proceeding.

### Step 3 — strip the copper

Use `scripts/strip_copper.py <src_complete_board> <dst_entry_board>`: it removes every top-level
segment, copper arc, via and copper-pour zone and keeps everything else byte-for-byte (rule-area
zones, `Edge.Cuts`, footprints, silkscreen, text). Then copy the read-only snapshots into the template:
`.kicad_pcb` (stripped), `.kicad_pro`, `.kicad_prl`, `.kicad_sch`, and `preview/manual-reference.*`.

Validate the entry with `read_pcb_generation_graph`: expected `footprints`/`pads`/`nets` unchanged,
`tracks`/`arcs`/`vias`/`zones` all 0, `keepouts` equal to the source board, and `board_edges` plus `outline_geometry` equal the source
board. Also run `read_pcb_drc_report` for the baseline (unrouted → `unconnected` expected;
remaining violations are footprint/library properties).

### Step 4 — extract and apply the project's design rules (widths)

The template inherits the real project's track-width config:

```sh
scripts/apply_netclasses.py <src>/<project>.kicad_pro <src>/<project>.kicad_pcb \
    <template>/<project>.kicad_pro [--power-width MM] [--signal-width MM] [--power-patterns "A,B,C"]
```

The width tiers and the JSON summary are described by `--help`. Record that summary in the manifest's
`design_rules` block and in `ROUTING-BRIEF.md` §2. GND is never pushed into
the Power class (it is expected to become a poured zone; its class width only governs leftover
stitching track).

⚠ The template `.kicad_pro` now **differs from the source** `.kicad_pro` (netclasses applied). The
manifest's `files` table records the *shipped* pro hash, not the source pro hash — the README "fixed
inputs" table must carry the shipped hash too, or a run's hash check fails.

### Step 5 — schematic semantic analysis

Follow `$sch-semantic-analysis` in `imported_recovery` mode, but scoped to what routing needs.
This is a required build phase. Do not derive capacitor ownership,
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
   you need. Extract the component table (ref → lib_id → footprint → value) with
   `read_schematic_components`.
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
   fails with `semantic_binding_invalid`; re-run the analysis, never edit the version),
   `schematic_ready`, requested service relation
   IDs, and exact `power_tree` equality, then writes
   `inputs/semantic-handoff-closure.json`. It never synthesizes `semantic_manifest.json` from PCB
   data. If the handoff was already published, use `--semantic-handoff <...>/handoff.json`.
   The resulting bundle may be `partial` only because PCB/mechanical scopes remain blocked or
   degraded; list those scopes explicitly. Geometry-ready special routing is covered separately
   from impedance and placement authority.

   **Power is not a name heuristic.** When a source project has a power tree, preserve the
   `power_tree.v1` handoff: every rail carries its source/sink pins, exact net identity, decoupling
   ownership and evidence. Same-voltage rails with different domains must have different KiCad
   net names plus an explicit `forbidden_bridges` entry. If pin direction or exact-MPN evidence is
   missing, mark the power scope blocked; do not classify a device pin as a regulator output from
   `+3.3V`, `VDD`, or `OUT` text alone.

   The semantic step is complete with either a source-backed power tree or a hash-bound
   provisional tree with explicit gaps and `status: "blocked"`. In both cases carry every recovered
   rail into the routing projection and record its per-rail policy (Invariant 6) in `facts.json`,
   `ROUTING-BRIEF.md` and the manifest's decision record. A `plane_candidate` is only a PCB
   implementation hint, never evidence that a zone is required or that a power tree was built.

### Step 6 — derive the routing inputs

1. `read_pcb_generation_graph` full → save `inputs/placed-pcb-graph.json` (copy the persisted
   artifact from `.kicad-auto/response-artifacts/`).
2. Run `scripts/build_special_routes.py <template_dir> <facts.json>`. It validates profile closure,
   checks every pad object ID and polarity against the graph, and emits the individual
   `inputs/special-routing-profile-*.json` files plus `inputs/special-routing-plan.json`. It fails
   closed on a silent candidate-only classification.
3. `report_pcb_pad_connection_distances` (use `max_connections` ≥ the connection count, profile
   `positions`) → copy its persisted artifact to `inputs/pad-distance-report.json`.
4. `validate_pcb_placement` (scope board, clearance from the project netclass) → copy its persisted
   artifact to `inputs/placement-gate.json`. **The gate may fail** on an as-shipped placement — record the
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
  cached-semantic section, how to start a run, invariants. The "how to start a run" section gives
  the **filtered** copy command from `references/template-structure.md` §"What a run copies — and
  what it must NOT copy", never "copy the whole template".
- **`ROUTING-BRIEF.md`** — the key facts in `references/template-structure.md` §"Key facts that must
  appear in ROUTING-BRIEF.md", plus each special profile's authority/claim boundary and any planner
  validation failure.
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
6. **Delete the build's own profiling log and `facts.json` before shipping the template**:
   `rm -rf <template-root>/.kicad-auto/profiling/`, then confirm with
   `find <template-root> -name mcp-calls.jsonl`; a shipped log corrupts every future run's
   profiling aggregate.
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
