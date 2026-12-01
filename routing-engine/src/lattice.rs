//! One connection: from a pad (or any copper of its component, `sources`) to any copper of a
//! target set.
//!
//! 1. **clean shapes** first: straight, one-corner (L) and two-corner (Z) octilinear shapes
//!    from the start points (the start pad's centre, source pad and via centres, source track
//!    ends) to the nearest point targets (pad and via centres, track ends) on a layer both
//!    reach, and a straight perpendicular drop onto a target track.  Copper meets the tracks
//!    already ending at a via or track end straight on or at 135 degrees (`Target::meets`).
//!    A shape never crosses
//!    another net's pin-access corridor.  The cheapest one is final when its price is within
//!    `CLEAN_SLACK` of its length; otherwise the lattice route competes with it.
//! 2. **lattice search** otherwise: A* (`search`) over an octilinear lattice whose origin is
//!    the start pad's centre (the pad is left straight along its own axes); other sources
//!    reach the lattice by a connector or a perpendicular T, as targets are left.  A target is
//!    entered with a straight or one-corner connector to a pad or via centre, or a
//!    perpendicular T onto a track (junctions as for clean shapes).  Every step is priced by the cost
//!    model (`cost`, through `Trace::segment_cost`).  States carry the heading and the vias used:
//!    no acute corner, corners priced per role, the k-th via at the role's k-th price (none past
//!    its cap), nodes inside another net's pin-access corridor cost `STEP_WEIGHT` steps.  When the lattice
//!    is exhausted the pitch halves (down to `min_grid`) before the verdict is `geometry`;
//!    budget and deadline stops are reported as such.
//! 3. **finalize** (`finalize`): shortcuts, chamfers, the style gate.
//!
//! Every legality question goes to `Session::blocked`, the rules of `check_copper`.

mod channel_detail;

use crate::board::ViaType;
use crate::copper::{Copper, Kind};
use crate::escape::STEP_WEIGHT;
use crate::finalize::{finalize, gate, junction, right_angles_at, Ends, Run, Stats, Trace};
use crate::geom::{point_segment_dist, BBox, Nm, Pt, Shape};
use crate::octi::{connectors, heading, simplify, turn, DIRS};
use crate::search::{astar, Deadline, Space, Stop};
use std::collections::HashMap;

/// Heading markers: at the start pad's centre and just after a via.
const AT_START: u8 = 8;
const AFTER_VIA: u8 = 9;

/// Copper a connection may end on: a pad or via centre (`a == b`) or a track segment.
#[derive(Clone, Debug)]
pub struct Target {
    pub layers: u64,
    pub a: Pt,
    pub b: Pt,
    /// How far the copper reaches around a point target (entry search radius).
    pub reach: Nm,
    /// What the connection lands on, for reports (`pad`, `via`, `track`).
    pub kind: &'static str,
    pub object: String,
    /// At a via or track end: `(layer, heading into the track)` for every track of the net
    /// ending at this point.
    pub dirs: Vec<(usize, usize)>,
}

impl Target {
    pub fn is_point(&self) -> bool {
        self.a == self.b
    }

    fn dirs_on(&self, layer: usize) -> Vec<usize> {
        self.dirs
            .iter()
            .filter(|(l, _)| *l == layer)
            .map(|(_, d)| *d)
            .collect()
    }

    /// Whether copper leaving this point along `out` on `layer` meets every track ending here
    /// straight on or at 135 degrees (also at a right angle without diagonals): a junction with
    /// copper already there is a corner no chamfer can cut.
    fn meets(&self, layer: usize, out: Option<usize>, allow_diagonal: bool) -> bool {
        junction(&self.dirs_on(layer), out) <= if allow_diagonal { 1 } else { 2 }
    }

    fn dist(&self, p: Pt) -> f64 {
        point_segment_dist(p, self.a, self.b)
    }
}

pub struct Connection<'a> {
    pub trace: Trace<'a>,
    pub start: Pt,
    pub start_layers: u64,
    /// The start component's copper the connection may also leave from (pads, vias, track
    /// ends, or a T off a track); the start pad among them is skipped.
    pub sources: &'a [Target],
    pub targets: &'a [Target],
    pub layers: Vec<usize>,
    pub allow_vias: bool,
    pub allow_diagonal: bool,
    pub via: (Nm, Nm),
    pub via_type: ViaType,
    pub grid: Nm,
    pub min_grid: Nm,
    pub budget: usize,
    pub deadline: Deadline,
    /// Bounds the lattice to this box (with the board), e.g. a pair's fan-out region.
    pub window: Option<BBox>,
    /// Headings from the start point into tracks already ending there: the first step meets
    /// them as a track end is met (`junction`).  Empty off a pad.
    pub start_dirs: &'a [usize],
    /// The largest turn a step may make, in 45-degree units: 2 (a right angle, priced) for a
    /// route, 1 for a corner repair.
    pub max_turn: usize,
    /// Whether a right angle the style gate refuses is re-routed locally (`repair_corners`)
    /// before the connection fails.
    pub repair: bool,
}

pub struct Attempt {
    pub grid: Nm,
    pub stop: Stop,
    pub expanded: usize,
}

const HEURISTIC_WEIGHT: f64 = 1.2;
/// How far a straight stub out of the start pad is checked as one segment.
const STUB_REACH: Nm = 2_000_000;
/// A clean shape is final when its price is within this factor of its length.
const CLEAN_SLACK: f64 = 1.15;
/// A corner repair replaces at most this many vertices on either side of the corner.
const REPAIR_MAX_SPAN: usize = 4;
/// How far a corner repair's window reaches beyond the stretch it replaces (at least 8 pitches).
const REPAIR_MARGIN: Nm = 1_000_000;
/// At most this many corners of one run are repaired.
const REPAIR_MAX_CORNERS: usize = 8;
/// Expansion budget of one corner repair.
const REPAIR_BUDGET: usize = 60_000;

#[derive(Clone)]
pub struct Found {
    pub runs: Vec<Run>,
    pub shape: &'static str,
    pub cost: i64,
    /// The target the connection ends on.
    pub target: usize,
    /// The source it leaves from (`None`: the start pad).
    pub source: Option<usize>,
    pub right_angles: usize,
    /// Right angles the style gate refused that a local re-route removed.
    pub repaired_corners: usize,
}

pub enum Outcome {
    Found(Found, Vec<Attempt>),
    Failed {
        stop: Stop,
        attempts: Vec<Attempt>,
        reason: String,
    },
}

/// Where a perpendicular from `p` along heading `d` meets segment `a b` (inside it, `margin`
/// away from both ends), if it does.
fn drop_onto(p: Pt, d: usize, a: Pt, b: Pt, margin: Nm) -> Option<Pt> {
    let (dx, dy) = DIRS[d];
    let (sx, sy) = ((b.x - a.x) as i128, (b.y - a.y) as i128);
    let den = dx as i128 * sy - dy as i128 * sx;
    if den == 0 {
        return None;
    }
    let (ax, ay) = ((a.x - p.x) as i128, (a.y - p.y) as i128);
    let t_num = ax * sy - ay * sx;
    if (t_num < 0) != (den < 0) && t_num != 0 {
        return None; // behind p
    }
    let t = (t_num as f64 / den as f64).round() as Nm;
    let q = Pt::new(p.x + dx * t, p.y + dy * t);
    let len = a.dist(b);
    let along = ((q.x - a.x) as f64 * sx as f64 + (q.y - a.y) as f64 * sy as f64) / len.max(1.0);
    (along >= margin as f64 && along <= len - margin as f64 && point_segment_dist(q, a, b) <= 2.0)
        .then_some(q)
}

fn last_heading(points: &[Pt]) -> Option<usize> {
    let n = points.len();
    (n > 1)
        .then(|| heading(points[n - 2], points[n - 1]))
        .flatten()
}

/// The heading back out of a path's end (from its last point to the one before).
fn back_heading(points: &[Pt]) -> Option<usize> {
    let n = points.len();
    (n > 1)
        .then(|| heading(points[n - 1], points[n - 2]))
        .flatten()
}

fn first_heading(points: &[Pt]) -> Option<usize> {
    (points.len() > 1)
        .then(|| heading(points[0], points[1]))
        .flatten()
}

impl Connection<'_> {
    /// Ways into target `t` from `p` on `layer`: `(points, cost)`.
    fn entries_to(&self, t: &Target, p: Pt, layer: usize, out: &mut Vec<(Vec<Pt>, i64)>) {
        if t.layers & (1 << layer) == 0 {
            return;
        }
        if t.is_point() {
            if p == t.a {
                out.push((vec![p], 0));
                return;
            }
            for points in connectors(p, t.a, self.allow_diagonal) {
                if t.meets(layer, back_heading(&points), self.allow_diagonal)
                    && self.trace.path_ok(layer, &points)
                {
                    let cost = self.trace.path_cost(layer, &points);
                    out.push((points, cost));
                }
            }
            return;
        }
        if t.dist(p) <= 1.0 {
            out.push((vec![p], 0));
            return;
        }
        let Some(h) = heading(t.a, t.b) else { return };
        for d in [(h + 2) % 8, (h + 6) % 8] {
            if !self.allow_diagonal && d % 2 == 1 {
                continue;
            }
            if let Some(q) = drop_onto(p, d, t.a, t.b, self.trace.half_width) {
                if self.trace.segment_ok(layer, p, q) {
                    out.push((vec![p, q], self.trace.segment_cost(layer, p, q)));
                }
            }
        }
    }

    fn nearest(&self, p: Pt) -> f64 {
        self.targets
            .iter()
            .map(|t| t.dist(p))
            .fold(f64::INFINITY, f64::min)
    }

    /// The points a connection may leave from: the start pad, then the point sources (pads,
    /// vias, track ends) with their index.
    fn start_points(&self) -> Vec<(Pt, u64, Option<usize>)> {
        let mut out = vec![(self.start, self.start_layers, None)];
        for (si, src) in self.sources.iter().enumerate() {
            if src.is_point() && src.a != self.start {
                out.push((src.a, src.layers, Some(si)));
            }
        }
        out
    }

    /// The tracks already ending where the connection starts (`source`) and ends (`target`),
    /// on the layers of its first and last run.
    fn ends(&self, found: &Found) -> (Vec<usize>, Vec<usize>) {
        let first = match (found.source, found.runs.first()) {
            (Some(si), Some(run)) => self.sources[si].dirs_on(run.layer),
            _ => vec![],
        };
        let last = found
            .runs
            .last()
            .map_or(vec![], |run| self.targets[found.target].dirs_on(run.layer));
        (first, last)
    }

    /// Clean shapes from the start points to the nearest point targets and drops onto target
    /// tracks.
    fn clean_shape(&self) -> Option<Found> {
        let starts = self.start_points();
        let lb = starts
            .iter()
            .map(|st| self.nearest(st.0))
            .fold(f64::INFINITY, f64::min);
        let mut best: Option<Found> = None;
        for &(s, start_layers, source) in &starts {
            let shared: Vec<usize> = self
                .layers
                .iter()
                .copied()
                .filter(|l| start_layers & (1 << l) != 0)
                .collect();
            for (ti, t) in self.targets.iter().enumerate() {
                if t.dist(s) > lb + 500_000.0 {
                    continue;
                }
                let mut shapes: Vec<(&'static str, Vec<Pt>)> = vec![];
                if t.is_point() {
                    shapes.extend(
                        connectors(s, t.a, self.allow_diagonal)
                            .into_iter()
                            .map(|c| (if c.len() == 2 { "straight" } else { "L" }, c)),
                    );
                    shapes.extend(
                        z_shapes(s, t.a, self.allow_diagonal)
                            .into_iter()
                            .map(|c| ("Z", c)),
                    );
                } else if let Some(h) = heading(t.a, t.b) {
                    for d in [(h + 2) % 8, (h + 6) % 8] {
                        if let Some(q) = drop_onto(s, d, t.a, t.b, self.trace.half_width) {
                            shapes.push(("T", vec![s, q]));
                        }
                    }
                }
                for &layer in shared.iter().filter(|l| t.layers & (1 << *l) != 0) {
                    for (kind, points) in &shapes {
                        let leaves = source.is_none_or(|si| {
                            self.sources[si].meets(layer, first_heading(points), self.allow_diagonal)
                        });
                        if !leaves
                            || !t.meets(layer, back_heading(points), self.allow_diagonal)
                            || self.trace.access.crossings(points) > 0
                            || !self.trace.path_ok(layer, points)
                        {
                            continue;
                        }
                        let cost = self.trace.path_cost(layer, points);
                        if best.as_ref().is_none_or(|b| cost < b.cost) {
                            best = Some(Found {
                                runs: vec![Run {
                                    layer,
                                    points: points.clone(),
                                }],
                                shape: kind,
                                cost,
                                target: ti,
                                source,
                                right_angles: 0,
                                repaired_corners: 0,
                            });
                        }
                        break;
                    }
                }
            }
        }
        best
    }

    /// Route the connection; the runs are finalized.
    pub fn solve(&self) -> Outcome {
        let mut attempts = vec![];
        // A clean shape whose price is (nearly) its length is final; one that pays for crowding,
        // direction or interference is only a candidate against the lattice route.
        let clean = self.clean_shape();
        let settled = clean.as_ref().is_some_and(|c| {
            let len: f64 = c.runs.iter().map(|r| crate::octi::length(&r.points)).sum();
            (c.cost as f64)
                <= len * CLEAN_SLACK + self.trace.cost.of(self.trace.net).bend_45 as f64 * 2.0
        });
        if !settled && self.trace.shared.is_none_or(|shared| shared.first_round) {
            if let Some(waypoints) = self.channel_shape() {
                if let outcome @ Outcome::Found(_, _) = self.finish(waypoints, vec![]) {
                    return outcome;
                }
            }
        }
        let mut found = if settled { clean.clone() } else { None };
        let mut grid = self.grid;
        while found.is_none() {
            let mut lattice = Lattice::new(self, grid);
            let starts = lattice.starts();
            let outcome = astar(&mut lattice, &starts, self.budget, self.deadline);
            attempts.push(Attempt {
                grid,
                stop: outcome.stop,
                expanded: outcome.expanded,
            });
            match outcome.stop {
                Stop::Found => {
                    let states = &outcome.path[..outcome.path.len() - 1];
                    let (runs, target, source) = lattice.runs_of(states);
                    let routed = Found {
                        runs,
                        shape: "lattice",
                        cost: outcome.cost,
                        target,
                        source,
                        right_angles: 0,
                        repaired_corners: 0,
                    };
                    found = Some(match clean.clone() {
                        Some(c) if c.cost <= routed.cost => c,
                        _ => routed,
                    });
                }
                Stop::Exhausted if grid / 2 >= self.min_grid && !self.deadline.passed() => {
                    grid /= 2
                }
                stop if clean.is_some() => {
                    let _ = stop;
                    found = clean.clone();
                }
                stop => {
                    let reason = match stop {
                        Stop::Exhausted => format!(
                            "no legal path at any lattice pitch down to {} mm",
                            crate::geom::nm_to_mm(grid)
                        ),
                        Stop::Budget => format!("expansion budget {} spent", self.budget),
                        _ => "deadline reached".to_string(),
                    };
                    return Outcome::Failed {
                        stop,
                        attempts,
                        reason,
                    };
                }
            }
        }
        self.finish(found.expect("found"), attempts)
    }

    fn finish(&self, mut found: Found, attempts: Vec<Attempt>) -> Outcome {
        let (first, last) = self.ends(&found);
        let ends = Ends {
            first: &first,
            last: &last,
        };
        let failed = match finalize(&self.trace, &mut found.runs, self.allow_diagonal, ends) {
            Ok(stats) => {
                found.right_angles = stats.right_angles;
                return Outcome::Found(found, attempts);
            }
            Err(failed) => failed,
        };
        // Only right angles are repairable; one local re-route per corner, never the whole
        // connection again.
        let (reason, stats) = failed;
        if self.repair && self.allow_diagonal && stats.acute == 0 && stats.non_octilinear == 0 {
            if let Some(repaired) = self.repair_corners(&mut found.runs, ends) {
                if gate(&found.runs, true, ends, Stats::default()).is_ok() {
                    found.repaired_corners = repaired;
                    return Outcome::Found(found, attempts);
                }
            }
        }
        Outcome::Failed {
            stop: Stop::Found,
            attempts,
            reason,
        }
    }

    /// The right angles of run `k` the gate refuses: interior vertices, and its first or last
    /// point where it meets the tracks already ending there (`ends`) at 90 degrees.
    fn corners(runs: &[Run], k: usize, ends: Ends) -> Vec<usize> {
        let points = &runs[k].points;
        let n = points.len();
        let mut out = right_angles_at(points);
        if n >= 2 {
            if k == 0 && junction(ends.first, heading(points[0], points[1])) == 2 {
                out.insert(0, 0);
            }
            if k + 1 == runs.len() && junction(ends.last, heading(points[n - 1], points[n - 2])) == 2 {
                out.push(n - 1);
            }
        }
        out
    }

    /// Re-route each right angle `finalize` left by a lattice search over a small window around
    /// it that turns 45 degrees at most and meets the path on both sides (and the tracks at the
    /// connection's ends) at 45 degrees at most, widening the stretch it replaces a vertex at a
    /// time.  `Some(corners repaired)` when every corner went, `None` otherwise (the caller then
    /// fails the connection as before).
    fn repair_corners(&self, runs: &mut [Run], ends: Ends) -> Option<usize> {
        let mut repaired = 0;
        for k in 0..runs.len() {
            let last_run = k + 1 == runs.len();
            for _ in 0..REPAIR_MAX_CORNERS {
                let Some(&v) = Self::corners(runs, k, ends).first() else { break };
                let points = runs[k].points.clone();
                let n = points.len();
                let mut fixed = None;
                for w in 1..=REPAIR_MAX_SPAN {
                    let (i, j) = (v.saturating_sub(w), (v + w).min(n - 1));
                    let start_dirs: Vec<usize> = if i > 0 {
                        heading(points[i], points[i - 1]).into_iter().collect()
                    } else if k == 0 {
                        ends.first.to_vec()
                    } else {
                        vec![]
                    };
                    let end_dirs: Vec<usize> = if j + 1 < n {
                        heading(points[j], points[j + 1]).into_iter().collect()
                    } else if last_run {
                        ends.last.to_vec()
                    } else {
                        vec![]
                    };
                    if let Some(sub) = self.reroute(runs[k].layer, &points[i..=j], &start_dirs, &end_dirs) {
                        let mut out = points[..i].to_vec();
                        out.extend_from_slice(&sub);
                        out.extend_from_slice(&points[j + 1..]);
                        fixed = Some(simplify(&out));
                        break;
                    }
                    if i == 0 && j == n - 1 {
                        break;
                    }
                }
                runs[k].points = fixed?;
                repaired += 1;
            }
            if !Self::corners(runs, k, ends).is_empty() {
                return None;
            }
        }
        Some(repaired)
    }

    /// A path on `layer` from `stretch`'s first to its last point inside a window around it, with
    /// no turn over 45 degrees and meeting `start_dirs` / `end_dirs` (headings from those points
    /// into the copper on either side) at 45 degrees at most.
    fn reroute(&self, layer: usize, stretch: &[Pt], start_dirs: &[usize], end_dirs: &[usize]) -> Option<Vec<Pt>> {
        let (a, b) = (stretch[0], *stretch.last()?);
        let mut window = BBox::empty();
        stretch.iter().for_each(|p| window.add(*p));
        let window = window.inflate(REPAIR_MARGIN.max(8 * self.grid));
        let target = [Target {
            layers: 1 << layer,
            a: b,
            b,
            reach: 0,
            kind: "track",
            object: String::new(),
            dirs: end_dirs.iter().map(|&d| (layer, d)).collect(),
        }];
        let conn = Connection {
            trace: Trace {
                session: self.trace.session,
                scene: self.trace.scene,
                access: self.trace.access,
                cost: self.trace.cost,
                net: self.trace.net,
                half_width: self.trace.half_width,
                prices: Default::default(),
                shared: self.trace.shared,
            },
            start: a,
            start_layers: 1 << layer,
            sources: &[],
            targets: &target,
            layers: vec![layer],
            allow_vias: false,
            allow_diagonal: true,
            via: self.via,
            via_type: self.via_type,
            grid: self.grid,
            min_grid: self.min_grid,
            budget: self.budget.min(REPAIR_BUDGET),
            deadline: self.deadline,
            window: Some(window),
            start_dirs,
            max_turn: 1,
            repair: false,
        };
        let mut grid = self.grid;
        loop {
            let mut lattice = Lattice::new(&conn, grid);
            let starts = lattice.starts();
            let outcome = astar(&mut lattice, &starts, conn.budget, conn.deadline);
            match outcome.stop {
                Stop::Found => {
                    let (runs, _, _) = lattice.runs_of(&outcome.path[..outcome.path.len() - 1]);
                    return runs.into_iter().next().map(|r| r.points);
                }
                Stop::Exhausted if grid / 2 >= self.min_grid && !self.deadline.passed() => grid /= 2,
                _ => return None,
            }
        }
    }
}

/// Two-corner shapes from `a` to `b` with the middle leg at several positions.
pub fn z_shapes(a: Pt, b: Pt, allow_diagonal: bool) -> Vec<Vec<Pt>> {
    let (dx, dy) = (b.x - a.x, b.y - a.y);
    let (sx, sy) = (dx.signum(), dy.signum());
    let (adx, ady) = (dx.abs(), dy.abs());
    let mut out = vec![];
    if dx == 0 || dy == 0 {
        return out;
    }
    for f in [0.5, 0.25, 0.75, 0.125, 0.375, 0.625, 0.875] {
        if allow_diagonal && adx != ady {
            if adx > ady {
                let u = ((adx - ady) as f64 * f) as Nm;
                out.push(vec![
                    a,
                    Pt::new(a.x + sx * u, a.y),
                    Pt::new(a.x + sx * (u + ady), b.y),
                    b,
                ]);
            } else {
                let v = ((ady - adx) as f64 * f) as Nm;
                out.push(vec![
                    a,
                    Pt::new(a.x, a.y + sy * v),
                    Pt::new(b.x, a.y + sy * (v + adx)),
                    b,
                ]);
            }
        } else if !allow_diagonal {
            let u = (dx as f64 * f) as Nm;
            out.push(vec![a, Pt::new(a.x + u, a.y), Pt::new(a.x + u, b.y), b]);
            let v = (dy as f64 * f) as Nm;
            out.push(vec![a, Pt::new(a.x, a.y + v), Pt::new(b.x, a.y + v), b]);
        }
    }
    out
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct St {
    i: i32,
    j: i32,
    layer: u8,
    heading: u8,
    /// Vias used so far (their price rises with the count).
    vias: u8,
}

const GOAL: St = St {
    i: i32::MIN,
    j: i32::MIN,
    layer: 0,
    heading: 0,
    vias: 0,
};

#[derive(Clone)]
struct Entry {
    points: Vec<Pt>,
    first: usize,
    cost: i64,
    target: usize,
}

struct Lattice<'c, 'a> {
    c: &'c Connection<'a>,
    grid: Nm,
    bounds: (i32, i32, i32, i32),
    reach: f64,
    /// Per undirected edge: its price when legal.
    edges: HashMap<(i32, i32, u8, u8), Option<i64>>,
    vias: HashMap<(i32, i32, u64), bool>,
    via_prices: HashMap<(i32, i32, u64), i64>,
    nodes: HashMap<(i32, i32), (i64, bool)>,
    near: HashMap<(i32, i32), f64>,
    entries: HashMap<(i32, i32, u8), Vec<Entry>>,
    /// Start states off the start pad: the path from the source copper to the node.
    prefix: HashMap<St, (Vec<Pt>, usize)>,
}

impl<'c, 'a> Lattice<'c, 'a> {
    fn new(c: &'c Connection<'a>, grid: Nm) -> Lattice<'c, 'a> {
        let reach = c
            .targets
            .iter()
            .filter(|t| t.is_point())
            .map(|t| t.reach)
            .max()
            .unwrap_or(0) as f64
            + 2.5 * grid as f64;
        Lattice {
            c,
            grid,
            bounds: bounds(c, grid),
            reach,
            edges: HashMap::new(),
            vias: HashMap::new(),
            via_prices: HashMap::new(),
            nodes: HashMap::new(),
            near: HashMap::new(),
            entries: HashMap::new(),
            prefix: HashMap::new(),
        }
    }

    /// Lattice nodes within `r` of segment `a b`.
    fn nodes_near(&self, a: Pt, b: Pt, r: f64) -> Vec<(i32, i32)> {
        let o = self.c.start;
        let g = self.grid as f64;
        let lo = |v: Nm, o: Nm| ((v - o) as f64 / g).floor() as i32 - 1;
        let hi = |v: Nm, o: Nm| ((v - o) as f64 / g).ceil() as i32 + 1;
        let mut out = vec![];
        for i in lo(a.x.min(b.x) - r as Nm, o.x)..=hi(a.x.max(b.x) + r as Nm, o.x) {
            for j in lo(a.y.min(b.y) - r as Nm, o.y)..=hi(a.y.max(b.y) + r as Nm, o.y) {
                if point_segment_dist(self.at(i, j), a, b) <= r {
                    out.push((i, j));
                }
            }
        }
        out
    }

    /// The search's start states: the start pad's node, and the nodes reached from every other
    /// source by a connector (pads, vias, track ends) or a perpendicular T (tracks).
    fn starts(&mut self) -> Vec<(St, i64)> {
        let c = self.c;
        let mut best: HashMap<St, (i64, Vec<Pt>, Option<usize>)> = HashMap::new();
        let mut put = |st: St, cost: i64, points: Vec<Pt>, source: Option<usize>| {
            if best.get(&st).is_none_or(|b| cost < b.0) {
                best.insert(st, (cost, points, source));
            }
        };
        for &l in c.layers.iter().filter(|l| c.start_layers & (1 << *l) != 0) {
            put(
                St {
                    i: 0,
                    j: 0,
                    layer: l as u8,
                    heading: AT_START,
                    vias: 0,
                },
                0,
                vec![],
                None,
            );
        }
        for (si, src) in c.sources.iter().enumerate() {
            if src.is_point() && src.a == c.start {
                continue;
            }
            for &l in c.layers.iter().filter(|l| src.layers & (1 << *l) != 0) {
                if src.is_point() {
                    for (i, j) in
                        self.nodes_near(src.a, src.a, src.reach as f64 + 2.5 * self.grid as f64)
                    {
                        let p = self.at(i, j);
                        if p == src.a {
                            // Off copper with tracks ending here, the first step must meet
                            // them: it leaves by a connector to a neighbouring node instead.
                            if src.dirs_on(l).is_empty() {
                                put(
                                    St {
                                        i,
                                        j,
                                        layer: l as u8,
                                        heading: AT_START,
                                        vias: 0,
                                    },
                                    0,
                                    vec![p],
                                    Some(si),
                                );
                            }
                            continue;
                        }
                        for points in connectors(src.a, p, c.allow_diagonal) {
                            let out = last_heading(&points);
                            if src.meets(l, first_heading(&points), c.allow_diagonal)
                                && c.trace.path_ok(l, &points)
                            {
                                let cost = c.trace.path_cost(l, &points);
                                put(
                                    St {
                                        i,
                                        j,
                                        layer: l as u8,
                                        heading: out.unwrap_or(0) as u8,
                                        vias: 0,
                                    },
                                    cost,
                                    points,
                                    Some(si),
                                );
                            }
                        }
                    }
                } else if let Some(h) = heading(src.a, src.b) {
                    for (i, j) in self.nodes_near(src.a, src.b, 3.0 * self.grid as f64) {
                        let p = self.at(i, j);
                        for d in [(h + 2) % 8, (h + 6) % 8] {
                            if !c.allow_diagonal && d % 2 == 1 {
                                continue;
                            }
                            let Some(q) = drop_onto(p, d, src.a, src.b, c.trace.half_width) else {
                                continue;
                            };
                            if q != p && c.trace.segment_ok(l, q, p) {
                                let cost = c.trace.segment_cost(l, q, p);
                                put(
                                    St {
                                        i,
                                        j,
                                        layer: l as u8,
                                        heading: ((d + 4) % 8) as u8,
                                        vias: 0,
                                    },
                                    cost,
                                    vec![q, p],
                                    Some(si),
                                );
                            }
                        }
                    }
                }
            }
        }
        let mut out: Vec<(St, i64)> = vec![];
        for (st, (cost, points, source)) in best {
            if let Some(si) = source {
                self.prefix.insert(st, (points, si));
            }
            out.push((st, cost));
        }
        out.sort_by_key(|(st, cost)| (*cost, st.i, st.j, st.layer, st.heading));
        out
    }

    fn at(&self, i: i32, j: i32) -> Pt {
        Pt::new(
            self.c.start.x + i as Nm * self.grid,
            self.c.start.y + j as Nm * self.grid,
        )
    }

    /// The price of the edge from node (i, j) along `d`, `None` when it is not legal.
    fn edge(&mut self, i: i32, j: i32, layer: u8, d: usize) -> Option<i64> {
        let (dx, dy) = DIRS[d];
        let key = if d < 4 {
            (i, j, layer, d as u8)
        } else {
            (i + dx as i32, j + dy as i32, layer, (d - 4) as u8)
        };
        if let Some(&cost) = self.edges.get(&key) {
            return cost;
        }
        let (a, b) = (self.at(i, j), self.at(i + dx as i32, j + dy as i32));
        let trace = &self.c.trace;
        let cost = trace
            .segment_ok(layer as usize, a, b)
            .then(|| trace.segment_cost(layer as usize, a, b));
        self.edges.insert(key, cost);
        cost
    }

    /// Whether a via occupying `layers` may stand on node `(i, j)`.
    fn via_ok(&mut self, i: i32, j: i32, layers: u64) -> bool {
        if let Some(&ok) = self.vias.get(&(i, j, layers)) {
            return ok;
        }
        let p = self.at(i, j);
        let session = self.c.trace.session;
        let x = Copper {
            kind: Kind::Via,
            object_id: String::new(),
            net: self.c.trace.net,
            layers,
            shape: Shape::circle(p, self.c.via.0 / 2),
            hole: Some(Shape::circle(p, self.c.via.1 / 2)),
            unplated: false,
            floor: 0,
        };
        let ok = !session.blocked(&x, self.c.trace.scene);
        self.vias.insert((i, j, layers), ok);
        ok
    }

    fn via_congestion(&mut self, i: i32, j: i32, layers: u64) -> i64 {
        if self.c.trace.shared.is_none() {
            return 0;
        }
        if let Some(&p) = self.via_prices.get(&(i, j, layers)) {
            return p;
        }
        let p = self
            .c
            .trace
            .via_congestion(self.at(i, j), self.c.via.0, layers);
        self.via_prices.insert((i, j, layers), p);
        p
    }

    /// `(corridor price, hard-blocked)` of standing on a node.
    fn node(&mut self, i: i32, j: i32) -> (i64, bool) {
        if let Some(&v) = self.nodes.get(&(i, j)) {
            return v;
        }
        let (soft, hard) = self.c.trace.access.at(self.at(i, j));
        let v = (soft * STEP_WEIGHT * self.grid, hard);
        self.nodes.insert((i, j), v);
        v
    }

    fn nearest(&mut self, i: i32, j: i32) -> f64 {
        if let Some(&d) = self.near.get(&(i, j)) {
            return d;
        }
        let d = self.c.nearest(self.at(i, j));
        self.near.insert((i, j), d);
        d
    }

    fn entries(&mut self, i: i32, j: i32, layer: u8) -> Vec<Entry> {
        if let Some(e) = self.entries.get(&(i, j, layer)) {
            return e.clone();
        }
        let p = self.at(i, j);
        let mut out = vec![];
        for (ti, t) in self.c.targets.iter().enumerate() {
            let limit = if t.is_point() {
                t.reach as f64 + 2.5 * self.grid as f64
            } else {
                3.0 * self.grid as f64
            };
            if t.dist(p) > limit {
                continue;
            }
            let mut ways = vec![];
            self.c.entries_to(t, p, layer as usize, &mut ways);
            for (points, cost) in ways {
                let first = if points.len() > 1 {
                    heading(points[0], points[1]).unwrap_or(usize::MAX)
                } else {
                    usize::MAX
                };
                out.push(Entry {
                    points,
                    first,
                    cost,
                    target: ti,
                });
            }
        }
        self.entries.insert((i, j, layer), out.clone());
        out
    }

    fn bend(&self, heading: u8, d: usize) -> Option<i64> {
        if heading < 8 && d < 8 {
            let t = turn(heading as usize, d);
            (t <= self.c.max_turn).then(|| self.c.trace.corner(t)).flatten()
        } else {
            Some(0)
        }
    }

    /// The price of stepping along `d` out of state `s`: its bend, or at the start point its
    /// junction with the tracks already ending there (`start_dirs`).
    fn leave(&self, s: St, d: usize) -> Option<i64> {
        if s.heading == AT_START && s.i == 0 && s.j == 0 && !self.c.start_dirs.is_empty() && d < 8 {
            let t = junction(self.c.start_dirs, Some(d));
            return (t <= self.c.max_turn).then(|| self.c.trace.corner(t)).flatten();
        }
        self.bend(s.heading, d)
    }

    /// The price of finishing state `s` by entry `e`, `None` when it may not: a zero-length
    /// entry is the arriving step itself, which must meet the tracks ending at the target.
    fn finish(&self, s: St, e: &Entry) -> Option<i64> {
        if e.points.len() == 1 && s.heading < 8 {
            let out = Some((s.heading as usize + 4) % 8);
            if !self.c.targets[e.target].meets(s.layer as usize, out, self.c.allow_diagonal) {
                return None;
            }
        }
        Some(e.cost + self.leave(s, e.first)?)
    }

    /// The runs of a lattice path (`states` from start to the node before GOAL) plus its entry
    /// and the source it left from.
    fn runs_of(&mut self, states: &[St]) -> (Vec<Run>, usize, Option<usize>) {
        let mut runs: Vec<Run> = vec![];
        for s in states {
            let p = self.at(s.i, s.j);
            match runs.last_mut() {
                Some(run) if run.layer == s.layer as usize => run.points.push(p),
                _ => runs.push(Run {
                    layer: s.layer as usize,
                    points: vec![p],
                }),
            }
        }
        let last = *states.last().expect("a path has a state");
        let best = self
            .entries(last.i, last.j, last.layer)
            .into_iter()
            .filter_map(|e| Some((self.finish(last, &e)?, e)))
            .min_by_key(|(cost, e)| (*cost, e.target))
            .expect("the goal move had an entry")
            .1;
        runs.last_mut()
            .expect("a run")
            .points
            .extend_from_slice(&best.points[1..]);
        let source = self.prefix.get(&states[0]).map(|(points, si)| {
            runs[0].points.splice(0..1, points.iter().copied());
            *si
        });
        (runs, best.target, source)
    }
}

impl Space for Lattice<'_, '_> {
    type State = St;

    fn successors(&mut self, s: St, out: &mut Vec<(St, i64)>) {
        if s == GOAL {
            return;
        }
        let dirs: &[usize] = if self.c.allow_diagonal {
            &[0, 1, 2, 3, 4, 5, 6, 7]
        } else {
            &[0, 2, 4, 6]
        };
        let (x0, y0, x1, y1) = self.bounds;
        for &d in dirs {
            let Some(bend) = self.leave(s, d) else {
                continue;
            };
            let (dx, dy) = DIRS[d];
            let (ni, nj) = (s.i + dx as i32, s.j + dy as i32);
            if ni < x0 || ni > x1 || nj < y0 || nj > y1 {
                continue;
            }
            let (price, hard) = self.node(ni, nj);
            if hard {
                continue;
            }
            let Some(step) = self.edge(s.i, s.j, s.layer, d) else {
                continue;
            };
            out.push((
                St {
                    i: ni,
                    j: nj,
                    layer: s.layer,
                    heading: d as u8,
                    vias: s.vias,
                },
                step + bend + price,
            ));
        }
        if s.heading == AT_START && s.i == 0 && s.j == 0 {
            // Straight out of the start pad, checked as the one segment it becomes: a
            // courtyard's local clearance rule holds for a whole track that touches the
            // courtyard (per object, as KiCad), so a walk checked step by step refuses stubs
            // the finished track passes.
            let start = self.at(0, 0);
            for &d in dirs {
                let Some(bend) = self.leave(s, d) else {
                    continue;
                };
                let (dx, dy) = DIRS[d];
                for k in 2..=(STUB_REACH / self.grid) as i32 {
                    let (ni, nj) = (dx as i32 * k, dy as i32 * k);
                    if ni < x0 || ni > x1 || nj < y0 || nj > y1 {
                        break;
                    }
                    let (price, hard) = self.node(ni, nj);
                    let (b, trace) = (self.at(ni, nj), &self.c.trace);
                    if hard || !trace.segment_ok(s.layer as usize, start, b) {
                        continue;
                    }
                    let cost = trace.segment_cost(s.layer as usize, start, b) + price + bend;
                    out.push((
                        St {
                            i: ni,
                            j: nj,
                            layer: s.layer,
                            heading: d as u8,
                            vias: 0,
                        },
                        cost,
                    ));
                }
            }
        }
        let via_price = self.c.trace.cost.of(self.c.trace.net).via(s.vias as usize);
        if let Some(via_price) = via_price
            .filter(|_| self.c.allow_vias && s.heading != AFTER_VIA && self.c.layers.len() > 1)
        {
            let board = &self.c.trace.session.board;
            for &l in &self.c.layers {
                if l as u8 == s.layer {
                    continue;
                }
                let Some((_, span)) = board.via_between(self.c.via_type, s.layer as usize, l)
                else {
                    continue;
                };
                if self.via_ok(s.i, s.j, span) {
                    let at = self.at(s.i, s.j);
                    let via_price = via_price + self.via_congestion(s.i, s.j, span)
                        + self.c.trace.plane_via_cost(at, self.c.via.0, span)
                        + crate::cost::reference_via_cost(self.c.trace.cost, self.c.trace.net, at, s.layer as usize, l);
                    out.push((
                        St {
                            i: s.i,
                            j: s.j,
                            layer: l as u8,
                            heading: AFTER_VIA,
                            vias: s.vias + 1,
                        },
                        via_price,
                    ));
                }
            }
        }
        if self.nearest(s.i, s.j) <= self.reach {
            for e in self.entries(s.i, s.j, s.layer) {
                if let Some(cost) = self.finish(s, &e) {
                    out.push((GOAL, cost));
                }
            }
        }
    }

    fn heuristic(&self, s: St) -> i64 {
        if s == GOAL {
            return 0;
        }
        // Straight-line distance to the nearest target, weighted: the cost model only adds to
        // length, so the plain distance leaves A* searching wide; `HEURISTIC_WEIGHT` bounds the
        // result to that factor of the cheapest route and `finalize` shortens what remains.
        let p = self.at(s.i, s.j);
        (self
            .near
            .get(&(s.i, s.j))
            .copied()
            .unwrap_or_else(|| self.c.nearest(p))
            * HEURISTIC_WEIGHT) as i64
    }

    fn is_goal(&self, s: St) -> bool {
        s == GOAL
    }
}

/// The lattice box: the board outline's box (or the copper's) in lattice units.
fn bounds(c: &Connection, grid: Nm) -> (i32, i32, i32, i32) {
    let session = c.trace.session;
    let mut b = BBox::empty();
    if session.board.outline.outer.len() >= 3 {
        session.board.outline.outer.iter().for_each(|p| b.add(*p));
    } else {
        for item in session.copper() {
            let cb = item.bbox();
            b.add(Pt::new(cb.x0, cb.y0));
            b.add(Pt::new(cb.x1, cb.y1));
        }
        b = b.inflate(5_000_000);
    }
    if let Some(w) = c.window {
        b = BBox {
            x0: b.x0.max(w.x0),
            y0: b.y0.max(w.y0),
            x1: b.x1.min(w.x1),
            y1: b.y1.min(w.y1),
        };
    }
    let o = c.start;
    let idx = |v: Nm, o: Nm| ((v - o) as f64 / grid as f64) as i32;
    (
        idx(b.x0, o.x) - 1,
        idx(b.y0, o.y) - 1,
        idx(b.x1, o.x) + 1,
        idx(b.y1, o.y) + 1,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::check::{Scene, Session};
    use crate::escape::Access;
    use crate::geom::mm_to_nm;
    use serde_json::json;

    fn pt(x: f64, y: f64) -> Pt {
        Pt::new(mm_to_nm(x), mm_to_nm(y))
    }

    /// A 40 mm square two-layer board with these `(id, net, centre, size)` F.Cu pads.
    fn session(pads: &[(&str, i64, [f64; 2], [f64; 2])]) -> (Session, crate::cost::CostModel) {
        let pads: Vec<serde_json::Value> = pads.iter().map(|(id, net, at, size)| {
            json!({"object_id": id, "footprint_id": format!("fp:{id}"), "reference": id, "number": "1",
                   "pad_type": "smd", "shape": "rect", "position": {"x_mm": at[0], "y_mm": at[1]},
                   "size": {"x_mm": size[0], "y_mm": size[1]}, "rotation_deg": 0.0, "layers": ["F.Cu"],
                   "net": net, "drill": null})
        }).collect();
        let graph = json!({"schema_version": "pcb_graph.v1", "source": {"sha256": "t"},
            "board": {"copper_layers": ["F.Cu", "B.Cu"],
                      "outline_geometry": {"outer": [{"x_mm": 0, "y_mm": 0}, {"x_mm": 40, "y_mm": 0},
                                                     {"x_mm": 40, "y_mm": 40}, {"x_mm": 0, "y_mm": 40}],
                                           "cutouts": [], "circular_cutouts": []}},
            "objects": {"nets": [], "footprints": [], "pads": pads,
                "tracks": [], "arcs": [], "vias": [], "zones": [], "keepouts": []}});
        let board = crate::board::Board::parse(&graph).unwrap();
        let rules = crate::rules::RuleSet::parse(
            &json!({"track_width_mm": 0.2, "clearance_mm": 0.2, "min_clearance_mm": 0.1,
                    "via_size_mm": 0.6, "via_drill_mm": 0.3, "min_hole_to_hole_mm": 0.25,
                    "min_hole_clearance_mm": 0.0, "edge_clearance_mm": 0.5, "zones_block": false,
                    "thermal_min_spokes": 2}),
            &board,
        )
        .unwrap();
        let cost = crate::cost::CostModel::parse(&serde_json::Value::Null, &board).unwrap();
        (Session::new(board, rules), cost)
    }

    fn trace<'a>(session: &'a Session, scene: &'a Scene, access: &'a Access, cost: &'a crate::cost::CostModel) -> Trace<'a> {
        Trace { session, scene, access, cost, net: 1, half_width: mm_to_nm(0.1), prices: Default::default(), shared: None }
    }

    #[test]
    fn a_sub_width_jog_onto_a_lane_folds_into_the_pad() {
        // rec10 CAN_L (env #259): the fan-out ran the pair's diagonal from U3's pad and ended in a
        // 0.0318 mm flat onto its lane, a sliver KiCad reports dangling.
        let (session, cost) = session(&[("U3.6", 1, [20.0625, 22.5], [1.5, 0.6])]);
        let (scene, access) = (Scene::default(), Access::empty());
        let t = trace(&session, &scene, &access, &cost);
        let mut points = vec![pt(20.0625, 22.5), pt(19.3534, 21.7909), pt(19.3216, 21.7909)];
        let lane = heading(pt(19.3216, 21.7909), pt(18.7875, 21.2568));
        crate::finalize::fold_jog_into_pad(&t, 0, &session.board.pads[0], &mut points, lane);
        assert_eq!(points, vec![pt(20.0307, 22.5), pt(19.3216, 21.7909)]);
        // A jog wider than the track is copper, not a sliver: it stays.
        let mut points = vec![pt(20.0625, 22.5), pt(19.0625, 21.5), pt(18.8, 21.5)];
        let kept = points.clone();
        crate::finalize::fold_jog_into_pad(&t, 0, &session.board.pads[0], &mut points, lane);
        assert_eq!(points, kept);
        // A custom pad's size is only its bounding box: the shifted start could leave the copper.
        let mut custom = session.board.pads[0].clone();
        custom.shape_name = "custom".into();
        let mut points = vec![pt(20.0625, 22.5), pt(19.3534, 21.7909), pt(19.3216, 21.7909)];
        let kept = points.clone();
        crate::finalize::fold_jog_into_pad(&t, 0, &custom, &mut points, lane);
        assert_eq!(points, kept);
    }

    #[test]
    fn a_right_angle_no_chamfer_cuts_is_rerouted_round_the_corner() {
        // The run turns 90 degrees 0.5 mm off an 8 mm pad's corner: a chamfer must cut less than
        // 0.58 mm and the smallest one tried is a tenth of the 12.5 mm legs (rec10 SD_D3 kind).
        let (session, cost) = session(&[("S", 1, [2.0, 5.5], [0.4, 0.4]), ("T", 1, [14.5, 18.0], [0.4, 0.4]),
                                         ("BLOCK", 2, [10.0, 10.0], [8.0, 8.0])]);
        let (scene, access) = (Scene::default(), Access::empty());
        let conn = Connection {
            trace: trace(&session, &scene, &access, &cost),
            start: pt(2.0, 5.5),
            start_layers: 1,
            sources: &[],
            targets: &[],
            layers: vec![0],
            allow_vias: false,
            allow_diagonal: true,
            via: (mm_to_nm(0.6), mm_to_nm(0.3)),
            via_type: ViaType::Through,
            grid: mm_to_nm(0.25),
            min_grid: mm_to_nm(0.0625),
            budget: 200_000,
            deadline: Deadline::after_ms(10_000.0, "test").unwrap(),
            window: None,
            start_dirs: &[],
            max_turn: 2,
            repair: true,
        };
        let mut runs = vec![Run { layer: 0, points: vec![pt(2.0, 5.5), pt(14.5, 5.5), pt(14.5, 18.0)] }];
        let ends = Ends::default();
        assert!(finalize(&conn.trace, &mut runs, true, ends).is_err(), "the chamfer must not fit");

        assert_eq!(conn.repair_corners(&mut runs, ends), Some(1));
        assert!(gate(&runs, true, ends, Stats::default()).is_ok());
        let points = &runs[0].points;
        assert_eq!((points[0], *points.last().unwrap()), (pt(2.0, 5.5), pt(14.5, 18.0)));
        assert!(conn.trace.path_ok(0, points), "{points:?}");
    }
}
