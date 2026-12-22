//! The read-only review methods (`check_connectivity`, `evaluate_route_quality`,
//! `evaluate_differential_pairs`) over line-delimited JSON-RPC on stdin/stdout.
//!
//! It also holds the copper legality rules (`legality`: `check_copper`, `seal_check`, ...).  Nothing
//! here proposes a route: the agent draws the copper, this binary judges it.  The Python side
//! reaches every method through `kicad_auto_mcp/pcb/pcb_review_binary.py`.
//!
//! Determinism contract: no output depends on `std::collections::HashMap` iteration order;
//! ordered maps use `IndexMap`.

mod diff_pair_quality;
mod engine;
mod geometry;
mod json;
mod legality;
mod planar;
mod connectivity;
mod rpc;
mod scoring;
#[cfg(test)]
mod tests;

fn main() {
    rpc::serve(engine::handle_review_request);
}
