//! Board-object layer and pad helpers.

use crate::json::*;
use crate::planar::{Arc, PadShape, Point, RoundRect};
use serde_json::Value;

/// A pad's copper as outlines the board graph states exactly, or as outlines that lie inside the
/// copper where the graph does not carry the whole shape -- a contact judged on them is never one
/// the real copper lacks.
///
/// `rotation_deg` is the pad angle exactly as the board file stores it, and that is the pad's
/// *world* orientation as far as KiCad is concerned. The footprint's own placement rotation moves
/// the pad's position but does not turn the pad shape: a footprint written `(at x y 270)` whose
/// pads carry no angle is read by KiCad -- and by DRC -- as pads still square to the world axes.
/// Do not use `local_rotation_deg` here: that is the footprint-local frame.
///
/// * `circle`, `oval`, `rect`, `roundrect` (corner radius `roundrect_rratio` of the shorter side):
///   exact.  A chamfered corner is not read here and reads as rounded or square.
/// * `custom`: the anchor (`anchor_shape` `rect` or `circle` of `anchor_size`) plus every graph
///   primitive (`circle`, `segment`, `arc`, `polygon` in the pad frame), turned by the pad angle.
/// * `trapezoid`: its two medians, which every trapezoid on that `size` contains.
pub fn pad_outlines(pad: &Value) -> Vec<PadShape> {
    let center = [
        f64_of(pad.get("position").unwrap_or(&Value::Null), "x_mm"),
        f64_of(pad.get("position").unwrap_or(&Value::Null), "y_mm"),
    ];
    let angle_deg = f64_of(pad, "rotation_deg");
    let size = |key: &str| {
        let size = pad.get(key).unwrap_or(&Value::Null);
        [f64_of(size, "x_mm") / 2.0, f64_of(size, "y_mm") / 2.0]
    };
    let rounded = |half: [f64; 2], radius: f64| {
        let radius = radius.clamp(0.0, half[0].min(half[1]));
        PadShape::Round(RoundRect { center, half: [half[0] - radius, half[1] - radius], angle_deg, radius })
    };
    let half = size("size");
    match str_of(pad, "shape") {
        "circle" | "oval" => vec![rounded(half, half[0].min(half[1]))],
        "roundrect" => vec![rounded(half, 2.0 * half[0].min(half[1]) * f64_of(pad, "roundrect_rratio"))],
        "custom" => {
            let anchor = size("anchor_size");
            let mut shapes = vec![if str_of(pad, "anchor_shape") == "circle" {
                rounded([anchor[0], anchor[0]], anchor[0])
            } else {
                rounded(anchor, 0.0)
            }];
            let (sin, cos) = angle_deg.to_radians().sin_cos();
            let place = |local: &Value| -> Point {
                let (x, y) = (f64_of(local, "x_mm"), f64_of(local, "y_mm"));
                [center[0] + x * cos + y * sin, center[1] - x * sin + y * cos]
            };
            let primitives = pad.get("primitives").and_then(|v| v.as_array()).cloned().unwrap_or_default();
            shapes.extend(primitives.iter().map(|shape| custom_primitive(shape, &place)));
            shapes
        }
        "trapezoid" => vec![rounded([half[0], 0.0], 0.0), rounded([0.0, half[1]], 0.0)],
        _ => vec![rounded(half, 0.0)],
    }
}

/// The segment `start`-`end` grown by `radius`, as a turned outline.
fn segment_outline(start: Point, end: Point, radius: f64) -> PadShape {
    let (dx, dy) = (end[0] - start[0], end[1] - start[1]);
    PadShape::Round(RoundRect {
        center: [(start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0],
        half: [dx.hypot(dy) / 2.0, 0.0],
        angle_deg: (-dy).atan2(dx).to_degrees(),
        radius,
    })
}

/// One graph primitive of a custom pad (pad frame) as world copper; `place` maps a pad-frame
/// point to the board.
fn custom_primitive(shape: &Value, place: &dyn Fn(&Value) -> Point) -> PadShape {
    let radius = f64_of(shape, "width_mm") / 2.0;
    let at = |key: &str| place(shape.get(key).unwrap_or(&Value::Null));
    match str_of(shape, "kind") {
        "circle" => PadShape::Round(RoundRect {
            center: at("center"),
            half: [0.0, 0.0],
            angle_deg: 0.0,
            radius: radius + f64_of(shape, "radius_mm"),
        }),
        "segment" => segment_outline(at("start"), at("end"), radius),
        "polygon" => PadShape::Polygon(
            shape.get("points").and_then(|v| v.as_array()).map(|points| points.iter().map(place).collect())
                .unwrap_or_default(),
            radius,
        ),
        _ => match Arc::through(at("start"), at("mid"), at("end")) {
            Some(arc) => PadShape::Stroke(arc, radius),
            None => segment_outline(at("start"), at("end"), radius),
        },
    }
}

/// Copper layers on which a pad is electrically present, in declared/board order.  A
/// non-plated hole carries no copper that joins anything.
pub fn pad_copper_layers(pad: &Value, copper_layers: &[String]) -> Vec<String> {
    let declared: Vec<String> = pad
        .get("layers")
        .and_then(|layers| layers.as_array())
        .map(|layers| {
            layers
                .iter()
                .filter_map(|layer| layer.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    let pad_type = str_of(pad, "pad_type");
    if pad_type == "np_thru_hole" {
        return Vec::new();
    }
    if declared.iter().any(|layer| layer == "*.Cu") || pad_type == "thru_hole" {
        return copper_layers.to_vec();
    }
    declared
        .into_iter()
        .filter(|layer| copper_layers.contains(layer))
        .collect()
}

/// A pad's copper layers as a set.
pub fn pad_copper_layer_set(pad: &Value, copper_layers: &[String]) -> std::collections::HashSet<String> {
    pad_copper_layers(pad, copper_layers).into_iter().collect()
}

/// Copper layers a via occupies: every layer for a through via, and every layer between the two
/// declared ends for a blind, buried or micro via -- not only the two it names.
pub fn via_copper_layers(via: &Value, copper_layers: &[String]) -> Vec<String> {
    let declared: Vec<String> = via
        .get("layers")
        .and_then(|layers| layers.as_array())
        .map(|layers| layers.iter().filter_map(|layer| layer.as_str().map(String::from)).collect())
        .unwrap_or_default();
    let via_type = str_of(via, "via_type");
    if via_type == "through" || via_type.is_empty() {
        return copper_layers.to_vec();
    }
    let index = |name: &String| copper_layers.iter().position(|layer| layer == name);
    match (declared.first().and_then(index), declared.get(1).and_then(index)) {
        (Some(first), Some(second)) if declared.len() == 2 => {
            copper_layers[first.min(second)..=first.max(second)].to_vec()
        }
        _ => declared,
    }
}

pub fn via_copper_layer_set(via: &Value, copper_layers: &[String]) -> std::collections::HashSet<String> {
    via_copper_layers(via, copper_layers).into_iter().collect()
}

/// The one pad with this object id; the error says how many matched.
pub fn pad_by_id<'a>(graph: &'a Value, object_id: &str) -> Result<&'a Value, String> {
    let matches: Vec<&Value> = graph
        .get("objects")
        .and_then(|objects| objects.get("pads"))
        .and_then(|pads| pads.as_array())
        .map(|pads| pads.iter().filter(|pad| str_of(pad, "object_id") == object_id).collect())
        .unwrap_or_default();
    if matches.len() != 1 {
        let code = if matches.is_empty() { "unknown_pad" } else { "ambiguous_pad" };
        return Err(crate::rpc::coded(code, format!("pad target {} matched {} objects", object_id, matches.len())));
    }
    Ok(matches[0])
}

/// Copper layer stack declared by the normalized board graph, with the
/// historical two-layer fallback used by routing callers.
pub fn board_copper_layers(graph: &Value) -> Vec<String> {
    graph
        .get("board")
        .and_then(|board| board.get("copper_layers"))
        .and_then(|layers| layers.as_array())
        .map(|layers| {
            layers
                .iter()
                .filter_map(|layer| layer.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_else(|| vec!["F.Cu".to_string(), "B.Cu".to_string()])
}
