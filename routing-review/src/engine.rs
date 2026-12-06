//! Review request dispatch and JSON parameter decoding.

use crate::diff_pair_quality;
use crate::scoring::{self, QualityOptions};
use serde_json::{json, Value};
mod parse;
use parse::*;

/// The read-only review methods alone.  The `routing-review` binary serves only these: the
/// Python side's connectivity gate and review vectors, and -- built once
/// at a pinned revision -- the benchmark's frozen measuring side.
pub fn handle_review_request(method: &str, params: &Value) -> Result<Value, String> {
    match method {
        "ping" => Ok(json!({"pong": true, "engine": "routing-review",
                           "source_digest": env!("ROUTING_SOURCE_DIGEST")})),
        "evaluate_candidate" => evaluate_candidate(params),
        "check_connectivity" => check_connectivity(params),
        "check_pad_pairs" => check_pad_pairs(params),
        "board_style_gate" => scoring::board_style_gate(parse_board_graph(params)?),
        "evaluate_route_quality" => evaluate_route_quality(params),
        "evaluate_differential_pairs" => evaluate_differential_pairs(params),
        _ => Err(crate::rpc::coded("unknown_method", format!("routing-review serves only review methods, not {}", method))),
    }
}

/// Parse the review-vector quality options from a JSON-RPC params object.
fn parse_quality_options(params: &Value, compiled: &Value) -> Result<QualityOptions, String> {
    let differential_pairs: Option<Vec<Vec<i64>>> =
        params.get("differential_pairs").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_array().map(|a| {
                    a.iter()
                        .map(|inner| {
                            inner
                                .as_array()
                                .map(|x| x.iter().filter_map(|y| y.as_i64()).collect::<Vec<i64>>())
                                .unwrap_or_default()
                        })
                        .collect()
                })
            }
        });
    let stackup_entries: Option<Vec<(String, String, Option<f64>)>> =
        params.get("stackup_entries").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_array().map(|a| {
                    a.iter()
                        .filter_map(|item| {
                            let name = item.get("name").and_then(|x| x.as_str())?;
                            let kind = item.get("kind").and_then(|x| x.as_str())?;
                            let thickness = item.get("thickness_mm").and_then(|x| x.as_f64());
                            Some((name.to_string(), kind.to_string(), thickness))
                        })
                        .collect()
                })
            }
        });
    let _ = compiled;
    Ok(QualityOptions {
        nets: params.get("nets").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_array()
                    .map(|a| a.iter().filter_map(|x| x.as_i64()).collect())
            }
        }),
        fragment_threshold_mm: parse_f64(params, "fragment_threshold_mm", 0.5),
        parallel_window_mm: params.get("parallel_window_mm").and_then(|v| {
            if v.is_null() {
                None
            } else {
                v.as_f64()
            }
        }),
        parallel_min_overlap_mm: parse_f64(params, "parallel_min_overlap_mm", 2.0),
        length_ratio_threshold: parse_f64(params, "length_ratio_threshold", 1.6),
        exempt_differential_pairs: parse_bool(params, "exempt_differential_pairs", true),
        differential_pairs,
        parallel_criterion: parse_str(params, "parallel_criterion", "fixed"),
        parallel_height_multiplier: parse_f64(params, "parallel_height_multiplier", 2.0),
        stackup_entries,
        stackup_status: parse_str(params, "stackup_status", "not_requested"),
        profile_applied: parse_bool(params, "profile_applied", true),
    })
}

fn parse_operations(params: &Value) -> Vec<Value> {
    params
        .get("operations")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default()
}

/// Score one routed candidate in memory (`evaluate_candidate`).
fn evaluate_candidate(params: &Value) -> Result<Value, String> {
    let graph = parse_board_graph(params)?;
    let operations = parse_operations(params);
    let groups = parse_string_list_of_lists(params, "net_pad_groups");
    let compiled = params
        .get("style_profile")
        .and_then(|v| v.as_object())
        .map(|_| params["style_profile"].clone());
    let compiled = compiled.unwrap_or_else(|| serde_json::json!({}));
    let opts = parse_quality_options(params, &compiled)?;
    let verify_connectivity = parse_bool(params, "verify_connectivity", true);
    scoring::evaluate_candidate(
        graph,
        &operations,
        &groups,
        &compiled,
        verify_connectivity,
        &opts,
    )
}

/// Union-find pad-to-pad connectivity (`check_connectivity`).
fn check_connectivity(params: &Value) -> Result<Value, String> {
    let graph = parse_board_graph(params)?;
    let start_pad_id = parse_str(params, "start_pad_id", "");
    let end_pad_id = parse_str(params, "end_pad_id", "");
    if start_pad_id.is_empty() || end_pad_id.is_empty() {
        return Err("start_pad_id/end_pad_id required".to_string());
    }
    let copper = scoring::project_copper(graph, &parse_operations(params))?;
    let layer = params
        .get("layer")
        .and_then(|v| if v.is_null() { None } else { v.as_str() });
    scoring::check_pad_connectivity(graph, &copper, &start_pad_id, &end_pad_id, layer)
}

fn check_pad_pairs(params: &Value) -> Result<Value, String> {
    let graph = parse_board_graph(params)?;
    let pairs: Vec<[String; 2]> = serde_json::from_value(params["pairs"].clone())
        .map_err(|err| format!("invalid pad pairs: {err}"))?;
    let copper = scoring::project_copper(graph, &parse_operations(params))?;
    let endpoints = pairs.iter().map(|[start, end]| (start.as_str(), end.as_str()));
    let checks = crate::connectivity::check_pad_pairs(graph, &copper, endpoints, params["layer"].as_str())?;
    Ok(json!({"checks": checks}))
}

/// Full review vector over an already-routed board (`evaluate_route_quality`).
fn evaluate_route_quality(params: &Value) -> Result<Value, String> {
    let graph = parse_board_graph(params)?;
    let copper = scoring::project_copper(graph, &parse_operations(params))?;
    let compiled = params
        .get("style_profile")
        .and_then(|v| v.as_object())
        .map(|_| params["style_profile"].clone());
    let compiled = compiled.unwrap_or_else(|| serde_json::json!({}));
    let opts = parse_quality_options(params, &compiled)?;
    scoring::evaluate_route_quality(graph, &copper, &compiled, &opts)
}

/// Full differential-pair symmetry/skew/coupling review (`evaluate_differential_pairs`).
fn evaluate_differential_pairs(params: &Value) -> Result<Value, String> {
    let graph = parse_board_graph(params)?;
    let declared_pairs: Vec<Value> = params
        .get("declared_pairs")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let netclasses = params.get("netclasses").cloned().unwrap_or_else(|| {
        serde_json::json!({
            "status": "absent", "path": null, "classes": {}, "assignments": {}, "patterns": []
        })
    });
    let dru_text = params
        .get("dru_text")
        .and_then(|v| if v.is_null() { None } else { v.as_str() })
        .map(|s| s.to_string());
    let dru_path = params
        .get("dru_path")
        .and_then(|v| if v.is_null() { None } else { v.as_str() })
        .map(|s| s.to_string());
    let nets = params.get("nets").and_then(|v| {
        if v.is_null() {
            None
        } else {
            v.as_array()
                .map(|a| a.iter().filter_map(|x| x.as_i64()).collect::<Vec<i64>>())
        }
    });
    diff_pair_quality::evaluate_differential_pairs(
        graph,
        &declared_pairs,
        &netclasses,
        dru_text.as_deref(),
        dru_path.as_deref(),
        nets.as_deref(),
        parse_f64(params, "sample_step_mm", 0.1),
        params
            .get("coupling_window_mm")
            .and_then(|v| if v.is_null() { None } else { v.as_f64() }),
        parse_f64(params, "assumed_max_skew_mm", 1.0),
        parse_f64(params, "assumed_uncoupled_span_mm", 5.0),
    )
}
