//! The legality rules through JSON requests, on small boards with one rule each.

use crate::engine::handle_review_request as handle;
use serde_json::{json, Value};


pub fn pad(id: &str, net: i64, at: [f64; 2], size: [f64; 2], extra: Value) -> Value {
    let mut pad = json!({"object_id": id, "footprint_id": format!("fp:{id}"), "reference": id, "number": "1",
        "pad_type": "smd", "shape": "rect", "position": {"x_mm": at[0], "y_mm": at[1]},
        "size": {"x_mm": size[0], "y_mm": size[1]}, "rotation_deg": 0.0, "layers": ["F.Cu"],
        "net": net, "drill": null});
    for (k, v) in extra.as_object().unwrap() {
        pad[k] = v.clone();
    }
    pad
}

pub fn via(id: &str, net: i64, at: [f64; 2], size: f64, drill: f64) -> Value {
    json!({"object_id": id, "net": net, "position": {"x_mm": at[0], "y_mm": at[1]}, "size_mm": size,
           "drill_mm": drill, "layers": ["F.Cu", "B.Cu"], "via_type": "through"})
}

pub fn graph(pads: Vec<Value>, vias: Vec<Value>, keepouts: Vec<Value>) -> Value {
    json!({"schema_version": "pcb_graph.v1", "source": {"sha256": "t"},
        "board": {"copper_layers": ["F.Cu", "B.Cu"],
                  "outline_geometry": {"outer": [{"x_mm": 0, "y_mm": 0}, {"x_mm": 20, "y_mm": 0},
                                                 {"x_mm": 20, "y_mm": 20}, {"x_mm": 0, "y_mm": 20}],
                                       "cutouts": [], "circular_cutouts": []}},
        "objects": {"nets": [], "footprints": [], "pads": pads, "tracks": [], "arcs": [], "vias": vias,
                    "zones": [], "keepouts": keepouts}})
}

pub fn rules(extra: Value) -> Value {
    let mut rules = json!({"track_width_mm": 0.2, "clearance_mm": 0.2, "min_clearance_mm": 0.1,
        "via_size_mm": 0.6, "via_drill_mm": 0.3, "min_hole_to_hole_mm": 0.25,
        "min_hole_clearance_mm": 0.0, "edge_clearance_mm": 0.5, "zones_block": false,
        "thermal_min_spokes": 2});
    for (k, v) in extra.as_object().unwrap() {
        rules[k] = v.clone();
    }
    rules
}

pub fn track(net: i64, a: [f64; 2], b: [f64; 2], width: f64) -> Value {
    json!({"op": "add_track", "arguments": {"net": net, "layer": "F.Cu", "start": a, "end": b, "width_mm": width}})
}

pub fn add_via(net: i64, at: [f64; 2]) -> Value {
    json!({"op": "add_via", "arguments": {"net": net, "at": at, "size_mm": 0.3, "drill_mm": 0.15}})
}

pub fn check(graph: Value, rules: Value, ops: Vec<Value>) -> Vec<String> {
    let result = handle(
            "check_copper",
            &json!({"board_graph": graph, "rules": rules, "operations": ops}),
        )
        .unwrap();
    result["findings"]
        .as_array()
        .unwrap()
        .iter()
        .map(|f| f["kind"].as_str().unwrap().to_string())
        .collect()
}



#[test]
fn clearance_between_two_nets_is_the_larger_of_their_rules() {
    // Pad of net 2 (0.4 mm class) at x=10; a 0.2 mm track of net 1 whose edge is 0.3 mm away.
    let board = graph(
        vec![pad("P", 2, [10.0, 10.0], [1.0, 1.0], json!({}))],
        vec![],
        vec![],
    );
    let near = vec![track(
        1,
        [9.5 - 0.3 - 0.1, 5.0],
        [9.5 - 0.3 - 0.1, 15.0],
        0.2,
    )];
    assert!(check(board.clone(), rules(json!({})), near.clone()).is_empty());
    assert_eq!(
        check(board, rules(json!({"net_clearances_mm": {"2": 0.4}})), near),
        ["clearance"]
    );
}

#[test]
fn a_pad_is_measured_with_its_own_rotation_and_rounded_corners() {
    // A 2 x 0.5 mm pad turned 90 degrees is tall, not wide: a track 0.5 mm right of its centre
    // clears it.  The same pad unturned would be crossed.
    let turned = graph(
        vec![pad(
            "P",
            2,
            [10.0, 10.0],
            [2.0, 0.5],
            json!({"rotation_deg": 90.0}),
        )],
        vec![],
        vec![],
    );
    let beside = vec![track(1, [10.55, 5.0], [10.55, 15.0], 0.1)];
    assert!(check(turned, rules(json!({"clearance_mm": 0.2})), beside.clone()).is_empty());
    let flat = graph(
        vec![pad("P", 2, [10.0, 10.0], [2.0, 0.5], json!({}))],
        vec![],
        vec![],
    );
    assert_eq!(check(flat, rules(json!({})), beside), ["clearance"]);

    // A diagonal track past the corner of a 1 mm roundrect (25 % corners): the square box would
    // be 0.17 mm away (too close at 0.2 mm), the rounded copper is 0.27 mm away.
    let corner = 10.5 + 0.12 / std::f64::consts::SQRT_2 + 0.05 * std::f64::consts::SQRT_2;
    let diagonal = vec![track(
        1,
        [corner - 3.0, corner + 3.0],
        [corner + 3.0, corner - 3.0],
        0.1,
    )];
    let square = graph(
        vec![pad("P", 2, [10.0, 10.0], [1.0, 1.0], json!({}))],
        vec![],
        vec![],
    );
    assert_eq!(
        check(square, rules(json!({})), diagonal.clone()),
        ["clearance"]
    );
    let round = graph(
        vec![pad(
            "P",
            2,
            [10.0, 10.0],
            [1.0, 1.0],
            json!({"shape": "roundrect", "roundrect_rratio": 0.25}),
        )],
        vec![],
        vec![],
    );
    assert!(check(round, rules(json!({})), diagonal).is_empty());
}

#[test]
fn holes_keep_hole_clearance_from_foreign_copper_and_hole_to_hole_from_every_hole() {
    // A 0.3/0.15 via of net 2: at 0.1 mm copper clearance a track may pass 0.25 mm from its
    // centre, but Board Setup asks 0.2 mm from the hole edge (0.275 mm from the centre).
    let board = graph(vec![], vec![via("V", 2, [10.0, 10.0], 0.3, 0.15)], vec![]);
    let pass = vec![track(1, [10.3, 5.0], [10.3, 15.0], 0.1)];
    let loose = rules(json!({"clearance_mm": 0.1}));
    assert!(check(board.clone(), loose.clone(), pass.clone()).is_empty());
    let strict = rules(json!({"clearance_mm": 0.1, "min_hole_clearance_mm": 0.2}));
    assert_eq!(check(board.clone(), strict, pass), ["hole_clearance"]);
    // Same-net copper on the via is fine; a second via of the same net too close is not.
    assert!(check(
        board.clone(),
        loose.clone(),
        vec![track(2, [10.0, 10.0], [12.0, 10.0], 0.2)]
    )
    .is_empty());
    assert_eq!(
        check(board, loose, vec![add_via(2, [10.3, 10.0])]),
        ["hole_to_hole"]
    );
}

#[test]
fn unplated_hole_blocks_crossing_even_with_no_configured_hole_clearance() {
    let board = graph(vec![pad("H", -1, [10.0, 10.0], [1.0, 1.0], json!({
        "pad_type": "np_thru_hole", "shape": "circle", "layers": ["*.Cu"],
        "drill": {"x_mm": 1.0, "y_mm": 1.0}
    }))], vec![], vec![]);
    let zero = rules(json!({"min_hole_clearance_mm": 0.0}));
    assert_eq!(check(board.clone(), zero.clone(), vec![track(1, [8.0, 10.0], [12.0, 10.0], 0.2)]),
               ["hole_clearance"]);
    assert!(check(board, zero, vec![track(1, [8.0, 11.0], [12.0, 11.0], 0.2)]).is_empty());
}

#[test]
fn a_courtyard_region_relaxes_only_the_pairs_its_scope_covers() {
    // Inside courtyard P, a 0.1 mm VBUS track passes 0.12 mm from pad P (SIG) and 0.12 mm from
    // a GND zone; the netclass asks 0.2 mm, the region 0.1 mm.
    let mut board = graph(
        vec![pad("P", 2, [10.0, 10.0], [1.0, 1.0], json!({}))],
        vec![],
        vec![],
    );
    board["objects"]["nets"] = json!([{"code": 1, "name": "VBUS"}, {"code": 2, "name": "SIG"},
                                      {"code": 3, "name": "GND"}]);
    board["objects"]["zones"] = json!([{"object_id": "zone:G", "net": 3, "layers": ["F.Cu"],
        "outline": [{"x_mm": 10.84, "y_mm": 8.0}, {"x_mm": 12.0, "y_mm": 8.0},
                    {"x_mm": 12.0, "y_mm": 12.0}, {"x_mm": 10.84, "y_mm": 12.0}]}]);
    let request = |scope: Value| {
        json!({"board_graph": board.clone(), "operations": [track(1, [10.67, 9.0], [10.67, 11.0], 0.1)],
               "rules": rules(json!({"zones_block": true, "local_clearance_regions": [
            {"rule": "kicad_auto_local_clearance:P", "layers": null, "clearance_mm": 0.1,
             "polygons": [[{"x_mm": 9.0, "y_mm": 8.0}, {"x_mm": 11.0, "y_mm": 8.0},
                           {"x_mm": 11.0, "y_mm": 12.0}, {"x_mm": 9.0, "y_mm": 12.0}]],
             "scope": scope}]}))})
    };
    let blockers = |scope: Value| -> Vec<String> {
        let result = handle("check_copper", &request(scope)).unwrap();
        let mut ids: Vec<String> = result["findings"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f["against"]["object_id"].as_str().unwrap().to_string())
            .collect();
        ids.sort();
        ids
    };
    // GND's zone fill may come close to anything in the courtyard; the pad keeps the netclass.
    assert_eq!(blockers(json!({"net": "GND", "items": "zone"})), ["P"]);
    // A net scope covers the track against the pad, never against zone fill.
    assert_eq!(blockers(json!({"nets": ["VBUS"]})), ["zone:G"]);
    assert_eq!(blockers(json!({"nets": ["GND"]})), ["P", "zone:G"]);
    // A region without a scope is refused, not read as covering every pair.
    let mut unscoped = request(json!(null));
    unscoped["rules"]["local_clearance_regions"][0]
        .as_object_mut()
        .unwrap()
        .remove("scope");
    assert!(handle("check_copper", &unscoped).is_err());
}

#[test]
fn vias_stay_out_of_vias_only_keepout_areas() {
    let board = graph(
        vec![pad("D", 7, [10.0, 10.0], [0.3, 0.3], json!({}))],
        vec![],
        vec![json!({
        "object_id": "keepout:1", "layers": ["F.Cu", "B.Cu"], "forbid": {"vias": true, "tracks": false},
        "outline": [{"x_mm": 2, "y_mm": 2}, {"x_mm": 4, "y_mm": 2}, {"x_mm": 4, "y_mm": 4}, {"x_mm": 2, "y_mm": 4}]})],
    );
    assert_eq!(
        check(board.clone(), rules(json!({})), vec![add_via(5, [3.0, 3.0])]),
        ["keepout"]
    );
    assert!(check(board, rules(json!({})), vec![track(5, [1.0, 3.0], [5.0, 3.0], 0.2)]).is_empty());
}

#[test]
fn copper_keeps_the_edge_clearance_inside_the_outline() {
    let board = graph(vec![], vec![], vec![]);
    assert!(check(
        board.clone(),
        rules(json!({})),
        vec![track(1, [1.0, 1.0], [1.0, 5.0], 0.2)]
    )
    .is_empty());
    assert_eq!(
        check(
            board.clone(),
            rules(json!({})),
            vec![track(1, [0.5, 1.0], [0.5, 5.0], 0.2)]
        ),
        ["edge_clearance"]
    );
    assert_eq!(
        check(
            board,
            rules(json!({})),
            vec![track(1, [-1.0, 1.0], [-1.0, 5.0], 0.2)]
        ),
        ["edge_clearance"]
    );
}

#[test]
fn planned_items_are_checked_against_each_other_and_the_overlay() {
    let board = graph(vec![], vec![], vec![]);
    let ops = vec![
        track(1, [5.0, 5.0], [5.0, 10.0], 0.2),
        track(2, [5.3, 5.0], [5.3, 10.0], 0.2),
    ];
    let result = handle(
            "check_copper",
            &json!({"board_graph": board, "rules": rules(json!({})), "operations": ops}),
        )
        .unwrap();
    assert_eq!(result["findings"][0]["operation_index"], 1);
    assert_eq!(result["finding_count"], 1);
    let overlay = handle(
            "check_copper",
            &json!({"board_graph": graph(vec![], vec![], vec![]), "rules": rules(json!({})),
            "operations": [track(2, [5.3, 5.0], [5.3, 10.0], 0.2)],
            "extra_copper": [track(1, [5.0, 5.0], [5.0, 10.0], 0.2)]}),
        )
        .unwrap();
    assert_eq!(overlay["clear"], false);
}

#[test]
fn a_missing_scalar_rule_is_refused() {
    let mut partial = rules(json!({}));
    partial.as_object_mut().unwrap().remove("min_hole_clearance_mm");
    let error = handle("check_copper", &json!({"board_graph": graph(vec![], vec![], vec![]), "rules": partial}));
    assert!(error.unwrap_err().contains("min_hole_clearance_mm"));
}

#[test]
fn reserved_thermal_spokes_and_vias_in_pads_are_refused() {
    // A GND pad thermally joined to a GND pour: of its four spokes the first two (up, left) are
    // reserved for the board's two required spokes; the right one stays free.
    let mut board = graph(
        vec![pad("G", 2, [10.0, 10.0], [1.0, 1.0], json!({}))],
        vec![],
        vec![],
    );
    let corners = [[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]];
    board["objects"]["zones"] = json!([{"object_id": "zone:gnd", "net": 2, "layers": ["F.Cu"],
        "outline": corners.iter().map(|c| json!({"x_mm": c[0], "y_mm": c[1]})).collect::<Vec<_>>(),
        "clearance_mm": 0.2, "min_thickness_mm": 0.25, "pad_connection": "thermal",
        "thermal_gap_mm": 0.5, "thermal_bridge_width_mm": 0.5},
        {"object_id": "zone:fillet", "net": 2, "layers": ["F.Cu"], "teardrop_type": "padvia",
         "pad_connection": "solid", "outline": [
             {"x_mm": 9.8, "y_mm": 9.8}, {"x_mm": 10.8, "y_mm": 10.0},
             {"x_mm": 9.8, "y_mm": 10.2}]}]);
    let left = track(1, [8.6, 8.0], [8.6, 12.0], 0.2);
    let right = track(1, [11.4, 8.0], [11.4, 12.0], 0.2);
    assert_eq!(
        check(board.clone(), rules(json!({})), vec![left]),
        ["thermal_spoke"]
    );
    assert!(check(board.clone(), rules(json!({})), vec![right]).is_empty());
    // A via inside a pad is refused even on the pad's own net.
    assert_eq!(
        check(board, rules(json!({})), vec![add_via(2, [10.0, 10.0])]),
        ["via_in_pad"]
    );
}



fn explain(graph: &Value, rules: &Value, object_id: &str, net: i64) -> Value {
    handle("explain_obstacle", &json!({"board_graph": graph, "rules": rules,
                                            "object_id": object_id, "net": net}))
        .unwrap()
}

#[test]
fn a_pads_keepout_is_where_check_copper_starts_refusing_a_track() {
    // A 1 mm pad of a 0.4 mm-class net; a 0.2 mm track of net 1 must keep its centre
    // 0.5 + 0.4 + 0.1 = 1.0 mm from the pad centre.
    let board = graph(vec![pad("P", 2, [10.0, 10.0], [1.0, 1.0], json!({}))], vec![], vec![]);
    let rules = rules(json!({"net_clearances_mm": {"2": 0.4}}));
    let answer = explain(&board, &rules, "fp:P", 1);
    let row = &answer["shapes"][0];
    assert_eq!((row["rule"].as_str(), row["layer"].as_str()), (Some("clearance"), Some("F.Cu")));
    assert_eq!(row["owner_footprint_id"], "fp:P");
    assert!((row["required_mm"].as_f64().unwrap() - 0.4).abs() < 1e-9);
    let edge = row["blocked_rect_mm"]["max_x_mm"].as_f64().unwrap();
    assert!((edge - 11.0).abs() < 1e-6, "{edge}");
    let at = |x: f64| check(board.clone(), rules.clone(), vec![track(1, [x, 5.0], [x, 15.0], 0.2)]);
    assert!(at(edge + 0.01).is_empty());
    assert_eq!(at(edge - 0.01), ["clearance"]);

    // The pad's own net routes through it.
    assert_eq!(explain(&board, &rules, "P", 2)["modelled"], false);
}

#[test]
fn a_corridor_is_sealed_exactly_when_check_copper_refuses_the_straight_track() {
    let a = pad("A", 1, [2.0, 10.0], [1.0, 1.0], json!({}));
    let b = pad("B", 1, [18.0, 10.0], [1.0, 1.0], json!({}));
    let wall = pad("W", 2, [10.0, 10.0], [1.0, 4.0], json!({}));
    let ask = |pads: Vec<Value>| {
        handle("explain_connection", &json!({"board_graph": graph(pads, vec![], vec![]),
                "rules": rules(json!({})), "start_pad_id": "A", "end_pad_id": "B"}))
            .unwrap()
    };
    let sealed = ask(vec![a.clone(), b.clone(), wall]);
    assert_eq!(sealed["analysis"]["verdict"], "sealed");
    assert_eq!(sealed["analysis"]["primary_blockers"][0]["object_id"], "W");
    assert_eq!(sealed["analysis"]["placement_variable_hint"], true);
    let open = ask(vec![a, b]);
    assert_eq!(open["analysis"]["verdict"], "pass");
    assert_eq!(open["intersecting_objects"], json!([]));
}

fn wall(id: &str, net: i64, a: [f64; 2], b: [f64; 2], width: f64) -> Value {
    json!({"object_id": id, "net": net, "layer": "F.Cu", "width_mm": width,
           "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}})
}

#[test]
fn seal_check_names_the_pad_new_copper_closes_in_unless_the_same_copper_connects_it() {
    // Two walls and the board edge leave P (net 2) one way out; copper of net 1 across that mouth
    // seals it, the same copper far below does not.
    let pads = vec![
        pad("P", 2, [10.0, 1.2], [0.5, 0.5], json!({})),
        pad("Q", 2, [10.0, 18.0], [0.5, 0.5], json!({})),
    ];
    let mut board = graph(pads, vec![], vec![]);
    board["objects"]["tracks"] = json!([
        wall("track:l", 3, [9.0, 0.6], [9.0, 2.0], 0.2),
        wall("track:r", 3, [11.0, 0.6], [11.0, 2.0], 0.2)
    ]);
    let sealing = |ops: Vec<Value>| {
        handle("seal_check", &json!({"board_graph": board, "operations": ops,
            "rules": rules(json!({"edge_clearance_mm": 0.3}))})).unwrap()["sealing"].clone()
    };
    let across = track(1, [8.0, 2.5], [12.0, 2.5], 0.2);
    let below = track(1, [8.0, 12.0], [12.0, 12.0], 0.2);
    assert_eq!(sealing(vec![across.clone(), below.clone()]),
               json!([{"by_net": 1, "by_net_name": "", "pad_id": "P", "reference": "P",
                       "net": 2, "net_name": ""}]));
    assert_eq!(sealing(vec![below]), json!([]));
    // P leaves by its own via in the same patch.
    assert_eq!(sealing(vec![across, track(2, [10.0, 1.2], [10.0, 1.7], 0.2)]), json!([]));
}
