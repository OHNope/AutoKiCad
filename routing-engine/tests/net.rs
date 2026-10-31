//! `route` behaviour for one multi-pad net: topology, kept copper, escape and its diagnosis.

mod common;

use common::*;
use routing_engine::proto::Engine;
use serde_json::{json, Value};

fn wall(id: &str, net: i64, a: [f64; 2], b: [f64; 2], width: f64) -> Value {
    json!({"object_id": id, "net": net, "layer": "F.Cu", "width_mm": width,
           "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}})
}

fn route(g: &Value, pads: &[&str], extra: Value) -> Value {
    let mut params = json!({"board_graph": g, "rules": rules(json!({})), "nets": [{"pad_ids": pads}],
        "layers": ["F.Cu"], "allow_vias": false,
        "search": {"grid_mm": 0.25, "max_expansions": 400_000, "deadline_ms": 20_000}});
    for (k, v) in extra.as_object().unwrap() {
        params[k] = v.clone();
    }
    Engine::default().handle("route", &params).unwrap()
}

fn legal(g: &Value, result: &Value) {
    assert_eq!(result["success"], true, "{result}");
    assert!(check(
        g.clone(),
        rules(json!({})),
        result["operations"].as_array().unwrap().clone()
    )
    .is_empty());
}

#[test]
fn kept_copper_joins_its_pads_and_a_new_pad_tees_onto_it() {
    let pads = vec![
        pad("A", 1, [3.0, 8.0], [1.0, 1.0], json!({})),
        pad("B", 1, [17.0, 8.0], [1.0, 1.0], json!({})),
        pad("C", 1, [10.0, 13.0], [1.0, 1.0], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["tracks"] = json!([wall("track:ab", 1, [3.0, 8.0], [17.0, 8.0], 0.2)]);

    let kept = route(&g, &["A", "B", "C"], json!({}));
    legal(&g, &kept);
    assert_eq!(kept["metrics"]["preserved_connection_count"], 1);
    assert_eq!(kept["connections"].as_array().unwrap().len(), 1);
    assert_eq!(kept["connections"][0]["target"]["kind"], "track");
    // A perpendicular T: straight up from C onto the track.
    assert_eq!(
        kept["connections"][0]["paths"][0]["points"],
        json!([[10.0, 13.0], [10.0, 8.0]])
    );

    let replaced = route(&g, &["A", "B", "C"], json!({"mode": "replace"}));
    legal(&g, &replaced);
    assert_eq!(
        replaced["operations"][0],
        json!({"op": "remove_track", "target": {"object_id": "track:ab"}})
    );
    assert_eq!(replaced["connections"].as_array().unwrap().len(), 2);
}

#[test]
fn a_route_that_would_seal_another_nets_pad_goes_around_it() {
    // P (net 2, partner Q elsewhere) sits in a pocket under the top edge, open only downwards;
    // the straight A-B line at y = 2.5 would close the pocket.
    let pads = vec![
        pad("A", 1, [3.0, 2.5], [0.5, 0.5], json!({})),
        pad("B", 1, [17.0, 2.5], [0.5, 0.5], json!({})),
        pad("P", 2, [10.0, 1.2], [0.5, 0.5], json!({})),
        pad("Q", 2, [10.0, 18.0], [0.5, 0.5], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["tracks"] = json!([
        wall("track:l", 3, [9.0, 0.6], [9.0, 2.0], 0.2),
        wall("track:r", 3, [11.0, 0.6], [11.0, 2.0], 0.2)
    ]);
    let mut r = rules(json!({}));
    r["edge_clearance_mm"] = json!(0.3);
    let result = Engine::default()
        .handle("route", &json!({"board_graph": g, "rules": r, "nets": [{"pad_ids": ["A", "B"]}], "layers": ["F.Cu"],
            "allow_vias": false, "search": {"grid_mm": 0.25, "max_expansions": 400_000, "deadline_ms": 20_000}}))
        .unwrap();
    assert_eq!(result["success"], true, "{result}");
    assert_eq!(result["metrics"]["enclosures_avoided"], 1);
    assert!(result["metrics"]["length_mm"].as_f64().unwrap() > 14.5);
}

#[test]
fn a_pad_only_a_neck_can_leave_is_kept_open_when_its_net_may_neck() {
    // P (net 2, 0.4 mm nominal) sits in a 0.6 mm-wide pocket under the top edge: only a neck
    // gets out, and the straight A-B line at y = 2.5 would close the pocket's mouth.  Judged
    // at its nominal width P has no way out to lose; with necks on it has one, and A-B keeps it.
    let pads = vec![
        pad("A", 1, [3.0, 2.5], [0.5, 0.5], json!({})),
        pad("B", 1, [17.0, 2.5], [0.5, 0.5], json!({})),
        pad("P", 2, [10.0, 1.2], [0.3, 0.3], json!({})),
        pad("Q", 2, [10.0, 18.0], [0.5, 0.5], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["tracks"] = json!([
        wall("track:l", 3, [9.6, 0.6], [9.6, 2.0], 0.2),
        wall("track:r", 3, [10.4, 0.6], [10.4, 2.0], 0.2)
    ]);
    let r = rules(json!({"edge_clearance_mm": 0.3, "net_track_widths_mm": {"2": 0.4}}));
    let route_ab = |escape: Value| {
        Engine::default()
            .handle("route", &json!({"board_graph": g, "rules": r, "nets": [{"pad_ids": ["A", "B"]}],
                "layers": ["F.Cu"], "allow_vias": false, "escape": escape,
                "search": {"grid_mm": 0.25, "max_expansions": 400_000, "deadline_ms": 20_000}}))
            .unwrap()
    };
    let nominal = route_ab(json!({}));
    assert_eq!(nominal["metrics"]["enclosures_avoided"], 0, "{nominal}");
    let necked = route_ab(json!({"neck": true}));
    assert_eq!(necked["success"], true, "{necked}");
    assert_eq!(necked["metrics"]["enclosures_avoided"], 1, "{necked}");
}

#[test]
fn seal_check_reports_the_group_that_closes_another_nets_pad_and_keeps_the_rest() {
    // The pocket of the reroute test: copper of net 1 across its mouth seals P (net 2); the same
    // copper far below does not.  The sealing group is left out of what the next group sees.
    let pads = vec![
        pad("P", 2, [10.0, 1.2], [0.5, 0.5], json!({})),
        pad("Q", 2, [10.0, 18.0], [0.5, 0.5], json!({})),
    ];
    let mut g = graph(pads, vec![], vec![]);
    g["objects"]["tracks"] = json!([
        wall("track:l", 3, [9.0, 0.6], [9.0, 2.0], 0.2),
        wall("track:r", 3, [11.0, 0.6], [11.0, 2.0], 0.2)
    ]);
    let r = rules(json!({"edge_clearance_mm": 0.3}));
    let result = Engine::default()
        .handle("seal_check", &json!({"board_graph": g, "rules": r, "groups": [
            [track(1, [8.0, 2.5], [12.0, 2.5], 0.2)],
            [track(1, [8.0, 12.0], [12.0, 12.0], 0.2)]]}))
        .unwrap();
    assert_eq!(result["sealing"], json!([{"group": 0, "pad_id": "P", "reference": "P", "net": 2, "net_name": ""}]));
}

#[test]
fn a_pad_too_tight_for_the_width_reports_the_width_and_clearance_that_fit() {
    // A 0.4 mm-pitch row of 0.23 mm pads: a 0.2 mm track keeps only 0.185 mm from the
    // neighbours, so no direction leaves the middle pad at 0.2 mm clearance.
    let mut pads: Vec<Value> = (0..5)
        .map(|k| {
            pad(
                &format!("J{k}"),
                10 + k,
                [9.2 + 0.4 * k as f64, 10.0],
                [0.23, 1.0],
                json!({"footprint_id": "fp:J"}),
            )
        })
        .collect();
    pads[2]["net"] = json!(1);
    pads.push(pad("T", 1, [10.0, 16.0], [1.0, 1.0], json!({})));
    let g = graph(pads, vec![], vec![]);
    let result = route(&g, &["J2", "T"], json!({}));
    assert_eq!(result["failure_kind"], "pin_field_width", "{result}");
    let row = &result["pin_field"][0];
    assert_eq!(row["fitting_width_mm"], 0.17);
    assert_eq!(row["clearance_for_nominal_mm"], 0.18);
}
