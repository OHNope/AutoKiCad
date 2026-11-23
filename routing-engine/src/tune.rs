//! `tune_length`: single-ended length tuning on routed copper.
//!
//! Python measures each signal path (`pcb_signal_paths`, the review's own walker), decides what
//! each path must gain and names the tracks it runs over (on every net of the path).  Here those tracks get
//! chamfered rectangular bumps (`meander::Flank::Chamfered`) clear of every other net
//! (`Trace::segment_ok`, the legality probe, with the other nets' pin-access corridors) and of
//! the net's own other copper (a bump that touched it would be bridged and measure short).  A
//! track whose bumps would seal another net's pad (`Access::sealed_replacing`, the router's
//! enclosure check) keeps its straight shape.  Bumps keep `margin` from each track end, so
//! the junctions at pads, vias and branches are untouched.  Paths are tuned in request order, each
//! against the copper the earlier ones gained.  What a net cannot gain is reported with its
//! reason, never dropped.

use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::cost::CostModel;
use crate::escape::{Access, NeckPolicy};
use crate::finalize::Trace;
use crate::geom::{mm_to_nm, nm_to_mm, Pt, Shape};
use crate::meander::{bump, Flank, Meander, Runs};
use crate::octi::DIRS;
use crate::proto::coded;
use serde_json::{json, Value};

/// A bump's flat top and the gap to the next, in track widths.
const SPACING_WIDTHS: i64 = 3;

fn mm(p: Pt) -> Value {
    json!([nm_to_mm(p.x), nm_to_mm(p.y)])
}

fn round_mm(v: f64) -> f64 {
    (v / 1e3).round() / 1e3
}

pub fn tune_length(s: &Session, params: &Value) -> Result<Value, String> {
    let max_h = mm_to_nm(params.get("max_height_mm").and_then(Value::as_f64).unwrap_or(1.5));
    let paths = params
        .get("paths")
        .and_then(Value::as_array)
        .ok_or_else(|| coded("invalid_request", "paths must list {path_id, track_ids, need_mm}"))?;
    let cost = CostModel::parse(&Value::Null, &s.board)?;
    let necks = std::sync::Arc::new(NeckPolicy::parse(params.get("escape").unwrap_or(&Value::Null)));
    let mut scene = Scene::default();
    let mut operations = vec![];
    let mut results = vec![];
    for row in paths {
        let path_id = row.get("path_id").and_then(Value::as_str).unwrap_or_default();
        let need = mm_to_nm(row.get("need_mm").and_then(Value::as_f64).filter(|v| *v >= 0.0)
            .ok_or_else(|| coded("invalid_request", "need_mm must be a non-negative number"))?) as f64;
        let ids = crate::board::string_list(row.get("track_ids"));
        if let Some(missing) = ids.iter().find(|id| !s.board.tracks.iter().any(|t| &t.id == *id)) {
            return Err(coded("no_such_track", format!("track {missing} is not on the board")));
        }
        // In the order given (Python lists the path's tracks), straight segments only.
        let tracks: Vec<_> = ids.iter()
            .filter_map(|id| s.board.tracks.iter().find(|t| &t.id == id))
            .filter(|t| t.points.len() == 2 && !t.locked && !scene.gone.contains(&t.id))
            .collect();
        let mut gained = 0.0;
        let mut bumps = 0;
        let mut sealing = 0;
        for t in &tracks {
            if gained >= need {
                break;
            }
            let net = t.net;
            let hw = t.width / 2;
            let clearance = s.rules.net_clearance(net);
            let own_gap = 2 * hw + clearance;
            let mut local = scene.clone();
            local.gone.insert(t.id.clone());
            let access = Access::build(s, &local, &[], net, hw, necks.clone());
            let trace = Trace {
                session: s,
                scene: &local,
                access: &access,
                cost: &cost,
                net,
                half_width: hw,
                prices: Default::default(),
                shared: None,
            };
            // The net's own copper other than this track, which a bump must not touch.
            let own = |a: Pt, b: Pt| {
                let x = Shape::capsule(a, b, hw);
                s.near(&x.bbox().inflate(own_gap)).into_iter().chain(local.copper.iter())
                    .filter(|y| y.net == net && !local.gone.contains(&y.object_id))
                    .filter(|y| y.layers & (1 << t.layer) != 0)
                    .any(|y| y.shape.dist(&x) < own_gap as f64)
            };
            let clear = |layer: usize, a: Pt, b: Pt| trace.segment_ok(layer, a, b) && !own(a, b);
            let outs = |h: usize| {
                let (x, y) = DIRS[(h + 2) % 8];
                vec![Pt::new(x, y), Pt::new(-x, -y)]
            };
            let m = Meander {
                max_h,
                min_h: 0,
                spacing: SPACING_WIDTHS * t.width,
                margin: t.width + own_gap,
                flank: Flank::Chamfered(t.width),
                outs: &outs,
                clear: &clear,
                kept_off: &|_, _| false,
            };
            let mut runs: Runs = vec![(t.layer, t.points.clone())];
            let (added, placed) = bump(&m, &mut runs, need - gained, &[]);
            if placed == 0 {
                continue;
            }
            let segment = |a: Pt, b: Pt| Copper {
                kind: Kind::Track,
                object_id: String::new(),
                net,
                layers: 1 << t.layer,
                shape: Shape::capsule(a, b, hw),
                hole: None,
                unplated: false,
                floor: 0,
            };
            let straight: Vec<Copper> = t.points.windows(2).map(|w| segment(w[0], w[1])).collect();
            let bumped: Vec<Copper> = runs[0].1.windows(2).map(|w| segment(w[0], w[1])).collect();
            if access.sealed_replacing(s, &local, &straight, &bumped).is_some() {
                sealing += 1;
                continue;
            }
            gained += added;
            bumps += placed;
            let layer = &s.board.layers[t.layer].name;
            operations.push(json!({"op": "remove_track", "target": {"object_id": t.id}}));
            scene.gone.insert(t.id.clone());
            for w in runs[0].1.windows(2) {
                operations.push(json!({"op": "add_track", "arguments": {"start": mm(w[0]), "end": mm(w[1]),
                    "width_mm": nm_to_mm(t.width), "layer": layer, "net": net}}));
                scene.copper.push(Copper {
                    kind: Kind::Track,
                    object_id: format!("tune:{}:{}", t.id, scene.copper.len()),
                    net,
                    layers: 1 << t.layer,
                    shape: Shape::capsule(w[0], w[1], hw),
                    hole: None,
                    unplated: false,
                    floor: 0,
                });
            }
        }
        let short = (need - gained).max(0.0);
        let reason = if short <= 0.0 {
            Value::Null
        } else if tracks.is_empty() {
            json!("no_tunable_track")
        } else if sealing > 0 {
            json!("enclosure")
        } else {
            json!("no_room")
        };
        results.push(json!({"path_id": path_id, "need_mm": round_mm(need), "added_mm": round_mm(gained),
            "short_mm": round_mm(short), "bumps": bumps, "tracks_considered": tracks.len(),
            "reason": reason}));
    }
    Ok(json!({"success": true, "stage": "tune_length", "paths": results, "operations": operations}))
}
