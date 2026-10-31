# routing-review

The read-only routing review for kicad-auto, as one binary (`routing-review`) speaking
line-delimited JSON-RPC on stdin/stdout.  Routing itself is [`routing-engine`](../routing-engine);
this crate never routes and never writes a board.

Methods:

| Method | What it answers |
| --- | --- |
| `check_connectivity` | whether two same-net pads are joined by the board's copper plus the request's `operations` |
| `evaluate_route_quality` | the board review vector (length, vias, bends, octilinear style gate, parallel runs, fragments) |
| `evaluate_candidate` | connectivity of `net_pad_groups` plus the review vector, on the in-memory projection of `operations` |
| `evaluate_differential_pairs` | pair identification (declared, netclass, name convention) and per-pair skew/spacing/coupling review |

The Python bridge is `kicad-auto-mcp/src/kicad_auto_mcp/pcb/pcb_routing_review.py`.  It finds the
binary through `KICAD_AUTO_ROUTING_REVIEW_BIN`, else the Cargo workspace's `target/{release,debug}/`
under any ancestor of the installed package; a missing binary fails with the build command.

```sh
cargo build --release   # at the repository root (the workspace builds routing-engine too)
```

The routing benchmark measures with a review binary built at the revision pinned in
`benchmarks/routing/ruler.lock.json`, not with this checkout's.
