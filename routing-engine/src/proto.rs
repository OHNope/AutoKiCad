//! The engine's request surface: handshake, board sessions and the methods on them.
//!
//! - `ping` -> `protocol_version`, `graph_schema`, `capabilities`; a caller that names another
//!   `protocol_version` is refused.
//! - `load_board {board_graph, rules}` -> `board_handle`: the board is parsed, its rules
//!   checked and its copper indexed once; the handle is a digest of graph and rules, so loading
//!   the same board twice returns the same handle.
//! - `unload_board {board_handle}`.
//! - `check_copper {board_handle | board_graph + rules, operations, extra_copper?,
//!   removed_object_ids?}` -> findings (`check`).  Passing the graph inline is the
//!   one-process-per-call mode tests use.
//! - `explain_obstacle {board_handle | board_graph + rules, object_id, net?, probe?, width_mm?,
//!   layers?}` -> the keep-out regions the object casts for a probe track or via (`explain`).
//! - `explain_connection {board_handle | board_graph + rules, start_pad_id, end_pad_id, width_mm?,
//!   margin_mm?, max_objects?}` -> the corridor between two pads, its obstacles and whether a
//!   straight track fits (`explain`).
//! - `route {board_handle | board_graph + rules, nets: [{pad_ids}], layers, allow_vias, search,
//!   topology?, mode?, partial_ok?}` -> the net's routed tree or a staged failure (`route`).
//!   R3 routes one net per request.
//!
//! A malformed request is an RPC error; an answer about the board (including "not clear") is a
//! result.

use crate::board::{Board, GRAPH_SCHEMA};
use crate::check::Session;
use crate::rules::RuleSet;
use serde_json::{json, Value};
use std::collections::HashMap;

pub const PROTOCOL_VERSION: i64 = 1;

/// The revision this binary was built from (`build.rs`), reported by `ping` as plan provenance.
pub const BUILD: &str = env!("ROUTING_ENGINE_BUILD");

/// Separates a stable error code from its message inside an `Err(String)`.
const CODE_SEPARATOR: char = '\u{1f}';

/// An `Err` message carrying a stable error code, which the RPC answer reports as
/// `error.data.error_code`; an uncoded message reports `invalid_request`.
pub fn coded(code: &str, message: impl Into<String>) -> String {
    format!("{code}{CODE_SEPARATOR}{}", message.into())
}

/// `(error_code, message)` of an `Err` produced by this crate.
pub fn split_error(error: &str) -> (&str, &str) {
    error.split_once(CODE_SEPARATOR).unwrap_or(("invalid_request", error))
}
pub const CAPABILITIES: [&str; 12] = [
    "load_board",
    "unload_board",
    "check_copper",
    "inline_board",
    "route_net",
    "route_pair",
    "plan_global_routes",
    "explain_obstacle",
    "explain_connection",
    "seal_check",
    "cost_guides",
    "cost_planes",
];

#[derive(Default)]
pub struct Engine {
    sessions: HashMap<String, Session>,
}

/// FNV-1a, enough to name a session (not a security digest).
fn digest(bytes: &[u8]) -> String {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in bytes {
        h ^= *b as u64;
        h = h.wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("{h:016x}")
}

fn session(params: &Value) -> Result<Session, String> {
    let graph = params
        .get("board_graph")
        .filter(|g| !g.is_null())
        .ok_or("board_graph is required")?;
    let board = Board::parse(graph)?;
    let rules = RuleSet::parse(params.get("rules").unwrap_or(&Value::Null), &board)?;
    Ok(Session::new(board, rules))
}

fn ops<'a>(params: &'a Value, key: &str) -> Result<&'a [Value], String> {
    match params.get(key) {
        None | Some(Value::Null) => Ok(&[]),
        Some(Value::Array(a)) => Ok(a),
        Some(_) => Err(format!("{key} must be a list of operations")),
    }
}

impl Engine {
    pub fn handle(&mut self, method: &str, params: &Value) -> Result<Value, String> {
        match method {
            "ping" => {
                if let Some(v) = params.get("protocol_version").and_then(Value::as_i64) {
                    if v != PROTOCOL_VERSION {
                        return Err(coded(
                            "protocol_mismatch",
                            format!("protocol_version {v} requested; this engine speaks {PROTOCOL_VERSION}"),
                        ));
                    }
                }
                Ok(
                    json!({"pong": true, "engine": "routing-engine", "protocol_version": PROTOCOL_VERSION,
                          "build": BUILD, "graph_schema": GRAPH_SCHEMA, "capabilities": CAPABILITIES}),
                )
            }
            "load_board" => {
                let key =
                    serde_json::to_vec(&json!([params.get("board_graph"), params.get("rules")]))
                        .map_err(|e| e.to_string())?;
                let handle = format!("board:{}", digest(&key));
                if !self.sessions.contains_key(&handle) {
                    self.sessions.insert(handle.clone(), session(params)?);
                }
                let s = &self.sessions[&handle];
                Ok(
                    json!({"success": true, "board_handle": handle, "board_sha256": s.board.source_sha256,
                          "counts": {"pads": s.board.pads.len(), "tracks": s.board.tracks.len(),
                                     "vias": s.board.vias.len(), "zones": s.board.zones.len(),
                                     "keepouts": s.board.keepouts.len(), "layers": s.board.layers.len()}}),
                )
            }
            "unload_board" => {
                let handle = params
                    .get("board_handle")
                    .and_then(Value::as_str)
                    .ok_or("board_handle is required")?;
                Ok(json!({"success": true, "unloaded": self.sessions.remove(handle).is_some()}))
            }
            "explain_obstacle" | "explain_connection" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                match method {
                    "explain_obstacle" => crate::explain::explain_obstacle(s, params),
                    _ => crate::explain::explain_connection(s, params),
                }
            }
            "check_copper" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                let removed: Vec<String> =
                    crate::board::string_list(params.get("removed_object_ids"));
                s.check_copper(
                    ops(params, "operations")?,
                    ops(params, "extra_copper")?,
                    &removed,
                )
            }
            "route" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                crate::route::route(s, params)
            }
            "plan_global_routes" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                crate::coarse::plan_global_routes(s, params)
            }
            "seal_check" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                crate::escape::seal_check(s, params)
            }
            "route_pair" => {
                let inline;
                let s = match params.get("board_handle").and_then(Value::as_str) {
                    Some(handle) => self
                        .sessions
                        .get(handle)
                        .ok_or_else(|| coded("unknown_board_handle", format!("unknown board_handle {handle}")))?,
                    None => {
                        inline = session(params)?;
                        &inline
                    }
                };
                crate::pair::route_pair(s, params)
            }
            _ => Err(coded("unknown_method", format!("unknown method: {method}"))),
        }
    }
}
