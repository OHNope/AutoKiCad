//! `route` behaviour for one two-pad connection, through JSON requests.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

/// Pads A and B of net 1, and a net-2 wall at x = 10 from `wall_from` to `wall_to` on F.Cu.
fn board(wall: Option<([f64; 2], [f64; 2])>) -> Value {
    let pads = vec![
        pad("A", 1, [3.0, 8.0], [1.0, 1.0], json!({})),
        pad("B", 1, [17.0, 11.0], [1.0, 1.0], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    if let Some((a, b)) = wall {
        g["objects"]["tracks"] = json!([{"object_id": "track:wall", "net": 2, "layer": "F.Cu", "width_mm": 0.5,
            "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}}]);
    }
    g
}

fn route(g: &Value, allow_vias: bool, budget: usize) -> Value {
    Engine::default()
        .handle(
            "route",
            &json!({"board_graph": g, "rules": rules(json!({})), "nets": [{"pad_ids": ["A", "B"]}],
            "layers": ["F.Cu", "B.Cu"], "allow_vias": allow_vias,
            "search": {"grid_mm": 0.25, "max_expansions": budget, "deadline_ms": 20_000}}),
        )
        .unwrap()
}

/// The route is legal under `check_copper`, starts and ends on the pad centres, and every
/// segment is octilinear with no right or acute corner.
fn assert_clean(g: &Value, result: &Value) {
    assert_eq!(result["success"], true, "{result}");
    let ops: Vec<Value> = result["operations"].as_array().unwrap().clone();
    assert!(check(g.clone(), rules(json!({})), ops.clone()).is_empty());
    let tracks: Vec<&Value> = ops.iter().filter(|o| o["op"] == "add_track").collect();
    assert_eq!(
        tracks.first().unwrap()["arguments"]["start"],
        json!([3.0, 8.0])
    );
    assert_eq!(
        tracks.last().unwrap()["arguments"]["end"],
        json!([17.0, 11.0])
    );
    for path in result["paths"].as_array().unwrap() {
        let pts: Vec<(f64, f64)> = path["points"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| (p[0].as_f64().unwrap(), p[1].as_f64().unwrap()))
            .collect();
        let heading = |a: (f64, f64), b: (f64, f64)| {
            let (dx, dy) = (b.0 - a.0, b.1 - a.1);
            assert!(
                dx.abs() < 1e-9 || dy.abs() < 1e-9 || (dx.abs() - dy.abs()).abs() < 1e-6,
                "not octilinear"
            );
            dy.atan2(dx).to_degrees()
        };
        for w in pts.windows(3) {
            let turn = (heading(w[1], w[2]) - heading(w[0], w[1])).rem_euclid(360.0);
            let turn = turn.min(360.0 - turn);
            assert!(turn < 46.0, "a {turn} degree corner");
        }
    }
}

#[test]
fn a_free_board_gets_a_clean_shape_from_centre_to_centre() {
    let g = board(None);
    let result = route(&g, true, 100_000);
    assert_clean(&g, &result);
    assert_eq!(result["metrics"]["shape"], "L");
    assert_eq!(result["metrics"]["via_count"], 0);
}

#[test]
fn a_selected_channel_crosses_a_front_layer_wall_under_the_board_rules() {
    let mut g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    g["objects"]["nets"] = json!([{"code": 1, "name":"SIG"}, {"code":2, "name":"WALL"}]);
    let mut engine = Engine::default();
    let mut sampling = json!({
        "deadline_ms":5000, "board_graph": g, "rules": rules(json!({})), "start_pad_id":"A", "end_pad_id":"B",
        "layers":["F.Cu","B.Cu"], "margin_mm":2.0, "pitch_mm":0.75,
    });
    let pool = engine.handle("local_channels", &sampling).unwrap();
    let mut guides = pool["candidates"][0]["guides"].clone();
    for row in guides["corridors"].as_array_mut().unwrap() {
        // The negotiated planner resolves each public net name to its board code.
        assert_eq!(row["net"], "SIG");
        row["net"] = json!(1);
    }
    guides["schema_version"] = json!("routing_guides.v1");
    guides["coordinate_system"] = json!("board_mm");
    guides["outside_factor"] = json!(1.5);
    guides["pad_exempt_radius_mm"] = json!(1.0);
    let request = json!({"board_graph":g, "rules":rules(json!({})), "nets":[{"pad_ids":["A","B"]}],
        "layers":["F.Cu","B.Cu"], "allow_vias":true, "cost":{"guides":guides},
        "search":{"grid_mm":0.125, "max_expansions":1, "deadline_ms":5000}});
    let routed = engine.handle("route", &request).unwrap();
    assert_clean(&g, &routed);
    assert_eq!(routed["metrics"]["via_count"], 2);
    // The exact named removal opens a purely front-layer route in the same window.
    sampling["layers"] = json!(["F.Cu"]);
    assert_eq!(engine.handle("local_channels", &sampling).unwrap()["candidates"], json!([]));
    sampling["ripup"] = json!({"object_ids":["track:wall"]});
    let opened = engine.handle("local_channels", &sampling).unwrap();
    assert!(!opened["candidates"].as_array().unwrap().is_empty());
    let mut soft_only = request;
    soft_only["cost"]["guides"]["try_waypoints"] = json!(false);
    assert_ne!(engine.handle("route", &soft_only).unwrap()["success"], true);
}

#[test]
fn local_channel_can_start_on_kept_copper_across_a_wall() {
    let mut g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    g["objects"]["nets"] = json!([{"code":1,"name":"SIG"},{"code":2,"name":"WALL"}]);
    g["objects"]["pads"][0]["layers"] = json!(["F.Cu","B.Cu"]);
    g["objects"]["vias"] = json!([via("via:exit", 1, [13.0, 8.0], 0.6, 0.3)]);
    g["objects"]["tracks"].as_array_mut().unwrap().push(json!({
        "object_id":"track:bridge","net":1,"layer":"B.Cu","width_mm":0.2,
        "start":{"x_mm":3.0,"y_mm":8.0},"end":{"x_mm":13.0,"y_mm":8.0}
    }));
    let mut engine = Engine::default();
    let mut request = json!({"deadline_ms":5000,"board_graph":g,"rules":rules(json!({})),
        "start_pad_id":"A","end_pad_id":"B","layers":["F.Cu"],"margin_mm":2.0,"pitch_mm":0.75});
    assert_eq!(engine.handle("local_channels", &request).unwrap()["candidates"], json!([]));
    request["use_connected_copper"] = json!(true);
    let pool = engine.handle("local_channels", &request).unwrap();
    let mut guides = pool["candidates"][0]["guides"].clone();
    let corridor = &mut guides["corridors"][0];
    assert_eq!(corridor["polyline_mm"][0], json!([13.0, 8.0]));
    corridor["net"] = json!(1);
    guides["schema_version"] = json!("routing_guides.v1");
    guides["coordinate_system"] = json!("board_mm");
    guides["outside_factor"] = json!(1.5);
    guides["pad_exempt_radius_mm"] = json!(1.0);
    let detail = json!({"board_graph":g,"rules":rules(json!({})),"nets":[{"pad_ids":["A","B"]}],
        "layers":["F.Cu"],"allow_vias":false,"cost":{"guides":guides},
        "search":{"grid_mm":0.125,"max_expansions":1,"deadline_ms":5000}});
    let routed = engine.handle("route", &detail).unwrap();
    assert_eq!(routed["success"], true, "{routed}");
    assert!(check(g, rules(json!({})), routed["operations"].as_array().unwrap().clone()).is_empty());
    request["ripup"] = json!({"object_ids":["track:bridge"]});
    assert_eq!(engine.handle("local_channels", &request).unwrap()["candidates"], json!([]));
}

#[test]
fn a_wall_with_a_gap_is_routed_through_the_gap() {
    let g = board(Some(([10.0, 1.0], [10.0, 16.0])));
    let result = route(&g, false, 200_000);
    assert_clean(&g, &result);
    assert_eq!(result["metrics"]["via_count"], 0);
}

#[test]
fn a_full_wall_takes_vias_and_without_them_is_proven_unroutable() {
    let g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    let result = route(&g, true, 200_000);
    assert_clean(&g, &result);
    assert_eq!(result["metrics"]["via_count"], 2);

    let blocked = route(&g, false, 2_000_000);
    assert_eq!(blocked["failure_kind"], "geometry");
    assert_eq!(blocked["failure_evidence"]["proven_unroutable"], true);
    let blockers = blocked["failure_evidence"]["blockers"].as_array().unwrap();
    assert!(blockers
        .iter()
        .any(|b| b["against"]["object_id"] == "track:wall"));
}

#[test]
fn a_via_type_decides_the_class_and_span_of_each_via() {
    // Four layers and a full wall on F.Cu: under `auto`, the hop to In1.Cu is a microvia that
    // spans the two layers alone; a microvia cannot join F.Cu and B.Cu.
    let mut g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    g["board"]["copper_layers"] = json!(["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]);
    let route = |layers: Value, via_type: &str| {
        Engine::default()
            .handle("route", &json!({"board_graph": g, "rules": rules(json!({})),
                "nets": [{"pad_ids": ["A", "B"]}], "layers": layers, "allow_vias": true, "via_type": via_type,
                "search": {"grid_mm": 0.25, "max_expansions": 200_000, "deadline_ms": 20_000}}))
            .unwrap()
    };
    let result = route(json!(["F.Cu", "In1.Cu"]), "auto");
    assert_clean(&g, &result);
    let vias: Vec<&Value> = result["operations"].as_array().unwrap().iter()
        .filter(|o| o["op"] == "add_via").collect();
    assert_eq!(vias.len(), 2);
    for v in vias {
        assert_eq!(v["arguments"]["via_type"], "microvia");
        assert_eq!(v["arguments"]["layers"], json!(["F.Cu", "In1.Cu"]));
    }
    let refused = route(json!(["F.Cu", "B.Cu"]), "microvia");
    assert_eq!(refused["success"], false, "{refused}");
}

#[test]
fn a_spent_budget_is_not_a_geometry_verdict() {
    let g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    let result = route(&g, false, 50);
    assert_eq!(result["success"], false);
    assert_eq!(result["failure_kind"], "budget");
    assert_eq!(result["failure_evidence"]["proven_unroutable"], false);
}

fn route_with_cost(g: &Value, cost: Value) -> Value {
    Engine::default()
        .handle(
            "route",
            &json!({"board_graph": g, "rules": rules(json!({})), "nets": [{"pad_ids": ["A", "B"]}],
            "layers": ["F.Cu", "B.Cu"], "allow_vias": true, "cost": cost,
            "search": {"grid_mm": 0.25, "max_expansions": 400_000, "deadline_ms": 20_000}}),
        )
        .unwrap()
}

#[test]
fn a_clock_keeps_away_from_a_power_track_only_when_the_roles_say_so() {
    // A power (net 2) track 0.5 mm beside the straight A-B line.
    let mut g = board(None);
    g["objects"]["pads"][1]["position"] = json!({"x_mm": 17.0, "y_mm": 8.0});
    g["objects"]["tracks"] = json!([{"object_id": "track:pwr", "net": 2, "layer": "F.Cu", "width_mm": 0.3,
        "start": {"x_mm": 4.0, "y_mm": 8.5}, "end": {"x_mm": 16.0, "y_mm": 8.5}}]);
    let plain = route_with_cost(&g, json!({}));
    assert_eq!(
        plain["paths"][0]["points"],
        json!([[3.0, 8.0], [17.0, 8.0]])
    );
    let roles = route_with_cost(&g, json!({"roles": {"1": "clock", "2": "power_trunk"}}));
    assert_eq!(roles["routing_role"], "clock");
    assert_ne!(
        roles["paths"][0]["points"],
        json!([[3.0, 8.0], [17.0, 8.0]])
    );
}

#[test]
fn many_vias_on_one_connection_are_reported_as_a_design_issue() {
    let g = board(Some(([10.0, 0.5], [10.0, 19.5])));
    let result = route_with_cost(
        &g,
        json!({"overrides": {"signal_default": {"design_issue_at": 2}}}),
    );
    assert_eq!(result["metrics"]["via_count"], 2);
    assert_eq!(
        result["design_issues"][0]["kind"],
        "routing.via_count_design_issue"
    );
}

#[test]
fn search_knobs_are_checked_where_the_request_arrives() {
    for (search, knob) in [
        (json!({"grid_mm": 1e-9, "max_expansions": 1000, "deadline_ms": 1000}), "search.grid_mm"),
        (json!({"grid_mm": 0.25, "max_expansions": 0, "deadline_ms": 1000}), "search.max_expansions"),
        (json!({"grid_mm": 0.25, "max_expansions": 1000, "deadline_ms": -1.0}), "search.deadline_ms"),
    ] {
        let error = Engine::default()
            .handle("route", &json!({"board_graph": board(None), "rules": rules(json!({})),
                "nets": [{"pad_ids": ["A", "B"]}], "layers": ["F.Cu"], "allow_vias": false,
                "search": search}))
            .unwrap_err();
        assert!(error.contains(knob), "{error}");
    }
}
