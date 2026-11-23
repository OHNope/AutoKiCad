//! Escape: keeping other nets' pads reachable, and saying why a pad cannot be left.
//!
//! - **Pin-access reservation (soft).**  Every pad of another net that no copper of its net
//!   touches yet gets one escape corridor: from its edge, along the axis direction a straight
//!   escape runs furthest (then the one pointing most away from its footprint),
//!   `CORRIDOR_LEN` long.  A routed centre line inside the
//!   corridor's exclusion radius (escape half-width + clearance + routed half-width) would
//!   block that escape, so the search pays `STEP_WEIGHT` lattice steps per node there and a
//!   clean shape never crosses one.  A corridor that an enclosure made hard is an obstacle.
//! - **Enclosure check (hard).**  After a connection is found, every reserved pad near its
//!   copper is flood-filled at its own net's width, or, when its net may neck, offered the neck
//!   stub routing would take: a pad that could be left before and cannot after was sealed by
//!   this connection (`failure_kind: enclosure`).  A pad is left when the flood gets out of the
//!   pocket the new copper could close: to a point `ESCAPE_REACH` farther from the new copper
//!   than the pad's centre is, or `POCKET_REACH` from the pad (`Pocket`).  So a pocket that holds
//!   several pads at once (a pair arcing over a connector's end pins) seals every one of them.
//! - **Pin-field diagnosis.**  When a pad cannot be left at the routed width in any direction,
//!   `pin_field` reports the widest width that would leave it and the clearance at which the
//!   nominal width would (the caller's lever: a courtyard clearance rule scoped to the routed
//!   net, `add_local_clearance_rule` with `scope: {nets: [...]}`).
//! - **Neck.**  When the caller allows it, such a pad is left by a straight octilinear stub at
//!   the widest width that fits (never below `NECK_MIN`), ending where the nominal width can go
//!   on (`neck_stub`); no stub within reach fails fast.

use crate::board::Pad;
use crate::check::{Scene, Session};
use crate::copper::{Copper, GridIndex, Kind};
use crate::geom::{nm_to_mm, point_in_polygon, point_segment_dist, BBox, Nm, Pt, Shape};
use serde_json::{json, Value};
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::sync::Arc;

/// Two base-lattice steps past the pad edge: the length of the first escape move.
const CORRIDOR_LEN: Nm = 500_000;
/// Price of one lattice node inside another net's corridor, in lattice steps.
pub const STEP_WEIGHT: i64 = 2;
/// A pad is left when its net gets this much farther from the new copper than the pad is.
const ESCAPE_REACH: Nm = 1_000_000;
/// The largest pocket the enclosure check looks for: getting this far from the pad leaves it.
const POCKET_REACH: Nm = 4_000_000;
const FLOOD_STEP: Nm = 100_000;

#[derive(Clone)]
pub struct Corridor {
    pub pad: usize,
    pub net: i64,
    pub a: Pt,
    pub b: Pt,
    pub radius: Nm,
    pub hard: bool,
    /// How far past `a`, and how wide, the corridor reaches once it is hard: the escape the
    /// enclosure check asks for (a neck's stub and the nominal width going on after it).
    hard_reach: Nm,
    hard_radius: Nm,
}

/// Whether a pad in a pin field may be left by a neck (`neck_stub`).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Neck {
    Off,
    /// At the widest width that fits.
    Fit,
    /// At this half-width (or the widest that fits, when narrower).
    HalfWidth(Nm),
}

/// The request's neck rule for every net: the enclosure check judges another net's pad by the
/// neck that net would be routed with, not only by its nominal width.
#[derive(Clone, Debug)]
pub struct NeckPolicy {
    default: Neck,
    per_net: HashMap<i64, Neck>,
}

impl NeckPolicy {
    pub fn off() -> NeckPolicy {
        NeckPolicy { default: Neck::Off, per_net: HashMap::new() }
    }

    /// `escape: {neck?, neck_width_mm?, net_neck_widths_mm?: {net code: mm}}`: without `neck`
    /// no net necks; with it a net necks at its own width, else `neck_width_mm`, else the
    /// widest that fits.
    pub fn parse(escape: &Value) -> NeckPolicy {
        if !escape.get("neck").and_then(Value::as_bool).unwrap_or(false) {
            return NeckPolicy::off();
        }
        let neck = |w: Option<f64>| match w {
            Some(w) if w > 0.0 => Neck::HalfWidth(crate::geom::mm_to_nm(w) / 2),
            _ => Neck::Fit,
        };
        let default = neck(escape.get("neck_width_mm").and_then(Value::as_f64));
        let per_net = escape
            .get("net_neck_widths_mm")
            .and_then(Value::as_object)
            .into_iter()
            .flatten()
            .filter_map(|(code, w)| Some((code.parse().ok()?, neck(w.as_f64()))))
            .collect();
        NeckPolicy { default, per_net }
    }

    pub fn of(&self, net: i64) -> Neck {
        self.per_net.get(&net).copied().unwrap_or(self.default)
    }

    /// The neck half-width a pad in a pin field is left at under this rule (`None` when its net
    /// does not neck, the pad is not in a pin field, or no neck fits), its nominal `half_width`.
    pub fn half_width(&self, session: &Session, scene: &Scene, pad_index: usize, half_width: Nm) -> Option<Nm> {
        let neck = self.of(session.board.pads[pad_index].net);
        if neck == Neck::Off {
            return None;
        }
        let fit = neck_half_width(session, scene, pad_index, half_width)?;
        Some(match neck {
            Neck::HalfWidth(hw) => hw.min(fit),
            _ => fit,
        })
    }

    /// The same rule with `nets` necked by `neck` (a pair's own neck).
    pub fn with(&self, nets: &[i64], neck: Neck) -> NeckPolicy {
        let mut policy = self.clone();
        policy.per_net.extend(nets.iter().map(|&n| (n, neck)));
        policy
    }
}

#[derive(Clone)]
pub struct Access {
    pub corridors: Vec<Corridor>,
    index: GridIndex,
    necks: Arc<NeckPolicy>,
    /// The routed half-width the corridors' radii include.
    half_width: Nm,
}

/// Whether copper of the pad's own net touches it (on the board, accepted in `scene`, or another
/// batch net's current routing `soft`), or a same-net zone holds it.
fn connected(session: &Session, scene: &Scene, soft: &[&Copper], pad: &Pad) -> bool {
    let probe = pad.shape.bbox().inflate(1_000);
    let zoned = session.board.zones.iter().any(|z| {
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
        || session
            .copper()
            .iter()
            .filter(|c| !scene.gone.contains(&c.object_id))
            .any(touches)
        || scene.copper.iter().any(touches)
        || soft.iter().any(|c| touches(c))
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

impl Access {
    /// Corridors for every unconnected pad of a net other than `net` (routed at `half_width`);
    /// `soft` is the other batch nets' current copper in negotiation; `necks` decides how a
    /// reserved pad may still be left.
    pub fn build(
        session: &Session,
        scene: &Scene,
        soft: &[&Copper],
        net: i64,
        half_width: Nm,
        necks: Arc<NeckPolicy>,
    ) -> Access {
        let board = &session.board;
        let mut per_net: std::collections::HashMap<i64, usize> = std::collections::HashMap::new();
        for p in &board.pads {
            *per_net.entry(p.net).or_default() += 1;
        }
        let mut centroid: std::collections::HashMap<&str, (f64, f64, f64)> =
            std::collections::HashMap::new();
        for p in &board.pads {
            let e = centroid.entry(p.footprint_id.as_str()).or_default();
            *e = (e.0 + p.center.x as f64, e.1 + p.center.y as f64, e.2 + 1.0);
        }
        let mut corridors = vec![];
        for (i, pad) in board.pads.iter().enumerate() {
            if pad.net <= 0
                || pad.net == net
                || per_net[&pad.net] < 2
                || pad.layers == 0
                || connected(session, scene, soft, pad)
            {
                continue;
            }
            let c = centroid[pad.footprint_id.as_str()];
            let away = (
                pad.center.x as f64 - c.0 / c.2,
                pad.center.y as f64 - c.1 / c.2,
            );
            let nominal_hw = session.rules.track_width(pad.net) / 2;
            let layer = pad.layers & pad.layers.wrapping_neg();
            // The axis direction a straight escape runs furthest along, then the one pointing
            // most away from the footprint.
            let directions = |escape_hw: Nm| {
                let mut options: Vec<(Nm, f64, usize, Pt, Pt)> = vec![];
                for k in 0..4 {
                    let d = unit(pad.angle_deg + 90.0 * k as f64);
                    let edge = offset(pad.center, d, reach(pad, d));
                    let run = [ESCAPE_REACH, ESCAPE_REACH * 3 / 4, CORRIDOR_LEN]
                        .into_iter()
                        .find(|&t| {
                            !session.blocked(
                                &track(pad.net, layer, pad.center, offset(edge, d, t as f64), escape_hw),
                                scene,
                            )
                        });
                    if let Some(run) = run {
                        let end = offset(edge, d, CORRIDOR_LEN as f64);
                        options.push((-run, -(d.0 * away.0 + d.1 * away.1), k, edge, end));
                    }
                }
                options
            };
            // A pad only a neck leaves keeps the neck's corridor.
            let mut escape_hw = nominal_hw;
            let mut options = directions(escape_hw);
            if options.is_empty() {
                if let Some(hw) = necks.half_width(session, scene, i, nominal_hw) {
                    escape_hw = hw;
                    options = directions(escape_hw);
                }
            }
            options.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)).then(a.2.cmp(&b.2)));
            if let Some(&(_, _, _, a, b)) = options.first() {
                let clearance = session.rules.pair_clearance(pad.net, net);
                let radius = escape_hw + clearance + half_width;
                let (hard_reach, hard_radius) = if escape_hw == nominal_hw {
                    (ESCAPE_REACH + radius, radius)
                } else {
                    let nominal = nominal_hw + clearance + half_width;
                    let on = 2 * nominal_hw + session.rules.net_clearance(pad.net);
                    (NECK_REACH + on + nominal, nominal)
                };
                corridors.push(Corridor {
                    pad: i,
                    net: pad.net,
                    a,
                    b,
                    radius,
                    hard: false,
                    hard_reach,
                    hard_radius,
                });
            }
        }
        let mut index = GridIndex::new(2_000_000);
        for (i, c) in corridors.iter().enumerate() {
            let mut b = BBox::empty();
            b.add(c.a);
            b.add(c.b);
            index.insert(i as u32, b.inflate(c.radius));
        }
        Access { corridors, index, necks, half_width }
    }

    /// The same corridors without those of `net`'s pads (a pair's partner net).
    pub fn without_net(mut self, net: i64) -> Access {
        self.corridors.retain(|c| c.net != net);
        let mut index = GridIndex::new(2_000_000);
        for (i, c) in self.corridors.iter().enumerate() {
            let mut b = BBox::empty();
            b.add(c.a);
            b.add(c.b);
            index.insert(i as u32, b.inflate(c.radius));
        }
        self.index = index;
        self
    }

    /// No corridors (pricing finished routing).
    pub fn empty() -> Access {
        Access {
            corridors: vec![],
            index: GridIndex::new(2_000_000),
            necks: Arc::new(NeckPolicy::off()),
            half_width: 0,
        }
    }

    fn near(&self, b: BBox) -> impl Iterator<Item = &Corridor> {
        self.index
            .query(&b)
            .into_iter()
            .map(move |i| &self.corridors[i as usize])
    }

    /// `(soft corridors holding p, whether a hard one does)`.
    pub fn at(&self, p: Pt) -> (i64, bool) {
        let mut soft = 0;
        for c in self.near(BBox {
            x0: p.x,
            y0: p.y,
            x1: p.x,
            y1: p.y,
        }) {
            if point_segment_dist(p, c.a, c.b) <= c.radius as f64 {
                if c.hard {
                    return (soft, true);
                }
                soft += 1;
            }
        }
        (soft, false)
    }

    /// `(soft corridors the centre line a -> b passes through, whether it passes a hard one)`.
    pub fn crossed(&self, a: Pt, b: Pt) -> (usize, bool) {
        let mut bb = BBox::empty();
        bb.add(a);
        bb.add(b);
        let mut soft = 0;
        for c in self.near(bb) {
            if crate::geom::segment_segment_dist(a, b, c.a, c.b) <= c.radius as f64 {
                if c.hard {
                    return (soft, true);
                }
                soft += 1;
            }
        }
        (soft, false)
    }

    /// Soft corridors a polyline passes through (`usize::MAX` when it passes a hard one).
    pub fn crossings(&self, points: &[Pt]) -> usize {
        let mut total = 0;
        for w in points.windows(2) {
            let (soft, hard) = self.crossed(w[0], w[1]);
            if hard {
                return usize::MAX;
            }
            total += soft;
        }
        total
    }

    /// The first reserved pad whose corridor (the way out the router would take, `crossed`)
    /// `added` copper enters on the pad's layers, with that corridor as the capsule copper must
    /// keep out of: its centre line and the escape's half-width plus clearance.
    pub fn entered(&self, session: &Session, added: &[Copper]) -> Option<(usize, Pt, Pt, Nm)> {
        added.iter().find_map(|item| {
            self.near(item.bbox())
                .map(|c| (c, c.radius - self.half_width))
                .find(|&(c, keep)| {
                    session.board.pads[c.pad].layers & item.layers != 0
                        && item.shape.dist(&Shape::capsule(c.a, c.b, keep)) < 0.0
                })
                .map(|(c, keep)| (c.pad, c.a, c.b, keep))
        })
    }

    /// Make a sealed pad's corridor an obstacle as far as its escape must reach.
    pub fn harden(&mut self, pad: usize) {
        for c in self.corridors.iter_mut().filter(|c| c.pad == pad) {
            let len = c.a.dist(c.b).max(1.0);
            let d = ((c.b.x - c.a.x) as f64 / len, (c.b.y - c.a.y) as f64 / len);
            c.b = offset(c.a, d, c.hard_reach as f64);
            c.radius = c.hard_radius;
            c.hard = true;
        }
        self.index = GridIndex::new(2_000_000);
        for (i, c) in self.corridors.iter().enumerate() {
            let mut b = BBox::empty();
            b.add(c.a);
            b.add(c.b);
            self.index.insert(i as u32, b.inflate(c.radius));
        }
    }

    /// The first reserved pad near `added` that could be left before and cannot after.
    pub fn sealed(&self, session: &Session, scene: &Scene, added: &[Copper]) -> Option<usize> {
        self.sealed_replacing(session, scene, &[], added)
    }

    /// The first reserved pad near `added` that could be left with `removed` in `scene` and
    /// cannot with `added` in its place (a tuned track replacing the straight one).
    pub fn sealed_replacing(&self, session: &Session, scene: &Scene, removed: &[Copper], added: &[Copper]) -> Option<usize> {
        if added.is_empty() {
            return None;
        }
        let mut bb = BBox::empty();
        for c in added {
            let b = c.bbox();
            bb.add(Pt::new(b.x0, b.y0));
            bb.add(Pt::new(b.x1, b.y1));
        }
        let with = |copper: &[Copper]| Scene {
            copper: scene.copper.iter().chain(copper).cloned().collect(),
            gone: scene.gone.clone(),
        };
        let (before, after) = (with(removed), with(added));
        let mut seen = HashSet::new();
        for c in self.near(bb.inflate(ESCAPE_REACH + 2_000_000)) {
            if !seen.insert(c.pad) {
                continue;
            }
            let pocket = Pocket::new(&session.board.pads[c.pad], added);
            if !self.leaves(session, &after, c.pad, &pocket) && self.leaves(session, &before, c.pad, &pocket) {
                return Some(c.pad);
            }
        }
        None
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

impl Access {
    /// Whether the pad's net can still leave it in `scene`: at its nominal width, or, when its
    /// net may neck, by the neck stub routing would take (a pin-field pad between two wide
    /// tracks is left by a neck, not sealed).
    fn leaves(&self, session: &Session, scene: &Scene, pad_index: usize, pocket: &Pocket) -> bool {
        let pad = &session.board.pads[pad_index];
        if escapes(session, scene, pad, pocket) {
            return true;
        }
        let nominal = session.rules.track_width(pad.net) / 2;
        let neck_hw = self.necks.half_width(session, scene, pad_index, nominal);
        let layers: Vec<usize> = (0..64).filter(|l| pad.layers & (1u64 << l) != 0).collect();
        neck_hw.is_some_and(|hw| neck_stub(session, scene, pad_index, &layers, nominal, hw).is_some())
    }
}

/// `seal_check {groups: [[operation]], mode, escape?}`: each group (one net's copper, such as a
/// plane fan-out's stub and via) in commit order, against the board and the groups kept before
/// it.  A group that seals another net's pad is reported with that pad (`by`) and left out of
/// what follows.  `mode: enclosure` judges as the router's enclosure check does under `escape`'s
/// neck rule; `mode: pin_access` (a fan-out placed before the signals) also counts copper that
/// enters a pad's pin-access corridor, the way out the router would take (`Access::entered`),
/// and reports that corridor (`corridor_mm: {a, b, keep_out_mm}`, the capsule copper keeps out
/// of) so the caller can drop every candidate that enters it at once.
pub fn seal_check(s: &Session, params: &Value) -> Result<Value, String> {
    let groups = params
        .get("groups")
        .and_then(Value::as_array)
        .ok_or("seal_check: groups is required")?;
    let corridors = match params.get("mode").and_then(Value::as_str) {
        Some("enclosure") => false,
        Some("pin_access") => true,
        other => return Err(format!("seal_check: mode must be enclosure or pin_access, got {other:?}")),
    };
    let necks = Arc::new(NeckPolicy::parse(params.get("escape").unwrap_or(&Value::Null)));
    let mut scene = Scene::default();
    let mut sealing = vec![];
    for (g, group) in groups.iter().enumerate() {
        let ops = group.as_array().ok_or("seal_check: each group is a list of operations")?;
        let (planned, _) = s.plan(ops, &format!("group{g}"))?;
        let added: Vec<Copper> = planned.into_iter().map(|(_, c)| c).collect();
        let Some(net) = added.first().map(|c| c.net) else {
            continue;
        };
        if added.iter().any(|c| c.net != net) {
            return Err(format!("seal_check: group {g} holds more than one net"));
        }
        let access = Access::build(s, &scene, &[], net, s.rules.track_width(net) / 2, necks.clone());
        let entered = if corridors { access.entered(s, &added) } else { None };
        let found = match entered {
            Some((pad, a, b, keep)) => Some((pad, json!({"by": "corridor", "corridor_mm": {
                "a": [nm_to_mm(a.x), nm_to_mm(a.y)], "b": [nm_to_mm(b.x), nm_to_mm(b.y)],
                "keep_out_mm": nm_to_mm(keep)}}))),
            None => access.sealed(s, &scene, &added).map(|pad| (pad, json!({"by": "enclosure"}))),
        };
        match found {
            Some((pad, how)) => {
                let p = &s.board.pads[pad];
                let mut row = json!({"group": g, "pad_id": p.id, "reference": p.reference,
                                     "net": p.net, "net_name": s.board.net_name(p.net)});
                row.as_object_mut().expect("an object").extend(how.as_object().expect("an object").clone());
                sealing.push(row);
            }
            None => scene.copper.extend(added),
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

/// The narrowest neck there is (the old sidecar's `NECK_WIDTH_MIN_MM`).
pub const NECK_MIN: Nm = 50_000;
/// How far past the pad centre a neck may run before the nominal width must go on.
const NECK_REACH: Nm = 2_000_000;
const NECK_STEP: Nm = 25_000;

/// A neck out of a pin field: the shortest straight octilinear stub from the pad's centre at
/// `neck_hw` to a point where a track of `nominal_hw` can go on along the stub's heading.
/// `(layer, heading, end)`, or `None` when no heading has one within `NECK_REACH` (fail fast).
pub fn neck_stub(
    session: &Session,
    scene: &Scene,
    pad_index: usize,
    layers: &[usize],
    nominal_hw: Nm,
    neck_hw: Nm,
) -> Option<(usize, usize, Pt)> {
    let pad = &session.board.pads[pad_index];
    let clearance = session.rules.net_clearance(pad.net);
    let mut best: Option<(Nm, usize, usize, Pt)> = None;
    for &layer in layers.iter().filter(|l| pad.layers & (1 << *l) != 0) {
        for (k, &(dx, dy)) in crate::octi::DIRS.iter().enumerate() {
            let at = |t: Nm| Pt::new(pad.center.x + dx * t, pad.center.y + dy * t);
            let unit = if dx != 0 && dy != 0 {
                std::f64::consts::SQRT_2
            } else {
                1.0
            };
            let mut t = NECK_STEP;
            while (t as f64 * unit) as Nm <= NECK_REACH {
                let end = at(t);
                if session.blocked(&track(pad.net, 1 << layer, pad.center, end, neck_hw), scene) {
                    break;
                }
                let on = at(t + 2 * nominal_hw + clearance);
                if !session.blocked(&track(pad.net, 1 << layer, end, on, nominal_hw), scene) {
                    let len = (t as f64 * unit) as Nm;
                    if best.is_none_or(|b| len < b.0) {
                        best = Some((len, layer, k, end));
                    }
                    break;
                }
                t += NECK_STEP;
            }
        }
    }
    best.map(|(_, layer, k, end)| (layer, k, end))
}

/// When no direction leaves `pad` at `half_width`: the pin-field row (widest fitting width, the
/// clearance that would let the nominal width out), else `None`.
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
pub fn neck_half_width(
    session: &Session,
    scene: &Scene,
    pad_index: usize,
    half_width: Nm,
) -> Option<Nm> {
    let (fit, _, _) = fitting(session, scene, pad_index, half_width)?;
    let width = ((fit / 10_000.0).floor() as Nm * 10_000).min(2 * half_width - 10_000);
    (width >= NECK_MIN).then_some(width / 2)
}

pub fn pin_field(
    session: &Session,
    scene: &Scene,
    pad_index: usize,
    half_width: Nm,
) -> Option<Value> {
    let pad = &session.board.pads[pad_index];
    let layer = pad.layers & pad.layers.wrapping_neg();
    let (fitting, margin, required) = fitting(session, scene, pad_index, half_width)?;
    let floor10 = |nm: f64| (nm / 10_000.0).floor() * 0.01;
    let pitch = session
        .board
        .pads
        .iter()
        .filter(|p| p.footprint_id == pad.footprint_id && p.center != pad.center)
        .map(|p| p.center.dist(pad.center))
        .fold(f64::INFINITY, f64::min);
    Some(json!({
        "pad_id": pad.id, "footprint_id": pad.footprint_id, "reference": pad.reference,
        "layer": session.board.layers[layer.trailing_zeros() as usize].name,
        "pitch_mm": if pitch.is_finite() { (pitch / 1e3).round() / 1e3 } else { 0.0 },
        "pad_width_mm": nm_to_mm(pad.size.0.min(pad.size.1)),
        "clearance_mm": nm_to_mm(required), "nominal_width_mm": nm_to_mm(2 * half_width),
        "fitting_width_mm": floor10(fitting),
        "clearance_for_nominal_mm": floor10(required as f64 + margin),
    }))
}
