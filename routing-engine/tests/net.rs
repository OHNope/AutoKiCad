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
        .handle("seal_check", &json!({"board_graph": g, "rules": r, "mode": "enclosure", "groups": [
            [track(1, [8.0, 2.5], [12.0, 2.5], 0.2)],
            [track(1, [8.0, 12.0], [12.0, 12.0], 0.2)]]}))
        .unwrap();
    assert_eq!(result["sealing"],
               json!([{"group": 0, "pad_id": "P", "reference": "P", "net": 2, "net_name": "", "by": "enclosure"}]));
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

fn kept(id: &str, net: i64, layer: &str, a: [f64; 2], b: [f64; 2]) -> Value {
    json!({"object_id": id, "net": net, "layer": layer, "width_mm": 0.2,
           "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}})
}

/// Points off the pads where exactly two of the net's tracks (kept and added) meet on a layer
/// at a right angle.
fn junction_right_angles(g: &Value, result: &Value) -> Vec<[f64; 2]> {
    let mut tracks: Vec<(String, [f64; 2], [f64; 2])> = vec![];
    let xy = |p: &Value| [p["x_mm"].as_f64().unwrap(), p["y_mm"].as_f64().unwrap()];
    let pair = |p: &Value| [p[0].as_f64().unwrap(), p[1].as_f64().unwrap()];
    for t in g["objects"]["tracks"].as_array().unwrap().iter().filter(|t| t["net"] == 1) {
        tracks.push((t["layer"].to_string(), xy(&t["start"]), xy(&t["end"])));
    }
    for op in result["operations"].as_array().unwrap() {
        if op["op"] == "add_track" {
            let a = &op["arguments"];
            tracks.push((a["layer"].to_string(), pair(&a["start"]), pair(&a["end"])));
        }
    }
    let pads: Vec<[f64; 2]> = g["objects"]["pads"].as_array().unwrap().iter().map(|p| xy(&p["position"])).collect();
    let near = |p: [f64; 2], q: [f64; 2]| (p[0] - q[0]).abs() < 1e-6 && (p[1] - q[1]).abs() < 1e-6;
    let mut out = vec![];
    for (layer, a, b) in &tracks {
        for p in [*a, *b] {
            if pads.iter().any(|q| near(p, *q)) || out.iter().any(|q| near(p, *q)) {
                continue;
            }
            let away: Vec<[f64; 2]> = tracks
                .iter()
                .filter(|(l, ..)| l == layer)
                .filter_map(|(_, s, e)| if near(*s, p) { Some(*e) } else if near(*e, p) { Some(*s) } else { None })
                .map(|q| [q[0] - p[0], q[1] - p[1]])
                .collect();
            if away.len() == 2 && (away[0][0] * away[1][0] + away[0][1] * away[1][1]).abs() < 1e-6 {
                out.push(p);
            }
        }
    }
    out
}

#[test]
fn a_tee_onto_a_kept_track_end_meets_it_at_135_degrees_not_90() {
    // rec7 +3V3: C5.1's track runs diagonally to a via; U3.5 below it reached the track's end
    // with an L whose last leg met the kept diagonal at 90 degrees.
    let pads = vec![
        pad("C5.1", 1, [10.5, 9.68], [0.56, 0.62], json!({"rotation_deg": 90.0})),
        pad("U3.5", 1, [9.9969, 13.025], [1.95, 0.6], json!({"rotation_deg": 90.0})),
    ];
    let mut g = graph(pads, vec![via("via:k", 1, [10.9, 10.28], 0.6, 0.3)], vec![]);
    g["objects"]["tracks"] = json!([
        kept("track:k0", 1, "F.Cu", [10.5, 9.68], [10.5, 9.88]),
        kept("track:k1", 1, "F.Cu", [10.5, 9.88], [10.9, 10.28]),
        kept("track:k2", 1, "B.Cu", [10.9, 10.28], [14.9, 10.28]),
    ]);
    let result = route(&g, &["C5.1", "U3.5"], json!({}));
    legal(&g, &result);
    assert_eq!(result["metrics"]["right_angles"], 0);
    assert_eq!(junction_right_angles(&g, &result), Vec::<[f64; 2]>::new(), "{result}");
}

#[test]
fn a_route_onto_a_kept_via_meets_its_tracks_at_135_degrees_not_90() {
    // rec7 /SD_D0: a B.Cu track leaves the via to the south-west; with the column above the
    // via taken by another net, the new connection came down west of it and turned south-east
    // into the via, 90 degrees against that track.
    let pads = vec![
        pad("U1.25", 1, [10.04, 7.92], [1.0, 0.5], json!({})),
        pad("R3.2", 1, [8.8, 2.0], [0.64, 0.54], json!({"layers": ["B.Cu"]})),
    ];
    let mut g = graph(pads, vec![via("via:k", 1, [9.2, 8.405], 0.6, 0.3)], vec![]);
    g["objects"]["tracks"] = json!([
        kept("track:k0", 1, "F.Cu", [10.04, 7.92], [9.685, 7.92]),
        kept("track:k1", 1, "F.Cu", [9.685, 7.92], [9.2, 8.405]),
        kept("track:k2", 1, "B.Cu", [9.2, 8.405], [8.6, 9.005]),
        kept("track:k3", 1, "B.Cu", [8.6, 9.005], [8.6, 12.005]),
        kept("track:other", 2, "B.Cu", [9.55, 0.5], [9.55, 7.7]),
    ]);
    let result = route(&g, &["U1.25", "R3.2"], json!({"layers": ["F.Cu", "B.Cu"]}));
    legal(&g, &result);
    assert_eq!(result["metrics"]["right_angles"], 0);
    assert_eq!(junction_right_angles(&g, &result), Vec::<[f64; 2]>::new(), "{result}");
}

fn segment_distance(p: [f64; 2], a: [f64; 2], b: [f64; 2]) -> f64 {
    let (dx, dy) = (b[0] - a[0], b[1] - a[1]);
    let t = (((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy).max(1e-12)).clamp(0.0, 1.0);
    ((a[0] + t * dx - p[0]).powi(2) + (a[1] + t * dy - p[1]).powi(2)).sqrt()
}

#[test]
fn a_signal_path_routes_its_trunk_first_and_tees_its_branch_onto_it() {
    // rec9/rec10 SD bus: the pull-up P sits on the line from host H to card C.  Pad-to-pad MST
    // runs the main path through P's pad; the declared trunk keeps off it and P tees onto it.
    let pads = vec![
        pad("H", 1, [2.0, 10.0], [0.6, 0.6], json!({})),
        pad("C", 1, [18.0, 10.0], [0.6, 0.6], json!({})),
        pad("P", 1, [10.0, 10.0], [0.6, 0.6], json!({})),
    ];
    let g = graph(pads, vec![], vec![]);
    let mst = route(&g, &["H", "C", "P"], json!({}));
    legal(&g, &mst);
    assert!(mst["connections"].as_array().unwrap().iter().all(|c| c["target"]["kind"] == "pad"));

    let r = route(&g, &["H", "C", "P"], json!({"nets": [{"pad_ids": ["H", "C", "P"], "trunk_pad_ids": ["H", "C"]}]}));
    legal(&g, &r);
    assert_eq!(r["topology_kind"], "signal_path_trunk");
    let connections = r["connections"].as_array().unwrap();
    assert_eq!(connections.len(), 2);
    let trunk = &connections[0];
    let mut ends = [trunk["start_pad_id"].as_str().unwrap(), trunk["end_pad_id"].as_str().unwrap()];
    ends.sort();
    assert_eq!(ends, ["C", "H"]);
    // Off P by its clearance (pad half 0.3 + track half 0.1 + clearance 0.2), not through it.
    for path in trunk["paths"].as_array().unwrap() {
        let points: Vec<[f64; 2]> = serde_json::from_value(path["points"].clone()).unwrap();
        for w in points.windows(2) {
            assert!(segment_distance([10.0, 10.0], w[0], w[1]) >= 0.59, "{points:?}");
        }
    }
    let branch = &connections[1];
    assert_eq!((branch["start_pad_id"].as_str(), branch["target"]["kind"].as_str()), (Some("P"), Some("track")));
    assert!(branch["length_mm"].as_f64().unwrap() < 1.5, "{branch}");
}

#[test]
fn trunk_pad_ids_must_be_two_of_the_nets_pads() {
    let pads = vec![
        pad("H", 1, [2.0, 10.0], [0.6, 0.6], json!({})),
        pad("C", 1, [18.0, 10.0], [0.6, 0.6], json!({})),
        pad("P", 1, [10.0, 10.0], [0.6, 0.6], json!({})),
    ];
    let g = graph(pads, vec![], vec![]);
    let params = json!({"board_graph": g, "rules": rules(json!({})),
        "nets": [{"pad_ids": ["H", "C", "P"], "trunk_pad_ids": ["H"]}], "layers": ["F.Cu"], "allow_vias": false,
        "search": {"grid_mm": 0.25, "max_expansions": 1000, "deadline_ms": 1000}});
    let err = Engine::default().handle("route", &params).unwrap_err();
    assert!(err.contains("trunk_pad_ids"), "{err}");
}

#[test]
fn without_max_expansions_a_connection_gets_a_budget_scaled_with_its_length() {
    // Python omits the budget by default: the engine sizes it per connection (`search::Budget`).
    let pads = vec![pad("A", 1, [2.0, 10.0], [0.5, 0.5], json!({})), pad("B", 1, [18.0, 10.0], [0.5, 0.5], json!({}))];
    let g = graph(pads, vec![], vec![]);
    let result = Engine::default()
        .handle("route", &json!({"board_graph": g, "rules": rules(json!({})), "nets": [{"pad_ids": ["A", "B"]}],
            "layers": ["F.Cu"], "allow_vias": false, "search": {"grid_mm": 0.25, "deadline_ms": 20_000}}))
        .unwrap();
    legal(&g, &result);
}
