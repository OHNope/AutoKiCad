//! `check_copper` behaviour through JSON requests, on small boards with one rule each.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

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
        let result = Engine::default().handle("check_copper", &request(scope)).unwrap();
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
    assert!(Engine::default().handle("check_copper", &unscoped).is_err());
}

#[test]
fn vias_stay_out_of_the_high_speed_keepout_and_keepout_areas() {
    let board = graph(
        vec![pad("D", 7, [10.0, 10.0], [0.3, 0.3], json!({}))],
        vec![],
        vec![json!({
        "object_id": "keepout:1", "layers": ["F.Cu", "B.Cu"], "forbid": {"vias": true, "tracks": false},
        "outline": [{"x_mm": 2, "y_mm": 2}, {"x_mm": 4, "y_mm": 2}, {"x_mm": 4, "y_mm": 4}, {"x_mm": 2, "y_mm": 4}]})],
    );
    let keepout = rules(
        json!({"high_speed_keepout": {"net_codes": [7], "distance_mm": 1.0, "exempt_net_codes": [3]}}),
    );
    assert_eq!(
        check(
            board.clone(),
            keepout.clone(),
            vec![add_via(5, [10.8, 10.0])]
        ),
        ["high_speed_keepout"]
    );
    assert!(check(
        board.clone(),
        keepout.clone(),
        vec![add_via(3, [10.8, 10.0])]
    )
    .is_empty());
    assert_eq!(
        check(board.clone(), keepout.clone(), vec![add_via(5, [3.0, 3.0])]),
        ["keepout"]
    );
    // Tracks may cross a vias-only keepout.
    assert!(check(board, keepout, vec![track(5, [1.0, 3.0], [5.0, 3.0], 0.2)]).is_empty());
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
    let result = Engine::default()
        .handle(
            "check_copper",
            &json!({"board_graph": board, "rules": rules(json!({})), "operations": ops}),
        )
        .unwrap();
    assert_eq!(result["findings"][0]["operation_index"], 1);
    assert_eq!(result["finding_count"], 1);
    let overlay = Engine::default()
        .handle(
            "check_copper",
            &json!({"board_graph": graph(vec![], vec![], vec![]), "rules": rules(json!({})),
            "operations": [track(2, [5.3, 5.0], [5.3, 10.0], 0.2)],
            "extra_copper": [track(1, [5.0, 5.0], [5.0, 10.0], 0.2)]}),
        )
        .unwrap();
    assert_eq!(overlay["clear"], false);
}

#[test]
fn sessions_handshake_and_missing_rules_fail_closed() {
    let mut engine = Engine::default();
    assert!(engine
        .handle("ping", &json!({"protocol_version": 99}))
        .is_err());
    assert_eq!(
        engine.handle("ping", &json!({})).unwrap()["graph_schema"],
        "pcb_graph.v1"
    );
    let mut partial = rules(json!({}));
    partial
        .as_object_mut()
        .unwrap()
        .remove("min_hole_clearance_mm");
    let error = engine.handle(
        "load_board",
        &json!({"board_graph": graph(vec![], vec![], vec![]), "rules": partial}),
    );
    assert!(error.unwrap_err().contains("min_hole_clearance_mm"));
    let loaded = engine
        .handle(
            "load_board",
            &json!({"board_graph": graph(vec![], vec![], vec![]), "rules": rules(json!({}))}),
        )
        .unwrap();
    let handle = loaded["board_handle"].as_str().unwrap().to_string();
    let result = engine
        .handle(
            "check_copper",
            &json!({"board_handle": handle, "operations": [track(1, [5.0, 5.0], [6.0, 5.0], 0.2)]}),
        )
        .unwrap();
    assert_eq!(result["clear"], true);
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
