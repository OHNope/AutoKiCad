# Measured evidence for the routing rules

This file holds the **measurements** behind `SKILL.md`'s routing rules. `SKILL.md` carries the
conclusions — the parameter to use, the ladder to walk, the trap to avoid — because that is all an
execution needs. Read a section here only when you must **defend or revisit a decision**: when a
rule's conclusion looks wrong on the board in front of you, when a caller asks why a default is
what it is, or when you are about to change one.

Do **not** read this file as part of a normal routing run. Nothing here is an instruction.

Boards referenced:
- **template** — `~/routing-test-template` (routing-test-template-v2), 13 footprints, 10 nets /
  25 connections, USB-C `J1` at 0.5 mm pitch.
- **r3** — the third full run over the template, including the human-routed reference board.
- **C06R** — `~/Documents/routing-test-c06r-controlboard`, real 80×80 board, 41 routable nets.

---

## E1. Pilot pass — 78% of r3's server time was thrown away

*Backs: Workflow step 3 pilot-pass gate; `references/concurrency.md` pilot rule.*

r3 ran three full-board negotiated passes at unproven parameters:

| pass | wall time | result |
|---|---|---|
| A | 156 s | 18/25 routed, output discarded whole |
| B | 303 s | `time_budget_exhausted`, output discarded whole |
| C | 8.8 s | 20/25 routed — the delivered candidate |

MCP server time totalled 586 s, of which 477 s (81.5%) sat in four `plan_pcb_negotiated_routes`
calls. Per-iteration: pass C ~1.5 s board-wide (25 connections / 8.8 s / 6 iterations), pass A 26 s,
pass B 151 s.

459 s of 586 s (78%) sat in A and B. A ~3 s pilot over ≤3 connections separates the viable
parameter set from the rejected ones before the full net set is ever opened. The follow-up run with
the pilot gate converged on the main pass in one shot: zero rip-up, zero discarded pass.

Rejected parameter sets are the pilot's most reusable output. Record them.

## E2. Delegation threshold — net count measured the wrong quantity

*Backs: operating rule 12; `references/concurrency.md`.*

A **10-net / 25-connection** run — far under the retired 40-net / 100-connection delegation
threshold — burned **269,043 tokens over 89 tool calls** in a worker digesting four 273–425 KB
negotiated-plan artifacts. The isolation clearly paid, and the net-count threshold would have
forbidden it. Artifact volume and trial count are the real drivers.

## E3. Layer / `allow_vias` — forcing one layer is 18× slower and worse

*Backs: Workflow step 3, "do not disable vias on the first pass of a two-layer board".*

Same nets, same `grid_mm=0.1`, same 6 detailed iterations, `layer`/`allow_vias` the only variable:

| configuration | result | wall time | `metrics.history_resource_count` |
|---|---|---|---|
| `F.Cu` + `allow_vias=false` | 18/25 | 156.1 s | 5427 |
| `auto` + `allow_vias=true` | 20/25 | 8.8 s | 1588 |

Forcing one layer makes the contention unsolvable, so negotiation history cost accumulates without
bound and each iteration's search space grows with it.

## E4. Fine-grid-everywhere — the `time_budget_exhausted` trap

*Backs: Workflow step 3, two-stage grid.*

All 10 nets at `grid_mm=0.05` burned a **420 s budget on 2 iterations** (151 s/iteration, against
26 s/iteration at `grid_mm=0.1`) and stopped `time_budget_exhausted`, converting 8 failures into
`budget` shapes that prove nothing.

The lattice was never the limiting factor: it already carried `levels: 3` down to
`finest_step_mm: 0.025` while reporting only 4 of 35 target pads `aligned`. The cost is board-wide
scope, not resolution — take the fine grid to the failing subset.

The working shape is coarse-then-fine: one pass at `grid_mm=0.1` over all 10 nets → 20/25,
`negotiation_stop_reason:"max_iterations"`; then a second pass at `grid_mm=0.05` over **only** the
ordinary nets that drew no copper (`Net-(J1-CC1)`).

## E5. Grid refinement opens a "geometry" verdict

*Backs: rule 1 (`geometry` = closed at this resolution); rule 2 step 1.*

At `grid_mm=0.1`, 7 connections inside J1's USB-C pad array returned `geometry` and
pointed at displacement of J1 itself. At `grid_mm=0.05` the same 7 routed with the
placement untouched. At 0.5 mm pitch with a 0.2 mm track and 0.2 mm clearance the legal centreline
window contains no 0.1 mm lattice point, so A\* truthfully reported the space *it can reach* as
exhausted.

## E6. Plane nets: a zone connects GND, plain track does not

*Backs: Workflow step 3, "decide each plane-oriented net's carrier"; operating rule 3.*

Template board, GND pour on F.Cu + B.Cu: closed all **35 GND pads, 4 bridge groups and 11 MST
edges**, leaving **2.716 mm** of GND track plus one stitching via. The board's only genuine GND
topology decision (U1.1→SW2.1, 12.106 mm) *disappeared* — the pour covers both candidate paths at
once.

Track-only counter-experiment: an external shape-based autorouter pulled **126.67 mm** of GND track
and still **failed** — the 35 GND pads ended split 18 + 17. Plain-track GND does not connect on this
board at all.

## E7. Zone timing — both orders measured

*Backs: Workflow step 3, zone-timing decision rule.*

**Zone-after (measured, template + the follow-up run).** Routing signals first cut the F.Cu pour
into 4 islands and cost **7 `update_pcb_workspace_zone` calls / 35.2 s** plus one hand-placed
stitching via to converge. In the follow-up run the signal pass converged in one shot, yet **4 of
the 7 applied patches (0003/0004/0005/0007) were repairs of zone consequences**: the pour fragmented
into 3 pieces, 4 `starved_thermal` findings, and a stitching via that would not fit. Every signal
did claim its channel with no pour in the way, with `zones_block` left off.

**Zone-first (measured 2026-08-14, `routing-test-20260814-r1`, same board and same placement as the
zone-after runs above).** Order was `zone → pilot → main`; the pilot ledger is keyed by board hash,
so a pour applied after the pilot discards it and the main pass is refused. Zone-first means the
pilot itself runs on the poured board.

| | zone-after (`50cfec17…`) | zone-first (`a21835d7…`) |
|---|---|---|
| nets / bridge groups | 11/11, 10/10 | 11/11, 10/10 |
| DRC violations / unconnected | 39 / 0 | 39 / 0 |
| applied patches | 7 | **5** |
| MCP calls / server time | 30 / 122.3 s | **23 / 76.0 s** |
| total track length | 93.920 mm (90 seg) | **90.328 mm** (86 seg) |
| signal vias | 6 | **5** (`+3.3V` went via-free) |
| F.Cu pour islands after final refill | 3 | **3** |
| acid angles (all medium, 0 acute) | 3 | **5** |
| `/usb_m`//`/usb_p` skew | 2.822 mm | 2.822 mm |

**What zone-first buys.** The four `starved_thermal` findings (J1 A1/A12/B1/B12, min spoke 2 vs
actual 1) surface on a **bare board** and are fixed in one patch with zero tracks present, so the
fix cannot perturb signals (`newly_introduced_count = 0`). It also yields the cleanest possible
evidence for §E6: pour both layers on a 0-track board and `report_pcb_open_connections(GND)` is
immediately 0 open. And it isolates the pour's intrinsic shape — freshly poured with no signals,
F.Cu and B.Cu are **1 filled polygon each**, so fragmentation is not a pour-parameter defect.

**What zone-first does *not* buy — fragmentation.** The F.Cu pour still broke into **3 polygons**
(two islands at 8.105 / 13.225 mm²) at the mandatory post-signal refill, the same count as
zone-after. The reason is structural: whichever order you pick, signal copper forces one refill
after it lands, and that refill re-pours against the tracks. **Fragmentation is caused by the
signal routing, not by the pour's timing.** Workflow step 3's claim that zone-first exposes every
pour-shaped problem on the bare board holds for `starved_thermal` and **fails** for fragmentation.

**Zone-first's own fixed cost.** One extra mandatory refill patch, and between the signal apply and
that refill the DRC reports **83 `clearance` violations** (zone clearance 0.25 vs actual 0.0000)
because the pour is stale. Those 83 are pure noise — they say the pour is stale, not that anything
is wrong with the routing, and an agent that does not know this reads them as a routing disaster.
**In a zone-first run the clearance count between signal apply and refill is unreadable; do not
act on it.**

**Net judgement on this board:** zone-first is slightly ahead (2 fewer patches, 38% less server
time, a cleaner `starved_thermal` fix) and its advertised benefit does not hold. Final DRC and
connectivity are identical under both orders, so treat the choice as a cost/diagnosability
preference, not a quality lever. Zone-after's repair cost remains *known and recurring* (roughly
half the repair patches in two separate runs); zone-first's is one refill plus a window of
unreadable DRC.

## E8. Neckdown and fine-pitch escapes

*Backs: Workflow step 3, neckdown-first and fine-grid-alone bullets.*

- `/usb_m` routed with **3 vias** by the negotiator vs **0 vias** with a 0.2 mm neck by hand. The
  auto-neckdown first pass is that fix.
- Routing `/usb_m` as an *ordinary* net at board-wide `grid_mm=0.05` produced **16.8 mm / 2 vias** —
  worse than the **9.26 mm** it got at `grid_mm=0.1` — because the A\* cost model still prefers a
  detour once a lattice point exists. A fine grid on a pair escape must be paired with the
  `special_routing_profile.v1` escape geometry (spacing-only or neckdown), or the pair stays on the
  special channel.
- Handing a differential pair to the ordinary negotiated router brought back **0.81 mm** of skew that
  the special router removes by construction.

## E9. Route order — a late multi-pad net detours +74%

*Backs: rule 3, "list long multi-footprint nets early in `route_order`".*

The default tier routes pad-pair signal nets, then multi-pad signal nets, then power trunks. An
enable line spanning several footprints (`Net-(U1-EN)`, U1→R1→C2→SW1) is a multi-pad signal net, so
it routes *after* the power trunks have claimed the horizontal corridors it needs: **36.4 mm vs a
20.9 mm hand reference, +74%**.

## E10. The r3 `/USB_5V` bridge — worked example of the channel-hold repair

*Backs: operating rule 14 (channel hold → congestion diagnosis → repair ladder).*

The router declared three `/USB_5V` connections "width-bound source-envelope sealed" and stopped. A
human routed all three at full 0.5 mm. Two separate misdiagnoses were stacked:

1. **Escape direction.** The USB-C pads escape **perpendicular to the pin row** into open board
   space, where 0.5 mm fits easily. The router was closing the parallel-to-pin-row window and
   reporting it as the verdict for the connection.
2. **Channel hold.** The A4↔A9 bridge's "no path at any width" was really a **B.Cu vertical trunk**
   across the connector region held by the `/usb_m` / `/usb_p` data tracks, which had been routed
   B.Cu across the connector. At *any* width no path existed while they held it. The negotiation
   abandoned the bridge before ever considering that rip.

The full repair trace, in the order the rule prescribes:

```
grid refinement exhausts on J1.A4↔J1.A9
  → report_pcb_congestion_region(nets=["/USB_5V"])
      → sealed cluster at J1, the bridge's corridor blocked
  → failure evidence exposes layout_feedback.layer_ripup_nets naming /usb_m + /usb_p
  → rip both (ripup_nets), re-route them F.Cu-only (allow_vias=false) → 0 vias
  → the B.Cu channel is freed
  → re-negotiate the bridge on the B.Cu trunk
```

The `/usb_m` / `/usb_p` escapes and far-side legs were F.Cu work all along, so B.Cu was never
required for them — that is what made the handoff safe. The diagnosis turned "no legal path at any
width" into a named channel-hold repair.

**Also from r3:** C3.1↔J1-A4 was declared blocked on the 0.5 mm Power width after a 0.25 mm
read-only re-solve had proven a channel exists — but displacement was never tried. A cheap read-only
`plan_pcb_local_displacement` would have settled whether moving C3 frees a legal 0.5 mm path. This is
why rule 2 requires a read-only displacement plan before a `blocked` report on a movable input.

## E11. C06R `+3.3V` — four rip-up rounds against a wrong model

*Backs: operating rule 15 (stuck detection).*

The C06R `+3.3V` run made **four useless rip-up rounds** chasing a `sealed` verdict that the engine's
bbox obstacle model had produced for copper **7.7 mm away**. The obstacle model, not the placement,
was wrong (fixed 2026-08-12: foreign tracks are swept capsules, not AABBs).

The **second** identical failure was the signal to question the model — not the fourth rip to repeat
it. A track reporting `shape:"rect"` is the stale-sidecar-binary tell.

## E12. `served_pad_count` is not a connectivity ratio

*Backs: Workflow step 7, `analyze_pcb_postfill`.*

The test run's `served_pad_count` 23/35 reads as "12 GND pads unconnected". Zero were: DRC's
`unconnected_items` listed no GND pad. It is a filled-polygon point-membership test, nothing more.

## E13. Per-layer refill is 7 calls of waste

*Backs: Workflow step 7, one-refill-per-checkpoint.*

Refilling one call per layer measured **7 calls / 35.2 s**. KiCad's zone filler is all-or-nothing —
it re-zones the whole board — so one refill plus the per-zone `filled_polygon_sha256` comparison is
both cheaper and stronger evidence than a second per-layer refill.

## E14. Context pollution — structure dumps vs read tools

*Backs: Workflow step 1, "prefer the read tools over a python/JSON structure walk".*

Dumping `workspace.json` / `pcb_graph.json` to answer "which pads are on GND and where" was the
measured context-pollution source in the template runs. The same answer is one
`read_pcb_generation_graph_slice(projection="pad_pose_compact")` call.

## E15. DRC cost is the DRC engine, not the process spawn

*Backs: Operating rule 16, and rules out "make kicad-cli resident" as a routing-speed fix.*

A 30-call profile showed `kicad_cli` at 85.2 s of 122.3 s total (70%), which reads like per-call
process overhead. Measured on the C06R board (KiCad 10.0.5):

| what | wall |
|---|---|
| `kicad-cli --version` (spawn + init, no board) | **0.48 s** |
| `kicad-cli pcb upgrade` (spawn + load + write, no DRC) | **0.91 s** |
| `kicad-cli pcb drc --severity-all` | **5.7–7.2 s** (≈20 s CPU) |
| `kicad-cli pcb drc --severity-error` | **5.8 s** — severity filtering saves nothing |

Spawn plus board load is ~0.9 s of a ~6.5 s DRC; the rest is the DRC engine, already running
multi-threaded. A resident kicad-cli/pcbnew worker would therefore recover ~14% of the DRC time,
not the 70% the profile suggests — and `pcbnew`'s Python bindings expose no JSON DRC runner
(`WriteDRCReport` emits the legacy text report), so the worker would also have to reimplement the
report schema the DRC gates treat as ground truth.

The win is not running the DRC twice. Two changes landed 2026-08-14: `run_pcb_drc` is memoized on
board contents plus `.kicad_pro`/`.kicad_dru`, so a mutation's DRC and every later
`read_pcb_drc_report` on that same unchanged candidate share one run; and the patch receipt's
`required_rechecks` no longer lists `drc` when the apply already ran it. In the profiled trace that
is the whole 24.9 s of repeat `read_pcb_drc_report` plus the round-trips the recheck list provoked.

## E16. sc035hgs 3V3 replan — thermal spokes, island attach, stub fold-back

*Backs: "Thermal-spoke reservation", incremental attach in "Copper modes", and the stub rule in
`references/tool-semantics.md`.*

KiCad 10.0.5, 4-layer camera adapter, F.Cu GND pour (`clearance 0.2`, `thermal_gap 0.3`,
`thermal_bridge_width 0.3`, `min_thickness 0.2`), `min_resolved_spokes 2`. The call: `nets
["3V3"]`, `high_speed_keepout /CSI_*`, `search.via_cost 1`, rip-up of the four items between the
J1-side B.Cu end (153,109) and R28.2. Every result below was applied to a copy, refilled and
checked with `kicad-cli pcb drc --severity-all`.

| build / board | new copper | `starved_thermal` | dangling | unconnected |
|---|---|---|---|---|
| before the fix | J1.1 path re-drawn, via (154,107.375), F.Cu y=107.108 onto R28.2 | 1 (U5.3) | 2 (one already on the board) | 0 |
| after, as filed | B.Cu (153,109)→(153.592,108.408)→(156,108.408), 0 vias | 0 | 0 | 0 |
| after, R28 B.Cu stub removed, reservation off | via (154.892,107.108), F.Cu onto R28.2 | 1 (U5.3), predicted by `thermal_spoke_findings` | 0 | 0 |
| after, R28 B.Cu stub removed, reservation on | B.Cu under R28.2, via (158,107.108), F.Cu from the east | 0 | 0 | 0 |
| after, with `pad_escape_stub_plan` R28.2 `x_plus` 0.7 | as filed / via at the stub end | 0 | 0 | 0 |

U5.3 (1.0 x 0.5, oval) has two real spokes: -y and -x (under the body); +x lands among R25.2 and
its /TRIG_3V3 track, +y in U5.2's clearance. A track at y=107.108 kills -y. Before the fix, the
stub plan returned `post_solve_disconnected`: the search ran through R28.2 to the stub end and
folded back, the stub was deduped as covered, and the prune dropped the run because it looked only
at its free end.

Spoke model against the refilled fill (a probe just outside each pad edge along each spoke axis),
16 thermal pads / 64 spokes: 63 agree. Before the board-edge clearance was modelled, J1.17's
spoke towards the edge read viable while KiCad clips the fill 0.5 mm from Edge.Cuts. The
remaining miss (R25.1 180°) is pessimistic: the model calls the spoke dead, KiCad keeps a
narrowed one.

`remove_net_copper {dangling_only}` on the before-cleanup copy (DOVDD_1V8, /XSHUTDN_3V3,
/LED_STROBE, DVDD_1V5) removed 14 of the 21 items the session had removed by id. It trimmed
/LED_STROBE back to its T at (151.7,102.896), the same trim the session made by hand, and left
DRC at 0 `track_dangling` / `via_dangling` / unconnected. The other 7 by-id removals are not
dangling by KiCad's rule, so they stay: four DVDD_1V5 tracks of a parallel loop whose ends both
touch the real route, two /XSHUTDN_3V3 tracks of a loop into U4.2, and one track inside J1.5.
