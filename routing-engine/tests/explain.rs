//! `explain_obstacle` answers with the keep-out `check_copper` enforces.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

fn explain(graph: &Value, rules: &Value, object_id: &str, net: i64) -> Value {
    Engine::default()
        .handle("explain_obstacle", &json!({"board_graph": graph, "rules": rules,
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
        Engine::default()
            .handle("explain_connection", &json!({"board_graph": graph(pads, vec![], vec![]),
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
