//! Differential-pair symmetry, skew and coupling review over a routed board.
//!
//! Rust single implementation of the former `pcb_diff_pair.py`:
//! identification is tiered (`declared` / `netclass` / `name_convention`), the
//! tier travels with every record, and only a declared tolerance can raise a
//! blocking finding.  Lengths, gaps and coupling are deterministic track
//! geometry; nothing here is a coupling or impedance model.
//!
//! The sidecar never reads `.kicad_pcb` files, so the bridge passes the parsed
//! board graph, the parsed `.kicad_pro` net-settings structure, and the raw
//! `.kicad_dru` text (parsed here with a minimal S-expression reader).

use crate::json::*;
use crate::scoring::{
    bend_report, is_power_like, match_dp_suffix, py_float_str, rounded_point, segments,
    suffix_base_name, Segment,
};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

pub const SCHEMA: &str = "pcb_diff_pair_quality.v1";
pub const TIERS: [&str; 3] = ["declared", "netclass", "name_convention"];

const DEFAULT_COUPLING_WINDOW_MM: f64 = 0.6;
const COUPLING_WINDOW_GAP_FACTOR: f64 = 2.0;
mod design_rules;
mod findings;
mod geometry;
mod identification;
use design_rules::design_rules;
use findings::{pair_findings, pair_status, review_item, skew_timing, unknown_reasons};
use geometry::pair_geometry;
use identification::identify_differential_pairs;

// --- entry point ------------------------------------------------------------

#[allow(clippy::too_many_arguments)]
pub fn evaluate_differential_pairs(
    graph: &Value,
    declared_pairs: &[Value],
    netclasses: &Value,
    dru_text: Option<&str>,
    dru_path: Option<&str>,
    nets: Option<&[i64]>,
    sample_step_mm: f64,
    coupling_window_mm: Option<f64>,
    assumed_max_skew_mm: f64,
    assumed_uncoupled_span_mm: f64,
) -> Result<Value, String> {
    if sample_step_mm <= 0.0 {
        return Err("sample_step_mm must be positive".to_string());
    }
    if let Some(w) = coupling_window_mm {
        if w <= 0.0 {
            return Err("coupling_window_mm must be positive when supplied".to_string());
        }
    }
    if assumed_max_skew_mm < 0.0 || assumed_uncoupled_span_mm < 0.0 {
        return Err("assumed thresholds must be non-negative".to_string());
    }
    let identified =
        identify_differential_pairs(graph, declared_pairs, netclasses, dru_text, dru_path)?;
    let (attributed_rule_count, unattributed_rules) = match dru_text {
        Some(text) => {
            let parsed = design_rules(text);
            let attributed = parsed
                .get("rules")
                .and_then(|r| r.as_array())
                .map(|a| a.len() as i64)
                .unwrap_or(0);
            let unattributed = parsed
                .get("unattributed")
                .and_then(|r| r.as_array())
                .map(|a| {
                    a.iter()
                        .filter_map(|r| r.get("rule").and_then(|v| v.as_str()).map(String::from))
                        .collect::<Vec<String>>()
                })
                .unwrap_or_default();
            (attributed, unattributed)
        }
        None => (0, Vec::new()),
    };
    let net_filter: Option<HashSet<i64>> = nets.map(|n| n.iter().cloned().collect());
    let tracks_vec: Vec<Value> = graph
        .get("objects")
        .and_then(|o| o.get("tracks"))
        .and_then(|t| t.as_array())
        .cloned()
        .unwrap_or_default();
    let segs = segments(&tracks_vec, None);

    let mut records: Vec<Value> = Vec::new();
    let mut findings: Vec<Value> = Vec::new();
    for pair in &identified.pairs {
        if let Some(filter) = &net_filter {
            let pn = pair["nets"]["positive"]["net"].as_i64().unwrap_or(0);
            let nn = pair["nets"]["negative"]["net"].as_i64().unwrap_or(0);
            if !filter.contains(&pn) && !filter.contains(&nn) {
                continue;
            }
        }
        let geometry = pair_geometry(pair, graph, &segs, sample_step_mm, coupling_window_mm);
        let unknowns = unknown_reasons(pair, graph, &geometry);
        let routed = !unknowns.iter().any(|u| {
            matches!(u["reason"].as_str(), Some("single_polarity_routed" | "pair_not_routed"))
        });
        let skew = if routed { skew_timing(pair, &geometry) } else { None };
        let pair_findings = pair_findings(
            pair,
            &geometry,
            &unknowns,
            skew.as_ref(),
            assumed_max_skew_mm,
            assumed_uncoupled_span_mm,
        );
        let status = pair_status(&unknowns, &pair_findings);
        let finding_ids: Vec<String> = pair_findings
            .iter()
            .map(|f| f["review_id"].as_str().unwrap_or("").to_string())
            .collect();
        findings.extend(pair_findings);
        let mut record = pair.clone();
        record["geometry"] = geometry;
        record["skew"] = skew.unwrap_or(Value::Null);
        record["status"] = Value::from(status);
        record["unknowns"] = Value::Array(unknowns);
        record["findings"] = Value::Array(finding_ids.into_iter().map(Value::from).collect());
        records.push(record);
    }

    let tier_counts = |tier: &str| {
        records
            .iter()
            .filter(|r| r["identification"]["tier"] == tier)
            .count() as i64
    };
    let blocking = findings
        .iter()
        .filter(|f| f["blocking_level"] == "blocks_release")
        .count() as i64;
    let review_items: Vec<Value> = findings.iter().map(review_item).collect();
    // "The tool ran" and "the tool measured something" have to be distinguishable in the
    // output: with no pair identified and near misses on the board, say so in one line
    // instead of leaving a bare pair_count: 0 to be read as "no pairs exist".
    let near_miss_hint = if records.is_empty() && !identified.near_misses.is_empty() {
        let names: Vec<String> = identified
            .near_misses
            .iter()
            .filter_map(|entry| entry.get("net_names").and_then(|n| n.as_array()))
            .map(|pair| {
                pair.iter()
                    .filter_map(|n| n.as_str())
                    .collect::<Vec<&str>>()
                    .join(" + ")
            })
            .collect();
        Value::from(format!(
            "0 pairs identified by any tier; candidates found by a non-KiCad suffix convention: {} -- pass declared_pairs to measure them.",
            names.join(", ")))
    } else {
        Value::Null
    };
    Ok(json!({
        "success": true, "schema_version": SCHEMA,
        "board_hash": graph.get("source").and_then(|s| s.get("sha256")).and_then(|v| v.as_str()).unwrap_or("").to_string(),
        "identification": {
            "tiers": TIERS,
            "tier_counts": {"declared": tier_counts("declared"),
                            "netclass": tier_counts("netclass"),
                            "name_convention": tier_counts("name_convention")},
            "suffix_rule": "BOARD::MatchDpSuffix (case-sensitive +/-, P/N)",
            "excluded_nets": identified.exclusions,
            "unmatched_polarity_nets": identified.unmatched,
            "near_miss_suffix_pairs": identified.near_misses,
            "near_miss_hint": near_miss_hint,
            "netclass_source": {"status": netclasses.get("status").and_then(|v| v.as_str()).unwrap_or("absent"),
                                "path": netclasses.get("path").cloned().unwrap_or(Value::Null)},
            "design_rule_source": {
                "status": if dru_text.is_some() { "read" } else { "absent" },
                "path": dru_path.map(Value::from).unwrap_or(Value::Null),
                "attributed_rule_count": attributed_rule_count,
                "unattributed_rules": unattributed_rules,
            },
        },
        "thresholds": {
            "sample_step_mm": sample_step_mm,
            "coupling_window_mm": coupling_window_mm.map(Value::from).unwrap_or(Value::Null),
            "default_coupling_window_mm": DEFAULT_COUPLING_WINDOW_MM,
            "coupling_window_gap_factor": COUPLING_WINDOW_GAP_FACTOR,
            "assumed_max_skew_mm": assumed_max_skew_mm,
            "assumed_uncoupled_span_mm": assumed_uncoupled_span_mm,
        },
        "metrics": {
            "pair_count": records.len() as i64,
            "declared_pair_count": tier_counts("declared"),
            "netclass_pair_count": tier_counts("netclass"),
            "name_convention_pair_count": tier_counts("name_convention"),
            "excluded_net_pair_count": identified.exclusions.len() as i64,
            "near_miss_suffix_pair_count": identified.near_misses.len() as i64,
            "unknown_pair_count": records.iter().filter(|r| r["status"] == "unknown").count() as i64,
            "violation_pair_count": records.iter().filter(|r| r["status"] == "violation").count() as i64,
            "blocking_finding_count": blocking,
        },
        "pairs": records,
        "review_items": review_items,
        "limitations": [
            "Identification below the declared tier is a naming convention, not a declaration; KiCad's own suffix rule matches supply rails such as VIN+/VIN-, which are excluded here by a documented power/plane rule that KiCad does not apply.",
            "Lengths, gaps and coupling are straight-segment geometry: arc copper, zone copper and pad-internal copper are reported as unknown rather than folded into a length.",
            "This is not a coupling or impedance model; a gap statistic is a spacing measurement and nothing more. A declared pair's skew is judged in time against the budget its caller resolved from skew.timing and the board stackup; an undeclared pair's only against an assumed length.",
            "Only a tolerance from a declared source can raise a blocking finding, and where a .kicad_dru rule covers an aspect KiCad DRC owns that gate instead.",
            "No routing factor in routing_factor_registry.v1 executes differential-pair intent, so these items carry no maps_to; the executable path is plan_pcb_special_routes with a special_routing_profile.v2.",
        ],
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn independent_fallback_coupling_disables_continuous_pair_gates() {
        let graph = json!({
            "objects": {"nets": [
                {"name": "CANH", "code": 1},
                {"name": "CANL", "code": 2},
            ]}
        });
        let declared = vec![json!({
            "nets": ["CANH", "CANL"], "skew_budget": {},
            "profile": {
                "schema_version": "special_routing_profile.v1",
                "profile_id": "fixture",
                "kind": "differential_pair",
                "evidence_refs": [{"note": "fixture"}],
                "coupling": "independent_fallback_allowed",
                "skew": {"timing": {"basis": "bit_rate", "bit_rate_mbps": 1.0, "internal_skew": {"ps": 0.0, "note": "fixture"}}},
                "target_spacing_mm": 0.45,
                "spacing_tolerance_mm": 0.05,
            }
        })];
        let identified = identify_differential_pairs(
            &graph,
            &declared,
            &json!({"status": "absent"}),
            None,
            None,
        )
        .expect("declared pair should identify");
        let target = &identified.pairs[0]["target"];
        assert_eq!(target["continuous_coupling_required"], false);
        assert_eq!(target["maximum_spacing_enforced"], false);
        assert_eq!(target["spacing_scope"], "independent_pair");
    }

    #[test]
    fn declared_pair_nodes_keep_a_termination_branch_out_of_the_pair_length() {
        let pad = |reference: &str, number: &str, x: f64, y: f64| json!({
            "object_id": format!("pad:{reference}{number}"), "reference": reference,
            "number": number, "position": {"x_mm": x, "y_mm": y},
            "size": {"x_mm": 0.6, "y_mm": 0.6}, "layers": ["F.Cu"]});
        let track = |net: i64, a: [f64; 2], b: [f64; 2]| json!({
            "net": net, "layer": "F.Cu", "width_mm": 0.2,
            "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}});
        // H and L run 10 mm from J to U; H alone has a 5 mm branch to the terminator R.1.
        let tracks = vec![
            track(1, [0.0, 0.0], [10.0, 0.0]),
            track(2, [0.0, 0.45], [10.0, 0.45]),
            track(1, [5.0, 0.0], [5.0, -5.0]),
        ];
        let graph = json!({"objects": {
            "nets": [{"name": "CANH", "code": 1}, {"name": "CANL", "code": 2}],
            "pads": [pad("J", "1", 0.0, 0.0), pad("J", "2", 0.0, 0.45),
                     pad("U", "1", 10.0, 0.0), pad("U", "2", 10.0, 0.45), pad("R", "1", 5.0, -5.0)],
            "tracks": tracks.clone()}});
        let declared = vec![json!({"nets": ["CANH", "CANL"], "skew_budget": {}, "profile": {
            "schema_version": "special_routing_profile.v2", "profile_id": "fixture",
            "kind": "differential_pair", "evidence_refs": [{"note": "fixture"}],
            "coupling": "continuous", "skew": {"timing": {"basis": "bit_rate", "bit_rate_mbps": 1.0, "internal_skew": {"ps": 0.0, "note": "fixture"}}},
            "target_spacing_mm": 0.45,
            "spacing_tolerance_mm": 0.05,
            "pair_nodes": [{"positive_pad_id": "J.1", "negative_pad_id": "J.2"},
                           {"positive_pad_id": "U.1", "negative_pad_id": "U.2"}],
            "pair_legs": [[0, 1]]}})];
        let identified =
            identify_differential_pairs(&graph, &declared, &json!({"status": "absent"}), None, None)
                .expect("declared pair should identify");
        let geometry = pair_geometry(&identified.pairs[0], &graph, &segments(&tracks, None), 0.1, None);
        assert_eq!(geometry["routed"]["positive_length_mm"], 10.0);
        assert_eq!(geometry["length_mismatch_mm"], 0.0);
    }

    #[test]
    fn skew_is_measured_between_the_pair_ends_through_a_pass_through_part() {
        // rec11 r3: H and L run on over the ESD part D's pads without ending there, H crosses on
        // B.Cu, and the termination taps both lanes mid-track (R.1 on H, JP.2 on L). The old node
        // path found no copper end on D, fell back to whole-net totals and let the two
        // termination branches cancel the trunk skew.
        let pad = |reference: &str, number: &str, x: f64, y: f64| json!({
            "object_id": format!("pad:{reference}{number}"), "reference": reference,
            "number": number, "position": {"x_mm": x, "y_mm": y}, "shape": "rect",
            "size": {"x_mm": 0.6, "y_mm": 0.6}, "layers": ["F.Cu"]});
        let track = |net: i64, layer: &str, a: [f64; 2], b: [f64; 2]| json!({
            "net": net, "layer": layer, "width_mm": 0.2,
            "start": {"x_mm": a[0], "y_mm": a[1]}, "end": {"x_mm": b[0], "y_mm": b[1]}});
        let tracks = vec![
            track(1, "F.Cu", [2.2, 0.0], [2.2, 6.0]),
            track(1, "B.Cu", [2.2, 6.0], [-1.0, 8.5]),
            track(1, "F.Cu", [-1.0, 8.5], [-1.0, 10.0]),
            track(1, "F.Cu", [-1.3, 9.0], [-1.0, 9.0]),
            track(2, "F.Cu", [0.3, 0.0], [0.3, 10.0]),
            track(2, "F.Cu", [0.3, 5.0], [-2.0, 5.0]),
            track(2, "F.Cu", [-2.0, 5.0], [-2.0, 4.5]),
        ];
        let via = |x: f64, y: f64| json!({"net": 1, "position": {"x_mm": x, "y_mm": y}});
        let graph = json!({"objects": {
            "nets": [{"name": "CANH", "code": 1}, {"name": "CANL", "code": 2}],
            "pads": [pad("J", "1", 2.2, 0.0), pad("J", "2", 0.3, 0.0),
                     pad("D", "1", 2.2, 4.0), pad("D", "2", 0.3, 4.0),
                     pad("U", "7", -1.0, 10.0), pad("U", "6", 0.3, 10.0),
                     pad("R", "1", -1.3, 9.0), pad("JP", "2", -2.0, 4.5)],
            "tracks": tracks.clone(), "vias": [via(2.2, 6.0), via(-1.0, 8.5)]}});
        let profile = |ends: Value| json!({"nets": ["CANH", "CANL"], "skew_budget": {}, "profile": {
            "schema_version": "special_routing_profile.v2", "profile_id": "fixture",
            "kind": "differential_pair", "evidence_refs": [{"note": "fixture"}],
            "coupling": "continuous", "skew": {"timing": {"basis": "bit_rate", "bit_rate_mbps": 1.0, "internal_skew": {"ps": 0.0, "note": "fixture"}}},
            "target_spacing_mm": 0.45,
            "spacing_tolerance_mm": 0.05,
            "pair_nodes": [{"positive_pad_id": "J.1", "negative_pad_id": "J.2"},
                           {"positive_pad_id": "D.1", "negative_pad_id": "D.2"},
                           {"positive_pad_id": "U.7", "negative_pad_id": "U.6"},
                           {"positive_pad_id": "R.1", "negative_pad_id": "JP.2"}],
            "pair_legs": [[0, 1], [1, 2], [1, 3]], "pair_ends": ends}});
        let absent = json!({"status": "absent"});
        // A branching tree must say which two nodes the skew is measured between.
        assert!(identify_differential_pairs(&graph, &[profile(Value::Null)], &absent, None, None).is_err());
        let identified = identify_differential_pairs(&graph, &[profile(json!([0, 2]))], &absent, None, None)
            .expect("declared pair should identify");
        let geometry = pair_geometry(&identified.pairs[0], &graph, &segments(&tracks, None), 0.1, None);
        let hop = (3.2f64.powi(2) + 2.5f64.powi(2)).sqrt();
        let positive = geometry["routed"]["positive_length_mm"].as_f64().unwrap();
        assert!((positive - (6.0 + hop + 1.5)).abs() < 1e-5, "H trunk {positive}");
        assert_eq!(geometry["routed"]["negative_length_mm"], 10.0);
        assert!((geometry["length_mismatch_mm"].as_f64().unwrap() - (hop + 7.5 - 10.0)).abs() < 1e-5);
    }
}
