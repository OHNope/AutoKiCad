//! Small boards and requests shared by the engine's behaviour tests.
#![allow(dead_code)]

use routing_engine::proto::Engine;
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
    let result = Engine::default()
        .handle(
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
