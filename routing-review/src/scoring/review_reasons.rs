use super::{py_float_str, Segment};
use serde_json::{json, Value};
use std::collections::HashSet;

const CONFIDENCE_REASONS: [(&str, &str); 6] = [
    ("detour", "route_too_long"),
    ("right_angle", "right_angle_bend"),
    ("parallel_risk", "parallel_too_close"),
    ("fragment", "fragmented_route"),
    ("layer_direction", "layer_direction_violation"),
    ("via_budget", "excessive_vias"),
];

/// The `review_reasons` index projection (`_review_reason_index`).
pub(crate) fn review_reason_index(reason: &Value) -> Value {
    json!({
        "reason": reason["reason"], "review_id": reason["review_id"],
        "level": reason["level"], "object_scope": reason["object_scope"],
        "category": reason["category"], "message": reason["message"],
        "maps_to": reason["maps_to"],
    })
}

/// The `review_items` projection (`_review_item`).
///
/// `blocking_level` follows the reason's own `level` and the published
/// `pcb_review.v1` contract: a `must` finding blocks *release*, everything
/// else is advisory (`non_blocking`). `blocks_release` (not the bare
/// `"blocking"` string) is the schema enum value and the vocabulary every other
/// review consumer uses (see `diff_pair_quality`'s `review_item`). Every reason
/// here used to be `may`/non-blocking because the whole vector was a ranking
/// input; routing *style* is now a hard contract (octilinear geometry, no right
/// angles), and those two reasons are the ones raised at `must`.
pub(crate) fn review_item(reason: &Value) -> Value {
    let blocking = if reason["level"] == "must" {
        "blocks_release"
    } else {
        "non_blocking"
    };
    json!({
        "review_id": reason["review_id"], "source": "custom_rule",
        "level": reason["level"], "object_scope": reason["object_scope"],
        "category": reason["category"], "message": reason["message"],
        "objects": reason["objects"], "evidence": reason["evidence"],
        "blocking_level": blocking, "maps_to": reason["maps_to"],
    })
}

fn reason_add(
    reasons: &mut Vec<Value>,
    mapping: &Value,
    reason: &str,
    level: &str,
    category: &str,
    message: String,
    objects: Vec<Value>,
    evidence: Value,
    scope: &str,
    maps_to: Option<Vec<Value>>,
) {
    let maps_to_value = match maps_to {
        Some(m) => json!(m),
        None => mapping.get(reason).cloned().unwrap_or_else(|| json!([])),
    };
    reasons.push(json!({
        "reason": reason,
        "review_id": format!("pcb.route_quality.{}", reason),
        "level": level,
        "object_scope": scope,
        "category": category,
        "message": message,
        "objects": objects,
        "evidence": evidence,
        "maps_to": maps_to_value,
    }));
}

/// The compiled `right_angle_policy` search action, defaulting to the registry
/// default `"chamfer"`. A compiled profile always carries the field; a missing
/// value can only come from a raw/legacy profile, which we treat like the
/// default.
pub(crate) fn right_angle_policy(compiled: &Value) -> String {
    compiled
        .get("search_actions")
        .and_then(|a| a.get("right_angle_policy"))
        .and_then(|v| v.as_str())
        .unwrap_or("chamfer")
        .to_string()
}

/// `_reasons`: build the structured review reasons from the metrics.
#[allow(clippy::too_many_arguments)]
pub fn reasons(
    metrics: &Value,
    bends: &Value,
    off_axis: &[Value],
    parallel: &Value,
    fragments: &[Segment],
    detours: &[Value],
    compiled: &Value,
    profile_applied: bool,
    fragment_threshold_mm: f64,
    parallel_window_mm: f64,
    length_ratio_threshold: f64,
    per_net: &[Value],
) -> Vec<Value> {
    let mapping = compiled
        .get("review_reason_map")
        .cloned()
        .unwrap_or_else(|| json!({}));
    let mut reasons: Vec<Value> = Vec::new();

    let right_angle_count = metrics["right_angle_count"].as_i64().unwrap_or(0);
    if right_angle_count > 0 {
        let right_angles = bends
            .get("right_angles")
            .and_then(|r| r.as_array())
            .cloned()
            .unwrap_or_default();
        let worst = right_angles.first().cloned().unwrap_or_else(|| json!({}));
        let mut objects: HashSet<String> = HashSet::new();
        for item in right_angles.iter().take(8) {
            for obj in item
                .get("objects")
                .and_then(|o| o.as_array())
                .cloned()
                .unwrap_or_default()
            {
                objects.insert(obj.as_str().unwrap_or("").to_string());
            }
        }
        let mut objects: Vec<Value> = objects.into_iter().map(Value::from).collect();
        objects.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
        // Under the default "chamfer" policy a surviving right angle is `must`
        // (blocking): the chamfer could not clear, which is a routing failure to
        // look at. Under "strict" the A* already penalized 90-degree corners and
        // the chamfer still ran; a survivor there is an accepted, known
        // deviation (`may`, non-blocking) -- the strict policy prefers to avoid
        // 90s but never fails a net that genuinely cannot route without one.
        let (reason, level, category, message) = if right_angle_policy(compiled) == "strict" {
            (
                "right_angle_deviation", "may", "routing_style",
                format!("{} track junction(s) turn 90 degrees or sharper; strict right_angle_policy penalized them but the chamfer could not clear this corner.", right_angle_count),
            )
        } else {
            (
                "right_angle_bend", "must", "routing_style",
                format!("{} track junction(s) turn 90 degrees or sharper; 45-degree geometry is required.", right_angle_count),
            )
        };
        reason_add(
            &mut reasons,
            &mapping,
            reason,
            level,
            category,
            message,
            objects,
            json!({"count": right_angle_count,
                   "worst_turn_deg": worst.get("turn_deg").cloned().unwrap_or_else(|| json!(0.0)),
                   "location": worst.get("at").cloned().unwrap_or_else(|| json!([]))}),
            "segment",
            None,
        );
    }

    if !off_axis.is_empty() {
        // No style factor can trade this away, so `maps_to` is deliberately
        // empty: an off-lattice track is a broken invariant (the router emits
        // only 0/45/90/135), not a cost the search could have weighed differently.
        let worst = off_axis.first().cloned().unwrap_or_else(|| json!({}));
        let objects: Vec<Value> = off_axis
            .iter()
            .take(8)
            .map(|item| item.get("object_id").cloned().unwrap_or(Value::Null))
            .collect();
        reason_add(
            &mut reasons,
            &mapping,
            "non_octilinear_track",
            "must",
            "routing_style",
            format!(
                "{} track segment(s) run at an arbitrary angle instead of 0/45/90/135 degrees.",
                off_axis.len()
            ),
            objects,
            json!({"count": off_axis.len() as i64,
                   "worst_deviation_deg": worst.get("deviation_deg").cloned().unwrap_or_else(|| json!(0.0)),
                   "worst_angle_deg": worst.get("angle_deg").cloned().unwrap_or_else(|| json!(0.0)),
                   "tolerance_deg": crate::planar::OCTILINEAR_TOL_DEG,
                   "location": worst.get("at").cloned().unwrap_or_else(|| json!([]))}),
            "segment",
            Some(Vec::new()),
        );
    }

    let parallel_risk_count = metrics["parallel_risk_count"].as_i64().unwrap_or(0);
    if parallel_risk_count > 0 {
        let parallel_runs = parallel
            .get("parallel_runs")
            .and_then(|r| r.as_array())
            .cloned()
            .unwrap_or_default();
        let worst = parallel_runs.first().cloned().unwrap_or_else(|| json!({}));
        let objects = worst.get("objects").cloned().unwrap_or_else(|| json!([]));
        reason_add(
            &mut reasons,
            &mapping,
            "parallel_too_close",
            "may",
            "signal_integrity",
            format!(
                "{} foreign-net track pair(s) run parallel within {} mm.",
                parallel_risk_count,
                py_float_str(parallel_window_mm)
            ),
            objects.as_array().cloned().unwrap_or_default(),
            json!({"count": parallel_risk_count,
                   "distance_mm": worst.get("edge_distance_mm").cloned().unwrap_or_else(|| json!(0.0)),
                   "parallel_length_mm": worst.get("parallel_length_mm").cloned().unwrap_or_else(|| json!(0.0)),
                   "window_mm": parallel_window_mm,
                   "location": worst.get("at").cloned().unwrap_or_else(|| json!([]))}),
            "segment",
            None,
        );
    }

    if !fragments.is_empty() {
        let objects: Vec<Value> = fragments
            .iter()
            .take(8)
            .map(|f| json!(f.object_id))
            .collect();
        reason_add(
            &mut reasons,
            &mapping,
            "fragmented_route",
            "may",
            "routing_style",
            format!(
                "{} track segment(s) are shorter than {} mm.",
                fragments.len(),
                py_float_str(fragment_threshold_mm)
            ),
            objects,
            json!({"count": fragments.len(), "threshold_mm": fragment_threshold_mm}),
            "segment",
            None,
        );
    }

    if !detours.is_empty() {
        let worst = detours
            .iter()
            .max_by(|a, b| {
                a.get("ratio")
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0)
                    .partial_cmp(&b.get("ratio").and_then(|v| v.as_f64()).unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .cloned()
            .unwrap_or_else(|| json!({}));
        let objects: Vec<Value> = detours
            .iter()
            .take(8)
            .map(|d| {
                json!(format!(
                    "net:{}",
                    d.get("net").and_then(|v| v.as_i64()).unwrap_or(0)
                ))
            })
            .collect();
        reason_add(
            &mut reasons,
            &mapping,
            "route_too_long",
            "may",
            "routing_style",
            format!(
                "{} net(s) route more than {}x their straight-line lower bound.",
                detours.len(),
                py_float_str(length_ratio_threshold)
            ),
            objects,
            json!({"count": detours.len(),
                   "worst_ratio": worst.get("ratio").cloned().unwrap_or_else(|| json!(0.0)),
                   "worst_net": worst.get("net").cloned().unwrap_or_else(|| json!(0)),
                   "threshold": length_ratio_threshold}),
            "net",
            None,
        );
    }

    if profile_applied {
        let budget = compiled
            .get("search_actions")
            .and_then(|s| s.get("max_via_count"))
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        let max_via = metrics["max_via_count_per_net"].as_i64().unwrap_or(0);
        if max_via > budget {
            let mut nets: Vec<Value> = Vec::new();
            let mut objects: HashSet<String> = HashSet::new();
            for item in per_net {
                if item["over_via_budget"].as_bool().unwrap_or(false) {
                    nets.push(json!(item["net"]));
                    for obj in item["objects"]["vias"]
                        .as_array()
                        .cloned()
                        .unwrap_or_default()
                    {
                        objects.insert(obj.as_str().unwrap_or("").to_string());
                    }
                }
            }
            let mut objects: Vec<Value> = objects.into_iter().map(Value::from).collect();
            objects.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
            reason_add(
                &mut reasons,
                &mapping,
                "excessive_vias",
                "may",
                "routing_style",
                format!(
                    "A net uses {} vias against a profile budget of {}.",
                    max_via, budget
                ),
                objects,
                json!({"max_via_count_per_net": max_via, "profile_budget": budget, "nets": nets}),
                "net",
                None,
            );
        }
        let conflict_mm = metrics["layer_direction_conflict_mm"]
            .as_f64()
            .unwrap_or(0.0);
        if conflict_mm > 0.0 {
            let mut nets: Vec<Value> = Vec::new();
            let mut objects: HashSet<String> = HashSet::new();
            for item in per_net {
                if item["layer_direction_conflict_mm"].as_f64().unwrap_or(0.0) > 0.0 {
                    nets.push(json!(item["net"]));
                    for obj in item["objects"]["layer_direction"]
                        .as_array()
                        .cloned()
                        .unwrap_or_default()
                    {
                        objects.insert(obj.as_str().unwrap_or("").to_string());
                    }
                }
            }
            let mut objects: Vec<Value> = objects.into_iter().map(Value::from).collect();
            objects.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
            let front = compiled
                .get("search_actions")
                .and_then(|s| s.get("front_layer_direction"))
                .cloned()
                .unwrap_or_else(|| json!("none"));
            let back = compiled
                .get("search_actions")
                .and_then(|s| s.get("back_layer_direction"))
                .cloned()
                .unwrap_or_else(|| json!("none"));
            reason_add(
                &mut reasons,
                &mapping,
                "layer_direction_violation",
                "may",
                "routing_style",
                format!(
                    "{} mm of copper runs against the profile's preferred layer axis.",
                    py_float_str(conflict_mm)
                ),
                objects,
                json!({"conflict_mm": conflict_mm, "nets": nets,
                       "front_layer_direction": front, "back_layer_direction": back}),
                "segment",
                None,
            );
        }
    }

    let low: Vec<&Value> = per_net
        .iter()
        .filter(|item| item["confidence_band"] == "low")
        .collect();
    if !low.is_empty() {
        let mut triggered: HashSet<String> = HashSet::new();
        for item in &low {
            if let Some(deductions) = item
                .get("confidence_deductions")
                .and_then(|d| d.as_object())
            {
                for name in deductions.keys() {
                    triggered.insert(name.clone());
                }
            }
        }
        let worst = low
            .iter()
            .map(|item| item["confidence"].as_f64().unwrap_or(0.0))
            .fold(f64::INFINITY, f64::min);
        let objects: Vec<Value> = low
            .iter()
            .take(8)
            .map(|item| json!(format!("net:{}", item["net"])))
            .collect();
        let mut nets: Vec<Value> = Vec::new();
        for item in low.iter().take(8) {
            nets.push(json!({"net": item["net"], "confidence": item["confidence"],
                             "deductions": item["confidence_deductions"]}));
        }
        let mut maps_to: HashSet<String> = HashSet::new();
        for name in &triggered {
            if let Some(reason_name) = CONFIDENCE_REASONS.iter().find(|(n, _)| n == name) {
                if let Some(factors) = mapping.get(reason_name.1).and_then(|f| f.as_array()) {
                    for factor in factors {
                        if let Some(f) = factor.as_str() {
                            maps_to.insert(f.to_string());
                        }
                    }
                }
            }
        }
        let mut maps_to: Vec<Value> = maps_to.into_iter().map(Value::from).collect();
        maps_to.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
        let bands = json!({"high": 0.8, "medium": 0.5});
        reason_add(
            &mut reasons,
            &mapping,
            "low_route_confidence",
            "may",
            "routing_style",
            format!(
                "{} net(s) score below the low-confidence band on routed geometry.",
                low.len()
            ),
            objects,
            json!({"count": low.len(), "worst": worst, "bands": bands, "nets": nets}),
            "net",
            Some(maps_to),
        );
    }
    reasons
}
