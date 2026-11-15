//! Copper connectivity checks for routed candidates.
//!
//! This module owns the pad/track/arc/via union-find gate used by both the routing
//! engine and candidate scoring. It works on normalized board-graph objects, and judges
//! contact on the copper itself: a track's or arc's centreline grown by half its width, a via's
//! disc, and each pad's outline (`geometry::pad_outlines`) turned by its world `rotation_deg`.

use crate::geometry::{
    board_copper_layers, pad_by_id, pad_copper_layer_set, pad_outlines, via_copper_layer_set,
};
use crate::json::*;
use crate::planar::{Arc, PadShape, Path};
use crate::scoring::Copper;
use serde_json::{json, Value};
use std::collections::HashSet;

/// Copper that touches within this much is one conductor: coordinates round-trip KiCad at
/// nanometre precision.
const TOUCH_TOLERANCE_MM: f64 = 1e-6;

fn point2(value: &Value) -> [f64; 2] {
    [f64_of(value, "x_mm"), f64_of(value, "y_mm")]
}

#[derive(PartialEq)]
enum Kind {
    Track,
    Arc,
    Via,
}

/// One on-net conductor: its centreline, half its width and the copper layers it occupies.
struct Conductor<'a> {
    item: &'a Value,
    kind: Kind,
    path: Path,
    half_width: f64,
    layers: HashSet<String>,
}

impl Conductor<'_> {
    fn touches(&self, other: &Conductor) -> bool {
        !self.layers.is_disjoint(&other.layers)
            && self.path.distance(&other.path)
                <= self.half_width + other.half_width + TOUCH_TOLERANCE_MM
    }

    fn touches_pad(&self, outlines: &[PadShape], layers: &HashSet<String>) -> bool {
        !self.layers.is_disjoint(layers)
            && outlines
                .iter()
                .any(|outline| outline.path_distance(&self.path) <= self.half_width + TOUCH_TOLERANCE_MM)
    }
}

fn wire<'a>(item: &'a Value, kind: Kind, path: Path) -> Conductor<'a> {
    let layer = str_of(item, "layer");
    Conductor {
        item,
        kind,
        path,
        half_width: f64_of(item, "width_mm") / 2.0,
        layers: if layer.is_empty() { HashSet::new() } else { HashSet::from([layer.to_string()]) },
    }
}

fn track(item: &Value) -> Conductor<'_> {
    let start = point2(item.get("start").unwrap_or(&Value::Null));
    let end = point2(item.get("end").unwrap_or(&Value::Null));
    wire(item, Kind::Track, Path::Segment(start, end))
}

/// An arc track on its true circle; three collinear points are the straight piece they span.
fn arc(item: &Value) -> Conductor<'_> {
    let start = point2(item.get("start").unwrap_or(&Value::Null));
    let mid = point2(item.get("mid").unwrap_or(&Value::Null));
    let end = point2(item.get("end").unwrap_or(&Value::Null));
    let path = Arc::through(start, mid, end).map_or(Path::Segment(start, end), Path::Arc);
    wire(item, Kind::Arc, path)
}

fn via<'a>(item: &'a Value, copper_layers: &[String]) -> Conductor<'a> {
    let at = point2(item.get("position").unwrap_or(&Value::Null));
    Conductor {
        item,
        kind: Kind::Via,
        path: Path::Segment(at, at),
        half_width: f64_of(item, "size_mm") / 2.0,
        layers: via_copper_layer_set(item, copper_layers),
    }
}

/// Union-find pad-to-pad copper connectivity over straight tracks, arc tracks and via spans of
/// one candidate (`copper`, the board after its operations).  Filled-zone copper is checked by
/// separate APIs.
pub fn check_pad_connectivity(
    graph: &Value,
    copper: &Copper,
    start_pad_id: &str,
    end_pad_id: &str,
    layer: Option<&str>,
) -> Result<Value, String> {
    let copper_layers = board_copper_layers(graph);
    let pads = graph
        .get("objects")
        .and_then(|o| o.get("pads"))
        .and_then(|p| p.as_array())
        .cloned()
        .unwrap_or_default();
    let start_pad = pad_by_id(graph, start_pad_id)?;
    let end_pad = pad_by_id(graph, end_pad_id)?;
    let start_net = start_pad.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
    let end_net = end_pad.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
    if start_net <= 0 || start_net != end_net {
        return Err("target pads must share one declared positive net".to_string());
    }
    let on_net = |item: &&Value| item.get("net").and_then(|v| v.as_i64()).unwrap_or(0) == start_net;
    let conductors: Vec<Conductor> = copper
        .tracks
        .iter()
        .filter(on_net)
        .map(track)
        .chain(copper.arcs.iter().filter(on_net).map(arc))
        .chain(copper.vias.iter().filter(on_net).map(|item| via(item, &copper_layers)))
        .filter(|conductor| layer.is_none_or(|layer| conductor.layers.contains(layer)))
        .collect();
    let n = conductors.len();
    let mut parents: Vec<usize> = (0..n).collect();

    fn find(parents: &mut [usize], mut index: usize) -> usize {
        while parents[index] != index {
            parents[index] = parents[parents[index]];
            index = parents[index];
        }
        index
    }
    fn union(parents: &mut [usize], left: usize, right: usize) {
        let lr = find(parents, left);
        let rr = find(parents, right);
        if lr != rr {
            parents[rr] = lr;
        }
    }

    for left in 0..n {
        for right in (left + 1)..n {
            if conductors[left].touches(&conductors[right]) {
                union(&mut parents, left, right);
            }
        }
    }

    let pad_members = |pad: &Value| -> Vec<usize> {
        let layers = pad_copper_layer_set(pad, &copper_layers);
        let outlines = pad_outlines(pad);
        (0..n)
            .filter(|index| conductors[*index].touches_pad(&outlines, &layers))
            .collect()
    };
    for pad in pads
        .iter()
        .filter(|pad| pad.get("net").and_then(|value| value.as_i64()).unwrap_or(0) == start_net)
    {
        let members = pad_members(pad);
        for member in members.iter().skip(1) {
            union(&mut parents, members[0], *member);
        }
    }

    let start_members = pad_members(start_pad);
    let end_members = pad_members(end_pad);
    let mut connected = false;
    'outer: for left in &start_members {
        for right in &end_members {
            if find(&mut parents, *left) == find(&mut parents, *right) {
                connected = true;
                break 'outer;
            }
        }
    }
    let copper_ids = |members: &[usize], kinds: &[Kind]| -> Vec<String> {
        let mut ids: Vec<String> = Vec::new();
        for index in members {
            if !kinds.contains(&conductors[*index].kind) {
                continue;
            }
            let id = str_of(conductors[*index].item, "object_id").to_string();
            if !ids.contains(&id) {
                ids.push(id);
            }
        }
        ids
    };
    let count = |kind: Kind| conductors.iter().filter(|conductor| conductor.kind == kind).count() as i64;
    let all = [Kind::Track, Kind::Arc, Kind::Via];
    Ok(json!({
        "success": true, "check_id": "pcb.connectivity.target_pads",
        "connected": connected,
        "start_pad_id": start_pad_id, "end_pad_id": end_pad_id,
        "net": start_net, "layer": layer.map(Value::from).unwrap_or(Value::Null),
        "start_copper_ids": copper_ids(&start_members, &all),
        "end_copper_ids": copper_ids(&end_members, &all),
        "start_track_ids": copper_ids(&start_members, &[Kind::Track]),
        "end_track_ids": copper_ids(&end_members, &[Kind::Track]),
        "track_count": count(Kind::Track),
        "arc_count": count(Kind::Arc),
        "via_count": count(Kind::Via),
        "board_hash": graph.get("source").and_then(|s| s.get("sha256")).and_then(|v| v.as_str()).unwrap_or("").to_string(),
        "limitations": [
            "Connectivity covers straight tracks, arc tracks (true circular arcs) and declared via spans; filled-zone copper is evaluated by separate APIs.",
            "Pad copper is exact for circle, oval, rect, roundrect and custom pads, except that a chamfered corner reads as square or rounded, a custom pad's Bezier primitive is absent, and a trapezoid counts as its medians, so contact only with the rest of their copper reads as open.",
        ],
    }))
}
