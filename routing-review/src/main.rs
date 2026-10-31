//! The read-only review methods (`check_connectivity`, `evaluate_route_quality`,
//! `evaluate_differential_pairs`, `evaluate_candidate`) over line-delimited JSON-RPC on stdin/stdout.
//!
//! Routing itself is `routing-engine`; the Python side reaches every review method here
//! (`kicad_auto_mcp/pcb/pcb_routing_review.py`).  `benchmarks/routing/bench.py ruler` builds the
//! review binary at the revision pinned in `benchmarks/routing/ruler.lock.json`; any other method
//! is an error, so a measuring path that starts depending on a router method fails loudly.
//!
//! Determinism contract: no output depends on `std::collections::HashMap` iteration order;
//! ordered maps use `IndexMap`.

mod diff_pair_quality;
mod engine;
mod geometry;
mod json;
mod planar;
mod connectivity;
mod rpc;
mod scoring;
#[cfg(test)]
mod tests;

fn main() {
    rpc::serve(engine::handle_review_request);
}
