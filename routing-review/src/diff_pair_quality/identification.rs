//! Differential-pair discovery and rule-backed target assembly.

use super::*;

fn rule_matches(rule: &Value, positive: &str, negative: &str, netclass: Option<&str>) -> bool {
    let net_names: Vec<String> = rule["net_names"]
        .as_array()
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    if net_names.iter().any(|n| n == positive) || net_names.iter().any(|n| n == negative) {
        return true;
    }
    if let Some(nc) = netclass {
        let net_classes: Vec<String> = rule["net_classes"]
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(String::from))
                    .collect()
            })
            .unwrap_or_default();
        if net_classes.iter().any(|n| n == nc) {
            return true;
        }
    }
    let base = suffix_base_name(positive);
    rule["diff_pair_bases"]
        .as_array()
        .map(|a| {
            a.iter().any(|pattern| {
                let pattern = pattern.as_str().unwrap_or("");
                base == pattern || base.ends_with(pattern.trim_start_matches('/'))
            })
        })
        .unwrap_or(false)
}

fn rule_bounds(
    rules: &[Value],
    positive: &str,
    negative: &str,
    netclass: Option<&str>,
) -> Map<String, Value> {
    let mut bounds: Map<String, Value> = Map::new();
    bounds.insert("skew_limit_mm".to_string(), Value::Null);
    bounds.insert("target_gap_mm".to_string(), Value::Null);
    bounds.insert("target_pitch_mm".to_string(), Value::Null);
    bounds.insert("gap_tolerance_mm".to_string(), Value::Null);
    bounds.insert("max_uncoupled_span_mm".to_string(), Value::Null);
    for rule in rules {
        if !rule_matches(rule, positive, negative, netclass) {
            continue;
        }
        if let Some(gap) = rule["constraints"].get("gap") {
            let opt = gap
                .get("opt")
                .and_then(|v| v.as_f64())
                .or_else(|| gap.get("min").and_then(|v| v.as_f64()));
            if let Some(opt) = opt {
                bounds.insert("target_gap_mm".to_string(), json!(opt));
                if let Some(max) = gap.get("max").and_then(|v| v.as_f64()) {
                    bounds.insert("gap_tolerance_mm".to_string(), json!((max - opt).abs()));
                }
            }
        }
        if let Some(skew) = rule["constraints"].get("skew") {
            if let Some(max) = skew.get("max").and_then(|v| v.as_f64()) {
                bounds.insert("skew_limit_mm".to_string(), json!(max));
            }
        }
        if let Some(uncoupled) = rule["constraints"].get("uncoupled") {
            if let Some(max) = uncoupled.get("max").and_then(|v| v.as_f64()) {
                bounds.insert("max_uncoupled_span_mm".to_string(), json!(max));
            }
        }
    }
    bounds
}

fn dp_complement(net_name: &str) -> String {
    let chars: Vec<char> = net_name.chars().collect();
    let mut complement_char = '\0';
    let mut polarity = 0i64;
    let mut skipped = 0usize;
    for c in chars.iter().rev() {
        if c.is_ascii_digit() && skipped < 2 {
            skipped += 1;
            continue;
        }
        match c {
            '+' => {
                polarity = 1;
                complement_char = '-';
            }
            '-' => {
                polarity = -1;
                complement_char = '+';
            }
            'P' => {
                polarity = 1;
                complement_char = 'N';
            }
            'N' => {
                polarity = -1;
                complement_char = 'P';
            }
            _ => {}
        }
        break;
    }
    if polarity == 0 {
        return String::new();
    }
    let head = &net_name[..net_name.len() - skipped - 1];
    let tail = &net_name[net_name.len() - skipped..];
    format!("{}{}{}", head, complement_char, tail)
}

fn suffix_pairs(codes: &HashMap<String, i64>, claimed: &HashSet<String>) -> Vec<(String, String)> {
    let mut found: HashSet<(String, String)> = HashSet::new();
    for name in codes.keys() {
        let polarity = match_dp_suffix(name);
        if polarity == 0 {
            continue;
        }
        let complement = dp_complement(name);
        if complement.is_empty() || complement == *name || !codes.contains_key(&complement) {
            continue;
        }
        let pair = if polarity > 0 {
            (name.clone(), complement)
        } else {
            (complement, name.clone())
        };
        found.insert(pair);
    }
    let mut out: Vec<(String, String)> = found.into_iter().collect();
    out.sort();
    out.retain(|(p, n)| !claimed.contains(p) && !claimed.contains(n));
    out
}

fn exclusion_reason(
    positive: &str,
    negative: &str,
    codes: &HashMap<String, i64>,
    zone_nets: &HashSet<i64>,
) -> Option<Value> {
    if is_power_like(positive) || is_power_like(negative) {
        return Some(json!({
            "net_names": [positive, negative],
            "nets": [codes.get(positive).copied().unwrap_or(0), codes.get(negative).copied().unwrap_or(0)],
            "reason": "power_or_plane_net_name",
            "detail": "KiCad's suffix rule matches supply rails such as VIN+/VIN-; a power net is excluded from name-convention identification.",
        }));
    }
    let pn = codes.get(positive).copied().unwrap_or(0);
    let nn = codes.get(negative).copied().unwrap_or(0);
    if zone_nets.contains(&pn) || zone_nets.contains(&nn) {
        return Some(json!({
            "net_names": [positive, negative],
            "nets": [pn, nn],
            "reason": "net_filled_as_zone",
            "detail": "A net implemented as a copper pour is a plane, not one half of a routed differential pair.",
        }));
    }
    None
}

fn netclass_of(net_name: &str, netclasses: &Value) -> Option<String> {
    let assigned = netclasses
        .get("assignments")
        .and_then(|a| a.get(net_name))
        .and_then(|v| v.as_str());
    if let Some(name) = assigned {
        if !name.is_empty() {
            return Some(name.to_string());
        }
    }
    let patterns = netclasses
        .get("patterns")
        .and_then(|p| p.as_array())
        .cloned()
        .unwrap_or_default();
    for pattern in &patterns {
        let pat = pattern
            .get("pattern")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let name = pattern
            .get("netclass")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        if fnmatch(pat, net_name) {
            return Some(name.to_string());
        }
    }
    let classes = netclasses.get("classes").and_then(|c| c.as_object());
    if let Some(classes) = classes {
        if classes.contains_key("Default") {
            return Some("Default".to_string());
        }
    }
    None
}

fn fnmatch(pattern: &str, name: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let n: Vec<char> = name.chars().collect();
    let mut dp = vec![false; n.len() + 1];
    dp[0] = true;
    for &pc in p.iter() {
        let mut next = vec![false; n.len() + 1];
        if pc == '*' {
            next[0] = dp[0];
            for j in 1..=n.len() {
                next[j] = dp[j] || next[j - 1];
            }
        } else {
            for j in 1..=n.len() {
                if (pc == '?' || pc == n[j - 1]) && dp[j - 1] {
                    next[j] = true;
                }
            }
        }
        dp = next;
    }
    dp[n.len()]
}

// --- DiffPair records -------------------------------------------------------

fn rule_coverage(
    rules: &[Value],
    positive: &str,
    negative: &str,
    netclass: Option<&str>,
    path: Option<&str>,
    status: &str,
) -> Value {
    let matched: Vec<&Value> = rules
        .iter()
        .filter(|r| rule_matches(r, positive, negative, netclass))
        .collect();
    let mut covered: Vec<String> = Vec::new();
    let mut rule_names: Vec<String> = Vec::new();
    for rule in &matched {
        for aspect in rule["constraints"]
            .as_object()
            .map(|o| o.keys().cloned().collect::<Vec<_>>())
            .unwrap_or_default()
        {
            if !covered.contains(&aspect) {
                covered.push(aspect);
            }
        }
        rule_names.push(rule["rule"].as_str().unwrap_or("").to_string());
    }
    covered.sort();
    let names_explicitly = matched.iter().any(|rule| {
        rule["net_names"]
            .as_array()
            .map(|a| {
                a.iter()
                    .any(|v| v.as_str() == Some(positive) || v.as_str() == Some(negative))
            })
            .unwrap_or(false)
    });
    json!({
        "source": path.map(Value::from).unwrap_or(Value::Null),
        "status": status,
        "covered_aspects": covered,
        "rules": rule_names,
        "names_nets_explicitly": names_explicitly,
        "unattributed_rule_count": 0,
        "kicad_drc_owns_gate": !covered.is_empty(),
    })
}

// --- identification ---------------------------------------------------------

pub(super) struct Identified {
    pub(super) pairs: Vec<Value>,
    pub(super) exclusions: Vec<Value>,
    pub(super) unmatched: Vec<String>,
    pub(super) near_misses: Vec<Value>,
}

/// Polarity suffix conventions KiCad's `MatchDpSuffix` does **not** recognise, as
/// `(positive, negative, convention_label)`.  Compared case-insensitively, which is
/// the other half of the miss: `usb_P`/`usb_N` is a real KiCad pair only because the
/// letters are upper case.
const NEAR_MISS_SUFFIXES: [(&str, &str, &str); 4] = [
    ("_p", "_m", "_p/_m"),
    ("_p", "_n", "_p/_n"),
    ("_pos", "_neg", "_pos/_neg"),
    ("_plus", "_minus", "_plus/_minus"),
];

/// Net pairs that *look* like a differential pair to a human but match no tier.
///
/// Running the tool and measuring nothing are indistinguishable in the output
/// otherwise: a board whose pairs are named `/usb_m` + `/usb_p` reports
/// `pair_count: 0` with no error, because `MatchDpSuffix` is case-sensitive `+ -`
/// / `P N` and nothing else.  Naming the candidates turns that silence into an
/// actionable "pass declared_pairs".  Nets already claimed by a tier, and nets
/// KiCad's own suffix rule matches, are never near misses.
fn near_miss_suffix_pairs(codes: &HashMap<String, i64>, claimed: &HashSet<String>) -> Vec<Value> {
    let mut lowered: HashMap<String, &String> = HashMap::new();
    for name in codes.keys() {
        lowered.insert(name.to_lowercase(), name);
    }
    let mut found: HashSet<(String, String, &str)> = HashSet::new();
    for name in codes.keys() {
        if claimed.contains(name) || match_dp_suffix(name) != 0 || is_power_like(name) {
            continue;
        }
        let lower = name.to_lowercase();
        for (positive_suffix, negative_suffix, convention) in NEAR_MISS_SUFFIXES {
            if !lower.ends_with(negative_suffix) {
                continue;
            }
            let head = &lower[..lower.len() - negative_suffix.len()];
            if head.is_empty() {
                continue;
            }
            let Some(counterpart) = lowered.get(&format!("{head}{positive_suffix}")) else {
                continue;
            };
            if claimed.contains(*counterpart)
                || match_dp_suffix(counterpart) != 0
                || is_power_like(counterpart)
            {
                continue;
            }
            found.insert(((*counterpart).clone(), name.clone(), convention));
        }
    }
    let mut out: Vec<(String, String, &str)> = found.into_iter().collect();
    out.sort();
    out.into_iter()
        .map(|(positive, negative, convention)| {
            json!({
                "net_names": [positive.clone(), negative.clone()],
                "nets": [codes.get(&positive).copied().unwrap_or(0),
                         codes.get(&negative).copied().unwrap_or(0)],
                "suffix_convention": convention,
                "reason": "suffix_not_matched_by_kicad",
                "detail": "KiCad's MatchDpSuffix matches only case-sensitive +/- and P/N, so this pair is identified by no tier and nothing about it was measured. Pass it in declared_pairs to measure it.",
            })
        })
        .collect()
}

fn validate_declared_pair(entry: &Value) -> Result<((String, String), Value), String> {
    let nets = entry.get("nets").and_then(|n| n.as_array());
    let nets = nets.ok_or_else(|| {
        "a declared differential pair requires nets with exactly two net names".to_string()
    })?;
    if nets.len() != 2 {
        return Err(
            "a declared differential pair requires nets with exactly two net names".to_string(),
        );
    }
    let names: Vec<&str> = nets.iter().filter_map(|n| n.as_str()).collect();
    if names.len() != 2 || names[0].is_empty() || names[1].is_empty() {
        return Err(
            "a declared differential pair requires nets with exactly two net names".to_string(),
        );
    }
    let profile = entry.get("profile").cloned().ok_or_else(|| {
        "a declared differential pair requires a special_routing_profile.v1 or v2".to_string()
    })?;
    let profile_schema = profile
        .get("schema_version")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if !matches!(
        profile_schema,
        "special_routing_profile.v1" | "special_routing_profile.v2"
    ) {
        return Err("declared pair profile must use special_routing_profile.v1 or special_routing_profile.v2".to_string());
    }
    if profile.get("kind").and_then(|v| v.as_str()) != Some("differential_pair") {
        return Err("declared pair profile must use kind differential_pair".to_string());
    }
    if profile
        .get("evidence_refs")
        .and_then(|e| e.as_array())
        .map(|a| a.is_empty())
        .unwrap_or(true)
    {
        return Err("declared pair profile requires non-empty evidence_refs".to_string());
    }
    if !matches!(
        profile.get("coupling").and_then(|v| v.as_str()),
        Some("continuous" | "independent_fallback_allowed")
    ) {
        return Err(
            "declared pair profile requires coupling: continuous or independent_fallback_allowed"
                .to_string(),
        );
    }
    if profile.get("max_skew_mm").is_some() {
        return Err("declared pair profile max_skew_mm was removed: declare skew.timing".to_string());
    }
    if profile.pointer("/skew/timing/basis").and_then(|v| v.as_str()).is_none() {
        return Err("declared pair profile requires skew.timing".to_string());
    }
    // The caller resolves skew.timing against the board's stackup (pcb_timing_budget).
    if !entry.get("skew_budget").is_some_and(|b| b.is_object()) {
        return Err("a declared differential pair requires its resolved skew_budget".to_string());
    }
    // Skew is measured between the pair's two ends; a branching leg tree must name them.
    if let Some(legs) = profile.get("pair_legs").and_then(|v| v.as_array()) {
        let legs: Vec<(usize, usize)> = legs
            .iter()
            .filter_map(|leg| Some((leg.get(0)?.as_u64()? as usize, leg.get(1)?.as_u64()? as usize)))
            .collect();
        let nodes = profile.get("pair_nodes").and_then(|v| v.as_array()).map_or(0, |n| n.len());
        // N nodes joined by N-1 legs, every leg on two distinct nodes, all reached from node 0:
        // one tree.
        let tree = legs.len() + 1 == nodes
            && legs.iter().all(|(a, b)| a != b && *a < nodes && *b < nodes)
            && (1..nodes).all(|node| super::geometry::trunk_legs(&legs, nodes, Some((0, node))).is_some());
        if !tree {
            return Err("declared pair profile pair_legs must join the pair_nodes into one tree".to_string());
        }
        let ends = match profile.get("pair_ends") {
            None | Some(Value::Null) => None,
            Some(ends) => match ends.as_array().map(|e| e.iter().filter_map(|v| v.as_u64()).collect::<Vec<_>>()) {
                Some(e) if e.len() == 2 && e[0] != e[1] && (e[0] as usize) < nodes && (e[1] as usize) < nodes => {
                    Some((e[0] as usize, e[1] as usize))
                }
                _ => return Err("declared pair profile pair_ends must be two distinct pair_nodes indices".to_string()),
            },
        };
        if super::geometry::trunk_legs(&legs, nodes, ends).is_none() {
            return Err("declared pair profile with a branching pair_legs tree requires pair_ends".to_string());
        }
    }
    if profile
        .get("target_spacing_mm")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0)
        <= 0.0
        || profile
            .get("spacing_tolerance_mm")
            .and_then(|v| v.as_f64())
            .unwrap_or(-1.0)
            < 0.0
    {
        return Err(
            "declared pair profile requires target_spacing_mm and spacing_tolerance_mm".to_string(),
        );
    }
    Ok(((names[0].to_string(), names[1].to_string()), profile))
}

fn polarity_order(first: &str, second: &str) -> (String, String, String) {
    let first_polarity = match_dp_suffix(first);
    let second_polarity = match_dp_suffix(second);
    if first_polarity > 0 && second_polarity < 0 {
        return (
            first.to_string(),
            second.to_string(),
            "name_convention".to_string(),
        );
    }
    if second_polarity > 0 && first_polarity < 0 {
        return (
            second.to_string(),
            first.to_string(),
            "name_convention".to_string(),
        );
    }
    let (a, b) = if first <= second {
        (first, second)
    } else {
        (second, first)
    };
    (a.to_string(), b.to_string(), "declared_order".to_string())
}

pub(super) fn identify_differential_pairs(
    graph: &Value,
    declared_pairs: &[Value],
    netclasses: &Value,
    dru_text: Option<&str>,
    dru_path: Option<&str>,
) -> Result<Identified, String> {
    let mut codes: HashMap<String, i64> = HashMap::new();
    if let Some(nets) = graph
        .get("objects")
        .and_then(|o| o.get("nets"))
        .and_then(|n| n.as_array())
    {
        for net in nets {
            if let Some(name) = net.get("name").and_then(|v| v.as_str()) {
                codes.insert(
                    name.to_string(),
                    net.get("code").and_then(|v| v.as_i64()).unwrap_or(0),
                );
            }
        }
    }
    let zone_nets: HashSet<i64> = graph
        .get("objects")
        .and_then(|o| o.get("zones"))
        .and_then(|z| z.as_array())
        .map(|z| {
            z.iter()
                .filter_map(|x| x.get("net").and_then(|v| v.as_i64()))
                .filter(|n| *n > 0)
                .collect()
        })
        .unwrap_or_default();
    let rules_value = dru_text.map(design_rules).unwrap_or_else(|| {
        json!({
            "status": "absent", "path": null, "rules": [], "unattributed": []
        })
    });
    let rules: Vec<Value> = rules_value
        .get("rules")
        .and_then(|r| r.as_array())
        .cloned()
        .unwrap_or_default();

    let mut pairs: Vec<Value> = Vec::new();
    let mut exclusions: Vec<Value> = Vec::new();
    let mut claimed: HashSet<String> = HashSet::new();
    let netclasses_path = netclasses.get("path").cloned().unwrap_or(Value::Null);
    let dru_path_value = dru_path.map(Value::from).unwrap_or(Value::Null);
    let dru_status = dru_text.map(|_| "read").unwrap_or("absent").to_string();

    // Tier 1a: caller-supplied special routing profiles.
    for entry in declared_pairs {
        let ((first, second), profile) = validate_declared_pair(entry)?;
        let profile_schema = profile
            .get("schema_version")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let missing: Vec<String> = [first.clone(), second.clone()]
            .into_iter()
            .filter(|n| !codes.contains_key(n))
            .collect();
        if !missing.is_empty() {
            return Err(format!(
                "declared differential pair names net(s) absent from the board: {}",
                missing.join(", ")
            ));
        }
        let (positive, negative, polarity_source) = polarity_order(&first, &second);
        claimed.insert(positive.clone());
        claimed.insert(negative.clone());
        let coverage = rule_coverage(
            &rules,
            &positive,
            &negative,
            netclass_of(&positive, netclasses).as_deref(),
            dru_path,
            &dru_status,
        );
        let regional_spacing = profile
            .get("coupled_regions")
            .and_then(|value| value.as_array())
            .map(|regions| !regions.is_empty())
            .unwrap_or(false)
            || profile
                .get("escape_regions")
                .and_then(|value| value.as_array())
                .map(|regions| !regions.is_empty())
                .unwrap_or(false);
        let topology_spacing = profile.get("topology").is_some();
        let continuous_coupling_required = profile["coupling"] == "continuous";
        pairs.push(json!({
            "pair_id": format!("diff_pair:{}/{}", positive, negative),
            "base_name": suffix_base_name(&positive),
            "identification": {
                "tier": "declared",
                "evidence": {
                    "source": profile_schema,
                    "profile_id": profile.get("profile_id").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    "evidence_refs": profile.get("evidence_refs").cloned().unwrap_or_else(|| json!([])),
                    "polarity_source": polarity_source,
                },
            },
            "nets": {
                "positive": {"net": codes[&positive], "net_name": positive},
                "negative": {"net": codes[&negative], "net_name": negative},
            },
            "target": {
                "source": "special_routing_profile", "authoritative": true,
                "skew_limit_mm": Value::Null,
                "skew_budget": entry["skew_budget"],
                // A routing profile's target_spacing_mm is the centre-to-centre
                // pitch; the copper gap is that less the trace width, known here
                // only when the profile declares it (else from the routed width).
                "target_pitch_mm": profile["target_spacing_mm"],
                "target_gap_mm": match (profile["target_spacing_mm"].as_f64(),
                                        profile["trace_width_mm"].as_f64()) {
                    (Some(pitch), Some(width)) => json!(pitch - width),
                    _ => Value::Null,
                },
                "gap_tolerance_mm": profile["spacing_tolerance_mm"],
                "max_uncoupled_span_mm": Value::Null,
                "coupled_regions": profile.get("coupled_regions").cloned().unwrap_or_else(|| json!([])),
                "escape_regions": profile.get("escape_regions").cloned().unwrap_or_else(|| json!([])),
                "pair_nodes": profile.get("pair_nodes").cloned().unwrap_or_else(|| json!([])),
                "pair_legs": profile.get("pair_legs").cloned().unwrap_or_else(|| json!([])),
                "pair_ends": profile.get("pair_ends").cloned().unwrap_or(Value::Null),
                "maximum_spacing_enforced": continuous_coupling_required && (!topology_spacing || regional_spacing),
                "continuous_coupling_required": continuous_coupling_required,
                "spacing_scope": if !continuous_coupling_required { "independent_pair" } else if regional_spacing { "declared_coupled_regions" } else if topology_spacing { "topology_minimum_only" } else { "continuous_pair" },
            },
            "kicad_rule_coverage": coverage,
        }));
    }

    // Tier 1b/2/3 over suffix-resolved pairs.
    let suffix_pairs = suffix_pairs(&codes, &claimed);
    for (positive, negative) in &suffix_pairs {
        if claimed.contains(positive) || claimed.contains(negative) {
            continue;
        }
        let netclass = netclass_of(positive, netclasses);
        let coverage = rule_coverage(
            &rules,
            positive,
            negative,
            netclass.as_deref(),
            dru_path,
            &dru_status,
        );
        if !coverage["covered_aspects"]
            .as_array()
            .map(|a| a.is_empty())
            .unwrap_or(true)
        {
            // Tier 1b: a .kicad_dru rule that names both nets.
            if coverage["names_nets_explicitly"].as_bool().unwrap_or(false)
                || exclusion_reason(positive, negative, &codes, &zone_nets).is_none()
            {
                let bounds = rule_bounds(&rules, positive, negative, netclass.as_deref());
                claimed.insert(positive.clone());
                claimed.insert(negative.clone());
                let mut dru_target = Map::new();
                dru_target.insert("source".to_string(), json!("kicad_dru"));
                dru_target.insert("authoritative".to_string(), json!(true));
                for (k, v) in &bounds {
                    dru_target.insert(k.clone(), v.clone());
                }
                pairs.push(pair_record(
                    &codes,
                    positive,
                    negative,
                    "declared",
                    json!({"source": "kicad_dru", "rules": coverage["rules"],
                           "path": dru_path_value, "polarity_source": "name_convention"}),
                    Value::Object(dru_target),
                    coverage,
                ));
            }
            continue;
        }
        let positive_class = netclass.as_deref();
        let negative_class = netclass_of(negative, netclasses);
        if let (Some(pc), Some(nc)) = (positive_class, negative_class.as_deref()) {
            if pc == nc {
                let definition = netclasses
                    .get("classes")
                    .and_then(|c| c.get(pc))
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                if definition.get("diff_pair_gap").is_some()
                    || definition.get("diff_pair_width").is_some()
                {
                    if exclusion_reason(positive, negative, &codes, &zone_nets).is_none() {
                        let gap = definition
                            .get("diff_pair_gap")
                            .cloned()
                            .unwrap_or(Value::Null);
                        claimed.insert(positive.clone());
                        claimed.insert(negative.clone());
                        pairs.push(pair_record(
                            &codes, positive, negative, "netclass",
                            json!({"source": "kicad_pro_netclass", "netclass": pc,
                                   "path": netclasses_path, "diff_pair_width_mm": definition.get("diff_pair_width").cloned().unwrap_or(Value::Null),
                                   "diff_pair_gap_mm": gap, "polarity_source": "name_convention"}),
                            json!({"source": "kicad_pro_netclass", "authoritative": false,
                                   "skew_limit_mm": Value::Null,
                                   "target_gap_mm": gap,
                                   "target_pitch_mm": match (
                                       gap.as_f64(),
                                       definition.get("diff_pair_width").and_then(|w| w.as_f64()),
                                   ) {
                                       (Some(gap), Some(width)) => json!(gap + width),
                                       _ => Value::Null,
                                   },
                                   "gap_tolerance_mm": Value::Null, "max_uncoupled_span_mm": Value::Null}),
                            coverage,
                        ));
                    }
                    continue;
                }
            }
        }
        // Tier 3: naming convention only.
        if let Some(exclusion) = exclusion_reason(positive, negative, &codes, &zone_nets) {
            exclusions.push(exclusion);
            continue;
        }
        claimed.insert(positive.clone());
        claimed.insert(negative.clone());
        pairs.push(pair_record(
            &codes,
            positive,
            negative,
            "name_convention",
            json!({"source": "kicad_net_name_suffix", "rule": "BOARD::MatchDpSuffix",
                   "case_sensitive": true, "polarity_source": "name_convention"}),
            json!({"source": "assumed", "authoritative": false, "skew_limit_mm": Value::Null,
                   "target_gap_mm": Value::Null, "target_pitch_mm": Value::Null,
                   "gap_tolerance_mm": Value::Null,
                   "max_uncoupled_span_mm": Value::Null}),
            coverage,
        ));
    }

    let mut unmatched: Vec<String> = codes
        .keys()
        .filter(|name| {
            !claimed.contains(*name)
                && match_dp_suffix(name) != 0
                && !codes.contains_key(&dp_complement(name))
        })
        .cloned()
        .collect();
    unmatched.sort();
    pairs.sort_by(|a, b| {
        a["nets"]["positive"]["net_name"]
            .as_str()
            .unwrap_or("")
            .cmp(b["nets"]["positive"]["net_name"].as_str().unwrap_or(""))
    });
    let net_names_key = |v: &Value| -> Vec<String> {
        v.get("net_names")
            .and_then(|n| n.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str().map(String::from))
                    .collect()
            })
            .unwrap_or_default()
    };
    exclusions.sort_by_key(|a| net_names_key(a));
    let near_misses = near_miss_suffix_pairs(&codes, &claimed);
    Ok(Identified {
        pairs,
        exclusions,
        unmatched,
        near_misses,
    })
}

fn pair_record(
    codes: &HashMap<String, i64>,
    positive: &str,
    negative: &str,
    tier: &str,
    evidence: Value,
    target: Value,
    kicad_rules: Value,
) -> Value {
    json!({
        "pair_id": format!("diff_pair:{}/{}", positive, negative),
        "base_name": suffix_base_name(positive),
        "identification": {"tier": tier, "evidence": evidence},
        "nets": {
            "positive": {"net": codes.get(positive).copied().unwrap_or(0), "net_name": positive},
            "negative": {"net": codes.get(negative).copied().unwrap_or(0), "net_name": negative},
        },
        "target": target,
        "kicad_rule_coverage": kicad_rules,
    })
}
