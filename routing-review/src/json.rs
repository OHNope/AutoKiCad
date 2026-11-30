//! JSON navigation helpers over `serde_json::Value`, Python-compatible rounding, and the
//! routing lattice.  Planar geometry lives in `planar`.

use serde_json::Value;

pub use crate::planar::Point;

/// Nets with authored pours. Pad/via fillets and track-width transitions add no routed length.
pub fn pour_nets(graph: &Value) -> impl Iterator<Item = i64> + '_ {
    graph["objects"]["zones"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|zone| zone.get("teardrop_type").is_none())
        .filter_map(|zone| zone["net"].as_i64())
        .filter(|net| *net > 0)
}

/// Python's `round(x)` — round-half-even, returns the nearest integer as f64.
pub fn py_round_f64(x: f64) -> f64 {
    if !x.is_finite() {
        return x;
    }
    let y = x.abs();
    let floor = y.floor();
    let diff = y - floor;
    let r = if diff > 0.5 {
        floor + 1.0
    } else if diff < 0.5 {
        floor
    } else {
        let f = floor as i64;
        if f % 2 == 0 {
            floor
        } else {
            floor + 1.0
        }
    };
    if x < 0.0 {
        -r
    } else {
        r
    }
}

/// Python's `round(value, ndigits)` — round-half-even to `ndigits` decimals.
pub fn py_round_digits(x: f64, ndigits: i32) -> f64 {
    if !x.is_finite() {
        return x;
    }
    if ndigits >= 0 {
        let factor = 10f64.powi(ndigits);
        py_round_f64(x * factor) / factor
    } else {
        let factor = 10f64.powi(-ndigits);
        py_round_f64(x / factor) * factor
    }
}

pub fn f64_of(value: &Value, key: &str) -> f64 {
    value.get(key).and_then(|v| v.as_f64()).unwrap_or(0.0)
}

pub fn f64_val(value: &Value) -> f64 {
    value.as_f64().unwrap_or(0.0)
}

pub fn str_of<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(|v| v.as_str()).unwrap_or("")
}

pub fn point_of(value: &Value) -> Point {
    match value.as_array() {
        Some(items) if items.len() >= 2 => [f64_val(&items[0]), f64_val(&items[1])],
        _ => [0.0, 0.0],
    }
}
