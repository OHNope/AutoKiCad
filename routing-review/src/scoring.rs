//! Board-level routed-candidate scoring: the review vector that the strategy
//! search and `evaluate_route_quality` / `check_pad_connectivity` callers use.
//!
//! This is the single implementation of route scoring.  It operates purely in
//! memory on the board graph JSON plus the routed candidate's copper operations
//! (`project_copper`): no scratch `.kicad_pcb` copy, no `apply_pcb_operations`
//! rewrite, no per-connection re-parse.
//!
//! The review vector carries metrics, score_terms, score, per-net confidence and review
//! reasons/items/evidence, including the name-convention differential-pair identification
//! used for the parallel-run exemption.  Connectivity is the pad-to-pad copper check in
//! `connectivity.rs`.

pub use crate::connectivity::check_pad_connectivity;
use crate::geometry::board_copper_layers;
use crate::json::*;
use serde_json::{json, Map, Value};
mod evaluate;
pub use evaluate::{evaluate_candidate, evaluate_route_quality};
use std::collections::{HashMap, HashSet};
mod pair_names;
pub(crate) use pair_names::suffix_base_name;
pub use pair_names::{identify_name_convention_pairs, is_power_like, match_dp_suffix};
mod geometry_reports;
use geometry_reports::non_octilinear_segments;
pub use geometry_reports::{bend_report, cross_layer_parallel_report, parallel_report};
mod review_reasons;
pub use review_reasons::reasons;
pub(crate) use review_reasons::{review_item, review_reason_index, right_angle_policy};

const DEFAULT_PARALLEL_WINDOW_MM: f64 = 0.5;

const CONFIDENCE_BANDS: [(f64, &str); 2] = [(0.8, "high"), (0.5, "medium")];
/// Per-deduction confidence weights `(weight per unit, cap)`.
const CONFIDENCE_WEIGHTS: [(&str, f64, f64); 6] = [
    ("detour", 0.40, 0.40),
    ("right_angle", 0.05, 0.20),
    ("parallel_risk", 0.05, 0.20),
    ("fragment", 0.05, 0.10),
    ("layer_direction", 0.20, 0.10),
    ("via_budget", 0.20, 0.20),
];

/// One track segment normalized for scoring (`_segments`).
#[derive(Clone)]
pub struct Segment {
    pub object_id: String,
    pub net: i64,
    pub net_name: String,
    pub layer: String,
    pub start: [f64; 2],
    pub end: [f64; 2],
    pub length_mm: f64,
    pub width_mm: f64,
    pub direction: [f64; 2],
    /// Chain-traversal direction set by `diff_pair_quality::chains`.
    pub from: Option<[f64; 2]>,
    pub to: Option<[f64; 2]>,
}

fn point2(value: &Value) -> [f64; 2] {
    [f64_of(value, "x_mm"), f64_of(value, "y_mm")]
}

/// A candidate's copper as committed: the board graph's tracks, arcs and vias after the
/// operations.
pub struct Copper {
    pub tracks: Vec<Value>,
    pub arcs: Vec<Value>,
    pub vias: Vec<Value>,
}

/// Project `operations` onto the board graph: drop every `remove_track` / `remove_arc_track` /
/// `remove_via` target, apply `update_track_width`, and append the `add_track` /
/// `add_arc_track` / `add_via` copper (points as `[x, y]` arrays or `{x_mm, y_mm}` objects, as
/// `point_of` reads them).  Zone refills and lock flags leave the copper as it is; any other
/// operation moves something this projection does not model, so it is an error.
pub fn project_copper(graph: &Value, operations: &[Value]) -> Result<Copper, String> {
    let objects = |key: &str| -> Vec<Value> {
        graph
            .get("objects")
            .and_then(|o| o.get(key))
            .and_then(|items| items.as_array())
            .cloned()
            .unwrap_or_default()
    };
    let mut copper = Copper { tracks: objects("tracks"), arcs: objects("arcs"), vias: objects("vias") };
    let xy = |v: &Value| -> Value {
        let p = point_of(v);
        json!({"x_mm": p[0], "y_mm": p[1]})
    };
    for (index, op) in operations.iter().enumerate() {
        let kind = op["op"].as_str().unwrap_or("");
        let args = &op["arguments"];
        let target = op["target"]["object_id"].as_str().unwrap_or("");
        let id = |prefix: &str| format!("{}:cand-{}", prefix, index + 1);
        match kind {
            "add_track" | "add_arc_track" => {
                let mut wire = json!({
                    "object_id": id(if kind == "add_track" { "segment" } else { "arc" }),
                    "start": xy(&args["start"]),
                    "end": xy(&args["end"]),
                    "layer": args["layer"],
                    "width_mm": args["width_mm"],
                    "net": args["net"],
                    "net_name": "",
                });
                if kind == "add_track" {
                    copper.tracks.push(wire);
                } else {
                    wire["mid"] = xy(&args["mid"]);
                    copper.arcs.push(wire);
                }
            }
            "add_via" => copper.vias.push(json!({
                "object_id": id("via"),
                "position": xy(&args["at"]),
                "layers": args["layers"],
                "size_mm": args["size_mm"],
                "drill_mm": args["drill_mm"],
                "net": args["net"],
                "net_name": "",
                "via_type": args["via_type"],
            })),
            "remove_track" => copper.tracks.retain(|item| str_of(item, "object_id") != target),
            "remove_arc_track" => copper.arcs.retain(|item| str_of(item, "object_id") != target),
            "remove_via" => copper.vias.retain(|item| str_of(item, "object_id") != target),
            "update_track_width" => {
                for item in copper.tracks.iter_mut().filter(|item| str_of(item, "object_id") == target) {
                    item["width_mm"] = args["width_mm"].clone();
                }
            }
            "fill_zones" | "set_copper_locked" => {}
            _ => return Err(format!("operations[{}] {}: the review projects copper operations only", index, kind)),
        }
    }
    Ok(copper)
}

/// `_segments`: filter tracks to the selected nets and derive geometry.
pub fn segments(tracks: &[Value], net_filter: Option<&HashSet<i64>>) -> Vec<Segment> {
    track_segments(tracks, net_filter, false)
}

fn style_gate_status(off_axis: usize, corners: usize, accept_right_angles: bool) -> &'static str {
    if off_axis == 0 && (corners == 0 || accept_right_angles) { "pass" } else { "fail" }
}

/// The hard angle contract over every track, including unassigned copper.
pub fn board_style_gate(graph: &Value) -> Result<Value, String> {
    let tracks = graph["objects"]["tracks"].as_array().ok_or("board graph tracks required")?;
    let pads = graph["objects"]["pads"].as_array().ok_or("board graph pads required")?;
    let segs = track_segments(tracks, None, true);
    let (_, corners) = bend_report(&segs, pads);
    let off_axis = non_octilinear_segments(&segs);
    Ok(json!({"status": style_gate_status(off_axis.len(), corners.len(), false),
              "right_angle_bend": corners, "non_octilinear_track": off_axis}))
}

fn track_segments(
    tracks: &[Value],
    net_filter: Option<&HashSet<i64>>,
    include_unassigned: bool,
) -> Vec<Segment> {
    let mut out: Vec<Segment> = Vec::new();
    for track in tracks {
        let net = track.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
        if (!include_unassigned && net <= 0) || (net_filter.is_some() && !net_filter.unwrap().contains(&net)) {
            continue;
        }
        let start = [
            py_round_digits(
                f64_of(track.get("start").unwrap_or(&Value::Null), "x_mm"),
                6,
            ),
            py_round_digits(
                f64_of(track.get("start").unwrap_or(&Value::Null), "y_mm"),
                6,
            ),
        ];
        let end = [
            py_round_digits(f64_of(track.get("end").unwrap_or(&Value::Null), "x_mm"), 6),
            py_round_digits(f64_of(track.get("end").unwrap_or(&Value::Null), "y_mm"), 6),
        ];
        let length = ((end[0] - start[0]).powi(2) + (end[1] - start[1]).powi(2)).sqrt();
        if length <= 1e-9 {
            continue;
        }
        out.push(Segment {
            object_id: str_of(track, "object_id").to_string(),
            net,
            net_name: str_of(track, "net_name").to_string(),
            layer: str_of(track, "layer").to_string(),
            start,
            end,
            length_mm: length,
            width_mm: f64_of(track, "width_mm"),
            direction: [(end[0] - start[0]) / length, (end[1] - start[1]) / length],
            from: None,
            to: None,
        });
    }
    out
}

/// `_point` in pcb_route_quality is `(round(x, 6), round(y, 6))`; used for net
/// pad positions.
pub(crate) fn rounded_point(value: &Value) -> [f64; 2] {
    let p = point2(value);
    [py_round_digits(p[0], 6), py_round_digits(p[1], 6)]
}

/// `_confidence`: one net's symptom counts to a bounded, itemised confidence.
pub fn confidence(counts: &HashMap<String, f64>) -> Value {
    let mut deductions: Vec<(String, f64)> = Vec::new();
    for (name, amount) in counts {
        if let Some((_, weight, cap)) = CONFIDENCE_WEIGHTS.iter().find(|(n, _, _)| n == name) {
            let d = py_round_digits((amount.max(0.0) * weight).min(*cap), 6);
            deductions.push((name.clone(), d));
        }
    }
    let sum: f64 = deductions.iter().map(|(_, d)| d).sum();
    let value = py_round_digits((1.0 - sum).max(0.0), 6);
    let band = CONFIDENCE_BANDS
        .iter()
        .find(|(floor, _)| value >= *floor)
        .map(|(_, name)| *name)
        .unwrap_or("low");
    let mut d_map = Map::new();
    for (name, d) in deductions {
        if d > 0.0 {
            d_map.insert(name, json!(d));
        }
    }
    json!({"confidence": value, "confidence_band": band, "confidence_deductions": d_map})
}

/// `_net_pad_positions`: pad centres per net (rounded to 6).
fn net_pad_positions(
    graph: &Value,
    net_filter: Option<&HashSet<i64>>,
) -> HashMap<i64, Vec<[f64; 2]>> {
    let mut positions: HashMap<i64, Vec<[f64; 2]>> = HashMap::new();
    if let Some(pads) = graph
        .get("objects")
        .and_then(|o| o.get("pads"))
        .and_then(|p| p.as_array())
    {
        for pad in pads {
            let net = pad.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
            if net <= 0 || (net_filter.is_some() && !net_filter.unwrap().contains(&net)) {
                continue;
            }
            positions
                .entry(net)
                .or_default()
                .push(rounded_point(pad.get("position").unwrap_or(&Value::Null)));
        }
    }
    positions
}

/// `_mst_length`: Euclidean MST length, the lower bound a routed net is
/// measured against.
fn mst_length(points: &[[f64; 2]]) -> f64 {
    if points.len() < 2 {
        return 0.0;
    }
    let mut remaining: HashSet<usize> = (1..points.len()).collect();
    let mut best: Vec<f64> = (1..points.len())
        .map(|index| {
            ((points[0][0] - points[index][0]).powi(2) + (points[0][1] - points[index][1]).powi(2))
                .sqrt()
        })
        .collect();
    let mut total = 0.0f64;
    while !remaining.is_empty() {
        let nearest = *remaining
            .iter()
            .min_by(|a, b| {
                best[**a - 1]
                    .partial_cmp(&best[**b - 1])
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then_with(|| a.cmp(b))
            })
            .unwrap();
        total += best[nearest - 1];
        remaining.remove(&nearest);
        for index in &remaining {
            let distance = ((points[nearest][0] - points[*index][0]).powi(2)
                + (points[nearest][1] - points[*index][1]).powi(2))
            .sqrt();
            if distance < best[*index - 1] {
                best[*index - 1] = distance;
            }
        }
    }
    total
}

/// `_layer_axis` from the compiled profile.
pub fn layer_axis(compiled: &Value, copper: &[String]) -> HashMap<String, String> {
    let mut axis: HashMap<String, String> = HashMap::new();
    if copper.is_empty() {
        return axis;
    }
    let actions = compiled.get("search_actions").unwrap_or(&Value::Null);
    if let Some(front) = actions
        .get("front_layer_direction")
        .and_then(|v| v.as_str())
    {
        if front != "none" {
            axis.insert(copper[0].clone(), front.to_string());
        }
    }
    if copper.len() > 1 {
        if let Some(back) = actions.get("back_layer_direction").and_then(|v| v.as_str()) {
            if back != "none" {
                axis.insert(copper[copper.len() - 1].clone(), back.to_string());
            }
        }
    }
    axis
}

/// `_per_net_report`: attribute every board-level finding back to the net that
/// owns it.
#[allow(clippy::too_many_arguments)]
pub fn per_net_report(
    segments: &[Segment],
    vias: &[Value],
    routed_by_net: &HashMap<i64, f64>,
    lower_bounds: &HashMap<i64, f64>,
    right_angles: &[Value],
    parallel: &Value,
    cross_layer_parallel: &Value,
    fragments: &[Segment],
    axis_by_layer: &HashMap<String, String>,
    via_budget: Option<i64>,
) -> Vec<Value> {
    let net_of_object: HashMap<String, i64> = segments
        .iter()
        .map(|s| (s.object_id.clone(), s.net))
        .collect();
    let net_names: HashMap<i64, String> = segments
        .iter()
        .map(|s| (s.net, s.net_name.clone()))
        .collect();
    let mut right_angle_objects: HashMap<i64, Vec<String>> = HashMap::new();
    for finding in right_angles {
        let net = finding.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
        for obj in finding
            .get("objects")
            .and_then(|o| o.as_array())
            .cloned()
            .unwrap_or_default()
        {
            right_angle_objects
                .entry(net)
                .or_default()
                .push(obj.as_str().unwrap_or("").to_string());
        }
    }
    let mut parallel_objects: HashMap<i64, Vec<String>> = HashMap::new();
    let mut parallel_counts: HashMap<i64, i64> = HashMap::new();
    for finding in parallel
        .get("parallel_runs")
        .and_then(|r| r.as_array())
        .cloned()
        .unwrap_or_default()
    {
        for obj in finding
            .get("objects")
            .and_then(|o| o.as_array())
            .cloned()
            .unwrap_or_default()
        {
            let object_id = obj.as_str().unwrap_or("").to_string();
            if let Some(net) = net_of_object.get(&object_id) {
                parallel_objects.entry(*net).or_default().push(object_id);
            }
        }
        for net in finding
            .get("nets")
            .and_then(|n| n.as_array())
            .cloned()
            .unwrap_or_default()
        {
            let code = net.as_i64().unwrap_or(0);
            *parallel_counts.entry(code).or_insert(0) += 1;
        }
    }
    let mut cross_layer_parallel_objects: HashMap<i64, Vec<String>> = HashMap::new();
    let mut cross_layer_parallel_counts: HashMap<i64, i64> = HashMap::new();
    for finding in cross_layer_parallel
        .get("cross_layer_parallel_runs")
        .and_then(|r| r.as_array())
        .cloned()
        .unwrap_or_default()
    {
        for obj in finding
            .get("objects")
            .and_then(|o| o.as_array())
            .cloned()
            .unwrap_or_default()
        {
            let object_id = obj.as_str().unwrap_or("").to_string();
            if let Some(net) = net_of_object.get(&object_id) {
                cross_layer_parallel_objects
                    .entry(*net)
                    .or_default()
                    .push(object_id);
            }
        }
        for net in finding
            .get("nets")
            .and_then(|n| n.as_array())
            .cloned()
            .unwrap_or_default()
        {
            let code = net.as_i64().unwrap_or(0);
            *cross_layer_parallel_counts.entry(code).or_insert(0) += 1;
        }
    }
    let mut fragment_objects: HashMap<i64, Vec<String>> = HashMap::new();
    for seg in fragments {
        fragment_objects
            .entry(seg.net)
            .or_default()
            .push(seg.object_id.clone());
    }
    let mut via_objects: HashMap<i64, Vec<String>> = HashMap::new();
    for via in vias {
        let net = via.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
        via_objects
            .entry(net)
            .or_default()
            .push(str_of(via, "object_id").to_string());
    }
    let mut conflict_by_net: HashMap<i64, f64> = HashMap::new();
    let mut conflict_objects: HashMap<i64, Vec<String>> = HashMap::new();
    for seg in segments {
        let axis = axis_by_layer.get(&seg.layer);
        if axis.is_none() {
            continue;
        }
        let axis = axis.unwrap();
        let aligned = if *axis == "horizontal" {
            seg.direction[0].abs()
        } else {
            seg.direction[1].abs()
        };
        let conflict = seg.length_mm * (1.0 - aligned);
        if conflict <= 1e-9 {
            continue;
        }
        *conflict_by_net.entry(seg.net).or_insert(0.0) += conflict;
        conflict_objects
            .entry(seg.net)
            .or_default()
            .push(seg.object_id.clone());
    }

    let mut nets: Vec<i64> = routed_by_net.keys().cloned().collect();
    nets.sort();
    let mut report: Vec<Value> = Vec::new();
    for net in nets {
        let routed = routed_by_net[&net];
        let bound = lower_bounds.get(&net).copied().unwrap_or(0.0);
        let ratio = if bound > 1e-6 {
            Some(py_round_digits(routed / bound, 6))
        } else {
            None
        };
        let via_count = via_objects.get(&net).map(|v| v.len() as i64).unwrap_or(0);
        let over_budget = via_budget.is_some() && via_count > via_budget.unwrap();
        let conflict = conflict_by_net.get(&net).copied().unwrap_or(0.0);
        let right_angle_count = right_angles
            .iter()
            .filter(|item| item.get("net").and_then(|v| v.as_i64()).unwrap_or(0) == net)
            .count() as i64;
        let parallel_risk_count = parallel_counts.get(&net).copied().unwrap_or(0);
        let cross_layer_parallel_count =
            cross_layer_parallel_counts.get(&net).copied().unwrap_or(0);
        let fragment_count = fragment_objects
            .get(&net)
            .map(|v| v.len() as i64)
            .unwrap_or(0);
        let sorted = |v: &mut Vec<String>| {
            v.sort();
            v.dedup();
        };
        let mut ra: Vec<String> = right_angle_objects.get(&net).cloned().unwrap_or_default();
        let mut pr: Vec<String> = parallel_objects.get(&net).cloned().unwrap_or_default();
        let mut clpr: Vec<String> = cross_layer_parallel_objects
            .get(&net)
            .cloned()
            .unwrap_or_default();
        let mut fr: Vec<String> = fragment_objects.get(&net).cloned().unwrap_or_default();
        let mut vi: Vec<String> = via_objects.get(&net).cloned().unwrap_or_default();
        let mut ld: Vec<String> = conflict_objects.get(&net).cloned().unwrap_or_default();
        sorted(&mut ra);
        sorted(&mut pr);
        sorted(&mut clpr);
        sorted(&mut fr);
        sorted(&mut vi);
        sorted(&mut ld);
        let mut counts: HashMap<String, f64> = HashMap::new();
        counts.insert("detour".to_string(), (ratio.unwrap_or(1.0) - 1.0).max(0.0));
        counts.insert("right_angle".to_string(), right_angle_count as f64);
        counts.insert("parallel_risk".to_string(), parallel_risk_count as f64);
        counts.insert("fragment".to_string(), fragment_count as f64);
        counts.insert(
            "layer_direction".to_string(),
            if routed > 1e-9 {
                conflict / routed
            } else {
                0.0
            },
        );
        counts.insert(
            "via_budget".to_string(),
            if over_budget { 1.0 } else { 0.0 },
        );
        let conf = confidence(&counts);
        report.push(json!({
            "net": net, "net_name": net_names.get(&net).cloned().unwrap_or_default(),
            "routed_length_mm": py_round_digits(routed, 6),
            "lower_bound_mm": if bound > 1e-6 { json!(py_round_digits(bound, 6)) } else { Value::Null },
            "detour_ratio": if let Some(r) = ratio { json!(r) } else { Value::Null },
            "via_count": via_count, "via_budget": json_opt_i64(via_budget),
            "over_via_budget": over_budget,
            "right_angle_count": right_angle_count,
            "parallel_risk_count": parallel_risk_count,
            "cross_layer_parallel_count": cross_layer_parallel_count,
            "fragment_count": fragment_count,
            "layer_direction_conflict_mm": py_round_digits(conflict, 6),
            "objects": {
                "right_angles": ra, "parallel_runs": pr, "cross_layer_parallel": clpr,
                "fragments": fr, "vias": vi, "layer_direction": ld,
            },
            "confidence": conf["confidence"], "confidence_band": conf["confidence_band"],
            "confidence_deductions": conf["confidence_deductions"],
        }));
    }
    report
}

/// Build the `via_budget` field for a per-net entry.
fn json_opt_i64(value: Option<i64>) -> Value {
    match value {
        Some(v) => json!(v),
        None => Value::Null,
    }
}

/// Compute the stackup-relative per-layer parallel windows from raw stackup
/// entries `(name, kind, thickness_mm)`, mirroring `_stackup_windows`.
pub fn stackup_windows(entries: &[(String, String, Option<f64>)], multiplier: f64) -> Value {
    let mut copper: Vec<(usize, String, Option<f64>)> = Vec::new();
    for (index, (name, kind, thickness)) in entries.iter().enumerate() {
        let kind_lower = kind.to_lowercase();
        if kind_lower == "copper" && name.ends_with(".Cu") {
            copper.push((index, name.clone(), *thickness));
        }
    }
    let mut heights: HashMap<String, f64> = HashMap::new();
    for (position, (index, name, _)) in copper.iter().enumerate() {
        let mut neighbours: Vec<f64> = Vec::new();
        for other in [
            if position > 0 {
                Some(copper[position - 1].0)
            } else {
                None
            },
            if position + 1 < copper.len() {
                Some(copper[position + 1].0)
            } else {
                None
            },
        ]
        .into_iter()
        .flatten()
        {
            let (low, high) = if *index < other {
                (*index, other)
            } else {
                (other, *index)
            };
            let mut span: Vec<f64> = Vec::new();
            for (_, kind, thickness) in &entries[(low + 1)..high] {
                let kind_lower = kind.to_lowercase();
                if kind_lower.starts_with("core")
                    || kind_lower.starts_with("prepreg")
                    || kind_lower == "dielectric"
                {
                    if let Some(t) = thickness {
                        span.push(*t);
                    }
                }
            }
            if !span.is_empty() {
                let sum: f64 = span.iter().sum();
                neighbours.push(sum);
            }
        }
        let usable: Vec<f64> = neighbours.iter().copied().filter(|v| *v > 0.0).collect();
        if !usable.is_empty() {
            let min = usable.iter().cloned().fold(f64::INFINITY, f64::min);
            heights.insert(name.clone(), min);
        }
    }
    if heights.is_empty() {
        return json!({"status": "unusable",
                      "reason": "the stackup declares no dielectric thickness between copper layers",
                      "windows": {}, "dielectric_height_mm": {}});
    }
    let mut windows = Map::new();
    let mut heights_json = Map::new();
    for (name, height) in &heights {
        windows.insert(name.clone(), json!(py_round_digits(height * multiplier, 6)));
        heights_json.insert(name.clone(), json!(py_round_digits(*height, 6)));
    }
    let all_copper = copper.len();
    let status = if heights.len() == all_copper {
        "read"
    } else {
        "partial"
    };
    json!({"status": status, "multiplier": multiplier,
           "dielectric_height_mm": heights_json, "windows": windows})
}

/// Options for a review-vector evaluation, mirroring the keyword surface of
/// `evaluate_route_quality`.
#[derive(Clone)]
pub struct QualityOptions {
    pub nets: Option<Vec<i64>>,
    pub fragment_threshold_mm: f64,
    pub parallel_window_mm: Option<f64>,
    pub parallel_min_overlap_mm: f64,
    pub length_ratio_threshold: f64,
    pub exempt_differential_pairs: bool,
    pub differential_pairs: Option<Vec<Vec<i64>>>,
    pub parallel_criterion: String,
    pub parallel_height_multiplier: f64,
    /// Pre-parsed stackup entries `(name, kind, thickness_mm)` from the board
    /// file, used only for `parallel_criterion == "stackup_relative"`.
    pub stackup_entries: Option<Vec<(String, String, Option<f64>)>>,
    /// ``absent`` / ``unreadable`` when the bridge found no readable stackup.
    pub stackup_status: String,
    /// Whether an explicit style profile was supplied.  When false the review
    /// vector matches Python's `style_profile is None`: no preferred-layer axis,
    /// no via budget and no profile-gated review reasons.
    pub profile_applied: bool,
}

impl Default for QualityOptions {
    fn default() -> Self {
        QualityOptions {
            nets: None,
            fragment_threshold_mm: 0.5,
            parallel_window_mm: None,
            parallel_min_overlap_mm: 2.0,
            length_ratio_threshold: 1.6,
            exempt_differential_pairs: true,
            differential_pairs: None,
            parallel_criterion: "fixed".to_string(),
            parallel_height_multiplier: 2.0,
            stackup_entries: None,
            stackup_status: "not_requested".to_string(),
            profile_applied: true,
        }
    }
}

/// Python `str(float)` for the values that reach review messages: shortest
/// round-trip with a trailing `.0` on whole numbers.
pub(crate) fn py_float_str(v: f64) -> String {
    if !v.is_finite() {
        return format!("{}", v);
    }
    if v.fract() == 0.0 {
        return format!("{:.1}", v);
    }
    let s = format!("{:.6}", v);
    let trimmed = s.trim_end_matches('0').trim_end_matches('.');
    if trimmed.contains('.') {
        trimmed.to_string()
    } else {
        format!("{}.0", trimmed)
    }
}
