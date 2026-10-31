use super::Segment;
use crate::geometry::pad_outlines;
use crate::json::*;
use crate::planar::*;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

/// Two segments count as parallel below this angle; 22.5 degrees is half of the
/// octilinear step. `cos(22.5°)`.
const PARALLEL_COS: f64 = 0.923_879_532_511_286_7;
/// Below this turn a degree-2 junction is treated as straight.
const STRAIGHT_DEG: f64 = 5.0;

/// A uniform-grid bucket index over items carrying an axis-aligned bbox
/// (port of `pcb_cost_model._Buckets`).
struct Buckets {
    cell_mm: f64,
    cells: HashMap<(i64, i64), Vec<usize>>,
}

impl Buckets {
    fn new(cell_mm: f64) -> Self {
        Buckets {
            cell_mm: cell_mm.max(0.5),
            cells: HashMap::new(),
        }
    }

    fn add(&mut self, bbox: [f64; 4], item: usize) {
        let x0 = (bbox[0] / self.cell_mm).floor() as i64;
        let y0 = (bbox[1] / self.cell_mm).floor() as i64;
        let x1 = (bbox[2] / self.cell_mm).floor() as i64;
        let y1 = (bbox[3] / self.cell_mm).floor() as i64;
        for x in x0..=x1 {
            for y in y0..=y1 {
                self.cells.entry((x, y)).or_default().push(item);
            }
        }
    }
}

/// One pad's copper outline (`pad_outlines`) on the layers it covers.
struct PadCopper {
    outlines: Vec<RoundRect>,
    /// Resolved copper layers. Empty means through-hole (copper on every layer).
    layers: Vec<String>,
}

/// The copper outline of every pad in `pads` that carries copper.
///
/// A pad covers the corner's layer when it is a plated through-hole pad (copper
/// on every layer) or when its declared layers contain that layer; a non-plated
/// hole has no copper. Nets are deliberately ignored: a corner inside a pad's
/// copper is a pad *connection point* no matter which net the pad belongs to
/// (including the connection's own terminals and including a through-hole
/// drill whose copper ring spans the corner's layer).
fn pad_copper(pads: &[Value]) -> Vec<PadCopper> {
    pads.iter()
        .filter(|pad| str_of(pad, "pad_type") != "np_thru_hole")
        .map(|pad| {
            let layers: Vec<String> = pad
                .get("layers")
                .and_then(|l| l.as_array())
                .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
                .unwrap_or_default();
            let through = str_of(pad, "pad_type") == "thru_hole" || layers.iter().any(|l| l == "*.Cu");
            PadCopper {
                outlines: pad_outlines(pad),
                layers: if through { Vec::new() } else { layers },
            }
        })
        .collect()
}

/// True when `point` lies inside the pad's copper outline on `layer`.
///
/// Closed bounds with a 1e-9 float epsilon: a vertex exactly on a pad edge is
/// still a connection point, and the epsilon only absorbs round-trip noise. No
/// wide tolerance is used — a vertex slightly outside a pad (e.g. the measured
/// 0.18 mm-off-corner case, or one in the bounding-box corner of a round pad) is
/// a real mid-track 90° unless it falls inside a neighboring pad's copper, which
/// this same geometry test decides.
fn point_in_pad_copper(pad: &PadCopper, layer: &str, point: [f64; 2]) -> bool {
    if !pad.layers.is_empty() && !pad.layers.iter().any(|l| l == layer) {
        return false;
    }
    pad.outlines
        .iter()
        .any(|outline| outline.path_distance(&Path::Segment(point, point)) <= 1e-9)
}

/// `_bend_report`: classify every degree-2 junction inside one net/layer chain.
///
/// `pads` feeds the pad-connection skip: a corner whose vertex lies inside a
/// pad's copper on that layer is the track's entry angle into the pad — a
/// connection fact, not a style debt — so it is not counted in the `"90"` bucket
/// and not reported as a `right_angle`. The `"45"` / `"135"` buckets are
/// untouched.
pub fn bend_report(segments: &[Segment], pads: &[Value]) -> (Value, Vec<Value>) {
    let copper = pad_copper(pads);
    type Key = (i64, String, i64, i64);
    let mut incident: HashMap<Key, Vec<(usize, [f64; 2])>> = HashMap::new();
    let key_of = |net: i64, layer: &str, p: [f64; 2]| -> Key {
        (
            net,
            layer.to_string(),
            (p[0] * 1e6).round() as i64,
            (p[1] * 1e6).round() as i64,
        )
    };
    for (index, seg) in segments.iter().enumerate() {
        incident
            .entry(key_of(seg.net, &seg.layer, seg.start))
            .or_default()
            .push((index, seg.end));
        incident
            .entry(key_of(seg.net, &seg.layer, seg.end))
            .or_default()
            .push((index, seg.start));
    }
    let mut buckets = [0i64, 0i64, 0i64]; // "45", "90", "135"
    let mut right_angles: Vec<Value> = Vec::new();
    let mut keys: Vec<Key> = incident.keys().cloned().collect();
    keys.sort();
    for key in keys {
        let members = &incident[&key];
        if members.len() != 2 {
            continue;
        }
        let node = [key.2 as f64 / 1e6, key.3 as f64 / 1e6];
        let (first_index, first_far) = members[0];
        let (second_index, second_far) = members[1];
        let first = [first_far[0] - node[0], first_far[1] - node[1]];
        let second = [second_far[0] - node[0], second_far[1] - node[1]];
        let first_length = (first[0].powi(2) + first[1].powi(2)).sqrt();
        let second_length = (second[0].powi(2) + second[1].powi(2)).sqrt();
        if first_length <= 1e-9 || second_length <= 1e-9 {
            continue;
        }
        let cosine = ((first[0] * second[0] + first[1] * second[1])
            / (first_length * second_length))
            .clamp(-1.0, 1.0);
        let turn = 180.0 - cosine.acos().to_degrees();
        if turn < STRAIGHT_DEG {
            continue;
        }
        let bucket = if turn < 67.5 {
            0
        } else if turn < 112.5 {
            1
        } else {
            2
        };
        if bucket == 1
            && copper
                .iter()
                .any(|pad| point_in_pad_copper(pad, &key.1, node))
        {
            // Part A: the vertex sits inside a pad's copper on this layer, so
            // this 90° is the track entering the pad, not a mid-track bend. Skip
            // the "90" bucket only; "45"/"135" stay counted as before.
            continue;
        }
        buckets[bucket] += 1;
        if bucket == 1 {
            let mut objects = vec![
                segments[first_index].object_id.clone(),
                segments[second_index].object_id.clone(),
            ];
            objects.sort();
            objects.dedup();
            right_angles.push(json!({
                "net": key.0, "layer": key.1,
                "at": [py_round_digits(node[0], 6), py_round_digits(node[1], 6)],
                "turn_deg": py_round_digits(turn, 3),
                "objects": objects,
            }));
        }
    }
    (
        json!({"bends_by_angle": {"45": buckets[0], "90": buckets[1], "135": buckets[2]},
               "right_angle_count": right_angles.len() as i64,
               "right_angles": right_angles}),
        right_angles,
    )
}

/// Every track segment whose direction is not one of the eight lattice
/// directions, worst (largest deviation) first.
///
/// This reads the *board*, not the router's own bookkeeping, so it catches an
/// arbitrary-angle track no matter who drew it: this router, an earlier version
/// of it, a hand edit, or an import. The tolerance is the sidecar's numerical
/// one (`planar::OCTILINEAR_TOL_DEG`), so nothing here fires on emission
/// rounding.
pub(super) fn non_octilinear_segments(segments: &[Segment]) -> Vec<Value> {
    let mut found: Vec<(i64, Value)> = Vec::new();
    for seg in segments {
        if crate::planar::is_octilinear(seg.start, seg.end) {
            continue;
        }
        let dx = seg.end[0] - seg.start[0];
        let dy = seg.end[1] - seg.start[1];
        let raw = dy.atan2(dx).to_degrees().rem_euclid(45.0);
        let deviation = raw.min(45.0 - raw);
        found.push((
            -(deviation * 1e6).round() as i64,
            json!({
                "object_id": seg.object_id, "net": seg.net, "layer": seg.layer,
                "at": [py_round_digits(seg.start[0], 6), py_round_digits(seg.start[1], 6)],
                "angle_deg": py_round_digits(dy.atan2(dx).to_degrees().rem_euclid(180.0), 3),
                "deviation_deg": py_round_digits(deviation, 3),
                "length_mm": py_round_digits(seg.length_mm, 6),
            }),
        ));
    }
    // Deterministic: deviation descending, then the segment's own id.
    found.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then_with(|| a.1["object_id"].as_str().cmp(&b.1["object_id"].as_str()))
    });
    found.into_iter().map(|(_, value)| value).collect()
}

/// `_overlap_length`: length of `second` projected onto `first`'s axis and
/// clipped to it.
fn overlap_length(first: &Segment, second: &Segment) -> f64 {
    let axis = first.direction;
    let origin = first.start;
    let project =
        |p: [f64; 2]| -> f64 { (p[0] - origin[0]) * axis[0] + (p[1] - origin[1]) * axis[1] };
    let (low, high) = {
        let a = project(second.start);
        let b = project(second.end);
        if a <= b {
            (a, b)
        } else {
            (b, a)
        }
    };
    (high.min(first.length_mm) - low.max(0.0)).max(0.0)
}

/// `_parallel_report`: foreign-net copper that runs close and parallel on the
/// same layer.
#[allow(clippy::too_many_arguments)]
pub fn parallel_report(
    segments: &[Segment],
    window_mm: f64,
    min_overlap_mm: f64,
    exempt_net_pairs: &HashSet<(i64, i64)>,
    layer_windows: &HashMap<String, f64>,
) -> Value {
    let reach_window = window_mm.max(layer_windows.values().fold(0.0f64, |acc, v| acc.max(*v)));
    let mut index: HashMap<String, Buckets> = HashMap::new();
    for (position, seg) in segments.iter().enumerate() {
        let entry = index
            .entry(seg.layer.clone())
            .or_insert_with(|| Buckets::new(reach_window * 4.0));
        let reach = reach_window + seg.width_mm / 2.0;
        entry.add(
            [
                seg.start[0].min(seg.end[0]) - reach,
                seg.start[1].min(seg.end[1]) - reach,
                seg.start[0].max(seg.end[0]) + reach,
                seg.start[1].max(seg.end[1]) + reach,
            ],
            position,
        );
    }
    let mut exempted = 0i64;
    let mut findings: Vec<Value> = Vec::new();
    let mut seen: HashSet<(usize, usize)> = HashSet::new();
    let mut layers: Vec<&String> = index.keys().collect();
    layers.sort();
    for layer in layers {
        let layer_window = layer_windows.get(layer).copied().unwrap_or(window_mm);
        for members in index[layer].cells.values() {
            for (i, left) in members.iter().enumerate() {
                for right in &members[i + 1..] {
                    if *left >= *right {
                        continue;
                    }
                    let pair = (*left, *right);
                    if seen.contains(&pair) {
                        continue;
                    }
                    seen.insert(pair);
                    let first = &segments[*left];
                    let second = &segments[*right];
                    if first.net == second.net {
                        continue;
                    }
                    let alignment = (first.direction[0] * second.direction[0]
                        + first.direction[1] * second.direction[1])
                        .abs();
                    if alignment < PARALLEL_COS {
                        continue;
                    }
                    let distance = (point_segment_distance(second.start, first.start, first.end)
                        .min(point_segment_distance(second.end, first.start, first.end)))
                    .min(point_segment_distance(first.start, second.start, second.end))
                    .min(point_segment_distance(first.end, second.start, second.end));
                    let edge_distance = distance - (first.width_mm + second.width_mm) / 2.0;
                    if edge_distance >= layer_window {
                        continue;
                    }
                    let overlap = overlap_length(first, second).min(overlap_length(second, first));
                    if overlap < min_overlap_mm {
                        continue;
                    }
                    let pair_key = if first.net <= second.net {
                        (first.net, second.net)
                    } else {
                        (second.net, first.net)
                    };
                    if exempt_net_pairs.contains(&pair_key) {
                        exempted += 1;
                        continue;
                    }
                    let mut nets = vec![first.net, second.net];
                    nets.sort();
                    nets.dedup();
                    let mut objects = vec![first.object_id.clone(), second.object_id.clone()];
                    objects.sort();
                    objects.dedup();
                    findings.push(json!({
                        "layer": layer,
                        "nets": nets,
                        "window_mm": py_round_digits(layer_window, 6),
                        "objects": objects,
                        "edge_distance_mm": py_round_digits(edge_distance.max(0.0), 6),
                        "parallel_length_mm": py_round_digits(overlap, 6),
                        "at": [py_round_digits((first.start[0] + first.end[0]) / 2.0, 6),
                               py_round_digits((first.start[1] + first.end[1]) / 2.0, 6)],
                    }));
                }
            }
        }
    }
    findings.sort_by(|a, b| {
        let objects_key = |v: &Value| -> Vec<String> {
            v.get("objects")
                .and_then(|o| o.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(String::from))
                        .collect()
                })
                .unwrap_or_default()
        };
        a["edge_distance_mm"]
            .as_f64()
            .unwrap_or(0.0)
            .partial_cmp(&b["edge_distance_mm"].as_f64().unwrap_or(0.0))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                b["parallel_length_mm"]
                    .as_f64()
                    .unwrap_or(0.0)
                    .partial_cmp(&a["parallel_length_mm"].as_f64().unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .then_with(|| objects_key(a).cmp(&objects_key(b)))
    });
    json!({"parallel_risk_count": findings.len() as i64,
           "parallel_runs": findings,
           "differential_pair_exempt_count": exempted})
}

/// `_cross_layer_parallel_report`: foreign-net copper on an *adjacent* layer
/// that runs broadside-parallel in projection to this layer's copper.
///
/// This is the audit half of `cross_layer_parallel_cost`/`cross_layer_parallel_window_mm`.
/// It is always measured, independent of whether the soft cost is enabled, so a
/// candidate's broadside cross-layer coupling is visible even at the default
/// (cost 0.0).  The geometry mirrors `parallel_report`: only the layer pairing
/// differs — segments are compared across the two layers of each adjacent pair
/// in the stackup order instead of within one layer.  The per-layer window (from
/// `stackup_relative`, or the fixed default) is the lateral proximity threshold;
/// a run also requires the same parallel alignment and a minimum projected
/// overlap as the same-layer report.
#[allow(clippy::too_many_arguments)]
pub fn cross_layer_parallel_report(
    segments: &[Segment],
    window_mm: f64,
    min_overlap_mm: f64,
    exempt_net_pairs: &HashSet<(i64, i64)>,
    layer_windows: &HashMap<String, f64>,
    copper: &[String],
) -> Value {
    let reach_window = window_mm.max(layer_windows.values().fold(0.0f64, |acc, v| acc.max(*v)));
    let mut index: HashMap<String, Buckets> = HashMap::new();
    for (position, seg) in segments.iter().enumerate() {
        let entry = index
            .entry(seg.layer.clone())
            .or_insert_with(|| Buckets::new(reach_window * 4.0));
        let reach = reach_window + seg.width_mm / 2.0;
        entry.add(
            [
                seg.start[0].min(seg.end[0]) - reach,
                seg.start[1].min(seg.end[1]) - reach,
                seg.start[0].max(seg.end[0]) + reach,
                seg.start[1].max(seg.end[1]) + reach,
            ],
            position,
        );
    }
    let layer_at = |name: &str| copper.iter().position(|l| l == name);
    let mut exempted = 0i64;
    let mut findings: Vec<Value> = Vec::new();
    let mut seen: HashSet<(usize, usize)> = HashSet::new();
    let mut layers: Vec<&String> = index.keys().collect();
    layers.sort();
    for layer_a in layers {
        let Some(index_a) = layer_at(layer_a) else {
            continue;
        };
        for layer_b in index.keys() {
            if layer_b == layer_a {
                continue;
            }
            let Some(index_b) = layer_at(layer_b) else {
                continue;
            };
            // Adjacent in the stackup order only, and each unordered pair once.
            if (index_a as i64 - index_b as i64).abs() != 1 || index_a >= index_b {
                continue;
            }
            let window_pair = layer_windows
                .get(layer_a)
                .copied()
                .unwrap_or(window_mm)
                .max(layer_windows.get(layer_b).copied().unwrap_or(window_mm));
            let members_a = &index[layer_a];
            let members_b = &index[layer_b];
            for (cell, members_a_vec) in &members_a.cells {
                let Some(members_b_vec) = members_b.cells.get(cell) else {
                    continue;
                };
                for left in members_a_vec {
                    for right in members_b_vec {
                        let pair = (*left.min(right), *left.max(right));
                        if seen.contains(&pair) {
                            continue;
                        }
                        seen.insert(pair);
                        let first = &segments[*left];
                        let second = &segments[*right];
                        if first.net == second.net {
                            continue;
                        }
                        let alignment = (first.direction[0] * second.direction[0]
                            + first.direction[1] * second.direction[1])
                            .abs();
                        if alignment < PARALLEL_COS {
                            continue;
                        }
                        let distance = (point_segment_distance(second.start, first.start, first.end)
                            .min(point_segment_distance(second.end, first.start, first.end)))
                        .min(point_segment_distance(first.start, second.start, second.end))
                        .min(point_segment_distance(first.end, second.start, second.end));
                        let edge_distance = distance - (first.width_mm + second.width_mm) / 2.0;
                        if edge_distance >= window_pair {
                            continue;
                        }
                        let overlap =
                            overlap_length(first, second).min(overlap_length(second, first));
                        if overlap < min_overlap_mm {
                            continue;
                        }
                        let pair_key = if first.net <= second.net {
                            (first.net, second.net)
                        } else {
                            (second.net, first.net)
                        };
                        if exempt_net_pairs.contains(&pair_key) {
                            exempted += 1;
                            continue;
                        }
                        let mut nets = vec![first.net, second.net];
                        nets.sort();
                        nets.dedup();
                        let mut objects = vec![first.object_id.clone(), second.object_id.clone()];
                        objects.sort();
                        objects.dedup();
                        let mut layer_pair = vec![layer_a.clone(), layer_b.clone()];
                        layer_pair.sort();
                        findings.push(json!({
                            "layers": layer_pair,
                            "nets": nets,
                            "window_mm": py_round_digits(window_pair, 6),
                            "objects": objects,
                            "edge_distance_mm": py_round_digits(edge_distance.max(0.0), 6),
                            "parallel_length_mm": py_round_digits(overlap, 6),
                            "alignment": py_round_digits(alignment, 6),
                            "at": [py_round_digits((first.start[0] + first.end[0]) / 2.0, 6),
                                   py_round_digits((first.start[1] + first.end[1]) / 2.0, 6)],
                        }));
                    }
                }
            }
        }
    }
    findings.sort_by(|a, b| {
        let objects_key = |v: &Value| -> Vec<String> {
            v.get("objects")
                .and_then(|o| o.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(String::from))
                        .collect()
                })
                .unwrap_or_default()
        };
        a["edge_distance_mm"]
            .as_f64()
            .unwrap_or(0.0)
            .partial_cmp(&b["edge_distance_mm"].as_f64().unwrap_or(0.0))
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                b["parallel_length_mm"]
                    .as_f64()
                    .unwrap_or(0.0)
                    .partial_cmp(&a["parallel_length_mm"].as_f64().unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .then_with(|| objects_key(a).cmp(&objects_key(b)))
    });
    json!({"cross_layer_parallel_count": findings.len() as i64,
           "cross_layer_parallel_runs": findings,
           "differential_pair_exempt_count": exempted})
}
