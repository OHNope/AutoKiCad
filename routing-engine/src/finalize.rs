//! `finalize`: the one path optimiser after a search, then the style gate.
//!
//! A routed connection is a list of runs (one layer each, vias at the joints).  Per run:
//! 1. **shorten**: replace a stretch between two vertices with a straight or one-corner
//!    octilinear connector when that is strictly cheaper under the cost model (`cost`), or as
//!    cheap with fewer corners, legal
//!    under `check_copper`'s rules, leaves no acute corner, and crosses no more pin-access
//!    corridors than the stretch it replaces;
//! 2. **chamfer**: cut each remaining right angle with the largest legal 45-degree chamfer;
//! 3. **style gate**: every segment octilinear, no acute corner, and (with diagonals allowed)
//!    no right angle.  A failed gate fails the connection (fail closed), never ships.
//!
//! Endpoints and via positions stay where the search put them.

use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::cost::CostModel;
use crate::escape::Access;
use crate::geom::{BBox, Nm, Pt, Shape};
use crate::octi::{connectors, heading, simplify, turn, DIRS};

#[derive(Clone, Debug)]
pub struct Run {
    pub layer: usize,
    pub points: Vec<Pt>,
}

/// What a routed connection is checked as: its net and track half-width, against the board as
/// the `scene` (the net's accepted copper, removed objects) changes it, and other nets'
/// pin-access corridors (a hard one is an obstacle).
pub struct Trace<'a> {
    pub session: &'a Session,
    pub scene: &'a Scene,
    pub access: &'a Access,
    pub cost: &'a CostModel,
    pub net: i64,
    pub half_width: Nm,
    /// Segment prices already computed.
    pub prices: std::cell::RefCell<std::collections::HashMap<(usize, Pt, Pt), i64>>,
    /// In negotiation: the other nets' current copper (priced, not an obstacle) and the
    /// congestion each cell carries.
    pub shared: Option<&'a crate::negotiate::Shared<'a>>,
}

impl Trace<'_> {
    pub fn segment_ok(&self, layer: usize, a: Pt, b: Pt) -> bool {
        let x = Copper {
            kind: Kind::Track,
            object_id: String::new(),
            net: self.net,
            layers: 1 << layer,
            shape: Shape::capsule(a, b, self.half_width),
            hole: None,
            unplated: false,
            floor: 0,
        };
        !self.access.crossed(a, b).1 && !self.session.blocked(&x, self.scene)
    }

    pub fn path_ok(&self, layer: usize, points: &[Pt]) -> bool {
        points
            .windows(2)
            .all(|w| self.segment_ok(layer, w[0], w[1]))
    }

    /// The cost-model price of one segment (`cost::segment_cost`): board copper and the net's
    /// accepted copper around it.
    pub fn segment_cost(&self, layer: usize, a: Pt, b: Pt) -> i64 {
        let key = if a <= b { (layer, a, b) } else { (layer, b, a) };
        if let Some(&p) = self.prices.borrow().get(&key) {
            return p;
        }
        let p = self.price(layer, a, b);
        self.prices.borrow_mut().insert(key, p);
        p
    }

    fn price(&self, layer: usize, a: Pt, b: Pt) -> i64 {
        let clearance = self.session.rules.net_clearance(self.net);
        let mut bb = BBox::empty();
        bb.add(a);
        bb.add(b);
        let bb = bb.inflate(crate::cost::reach(self.cost, self.net, clearance) + self.half_width);
        let mut near = self.session.near(&bb);
        near.extend(self.scene.copper.iter().filter(|c| c.bbox().overlaps(&bb)));
        if let Some(shared) = self.shared {
            near.extend(shared.soft.near(&bb));
        }
        let rules = &self.session.rules;
        let base = crate::cost::segment_cost(
            self.cost,
            self.session.density(),
            &near,
            self.net,
            layer,
            a,
            b,
            self.half_width,
            |other| rules.pair_clearance(self.net, other),
        );
        match self.shared {
            Some(shared) => base + shared.segment(self, layer, a, b, base),
            None => base,
        }
    }

    /// What a via at `p` adds in negotiation: the congestion of every layer it occupies.
    pub fn via_congestion(&self, p: Pt, via_size: Nm, layers: u64) -> i64 {
        self.shared
            .map_or(0, |shared| shared.via(self, p, via_size, layers))
    }

    /// Price of a corner of `t` 45-degree units (`None`: never taken).
    pub fn corner(&self, t: usize) -> Option<i64> {
        let c = self.cost.of(self.net);
        match t {
            0 => Some(0),
            1 => Some(c.bend_45),
            2 => Some(c.bend_90),
            _ => None,
        }
    }

    /// The price of a polyline on one layer: its segments and corners.
    pub fn path_cost(&self, layer: usize, points: &[Pt]) -> i64 {
        let segments: i64 = points
            .windows(2)
            .map(|w| self.segment_cost(layer, w[0], w[1]))
            .sum();
        let headings: Vec<usize> = points
            .windows(2)
            .filter_map(|w| heading(w[0], w[1]))
            .collect();
        let corners: i64 = headings
            .windows(2)
            .map(|w| self.corner(turn(w[0], w[1])).unwrap_or(i64::MAX / 4))
            .sum();
        segments + corners
    }
}

#[derive(Default, Debug)]
pub struct Stats {
    pub shortcuts: usize,
    pub chamfers: usize,
    pub right_angles: usize,
    pub acute: usize,
    pub non_octilinear: usize,
}

/// The largest turn at the joints `prev -> a -> first` and `last -> b -> next`, where the
/// connector `points` replaces the stretch from `a` to `b`.
fn joint_turns(prev: Option<Pt>, points: &[Pt], next: Option<Pt>) -> usize {
    let mut worst = 0;
    let mut chain: Vec<Pt> = prev.into_iter().collect();
    chain.extend_from_slice(points);
    chain.extend(next);
    for w in chain.windows(3) {
        match (heading(w[0], w[1]), heading(w[1], w[2])) {
            (Some(a), Some(b)) => worst = worst.max(turn(a, b)),
            _ => return 8,
        }
    }
    worst
}

fn shorten(
    trace: &Trace,
    layer: usize,
    points: &mut Vec<Pt>,
    allow_diagonal: bool,
    stats: &mut Stats,
) {
    'outer: loop {
        let n = points.len();
        for i in 0..n.saturating_sub(2) {
            for j in (i + 2..n).rev() {
                let old = trace.path_cost(layer, &points[i..=j]);
                let corners = j - i - 1;
                for cand in connectors(points[i], points[j], allow_diagonal) {
                    let prev = (i > 0).then(|| points[i - 1]);
                    let next = (j + 1 < n).then(|| points[j + 1]);
                    if joint_turns(prev, &cand, next) > 2 {
                        continue;
                    }
                    let cost = trace.path_cost(layer, &cand);
                    let better = cost + 1_000 < old || (cost <= old && cand.len() - 2 < corners);
                    if !better
                        || trace.access.crossings(&cand) > trace.access.crossings(&points[i..=j])
                        || !trace.path_ok(layer, &cand)
                    {
                        continue;
                    }
                    let mut out = points[..i].to_vec();
                    out.extend_from_slice(&cand);
                    out.extend_from_slice(&points[j + 1..]);
                    *points = simplify(&out);
                    stats.shortcuts += 1;
                    continue 'outer;
                }
            }
        }
        return;
    }
}

/// Units of `a -> b` along its heading (nm along an axis, nm per axis on a diagonal).
fn units(a: Pt, b: Pt) -> Nm {
    (b.x - a.x).abs().max((b.y - a.y).abs())
}

fn chamfer(trace: &Trace, layer: usize, points: &mut Vec<Pt>, stats: &mut Stats) {
    let mut k = 1;
    while k + 1 < points.len() {
        let (a, b, c) = (points[k - 1], points[k], points[k + 1]);
        let (Some(d1), Some(d2)) = (heading(a, b), heading(b, c)) else {
            k += 1;
            continue;
        };
        if turn(d1, d2) != 2 {
            k += 1;
            continue;
        }
        // Leave half of a shared segment to the neighbouring corner.
        let room = |seg: Nm, end: bool| if end { seg } else { seg / 2 };
        let max = room(units(a, b), k - 1 == 0).min(room(units(b, c), k + 2 == points.len()));
        let (v1, v2) = (DIRS[d1], DIRS[d2]);
        let mut done = false;
        for step in [1.0, 0.75, 0.5, 0.35, 0.25, 0.15, 0.1] {
            let cut = (max as f64 * step) as Nm;
            if cut < 20_000 {
                break;
            }
            let p = Pt::new(b.x - v1.0 * cut, b.y - v1.1 * cut);
            let q = Pt::new(b.x + v2.0 * cut, b.y + v2.1 * cut);
            if trace.segment_ok(layer, p, q) {
                points.splice(k..=k, [p, q]);
                *points = simplify(points);
                stats.chamfers += 1;
                done = true;
                break;
            }
        }
        k += if done { 2 } else { 1 };
    }
}

/// Count what the style gate refuses.
fn audit(points: &[Pt], allow_diagonal: bool, stats: &mut Stats) {
    for w in points.windows(2) {
        let h = heading(w[0], w[1]);
        if h.is_none() || (!allow_diagonal && h.is_some_and(|d| d % 2 == 1)) {
            stats.non_octilinear += 1;
        }
    }
    for w in points.windows(3) {
        if let (Some(a), Some(b)) = (heading(w[0], w[1]), heading(w[1], w[2])) {
            match turn(a, b) {
                2 => stats.right_angles += 1,
                t if t >= 3 => stats.acute += 1,
                _ => {}
            }
        }
    }
}

/// Optimise `runs` in place and gate the result; `Err` names the style failure.
pub fn finalize(
    trace: &Trace,
    runs: &mut [Run],
    allow_diagonal: bool,
) -> Result<Stats, (String, Stats)> {
    let mut stats = Stats::default();
    for run in runs.iter_mut() {
        run.points = simplify(&run.points);
        shorten(
            trace,
            run.layer,
            &mut run.points,
            allow_diagonal,
            &mut stats,
        );
        if allow_diagonal {
            chamfer(trace, run.layer, &mut run.points, &mut stats);
        }
        audit(&run.points, allow_diagonal, &mut stats);
    }
    let failed =
        stats.non_octilinear > 0 || stats.acute > 0 || (allow_diagonal && stats.right_angles > 0);
    if failed {
        let reason = format!(
            "style gate: {} right angle(s), {} acute corner(s), {} non-octilinear segment(s) remain after finalize",
            stats.right_angles, stats.acute, stats.non_octilinear
        );
        return Err((reason, stats));
    }
    Ok(stats)
}
