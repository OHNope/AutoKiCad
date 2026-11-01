//! `pair`: one differential pair, in two stages.
//!
//! 1. **Fan-out.**  Each end's lanes may run apart within its merge region,
//!    `max(escape radius, the courtyard of the end's footprints)`.  A pose is a lattice node,
//!    a heading away from the pads and the side the positive lane is on; its lane points sit
//!    `±pitch/2` across the heading.  Poses are searched from the pads outward (a pair already
//!    at pitch couples where it starts, with no fan-out at all) and up to `POSE_SPREAD` across
//!    the heading.  Each lane leaves its pad on its own -- the ordinary connection search,
//!    with vias and a neck where the pad needs one -- to its lane point, arriving at most 45
//!    degrees off the heading, with the other lane's start reserved.
//! 2. **Coupled body.**  One A* over the pair's centreline from the start poses to the end
//!    poses.  A state carries the heading, the accumulated 45-degree turns `rot` (|rot| <= 4: a
//!    turn-back is a 180-degree U), the straight steps it still owes before it may turn
//!    (`ahead`, so the inner lane never folds), the positive side and the via pairs used.
//!    Moves: a step straight on; a 45-degree turn followed by that run; a via pair across an
//!    axis heading, the lanes ramping out to the via pitch at 45 degrees and back.  Each lane is
//!    checked as its own net (`Session::blocked`, pin-access corridors of other nets), and no
//!    foreign copper may sit between the lanes (`Session::intrudes`).
//! 3. **Lanes.**  The centreline offset by `±pitch/2` with integer offsets (a diagonal offset
//!    is a whole number of nm on both axes) and bends cut at the offset lines' intersection, so
//!    every lane segment is exactly octilinear.  The whole pair's copper passes `check_copper`
//!    (a failing route bans its pose pair and the search runs again).
//!
//! Skew is measured, predicted per corner (`corner_skew`) and attributed (corners / fan-outs);
//! it is reported, never a routing failure here.

use crate::proto::coded;
use crate::board::ViaType;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::cost::CostModel;
use crate::escape::{Access, Neck, NeckPolicy};
use crate::finalize::Trace;
use crate::geom::{mm_to_nm, nm_to_mm, BBox, Nm, Pt, Shape};
use crate::finalize::Run;
use crate::lattice::{z_shapes, Found, Target};
use crate::negotiate::Shared;
use crate::octi::{connectors, heading, turn, DIRS};
use crate::search::{astar, expansion_budget, grid_nm, Deadline, Space, Stop};
use crate::topology::{connect, Joined, NetRequest, Strategy};
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap, HashSet};

const HEURISTIC_WEIGHT: f64 = 1.2;
/// Expansions per `max_expansions` unit: a state is a node with a heading, a side and turns.
const BUDGET_FACTOR: usize = 4;
/// A fan-out is local: its own budget, and a window this far around its pad and lane point.
const FANOUT_BUDGET: usize = 30_000;
const FANOUT_MARGIN: Nm = 2_000_000;
/// What a pose whose lanes have no clean shape adds to its estimate (orders the searches).
const LAZY_PENALTY: i64 = 2_000_000;
/// Searched poses wanted per side where clean ones are short.
const POSES_PER_SIDE: usize = 2;
/// Slack past the merge radius for a pose (lanes run apart only within the merge region).
const POSE_REACH: Nm = 500_000;
/// How far across its heading a pose may move to find room.
const POSE_SPREAD: Nm = 1_500_000;
/// Clear pose spots kept per heading, side and layer.
const SPOTS_PER_POSE: usize = 3;
/// Clear nodes per heading, side and layer probed for clean fan-outs.
const CLEAN_PROBES: usize = 48;
/// Bodies tried (a pose whose fan-outs do not route, or a route whose copper fails the board
/// check, is dropped and the body searched again).
const MAX_ATTEMPTS: usize = 16;
/// The farthest a courtyard extends the merge region.
const MAX_MERGE: Nm = 10_000_000;
/// Goal weight of the predicted skew (per nm of skew, in nm of track), and the extra weight
/// of skew past `max_skew_mm`.  Skew within the limit is the tuning pass's job and a heavy
/// weight there only makes the search wide (the heuristic cannot see it).
const SKEW_WEIGHT: f64 = 0.1;
const EXCESS_SKEW_WEIGHT: f64 = 4.0;
/// A pose's own fan-out skew past `max_skew`, per mm (a stronger price floods the body search
/// from the cheap poses that lead nowhere).
const POSE_EXCESS_SKEW_WEIGHT: f64 = 1.0;

/// The pair's geometry is kept to whole multiples of this on both axes (from a quantized
/// origin), so its 45-degree segments stay exact when coordinates are rounded to 0.1 µm (as MCP
/// responses are).
const QUANTUM: Nm = 100;

fn quantize(v: f64) -> Nm {
    (v / QUANTUM as f64).round() as Nm * QUANTUM
}

/// The left normal of heading `h` scaled to `mag`, in whole nm on both axes (a diagonal
/// offset's length is within half a quantum of `mag`; a unit `mag` stays a unit step).
fn off(h: usize, mag: Nm) -> Pt {
    let (nx, ny) = DIRS[(h + 2) % 8];
    let k = if h.is_multiple_of(2) {
        mag
    } else if mag < QUANTUM {
        (mag as f64 / std::f64::consts::SQRT_2).round() as Nm
    } else {
        quantize(mag as f64 / std::f64::consts::SQRT_2)
    };
    Pt::new(nx * k, ny * k)
}

/// `len` along heading `h` (a diagonal `len` rounded to whole nm per axis).
fn along(h: usize, len: Nm) -> Pt {
    let (dx, dy) = DIRS[h];
    let k = if h.is_multiple_of(2) {
        len
    } else {
        (len as f64 / std::f64::consts::SQRT_2).round() as Nm
    };
    Pt::new(dx * k, dy * k)
}

/// Whether segments `a b` and `c d` cross (touching ends do not count).
fn segments_cross(a: Pt, b: Pt, c: Pt, d: Pt) -> bool {
    let orient = |p: Pt, q: Pt, r: Pt| {
        ((q.x - p.x) as i128 * (r.y - p.y) as i128 - (q.y - p.y) as i128 * (r.x - p.x) as i128).signum()
    };
    let (o1, o2, o3, o4) = (orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b));
    o1 * o2 < 0 && o3 * o4 < 0
}

fn track_copper(net: i64, layer: usize, a: Pt, b: Pt, half_width: Nm) -> Copper {
    Copper { kind: Kind::Track, object_id: String::new(), net, layers: 1 << layer, shape: Shape::capsule(a, b, half_width),
             hole: None, unplated: false, floor: 0 }
}

fn add(a: Pt, b: Pt) -> Pt {
    Pt::new(a.x + b.x, a.y + b.y)
}

fn neg(a: Pt) -> Pt {
    Pt::new(-a.x, -a.y)
}

fn scaled(a: Pt, k: i64) -> Pt {
    Pt::new(a.x * k, a.y * k)
}

/// Where the line through `p0` along `h0` meets the line through `p1` along `h1` (45 degrees
/// apart, so the meeting point is whole).
fn meet(p0: Pt, h0: usize, p1: Pt, h1: usize) -> Pt {
    let (u0, u1) = (DIRS[h0], DIRS[h1]);
    let (dx, dy) = (p1.x - p0.x, p1.y - p0.y);
    let det = u1.0 * u0.1 - u0.0 * u1.1;
    let t = (u1.0 * dy - u1.1 * dx) / det;
    Pt::new(p0.x + u0.0 * t, p0.y + u0.1 * t)
}

/// Body skew (positive minus negative lane) of `rot` 45-degree turns with the positive lane on
/// `side` (+1 left): each lane is `2 d tan(22.5°)` off the centreline, so the inner lane is
/// `4 d tan(22.5°)` shorter than the outer.
fn corner_skew(d: Nm, side: i8, rot: i8) -> f64 {
    -(side as f64) * 4.0 * d as f64 * (std::f64::consts::PI / 8.0).tan() * rot as f64
}

/// One lane leaving its pad: the connection, its copper and its polyline per layer.
struct Lane {
    joined: Joined,
    copper: Vec<Copper>,
    length: f64,
}

/// Where a lane pair meets the coupled body.
struct Pose {
    /// The end it belongs to.
    end: usize,
    at: Pt,
    layer: usize,
    dir: usize,
    side: i8,
    /// The routed fan-outs, once the body has chosen this pose.
    lanes: Option<[Lane; 2]>,
    /// The estimated fan-out cost (octile lengths, vias, skew) until then.
    cost: i64,
    /// Positive minus negative fan-out length (estimated until routed).
    delta: f64,
}

struct Pair<'a> {
    s: &'a Session,
    nets: [i64; 2],
    /// `[positive, negative]` pads of each end.
    ends: [[usize; 2]; 2],
    d: Nm,
    hw: Nm,
    grid: Nm,
    origin: Pt,
    layers: Vec<usize>,
    allow_vias: bool,
    via: (Nm, Nm),
    /// Half the via-pair pitch, and the 45-degree ramp from `d` out to it.
    via_half: Nm,
    ramp: Nm,
    /// Straight steps owed after a turn or a via, and their length.
    k: i32,
    turn_len: Nm,
    escape_radius: Nm,
    max_skew: Nm,
    cost: &'a CostModel,
    budget: usize,
    deadline: Deadline,
    base: Scene,
    access: [Access; 2],
    necks: std::sync::Arc<NeckPolicy>,
    /// In negotiation: the other batch nets' copper and the congestion, priced.
    shared: Option<&'a Shared<'a>>,
    tune_skew: bool,
}

impl Pair<'_> {
    fn node_at(&self, p: Pt) -> (i32, i32) {
        (
            ((p.x - self.origin.x) as f64 / self.grid as f64).round() as i32,
            ((p.y - self.origin.y) as f64 / self.grid as f64).round() as i32,
        )
    }

    fn at(&self, i: i32, j: i32) -> Pt {
        Pt::new(
            self.origin.x + i as Nm * self.grid,
            self.origin.y + j as Nm * self.grid,
        )
    }

    fn trace<'t>(&'t self, lane: usize, scene: &'t Scene) -> Trace<'t> {
        Trace {
            session: self.s,
            scene,
            access: &self.access[lane],
            cost: self.cost,
            net: self.nets[lane],
            half_width: self.hw,
            prices: Default::default(),
            shared: self.shared,
        }
    }

    /// Lane offsets of heading `h`: `[positive, negative]` with the positive lane on `side`.
    fn offsets(&self, h: usize, side: i8, mag: Nm) -> [Pt; 2] {
        let o = scaled(off(h, mag), side as i64);
        [o, neg(o)]
    }

    /// Whether the centre segment `a -> b` keeps foreign copper from between the lanes.
    fn corridor_clear(&self, layer: usize, a: Pt, b: Pt, scene: &Scene) -> bool {
        let r = (self.d - self.hw - 1_000).max(0);
        r == 0
            || !self
                .s
                .intrudes(&Shape::capsule(a, b, r), 1 << layer, &self.nets, scene)
    }

    fn lane_clear(&self, lane: usize, layer: usize, a: Pt, b: Pt, scene: &Scene) -> bool {
        self.trace(lane, scene).segment_ok(layer, a, b)
    }

    /// The footprints' courtyards around end `e`.
    fn courtyards(&self, e: usize) -> Vec<&Vec<Pt>> {
        let ids: HashSet<&str> = self.ends[e]
            .iter()
            .map(|&p| self.s.board.pads[p].footprint_id.as_str())
            .collect();
        self.s
            .board
            .footprints
            .iter()
            .filter(|f| ids.contains(f.id.as_str()))
            .flat_map(|f| f.courtyard.iter())
            .collect()
    }

    fn midpoint(&self, e: usize) -> Pt {
        let [p, n] = self.ends[e].map(|i| self.s.board.pads[i].center);
        Pt::new((p.x + n.x) / 2, (p.y + n.y) / 2)
    }

    /// Lane `lane` of end `e` from its pad to `target` on `layer`, arriving within 45 degrees
    /// of `dir`.
    fn fan_out(
        &self,
        e: usize,
        lane: usize,
        layer: usize,
        target: Pt,
        dir: usize,
        scene: &Scene,
    ) -> Option<Lane> {
        let pad = self.ends[e][lane];
        let center = self.s.board.pads[pad].center;
        if center == target && self.s.board.pads[pad].layers & (1 << layer) != 0 {
            // The lane starts on its pad: nothing to fan out.
            let found = Found { runs: vec![Run { layer, points: vec![center] }], shape: "none", cost: 0, target: 0,
                                source: None, right_angles: 0 };
            let target = Target { layers: 1 << layer, a: center, b: center, reach: self.hw, kind: "lane",
                                  object: "pose".into(), dir: Some(dir) };
            let joined = Joined { start_pad: pad, end_pad: pad, from: None, target, found, half_width: self.hw,
                                  attempts: vec![], avoided_seal: None, necks: vec![] };
            return Some(Lane { joined, copper: vec![], length: 0.0 });
        }
        let mut window = BBox::empty();
        window.add(center);
        window.add(target);
        let req = NetRequest {
            pads: vec![pad],
            layers: self.layers.clone(),
            allow_vias: self.allow_vias,
            via_type: ViaType::Through,
            allow_diagonal: true,
            // One pitch: a fan-out that does not fit at the pair's grid is not worth three
            // exhaustive searches of its window.
            grid: self.grid,
            min_grid: self.grid,
            cost: self.cost.clone(),
            budget: FANOUT_BUDGET.min(self.budget),
            deadline: self.deadline,
            strategy: Strategy::EuclideanMst,
            sources: vec![],
            branch: None,
            replace: false,
            partial_ok: false,
            necks: self.necks.clone(),
            window: Some(window.inflate(FANOUT_MARGIN)),
        };
        let targets = [Target {
            layers: 1 << layer,
            a: target,
            b: target,
            reach: self.hw,
            kind: "lane",
            object: "pose".into(),
            dir: Some(dir),
        }];
        let mut access = self.access[lane].clone();
        let (joined, copper) = connect(
            self.s,
            &req,
            scene,
            self.shared,
            &mut access,
            pad,
            &[],
            &targets,
            self.hw,
            self.via,
            self.nets[lane],
            0,
        )
        .ok()?;
        let last = joined.found.runs.last()?;
        let n = last.points.len();
        let arrive = (n > 1)
            .then(|| heading(last.points[n - 2], last.points[n - 1]))
            .flatten();
        if arrive.is_some_and(|h| turn(h, dir) > 1) {
            return None;
        }
        let length = joined
            .found
            .runs
            .iter()
            .map(|r| crate::octi::length(&r.points))
            .sum::<f64>()
            + joined.necks.iter().map(|n| n.1.dist(n.2)).sum::<f64>();
        Some(Lane {
            joined,
            copper,
            length,
        })
    }

    /// The poses of end `e`, from the pads outward: per heading, side and layer the nearest
    /// `SPOTS_PER_POSE` lattice nodes (out along the heading, then up to `POSE_SPREAD` across
    /// it, within the merge region plus `POSE_REACH`) whose lane stubs and corridor are clear,
    /// whose lanes need not cross on one layer and whose lanes reach them as clean shapes;
    /// where none does, the nearest clear node as a pose whose fan-outs are searched only if
    /// the body picks it.
    fn poses(&self, e: usize) -> (Vec<Pose>, Vec<Value>, Vec<Pose>) {
        let m = self.midpoint(e);
        // The merge region: lanes may run apart up to the escape radius or the courtyard's edge.
        let court_reach = self
            .courtyards(e)
            .iter()
            .flat_map(|c| c.iter())
            .map(|p| p.dist(m) as Nm)
            .max()
            .unwrap_or(0)
            .min(MAX_MERGE);
        let pad_layers = self.ends[e].iter().fold(u64::MAX, |acc, &p| acc & self.s.board.pads[p].layers);
        // The pads' own layer; with vias every routing layer (a lane may drop through its own
        // via before the pair couples, as hand routing does out of a fine-pitch connector).
        let layers: Vec<usize> = self
            .layers
            .iter()
            .copied()
            .filter(|l| self.allow_vias || pad_layers & (1 << l) != 0)
            .collect();
        let reach = self.escape_radius.max(court_reach) + POSE_REACH;
        let stub = self.turn_len;
        let pads = self.ends[e].map(|p| self.s.board.pads[p].center);
        let octile = |a: Pt, b: Pt| {
            let (dx, dy) = ((a.x - b.x).abs() as f64, (a.y - b.y).abs() as f64);
            dx.max(dy) + (std::f64::consts::SQRT_2 - 1.0) * dx.min(dy)
        };
        // The merge region's edge: lanes that cannot pair up near their pads (vias that do not
        // fit between fine-pitch pads) pair up there, as hand routing does.
        let merge = self.escape_radius.max(court_reach);
        let mut poses: Vec<Pose> = vec![];
        let mut lazies: Vec<Pose> = vec![];
        let mut rejected = vec![];
        for dir in 0..8 {
            // Candidate centres, nearest first: out along the heading, then across it.
            let mut spots: Vec<(Nm, Pt)> = vec![];
            let mut seen = HashSet::new();
            let mut t = 0;
            while t <= reach {
                for k in 0..=POSE_SPREAD / self.grid {
                    for sign in [1, -1] {
                        if k == 0 && sign < 0 {
                            continue;
                        }
                        let lat = sign * k * self.grid;
                        let (i, j) = self.node_at(add(add(m, along(dir, t)), off(dir, lat)));
                        if seen.insert((i, j)) {
                            spots.push((t + lat.abs(), self.at(i, j)));
                        }
                    }
                }
                t += self.grid;
            }
            spots.sort_by_key(|(rank, p)| (*rank, p.x, p.y));
            for side in [1i8, -1] {
                for &layer in &layers {
                    let o = self.offsets(dir, side, self.d);
                    let mut kept = 0;
                    // The nearest clear node, and the nearest on the merge region's edge.
                    let mut lazy: Option<Pose> = None;
                    let mut lazy_edge: Option<Pose> = None;
                    let mut probes = 0;
                    for &(t, c) in &spots {
                        if probes >= CLEAN_PROBES && lazy.is_some() && lazy_edge.is_some() {
                            break;
                        }
                        let tip = add(c, along(dir, stub));
                        let clear = (0..2).all(|l| self.lane_clear(l, layer, add(c, o[l]), add(tip, o[l]), &self.base))
                            && self.corridor_clear(layer, c, tip, &self.base);
                        if !clear {
                            continue;
                        }
                        let lens = [0, 1].map(|l| octile(pads[l], add(c, o[l])));
                        // Lanes that have to cross on their way out need vias.
                        let crossing = segments_cross(pads[0], add(c, o[0]), pads[1], add(c, o[1]));
                        if crossing && !self.allow_vias {
                            continue;
                        }
                        let vias = if pad_layers & (1 << layer) == 0 || crossing { 2 * self.via_price(0) } else { 0 };
                        let delta = lens[0] - lens[1];
                        let cost = (lens[0] + lens[1] + self.pose_skew_price(delta)) as i64 + vias;
                        let tip = add(c, along(dir, stub));
                        // Clean shapes are probed at the nearest clear nodes only; further out a
                        // node is only a candidate for a searched fan-out.
                        probes += 1;
                        let clean = if probes <= CLEAN_PROBES { self.clean_fan_outs(e, layer, dir, c, o, tip) } else { None };
                        match clean {
                            Some(lanes) => {
                                let delta = lanes[0].length - lanes[1].length;
                                let cost = (lanes[0].length + lanes[1].length + self.pose_skew_price(delta)) as i64;
                                poses.push(Pose { end: e, at: c, layer, dir, side, lanes: Some(lanes), cost, delta });
                                kept += 1;
                            }
                            None => {
                                // Its fan-outs searched later, cheapest first (`route_fan_outs`).
                                let pose = || Pose { end: e, at: c, layer, dir, side, lanes: None,
                                                     cost: cost + LAZY_PENALTY, delta };
                                if lazy_edge.is_none() && t >= merge {
                                    lazy_edge = Some(pose());
                                }
                                if lazy.is_none() {
                                    lazy = Some(pose());
                                }
                            }
                        }
                        if kept >= SPOTS_PER_POSE {
                            break;
                        }
                    }
                    if kept == 0 {
                        if let Some(p) = lazy {
                            let near = p.at;
                            lazies.push(p);
                            lazies.extend(lazy_edge.filter(|q| q.at != near));
                            continue;
                        }
                        rejected.push(json!({"heading_deg": dir * 45, "side": side,
                                             "layer": self.s.board.layers[layer].name, "reason": "lane stubs blocked"}));
                    }
                }
            }
        }
        // Poses without clean lanes only where clean ones are short, their fan-outs searched now
        // (cheapest first, until each side has `POSES_PER_SIDE`): the body then only sees poses
        // whose lanes route.  The rest wait for `promote`.
        lazies.sort_by_key(|p| std::cmp::Reverse((p.cost, p.dir, p.side, p.layer)));
        self.promote(&mut lazies, &mut poses, &mut rejected, false);
        (poses, rejected, lazies)
    }

    /// Route the cheapest waiting poses' fan-outs (`lazies`, dearest first) until each side
    /// has `POSES_PER_SIDE` (`more`: that many more) poses or none wait; whether any was added.
    fn promote(&self, lazies: &mut Vec<Pose>, poses: &mut Vec<Pose>, rejected: &mut Vec<Value>, more: bool) -> bool {
        let count = |side: i8, poses: &[Pose]| poses.iter().filter(|q| q.side == side).count();
        let want = [1i8, -1].map(|side| if more { count(side, poses) } else { 0 } + POSES_PER_SIDE);
        let before = poses.len();
        let mut kept = vec![];
        while let Some(mut p) = lazies.pop() {
            if count(p.side, poses) >= want[side_index(p.side)] {
                kept.push(p);
                continue;
            }
            if self.route_fan_outs(&mut p) {
                poses.push(p);
            } else {
                rejected.push(json!({"heading_deg": p.dir * 45, "side": p.side,
                                     "layer": self.s.board.layers[p.layer].name, "reason": "no fan-out"}));
            }
            if [1i8, -1].iter().all(|&side| count(side, poses) >= want[side_index(side)]) {
                break;
            }
        }
        lazies.extend(kept.into_iter().rev());
        poses.sort_by_key(|p| (p.cost, p.dir, p.side, p.layer));
        poses.len() > before
    }

    /// Route pose `pose`'s fan-outs (once); `false` when they do not route.
    fn route_fan_outs(&self, pose: &mut Pose) -> bool {
        if pose.lanes.is_some() {
            return true;
        }
        let o = self.offsets(pose.dir, pose.side, self.d);
        let tip = add(pose.at, along(pose.dir, self.turn_len));
        match self.fan_outs(pose.end, pose.layer, pose.dir, pose.at, o, tip) {
            Some(lanes) => {
                pose.delta = lanes[0].length - lanes[1].length;
                let vias = lanes.iter().map(|l| l.joined.found.runs.len() as i64 - 1).sum::<i64>();
                pose.cost = (lanes[0].length + lanes[1].length + self.pose_skew_price(pose.delta)).round() as i64
                    + vias * self.via_price(0);
                pose.lanes = Some(lanes);
                true
            }
            None => false,
        }
    }

    /// Both lanes of one pose as clean shapes (straight, one corner or a Z, on the pose's
    /// layer, arriving within 45 degrees of the heading), positive first then the other order:
    /// a few probes, no search.
    fn clean_fan_outs(&self, e: usize, layer: usize, dir: usize, c: Pt, o: [Pt; 2], tip: Pt) -> Option<[Lane; 2]> {
        let board = &self.s.board;
        if self.ends[e].iter().any(|&p| board.pads[p].layers & (1 << layer) == 0) {
            return None;
        }
        let stub = |l: usize| track_copper(self.nets[l], layer, add(c, o[l]), add(tip, o[l]), self.hw);
        let lane = |l: usize, scene: &Scene| -> Option<Lane> {
            let pad = self.ends[e][l];
            let (from, to) = (board.pads[pad].center, add(c, o[l]));
            let trace = self.trace(l, scene);
            let mut shapes: Vec<Vec<Pt>> = if from == to { vec![vec![from]] } else { connectors(from, to, true) };
            if from != to {
                shapes.extend(z_shapes(from, to, true));
            }
            let best = shapes
                .into_iter()
                .filter(|pts| pts.len() < 2 || heading(pts[pts.len() - 2], pts[pts.len() - 1]).is_some_and(|h| turn(h, dir) <= 1))
                .filter(|pts| trace.path_ok(layer, pts))
                .min_by_key(|pts| trace.path_cost(layer, pts))?;
            let length = crate::octi::length(&best);
            let copper = best.windows(2).map(|w| track_copper(self.nets[l], layer, w[0], w[1], self.hw)).collect();
            let found = Found { runs: vec![Run { layer, points: best }], shape: "clean", cost: length as i64, target: 0,
                                source: None, right_angles: 0 };
            let target = Target { layers: 1 << layer, a: to, b: to, reach: self.hw, kind: "lane", object: "pose".into(),
                                  dir: Some(dir) };
            let joined = Joined { start_pad: pad, end_pad: pad, from: None, target, found, half_width: self.hw,
                                  attempts: vec![], avoided_seal: None, necks: vec![] };
            Some(Lane { joined, copper, length })
        };
        for order in [[0usize, 1], [1, 0]] {
            let mut scene = self.base.clone();
            scene.copper.push(stub(order[1]));
            let Some(first) = lane(order[0], &scene) else { continue };
            let mut scene = self.base.clone();
            scene.copper.extend(first.copper.iter().cloned());
            scene.copper.push(stub(order[0]));
            let Some(second) = lane(order[1], &scene) else { continue };
            return Some(if order[0] == 0 { [first, second] } else { [second, first] });
        }
        None
    }

    /// Both lanes of one pose, positive first then the other order; each lane routes with the
    /// other lane's start reserved.
    fn fan_outs(
        &self,
        e: usize,
        layer: usize,
        dir: usize,
        c: Pt,
        o: [Pt; 2],
        tip: Pt,
    ) -> Option<[Lane; 2]> {
        let stub_copper = |l: usize| Copper {
            kind: Kind::Track,
            object_id: format!("pose:{l}"),
            net: self.nets[l],
            layers: 1 << layer,
            shape: Shape::capsule(add(c, o[l]), add(tip, o[l]), self.hw),
            hole: None,
            unplated: false,
            floor: 0,
        };
        for order in [[0usize, 1], [1, 0]] {
            let mut scene = self.base.clone();
            scene.copper.push(stub_copper(order[1]));
            let Some(first) = self.fan_out(e, order[0], layer, add(c, o[order[0]]), dir, &scene)
            else {
                // Second in the other order it would meet all this and its partner's fan-out.
                return None;
            };
            let mut scene = self.base.clone();
            scene.copper.extend(first.copper.iter().cloned());
            scene.copper.push(stub_copper(order[0]));
            let Some(second) = self.fan_out(e, order[1], layer, add(c, o[order[1]]), dir, &scene)
            else {
                continue;
            };
            return Some(if order[0] == 0 {
                [first, second]
            } else {
                [second, first]
            });
        }
        None
    }

    /// What a pose's fan-out skew costs it (the body's state does not know which start it left,
    /// so the start's skew is priced here): a little per mm, more past `max_skew`.
    fn pose_skew_price(&self, skew: f64) -> f64 {
        SKEW_WEIGHT * skew.abs() + POSE_EXCESS_SKEW_WEIGHT * (skew.abs() - self.max_skew as f64).max(0.0)
    }

    /// What the predicted skew costs at the goal: a little per mm, much more past `max_skew`.
    fn skew_price(&self, skew: f64) -> f64 {
        SKEW_WEIGHT * skew.abs() + EXCESS_SKEW_WEIGHT * (skew.abs() - self.max_skew as f64).max(0.0)
    }

    /// Price of the k-th via pair (the role's via steps; `None` past its cap).
    fn via_price(&self, k: usize) -> i64 {
        self.cost.of(self.nets[0]).via(k).unwrap_or(i64::MAX / 4)
    }
}

/// A body state; `i == GOAL_I` is a goal reached, `j` the goal pose.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct St {
    i: i32,
    j: i32,
    layer: u8,
    dir: u8,
    /// Accumulated 45-degree turns (|rot| <= 4: a turn-back is a U); the goal's skew needs it.
    rot: i8,
    ahead: u8,
    side: i8,
    vias: u8,
}

const GOAL_I: i32 = i32::MIN;

struct Body<'p, 'a> {
    pair: &'p Pair<'a>,
    /// What the lanes keep clear of: the board, and the fan-outs of a pose pair being retried.
    scene: &'p Scene,
    goals: &'p [Pose],
    /// Goal poses by the state that arrives on them: node, layer, arriving heading, side.
    goal_at: HashMap<(i32, i32, u8, u8, i8), Vec<usize>>,
    window: (i32, i32, i32, i32),
    moves: HashMap<(i32, i32, u8, u8, u8, i8), bool>,
    vias: HashMap<(i32, i32, u8, u8, u8, i8), bool>,
    /// Per body side (+1, -1): cost to the nearest goal that side arrives on, per (layer,
    /// node) over passable nodes (`distance_field`).
    field: [Field; 2],
}

impl Body<'_, '_> {
    fn step(&self, dir: usize) -> Nm {
        if dir.is_multiple_of(2) {
            self.pair.grid
        } else {
            (self.pair.grid as f64 * std::f64::consts::SQRT_2).round() as Nm
        }
    }

    /// One lattice step from node (i, j) on `layer`, entering along `din` and leaving along
    /// `dout` (a 45-degree bend at the node when they differ), lanes on `side`.
    fn move_clear(&mut self, i: i32, j: i32, layer: u8, din: usize, dout: usize, side: i8) -> bool {
        let key = (i, j, layer, din as u8, dout as u8, side);
        let scene = self.scene;
        if let Some(&ok) = self.moves.get(&key) {
            return ok;
        }
        let p = self.pair;
        let (x0, y0, x1, y1) = self.window;
        let (dx, dy) = DIRS[dout];
        let (ni, nj) = (i + dx as i32, j + dy as i32);
        let ok = ni >= x0 && ni <= x1 && nj >= y0 && nj <= y1 && {
            let (a, b) = (p.at(i, j), p.at(ni, nj));
            let (oi, oo) = (p.offsets(din, side, p.d), p.offsets(dout, side, p.d));
            let layer = layer as usize;
            (0..2).all(|l| {
                if din == dout {
                    p.lane_clear(l, layer, add(a, oo[l]), add(b, oo[l]), scene)
                } else {
                    let m = meet(add(a, oi[l]), din, add(a, oo[l]), dout);
                    p.lane_clear(l, layer, add(a, oi[l]), m, scene)
                        && p.lane_clear(l, layer, m, add(b, oo[l]), scene)
                }
            }) && p.corridor_clear(layer, a, b, scene)
        };
        self.moves.insert(key, ok);
        ok
    }

    /// A via pair at node (i, j) across axis heading `dir`, from `layer` to `to`.
    fn via_clear(&mut self, i: i32, j: i32, layer: u8, to: u8, dir: usize, side: i8) -> bool {
        let key = (i, j, layer, to, dir as u8, side);
        let scene = self.scene;
        if let Some(&ok) = self.vias.get(&key) {
            return ok;
        }
        let p = self.pair;
        let c = p.at(i, j);
        let (od, ov) = (p.offsets(dir, side, p.d), p.offsets(dir, side, p.via_half));
        let back = along(dir, p.ramp);
        let session = p.s;
        let via = |l: usize| {
            let at = add(c, ov[l]);
            Copper {
                kind: Kind::Via,
                object_id: String::new(),
                net: p.nets[l],
                layers: session.board.all_layers(),
                shape: Shape::circle(at, p.via.0 / 2),
                hole: Some(Shape::circle(at, p.via.1 / 2)),
                unplated: false,
                floor: 0,
            }
        };
        let vias = [via(0), via(1)];
        let ok = vias.iter().all(|v| !session.blocked(v, scene))
            && !session.conflict(&vias[0], &vias[1])
            && (0..2).all(|l| {
                let hole = add(c, ov[l]);
                p.ramp == 0
                    || (p.lane_clear(
                        l,
                        layer as usize,
                        add(add(c, neg(back)), od[l]),
                        hole,
                        scene,
                    ) && p.lane_clear(l, to as usize, hole, add(add(c, back), od[l]), scene))
            });
        self.vias.insert(key, ok);
        ok
    }

    /// Walk `n` steps along `dir` from (i, j), the first entering along `din`.
    #[allow(clippy::too_many_arguments)]
    fn walk(
        &mut self,
        i: i32,
        j: i32,
        layer: u8,
        din: usize,
        dir: usize,
        side: i8,
        n: i32,
    ) -> Option<(i32, i32)> {
        let (dx, dy) = DIRS[dir];
        let (mut ci, mut cj) = (i, j);
        for k in 0..n {
            if !self.move_clear(ci, cj, layer, if k == 0 { din } else { dir }, dir, side) {
                return None;
            }
            ci += dx as i32;
            cj += dy as i32;
        }
        Some((ci, cj))
    }

    /// In negotiation: what the other batch nets and the congestion add to both lanes from
    /// node (i, j) to (ni, nj) along `dir` on `layer` (`len` long).
    #[allow(clippy::too_many_arguments)]
    fn congestion(&self, i: i32, j: i32, ni: i32, nj: i32, layer: u8, dir: usize, side: i8, len: Nm) -> i64 {
        let Some(shared) = self.pair.shared else {
            return 0;
        };
        let p = self.pair;
        let (a, b) = (p.at(i, j), p.at(ni, nj));
        let o = p.offsets(dir, side, p.d);
        (0..2)
            .map(|l| shared.segment(&p.trace(l, self.scene), layer as usize, add(a, o[l]), add(b, o[l]), len))
            .sum()
    }

    /// In negotiation: what congestion adds to the via pair at node (i, j).
    fn via_congestion(&self, i: i32, j: i32, dir: usize, side: i8) -> i64 {
        let Some(shared) = self.pair.shared else {
            return 0;
        };
        let p = self.pair;
        let o = p.offsets(dir, side, p.via_half);
        (0..2).map(|l| shared.via(&p.trace(l, self.scene), add(p.at(i, j), o[l]), p.via.0, p.s.board.all_layers()))
            .sum()
    }

    /// The goal's fan-out and the predicted skew (the goal's fan-out and the body's corners;
    /// the start's fan-out is not in the state), dearer past `max_skew`.
    fn goal_cost(&self, s: St, gi: usize) -> i64 {
        let g = &self.goals[gi];
        g.cost + self.pair.skew_price(corner_skew(self.pair.d, s.side, s.rot) + g.delta) as i64
    }
}

impl Space for Body<'_, '_> {
    type State = St;

    fn successors(&mut self, s: St, out: &mut Vec<(St, i64)>) {
        if s.i == GOAL_I {
            return;
        }
        if let Some(goals) = self
            .goal_at
            .get(&(s.i, s.j, s.layer, s.dir, s.side))
            .cloned()
        {
            for gi in goals {
                out.push((St { i: GOAL_I, j: gi as i32, ..s }, self.goal_cost(s, gi)));
            }
        }
        let p = self.pair;
        let dir = s.dir as usize;
        if let Some((ni, nj)) = self.walk(s.i, s.j, s.layer, dir, dir, s.side, 1) {
            out.push((
                St {
                    i: ni,
                    j: nj,
                    ahead: s.ahead.saturating_sub(1),
                    ..s
                },
                self.step(dir) + self.congestion(s.i, s.j, ni, nj, s.layer, dir, s.side, self.step(dir)),
            ));
        }
        if s.ahead > 0 {
            return;
        }
        let bend = p.cost.of(p.nets[0]).bend_45;
        for by in [1i8, -1] {
            if (s.rot + by).abs() > 4 {
                continue;
            }
            let to = ((dir as i8 + by).rem_euclid(8)) as usize;
            if let Some((ni, nj)) = self.walk(s.i, s.j, s.layer, dir, to, s.side, p.k) {
                out.push((
                    St {
                        i: ni,
                        j: nj,
                        dir: to as u8,
                        rot: s.rot + by,
                        ahead: 0,
                        ..s
                    },
                    self.step(to) * p.k as Nm
                        + bend
                        + self.congestion(s.i, s.j, ni, nj, s.layer, to, s.side, self.step(to) * p.k as Nm),
                ));
            }
        }
        if p.allow_vias && dir.is_multiple_of(2) && p.layers.len() > 1 {
            let price = p.via_price(s.vias as usize);
            if price < i64::MAX / 4 {
                for &to in &p.layers {
                    let to = to as u8;
                    if to == s.layer || !self.via_clear(s.i, s.j, s.layer, to, dir, s.side) {
                        continue;
                    }
                    if let Some((ni, nj)) = self.walk(s.i, s.j, to, dir, dir, s.side, p.k) {
                        out.push((
                            St {
                                i: ni,
                                j: nj,
                                layer: to,
                                ahead: 0,
                                vias: s.vias + 1,
                                ..s
                            },
                            price
                                + self.step(dir) * p.k as Nm
                                + self.via_congestion(s.i, s.j, dir, s.side)
                                + self.congestion(s.i, s.j, ni, nj, to, dir, s.side, self.step(dir) * p.k as Nm),
                        ));
                    }
                }
            }
        }
    }

    fn heuristic(&self, s: St) -> i64 {
        if s.i == GOAL_I {
            return 0;
        }
        (self.field[side_index(s.side)].get(s.layer, s.i, s.j) as f64 * HEURISTIC_WEIGHT) as i64
    }

    fn is_goal(&self, s: St) -> bool {
        s.i == GOAL_I
    }

    fn reopen(&self) -> bool {
        false
    }
}

/// A searched body: its centreline runs (layer, vertices) and the via joints between them.
struct Centre {
    runs: Vec<(usize, Vec<Pt>)>,
}

fn centreline(pair: &Pair, path: &[St]) -> Centre {
    let mut runs: Vec<(usize, Vec<Pt>)> =
        vec![(path[0].layer as usize, vec![pair.at(path[0].i, path[0].j)])];
    for w in path.windows(2) {
        let (a, b) = (w[0], w[1]);
        let (pa, pb) = (pair.at(a.i, a.j), pair.at(b.i, b.j));
        if b.layer != a.layer {
            runs.push((b.layer as usize, vec![pa]));
        } else if b.dir != a.dir {
            // A turn at `a`: the bend vertex is `a` itself (already the run's last point).
        }
        let run = &mut runs.last_mut().expect("a run").1;
        if run.last() != Some(&pb) {
            run.push(pb);
        }
    }
    for (_, pts) in runs.iter_mut() {
        let mut out: Vec<Pt> = vec![];
        for &p in pts.iter() {
            let n = out.len();
            if n >= 2 && heading(out[n - 2], out[n - 1]) == heading(out[n - 1], p) {
                out[n - 1] = p;
            } else {
                out.push(p);
            }
        }
        *pts = out;
    }
    Centre { runs }
}

/// Lane `lane`'s polyline per run: the centreline offset to its side, bends at the offset
/// lines' intersections, ramps out to the via pitch at the joints.
fn lane_runs(pair: &Pair, centre: &Centre, side: i8, lane: usize) -> Vec<(usize, Vec<Pt>)> {
    let n = centre.runs.len();
    let mut out = vec![];
    for (r, (layer, pts)) in centre.runs.iter().enumerate() {
        let heads: Vec<usize> = pts
            .windows(2)
            .map(|w| heading(w[0], w[1]).expect("octilinear centreline"))
            .collect();
        let o = |h: usize| pair.offsets(h, side, pair.d)[lane];
        let mut lane_pts = vec![];
        if heads.is_empty() {
            out.push((*layer, lane_pts));
            continue;
        }
        if r > 0 {
            let h = heads[0];
            let hole = add(pts[0], pair.offsets(h, side, pair.via_half)[lane]);
            lane_pts.push(hole);
            if pair.ramp > 0 {
                lane_pts.push(add(add(pts[0], along(h, pair.ramp)), o(h)));
            }
        } else {
            lane_pts.push(add(pts[0], o(heads[0])));
        }
        for k in 1..pts.len() - 1 {
            let (h0, h1) = (heads[k - 1], heads[k]);
            lane_pts.push(meet(add(pts[k], o(h0)), h0, add(pts[k], o(h1)), h1));
        }
        let last = *pts.last().expect("points");
        let h = *heads.last().expect("heading");
        if r + 1 < n {
            if pair.ramp > 0 {
                lane_pts.push(add(add(last, neg(along(h, pair.ramp))), o(h)));
            }
            lane_pts.push(add(last, pair.offsets(h, side, pair.via_half)[lane]));
        } else {
            lane_pts.push(add(last, o(h)));
        }
        lane_pts.dedup();
        out.push((*layer, lane_pts));
    }
    out
}

fn mm(p: Pt) -> Value {
    json!([nm_to_mm(p.x), nm_to_mm(p.y)])
}

fn round6(v: f64) -> f64 {
    (v * 1e6).round() / 1e6
}

fn num(v: &Value, key: &str) -> Option<f64> {
    v.get(key).and_then(Value::as_f64)
}

/// One pair to route: its ends and nets, and how.
pub struct PairRequest {
    ends: [[usize; 2]; 2],
    nets: [i64; 2],
    pitch: Nm,
    pub layers: Vec<usize>,
    allow_vias: bool,
    grid: Nm,
    budget: usize,
    deadline: Deadline,
    cost: CostModel,
    escape_radius: Nm,
    max_skew: Nm,
    /// The request's neck rule, with the pair's own nets necked at `neck_width_mm` (else not).
    necks: std::sync::Arc<NeckPolicy>,
    /// Whether a skew past `max_skew` fails the pair (a low-speed pair only reports it).
    enforce_skew: bool,
    /// Whether bumps tune the skew (not on a low-speed pair: its skew does not matter).
    tune_skew: bool,
}

/// A routed or failed pair: its answer and, per lane, the copper it adds.
pub struct PairRouted {
    pub value: Value,
    pub nets: [i64; 2],
    pub added: [Vec<Copper>; 2],
}

impl PairRequest {
    pub fn nets(&self) -> [i64; 2] {
        self.nets
    }

    /// The pads of both ends (positive, negative).
    pub fn pads(&self) -> [[usize; 2]; 2] {
        self.ends
    }

    /// The pair fields of `v` (`net_pad_groups` with two pads per polarity, `pitch_mm`,
    /// `max_skew_mm`, `escape_radius_mm`, `neck_width_mm`, `enforce_skew`, `tune_skew`); the layers, vias and
    /// search and the other nets' neck rule as the caller has them.
    #[allow(clippy::too_many_arguments)]
    pub fn parse(
        s: &Session,
        v: &Value,
        layers: Vec<usize>,
        allow_vias: bool,
        grid: Nm,
        budget: usize,
        deadline: Deadline,
        cost: CostModel,
        necks: &NeckPolicy,
    ) -> Result<PairRequest, String> {
        let groups = v
            .get("net_pad_groups")
            .and_then(Value::as_array)
            .ok_or("pair: net_pad_groups is required")?;
        let pad = |id: &String| {
            s.board
                .pads
                .iter()
                .position(|p| &p.id == id)
                .ok_or_else(|| coded("unknown_pad", format!("pair: unknown pad {id}")))
        };
        let groups: Vec<Vec<usize>> = groups
            .iter()
            .map(|g| crate::board::string_list(Some(g)).iter().map(pad).collect::<Result<Vec<_>, _>>())
            .collect::<Result<_, _>>()?;
        let [p, n] = groups.as_slice() else {
            return Err("pair: two pad groups (positive, negative)".into());
        };
        let ([p0, p1], [n0, n1]) = (p.as_slice(), n.as_slice()) else {
            return Err("pair: two pads per polarity".into());
        };
        let c = |a: usize| s.board.pads[a].center;
        // The pairing of the ends that keeps each end's pads together.
        let ends = if c(*p0).dist(c(*n0)) + c(*p1).dist(c(*n1)) <= c(*p0).dist(c(*n1)) + c(*p1).dist(c(*n0)) {
            [[*p0, *n0], [*p1, *n1]]
        } else {
            [[*p0, *n1], [*p1, *n0]]
        };
        let nets = [s.board.pads[*p0].net, s.board.pads[*n0].net];
        Ok(PairRequest {
            ends,
            nets,
            pitch: match num(v, "pitch_mm").ok_or("pair: pitch_mm is required")? {
                mm if mm.is_finite() && mm > 0.0 => mm_to_nm(mm),
                mm => return Err(format!("pair: pitch_mm must be positive, got {mm}")),
            },
            layers,
            allow_vias,
            grid,
            budget,
            deadline,
            cost,
            escape_radius: mm_to_nm(num(v, "escape_radius_mm").unwrap_or(0.0)),
            max_skew: mm_to_nm(num(v, "max_skew_mm").unwrap_or(0.0)),
            necks: std::sync::Arc::new(necks.with(&nets, match num(v, "neck_width_mm") {
                Some(w) if w > 0.0 => Neck::HalfWidth(mm_to_nm(w) / 2),
                _ => Neck::Off,
            })),
            enforce_skew: v.get("enforce_skew").and_then(Value::as_bool).unwrap_or(false),
            tune_skew: v.get("tune_skew").and_then(Value::as_bool).unwrap_or(true),
        })
    }
}

pub fn route_pair(s: &Session, params: &Value) -> Result<Value, String> {
    let layers = crate::board::string_list(params.get("layers"))
        .iter()
        .map(|name| s.board.layer_index(name).ok_or_else(|| format!("route_pair: {name:?} is not a copper layer")))
        .collect::<Result<Vec<_>, _>>()?;
    if layers.is_empty() {
        return Err("route_pair: layers is required".into());
    }
    let search = params.get("search").unwrap_or(&Value::Null);
    let grid = grid_nm(num(search, "grid_mm").ok_or("route_pair: search.grid_mm is required")?, "route_pair: search.grid_mm")?;
    let budget = expansion_budget(
        num(search, "max_expansions").ok_or("route_pair: search.max_expansions is required")?,
        "route_pair: search.max_expansions",
    )?;
    let deadline = Deadline::after_ms(
        num(search, "deadline_ms").ok_or("route_pair: search.deadline_ms is required")?,
        "route_pair: search.deadline_ms",
    )?;
    let cost = CostModel::parse(params.get("cost").unwrap_or(&Value::Null), &s.board)?;
    let allow_vias = params.get("allow_vias").and_then(Value::as_bool).unwrap_or(false);
    let necks = NeckPolicy::parse(params.get("escape").unwrap_or(&Value::Null));
    let req = PairRequest::parse(s, params, layers, allow_vias, grid, budget, deadline, cost, &necks)?;
    Ok(route_one(s, &req, &Scene::default(), None).value)
}

/// Route one pair over `base`; in negotiation `shared` prices the other batch nets' copper and
/// the congestion.  The pair's own unlocked copper is replaced.
pub fn route_one(s: &Session, req: &PairRequest, base: &Scene, shared: Option<&Shared>) -> PairRouted {
    let nets = req.nets;
    let (grid, pitch) = (req.grid, req.pitch);
    let hw = s.rules.track_width(nets[0]) / 2;
    // Down to whole quanta: a hair tighter, never wider than asked.
    let d = pitch / 2 / QUANTUM * QUANTUM;
    let via = s.rules.via_for(nets[0]);
    let clearance = s.rules.pair_clearance(nets[0], nets[1]);
    // The two vias of a layer change: copper, holes and each hole to the other's copper apart.
    let via_pitch = (via.0 + clearance)
        .max(via.1 + s.rules.hole_to_hole)
        .max((via.0 + via.1) / 2 + s.rules.hole_clearance)
        .max(pitch);
    // Vias on the lanes when they fit there, else at least a micron out (no sliver ramps).
    let via_half = if via_pitch <= 2 * d {
        d
    } else {
        (((via_pitch + 1) / 2).max(d + 1_000) + QUANTUM - 1) / QUANTUM * QUANTUM
    };
    let ramp = via_half - d;
    let trim = (d as f64 * (std::f64::consts::PI / 8.0).tan()).ceil() as Nm;
    let turn_len = (2 * trim).max(ramp + trim) + 1_000;
    let k = ((turn_len as f64) / grid as f64).ceil().max(1.0) as i32;
    let mut base = base.clone();
    for t in s.board.tracks.iter().filter(|t| nets.contains(&t.net) && !t.locked) {
        base.gone.insert(t.id.clone());
    }
    for v in s.board.vias.iter().filter(|v| nets.contains(&v.net) && !v.locked) {
        base.gone.insert(v.id.clone());
    }
    let origin = {
        let (a, b) = (s.board.pads[req.ends[0][0]].center, s.board.pads[req.ends[0][1]].center);
        Pt::new(quantize((a.x + b.x) as f64 / 2.0), quantize((a.y + b.y) as f64 / 2.0))
    };
    let soft: Vec<&Copper> = shared.map_or(vec![], |sh| sh.soft.all().collect());
    let access = [0usize, 1].map(|l| Access::build(s, &base, &soft, nets[l], hw, req.necks.clone()).without_net(nets[1 - l]));
    let pair = Pair {
        s,
        nets,
        ends: req.ends,
        d,
        hw,
        grid,
        origin,
        layers: req.layers.clone(),
        allow_vias: req.allow_vias,
        via,
        via_half,
        ramp,
        k,
        turn_len,
        escape_radius: req.escape_radius,
        max_skew: req.max_skew,
        cost: &req.cost,
        budget: req.budget,
        deadline: req.deadline,
        base,
        access,
        necks: req.necks.clone(),
        shared,
        tune_skew: req.tune_skew,
    };
    let (mut value, added) = solve(&pair);
    let skew = value["metrics"]["skew_mm"].as_f64().unwrap_or(0.0);
    if value["success"] == true && req.enforce_skew && skew > nm_to_mm(req.max_skew) + 1e-6 {
        value["success"] = false.into();
        value["status"] = "constraint_not_met".into();
        value["stage"] = "skew".into();
        value["failure_kind"] = "skew".into();
        value["failure_reason"] =
            format!("skew {skew:.3} mm past max_skew_mm {:.3} after tuning (sources: skew_sources)", nm_to_mm(req.max_skew)).into();
        return PairRouted { value, nets, added: [vec![], vec![]] };
    }
    PairRouted { value, nets, added }
}

/// What stands in a pair-wide corridor straight between the ends, per layer (other nets only):
/// where a pair that found no body would have run.
fn blocking_objects(pair: &Pair) -> Vec<Value> {
    let (a, b) = (pair.midpoint(0), pair.midpoint(1));
    let mut seen = HashSet::new();
    let mut out = vec![];
    for &layer in &pair.layers {
        let corridor = track_copper(pair.nets[0], layer, a, b, pair.d + pair.hw);
        for finding in pair.s.blockers(&corridor, &pair.base) {
            let against = &finding["against"];
            let id = against["object_id"].as_str().unwrap_or_default().to_string();
            if pair.nets.iter().any(|&n| against["net"] == n) || !seen.insert(id.clone()) || out.len() >= 8 {
                continue;
            }
            let reference = pair.s.board.pads.iter().find(|p| p.id == id).map(|p| p.reference.clone());
            out.push(json!({"object_id": id, "reference": reference, "kind": against["kind"],
                            "layer": pair.s.board.layers[layer].name, "net": against["net_name"]}));
        }
    }
    out
}

/// The two stages, retried over other poses: the answer and, per lane, its copper (none on a
/// failure).
fn solve(pair: &Pair) -> (Value, [Vec<Copper>; 2]) {
    let none = || [vec![], vec![]];
    let ((mut starts, mut start_rejected, mut start_lazies), (mut goals, mut goal_rejected, mut goal_lazies)) =
        (pair.poses(0), pair.poses(1));
    let mut refused = vec![];
    let failure = |stage: &str, kind: &str, reason: String, evidence: Value, context: Value| {
        json!({"success": false, "status": "not_found", "kind": "differential_pair", "router": "routing-engine.pair",
               "stage": stage, "failure_kind": kind, "failure_reason": reason, "failure_evidence": evidence,
               "operations": [], "nets": pair.nets, "context": context})
    };
    for _ in 0..MAX_ATTEMPTS {
        let context = json!({"poses": [
            {"accepted": starts.len(), "rejected": start_rejected},
            {"accepted": goals.len(), "rejected": goal_rejected}]});
        for (label, poses) in [("start", &starts), ("end", &goals)] {
            if poses.is_empty() {
                return (failure("escape", "geometry", format!("no lane pair leaves the {label} pads"),
                                json!({"kind": "no_escape", "endpoint": label, "refused_routes": refused}), context),
                        none());
            }
        }
        let (path, si, gi) = match body(pair, &starts, &goals, &pair.base) {
            Ok(found) => found,
            Err((Stop::Exhausted, expanded)) => {
                // No body between these poses: the next lazy poses (fan-outs that need a
                // search, further out or on other layers), if any route.
                let more = pair.promote(&mut start_lazies, &mut starts, &mut start_rejected, true)
                    | pair.promote(&mut goal_lazies, &mut goals, &mut goal_rejected, true);
                if more {
                    continue;
                }
                return (failure("search", "geometry", "no coupled centreline between the fan-outs".into(),
                                json!({"expanded": expanded, "refused_routes": refused,
                                       "blocking_objects": blocking_objects(pair)}), context),
                        none());
            }
            Err((stop, expanded)) => {
                let (kind, reason) = if stop == Stop::Budget {
                    ("budget", "the coupled search spent its budget")
                } else {
                    ("timeout", "deadline reached")
                };
                return (failure("search", kind, reason.into(), json!({"expanded": expanded, "refused_routes": refused}),
                                context),
                        none());
            }
        };
        let finding = match emit(pair, &path, &starts[si], &goals[gi]) {
            Ok((mut route, added)) => {
                route["context"] = context;
                return (route, added);
            }
            Err(finding) => finding,
        };
        // The body does not see the fan-outs: search again between these two poses with their
        // fan-outs in the way (a lane's own net never is).
        let mut scene = pair.base.clone();
        for pose in [&starts[si], &goals[gi]] {
            for lane in pose.lanes.iter().flatten() {
                scene.copper.extend(lane.copper.iter().cloned());
            }
        }
        let retried = body(pair, &starts[si..=si], &goals[gi..=gi], &scene)
            .ok()
            .and_then(|(path, _, _)| emit(pair, &path, &starts[si], &goals[gi]).ok());
        if let Some((mut route, added)) = retried {
            route["context"] = context;
            return (route, added);
        }
        // Drop the pose nearer the first broken rule.
        let at = &finding["findings"][0]["at"];
        let at = Pt::new(mm_to_nm(at[0].as_f64().unwrap_or(0.0)), mm_to_nm(at[1].as_f64().unwrap_or(0.0)));
        refused.push(finding);
        if at.dist(starts[si].at) < at.dist(goals[gi].at) {
            starts.remove(si);
        } else {
            goals.remove(gi);
        }
    }
    let context = json!({"poses": [
        {"accepted": starts.len(), "rejected": start_rejected},
        {"accepted": goals.len(), "rejected": goal_rejected}]});
    (failure("board_check", "geometry", "no coupled route whose fan-outs and copper pass".into(),
             json!({"refused_routes": refused}), context),
     none())
}

/// Cost-to-go over the body's window: per layer and node, the cheapest octilinear walk to a goal
/// node plus that goal's cost through nodes whose lane span (a disk of half the pitch) no foreign copper enters,
/// a via (the role's first via price) between layers.  The body's heuristic: it sees the
/// obstacles a straight-line distance cannot, so the search does not flood behind them.
struct Field {
    window: (i32, i32, i32, i32),
    width: usize,
    layers: Vec<usize>,
    cost: Vec<i64>,
}

impl Field {
    fn index(&self, layer: u8, i: i32, j: i32) -> Option<usize> {
        let (x0, y0, x1, y1) = self.window;
        let l = self.layers.iter().position(|&x| x == layer as usize)?;
        (i >= x0 && i <= x1 && j >= y0 && j <= y1)
            .then(|| (l * ((y1 - y0 + 1) as usize) + (j - y0) as usize) * self.width + (i - x0) as usize)
    }

    fn get(&self, layer: u8, i: i32, j: i32) -> i64 {
        self.index(layer, i, j).map_or(UNREACHED, |k| self.cost[k])
    }
}

/// A node no walk reaches: dear, but finite (the field is only a heuristic).
const UNREACHED: i64 = 1 << 40;

fn side_index(side: i8) -> usize {
    (side < 0) as usize
}

fn distance_field(pair: &Pair, goals: &[&Pose], starts: &[Pose], window: (i32, i32, i32, i32)) -> Field {
    let (x0, y0, x1, y1) = window;
    let (w, h) = ((x1 - x0 + 1) as usize, (y1 - y0 + 1) as usize);
    let layers = pair.layers.clone();
    let mut field = Field { window, width: w, layers: layers.clone(), cost: vec![UNREACHED; w * h * layers.len()] };
    let mut free: Vec<Option<bool>> = vec![None; w * h * layers.len()];
    // The poses' own approaches (checked clear with the poses) pass, whatever their pads do:
    // `k` steps out, and on while the span still touches the pose's own pads (a pose may sit
    // on them).
    let own = |e: usize, at: Pt| {
        let disk = Shape::circle(at, pair.d);
        pair.ends[e].iter().any(|&p| pair.s.board.pads[p].shape.dist(&disk) <= 0.0)
    };
    for p in goals.iter().copied().chain(starts) {
        let (i, j) = pair.node_at(p.at);
        let (dx, dy) = DIRS[p.dir];
        let mut n = 0;
        loop {
            let (ni, nj) = (i + dx as i32 * n, j + dy as i32 * n);
            if n > pair.k && !own(p.end, pair.at(ni, nj)) {
                break;
            }
            match field.index(p.layer as u8, ni, nj) {
                Some(k) => free[k] = Some(true),
                None => break,
            }
            n += 1;
        }
    }
    // Elsewhere a node passes when no foreign copper and no pad (the pair's own included: a
    // lane never crosses its partner's pad) enters the span between the lanes.
    let pads: Vec<&Copper> = pair.s.copper().iter().filter(|c| c.kind == Kind::Pad && pair.nets.contains(&c.net)).collect();
    let mut passable = |k: usize, layer: usize, i: i32, j: i32| -> bool {
        *free[k].get_or_insert_with(|| {
            let disk = Shape::circle(pair.at(i, j), pair.d);
            !pair.s.intrudes(&disk, 1 << layer, &pair.nets, &pair.base)
                && !pads.iter().any(|p| p.layers & (1 << layer) != 0 && p.shape.dist(&disk) <= 0.0)
        })
    };
    let mut heap: BinaryHeap<Reverse<(i64, usize)>> = BinaryHeap::new();
    for g in goals {
        let (i, j) = pair.node_at(g.at);
        // From the goal's own cost (its fan-out), a lower bound of what arriving there costs.
        if let Some(k) = field.index(g.layer as u8, i, j) {
            if g.cost < field.cost[k] {
                field.cost[k] = g.cost;
                heap.push(Reverse((g.cost, k)));
            }
        }
    }
    let plane = w * h;
    let via = if pair.allow_vias { pair.via_price(0) } else { UNREACHED };
    let step = [pair.grid, (pair.grid as f64 * std::f64::consts::SQRT_2).round() as Nm];
    while let Some(Reverse((c, k))) = heap.pop() {
        if c > field.cost[k] {
            continue;
        }
        let (l, rest) = (k / plane, k % plane);
        let (i, j) = (x0 + (rest % w) as i32, y0 + (rest / w) as i32);
        let mut relax = |nk: usize, nc: i64, heap: &mut BinaryHeap<Reverse<(i64, usize)>>| {
            if nc < field.cost[nk] {
                field.cost[nk] = nc;
                heap.push(Reverse((nc, nk)));
            }
        };
        for (d, &(dx, dy)) in DIRS.iter().enumerate() {
            let (ni, nj) = (i + dx as i32, j + dy as i32);
            if ni < x0 || ni > x1 || nj < y0 || nj > y1 {
                continue;
            }
            let nk = l * plane + (nj - y0) as usize * w + (ni - x0) as usize;
            if passable(nk, layers[l], ni, nj) {
                relax(nk, c + step[d % 2], &mut heap);
            }
        }
        if via < UNREACHED {
            for ol in 0..layers.len() {
                let nk = ol * plane + rest;
                if ol != l && passable(nk, layers[ol], i, j) {
                    relax(nk, c + via, &mut heap);
                }
            }
        }
    }
    field
}

/// The cheapest body from a start pose to a goal pose: `(path, start pose, goal pose)`.
fn body(pair: &Pair, starts: &[Pose], goals: &[Pose], scene: &Scene) -> Result<(Vec<St>, usize, usize), (Stop, usize)> {
    let mut goal_at: HashMap<(i32, i32, u8, u8, i8), Vec<usize>> = HashMap::new();
    for (gi, g) in goals.iter().enumerate() {
        let (i, j) = pair.node_at(g.at);
        goal_at.entry((i, j, g.layer as u8, ((g.dir + 4) % 8) as u8, -g.side)).or_default().push(gi);
    }
    let mut lo = (i32::MAX, i32::MAX);
    let mut hi = (i32::MIN, i32::MIN);
    for p in starts.iter().chain(goals) {
        let (i, j) = pair.node_at(p.at);
        lo = (lo.0.min(i), lo.1.min(j));
        hi = (hi.0.max(i), hi.1.max(j));
    }
    let margin = ((POSE_REACH + 2_000_000) / pair.grid) as i32 + (hi.0 - lo.0).max(hi.1 - lo.1) / 2;
    let state = |p: &Pose| {
        let (i, j) = pair.node_at(p.at);
        St { i, j, layer: p.layer as u8, dir: p.dir as u8, rot: 0, ahead: pair.k as u8, side: p.side, vias: 0 }
    };
    let start_states: Vec<(St, i64)> = starts.iter().map(|p| (state(p), p.cost)).collect();
    let mut space = Body {
        pair, scene, goals, goal_at,
        window: (lo.0 - margin, lo.1 - margin, hi.0 + margin, hi.1 + margin),
        moves: HashMap::new(), vias: HashMap::new(),
        field: [1i8, -1].map(|side| {
            let mine: Vec<&Pose> = goals.iter().filter(|g| -g.side == side).collect();
            distance_field(pair, &mine, starts, (lo.0 - margin, lo.1 - margin, hi.0 + margin, hi.1 + margin))
        }),
    };
    let outcome = astar(&mut space, &start_states, pair.budget * BUDGET_FACTOR, pair.deadline);
    if outcome.stop != Stop::Found {
        return Err((outcome.stop, outcome.expanded));
    }
    let path = outcome.path;
    let goal = *path.last().expect("a goal");
    // The cheapest pose with the path's first state (poses share no state but by accident).
    let si = starts.iter().position(|p| state(p) == path[0]).expect("the path starts on a pose");
    Ok((path[..path.len() - 1].to_vec(), si, goal.j as usize))
}

/// Lane copper as operations: `(operations, lengths, via counts, paths)`.
type Copperwork = (Vec<Value>, [f64; 2], [usize; 2], [Vec<Value>; 2]);

/// Polylines per layer; consecutive runs meet at a via.
type Runs = Vec<(usize, Vec<Pt>)>;

/// Both lanes' copper by piece: `pieces[piece][lane]`, the pieces being the start fan-out, the
/// body and the goal fan-out.
#[derive(Clone)]
struct Lanes {
    pieces: [[Runs; 2]; 3],
}

impl Lanes {
    fn new(start: &Pose, goal: &Pose, body: [Runs; 2]) -> Lanes {
        let fan = |p: &Pose| {
            [0, 1].map(|l| {
                p.lanes.as_ref().expect("routed fan-outs")[l]
                    .joined
                    .found
                    .runs
                    .iter()
                    .map(|r| (r.layer, r.points.clone()))
                    .collect::<Runs>()
            })
        };
        Lanes { pieces: [fan(start), body, fan(goal)] }
    }

    /// Lane `lane`'s copper (tracks and the vias between runs), for clearance probes.
    fn copper(&self, pair: &Pair, lane: usize) -> Vec<Copper> {
        let mut out = vec![];
        for runs in self.pieces.iter().map(|p| &p[lane]) {
            for (r, (layer, pts)) in runs.iter().enumerate() {
                out.extend(pts.windows(2).map(|w| track_copper(pair.nets[lane], *layer, w[0], w[1], pair.hw)));
                if r + 1 < runs.len() {
                    let at = *pts.last().expect("points");
                    out.push(Copper { kind: Kind::Via, object_id: String::new(), net: pair.nets[lane],
                                      layers: pair.s.board.all_layers(), shape: Shape::circle(at, pair.via.0 / 2),
                                      hole: Some(Shape::circle(at, pair.via.1 / 2)), unplated: false, floor: 0 });
                }
            }
        }
        out
    }
}

/// The operations of both lanes: their pieces and the poses' neck stubs.
fn lane_operations(pair: &Pair, start: &Pose, goal: &Pose, lanes: &Lanes) -> Copperwork {
    let board = &pair.s.board;
    let (via_size, via_drill) = pair.via;
    let all = [board.layers[0].name.clone(), board.layers[board.layers.len() - 1].name.clone()];
    let mut operations = vec![];
    let mut lengths = [0.0f64; 2];
    let mut via_counts = [0usize; 2];
    let mut paths: [Vec<Value>; 2] = [vec![], vec![]];
    for lane in 0..2 {
        let net = pair.nets[lane];
        let emit_run = |layer: usize, pts: &[Pt], hw: Nm, ops: &mut Vec<Value>, paths: &mut Vec<Value>| {
            for w in pts.windows(2) {
                ops.push(json!({"op": "add_track", "arguments": {"start": mm(w[0]), "end": mm(w[1]),
                    "width_mm": nm_to_mm(2 * hw), "layer": board.layers[layer].name, "net": net}}));
            }
            if pts.len() > 1 {
                paths.push(json!({"layer": board.layers[layer].name, "points": pts.iter().map(|p| mm(*p)).collect::<Vec<_>>()}));
            }
            crate::octi::length(pts)
        };
        for runs in lanes.pieces.iter().map(|p| &p[lane]) {
            for (r, (layer, pts)) in runs.iter().enumerate() {
                lengths[lane] += emit_run(*layer, pts, pair.hw, &mut operations, &mut paths[lane]);
                if r + 1 < runs.len() {
                    operations.push(json!({"op": "add_via", "arguments": {"at": mm(*pts.last().expect("points")),
                        "size_mm": nm_to_mm(via_size), "drill_mm": nm_to_mm(via_drill), "layers": all,
                        "via_type": "through", "net": net}}));
                    via_counts[lane] += 1;
                }
            }
        }
        for pose in [start, goal] {
            for &(layer, a, b, hw) in &pose.lanes.as_ref().expect("routed fan-outs")[lane].joined.necks {
                lengths[lane] += emit_run(layer, &[a, b], hw, &mut operations, &mut paths[lane]);
            }
        }
    }
    (operations, lengths, via_counts, paths)
}

/// Skew tuning (bumps, user decision 2026-10-12): 45-degree trapezoid bumps on lane `lane`'s
/// straight segments in `runs`, adding up to `need`: no taller than `max_h`, bulging to the
/// first of `outs(heading)` where the bump is clear of `scene` and none of its corners is
/// `kept_off`.  Segments nearest `sources` (where the lane lost its length) go first, each
/// filled from its end nearest them, then the longest.  A bump's top and the gap to the next one are
/// `BUMP_SPACING_WIDTHS` track widths, and a pass whose `max_h` is below one track width places
/// nothing (a lower bump is a sawtooth that breaks the coupling, not a meander).  Returns the
/// length added and the bumps placed.
#[allow(clippy::too_many_arguments)]
fn bump(
    pair: &Pair,
    lane: usize,
    runs: &mut Runs,
    need: f64,
    max_h: Nm,
    outs: &dyn Fn(usize) -> Vec<Pt>,
    scene: &Scene,
    kept_off: &dyn Fn(Pt) -> bool,
    sources: &[Pt],
) -> (f64, usize) {
    // A bump of height `h` adds `2 h (sqrt 2 - 1)` and spends `2 h + flat` along its segment.
    let per_mm = 2.0 * (std::f64::consts::SQRT_2 - 1.0);
    if max_h < MIN_BUMP.max(2 * pair.hw) {
        return (0.0, 0);
    }
    let flat = BUMP_SPACING_WIDTHS * 2 * pair.hw;
    let margin = pair.d + pair.hw;
    let near = |p: Pt| sources.iter().map(|&s| s.dist(p)).fold(f64::INFINITY, f64::min);
    // (run, index, heading, length, distance to the nearest source, filled from its far end).
    let mut segs: Vec<(usize, usize, usize, Nm, Nm, bool)> = vec![];
    for (r, (_, pts)) in runs.iter().enumerate() {
        for k in 0..pts.len().saturating_sub(1) {
            if let Some(h) = heading(pts[k], pts[k + 1]) {
                let dist = sources
                    .iter()
                    .map(|&s| crate::geom::point_segment_dist(s, pts[k], pts[k + 1]))
                    .fold(f64::INFINITY, f64::min);
                let dist = if dist.is_finite() { dist as Nm } else { 0 };
                segs.push((r, k, h, pts[k].dist(pts[k + 1]) as Nm, dist, near(pts[k + 1]) < near(pts[k])));
            }
        }
    }
    segs.sort_by_key(|&(r, k, _, len, dist, _)| (dist, -len, r, k));
    let (mut remaining, mut placed) = (need, 0);
    // Bumps per segment, spliced in from the far end so earlier indices stay valid.
    let mut plan: Vec<(usize, usize, Vec<Pt>)> = vec![];
    'segments: for &(r, k, h, _, _, reverse) in &segs {
        let (layer, pts) = (runs[r].0, &runs[r].1);
        // In whole steps of the heading's unit vector (a diagonal step is sqrt 2 long), so a
        // diagonal segment's bump is exactly octilinear: its flanks run along the axes.
        let unit = if h % 2 == 0 { 1.0 } else { std::f64::consts::SQRT_2 };
        // Whole quanta, so a diagonal bump's corners stay on the pair's quantum grid.
        let steps = |v: f64| quantize(v / unit);
        let (a, u) = if reverse { (pts[k + 1], (-DIRS[h].0, -DIRS[h].1)) } else { (pts[k], DIRS[h]) };
        let len = (pts[k + 1].x - pts[k].x).abs().max((pts[k + 1].y - pts[k].y).abs());
        // Corners in segment order, whichever end the bumps were laid from.
        let along = |c: &Pt| (c.x - pts[k].x) * DIRS[h].0 + (c.y - pts[k].y) * DIRS[h].1;
        let (fb, mb) = (steps(flat as f64).max(QUANTUM), steps(margin as f64) + QUANTUM);
        let mut inserted = vec![];
        let mut t = mb;
        loop {
            let want = (remaining / per_mm).min(max_h as f64);
            if want < MIN_BUMP as f64 {
                inserted.sort_by_key(along);
                plan.push((r, k, inserted));
                break 'segments;
            }
            let hb = steps(want).min((max_h as f64 / unit) as Nm / QUANTUM * QUANTUM).max(QUANTUM);
            if t + 2 * hb + fb + mb > len {
                break;
            }
            let fits = outs(h).into_iter().find_map(|out| {
                let at = |dt: Nm, up: Nm| Pt::new(a.x + u.0 * (t + dt) + out.x * up, a.y + u.1 * (t + dt) + out.y * up);
                let corners = [at(0, 0), at(hb, hb), at(hb + fb, hb), at(2 * hb + fb, 0)];
                (corners.iter().all(|&c| !kept_off(c))
                    && corners.windows(2).all(|w| pair.lane_clear(lane, layer, w[0], w[1], scene)))
                .then_some(corners)
            });
            match fits {
                Some(corners) => {
                    inserted.extend_from_slice(&corners);
                    placed += 1;
                    remaining -= per_mm * hb as f64 * unit;
                    t += 2 * hb + 2 * fb;
                }
                None => t += fb,
            }
        }
        inserted.sort_by_key(along);
        plan.push((r, k, inserted));
    }
    plan.retain(|(_, _, pts)| !pts.is_empty());
    plan.sort_by_key(|&(r, k, _)| (std::cmp::Reverse(r), std::cmp::Reverse(k)));
    for (r, k, pts) in plan {
        runs[r].1.splice(k + 1..k + 1, pts);
    }
    (need - remaining, placed)
}

/// Skew below this is left alone, whatever `max_skew` allows.
const TUNE_TOLERANCE: Nm = 10_000;
/// A bump's flat top and the gap between neighbouring bumps, in track widths.
const BUMP_SPACING_WIDTHS: Nm = 3;
/// The lowest bump worth placing.
const MIN_BUMP: Nm = 20_000;
/// A fan-out's bumps (no partner to stay coupled to) may be this many gaps tall.
const FAN_BUMP_GAPS: Nm = 4;
/// The tallest body bump, in gaps, when bumps within the coupling window fall short.
const TALL_BUMP_GAPS: Nm = 2;

/// The skew a pair may keep untuned: `max_skew`, never below `TUNE_TOLERANCE`.
fn skew_budget(pair: &Pair) -> f64 {
    TUNE_TOLERANCE.max(pair.max_skew) as f64
}

/// Where lane `short` lost length to its partner: its body corners on the inside of a turn, and
/// the body ends whose fan-out is the shorter of the two.
fn skew_sources(pair: &Pair, lanes: &Lanes, short: usize, side: i8) -> Vec<Pt> {
    let body = &lanes.pieces[1][short];
    let mut out = vec![];
    for (_, pts) in body {
        for w in pts.windows(3) {
            if let (Some(hi), Some(ho)) = (heading(w[0], w[1]), heading(w[1], w[2])) {
                let o = pair.offsets(hi, side, QUANTUM)[short];
                if hi != ho && o.x * DIRS[ho].0 + o.y * DIRS[ho].1 > 0 {
                    out.push(w[1]);
                }
            }
        }
    }
    let fan = |piece: usize, lane: usize| -> f64 {
        lanes.pieces[piece][lane].iter().map(|(_, pts)| crate::octi::length(pts)).sum()
    };
    let ends = [body.first().and_then(|(_, p)| p.first()), body.last().and_then(|(_, p)| p.last())];
    for (piece, end) in [(0, ends[0]), (2, ends[1])] {
        if let Some(&p) = end {
            if fan(piece, short) < fan(piece, 1 - short) {
                out.push(p);
            }
        }
    }
    out
}

/// Tune the shorter lane, least invasive first, and only when the skew is past the budget
/// (`skew_budget`): then just back inside it (to half the budget), never to zero.  Bumps on its
/// body within the coupling window; only while the skew left is past the budget, bumps on its
/// fan-outs (nearest the mismatch the body cannot take), then body bumps up to
/// `TALL_BUMP_GAPS` gaps tall, out of the window for their length.  Returns the candidates
/// (tuned lanes, length added, bumps placed).
fn tune(pair: &Pair, plain: &Lanes, skew: f64, side: i8) -> Vec<(Lanes, f64, usize)> {
    let short = if skew < 0.0 { 0 } else { 1 };
    let need = skew.abs();
    let gap = 2 * pair.d - 2 * pair.hw;
    let budget = skew_budget(pair);
    if need <= budget || gap < MIN_BUMP {
        return vec![];
    }
    // The length to add: what brings the skew to half the budget.
    let target = need - budget / 2.0;
    let away = |h: usize| vec![pair.offsets(h, side, 1)[short]];
    let either = |h: usize| vec![off(h, 1), neg(off(h, 1))];
    // Clear of the board and of the partner lane (its copper does not change).
    let mut scene = pair.base.clone();
    scene.copper.extend(plain.copper(pair, 1 - short));
    let within = |left: f64| left <= budget;
    let mut lanes = plain.clone();
    let sources = skew_sources(pair, plain, short, side);
    let (mut added, mut placed) =
        bump(pair, short, &mut lanes.pieces[1][short], target, gap, &away, &scene, &|_| false, &sources);
    let mut out = vec![(lanes.clone(), added, placed)];
    if within(need - added) {
        return out;
    }
    for (piece, end) in [(0, 0), (2, 1)] {
        let pad = &pair.s.board.pads[pair.ends[end][short]];
        let on_pad = |c: Pt| pad.shape.dist(&Shape::circle(c, pair.d + pair.hw)) <= 0.0;
        let (more, n) = bump(pair, short, &mut lanes.pieces[piece][short], target - added, FAN_BUMP_GAPS * gap,
                             &either, &scene, &on_pad, &[]);
        added += more;
        placed += n;
    }
    out.push((lanes.clone(), added, placed));
    if within(need - added) {
        return out;
    }
    // Tall bumps on the untuned body (they need the room the low ones took), the fan-outs'
    // bumps kept.
    let (body_added, body_placed) = (out[0].1, out[0].2);
    lanes.pieces[1][short] = plain.pieces[1][short].clone();
    let (more, n) = bump(pair, short, &mut lanes.pieces[1][short], target - (added - body_added), TALL_BUMP_GAPS * gap,
                         &away, &scene, &|_| false, &sources);
    out.push((lanes, added - body_added + more, placed - body_placed + n));
    out
}

/// Whether a pose's two fan-outs cross (on different layers: through a via).
fn lanes_cross(pose: &Pose) -> bool {
    let segments = |l: usize| -> Vec<(Pt, Pt)> {
        pose.lanes.as_ref().map_or(vec![], |lanes| {
            lanes[l].joined.found.runs.iter().flat_map(|r| r.points.windows(2).map(|w| (w[0], w[1]))).collect()
        })
    };
    let (a, b) = (segments(0), segments(1));
    a.iter().any(|&(p, q)| b.iter().any(|&(r, t)| segments_cross(p, q, r, t)))
}

/// The pair's copper: fan-outs and body lanes (tuned), checked as a whole.
fn emit(pair: &Pair, path: &[St], start: &Pose, goal: &Pose) -> Result<(Value, [Vec<Copper>; 2]), Value> {
    let s = pair.s;
    let board = &s.board;
    let centre = centreline(pair, path);
    let side = path[0].side;
    let plain = Lanes::new(start, goal, [lane_runs(pair, &centre, side, 0), lane_runs(pair, &centre, side, 1)]);
    let (_, before, _, _) = lane_operations(pair, start, goal, &plain);
    let removed: Vec<String> = pair.base.gone.iter().cloned().collect();
    let check = |work: &Copperwork| -> Result<(), Value> {
        let gate = s.check_copper(&work.0, &[], &removed).map_err(|e| json!({"error": e}))?;
        if gate["clear"] != true {
            return Err(json!({"findings": gate["findings"]}));
        }
        Ok(())
    };
    // The least invasive passing candidate within the skew budget, else the one with the least
    // skew left (the plainest of equals); a bump the probes passed can still break a rule they
    // do not see.  Candidates come plainest first.
    let budget = skew_budget(pair);
    let mut candidates = vec![(plain, 0.0, 0)];
    if pair.tune_skew {
        candidates.extend(tune(pair, &candidates[0].0, before[0] - before[1], side));
    }
    let mut best: Option<(Copperwork, f64, usize, Lanes)> = None;
    let mut first_error = None;
    for (lanes, added, placed) in candidates {
        let work = lane_operations(pair, start, goal, &lanes);
        match check(&work) {
            Ok(()) => {
                let left = |w: &Copperwork| (w.1[0] - w.1[1]).abs();
                if best.as_ref().is_none_or(|b| left(&b.0) > budget && left(&work) + 1.0 < left(&b.0)) {
                    best = Some((work, added, placed, lanes));
                }
            }
            Err(e) => {
                first_error.get_or_insert(e);
            }
        }
    }
    let Some((work, bumped, bumps_kept, lanes)) = best else {
        return Err(first_error.expect("a candidate failed"));
    };
    let added = [0, 1].map(|l| {
        let mut copper = lanes.copper(pair, l);
        for pose in [start, goal] {
            let necks = &pose.lanes.as_ref().expect("routed fan-outs")[l].joined.necks;
            copper.extend(necks.iter().map(|&(layer, a, b, hw)| track_copper(pair.nets[l], layer, a, b, hw)));
        }
        copper
    });
    let (operations, lengths, via_counts, paths) = work;
    let rot = path.last().expect("a state").rot;
    let corners = corner_skew(pair.d, side, rot);
    let fanouts = start.delta + goal.delta;
    let skew = lengths[0] - lengths[1];
    let coupled: f64 = centre.runs.iter().map(|(_, pts)| crate::octi::length(pts)).sum();
    let names = pair.nets.map(|n| board.net_name(n).to_string());
    let pitch_mm = nm_to_mm(2 * pair.d);
    let poses: Vec<Value> = [start, goal]
        .iter()
        .map(|p| json!({"at": mm(p.at), "layer": board.layers[p.layer].name, "heading_deg": p.dir * 45,
                        "positive_side": p.side}))
        .collect();
    let bumps_mm = bumped;
    Ok((json!({
        "success": true, "status": "found", "kind": "differential_pair", "router": "routing-engine.pair",
        "operations": operations,
        "routes": (0..2).map(|l| json!({"net": pair.nets[l], "net_name": names[l], "paths": paths[l],
            "metrics": {"length_mm": round6(lengths[l] / 1e6), "via_count": via_counts[l]}})).collect::<Vec<_>>(),
        "metrics": {"lengths_mm": [round6(lengths[0] / 1e6), round6(lengths[1] / 1e6)],
                    "skew_mm": round6(skew.abs() / 1e6), "via_counts": via_counts,
                    "coupled_length_mm": round6(coupled / 1e6), "body_via_pairs": centre.runs.len() - 1,
                    "bumps": bumps_kept},
        "skew_mm": round6(skew / 1e6),
        "skew_sources": {"corners_mm": round6(corners / 1e6), "fan_outs_mm": round6(fanouts / 1e6),
                         "bumps_mm": round6(if before[0] < before[1] { bumps_mm } else { -bumps_mm } / 1e6),
                         "net_turn_deg": rot as i32 * 45},
        // How a P/N order the ends disagree on was resolved: a U in the body, or fan-outs that
        // cross through vias.
        "inversion": if rot.abs() == 4 { "turn_back" } else if [start, goal].iter().any(|p| lanes_cross(p)) { "via_swap" } else { "none" },
        "spacing": {"target_mm": pitch_mm, "minimum_mm": pitch_mm, "maximum_mm": pitch_mm,
                    "measurement_scope": "coupled_body", "maximum_enforced": true},
        "poses": poses,
        "nets": pair.nets, "kind_detail": "two_stage",
    }), added))
}
