//! `route_pair` behaviour (the coupled differential-pair router), through JSON requests.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

/// A 0.2 mm pair from x = 3 to x = 17; `inverted` swaps the polarities at the far end.
fn pair_board(inverted: bool) -> Value {
    let (p2, n2) = if inverted { (10.4, 9.6) } else { (9.6, 10.4) };
    let pads = vec![
        pad("P1", 1, [3.0, 9.6], [0.4, 0.4], json!({})), pad("N1", 2, [3.0, 10.4], [0.4, 0.4], json!({})),
        pad("P2", 1, [17.0, p2], [0.4, 0.4], json!({})), pad("N2", 2, [17.0, n2], [0.4, 0.4], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["nets"] = json!([{"code": 1, "name": "D_P"}, {"code": 2, "name": "D_N"}]);
    g
}

fn route_pair(g: &Value) -> Value {
    route_pair_within(g, 0.1)
}

fn route_pair_within(g: &Value, skew_limit_mm: f64) -> Value {
    Engine::default()
        .handle("route_pair", &json!({"board_graph": g, "rules": rules(json!({})),
            "net_pad_groups": [["P1", "P2"], ["N1", "N2"]], "layers": ["F.Cu"], "allow_vias": false,
            "pitch_mm": 0.45, "skew_limit_mm": skew_limit_mm, "escape_radius_mm": 1.0,
            "search": {"grid_mm": 0.1, "max_expansions": 200_000, "deadline_ms": 20_000}}))
        .unwrap()
}

fn assert_tuned_and_clean(g: Value, result: &Value) {
    assert_eq!(result["success"], true, "{result}");
    // Whatever skew the corners and fan-outs leave ends within skew_limit_mm (0.1).
    assert!(result["metrics"]["skew_mm"].as_f64().unwrap() <= 0.1, "{}", result["metrics"]);
    let ops = result["operations"].as_array().unwrap().clone();
    assert!(check(g, rules(json!({})), ops).is_empty());
}

#[test]
fn a_straight_pair_couples_at_its_pitch_with_matched_lengths() {
    let g = pair_board(false);
    let result = route_pair(&g);
    assert_eq!(result["inversion"], "none");
    assert_tuned_and_clean(g, &result);
}

#[test]
fn an_inverted_pair_routes_on_one_layer_by_turning_back() {
    // No vias: the lanes cannot cross, so the pair winds round to swap its order (in the body
    // or in a fan-out) and the bumps pay back what the winding costs the inner lane.
    let g = pair_board(true);
    let result = route_pair(&g);
    assert_eq!(result["metrics"]["via_counts"], json!([0, 0]), "{result}");
    assert_tuned_and_clean(g, &result);
}

#[test]
fn a_pair_within_its_skew_budget_gets_no_bumps_and_one_past_it_is_tuned_back_inside() {
    // 2026-10-31 runs: a 0.9 mm skew under a 2.0 mm budget got six bumps tuned to zero, a dense
    // sawtooth that broke the coupling.
    let g = pair_board(true);
    let plain = route_pair_within(&g, 5.0);
    assert_eq!(plain["success"], true, "{plain}");
    let skew = plain["metrics"]["skew_mm"].as_f64().unwrap();
    assert!(skew > 0.05, "the inverted pair must carry some skew to test with: {skew}");
    assert_eq!(plain["metrics"]["bumps"], 0, "{}", plain["metrics"]);
    let budget = skew / 2.0;
    let tuned = route_pair_within(&g, budget);
    assert_eq!(tuned["success"], true, "{tuned}");
    let left = tuned["metrics"]["skew_mm"].as_f64().unwrap();
    assert!(left <= budget + 1e-6, "tuned back inside {budget}: {}", tuned["metrics"]);
    assert!(left > 1e-3, "tuned only back inside the budget, not to zero: {}", tuned["metrics"]);
    assert!(tuned["metrics"]["bumps"].as_u64().unwrap() > 0, "{}", tuned["metrics"]);
}

#[test]
fn a_u_turn_pair_around_a_nested_pair_moves_out_to_tune_its_skew() {
    // 2026-11-17 sc035hgs: both ends on the bottom edge opening down, so the pair turns back
    // over a pair already routed inside its U.  The inner lane is ~1.5 mm short and its bumps
    // bulge into the U, where the nested pair hugged it with no room left.
    let pads = vec![
        pad("P1", 1, [3.0, 19.0], [0.3, 0.6], json!({})), pad("N1", 2, [3.5, 19.0], [0.3, 0.6], json!({})),
        pad("N2", 2, [16.5, 19.0], [0.3, 0.6], json!({})), pad("P2", 1, [17.0, 19.0], [0.3, 0.6], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["nets"] = json!([{"code": 1, "name": "D_P"}, {"code": 2, "name": "D_N"}, {"code": 3, "name": "IN"}]);
    let inner = |id: &str, a: [f64; 2], b: [f64; 2]| json!({"object_id": id, "net": 3, "layer": "F.Cu",
        "width_mm": 0.2, "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}});
    g["objects"]["tracks"] = json!([inner("track:l", [4.0, 19.0], [4.0, 15.0]),
        inner("track:t", [4.0, 15.0], [16.0, 15.0]), inner("track:r", [16.0, 15.0], [16.0, 19.0])]);
    let result = route_pair(&g);
    assert_eq!(result["metrics"]["via_counts"], json!([0, 0]), "{result}");
    assert_tuned_and_clean(g, &result);
}

#[test]
fn a_pair_negotiates_with_a_net_across_its_path() {
    // Net B runs top to bottom across the pair: on two layers one of them gives way.
    let mut g = pair_board(false);
    g["objects"]["pads"].as_array_mut().unwrap().extend([
        pad("B1", 3, [10.0, 3.0], [0.6, 0.6], json!({})), pad("B2", 3, [10.0, 17.0], [0.6, 0.6], json!({}))]);
    g["objects"]["nets"].as_array_mut().unwrap().push(json!({"code": 3, "name": "B"}));
    let result = Engine::default()
        .handle("route", &json!({"board_graph": g, "rules": rules(json!({})), "nets": [{"pad_ids": ["B1", "B2"]}],
            "pairs": [{"net_pad_groups": [["P1", "P2"], ["N1", "N2"]], "pitch_mm": 0.45, "skew_limit_mm": 0.1,
                       "escape_radius_mm": 1.0, "enforce_skew": true}],
            "layers": ["F.Cu", "B.Cu"], "allow_vias": true,
            "search": {"grid_mm": 0.1, "max_expansions": 200_000, "deadline_ms": 30_000}}))
        .unwrap();
    assert_eq!(result["success"], true, "{result}");
    assert_eq!(result["metrics"]["routed_connection_count"], 3);
    let pair = &result["nets"][1]["differential_pair"];
    assert!(pair["metrics"]["skew_mm"].as_f64().unwrap() <= 0.1, "{pair}");
    let ops = result["operations"].as_array().unwrap().clone();
    assert!(check(g, rules(json!({})), ops).is_empty());
}

#[test]
fn a_grid_that_quantises_to_zero_is_an_error_not_a_panic() {
    for grid in [0.0, 1e-9] {
        let error = Engine::default()
            .handle("route_pair", &json!({"board_graph": pair_board(false), "rules": rules(json!({})),
                "net_pad_groups": [["P1", "P2"], ["N1", "N2"]], "layers": ["F.Cu"], "allow_vias": false,
                "pitch_mm": 0.45, "search": {"grid_mm": grid, "max_expansions": 1000, "deadline_ms": 100}}))
            .unwrap_err();
        assert!(error.contains("search.grid_mm"), "{error}");
    }
}

#[test]
fn a_pair_whose_body_would_enclose_other_nets_pads_routes_round_them() {
    // X (net 3) and Y (net 4) sit side by side in a pocket under the top edge, open only
    // downwards, their partners far below.  The pair runs straight across just under the
    // pocket's mouth unless it keeps their way out: the body seals them, the planner hardens
    // the sealed pad's corridor and the body dips below it.
    let wall = |id: &str, x: f64| json!({"object_id": id, "net": 5, "layer": "F.Cu", "width_mm": 0.2,
        "start": {"x_mm": x, "y_mm": 0.6}, "end": {"x_mm": x, "y_mm": 2.0}});
    let pads = vec![
        pad("P1", 1, [3.0, 2.4], [0.4, 0.4], json!({})), pad("N1", 2, [3.0, 3.2], [0.4, 0.4], json!({})),
        pad("P2", 1, [17.0, 2.4], [0.4, 0.4], json!({})), pad("N2", 2, [17.0, 3.2], [0.4, 0.4], json!({})),
        pad("X", 3, [9.6, 1.2], [0.4, 0.4], json!({})), pad("Y", 4, [10.4, 1.2], [0.4, 0.4], json!({})),
        pad("XQ", 3, [5.0, 18.0], [0.4, 0.4], json!({})), pad("YQ", 4, [15.0, 18.0], [0.4, 0.4], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["nets"] = json!([{"code": 1, "name": "D_P"}, {"code": 2, "name": "D_N"}]);
    g["objects"]["tracks"] = json!([wall("track:l", 8.6), wall("track:r", 11.4)]);
    let result = route_pair(&g);
    assert_eq!(result["success"], true, "{result}");
    let avoided = result["avoided_seal"]["pad_id"].as_str().unwrap_or_default();
    assert!(["X", "Y"].contains(&avoided), "{result}");
    let ops = result["operations"].as_array().unwrap().clone();
    assert!(check(g, rules(json!({})), ops).is_empty());
}

#[test]
fn a_pair_beside_a_connector_it_does_not_end_on_routes_round_its_body() {
    // J's body (4 x 3 mm) sits on the straight line between the pair's ends; going round it
    // costs under 2 mm of track, running under it 4 mm per lane at track_factor 1.
    let g = pair_board(false);
    let body = [[8.0, 8.5], [12.0, 8.5], [12.0, 11.5], [8.0, 11.5]];
    let cost = json!({"connector_bodies": {"schema_version": "routing_connector_bodies.v1",
        "coordinate_system": "board_mm", "track_factor": 1.0,
        "bodies": [{"footprint_id": "fp:J", "reference": "J", "layer": "F.Cu", "polygons_mm": [body],
                    "own_nets": [], "pad_field_mm": null}]}});
    let result = Engine::default()
        .handle("route_pair", &json!({"board_graph": g, "rules": rules(json!({})),
            "net_pad_groups": [["P1", "P2"], ["N1", "N2"]], "layers": ["F.Cu"], "allow_vias": false,
            "pitch_mm": 0.45, "skew_limit_mm": 0.1, "escape_radius_mm": 1.0, "cost": cost,
            "search": {"grid_mm": 0.1, "max_expansions": 200_000, "deadline_ms": 20_000}}))
        .unwrap();
    assert_eq!(result["success"], true, "{result}");
    let inside = |x: f64, y: f64| x > 8.0 && x < 12.0 && y > 8.5 && y < 11.5;
    for route in result["routes"].as_array().unwrap() {
        for path in route["paths"].as_array().unwrap() {
            let pts: Vec<[f64; 2]> = path["points"].as_array().unwrap().iter()
                .map(|p| [p[0].as_f64().unwrap(), p[1].as_f64().unwrap()]).collect();
            for w in pts.windows(2) {
                for k in 0..=20 {
                    let t = k as f64 / 20.0;
                    let (x, y) = (w[0][0] + (w[1][0] - w[0][0]) * t, w[0][1] + (w[1][1] - w[0][1]) * t);
                    assert!(!inside(x, y), "lane under the body at ({x}, {y}): {path}");
                }
            }
        }
    }
    let ops = result["operations"].as_array().unwrap().clone();
    assert!(check(g, rules(json!({})), ops).is_empty());
}
