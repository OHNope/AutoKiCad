//! Unit tests for the scoring module (review vector + connectivity gate),
//! on tiny synthetic boards.

use crate::engine::handle_review_request as handle_request;
use crate::scoring::{
    check_pad_connectivity, evaluate_candidate, evaluate_route_quality,
    identify_name_convention_pairs, project_copper, QualityOptions,
};
use serde_json::{json, Value};

fn small_graph() -> Value {
    json!({
        "schema_version": "pcb_graph.v1",
        "source": {"path": "/tmp/small.kicad_pcb", "sha256": "abc123"},
        "board": {
            "format_version": "20240108",
            "copper_layers": ["F.Cu", "B.Cu"],
            "counts": {},
            "outline_bbox": {"min_x_mm": 0.0, "min_y_mm": 0.0, "max_x_mm": 10.0, "max_y_mm": 10.0},
            "outline_geometry": {"status": "exact", "outer": [
                {"x_mm": 0.0, "y_mm": 0.0}, {"x_mm": 10.0, "y_mm": 0.0},
                {"x_mm": 10.0, "y_mm": 10.0}, {"x_mm": 0.0, "y_mm": 10.0}]}
        },
        "objects": {
            "nets": [
                {"object_id": "net:1", "code": 1, "name": "SIG1"},
                {"object_id": "net:2", "code": 2, "name": "CLK+"},
                {"object_id": "net:3", "code": 3, "name": "CLK-"}
            ],
            "pads": [
                {"object_id": "pad:a", "kicad_uuid": "a", "footprint_id": "fp:j", "reference": "J1",
                 "number": "1", "pad_type": "smd", "shape": "rect",
                 "position": {"x_mm": 1.0, "y_mm": 1.0}, "size": {"x_mm": 1.0, "y_mm": 1.0},
                 "layers": ["F.Cu"], "net": 1, "net_name": "SIG1", "drill": null},
                {"object_id": "pad:b", "kicad_uuid": "b", "footprint_id": "fp:j", "reference": "J1",
                 "number": "2", "pad_type": "smd", "shape": "rect",
                 "position": {"x_mm": 5.0, "y_mm": 1.0}, "size": {"x_mm": 1.0, "y_mm": 1.0},
                 "layers": ["F.Cu"], "net": 1, "net_name": "SIG1", "drill": null},
                {"object_id": "pad:c", "kicad_uuid": "c", "footprint_id": "fp:u", "reference": "U1",
                 "number": "1", "pad_type": "smd", "shape": "rect",
                 "position": {"x_mm": 2.0, "y_mm": 6.0}, "size": {"x_mm": 1.0, "y_mm": 1.0},
                 "layers": ["F.Cu"], "net": 2, "net_name": "CLK+", "drill": null},
                {"object_id": "pad:d", "kicad_uuid": "d", "footprint_id": "fp:u", "reference": "U1",
                 "number": "2", "pad_type": "smd", "shape": "rect",
                 "position": {"x_mm": 4.0, "y_mm": 6.0}, "size": {"x_mm": 1.0, "y_mm": 1.0},
                 "layers": ["F.Cu"], "net": 3, "net_name": "CLK-", "drill": null}
            ],
            "footprints": [],
            "tracks": [], "arcs": [], "vias": [], "zones": [], "keepouts": [], "board_edges": []
        }
    })
}

fn compiled_profile() -> Value {
    json!({
        "schema_version": "compiled_style_profile.v1",
        "registry_version": "routing_factor_registry.v1",
        "profile_id": "test", "profile_version": "1.0.0",
        "factors": {},
        "local_routing_costs": {"parallel_window_mm": 0.5},
        "search_actions": {"max_via_count": 4, "front_layer_direction": "horizontal",
                           "back_layer_direction": "horizontal"},
        "board_review_metrics": {
            "metric_weight_length_mm": 1.0, "metric_weight_via_count": 10.0,
            "metric_weight_right_angle_count": 5.0, "metric_weight_parallel_risk": 5.0,
            "metric_weight_fragment_count": 2.0, "metric_weight_layer_direction": 1.0
        },
        "review_reason_map": {}
    })
}

fn straight_ops() -> Vec<Value> {
    vec![json!({"op": "add_track", "arguments": {
        "start": [1.0, 1.0], "end": [5.0, 1.0], "width_mm": 0.25,
        "layer": "F.Cu", "net": 1
    }})]
}

#[test]
fn connectivity_connected_via_projected_ops() {
    let graph = small_graph();
    let copper = project_copper(&graph, &straight_ops()).unwrap();
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", None).unwrap();
    assert!(
        result["connected"].as_bool().unwrap(),
        "straight track must connect pads"
    );
    // No copper means no connection.
    let empty = project_copper(&graph, &[]).unwrap();
    let open = check_pad_connectivity(&graph, &empty, "pad:a", "pad:b", None).unwrap();
    assert!(!open["connected"].as_bool().unwrap());
}

#[test]
fn projection_drops_removed_board_copper() {
    // The scored board is the committed one: a rip-up op removes its target
    // before scoring, as `committed_net_pad_components` already does.
    let mut graph = small_graph();
    graph["objects"]["tracks"] = json!([{
        "object_id": "segment:old", "kicad_uuid": "old",
        "start": {"x_mm": 1.0, "y_mm": 1.0}, "end": {"x_mm": 5.0, "y_mm": 1.0},
        "layer": "F.Cu", "width_mm": 0.25, "net": 1, "net_name": "SIG1"
    }]);
    graph["objects"]["vias"] = json!([{
        "object_id": "via:old", "kicad_uuid": "old-via",
        "position": {"x_mm": 3.0, "y_mm": 3.0}, "layers": ["F.Cu", "B.Cu"],
        "size_mm": 0.6, "drill_mm": 0.3, "net": 1, "net_name": "SIG1", "via_type": "through"
    }]);
    let base = project_copper(&graph, &[]).unwrap();
    assert_eq!((base.tracks.len(), base.vias.len()), (1, 1));
    let ripup = vec![
        json!({"op": "remove_track", "target": {"object_id": "segment:old", "kicad_uuid": "old"}}),
        json!({"op": "remove_via", "target": {"object_id": "via:old", "kicad_uuid": "old-via"}}),
    ];
    let copper = project_copper(&graph, &ripup).unwrap();
    assert!(copper.tracks.is_empty() && copper.vias.is_empty());
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", None).unwrap();
    assert!(!result["connected"].as_bool().unwrap(), "ripped-up copper must not connect");
}

#[test]
fn connectivity_follows_arc_tracks() {
    // Arc copper joins pads exactly like a straight track; the MCP tool and the transaction
    // gates share this check, so an arc-routed net must not read as open in either.
    let mut graph = small_graph();
    graph["objects"]["arcs"] = json!([{
        "object_id": "arc:1", "layer": "F.Cu", "net": 1, "width_mm": 0.25,
        "start": {"x_mm": 1.0, "y_mm": 1.0}, "mid": {"x_mm": 3.0, "y_mm": 2.5},
        "end": {"x_mm": 5.0, "y_mm": 1.0}
    }]);
    let copper = project_copper(&graph, &[]).unwrap();
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", None).unwrap();
    assert!(result["connected"].as_bool().unwrap(), "an arc track must connect its end pads");
    assert_eq!(result["start_copper_ids"], json!(["arc:1"]));
    assert_eq!(result["start_track_ids"], json!([]));
    let other_layer = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", Some("B.Cu")).unwrap();
    assert!(!other_layer["connected"].as_bool().unwrap(), "a layer filter must exclude the arc");
}

/// `small_graph` with only these net-1 round pads, `(id, x, y, diameter)`.
fn round_pad_graph(pads: &[(&str, f64, f64, f64)]) -> Value {
    let mut graph = small_graph();
    graph["objects"]["pads"] = pads
        .iter()
        .map(|(id, x, y, size)| json!({
            "object_id": id, "footprint_id": "fp:j", "reference": "J1", "number": id,
            "pad_type": "smd", "shape": "circle", "rotation_deg": 0.0,
            "position": {"x_mm": x, "y_mm": y}, "size": {"x_mm": size, "y_mm": size},
            "layers": ["F.Cu"], "net": 1, "net_name": "SIG1", "drill": null
        }))
        .collect();
    graph
}

fn connected(graph: &Value, operations: &[Value]) -> bool {
    let copper = project_copper(graph, operations).unwrap();
    check_pad_connectivity(graph, &copper, "pad:a", "pad:b", None).unwrap()["connected"]
        .as_bool()
        .unwrap()
}

fn track_op(start: [f64; 2], end: [f64; 2]) -> Value {
    json!({"op": "add_track", "arguments": {
        "start": start, "end": end, "width_mm": 0.1, "layer": "F.Cu", "net": 1}})
}

#[test]
fn a_round_pad_joins_copper_at_its_edge_not_at_its_bounding_box_corner() {
    let graph = round_pad_graph(&[("pad:a", 0.0, 0.0, 2.0), ("pad:b", 3.0, 0.0, 2.0)]);
    assert!(connected(&graph, &[track_op([1.05, 0.0], [1.95, 0.0])]), "edge-to-edge contact joins");
    assert!(
        !connected(&graph, &[track_op([0.9, 0.9], [2.1, 0.9])]),
        "a track through both bounding-box corners misses both circles"
    );
}

fn arc_op(kind: &str) -> Value {
    json!({"op": kind, "arguments": {
        "start": [-5.0, 0.0], "mid": [0.0, 5.0], "end": [5.0, 0.0],
        "width_mm": 0.1, "layer": "F.Cu", "net": 1}})
}

#[test]
fn an_arc_joins_what_its_curve_touches_not_what_its_chords_touch() {
    let on_chord = round_pad_graph(&[("pad:a", -5.0, 0.0, 0.5), ("pad:b", -2.5, 2.5, 0.5)]);
    assert!(!connected(&on_chord, &[arc_op("add_arc_track")]));
    let half = 5.0 * std::f64::consts::FRAC_1_SQRT_2;
    let on_curve = round_pad_graph(&[("pad:a", -5.0, 0.0, 0.5), ("pad:b", -half, half, 0.5)]);
    assert!(connected(&on_curve, &[arc_op("add_arc_track")]));
}

#[test]
fn arc_operations_change_the_projected_copper() {
    let mut graph = round_pad_graph(&[("pad:a", -5.0, 0.0, 0.5), ("pad:b", 5.0, 0.0, 0.5)]);
    assert!(!connected(&graph, &[]));
    assert!(connected(&graph, &[arc_op("add_arc_track")]), "an added arc connects");
    let mut existing = arc_op("add_arc_track")["arguments"].clone();
    for key in ["start", "mid", "end"] {
        let point = existing[key].clone();
        existing[key] = json!({"x_mm": point[0], "y_mm": point[1]});
    }
    existing["object_id"] = json!("arc:a");
    graph["objects"]["arcs"] = json!([existing]);
    assert!(connected(&graph, &[]));
    let remove = json!({"op": "remove_arc_track", "target": {"object_id": "arc:a"}});
    let result = handle_request("check_connectivity", &json!({
        "board_graph": graph, "start_pad_id": "pad:a", "end_pad_id": "pad:b",
        "operations": [remove],
    }))
    .unwrap();
    assert!(!result["connected"].as_bool().unwrap(), "a removed arc stops connecting");
}

#[test]
fn connectivity_shared_net_required() {
    let graph = small_graph();
    let copper = project_copper(&graph, &[]).unwrap();
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:c", None);
    assert!(result.is_err(), "different nets must raise");
}

#[test]
fn connectivity_joins_width_overlapping_track_fragments() {
    let graph = small_graph();
    let operations = vec![
        json!({"op": "add_track", "arguments": {
            "start": [1.0, 1.0], "end": [3.0, 1.0], "width_mm": 0.25,
            "layer": "F.Cu", "net": 1
        }}),
        json!({"op": "add_track", "arguments": {
            "start": [3.1, 1.0], "end": [5.0, 1.0], "width_mm": 0.25,
            "layer": "F.Cu", "net": 1
        }}),
    ];
    let copper = project_copper(&graph, &operations).unwrap();
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", None)
        .expect("connectivity");
    assert!(
        result["connected"].as_bool().unwrap(),
        "copper-overlapping fragments must form one component"
    );
}

#[test]
fn connectivity_uses_intermediate_through_pad_as_layer_bridge() {
    let mut graph = small_graph();
    graph["objects"]["pads"][1]["layers"] = json!(["F.Cu", "B.Cu"]);
    graph["objects"]["pads"]
        .as_array_mut()
        .unwrap()
        .push(json!({
            "object_id": "pad:bridge", "kicad_uuid": "bridge", "footprint_id": "fp:u",
            "reference": "U1", "number": "3", "pad_type": "thru_hole", "shape": "circle",
            "position": {"x_mm": 3.0, "y_mm": 1.0}, "size": {"x_mm": 1.0, "y_mm": 1.0},
            "layers": ["F.Cu", "B.Cu"], "net": 1, "net_name": "SIG1", "drill": 0.4
        }));
    let operations = vec![
        json!({"op": "add_track", "arguments": {
            "start": [1.0, 1.0], "end": [3.0, 1.0], "width_mm": 0.25,
            "layer": "F.Cu", "net": 1
        }}),
        json!({"op": "add_track", "arguments": {
            "start": [3.0, 1.0], "end": [5.0, 1.0], "width_mm": 0.25,
            "layer": "B.Cu", "net": 1
        }}),
    ];
    let copper = project_copper(&graph, &operations).unwrap();
    let result = check_pad_connectivity(&graph, &copper, "pad:a", "pad:b", None)
        .expect("connectivity");
    assert!(
        result["connected"].as_bool().unwrap(),
        "a through-pad must bridge F.Cu and B.Cu copper"
    );
}

#[test]
fn evaluate_candidate_feasible_with_ops() {
    let graph = small_graph();
    let result = evaluate_candidate(
        &graph,
        &straight_ops(),
        &[vec!["pad:a".to_string(), "pad:b".to_string()]],
        &compiled_profile(),
        true,
        &QualityOptions::default(),
    )
    .unwrap();
    assert!(result["connected"].as_bool().unwrap());
    assert_eq!(result["pad_checks"].as_array().unwrap().len(), 1);
    assert!(result["quality"]["score"].as_f64().unwrap() < 1e12);
    assert_eq!(
        result["quality"]["metrics"]["segment_count"]
            .as_i64()
            .unwrap(),
        1
    );
    assert_eq!(
        result["quality"]["metrics"]["length_mm"].as_f64().unwrap(),
        4.0
    );
    // Without copper the candidate is infeasible, but quality is still computed: the
    // review vector does not gate on connectivity.
    let empty = evaluate_candidate(
        &graph,
        &[],
        &[vec!["pad:a".to_string(), "pad:b".to_string()]],
        &compiled_profile(),
        true,
        &QualityOptions::default(),
    )
    .unwrap();
    assert!(!empty["connected"].as_bool().unwrap());
    assert_eq!(empty["quality"]["metrics"]["segment_count"].as_i64().unwrap(), 0);
}

#[test]
fn review_vector_metrics_and_per_net() {
    let graph = small_graph();
    let copper = project_copper(&graph, &straight_ops()).unwrap();
    let result = evaluate_route_quality(
        &graph,
        &copper,
        &compiled_profile(),
        &QualityOptions::default(),
    )
    .unwrap();
    assert_eq!(result["metrics"]["segment_count"].as_i64().unwrap(), 1);
    assert_eq!(result["metrics"]["net_count"].as_i64().unwrap(), 1);
    assert_eq!(result["per_net"].as_array().unwrap().len(), 1);
    let per_net = &result["per_net"].as_array().unwrap()[0];
    assert_eq!(per_net["net"].as_i64().unwrap(), 1);
    assert_eq!(per_net["routed_length_mm"].as_f64().unwrap(), 4.0);
    assert_eq!(per_net["lower_bound_mm"].as_f64().unwrap(), 4.0);
    assert_eq!(per_net["detour_ratio"].as_f64().unwrap(), 1.0);
    assert_eq!(result["score_terms"]["length_mm"].as_f64().unwrap(), 4.0);
    assert!(result["score"].as_f64().unwrap() > 0.0);
}

#[test]
fn routing_style_gate_passes_on_octilinear_copper() {
    let graph = small_graph();
    // A horizontal leg into a 45-degree leg: both on the lattice, and the turn is
    // 45 degrees, so neither of the gate's two conditions fires.
    let ops = vec![
        json!({"op": "add_track", "arguments": {
            "start": [1.0, 1.0], "end": [3.0, 1.0], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}),
        json!({"op": "add_track", "arguments": {
            "start": [3.0, 1.0], "end": [5.0, 3.0], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}),
    ];
    let copper = project_copper(&graph, &ops).unwrap();
    let result = evaluate_route_quality(
        &graph,
        &copper,
        &compiled_profile(),
        &QualityOptions::default(),
    )
    .unwrap();

    assert_eq!(
        result["routing_style_gate"]["status"].as_str().unwrap(),
        "pass"
    );
    assert_eq!(
        result["metrics"]["non_octilinear_segment_count"]
            .as_i64()
            .unwrap(),
        0
    );
    assert_eq!(result["metrics"]["right_angle_count"].as_i64().unwrap(), 0);
    assert!(result["review_items"]
        .as_array()
        .unwrap()
        .iter()
        .all(|item| item["blocking_level"] == "non_blocking"));
}

#[test]
fn routing_style_gate_fails_on_an_arbitrary_angle_track() {
    let graph = small_graph();
    // 4 across, 1 up: about 14 degrees, nowhere near the lattice.
    let ops = vec![json!({"op": "add_track", "arguments": {
        "start": [1.0, 1.0], "end": [5.0, 2.0], "width_mm": 0.25, "layer": "F.Cu", "net": 1}})];
    let copper = project_copper(&graph, &ops).unwrap();
    let result = evaluate_route_quality(
        &graph,
        &copper,
        &compiled_profile(),
        &QualityOptions::default(),
    )
    .unwrap();

    assert_eq!(
        result["metrics"]["non_octilinear_segment_count"]
            .as_i64()
            .unwrap(),
        1
    );
    let gate = &result["routing_style_gate"];
    assert_eq!(gate["status"].as_str().unwrap(), "fail");
    assert_eq!(
        gate["failing_reasons"].as_array().unwrap(),
        &vec![json!("non_octilinear_track")]
    );
    let item = result["review_items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["review_id"] == "pcb.route_quality.non_octilinear_track")
        .expect("the off-axis track must produce a review item");
    assert_eq!(item["level"].as_str().unwrap(), "must");
    assert_eq!(item["blocking_level"].as_str().unwrap(), "blocks_release");
    let evidence = &result["evidence"]["non_octilinear_segments"]
        .as_array()
        .unwrap()[0];
    assert!(
        (evidence["deviation_deg"].as_f64().unwrap() - 14.036).abs() < 1e-3,
        "got {evidence:?}"
    );
}

#[test]
fn board_style_gate_returns_every_off_axis_segment_including_unassigned_copper() {
    let mut graph = small_graph();
    let tracks: Vec<Value> = (0..40).map(|i| json!({
        "object_id": format!("segment:{i}"), "layer": "F.Cu", "net": 0,
        "start": {"x_mm": 0, "y_mm": i}, "end": {"x_mm": 4, "y_mm": i + 1}
    })).collect();
    graph["objects"]["tracks"] = json!(tracks);
    let gate = handle_request("board_style_gate", &json!({"board_graph": graph})).unwrap();
    assert_eq!(gate["status"], "fail");
    let findings = gate["non_octilinear_track"].as_array().unwrap();
    assert_eq!(findings.len(), tracks.len());
    for track in tracks {
        assert!(findings.iter().any(|f| f["object_id"] == track["object_id"]));
    }
}

#[test]
fn routing_style_gate_fails_on_a_right_angle_corner() {
    let graph = small_graph();
    // Both legs are on the lattice, so only the 90-degree junction fails. The
    // corner vertex sits in open air (no pad owns [5, 3]); a corner whose vertex
    // is inside a pad's copper is a pad-entry angle, not a style debt.
    let ops = vec![
        json!({"op": "add_track", "arguments": {
            "start": [2.0, 3.0], "end": [5.0, 3.0], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}),
        json!({"op": "add_track", "arguments": {
            "start": [5.0, 3.0], "end": [5.0, 5.0], "width_mm": 0.25, "layer": "F.Cu", "net": 1}}),
    ];
    let copper = project_copper(&graph, &ops).unwrap();
    let result = evaluate_route_quality(
        &graph,
        &copper,
        &compiled_profile(),
        &QualityOptions::default(),
    )
    .unwrap();

    assert_eq!(
        result["metrics"]["non_octilinear_segment_count"]
            .as_i64()
            .unwrap(),
        0
    );
    assert_eq!(result["metrics"]["right_angle_count"].as_i64().unwrap(), 1);
    let gate = &result["routing_style_gate"];
    assert_eq!(gate["status"].as_str().unwrap(), "fail");
    assert_eq!(
        gate["failing_reasons"].as_array().unwrap(),
        &vec![json!("right_angle_bend")]
    );
    let item = result["review_items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["review_id"] == "pcb.route_quality.right_angle_bend")
        .expect("the right angle must produce a review item");
    assert_eq!(item["blocking_level"].as_str().unwrap(), "blocks_release");
}

#[test]
fn name_convention_identification_excludes_power() {
    let mut graph = small_graph();
    // Local copper on CLK+ still belongs to the differential pair.
    graph["objects"]["zones"] = json!([{"net": 2, "teardrop_type": "padvia"}]);
    // Add VIN+/VIN- nets (power-like) and make pad pairs on them.
    graph["objects"]["nets"]
        .as_array_mut()
        .unwrap()
        .push(json!({"object_id": "net:4", "code": 4, "name": "VIN+"}));
    graph["objects"]["nets"]
        .as_array_mut()
        .unwrap()
        .push(json!({"object_id": "net:5", "code": 5, "name": "VIN-"}));
    let pairs = identify_name_convention_pairs(&graph);
    let codes: Vec<(i64, i64)> = pairs.to_vec();
    // CLK+/CLK- (nets 2/3) are identified; VIN+/VIN- are excluded.
    assert!(codes.contains(&(2, 3)));
    assert!(!codes.contains(&(4, 5)));
}

#[test]
fn rpc_handlers_dispatch() {
    let graph = small_graph();
    let candidate = handle_request("evaluate_candidate", &json!({
        "board_graph": graph,
        "operations": straight_ops(),
        "net_pad_groups": [["pad:a", "pad:b"]],
        "style_profile": compiled_profile(),
        "verify_connectivity": true,
    }))
    .unwrap();
    assert!(candidate["connected"].as_bool().unwrap());
    let connectivity = handle_request("check_connectivity", &json!({
        "board_graph": graph,
        "operations": straight_ops(),
        "start_pad_id": "pad:a",
        "end_pad_id": "pad:b",
    }))
    .unwrap();
    assert!(connectivity["connected"].as_bool().unwrap());
    let quality = handle_request("evaluate_route_quality", &json!({
        "board_graph": graph,
        "operations": straight_ops(),
        "style_profile": compiled_profile(),
    }))
    .unwrap();
    assert_eq!(quality["metrics"]["segment_count"].as_i64().unwrap(), 1);
}

