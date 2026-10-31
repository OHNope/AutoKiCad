//! Parsing of the raw `.kicad_dru` S-expression and differential-pair constraints.

use serde_json::{json, Map, Value};
use std::collections::HashMap;

const DRU_CONSTRAINTS: [(&str, &str); 4] = [
    ("diff_pair_gap", "gap"),
    ("diff_pair_uncoupled", "uncoupled"),
    ("skew", "skew"),
    ("length", "length"),
];

// --- minimal S-expression parser for `.kicad_dru` ---------------------------

#[derive(Clone, Debug)]
enum Sexp {
    Atom(String),
    List(Vec<Sexp>),
}

fn parse_sexp(text: &str) -> Result<Vec<Sexp>, String> {
    let chars: Vec<char> = text.chars().collect();
    let mut pos = 0usize;
    let mut stack: Vec<Vec<Sexp>> = vec![Vec::new()];

    while pos < chars.len() {
        let c = chars[pos];
        if c.is_whitespace() {
            pos += 1;
            continue;
        }
        match c {
            '(' => {
                stack.push(Vec::new());
                pos += 1;
            }
            ')' => {
                if stack.len() <= 1 {
                    return Err("unbalanced ')' in S-expression".to_string());
                }
                let done = stack.pop().unwrap();
                stack.last_mut().unwrap().push(Sexp::List(done));
                pos += 1;
            }
            '"' => {
                pos += 1;
                let mut s = String::new();
                while pos < chars.len() && chars[pos] != '"' {
                    s.push(chars[pos]);
                    pos += 1;
                }
                if pos >= chars.len() {
                    return Err("unterminated string in S-expression".to_string());
                }
                pos += 1; // closing quote
                stack.last_mut().unwrap().push(Sexp::Atom(s));
            }
            ';' => {
                // comment to end of line
                while pos < chars.len() && chars[pos] != '\n' {
                    pos += 1;
                }
            }
            _ => {
                let mut s = String::new();
                while pos < chars.len()
                    && !chars[pos].is_whitespace()
                    && chars[pos] != '('
                    && chars[pos] != ')'
                    && chars[pos] != '"'
                {
                    s.push(chars[pos]);
                    pos += 1;
                }
                stack.last_mut().unwrap().push(Sexp::Atom(s));
            }
        }
    }
    if stack.len() != 1 {
        return Err("unbalanced '(' in S-expression".to_string());
    }
    Ok(stack.pop().unwrap())
}

fn sexp_atom(node: &Sexp) -> Option<&str> {
    match node {
        Sexp::Atom(s) => Some(s),
        Sexp::List(_) => None,
    }
}

fn sexp_children(node: &Sexp) -> Option<&Vec<Sexp>> {
    match node {
        Sexp::List(items) => Some(items),
        Sexp::Atom(_) => None,
    }
}

fn sexp_child<'a>(node: &'a Sexp, tag: &str) -> Option<&'a Sexp> {
    sexp_children(node)?.iter().find(|child| {
        sexp_children(child)
            .and_then(|items| items.first())
            .and_then(|first| sexp_atom(first))
            == Some(tag)
    })
}

/// A `.kicad_dru` length in millimetres, parsed the way KiCad does.
///
/// KiCad requires an explicit unit on rule values: `0.2mm`, `8mil` and `0.008in`
/// are honoured, while a bare `0.2` is silently dropped by KiCad's DRC (verified
/// against kicad-cli 10.0.5).  Reading a bare number as millimetres made this
/// reviewer enforce rules KiCad ignores and skip every rule KiCad applies.
fn dru_length_mm(node: &Sexp) -> Option<f64> {
    let atom = sexp_atom(node)?.trim();
    let split = atom
        .find(|c: char| c.is_ascii_alphabetic())
        .unwrap_or(atom.len());
    let (number, unit) = atom.split_at(split);
    let value: f64 = number.trim().parse().ok()?;
    let scale = match unit.trim().to_ascii_lowercase().as_str() {
        "mm" => 1.0,
        "um" => 0.001,
        "mil" | "mils" | "th" => 0.0254,
        "in" => 25.4,
        _ => return None,
    };
    Some(value * scale)
}

// Extract the `diff_pair_*`/`skew`/`length` constraints from one `(constraint ...)`.
fn parse_dru_constraint(node: &Sexp) -> Option<(String, HashMap<String, f64>)> {
    let items = sexp_children(node)?;
    // `(constraint <kind> (min ...) (opt ...) (max ...))` -- the kind is the
    // second element, after the `constraint` tag.
    if items.len() < 2 {
        return None;
    }
    let kind = sexp_atom(&items[1])?;
    let aspect = DRU_CONSTRAINTS.iter().find(|(k, _)| *k == kind)?;
    let mut bounds: HashMap<String, f64> = HashMap::new();
    for child in &items[2..] {
        let sub = sexp_children(child)?;
        if sub.is_empty() {
            continue;
        }
        let name = sexp_atom(&sub[0])?;
        if name == "min" || name == "opt" || name == "max" {
            if let Some(v) = dru_length_mm(&sub[1]) {
                bounds.insert(name.to_string(), v);
            }
        }
    }
    Some((aspect.1.to_string(), bounds))
}

/// Extract quoted string literals after `key` in a condition, accepting both
/// single and double quotes (matching the `['\"]` character class in the
/// original regexes).
fn quoted_after<'a>(rest: &'a str, key: &str) -> Option<(String, &'a str)> {
    let idx = rest.find(key)?;
    let after = &rest[idx + key.len()..];
    let after = after.trim_start();
    // `NetName == 'X'` has a `[=!]=` operator; `inDiffPair('X')` has an opening
    // paren.  Both are skipped before the quoted value.
    let after = if after.starts_with('=') || after.starts_with('!') {
        let after_op = &after[1..];
        after_op.strip_prefix('=').unwrap_or(after_op).trim_start()
    } else if let Some(rest) = after.strip_prefix('(') {
        rest.trim_start()
    } else {
        after
    };
    let quote = after.chars().next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let inner = &after[quote.len_utf8()..];
    let end = inner.find(quote)?;
    let value = inner[..end].to_string();
    let remaining = &inner[end + quote.len_utf8()..];
    Some((value, remaining))
}

fn net_name_condition(condition: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = condition;
    while let Some((value, remaining)) = quoted_after(rest, "NetName") {
        out.push(value);
        rest = remaining;
    }
    out
}

fn net_class_condition(condition: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = condition;
    while let Some((value, remaining)) = quoted_after(rest, "NetClass") {
        out.push(value);
        rest = remaining;
    }
    out
}

fn diff_pair_bases_condition(condition: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = condition;
    while let Some((value, remaining)) = quoted_after(rest, "inDiffPair") {
        out.push(value);
        rest = remaining;
    }
    out
}

/// Port of `pcb_diff_pair._design_rules` for the differential-pair-relevant
/// subset of a `.kicad_dru` file.
pub(super) fn design_rules(text: &str) -> Value {
    let wrapped = format!("(dru {})", text);
    let parsed = match parse_sexp(&wrapped) {
        Ok(p) => p,
        Err(reason) => {
            return json!({"status": "unreadable", "reason": reason,
                          "rules": [], "unattributed": []})
        }
    };
    let root = parsed.first().cloned().unwrap_or(Sexp::List(Vec::new()));
    let mut rules: Vec<Value> = Vec::new();
    let mut unattributed: Vec<Value> = Vec::new();
    if let Some(children) = sexp_children(&root) {
        for node in children {
            let Some(items) = sexp_children(node) else {
                continue;
            };
            if sexp_atom(&items[0]) != Some("rule") {
                continue;
            }
            let rule_name = sexp_atom(items.get(1).unwrap_or(&Sexp::Atom(String::new())))
                .unwrap_or("")
                .to_string();
            let condition_node = sexp_child(node, "condition");
            let condition = condition_node
                .and_then(|c| sexp_children(c))
                .and_then(|c| c.get(1))
                .and_then(|c| sexp_atom(c))
                .unwrap_or("")
                .to_string();
            let mut constraints: Map<String, Value> = Map::new();
            if let Some(child_items) = sexp_children(node) {
                for child in child_items {
                    let is_constraint = sexp_children(child)
                        .and_then(|c| c.first())
                        .and_then(|first| sexp_atom(first))
                        == Some("constraint");
                    if is_constraint {
                        if let Some((aspect, bounds)) = parse_dru_constraint(child) {
                            let b: Map<String, Value> =
                                bounds.iter().map(|(k, v)| (k.clone(), json!(v))).collect();
                            constraints.insert(aspect, Value::Object(b));
                        }
                    }
                }
            }
            if constraints.is_empty() {
                continue;
            }
            let entry = json!({
                "rule": rule_name,
                "condition": condition,
                "constraints": constraints,
                "net_names": net_name_condition(&condition),
                "net_classes": net_class_condition(&condition),
                "diff_pair_bases": diff_pair_bases_condition(&condition),
            });
            if !entry["net_names"].as_array().unwrap().is_empty()
                || !entry["net_classes"].as_array().unwrap().is_empty()
                || !entry["diff_pair_bases"].as_array().unwrap().is_empty()
            {
                rules.push(entry);
            } else {
                unattributed.push(entry);
            }
        }
    }
    json!({"status": "read", "path": null, "rules": rules, "unattributed": unattributed})
}

#[cfg(test)]
mod tests {
    use super::design_rules;

    #[test]
    fn parses_attributed_differential_pair_gap_constraints() {
        let parsed = design_rules(
            r#"(rule "USB gap" (condition "A.NetName == 'USB_P'")
                (constraint diff_pair_gap (min 0.20mm) (opt 0.30mm) (max 0.40mm)))"#,
        );

        assert_eq!(parsed["status"], "read");
        assert_eq!(parsed["rules"].as_array().unwrap().len(), 1);
        assert_eq!(parsed["rules"][0]["net_names"][0], "USB_P");
        assert_eq!(parsed["rules"][0]["constraints"]["gap"]["opt"], 0.30);
    }

    #[test]
    fn dru_values_follow_kicad_unit_rules() {
        let parsed = design_rules(
            r#"(rule "gap" (condition "A.NetName == 'USB_P'")
                (constraint diff_pair_gap (min 8mil) (opt 0.3) (max 0.016in)))"#,
        );

        let gap = &parsed["rules"][0]["constraints"]["gap"];
        assert!((gap["min"].as_f64().unwrap() - 0.2032).abs() < 1e-9);
        assert!((gap["max"].as_f64().unwrap() - 0.4064).abs() < 1e-9);
        // KiCad drops a unitless value, so the reviewer must not invent one.
        assert!(gap.get("opt").is_none());
    }
}
