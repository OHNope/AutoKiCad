//! Map pair measurements and uncertainty into review findings.

use super::*;

// --- findings ---------------------------------------------------------------

fn finding(
    pair: &Value,
    reason: &str,
    aspect: Option<&str>,
    level: &str,
    category: &str,
    message: String,
    evidence: Value,
    may_block: bool,
) -> Value {
    let covered = aspect
        .map(|a| {
            pair["kicad_rule_coverage"]["covered_aspects"]
                .as_array()
                .map(|arr| arr.iter().any(|v| v.as_str() == Some(a)))
                .unwrap_or(false)
        })
        .unwrap_or(false);
    let authoritative = pair["target"]["authoritative"].as_bool().unwrap_or(false);
    let blocking = may_block && authoritative && !covered;
    let message = if covered {
        let rules = pair["kicad_rule_coverage"]["rules"]
            .as_array()
            .map(|r| {
                r.iter()
                    .filter_map(|v| v.as_str())
                    .collect::<Vec<_>>()
                    .join(", ")
            })
            .unwrap_or_else(|| "a custom rule".to_string());
        format!("{} KiCad DRC already constrains this aspect through {}; this item complements it and does not gate.", message, rules)
    } else {
        message
    };
    let mut ev = Map::new();
    ev.insert("pair_id".to_string(), pair["pair_id"].clone());
    ev.insert(
        "identification_tier".to_string(),
        pair["identification"]["tier"].clone(),
    );
    ev.insert(
        "target_source".to_string(),
        pair["target"]["source"].clone(),
    );
    ev.insert("kicad_drc_covered_aspect".to_string(), json!(covered));
    if let Some(obj) = evidence.as_object() {
        for (k, v) in obj {
            ev.insert(k.clone(), v.clone());
        }
    }
    json!({
        "reason": reason,
        "review_id": format!("pcb.diff_pair.{}", reason),
        "level": if blocking { "must" } else { level },
        "object_scope": "net",
        "category": category,
        "message": message,
        "objects": [format!("net:{}", pair["nets"]["positive"]["net"]), format!("net:{}", pair["nets"]["negative"]["net"])],
        "pair_id": pair["pair_id"],
        "identification_tier": pair["identification"]["tier"],
        "blocking_level": if blocking { "blocks_release" } else { "non_blocking" },
        "evidence": ev,
    })
}

pub(super) fn unknown_reasons(pair: &Value, graph: &Value, geometry: &Value) -> Vec<Value> {
    let positive_net = pair["nets"]["positive"]["net"].as_i64().unwrap_or(0);
    let negative_net = pair["nets"]["negative"]["net"].as_i64().unwrap_or(0);
    let mut reasons: Vec<Value> = Vec::new();
    let nets = [positive_net, negative_net];
    if let Some(arcs) = graph
        .get("objects")
        .and_then(|o| o.get("arcs"))
        .and_then(|a| a.as_array())
    {
        if arcs
            .iter()
            .any(|a| nets.contains(&a.get("net").and_then(|v| v.as_i64()).unwrap_or(0)))
        {
            reasons.push(json!({"reason": "arc_copper_not_modelled",
                                "detail": "One polarity uses arc copper; length, gap and coupling here are measured from straight segments only."}));
        }
    }
    if let Some(zones) = graph
        .get("objects")
        .and_then(|o| o.get("zones"))
        .and_then(|z| z.as_array())
    {
        if zones
            .iter()
            .any(|z| nets.contains(&z.get("net").and_then(|v| v.as_i64()).unwrap_or(0)))
        {
            reasons.push(json!({"reason": "zone_copper_not_modelled",
                                "detail": "One polarity carries zone copper, which this analyzer does not convert into routed length."}));
        }
    }
    let routed = geometry.get("routed").cloned().unwrap_or_else(|| json!({}));
    let pl = routed["positive_length_mm"].as_f64().unwrap_or(0.0);
    let nl = routed["negative_length_mm"].as_f64().unwrap_or(0.0);
    if pl <= 0.0 && nl <= 0.0 {
        reasons.push(json!({"reason": "pair_not_routed",
                            "detail": "Neither polarity has routed copper on this board."}));
    } else if pl <= 0.0 || nl <= 0.0 {
        reasons.push(json!({"reason": "single_polarity_routed",
                            "detail": "Only one polarity is routed, so skew, gap and coupling cannot be measured."}));
    }
    if geometry["gap_mm"]["sample_count"].as_i64().unwrap_or(0) == 0 && pl > 0.0 && nl > 0.0 {
        reasons.push(json!({"reason": "no_coupled_run",
                            "detail": "The two polarities never run within the coupling window, so no gap statistic exists."}));
    }
    reasons
}

/// A declared pair's trunk skew in time against the budget its caller resolved from
/// `skew.timing` (`pcb_timing_budget` holds the delay model; this only applies it): the delay
/// difference per copper layer plus the via-count difference, with the model's uncertainty.
/// `pass` holds at both ends of the range, `fail` at neither, anything else is `undetermined`.
pub(super) fn skew_timing(pair: &Value, geometry: &Value) -> Option<Value> {
    let budget = pair["target"].get("skew_budget")?;
    let rates = budget["ps_per_mm"].as_object()?;
    let routed = &geometry["routed"];
    let mut copper = 0.0;
    for (side, sign) in [("positive_layer_lengths_mm", 1.0), ("negative_layer_lengths_mm", -1.0)] {
        for (layer, length) in routed[side].as_object()? {
            copper += sign * length.as_f64()? * rates.get(layer)?.as_f64()?;
        }
    }
    let symmetry = &geometry["symmetry"];
    let via = (symmetry["positive_via_count"].as_i64()? - symmetry["negative_via_count"].as_i64()?)
        as f64 * budget["via_ps"].as_f64()?;
    let delta = copper + via;
    let uncertainty = budget["copper_uncertainty"].as_f64()? * copper.abs()
        + budget["via_uncertainty"].as_f64()? * via.abs()
        + budget["internal_skew_ps"].as_f64()?;
    let (lo, hi) = (budget["budget_ps"][0].as_f64()?, budget["budget_ps"][1].as_f64()?);
    let (low, high) = (delta - uncertainty, delta + uncertainty);
    let verdict = if lo > hi || high < lo || low > hi {
        "fail"
    } else if low >= lo && high <= hi {
        "pass"
    } else {
        "undetermined"
    };
    let round2 = |v: f64| (v * 100.0).round() / 100.0;
    Some(json!({"basis": budget["basis"], "level": budget["level"],
                "budget_ps": budget["budget_ps"], "internal_skew_ps": budget["internal_skew_ps"],
                "delta_ps": round2(delta), "uncertainty_ps": round2(uncertainty),
                "verdict": verdict}))
}

pub(super) fn pair_findings(
    pair: &Value,
    geometry: &Value,
    unknowns: &[Value],
    skew: Option<&Value>,
    assumed_max_skew_mm: f64,
    assumed_uncoupled_span_mm: f64,
) -> Vec<Value> {
    let mut findings: Vec<Value> = Vec::new();
    let routed = geometry.get("routed").cloned().unwrap_or_else(|| json!({}));
    let symmetry = geometry
        .get("symmetry")
        .cloned()
        .unwrap_or_else(|| json!({}));
    let unknown_set: HashSet<&str> = unknowns
        .iter()
        .filter_map(|u| u.get("reason").and_then(|v| v.as_str()))
        .collect();

    if pair["identification"]["tier"] == "name_convention" {
        findings.push(finding(
            pair, "identification_unverified", None, "info", "signal_integrity",
            format!("{} was identified from KiCad's net-name suffix rule only; no design rule, netclass or routing profile declares it as a differential pair. Every measurement below is an observation against an assumed threshold.", pair["pair_id"].as_str().unwrap_or("")),
            json!({"tier_evidence": pair["identification"]["evidence"]}), false));
    }

    if unknown_set.contains("single_polarity_routed") {
        findings.push(finding(
            pair,
            "single_polarity_routed",
            None,
            "should",
            "connectivity",
            format!(
                "{} has copper on only one polarity ({} mm vs {} mm).",
                pair["pair_id"].as_str().unwrap_or(""),
                py_float_str(routed["positive_length_mm"].as_f64().unwrap_or(0.0)),
                py_float_str(routed["negative_length_mm"].as_f64().unwrap_or(0.0))
            ),
            json!({"positive_length_mm": routed["positive_length_mm"],
                   "negative_length_mm": routed["negative_length_mm"]}),
            true,
        ));
    }
    if unknown_set.contains("pair_not_routed") {
        findings.push(finding(
            pair,
            "pair_unrouted",
            None,
            "info",
            "connectivity",
            format!(
                "{} has no routed copper on either polarity.",
                pair["pair_id"].as_str().unwrap_or("")
            ),
            json!({}),
            false,
        ));
    }
    for unknown in unknowns {
        let reason = unknown.get("reason").and_then(|v| v.as_str()).unwrap_or("");
        if matches!(
            reason,
            "arc_copper_not_modelled" | "zone_copper_not_modelled" | "no_coupled_run"
        ) {
            findings.push(finding(
                pair, "geometry_unknown", None, "info", "signal_integrity",
                format!("{}: {} The affected measurements are reported as unknown rather than as a pass.",
                        pair["pair_id"].as_str().unwrap_or(""),
                        unknown.get("detail").and_then(|v| v.as_str()).unwrap_or("")),
                json!({"unknown_reason": reason}), false));
        }
    }

    let measurable =
        !unknown_set.contains("single_polarity_routed") && !unknown_set.contains("pair_not_routed");
    if measurable {
        if let Some(skew) = skew {
            let verdict = skew["verdict"].as_str().unwrap_or("undetermined");
            if verdict != "pass" {
                let delta = skew["delta_ps"].as_f64().unwrap_or(0.0);
                let budget = skew["budget_ps"][1].as_f64().unwrap_or(0.0);
                findings.push(finding(
                    pair,
                    "length_skew",
                    Some("skew"),
                    "should",
                    "signal_integrity",
                    format!(
                        "{} skews {:+.1} ps ±{:.1} ps ({} mm) against its {} budget of ±{:.1} ps{}",
                        pair["pair_id"].as_str().unwrap_or(""),
                        delta,
                        skew["uncertainty_ps"].as_f64().unwrap_or(0.0),
                        py_float_str(geometry["length_mismatch_mm"].as_f64().unwrap_or(0.0)),
                        skew["basis"].as_str().unwrap_or(""),
                        budget,
                        if verdict == "fail" { "." } else { ": the range straddles it, so it is undecided." }
                    ),
                    json!({"length_mismatch_mm": geometry["length_mismatch_mm"],
                           "length_mismatch_ratio": geometry["length_mismatch_ratio"],
                           "skew": skew}),
                    skew["level"] == "must",
                ));
            }
        } else if pair["target"].get("skew_budget").is_none() {
            let rule_skew = pair["target"]["skew_limit_mm"].as_f64();
            let skew_limit = rule_skew.unwrap_or(assumed_max_skew_mm);
            let mismatch = geometry["length_mismatch_mm"].as_f64().unwrap_or(0.0);
            if mismatch > skew_limit {
                findings.push(finding(
                    pair,
                    "length_skew",
                    Some("skew"),
                    "should",
                    "signal_integrity",
                    format!(
                        "{} skews {} mm against a {} limit of {} mm.",
                        pair["pair_id"].as_str().unwrap_or(""),
                        py_float_str(mismatch),
                        if rule_skew.is_some() { "design-rule" } else { "assumed" },
                        py_float_str(skew_limit)
                    ),
                    json!({"length_mismatch_mm": mismatch,
                           "length_mismatch_ratio": geometry["length_mismatch_ratio"],
                           "limit_mm": skew_limit,
                           "limit_is_declared": rule_skew.is_some()}),
                    rule_skew.is_some(),
                ));
            }
        }

        if pair["target"]
            .get("continuous_coupling_required")
            .and_then(|value| value.as_bool())
            .unwrap_or(true)
        {
            let declared_span = pair["target"]["max_uncoupled_span_mm"].as_f64();
            let span_limit = declared_span.unwrap_or(assumed_uncoupled_span_mm);
            let span = geometry["longest_uncoupled_span_mm"]
                .as_f64()
                .unwrap_or(0.0);
            if span > span_limit {
                findings.push(finding(
                    pair, "uncoupled_span", Some("uncoupled"), "should", "signal_integrity",
                    format!("{} runs {} mm uncoupled in one span against a {} limit of {} mm (coupling window {} mm, {}).",
                            pair["pair_id"].as_str().unwrap_or(""), py_float_str(span),
                            if declared_span.is_some() { "declared" } else { "assumed" },
                            py_float_str(span_limit),
                            py_float_str(geometry["coupling_window_mm"].as_f64().unwrap_or(0.0)),
                            geometry["coupling_window_source"].as_str().unwrap_or("")),
                    json!({"longest_uncoupled_span_mm": span,
                           "uncoupled_length_mm": geometry["uncoupled_length_mm"],
                           "coupled_length_mm": geometry["coupled_length_mm"],
                           "limit_mm": span_limit,
                           "limit_is_declared": declared_span.is_some(),
                           "coupling_window_mm": geometry["coupling_window_mm"]}),
                    declared_span.is_some()));
            }
        }

        let gap = geometry.get("gap_mm").cloned().unwrap_or_else(|| json!({}));
        let tolerance = pair["target"]["gap_tolerance_mm"].as_f64();
        let target_deviation = gap["target_deviation_mm"].as_f64();
        let maximum_spacing_enforced = pair["target"]
            .get("maximum_spacing_enforced")
            .and_then(|value| value.as_bool())
            .unwrap_or(true);
        if maximum_spacing_enforced {
            if let (Some(dev), Some(tol)) = (target_deviation, tolerance) {
                if dev > tol {
                    findings.push(finding(
                        pair, "gap_deviation", Some("gap"), "should", "signal_integrity",
                        format!("{} holds a mean centerline spacing of {} mm against a declared target of {} +/- {} mm.",
                                pair["pair_id"].as_str().unwrap_or(""),
                                py_float_str(gap["centerline_mean"].as_f64().unwrap_or(0.0)),
                                py_float_str(gap["centerline_target_mm"].as_f64().unwrap_or(0.0)),
                                py_float_str(tol)),
                        json!({"gap_mean_mm": gap["mean"], "gap_min_mm": gap["min"],
                               "gap_max_mm": gap["max"], "gap_stddev_mm": gap["stddev"],
                               "centerline_gap_mean_mm": gap["centerline_mean"],
                               "centerline_gap_min_mm": gap["centerline_min"],
                               "centerline_gap_max_mm": gap["centerline_max"],
                               "centerline_target_mm": gap["centerline_target_mm"],
                               "target_mm": gap["target_mm"], "tolerance_mm": tol,
                               "limit_is_declared": true}), true));
                }
            } else if target_deviation.is_some() && tolerance.is_none() {
                findings.push(finding(
                    pair, "gap_observed", Some("gap"), "info", "signal_integrity",
                    format!("{} holds a mean centerline spacing of {} mm against a target of {} mm; no tolerance is declared, so this is an observation only.",
                            pair["pair_id"].as_str().unwrap_or(""),
                            py_float_str(gap["centerline_mean"].as_f64().unwrap_or(0.0)),
                            py_float_str(gap["centerline_target_mm"].as_f64().unwrap_or(0.0))),
                    json!({"gap_mean_mm": gap["mean"], "gap_stddev_mm": gap["stddev"],
                           "centerline_gap_mean_mm": gap["centerline_mean"],
                           "centerline_target_mm": gap["centerline_target_mm"],
                           "target_mm": gap["target_mm"], "limit_is_declared": false}), false));
            }
        } else if target_deviation.is_some() {
            findings.push(finding(
                pair, "gap_observed", Some("gap"), "info", "signal_integrity",
                format!("{} has a measured topology gap of {} mm; maximum spacing is not enforced outside declared coupled regions.",
                        pair["pair_id"].as_str().unwrap_or(""),
                        py_float_str(gap["centerline_mean"].as_f64().unwrap_or(0.0))),
                json!({"centerline_gap_mean_mm": gap["centerline_mean"],
                       "centerline_target_mm": gap["centerline_target_mm"],
                       "spacing_scope": pair["target"].get("spacing_scope").cloned().unwrap_or(Value::Null),
                       "limit_is_declared": false}), false));
        }

        if symmetry["via_count_difference"].as_i64().unwrap_or(0) > 0 {
            findings.push(finding(
                pair,
                "asymmetric_vias",
                None,
                "should",
                "signal_integrity",
                format!(
                    "{} uses {} via(s) on the positive half and {} on the negative half.",
                    pair["pair_id"].as_str().unwrap_or(""),
                    symmetry["positive_via_count"].as_i64().unwrap_or(0),
                    symmetry["negative_via_count"].as_i64().unwrap_or(0)
                ),
                json!({"positive_via_count": symmetry["positive_via_count"],
                       "negative_via_count": symmetry["negative_via_count"]}),
                false,
            ));
        }
        if !symmetry["layer_sequence_match"].as_bool().unwrap_or(true) {
            findings.push(finding(
                pair,
                "asymmetric_layers",
                None,
                "should",
                "signal_integrity",
                format!(
                    "{} routes its halves through different layer sequences ({} vs {}).",
                    pair["pair_id"].as_str().unwrap_or(""),
                    serde_json::to_string(&symmetry["positive_layer_sequence"]).unwrap_or_default(),
                    serde_json::to_string(&symmetry["negative_layer_sequence"]).unwrap_or_default()
                ),
                json!({"positive_layer_sequence": symmetry["positive_layer_sequence"],
                       "negative_layer_sequence": symmetry["negative_layer_sequence"],
                       "shared_layers": symmetry["shared_layers"]}),
                !symmetry["shared_layers"]
                    .as_array()
                    .map(|a| !a.is_empty())
                    .unwrap_or(false),
            ));
        }
        if symmetry["bend_count_difference"].as_i64().unwrap_or(0) > 0 {
            findings.push(finding(
                pair,
                "asymmetric_bends",
                None,
                "may",
                "routing_style",
                format!(
                    "{} bends {} time(s) on the positive half and {} on the negative half.",
                    pair["pair_id"].as_str().unwrap_or(""),
                    symmetry["positive_bend_count"].as_i64().unwrap_or(0),
                    symmetry["negative_bend_count"].as_i64().unwrap_or(0)
                ),
                json!({"positive_bend_count": symmetry["positive_bend_count"],
                       "negative_bend_count": symmetry["negative_bend_count"]}),
                false,
            ));
        }
    }
    findings
}

pub(super) fn pair_status(unknowns: &[Value], findings: &[Value]) -> &'static str {
    if !unknowns.is_empty() {
        return "unknown";
    }
    if findings
        .iter()
        .any(|f| f["blocking_level"] == "blocks_release")
    {
        return "violation";
    }
    if findings
        .iter()
        .any(|f| matches!(f["level"].as_str(), Some("should" | "may")))
    {
        return "observed";
    }
    "ok"
}

pub(super) fn review_item(finding: &Value) -> Value {
    json!({
        "review_id": finding["review_id"], "source": "custom_rule",
        "level": finding["level"], "object_scope": finding["object_scope"],
        "category": finding["category"], "message": finding["message"],
        "objects": finding["objects"], "reason": finding["reason"],
        "evidence": finding["evidence"], "blocking_level": finding["blocking_level"],
    })
}
