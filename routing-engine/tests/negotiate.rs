//! `route` behaviour for a batch of nets (PathFinder negotiation), through JSON requests.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

/// Net A runs left to right and net B top to bottom across a 20 mm board: on one layer they
/// must cross.
fn crossing(pad_at: f64) -> Value {
    let (lo, hi) = (pad_at, 20.0 - pad_at);
    let pads = vec![
        pad("A1", 1, [lo, 10.0], [1.0, 1.0], json!({})),
        pad("A2", 1, [hi, 10.0], [1.0, 1.0], json!({})),
        pad("B1", 2, [10.0, lo], [1.0, 1.0], json!({})),
        pad("B2", 2, [10.0, hi], [1.0, 1.0], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["nets"] = json!([{"code": 1, "name": "A"}, {"code": 2, "name": "B"}]);
    g
}

fn route(g: &Value, layers: &[&str], allow_vias: bool, negotiation: Value) -> Value {
    Engine::default()
        .handle(
            "route",
            &json!({"board_graph": g, "rules": rules(json!({})),
            "nets": [{"pad_ids": ["A1", "A2"]}, {"pad_ids": ["B1", "B2"]}], "layers": layers,
            "allow_vias": allow_vias, "negotiation": negotiation,
            "search": {"grid_mm": 0.25, "max_expansions": 200_000, "deadline_ms": 20_000}}),
        )
        .unwrap()
}

#[test]
fn crossing_nets_settle_with_one_of_them_on_the_other_layer() {
    let g = crossing(4.0);
    let result = route(&g, &["F.Cu", "B.Cu"], true, json!({}));
    assert_eq!(result["success"], true, "{result}");
    assert_eq!(result["metrics"]["negotiation_stop_reason"], "converged");
    // Round 1 lets them overlap; the negotiation moves one of them, and the final pass leaves
    // both straight (no detour kept from the contest).
    assert!(result["metrics"]["negotiation_rounds"].as_u64().unwrap() > 1);
    assert_eq!(result["metrics"]["via_count"], 2);
    assert!(
        (result["metrics"]["length_mm"].as_f64().unwrap() - 24.0).abs() < 1e-6,
        "{}",
        result["metrics"]
    );
    let ops = result["operations"].as_array().unwrap().clone();
    assert!(check(g, rules(json!({})), ops).is_empty());
}

#[test]
fn a_batch_that_cannot_settle_names_its_hotspot_and_fails_closed() {
    // One layer, and the pads sit against the edge: neither net can go round the other.
    let g = crossing(1.0);
    let result = route(&g, &["F.Cu"], false, json!({"max_rounds": 4}));
    assert_eq!(result["success"], false);
    assert_eq!(result["failure_kind"], "congestion", "{result}");
    assert_eq!(result["operations"], json!([]));
    assert_eq!(result["metrics"]["negotiation_stop_reason"], "max_rounds");
    let spot = &result["congestion_hotspots"][0];
    assert_eq!(spot["nets"], json!(["A", "B"]));
    let c = spot["center_mm"].as_array().unwrap();
    // Where they cross (the crossing slides along the nets from round to round).
    assert!(
        (c[0].as_f64().unwrap() - 10.0).abs() < 2.0 && (c[1].as_f64().unwrap() - 10.0).abs() < 2.0,
        "{spot}"
    );
}

fn route_with_cost(g: &Value, cost: Value) -> Result<Value, String> {
    Engine::default().handle(
        "route",
        &json!({"board_graph": g, "rules": rules(json!({})),
        "nets": [{"pad_ids": ["A1", "A2"]}, {"pad_ids": ["B1", "B2"]}], "layers": ["F.Cu", "B.Cu"],
        "allow_vias": true, "cost": cost,
        "search": {"grid_mm": 0.25, "max_expansions": 200_000, "deadline_ms": 20_000}}),
    )
}

#[test]
fn an_unknown_cost_key_is_refused_not_ignored() {
    let refused = route_with_cost(&crossing(4.0), json!({"bogus_term": 1}));
    let text = format!("{refused:?}");
    assert!(text.contains("unknown key") && text.contains("bogus_term"), "{text}");
}

#[test]
fn guides_are_versioned_and_only_add_cost() {
    let corridor = json!({"net": 1, "polyline_mm": [[4.0, 10.0], [16.0, 10.0]], "half_width_mm": 0.5});
    let discount = route_with_cost(&crossing(4.0), json!({"guides": {
        "schema_version": "routing_guides.v1", "coordinate_system": "board_mm",
        "outside_factor": 0.5, "pad_exempt_radius_mm": 0.5, "corridors": [corridor]}}));
    assert!(format!("{discount:?}").contains("outside_factor must be >= 1"));
    let unversioned = route_with_cost(&crossing(4.0), json!({"guides": {
        "coordinate_system": "board_mm", "outside_factor": 2.0, "pad_exempt_radius_mm": 0.5,
        "corridors": [corridor]}}));
    assert!(format!("{unversioned:?}").contains("schema_version"));
    let guided = route_with_cost(&crossing(4.0), json!({"guides": {
        "schema_version": "routing_guides.v1", "coordinate_system": "board_mm",
        "outside_factor": 3.0, "pad_exempt_radius_mm": 0.5, "corridors": [corridor]}})).unwrap();
    assert_eq!(guided["success"], true, "{guided}");
}
