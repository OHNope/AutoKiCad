//! Net-name heuristics for identifying differential-pair and power-rail names.

use super::*;

/// Name-convention differential-pair identification used for the parallel-run
/// exemption.  Mirrors `pcb_diff_pair.match_dp_suffix` / `suffix_base_name` /
/// `_is_power_like` for the default (no declared/netclass/DRU) path.
pub fn identify_name_convention_pairs(graph: &Value) -> Vec<(i64, i64)> {
    let codes: HashMap<String, i64> = graph
        .get("objects")
        .and_then(|o| o.get("nets"))
        .and_then(|n| n.as_array())
        .map(|nets| {
            nets.iter()
                .filter_map(|n| {
                    n.get("name").and_then(|v| v.as_str()).map(|name| {
                        (
                            name.to_string(),
                            n.get("code").and_then(|c| c.as_i64()).unwrap_or(0),
                        )
                    })
                })
                .collect()
        })
        .unwrap_or_default();
    let zone_nets: HashSet<i64> = graph
        .get("objects")
        .and_then(|o| o.get("zones"))
        .and_then(|z| z.as_array())
        .map(|zones| {
            zones
                .iter()
                .filter_map(|z| z.get("net").and_then(|v| v.as_i64()))
                .filter(|n| *n > 0)
                .collect()
        })
        .unwrap_or_default();
    let mut found: Vec<(String, String)> = Vec::new();
    for name in codes.keys() {
        let polarity = match_dp_suffix(name);
        if polarity == 0 {
            continue;
        }
        let complement = dp_complement(name);
        if complement.is_empty() || complement == *name || !codes.contains_key(&complement) {
            continue;
        }
        let (positive, negative) = if polarity > 0 {
            (name.clone(), complement)
        } else {
            (complement, name.clone())
        };
        let pair = (positive, negative);
        if !found.contains(&pair) {
            found.push(pair);
        }
    }
    found.sort();
    let mut out: Vec<(i64, i64)> = Vec::new();
    for (positive, negative) in found {
        if is_power_like(&positive) || is_power_like(&negative) {
            continue;
        }
        let pn = codes[&positive];
        let nn = codes[&negative];
        if zone_nets.contains(&pn) || zone_nets.contains(&nn) {
            continue;
        }
        let key = if pn <= nn { (pn, nn) } else { (nn, pn) };
        out.push(key);
    }
    out
}

/// `match_dp_suffix` polarity (+1/-1/0), mirroring `BOARD::MatchDpSuffix`.
pub fn match_dp_suffix(net_name: &str) -> i64 {
    let chars: Vec<char> = net_name.chars().collect();
    let mut polarity = 0i64;
    let mut skipped = 0usize;
    for character in chars.iter().rev() {
        if character.is_ascii_digit() && skipped < 2 {
            skipped += 1;
            continue;
        }
        match character {
            '+' => polarity = 1,
            '-' => polarity = -1,
            'P' => polarity = 1,
            'N' => polarity = -1,
            _ => {}
        }
        break;
    }
    polarity
}

/// The complement net name `match_dp_suffix` would look for.
fn dp_complement(net_name: &str) -> String {
    let chars: Vec<char> = net_name.chars().collect();
    let mut complement_char = '\0';
    let mut polarity = 0i64;
    let mut skipped = 0usize;
    for character in chars.iter().rev() {
        if character.is_ascii_digit() && skipped < 2 {
            skipped += 1;
            continue;
        }
        match character {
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

pub(crate) fn suffix_base_name(net_name: &str) -> &str {
    if match_dp_suffix(net_name) == 0 {
        return net_name;
    }
    let chars: Vec<char> = net_name.chars().collect();
    let mut skipped = 0usize;
    for character in chars.iter().rev() {
        if character.is_ascii_digit() && skipped < 2 {
            skipped += 1;
            continue;
        }
        break;
    }
    &net_name[..net_name.len() - skipped - 1]
}

#[cfg(test)]
mod tests {
    use super::suffix_base_name;

    #[test]
    fn suffix_base_strips_polarity_and_two_digit_suffix() {
        assert_eq!(suffix_base_name("USB_P"), "USB_");
        assert_eq!(suffix_base_name("USB_N12"), "USB_");
        assert_eq!(suffix_base_name("CLK+12"), "CLK");
        assert_eq!(suffix_base_name("VIN_RAIL"), "VIN_RAIL");
    }
}

fn is_plane_net_name(name: &str) -> bool {
    let normalized = name
        .to_uppercase()
        .replace('/', "_")
        .trim_matches('_')
        .to_string();
    matches!(
        normalized.as_str(),
        "GND" | "AGND" | "DGND" | "PGND" | "VSS"
    )
}

fn auto_net_name_is_plane_or_power(name: &str) -> bool {
    let normalized = name
        .to_uppercase()
        .replace('/', "_")
        .trim_matches('_')
        .to_string();
    let compact = normalized.replace('.', "");
    is_plane_net_name(&normalized)
        || normalized.starts_with("VCC")
        || normalized.starts_with("VDD")
        || normalized.starts_with("VBUS")
        || normalized.starts_with("+")
        || matches!(compact.as_str(), "3V3" | "33V" | "5V" | "18V")
}

/// `_is_power_like`: whether a suffix-matched net is really a supply rail.
pub fn is_power_like(net_name: &str) -> bool {
    let base = suffix_base_name(net_name);
    let normalized = base
        .to_uppercase()
        .replace('/', "_")
        .trim_matches('_')
        .to_string();
    let last = normalized.split('_').next_back().unwrap_or("").to_string();
    const POWER_BASE_NAMES: [&str; 21] = [
        "VIN", "VOUT", "VBAT", "VBATT", "VREF", "VSUP", "VMOT", "VSYS", "VDDA", "VSSA", "VEE",
        "VPP", "VCORE", "VANA", "VPWR", "PWR", "BAT", "BATT", "VCC", "VDD", "GND",
    ];
    if is_plane_net_name(base)
        || auto_net_name_is_plane_or_power(base)
        || auto_net_name_is_plane_or_power(net_name)
    {
        return true;
    }
    POWER_BASE_NAMES.contains(&last.as_str()) || rail_pattern(&last)
}

fn rail_pattern(normalized: &str) -> bool {
    // `^[+-]?\d+V\d*$`
    let rest = normalized.strip_prefix(['+', '-']).unwrap_or(normalized);
    let Some((num, rest2)) = rest.split_once('V') else {
        return false;
    };
    !num.is_empty()
        && num.chars().all(|c| c.is_ascii_digit())
        && rest2.chars().all(|c| c.is_ascii_digit())
}
