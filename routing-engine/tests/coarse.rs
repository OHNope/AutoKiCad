//! `plan_global_routes` (the coarse planner) behaviour, through JSON requests.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

/// Nets A (y = 8) and B (y = 12) cross a net-9 wall at x = 10 whose only gap, at y = 10, takes
/// one track.
fn board() -> Value {
    let pads = vec![
        pad("A1", 1, [3.0, 8.0], [0.6, 0.6], json!({})), pad("A2", 1, [17.0, 8.0], [0.6, 0.6], json!({})),
        pad("B1", 2, [3.0, 12.0], [0.6, 0.6], json!({})), pad("B2", 2, [17.0, 12.0], [0.6, 0.6], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    let wall = |id: &str, a: f64, b: f64| json!({"object_id": id, "net": 9, "layer": "F.Cu", "width_mm": 0.5,
        "start": {"x_mm": 10.0, "y_mm": a}, "end": {"x_mm": 10.0, "y_mm": b}});
    g["objects"]["tracks"] = json!([wall("track:w1", 0.5, 9.3), wall("track:w2", 10.7, 19.5)]);
    g
}

fn plan(groups: Value) -> Value {
    Engine::default()
        .handle("plan_global_routes", &json!({"board_graph": board(), "rules": rules(json!({})),
            "nets": groups.as_array().unwrap().iter().map(|g| json!({"pad_ids": g})).collect::<Vec<_>>(), "layers": ["F.Cu"], "allow_vias": false, "coarse_grid_mm": 1.0}))
        .unwrap()
}

#[test]
fn two_nets_through_a_one_track_gap_overflow_there() {
    let one = plan(json!([["A1", "A2"]]));
    assert_eq!(one["status"], "routable", "{one}");
    // The corridor crosses the wall at the gap.
    let corridor = &one["nets"][0]["connections"][0]["corridors"][0]["points"];
    let pts: Vec<(f64, f64)> = corridor.as_array().unwrap().iter()
        .map(|p| (p[0].as_f64().unwrap(), p[1].as_f64().unwrap())).collect();
    assert!(pts.windows(2).any(|w| w[0].1 == 10.0 && w[1].1 == 10.0 && w[0].0.min(w[1].0) < 10.0
        && w[0].0.max(w[1].0) > 10.0), "{corridor}");

    let both = plan(json!([["A1", "A2"], ["B1", "B2"]]));
    assert_eq!(both["status"], "congested", "{both}");
    assert_eq!(both["layout_feedback"]["required"], true);
    let hot = &both["congestion_hotspots"][0];
    assert_eq!(hot["at"], json!([10.0, 10.0]), "{hot}");
    assert_eq!(hot["overflow"], 1);
    assert_eq!(both["overflow_resource_feedback"]["node:F.Cu:10:10"], 1, "{}", both["overflow_resource_feedback"]);
}

#[test]
fn a_gap_between_two_footprints_is_a_blocking_cluster_naming_them() {
    // The same squeeze, the wall now two footprints' pads (W1 above the gap, W2 below) with a
    // third footprint (R1) clear of it.
    let pads = vec![
        pad("A1", 1, [3.0, 8.0], [0.6, 0.6], json!({})), pad("A2", 1, [17.0, 8.0], [0.6, 0.6], json!({})),
        pad("B1", 2, [3.0, 12.0], [0.6, 0.6], json!({})), pad("B2", 2, [17.0, 12.0], [0.6, 0.6], json!({})),
        pad("W1", 9, [10.0, 4.9], [0.5, 9.3], json!({})), pad("W2", 9, [10.0, 15.1], [0.5, 9.3], json!({})),
        pad("R1", 5, [14.0, 3.0], [0.6, 0.6], json!({})),
    ];
    let plan = Engine::default()
        .handle("plan_global_routes", &json!({"board_graph": graph(pads, vec![], vec![]), "rules": rules(json!({})),
            "nets": [{"pad_ids": ["A1", "A2"]}, {"pad_ids": ["B1", "B2"]}], "layers": ["F.Cu"], "allow_vias": false,
            "coarse_grid_mm": 1.0}))
        .unwrap();
    let feedback = &plan["layout_feedback"];
    assert_eq!(feedback["placement_variable"], true, "{feedback}");
    let clusters = feedback["blocking_clusters"].as_array().unwrap();
    assert_eq!(clusters.len(), 1, "{feedback}");
    let cluster = &clusters[0];
    assert_eq!(cluster["footprint_ids"], json!(["fp:W1", "fp:W2"]), "{cluster}");
    assert_eq!(cluster["nets"], json!([1, 2]));
    let region = &cluster["region"];
    let (x0, x1) = (region["min_x_mm"].as_f64().unwrap(), region["max_x_mm"].as_f64().unwrap());
    let (y0, y1) = (region["min_y_mm"].as_f64().unwrap(), region["max_y_mm"].as_f64().unwrap());
    assert!(x0 < 10.0 && 10.0 < x1 && y0 < 10.0 && 10.0 < y1 && y1 - y0 <= 1.0, "{region}");
}

#[test]
fn a_zero_coarse_grid_derives_the_pitch_and_a_negative_one_is_refused() {
    let request = |grid: f64| Engine::default().handle("plan_global_routes", &json!({"board_graph": board(),
        "rules": rules(json!({})), "nets": [{"pad_ids": ["A1", "A2"]}], "layers": ["F.Cu"],
        "allow_vias": false, "coarse_grid_mm": grid}));
    assert_eq!(request(0.0).unwrap()["metrics"]["coarse_grid_source"], "finest_pad_pitch");
    assert!(request(-1.0).unwrap_err().contains("coarse_grid_mm"));
}

#[test]
fn a_signal_path_branch_is_one_connection_onto_its_trunk() {
    // rec10 env #161: an SD pull-up between host and card was an MST middle node, two escapes
    // demanded of its pad; declared, it is a branch teeing onto the host-card trunk.
    let pads = vec![
        pad("H", 1, [3.0, 8.0], [0.6, 0.6], json!({})), pad("C", 1, [17.0, 8.0], [0.6, 0.6], json!({})),
        pad("P", 1, [8.0, 10.0], [0.6, 0.6], json!({})),
    ];
    let request = |net: Value| json!({"board_graph": graph(pads.clone(), vec![], vec![]), "rules": rules(json!({})),
        "nets": [net], "layers": ["F.Cu"], "allow_vias": false, "coarse_grid_mm": 0.5});
    let demand = |plan: &Value, id: &str| plan["nets"][0]["pad_escape"].as_array().unwrap().iter()
        .find(|e| e["pad_id"] == id).unwrap()["demand"].as_u64().unwrap();
    let mst = Engine::default().handle("plan_global_routes", &request(json!({"pad_ids": ["H", "C", "P"]}))).unwrap();
    assert_eq!(demand(&mst, "P"), 2, "{mst}");

    let plan = Engine::default().handle("plan_global_routes",
        &request(json!({"pad_ids": ["H", "C", "P"], "trunk_pad_ids": ["H", "C"]}))).unwrap();
    assert_eq!(plan["status"], "routable", "{plan}");
    assert_eq!(plan["nets"][0]["topology_kind"], "signal_path_trunk");
    assert_eq!([demand(&plan, "H"), demand(&plan, "C"), demand(&plan, "P")], [1, 1, 1]);
    let topology = plan["nets"][0]["topology"].as_array().unwrap();
    assert_eq!(topology[1], json!({"start_pad_id": "P", "end_pad_id": "H", "attach_to": "net_copper"}));
    // The branch's corridor is short: it stops on the trunk's cells, not at H.
    let branch = &plan["nets"][0]["connections"][1];
    assert!(branch["grid_step_count"].as_u64().unwrap() <= 6, "{branch}");
}
