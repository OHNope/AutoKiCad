//! Aggregate routed copper into the public candidate review vector.

use super::*;

/// Full review-vector evaluation (`evaluate_route_quality`), operating on a
/// board graph plus its candidate copper.
pub fn evaluate_route_quality(
    graph: &Value,
    copper: &Copper,
    compiled: &Value,
    opts: &QualityOptions,
) -> Result<Value, String> {
    if opts.fragment_threshold_mm < 0.0
        || opts.parallel_min_overlap_mm < 0.0
        || opts.length_ratio_threshold <= 0.0
    {
        return Err("quality thresholds must be non-negative and the ratio positive".to_string());
    }
    if opts.parallel_criterion != "fixed" && opts.parallel_criterion != "stackup_relative" {
        return Err(format!(
            "parallel_criterion must be one of fixed, stackup_relative (got {})",
            opts.parallel_criterion
        ));
    }
    if opts.parallel_height_multiplier <= 0.0 {
        return Err("parallel_height_multiplier must be positive".to_string());
    }
    let weights = compiled
        .get("board_review_metrics")
        .cloned()
        .unwrap_or_else(|| json!({}));
    let parallel_window_mm = match opts.parallel_window_mm {
        Some(w) => w,
        None => {
            let from_profile = compiled
                .get("local_routing_costs")
                .and_then(|l| l.get("parallel_window_mm"))
                .and_then(|v| v.as_f64())
                .unwrap_or(0.0);
            if from_profile > 0.0 {
                from_profile
            } else {
                DEFAULT_PARALLEL_WINDOW_MM
            }
        }
    };
    let copper_layers = board_copper_layers(graph);
    let net_filter: Option<HashSet<i64>> = opts
        .nets
        .as_ref()
        .map(|nets| nets.iter().cloned().collect());
    let segs = segments(&copper.tracks, net_filter.as_ref());
    let net_vias: Vec<&Value> = copper
        .vias
        .iter()
        .filter(|v| {
            let net = v.get("net").and_then(|n| n.as_i64()).unwrap_or(0);
            net > 0 && (net_filter.is_none() || net_filter.as_ref().unwrap().contains(&net))
        })
        .collect();

    // Differential-pair exemption for the parallel-run check.
    let exempt_pairs: HashSet<(i64, i64)>;
    let pair_source: &str;
    let mut pair_tiers = json!({});
    if let Some(differential_pairs) = &opts.differential_pairs {
        let mut set: HashSet<(i64, i64)> = HashSet::new();
        for pair in differential_pairs {
            if pair.len() != 2 {
                return Err(
                    "each differential pair must name exactly two distinct net codes".to_string(),
                );
            }
            let a = pair[0];
            let b = pair[1];
            let key = if a <= b { (a, b) } else { (b, a) };
            set.insert(key);
        }
        exempt_pairs = set;
        pair_source = "caller";
    } else if opts.exempt_differential_pairs {
        let pairs = identify_name_convention_pairs(graph);
        exempt_pairs = pairs.iter().cloned().collect();
        pair_source = "identified";
        let name_convention_count = exempt_pairs.len() as i64;
        pair_tiers =
            json!({"declared": 0, "netclass": 0, "name_convention": name_convention_count});
    } else {
        exempt_pairs = HashSet::new();
        pair_source = "disabled";
    }

    // Stackup-relative layer windows.
    let stackup: Value;
    let layer_windows: HashMap<String, f64>;
    if opts.parallel_criterion == "stackup_relative" {
        match &opts.stackup_entries {
            Some(entries) => {
                stackup = stackup_windows(entries, opts.parallel_height_multiplier);
                let mut windows: HashMap<String, f64> = HashMap::new();
                if let Some(w) = stackup.get("windows").and_then(|w| w.as_object()) {
                    for (layer, value) in w {
                        if copper_layers.contains(layer) {
                            if let Some(v) = value.as_f64() {
                                windows.insert(layer.clone(), v);
                            }
                        }
                    }
                }
                layer_windows = windows;
            }
            None => {
                let status = if opts.stackup_status == "absent" {
                    "absent"
                } else {
                    "unreadable"
                };
                let reason = if opts.stackup_status == "absent" {
                    "the board's setup section carries no stackup"
                } else {
                    "the sidecar received no stackup entries for stackup_relative"
                };
                stackup = json!({"status": status, "reason": reason, "windows": {},
                                 "dielectric_height_mm": {}});
                layer_windows = HashMap::new();
            }
        }
    } else {
        stackup = json!({"status": "not_requested", "windows": {}, "dielectric_height_mm": {}});
        layer_windows = HashMap::new();
    }

    let pads: Vec<Value> = graph
        .get("objects")
        .and_then(|o| o.get("pads"))
        .and_then(|p| p.as_array())
        .cloned()
        .unwrap_or_default();
    let (bends_value, right_angles) = bend_report(&segs, &pads);
    let parallel = parallel_report(
        &segs,
        parallel_window_mm,
        opts.parallel_min_overlap_mm,
        &exempt_pairs,
        &layer_windows,
    );
    let cross_layer_parallel = cross_layer_parallel_report(
        &segs,
        parallel_window_mm,
        opts.parallel_min_overlap_mm,
        &exempt_pairs,
        &layer_windows,
        &copper_layers,
    );
    let fragments: Vec<Segment> = segs
        .iter()
        .filter(|s| s.length_mm < opts.fragment_threshold_mm)
        .cloned()
        .collect();
    let axis_by_layer = if opts.profile_applied {
        layer_axis(compiled, &copper_layers)
    } else {
        HashMap::new()
    };
    let mut conflict_mm = 0.0f64;
    for seg in &segs {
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
        conflict_mm += seg.length_mm * (1.0 - aligned);
    }

    let mut routed_by_net: HashMap<i64, f64> = HashMap::new();
    let mut vias_by_net: HashMap<i64, i64> = HashMap::new();
    for seg in &segs {
        *routed_by_net.entry(seg.net).or_insert(0.0) += seg.length_mm;
    }
    for via in &net_vias {
        let net = via.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
        *vias_by_net.entry(net).or_insert(0) += 1;
    }
    let pad_positions = net_pad_positions(graph, net_filter.as_ref());
    let mut lower_bounds: HashMap<i64, f64> = HashMap::new();
    for (net, points) in &pad_positions {
        lower_bounds.insert(*net, mst_length(points));
    }
    let mut detours: Vec<Value> = Vec::new();
    let mut nets_sorted: Vec<i64> = routed_by_net.keys().cloned().collect();
    nets_sorted.sort();
    for net in nets_sorted {
        let routed = routed_by_net[&net];
        let bound = lower_bounds.get(&net).copied().unwrap_or(0.0);
        if bound <= 1e-6 {
            continue;
        }
        let ratio = routed / bound;
        if ratio > opts.length_ratio_threshold {
            detours.push(
                json!({"net": net, "routed_length_mm": py_round_digits(routed, 6),
                                "lower_bound_mm": py_round_digits(bound, 6),
                                "ratio": py_round_digits(ratio, 4)}),
            );
        }
    }

    let total_length: f64 = segs.iter().map(|s| s.length_mm).sum();
    let max_via_count_per_net = vias_by_net.values().cloned().fold(0i64, i64::max);
    let via_budget = if opts.profile_applied {
        compiled
            .get("search_actions")
            .and_then(|s| s.get("max_via_count"))
            .and_then(|v| v.as_i64())
    } else {
        None
    };
    let per_net = per_net_report(
        &segs,
        &net_vias.iter().map(|v| (*v).clone()).collect::<Vec<_>>(),
        &routed_by_net,
        &lower_bounds,
        &right_angles,
        &parallel,
        &cross_layer_parallel,
        &fragments,
        &axis_by_layer,
        via_budget,
    );
    let low_confidence_count = per_net
        .iter()
        .filter(|item| item["confidence_band"] == "low")
        .count() as i64;

    let off_axis = non_octilinear_segments(&segs);

    let metrics = json!({
        "segment_count": segs.len() as i64,
        "net_count": routed_by_net.len() as i64,
        "length_mm": py_round_digits(total_length, 6),
        "via_count": net_vias.len() as i64,
        "max_via_count_per_net": max_via_count_per_net,
        "bends_by_angle": bends_value["bends_by_angle"],
        "right_angle_count": bends_value["right_angle_count"],
        "non_octilinear_segment_count": off_axis.len() as i64,
        "fragment_count": fragments.len() as i64,
        "parallel_risk_count": parallel["parallel_risk_count"],
        "parallel_exempt_diff_pair_count": parallel["differential_pair_exempt_count"],
        "cross_layer_parallel_count": cross_layer_parallel["cross_layer_parallel_count"],
        "cross_layer_parallel_exempt_diff_pair_count": cross_layer_parallel["differential_pair_exempt_count"],
        "layer_direction_conflict_mm": py_round_digits(conflict_mm, 6),
        "detour_net_count": detours.len() as i64,
        "low_confidence_net_count": low_confidence_count,
    });
    let w = |key: &str| -> f64 { weights.get(key).and_then(|v| v.as_f64()).unwrap_or(0.0) };
    let mut score_terms = Map::new();
    score_terms.insert(
        "length_mm".to_string(),
        json!(w("metric_weight_length_mm") * total_length),
    );
    score_terms.insert(
        "via_count".to_string(),
        json!(w("metric_weight_via_count") * net_vias.len() as f64),
    );
    score_terms.insert(
        "right_angle_count".to_string(),
        json!(
            w("metric_weight_right_angle_count")
                * bends_value["right_angle_count"].as_i64().unwrap_or(0) as f64
        ),
    );
    score_terms.insert(
        "parallel_risk_count".to_string(),
        json!(
            w("metric_weight_parallel_risk")
                * parallel["parallel_risk_count"].as_i64().unwrap_or(0) as f64
        ),
    );
    score_terms.insert(
        "fragment_count".to_string(),
        json!(w("metric_weight_fragment_count") * fragments.len() as f64),
    );
    score_terms.insert(
        "layer_direction_conflict_mm".to_string(),
        json!(w("metric_weight_layer_direction") * conflict_mm),
    );

    let reason_list = reasons(
        &metrics,
        &bends_value,
        &off_axis,
        &parallel,
        &fragments,
        &detours,
        compiled,
        opts.profile_applied,
        opts.fragment_threshold_mm,
        parallel_window_mm,
        opts.length_ratio_threshold,
        &per_net,
    );
    let review_reasons: Vec<Value> = reason_list.iter().map(review_reason_index).collect();
    let review_items: Vec<Value> = reason_list.iter().map(review_item).collect();

    let mut exempt_pairs_sorted: Vec<Vec<i64>> =
        exempt_pairs.iter().map(|(a, b)| vec![*a, *b]).collect();
    for p in exempt_pairs_sorted.iter_mut() {
        p.sort();
    }
    exempt_pairs_sorted.sort();

    let score: f64 = score_terms
        .values()
        .map(|v| v.as_f64().unwrap_or(0.0))
        .sum();
    let profile_id = compiled
        .get("profile_id")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let profile_version = compiled
        .get("profile_version")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let registry_version = compiled
        .get("registry_version")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();

    let mut evidence = Map::new();
    evidence.insert(
        "right_angles".to_string(),
        Value::Array(
            bends_value["right_angles"]
                .as_array()
                .map(|a| a.iter().take(32).cloned().collect::<Vec<_>>())
                .unwrap_or_default(),
        ),
    );
    evidence.insert(
        "parallel_runs".to_string(),
        Value::Array(
            parallel["parallel_runs"]
                .as_array()
                .map(|a| a.iter().take(32).cloned().collect::<Vec<_>>())
                .unwrap_or_default(),
        ),
    );
    evidence.insert(
        "cross_layer_parallel_runs".to_string(),
        Value::Array(
            cross_layer_parallel["cross_layer_parallel_runs"]
                .as_array()
                .map(|a| a.iter().take(32).cloned().collect::<Vec<_>>())
                .unwrap_or_default(),
        ),
    );
    evidence.insert("fragments".to_string(), Value::Array(fragments.iter().take(32).map(|f| json!({
        "object_id": f.object_id, "net": f.net, "length_mm": py_round_digits(f.length_mm, 6),
    })).collect::<Vec<_>>()));
    evidence.insert(
        "detours".to_string(),
        Value::Array(detours.iter().take(32).cloned().collect::<Vec<_>>()),
    );
    evidence.insert(
        "non_octilinear_segments".to_string(),
        Value::Array(off_axis.iter().take(32).cloned().collect::<Vec<_>>()),
    );

    // The one part of this report that is a pass/fail contract rather than a
    // ranking input. Geometry is the hard half (the router must never leave the
    // 0/45/90/135 set); right angles are the soft-but-failing half (routable,
    // occasionally accepted by a fab, never the better answer). Under
    // `right_angle_policy == "strict"` a surviving right angle is a *known
    // deviation*: the A* penalized it and the chamfer still could not clear it,
    // so the gate passes (the route is accepted) and the corner is reported in
    // `known_deviations` rather than as a blocking `right_angle_bend`.
    let right_angle_count = bends_value["right_angle_count"].as_i64().unwrap_or(0);
    let strict_right_angle = right_angle_policy(compiled) == "strict";
    let routing_style_gate = json!({
        "status": if off_axis.is_empty() && (right_angle_count == 0 || strict_right_angle) { "pass" } else { "fail" },
        "required_geometry": "octilinear_0_45_90_135",
        "angle_tolerance_deg": crate::planar::OCTILINEAR_TOL_DEG,
        "non_octilinear_segment_count": off_axis.len() as i64,
        "right_angle_count": right_angle_count,
        "failing_reasons": reason_list.iter()
            .filter(|r| r["level"] == "must")
            .map(|r| r["reason"].clone())
            .collect::<Vec<_>>(),
        "rationale": if strict_right_angle {
            "Arbitrary-angle copper is an emission defect. A surviving 90-degree corner under strict right_angle_policy is a known deviation: the A* penalized it and the chamfer could not clear it, and the route is accepted rather than failed."
        } else {
            "Arbitrary-angle copper is an emission defect. A 90-degree corner is manufacturable and some fabs accept it, but the 45-degree chamfer that replaces it is always at least as good, so a surviving right angle marks a route to fix rather than a candidate to ship."
        },
    });
    // `known_deviations`: accepted, non-gate-failing geometry under strict
    // policy. Empty under the default "chamfer" policy (where a right angle is a
    // blocking `right_angle_bend` instead).
    let known_deviations: Vec<Value> = if strict_right_angle && right_angle_count > 0 {
        vec![json!({
            "kind": "right_angle",
            "policy": "strict",
            "count": right_angle_count,
            "corners": bends_value["right_angles"].as_array().cloned().unwrap_or_default(),
        })]
    } else {
        Vec::new()
    };

    let result = json!({
        "success": true, "schema_version": "pcb_route_quality.v1",
        "board_hash": graph.get("source").and_then(|s| s.get("sha256")).and_then(|v| v.as_str()).unwrap_or("").to_string(),
        "style_profile": {"profile_id": profile_id, "profile_version": profile_version,
                          "registry_version": registry_version,
                          "applied": opts.profile_applied},
        "thresholds": {"fragment_threshold_mm": opts.fragment_threshold_mm,
                       "parallel_window_mm": py_round_digits(parallel_window_mm, 6),
                       "parallel_min_overlap_mm": opts.parallel_min_overlap_mm,
                       "length_ratio_threshold": opts.length_ratio_threshold},
        "metrics": metrics,
        "routing_style_gate": routing_style_gate,
        "per_net": per_net,
        "cross_layer_parallel": cross_layer_parallel,
        "parallel_criterion": {
            "mode": opts.parallel_criterion,
            "fallback_window_mm": py_round_digits(parallel_window_mm, 6),
            "height_multiplier": if opts.parallel_criterion == "stackup_relative" { json!(opts.parallel_height_multiplier) } else { Value::Null },
            "stackup_status": stackup.get("status").cloned().unwrap_or_else(|| json!("not_requested")),
            "stackup_reason": stackup.get("reason").cloned().unwrap_or(Value::Null),
            "dielectric_height_mm": stackup.get("dielectric_height_mm").cloned().unwrap_or_else(|| json!({})),
            "layer_windows_mm": layer_windows.iter().map(|(k, v)| (k.clone(), json!(v))).collect::<Map<_, _>>(),
            "is_coupling_model": false,
        },
        "differential_pairs": {
            "exemption_source": pair_source,
            "exempt_pair_count": exempt_pairs.len() as i64,
            "exempt_pairs": exempt_pairs_sorted,
            "removed_parallel_finding_count": parallel["differential_pair_exempt_count"],
            "identification_tier_counts": pair_tiers,
            "detail_tool": "evaluate_pcb_differential_pairs",
        },
        "score_terms": score_terms.iter().map(|(k, v)| (k.clone(), json!(py_round_digits(v.as_f64().unwrap_or(0.0), 6)))).collect::<Map<_, _>>(),
        "score": py_round_digits(score, 6),
        "score_direction": "lower_is_better",
        "review_reasons": review_reasons,
        "review_items": review_items,
        "evidence": evidence,
        "known_deviations": known_deviations,
        "limitations": [
            "Metrics are deterministic straight-track/via geometry only; arc tracks count toward connectivity but not these metrics, and nothing here models fields, impedance, thermal behaviour or manufacturing sign-off.",
            "The score ranks routed candidates and never participates in a capability gate; routing_style_gate is the one pass/fail verdict here, and it covers track angles only.",
            "parallel_risk_count is a proximity proxy for crosstalk, not a coupling model: it measures same-layer distance, direction alignment and overlap, and stays non_blocking in either criterion mode.",
            "cross_layer_parallel_count is the same proxy across adjacent copper layers (broadside projection overlap); it is always measured so the effect of cross_layer_parallel_cost is auditable even when that soft cost is off.",
            "Identified differential pairs are exempted from the parallel-run check because their two polarities are foreign nets by construction; run evaluate_pcb_differential_pairs for their own symmetry, skew and coupling review.",
        ],
    });
    Ok(result)
}

/// Score one routed candidate in memory: project the ops onto the base graph,
/// run the connectivity gate, and compute the review vector.
pub fn evaluate_candidate(
    graph: &Value,
    operations: &[Value],
    net_pad_groups: &[Vec<String>],
    compiled: &Value,
    verify_connectivity: bool,
    opts: &QualityOptions,
) -> Result<Value, String> {
    let copper = project_copper(graph, operations)?;
    let mut connected = true;
    let mut checks: Vec<Value> = Vec::new();
    if verify_connectivity {
        for group in net_pad_groups {
            if group.is_empty() {
                continue;
            }
            let root = &group[0];
            for pad in &group[1..] {
                let check = check_pad_connectivity(graph, &copper, root, pad, None)?;
                checks.push(json!({"start_pad_id": root, "end_pad_id": pad,
                                   "connected": check["connected"]}));
                connected = connected && check["connected"].as_bool().unwrap_or(false);
            }
        }
    }
    let quality = evaluate_route_quality(graph, &copper, compiled, opts)?;
    Ok(json!({
        "connected": connected,
        "pad_checks": checks,
        "quality": quality,
    }))
}
