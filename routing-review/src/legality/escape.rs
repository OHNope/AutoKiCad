//! Which pads newly drawn copper closes in (`seal_check`).
//!
//! A pad of another net that no copper of its net reaches yet must stay routable.  For each net
//! the new copper adds to, every such pad near that copper is flood-filled at its own net's
//! width, or offered a neck stub (`neck_stub`) when it sits in a pin field: a pad that could be
//! left before and cannot after was sealed by that net's copper.  A pad is left when the flood
//! gets out of the pocket the new copper could close: to a point `ESCAPE_REACH` farther from the
//! new copper than the pad's centre is, or `POCKET_REACH` from the pad (`Pocket`).  So a pocket
//! that holds several pads at once (a pair arcing over a connector's end pins) seals every one
//! of them.

use crate::legality::board::Pad;
use crate::legality::check::{Scene, Session};
use crate::legality::copper::{Copper, Kind};
use crate::legality::geom::{point_in_polygon, BBox, Nm, Pt, Shape};
use serde_json::{json, Value};
use std::collections::{BinaryHeap, HashMap, HashSet};

/// A pad is left when its net gets this much farther from the new copper than the pad is.
const ESCAPE_REACH: Nm = 1_000_000;
/// The largest pocket looked for: getting this far from the pad leaves it.
const POCKET_REACH: Nm = 4_000_000;
/// Pads farther than this from the new copper are not judged.
const NEAR: Nm = ESCAPE_REACH + 2_000_000;
const FLOOD_STEP: Nm = 100_000;
/// The eight octilinear headings a neck stub may take.
const DIRS: [(i64, i64); 8] = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)];

/// Whether copper of the pad's own net touches it (on the board or in `scene`), or a same-net
/// zone holds it.
fn connected(session: &Session, scene: &Scene, pad: &Pad) -> bool {
    let probe = pad.shape.bbox().inflate(1_000);
    let zoned = session.board.pours().any(|z| {
        z.net == pad.net && z.layers & pad.layers != 0 && point_in_polygon(pad.center, &z.outline)
    });
    let touches = |c: &Copper| {
        c.net == pad.net
            && matches!(c.kind, Kind::Track | Kind::Via)
            && c.layers & pad.layers != 0
            && c.bbox().overlaps(&probe)
            && c.shape.dist(&pad.shape) <= 1_000.0
    };
    zoned
        || session.copper().iter().filter(|c| !scene.gone.contains(&c.object_id)).any(touches)
        || scene.copper.iter().any(touches)
}

/// The unit vector of `angle_deg` in board coordinates (y down, KiCad's counter-clockwise).
fn unit(angle_deg: f64) -> (f64, f64) {
    let r = angle_deg.to_radians();
    (r.cos(), -r.sin())
}

fn offset(p: Pt, d: (f64, f64), t: f64) -> Pt {
    Pt::new(p.x + (d.0 * t).round() as Nm, p.y + (d.1 * t).round() as Nm)
}

/// How far pad copper reaches from its centre along `d`.
fn reach(pad: &Pad, d: (f64, f64)) -> f64 {
    let (u, v) = (unit(pad.angle_deg), unit(pad.angle_deg + 90.0));
    let (sx, sy) = (pad.size.0 as f64, pad.size.1 as f64);
    (d.0 * u.0 + d.1 * u.1).abs() * sx / 2.0 + (d.0 * v.0 + d.1 * v.1).abs() * sy / 2.0
}

fn track(net: i64, layers: u64, a: Pt, b: Pt, half_width: Nm) -> Copper {
    Copper {
        kind: Kind::Track,
        object_id: String::new(),
        net,
        layers,
        shape: Shape::capsule(a, b, half_width),
        hole: None,
        unplated: false,
        floor: 0,
    }
}

/// Where a pad's flood counts as out of the pocket new copper could close round it (the rule of
/// the enclosure check): a point `ESCAPE_REACH` farther from that copper than the pad's centre
/// is, or one outside the window `POCKET_REACH` round the pad.  Every point of a pocket closed by
/// the new copper (with the board's) is about as near that copper as the pads it holds, however
/// many pads share it, so none of them gets out; the old test, `ESCAPE_REACH` past the pad
/// itself, let a pad out into its neighbours' room.  A long band beside the copper is no pocket:
/// its far end is outside the window.  A pocket wider than the window is not looked for.
struct Pocket<'a> {
    copper: &'a [Copper],
    window: BBox,
    goal: f64,
}

impl<'a> Pocket<'a> {
    fn new(pad: &Pad, copper: &'a [Copper]) -> Pocket<'a> {
        let mut window = BBox::empty();
        window.add(pad.center);
        let window = window.inflate(POCKET_REACH);
        let mut pocket = Pocket { copper, window, goal: 0.0 };
        pocket.goal = pocket.distance(pad.center) + ESCAPE_REACH as f64;
        pocket
    }

    fn distance(&self, p: Pt) -> f64 {
        let at = Shape::circle(p, 0);
        self.copper.iter().map(|c| at.dist(&c.shape)).fold(f64::INFINITY, f64::min)
    }

    /// `None` when `p` is out of the pocket, else how far it is from the new copper.
    fn inside(&self, p: Pt) -> Option<f64> {
        let w = &self.window;
        if p.x < w.x0 || p.x > w.x1 || p.y < w.y0 || p.y > w.y1 {
            return None;
        }
        let d = self.distance(p);
        (d < self.goal).then_some(d)
    }
}

/// Whether the pad's net can still leave it in `scene`: at its nominal width, or by the neck
/// stub a pin-field pad allows (such a pad between two wide tracks is not sealed).
fn leaves(session: &Session, scene: &Scene, pad_index: usize, pocket: &Pocket) -> bool {
    let pad = &session.board.pads[pad_index];
    if escapes(session, scene, pad, pocket) {
        return true;
    }
    let nominal = session.rules.track_width(pad.net) / 2;
    neck_half_width(session, scene, pad_index, nominal)
        .is_some_and(|hw| neck_stub(session, scene, pad_index, nominal, hw))
}

/// `seal_check {operations, removed_object_ids?}`: the pads of other nets the added copper
/// closes in, `sealing: [{by_net, by_net_name, pad_id, reference, net, net_name}]`.  All the
/// operations are on the board together, so a pad they also connect is not reported.
pub fn seal_check(s: &Session, ops: &[Value], removed: &[String]) -> Result<Value, String> {
    let gone: HashSet<String> = removed.iter().cloned().collect();
    let all: Vec<Copper> = s.plan(ops, "added")?.0.into_iter().map(|(_, c)| c).collect();
    let after = Scene { copper: all.clone(), gone: gone.clone() };
    let mut per_net: HashMap<i64, usize> = HashMap::new();
    for pad in &s.board.pads {
        *per_net.entry(pad.net).or_default() += 1;
    }
    let mut nets: Vec<i64> = all.iter().map(|c| c.net).collect();
    nets.sort_unstable();
    nets.dedup();
    let mut sealing = vec![];
    for net in nets {
        let (added, others): (Vec<Copper>, Vec<Copper>) = all.iter().cloned().partition(|c| c.net == net);
        let before = Scene { copper: others, gone: gone.clone() };
        let boxes: Vec<BBox> = added.iter().map(|c| c.bbox().inflate(NEAR)).collect();
        for (i, pad) in s.board.pads.iter().enumerate() {
            if pad.net <= 0
                || pad.net == net
                || pad.layers == 0
                || per_net[&pad.net] < 2
                || !boxes.iter().any(|b| b.overlaps(&pad.shape.bbox()))
                || connected(s, &after, pad)
            {
                continue;
            }
            let pocket = Pocket::new(pad, &added);
            if !leaves(s, &after, i, &pocket) && leaves(s, &before, i, &pocket) {
                sealing.push(json!({"by_net": net, "by_net_name": s.board.net_name(net),
                    "pad_id": pad.id, "reference": pad.reference, "net": pad.net,
                    "net_name": s.board.net_name(pad.net)}));
            }
        }
    }
    Ok(json!({"success": true, "sealing": sealing}))
}

/// Whether a track of the pad's net gets out of `pocket` on one of the pad's layers: a
/// best-first flood on a `FLOOD_STEP` grid, the point farthest from the new copper first.
fn escapes(session: &Session, scene: &Scene, pad: &Pad, pocket: &Pocket) -> bool {
    let hw = session.rules.track_width(pad.net) / 2;
    let at = |i: i64, j: i64| Pt::new(pad.center.x + i * FLOOD_STEP, pad.center.y + j * FLOOD_STEP);
    for layer in (0..64).filter(|l| pad.layers & (1u64 << l) != 0) {
        let mut seen: HashSet<(i64, i64)> = HashSet::from([(0, 0)]);
        let mut heap = BinaryHeap::from([(0i64, 0i64, 0i64)]);
        while let Some((_, i, j)) = heap.pop() {
            for (di, dj) in [
                (1, 0),
                (-1, 0),
                (0, 1),
                (0, -1),
                (1, 1),
                (1, -1),
                (-1, 1),
                (-1, -1),
            ] {
                let (a, b) = (i + di, j + dj);
                if !seen.insert((a, b)) {
                    continue;
                }
                if session.blocked(&track(pad.net, 1 << layer, at(i, j), at(a, b), hw), scene) {
                    continue;
                }
                match pocket.inside(at(a, b)) {
                    None => return true,
                    Some(d) => heap.push((d.round() as i64, a, b)),
                }
            }
        }
    }
    false
}

/// The narrowest neck there is.
const NECK_MIN: Nm = 50_000;
/// How far past the pad centre a neck may run before the nominal width must go on.
const NECK_REACH: Nm = 2_000_000;
const NECK_STEP: Nm = 25_000;

/// Whether a neck leaves a pin field: a straight octilinear stub from the pad's centre at
/// `neck_hw` to a point where a track of `nominal_hw` can go on along the stub's heading.
fn neck_stub(session: &Session, scene: &Scene, pad_index: usize, nominal_hw: Nm, neck_hw: Nm) -> bool {
    let pad = &session.board.pads[pad_index];
    let clearance = session.rules.net_clearance(pad.net);
    for layer in (0..64).filter(|l| pad.layers & (1u64 << l) != 0) {
        for (dx, dy) in DIRS {
            let at = |t: Nm| Pt::new(pad.center.x + dx * t, pad.center.y + dy * t);
            let unit = if dx != 0 && dy != 0 { std::f64::consts::SQRT_2 } else { 1.0 };
            let mut t = NECK_STEP;
            while (t as f64 * unit) as Nm <= NECK_REACH {
                let end = at(t);
                if session.blocked(&track(pad.net, 1 << layer, pad.center, end, neck_hw), scene) {
                    break;
                }
                let on = at(t + 2 * nominal_hw + clearance);
                if !session.blocked(&track(pad.net, 1 << layer, end, on, nominal_hw), scene) {
                    return true;
                }
                t += NECK_STEP;
            }
        }
    }
    false
}

/// When no direction leaves `pad` at `half_width`: the widest width that would (`fitting`) and
/// the tightest clearance it keeps there, `(fitting, margin, required)`.
fn fitting(
    session: &Session,
    scene: &Scene,
    pad_index: usize,
    half_width: Nm,
) -> Option<(f64, f64, Nm)> {
    let pad = &session.board.pads[pad_index];
    let layer = pad.layers & pad.layers.wrapping_neg();
    let mut best: Option<(f64, Nm)> = None;
    for k in 0..8 {
        let d = unit(pad.angle_deg + 45.0 * k as f64);
        let clearance = session.rules.net_clearance(pad.net) as f64;
        let end = offset(
            pad.center,
            d,
            reach(pad, d) + clearance + 4.0 * half_width as f64,
        );
        let x = track(pad.net, layer, pad.center, end, half_width);
        if !session.blocked(&x, scene) {
            return None;
        }
        if let Some(m) = session.margin(&x, scene) {
            if best.is_none_or(|b| m.0 > b.0) {
                best = Some(m);
            }
        }
    }
    let (margin, required) = best?;
    let fitting = 2.0 * (half_width as f64 + margin);
    (fitting >= NECK_MIN as f64).then_some((fitting, margin, required))
}

/// The neck half-width for a pad in a pin field: the widest that fits, in whole 10 µm, below
/// the nominal; `None` when the pad is not in a pin field or not even `NECK_MIN` fits.
fn neck_half_width(
    session: &Session,
    scene: &Scene,
    pad_index: usize,
    half_width: Nm,
) -> Option<Nm> {
    let (fit, _, _) = fitting(session, scene, pad_index, half_width)?;
    let width = ((fit / 10_000.0).floor() as Nm * 10_000).min(2 * half_width - 10_000);
    (width >= NECK_MIN).then_some(width / 2)
}
