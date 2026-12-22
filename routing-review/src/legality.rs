//! The one legality model of copper: the project's clearance, hole, edge, keep-out and thermal
//! rules, asked of drawn or proposed copper.  It judges and explains; it never proposes a route.
//!
//! Every method takes `board_graph` + `rules`:
//!
//! - `check_copper {operations, extra_copper?, removed_object_ids?}` -> findings (`check`).
//! - `judge_candidates {candidates, extra_copper?, removed_object_ids?}` -> one verdict each.
//! - `required_clearances {pairs}` -> the clearance each pair of items keeps.
//! - `seal_check {operations, removed_object_ids?}` -> the pads the copper closes in (`escape`).
//! - `explain_obstacle {object_id, net?, probe?, width_mm?, layers?}` -> the keep-out regions the
//!   object casts for a probe track or via (`explain`).
//! - `explain_connection {start_pad_id, end_pad_id, width_mm?, margin_mm?, max_objects?}` -> the
//!   corridor between two pads, its obstacles and whether a straight track fits (`explain`).

mod board;
mod check;
mod copper;
mod escape;
mod explain;
mod geom;
mod rules;
#[cfg(test)]
mod tests;
mod thermal;

use board::{string_list, Board};
use check::Session;
use rules::RuleSet;
use serde_json::Value;

pub const METHODS: &[&str] = &[
    "check_copper",
    "judge_candidates",
    "required_clearances",
    "seal_check",
    "explain_obstacle",
    "explain_connection",
];

fn session(params: &Value) -> Result<Session, String> {
    let graph = params.get("board_graph").filter(|g| !g.is_null()).ok_or("board_graph is required")?;
    let board = Board::parse(graph)?;
    let rules = RuleSet::parse(params.get("rules").unwrap_or(&Value::Null), &board)?;
    Ok(Session::new(board, rules))
}

fn list<'a>(params: &'a Value, key: &str) -> Result<&'a [Value], String> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(&[]),
        Some(Value::Array(a)) => Ok(a),
        Some(_) => Err(format!("{key} must be a list")),
    }
}

/// Answer one of `METHODS`.
pub fn handle(method: &str, params: &Value) -> Result<Value, String> {
    let s = session(params)?;
    let removed = string_list(params.get("removed_object_ids"));
    match method {
        "check_copper" => s.check_copper(list(params, "operations")?, list(params, "extra_copper")?, &removed),
        "judge_candidates" => {
            s.judge_candidates(list(params, "candidates")?, list(params, "extra_copper")?, &removed)
        }
        "required_clearances" => s.required_clearances(list(params, "pairs")?),
        "seal_check" => escape::seal_check(&s, list(params, "operations")?, &removed),
        "explain_obstacle" => explain::explain_obstacle(&s, params),
        "explain_connection" => explain::explain_connection(&s, params),
        _ => Err(crate::rpc::coded("unknown_method", format!("unknown method: {method}"))),
    }
}
