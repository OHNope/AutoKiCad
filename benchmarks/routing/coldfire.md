# ColdFire whole-board comparison

Use the revision, three input hashes, command arguments and measured reference in
[coldfire_weave.json](coldfire_weave.json) for iterations on ColdFire. The DSN, placed
board and project live together in the upstream repository. Keep the input immutable.
Use a separate directory for each router and preserve its log and reported search budget.
The local planner corpus in this directory measures a different task.

To replay the WeaveEngine reference, use a shell with the pinned WeaveEngine installed
and a KiCad-enabled kicad-auto checkout. Set INPUT to the upstream boards/coldfire
directory and OUT to an empty output directory. From the kicad-auto repository root:

```bash
python - "$INPUT" "$OUT" <<'PY'
import json, pathlib, shutil, subprocess, sys
card = json.loads(pathlib.Path("benchmarks/routing/coldfire_weave.json").read_text())
src, dest = (pathlib.Path(p).resolve() for p in sys.argv[1:])
dest.mkdir(exist_ok=True)
shutil.copyfile(src / "coldfire.kicad_pro", dest / "coldfire.kicad_pro")
result = subprocess.run([sys.executable, "-m", "weaveengine.cli", src / "coldfire.dsn",
    *card["arguments"], "-o", dest / "coldfire.ses", "--routed-board", dest / "coldfire.kicad_pcb"])
print("WeaveEngine exit code", result.returncode)
if not (dest / "coldfire.kicad_pcb").is_file():
    raise SystemExit("missing routed board")
PY
kicad-auto-mcp python benchmarks/routing/coldfire_score.py "$INPUT" "$OUT/coldfire.kicad_pcb"
```

Run the same scorer on the native cold-start output and on any accepted trial.
It checks the input hashes, candidate design rules and pad layout, reopens the board in
KiCad, refills its zones and measures connectivity, DRC and actual copper geometry.
Archive the raw KiCad DRC together with the board and project.
For a 45-degree routing trial, pass `--check-junctions` with the routing-review
binary available. The additional `routing_style_gate` reports the copper objects at
right-angle bends. Two horizontal or vertical segments can individually pass
`off_angle_segments` and still meet in a right angle.
Report opens on GND and +3.3V separately from all other nets. Compare angles, arcs,
layers, vias and blocking violations alongside opens. WeaveEngine uses any-angle
geometry even with smoothing disabled. Its specified time limit applies to search and
the reference log includes additional finishing work. Thread scheduling and wall-clock
limits can change a replay. A single board and seed measure one outcome.

For a local decision, compare sibling trials from the same partially routed board,
pad pair and search budget. A local trial and a complete cold start have different
inputs and costs. Keep the cold-start score as well as the local change.

To test a reference router's choice of channel, turn its straight and curved tracks into
layer-specific soft guides. Use a control proposal naming the nets or pad groups to test:

```sh
kicad-auto-mcp python benchmarks/routing/reference_guides.py target.kicad_pcb reference.kicad_pcb \
  control.json --half-width-mm 0.75 > guided.json
```

Run `route-trial` twice from the same target snapshot and pad pair, once with each JSON.
The planner chooses its own 45-degree tracks and vias against the target's copper. Only
the search costs differ. Record an already-occupied escape separately from a cold start
where that net gets first access. For a geometric redraw on the reference board itself,
check shorts, crossings, clearance and plane opens after refill even when its total open
count stays the same.

On the ColdFire snapshot with 75 KiCad opens (SHA-256
`21fb1fdc6b9676afecbe2689ef9d7ef23e366a4cb2bbe967a8a527abc9a7e700`), the native
35-second, 0.125 mm-grid trial for U301.48 to MCU_PORT201.21 returned a geometry
failure both with fixed neighboring copper alone and with the pinned reference's
0.75 mm half-width guides. Routing the same clock first from the pinned cold board
closed all three clock opens under the same search settings. This last observation
tests routing order on the clock only. It does not measure final whole-board throughput.

## Ordered ordinary signals in a shared channel

Specify the entrance, bend vertices and exit of a single-layer channel. List the nets in
cross-section order. For an eastbound entrance the first net has the smallest board Y.
The following command produces the value of `search.guides` for a negotiated routing
proposal. Keep the control proposal's `route_order` and `search.bus_groups` for both runs.

```sh
python3 benchmarks/routing/ordered_guides.py --nets /AN6 /AN5 --layer F.Cu \
  --point 127.261899 113.285258 --point 125.082 115.465157 --point 125.082 118.548 \
  --width-mm 0.20 --clearance-mm 0.15 --gap-mm 0.20 --available-mm 3.391 --half-width-mm 0.16
```

Measure the minimum width between foreign copper edges and supply it in millimetres.
The width check includes both outside clearances. At each 45-degree turn the offset
lines intersect to retain lane pitch across the bend. The detailed planner chooses the
actual pad access, tracks and vias. A width measurement alone cannot establish access
to both ports or clearance on both sides of an off-center guide. Inspect the resulting
copper and compare per-net connectivity after refill.

To detail a bounded repair, extend the lane with legal access legs between two
points on the actual copper components and set `search.guides.try_waypoints` to
`true`. Check the emitted tracks even when the engine reports `local_channel`.
On the ColdFire AN5 repair window, the default outside cost factor of 1.5 allowed
the finalizer to shorten the guided route to two segments. Setting the existing
`outside_factor` to 12 retained the shared bend in eight segments. Both proposals
used the same 16-second engine budget. This factor was measured for that window.

## ColdFire channel selection and timing

At `35c775d84dbd9ac99674b2381424574ed61b0a12`, all arms started with 313 opens
after a shared plane fan-out. For U301.42–49, a 0.25 mm eight-neighbor grid or a
constrained triangulation (maximum triangle area 0.12 mm²) generated three F.Cu
guide candidates per pair. Each pair took its shortest candidate, or all eight
were selected jointly to penalize overlap. The native 0.125 mm F.Cu/B.Cu detail
router, 55 s early search and two 95 s follow-up passes were common to the four
arms. KiCad 10.99.0 refilled each board under the original rules.

| Candidate graph and selection | Final KiCad opens, runs 1 / 2 | Final connected target pairs out of eight, runs 1 / 2 | Mean elapsed through refill (s) |
|---|---:|---:|---:|
| Grid, shortest | 79 / 85 | 4 / 3 | 702.4 |
| Triangulation, shortest | 82 / 83 | 6 / 4 | 721.1 |
| Grid, joint | 79 / 83 | 8 / 8 | 712.2 |
| Triangulation, joint | 81 / 84 | 6 / 4 | 693.0 |

The candidate-generation and selection step took 9.18 s (grid) and 4.54 s
(triangulation) in the original run. The pool was computed once per graph and
its cost charged to each corresponding arm. Two additional timing runs on the
same input reproduced the exact paths and choices for each graph. With the
triangulation run first, grid / triangulation took 11.63 / 5.87 s. With the
grid first, they took 10.94 / 5.56 s.

This step ran roughly twice as fast with triangulation. Across the four original
whole-board runs per representation, mean elapsed time including refill was
707.33 s for grid and 707.02 s for triangulation. Under these search budgets
the whole-board results establish neither a speed advantage nor equivalent
routing quality. The grid's joint selector closed all eight priority pairs in
both runs. The two unguided controls each ran once, ending at 75 opens with
eight pairs prioritized (one GND open), or 72 opens with the full board first
(both planes connected). Whole-board case `case-3454410d5c4a38cb7343`
preserves the matched comparison.

## Local channels on the 72-open board

The board SHA-256 is
`537ff4c2f6d327ed4ecbeb83cbbfa1c3ead43b9353d7c5b0ff60a663f83708ce`.
The isolated trials used the original project rules, incremental copper, F.Cu and B.Cu,
through vias and a 0.125 mm detailed grid. For each named pair the native and guided
trials had a 7 s search allowance. The guided trial deducted the measured time to
obtain its candidates before calling the detailed planner. KiCad refill, working-copy
setup, and before/after verification are included in elapsed time.

| Target | Search | Exploration (s) | Detailed allowance (s) | Target after refill | New vias | Whole trial (s) |
|---|---|---:|---:|---|---:|---:|
| U102.77 – BDM_PORT101.19, /DDAT0 | Native | 0 | 7 | Open | 0 | 60.2 |
| | Channel 1 | 2.484 | 4.517 | Connected | 3 | 80.4 |
| U102.36 – U201.2, /DTIN0 | Native | 0 | 7 | Connected | 2 | 78.5 |
| | Channel 0 | 2.738 | 4.262 | Connected | 4 | 83.7 |

Each successful trial brought the board from 72 opens to 71 with zero copper
violations and no net losing connectivity. The third /DTIN0 component was still
open. These are single observations with other experiments on the host. A failed
plan ends before the apply and refill stages, so wall times cover different work.
Dataset case `case-50ae2380a304e9bed584` restores the separate /DDAT0 run with a
preselected guide and a full 7 s detailed allowance.

A separate 95 s native control ordered /DDAT0, /RCON-, /TCLK and Net-(U201C-O).
Keeping existing copper and removing the three reidentified blocker segments in a
single managed plan both closed /DDAT0 and /TCLK. Final DRC was 70 opens in each
case. Fixed copper took 139.2 s after workspace entry and added three vias. Removing
the three segments took 185.0 s and added seven vias. The historical three-open gain
did not recur on this snapshot.
