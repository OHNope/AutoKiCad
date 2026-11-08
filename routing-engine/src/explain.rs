//! Spatial explanations under the rules `check_copper` applies.
//!
//! `explain_obstacle`: the keep-out one board object casts for a probe track or via.
//!
//! A probe of net `net` (a track of the net's width, or the net's via) stands near the object;
//! for every copper item the object owns (a pad, track, via, blocking zone, the thermal spokes
//! reserved for a pad; a footprint owns its pads, their spokes and its keep-outs) and every
//! rule that item enforces against the probe, the answer is the region the probe's *centre* may
//! not enter: the item's true shape grown by the required distance plus the probe's radius.
//! Same-net copper is no obstacle, except for the hole rules that hold whatever the net.
//!
//! The required distance is the oracle's own (`Session::clearance`, courtyard region rules
//! included) with the probe placed at the item, so a region rule shows when the probe would
//! be inside the region next to the object.

use crate::proto::coded;
use crate::check::{Scene, Session};
use crate::copper::{anchor, Copper, Kind};
use crate::geom::{mm_to_nm, nm_to_mm, BBox, Core, Nm, Pt, Shape};
use serde_json::{json, Value};

/// The probe: a track of half-width `radius`, or a via of that radius with a `drill` hole.
struct Probe {
    via: bool,
    net: i64,
    radius: Nm,
    drill: Nm,
}

impl Probe {
    fn at(&self, item: &Copper, layers: u64) -> Copper {
        let at = anchor(&item.shape);
        Copper {
            kind: if self.via { Kind::Via } else { Kind::Track },
            object_id: "probe".into(),
            net: self.net,
            layers,
            shape: Shape::circle(at, self.radius),
            hole: self.via.then(|| Shape::circle(at, self.drill / 2)),
            unplated: false,
            floor: 0,
        }
    }
}

fn rect(b: BBox) -> Value {
    json!({"min_x_mm": nm_to_mm(b.x0), "min_y_mm": nm_to_mm(b.y0),
           "max_x_mm": nm_to_mm(b.x1), "max_y_mm": nm_to_mm(b.y1),
           "width_mm": nm_to_mm(b.x1 - b.x0), "height_mm": nm_to_mm(b.y1 - b.y0)})
}

/// `shape` grown by `by`: its core, the total inflation and the box the region fills.
fn grown(shape: &Shape, by: Nm) -> Value {
    let inflate = shape.radius + by;
    let mut out = match &shape.core {
        Core::Point(c) => json!({"shape": "circle",
            "center_mm": {"x_mm": nm_to_mm(c.x), "y_mm": nm_to_mm(c.y)}, "radius_mm": nm_to_mm(inflate)}),
        Core::Segment(a, b) => json!({"shape": "segment",
            "segment_mm": {"start_x_mm": nm_to_mm(a.x), "start_y_mm": nm_to_mm(a.y),
                           "end_x_mm": nm_to_mm(b.x), "end_y_mm": nm_to_mm(b.y)},
            "inflate_mm": nm_to_mm(inflate)}),
        Core::Polygon(points) | Core::Ring(points) => json!({"shape": "polygon",
            "polygon_mm": points.iter().map(|p| json!({"x_mm": nm_to_mm(p.x), "y_mm": nm_to_mm(p.y)}))
                .collect::<Vec<_>>(),
            "inflate_mm": nm_to_mm(inflate)}),
    };
    out["blocked_rect_mm"] = rect(shape.bbox().inflate(by));
    out
}

/// One keep-out row.
fn row(s: &Session, item: &Copper, owner: Option<&str>, layer: Option<usize>, rule: &str,
       required: Nm, region: Value) -> Value {
    let pad = s.board.pads.iter().find(|p| p.id == item.object_id);
    let mut out = json!({"layer": layer.map(|l| s.board.layers[l].name.clone()), "rule": rule,
                         "kind": item.kind.name(), "object_id": item.object_id, "net": item.net,
                         "net_name": s.board.net_name(item.net),
                         "reference": pad.map(|p| p.reference.clone()),
                         "owner_footprint_id": owner, "required_mm": nm_to_mm(required)});
    if let (Some(o), Some(r)) = (out.as_object_mut(), region.as_object()) {
        o.extend(r.clone());
    }
    out
}

/// Every keep-out `item` casts for `probe` on the layers of `mask`.
fn item_rows(s: &Session, probe: &Probe, item: &Copper, owner: Option<&str>, mask: u64) -> Vec<Value> {
    let rules = &s.rules;
    let mut out = vec![];
    let foreign = item.net != probe.net;
    let probe_drill = probe.drill / 2;
    for layer in 0..s.board.layers.len() {
        let bit = 1u64 << layer;
        if item.layers & mask & bit == 0 {
            continue;
        }
        let x = probe.at(item, bit);
        if foreign {
            let required = s.clearance(&x, item, bit);
            let rule = if item.kind == Kind::Thermal { "thermal_spoke" } else { "clearance" };
            out.push(row(s, item, owner, Some(layer), rule, required, grown(&item.shape, required + probe.radius)));
            if probe.via && rules.hole_clearance > 0 {
                // The probe's hole against this copper.
                out.push(row(s, item, owner, Some(layer), "hole_clearance", rules.hole_clearance,
                             grown(&item.shape, rules.hole_clearance + probe_drill)));
            }
            if let Some(k) = &rules.high_speed_keepout {
                if probe.via && k.nets.contains(&item.net) && !k.nets.contains(&probe.net)
                    && !k.exempt.contains(&probe.net)
                {
                    out.push(row(s, item, owner, Some(layer), "high_speed_keepout", k.distance,
                                 grown(&item.shape, k.distance + probe.radius)));
                }
            }
        }
        if probe.via && item.kind == Kind::Pad {
            let b = item.shape.bbox().inflate(probe.radius);
            out.push(row(s, item, owner, Some(layer), "via_in_pad", 0,
                         json!({"shape": "rect", "blocked_rect_mm": rect(b)})));
        }
    }
    if let Some(hole) = &item.hole {
        let barrel = if item.kind == Kind::Via { item.layers } else { s.board.all_layers() };
        let hc = rules.hole_clearance;
        if (hc > 0 || item.unplated) && (foreign || item.unplated) && barrel & mask != 0 {
            let layer = (barrel & mask).trailing_zeros() as usize;
            out.push(row(s, item, owner, Some(layer), "hole_clearance", hc, grown(hole, hc + probe.radius)));
        }
        if probe.via && rules.hole_to_hole > 0 {
            out.push(row(s, item, owner, None, "hole_to_hole", rules.hole_to_hole,
                         grown(hole, rules.hole_to_hole + probe_drill)));
        }
    }
    out
}

pub fn explain_obstacle(s: &Session, params: &Value) -> Result<Value, String> {
    let object_id = params
        .get("object_id")
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty())
        .ok_or("explain_obstacle: object_id is required")?;
    let net = params.get("net").and_then(Value::as_i64).unwrap_or(-1);
    let via = match params.get("probe").and_then(Value::as_str).unwrap_or("track") {
        "track" => false,
        "via" => true,
        other => return Err(format!("explain_obstacle: probe must be track or via, not {other:?}")),
    };
    let width = params
        .get("width_mm")
        .and_then(Value::as_f64)
        .map(mm_to_nm)
        .unwrap_or_else(|| s.rules.track_width(net));
    let (size, drill) = s.rules.via_for(net);
    let probe = Probe { via, net, radius: if via { size / 2 } else { width / 2 }, drill };
    let names = crate::board::string_list(params.get("layers"));
    let mask = if names.is_empty() { s.board.all_layers() } else { s.board.mask_of(&names) };

    // A footprint owns its pads (and their reserved spokes) and its keep-outs.
    let owned: Vec<&crate::board::Pad> = s
        .board
        .pads
        .iter()
        .filter(|p| p.id == object_id || p.footprint_id == object_id)
        .collect();
    let owner_of = |id: &str| owned.iter().find(|p| p.id == id).map(|p| p.footprint_id.as_str());
    let spoke_of = |id: &str| {
        owned.iter().find(|p| id.starts_with(&format!("thermal_spoke:{}.{}@", p.reference, p.number)))
            .map(|p| p.footprint_id.as_str())
    };
    let mut shapes = vec![];
    for item in s.copper() {
        let owner = owner_of(&item.object_id).or_else(|| spoke_of(&item.object_id));
        if item.object_id != object_id && owner.is_none() {
            continue;
        }
        shapes.extend(item_rows(s, &probe, item, owner, mask));
    }
    for k in &s.board.keepouts {
        if k.id != object_id && k.owner.as_deref() != Some(object_id) {
            continue;
        }
        let forbidden = if via { k.forbid.vias } else { k.forbid.tracks };
        if !forbidden || k.layers & mask == 0 || k.outline.len() < 3 {
            continue;
        }
        let mut entry = grown(&Shape::polygon(k.outline.clone()), probe.radius);
        let region = entry.as_object_mut().expect("an object");
        region.insert("layer".into(), s.board.layers[(k.layers & mask).trailing_zeros() as usize].name.clone().into());
        region.insert("rule".into(), "keepout".into());
        region.insert("kind".into(), "keepout".into());
        region.insert("object_id".into(), k.id.clone().into());
        region.insert("owner_footprint_id".into(), k.owner.clone().into());
        region.insert("required_mm".into(), 0.0.into());
        shapes.push(entry);
    }
    let rules = &s.rules;
    let probe_json = if via {
        json!({"kind": "via", "net": net, "size_mm": nm_to_mm(size), "drill_mm": nm_to_mm(drill)})
    } else {
        json!({"kind": "track", "net": net, "width_mm": nm_to_mm(width)})
    };
    let clearance = shapes
        .iter()
        .find(|r| r["rule"] == "clearance")
        .and_then(|r| r["required_mm"].as_f64())
        .unwrap_or_else(|| nm_to_mm(rules.net_clearance(net)));
    Ok(json!({
        "object_id": object_id,
        "modelled": !shapes.is_empty(),
        "shapes": shapes,
        "probe": probe_json,
        "clearance_mm": clearance,
        "rules": {"clearance_mm": nm_to_mm(rules.clearance), "min_clearance_mm": nm_to_mm(rules.min_clearance),
                  "hole_clearance_mm": nm_to_mm(rules.hole_clearance),
                  "hole_to_hole_mm": nm_to_mm(rules.hole_to_hole),
                  "edge_clearance_mm": nm_to_mm(rules.edge_clearance), "zones_block": rules.zones_block},
        "layers": (0..s.board.layers.len()).filter(|l| mask & (1 << l) != 0)
            .map(|l| s.board.layers[l].name.clone()).collect::<Vec<_>>(),
    }))
}

/// Perpendicular scan resolution at the corridor midpoint.
const SCAN_STEP_NM: Nm = 50_000;

/// `explain_connection`: the corridor between two pads, what the router must stay clear of in
/// it, and whether a straight track of the net fits.
///
/// - `intersecting_objects`: every other-net copper item and track keep-out on the pads' layers
///   whose keep-out (as `explain_obstacle` reports it) meets the corridor rectangle (the pad
///   centres' box grown by half the width, the net's clearance and `margin_mm`), nearest the
///   centreline first; `distance_from_centerline_mm` is copper edge to centreline.
/// - `analysis.verdict`: `pass` when the straight track is legal on some layer.  When it is
///   refused on every layer, `sealed` if the free gap across the midpoint (copper edge to copper
///   edge, the best layer) is narrower than width + 2 x clearance -- the corridor is closed where
///   it matters, a neck or a rip-up decides -- else `tight`: what blocks it is off the middle,
///   so a jog around it usually routes.
pub fn explain_connection(s: &Session, params: &Value) -> Result<Value, String> {
    let pad_of = |key: &str| {
        let id = params.get(key).and_then(Value::as_str).unwrap_or_default();
        s.board
            .pads
            .iter()
            .find(|p| p.id == id)
            .ok_or_else(|| coded("unknown_pad", format!("explain_connection: unknown pad {id:?}")))
    };
    let (a, b) = (pad_of("start_pad_id")?, pad_of("end_pad_id")?);
    let net = a.net;
    let width = params
        .get("width_mm")
        .and_then(Value::as_f64)
        .map(mm_to_nm)
        .unwrap_or_else(|| s.rules.track_width(net));
    let clearance = s.rules.net_clearance(net);
    let margin = mm_to_nm(params.get("margin_mm").and_then(Value::as_f64).unwrap_or(0.5));
    let max_objects = params.get("max_objects").and_then(Value::as_u64).unwrap_or(40).max(1) as usize;
    let mask = a.layers | b.layers;
    let layers: Vec<usize> = (0..s.board.layers.len()).filter(|l| mask & (1 << l) != 0).collect();
    let mut corridor = BBox::empty();
    corridor.add(a.center);
    corridor.add(b.center);
    let corridor = corridor.inflate(width / 2 + clearance + margin);
    let centreline = Shape::capsule(a.center, b.center, 0);
    let probe = Probe { via: false, net, radius: width / 2, drill: 0 };
    let footprint_reference = |id: &str| {
        s.board.footprints.iter().find(|f| f.id == id).map(|f| f.reference.clone())
            .or_else(|| s.board.pads.iter().find(|p| p.footprint_id == id).map(|p| p.reference.clone()))
    };

    // (distance, owner footprint, row) per object and layer.
    let mut found: Vec<(f64, Option<String>, Value)> = vec![];
    for item in s.copper() {
        if item.net == net || item.layers & mask == 0 {
            continue;
        }
        let pad = s.board.pads.iter().find(|p| p.id == item.object_id);
        for &layer in &layers {
            let bit = 1u64 << layer;
            if item.layers & bit == 0 {
                continue;
            }
            let required = s.clearance(&probe.at(item, bit), item, bit);
            let keepout = item.shape.bbox().inflate(required + probe.radius);
            if !keepout.overlaps(&corridor) {
                continue;
            }
            let geometry = grown(&item.shape, required + probe.radius);
            let distance = nm_to_mm(centreline.dist(&item.shape).round() as Nm);
            found.push((distance, pad.map(|p| p.footprint_id.clone()), json!({
                "object_id": item.object_id, "kind": item.kind.name(),
                "net_name": s.board.net_name(item.net), "layer": s.board.layers[layer].name,
                "reference": pad.map(|p| p.reference.clone()),
                "owner_footprint_reference": pad.map(|p| p.reference.clone()),
                "required_mm": nm_to_mm(required), "geometry": geometry,
                "width_mm": nm_to_mm((keepout.x1 - keepout.x0).min(keepout.y1 - keepout.y0)),
                "distance_from_centerline_mm": distance})));
        }
    }
    for k in &s.board.keepouts {
        if !k.forbid.tracks || k.layers & mask == 0 || k.outline.len() < 3 {
            continue;
        }
        let shape = Shape::polygon(k.outline.clone());
        let keepout = shape.bbox().inflate(probe.radius);
        if !keepout.overlaps(&corridor) {
            continue;
        }
        let layer = (k.layers & mask).trailing_zeros() as usize;
        let distance = nm_to_mm(centreline.dist(&shape).round() as Nm);
        let owner = k.owner.as_deref().and_then(footprint_reference);
        found.push((distance, k.owner.clone(), json!({
            "object_id": k.id, "kind": "keepout", "net_name": "", "layer": s.board.layers[layer].name,
            "reference": owner, "owner_footprint_reference": owner, "required_mm": 0.0,
            "geometry": grown(&shape, probe.radius),
            "width_mm": nm_to_mm((keepout.x1 - keepout.x0).min(keepout.y1 - keepout.y0)),
            "distance_from_centerline_mm": distance})));
    }
    found.sort_by(|x, y| x.0.total_cmp(&y.0));
    let own = [a.footprint_id.as_str(), b.footprint_id.as_str()];
    let placement_variable_hint = found
        .iter()
        .any(|(_, owner, _)| owner.as_deref().is_some_and(|o| !o.is_empty() && !own.contains(&o)));
    let primary_blockers: Vec<Value> = found
        .iter()
        .take(3)
        .map(|(_, _, r)| json!({"object_id": r["object_id"], "kind": r["kind"],
                                "reference": r["reference"], "net_name": r["net_name"]}))
        .collect();
    let truncated = found.len() > max_objects;
    let intersecting: Vec<Value> = found.into_iter().take(max_objects).map(|(_, _, r)| r).collect();

    // The straight track, then the free gap across the midpoint, layer by layer.
    let scene = Scene::default();
    let track = |layer: usize, shape: Shape| crate::copper::Copper {
        kind: crate::copper::Kind::Track, object_id: "probe".into(), net, layers: 1 << layer,
        shape, hole: None, unplated: false, floor: 0,
    };
    let straight_refused = layers
        .iter()
        .all(|&l| s.blocked(&track(l, Shape::capsule(a.center, b.center, width / 2)), &scene));
    let mid = Pt::new((a.center.x + b.center.x) / 2, (a.center.y + b.center.y) / 2);
    let (dx, dy) = ((b.center.x - a.center.x) as f64, (b.center.y - a.center.y) as f64);
    let length = dx.hypot(dy);
    let (px, py) = if length < 1.0 { (1.0, 0.0) } else { (-dy / length, dx / length) };
    let steps = (width / 2 + clearance + margin + 1_000_000) / SCAN_STEP_NM;
    let clear = |layer: usize, i: i64| {
        let at = Pt::new(mid.x + (px * (i * SCAN_STEP_NM) as f64).round() as Nm,
                         mid.y + (py * (i * SCAN_STEP_NM) as f64).round() as Nm);
        !s.blocked(&track(layer, Shape::circle(at, 0)), &scene)
    };
    let (mut window, mut least) = (0.0f64, 0.0f64);
    for &l in &layers {
        if !clear(l, 0) {
            continue;
        }
        let up = (1..=steps).take_while(|&i| clear(l, i)).count() as i64;
        let down = (1..=steps).take_while(|&i| clear(l, -i)).count() as i64;
        let gap = nm_to_mm((up + down) * SCAN_STEP_NM + 2 * clearance);
        if gap > window {
            window = gap;
            least = nm_to_mm(up.min(down) * SCAN_STEP_NM);
        }
    }
    let required = nm_to_mm(width + 2 * clearance);
    let verdict = if !straight_refused || length < 1.0 {
        "pass"
    } else if window + 1e-9 < required {
        "sealed"
    } else {
        "tight"
    };
    let pad_json = |p: &crate::board::Pad, role: &str| {
        let bb = p.shape.bbox();
        json!({"object_id": p.id, "reference": p.reference, "number": p.number,
               "net_name": s.board.net_name(p.net),
               "position_mm": [nm_to_mm(p.center.x), nm_to_mm(p.center.y)],
               "size_mm": [nm_to_mm(bb.x1 - bb.x0), nm_to_mm(bb.y1 - bb.y0)],
               "layers": (0..s.board.layers.len()).filter(|l| p.layers & (1 << l) != 0)
                   .map(|l| s.board.layers[l].name.clone()).collect::<Vec<_>>(),
               "role": role})
    };
    Ok(json!({
        "context": {
            "start_pad": pad_json(a, "start"), "end_pad": pad_json(b, "end"),
            "corridor_rect_mm": {"min_x": nm_to_mm(corridor.x0), "min_y": nm_to_mm(corridor.y0),
                                 "max_x": nm_to_mm(corridor.x1), "max_y": nm_to_mm(corridor.y1),
                                 "width_mm": nm_to_mm(corridor.x1 - corridor.x0),
                                 "height_mm": nm_to_mm(corridor.y1 - corridor.y0)},
            "centerline_length_mm": nm_to_mm(length.round() as Nm),
        },
        "intersecting_objects": intersecting,
        "truncated": truncated,
        "max_objects_cap": max_objects,
        "analysis": {
            "track_width_mm": nm_to_mm(width), "clearance_mm": nm_to_mm(clearance),
            "required_width_mm": required, "available_window_mm": window,
            "verdict": verdict, "min_clearance_mm": least,
            "primary_blockers": primary_blockers,
            "placement_variable_hint": placement_variable_hint,
        },
    }))
}
