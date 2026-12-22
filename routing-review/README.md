# routing-review

The read-only routing review for kicad-auto, as one binary (`routing-review`) speaking
line-delimited JSON-RPC on stdin/stdout. It never routes and never writes a board.

Methods:

| Method | What it answers |
| --- | --- |
| `check_connectivity` | whether two same-net pads are joined by the board's copper plus the request's `operations` |
| `evaluate_route_quality` | the board review vector (length, vias, bends, octilinear style gate, parallel runs, fragments) |
| `evaluate_differential_pairs` | pair identification (declared, netclass, name convention) and per-pair skew/spacing/coupling review |
| `check_copper` | clearance, hole, edge and keepout violations of the added copper |
| `judge_candidates` | which of a list of candidate items are legal, or the first rule each breaks |
| `required_clearances` | the clearance the rules require between items |
| `seal_check` | pads of other nets the added copper leaves without a way out |
| `check_pad_pairs` | which pad pairs the board's copper joins |
| `explain_obstacle`, `explain_connection` | what blocks a segment or point, and what lies around a connection |
| `board_style_gate` | the octilinear style gate on the whole board |

The Python bridge is `kicad-auto-mcp/src/kicad_auto_mcp/pcb/pcb_review_binary.py`.  It finds the
binary through `KICAD_AUTO_ROUTING_REVIEW_BIN`, else the Cargo workspace's `target/{release,debug}/`
under any ancestor of the installed package; a missing binary fails with the build command.

```sh
cargo build --release   # at the repository root
```
