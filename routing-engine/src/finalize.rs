//! `finalize`: the one path optimiser after a search, then the style gate.
//!
//! A routed connection is a list of runs (one layer each, vias at the joints).  Per run:
//! 1. **shorten**: replace a stretch between two vertices with a straight or one-corner
//!    octilinear connector when that is strictly cheaper under the cost model (`cost`), or as
//!    cheap with fewer corners, legal
//!    under `check_copper`'s rules, leaves no acute corner, and crosses no more pin-access
//!    corridors than the stretch it replaces;  a connection's two ends keep their junction
//!    with the tracks already ending there (`junction`).  With diagonals allowed a shortcut may
//!    leave a right angle only where `chamfer` can still cut it;
//! 2. **chamfer**: cut each remaining right angle with the largest legal 45-degree chamfer;
//! 3. **style gate** (`gate`): every segment octilinear, no acute corner, and (with diagonals
//!    allowed) no right angle, counting the junctions at the connection's ends with the tracks
//!    already ending there.  A right angle that fails it is re-routed locally first
//!    (`lattice::Connection::repair_corners`); what still fails fails the connection (fail
//!    closed), never ships.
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

    /// What a via at `p` costs the planes that will be poured around it (`cost.planes`).
    pub fn plane_via_cost(&self, p: Pt, via_size: Nm, layers: u64) -> i64 {
        if !self.cost.has_plane_prices() {
            return 0;
        }
        let mut bb = BBox::empty();
        bb.add(p);
        let bb = bb.inflate(crate::cost::PLANE_VIA_REACH + via_size);
        let mut near = self.session.near(&bb);
        near.extend(self.scene.copper.iter().filter(|c| c.bbox().overlaps(&bb)));
        crate::cost::plane_via_cost(self.cost, &near, self.net, p, via_size, layers)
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

/// The turn copper leaving a point along `out` makes against the tracks ending there (`dirs`:
/// the headings from the point into them), read as the corner `track -> point -> out`.
pub fn junction(dirs: &[usize], out: Option<usize>) -> usize {
    out.map_or(0, |h| dirs.iter().map(|&d| turn((d + 4) % 8, h)).max().unwrap_or(0))
}

/// The tracks already ending at a connection's first and at its last point (headings into them).
#[derive(Clone, Copy, Default)]
pub struct Ends<'a> {
    pub first: &'a [usize],
    pub last: &'a [usize],
}

/// The worst junction turn of `points` (one run) with `ends`.
fn end_turns(points: &[Pt], ends: Ends) -> usize {
    let n = points.len();
    if n < 2 {
        return 0;
    }
    let back = heading(points[n - 1], points[n - 2]);
    junction(ends.first, heading(points[0], points[1])).max(junction(ends.last, back))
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
    ends: Ends,
    stats: &mut Stats,
) {
    let most = if allow_diagonal { 1 } else { 2 };
    'outer: loop {
        let n = points.len();
        let mut before: Option<usize> = None;
        for i in 0..n.saturating_sub(2) {
            for j in (i + 2..n).rev() {
                let old = trace.path_cost(layer, &points[i..=j]);
                let corners = j - i - 1;
                for cand in connectors(points[i], points[j], allow_diagonal) {
                    let prev = (i > 0).then(|| points[i - 1]);
                    let next = (j + 1 < n).then(|| points[j + 1]);
                    let ends = Ends {
                        first: if i == 0 { ends.first } else { &[] },
                        last: if j + 1 == n { ends.last } else { &[] },
                    };
                    if joint_turns(prev, &cand, next) > 2 || end_turns(&cand, ends) > most {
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
                    let out = simplify(&out);
                    // A shortcut may leave a right angle for `chamfer`, never one it cannot cut
                    // (rec10 SD_D3: the L hugged a pad's clearance on the corner's inside).
                    if allow_diagonal
                        && uncut_right_angles(trace, layer, &out)
                            > *before.get_or_insert_with(|| uncut_right_angles(trace, layer, points))
                    {
                        continue;
                    }
                    *points = out;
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

/// Fold a sub-width jog of a connection's first run into the pad it leaves (`pad`, whose centre
/// is `points[0]`): the run before the jog shifts by the jog, so the track starts off centre
/// inside the pad instead of carrying a sliver KiCad reports dangling (rec8-rec10 CAN_L: a fan-out
/// on the pair's diagonal ended in a 0.03 mm flat onto its lane).  Only when the jog is no longer
/// than the pad's inscribed radius less the half-width (so the new start stays on copper for any
/// convex pad) and than the track's width (a wider jog is real copper, not a sliver), every
/// shifted segment stays legal and the turn after the jog stays within 45
/// degrees (the end junction with `out`, the heading the copper continues on, included).
/// A trapezoid or custom pad is never folded into: the engine holds only its bounding box, whose
/// inscribed radius may lie off the copper.
pub fn fold_jog_into_pad(trace: &Trace, layer: usize, pad: &crate::board::Pad, points: &mut Vec<Pt>, out: Option<usize>) {
    if matches!(pad.shape_name.as_str(), "trapezoid" | "custom") {
        return;
    }
    let room = (pad.size.0.min(pad.size.1) / 2 - trace.half_width).min(2 * trace.half_width);
    if points.len() < 3 || points[0] != pad.center || room <= 0 {
        return;
    }
    let Some(k) = (1..points.len() - 1).find(|&k| points[k].dist(points[k + 1]) <= room as f64) else {
        return;
    };
    let v = (points[k + 1].x - points[k].x, points[k + 1].y - points[k].y);
    let mut moved: Vec<Pt> = points[..=k].iter().map(|p| Pt::new(p.x + v.0, p.y + v.1)).collect();
    moved.extend_from_slice(&points[k + 2..]);
    let moved = simplify(&moved);
    let before = heading(points[k - 1], points[k]);
    let after = if k + 2 < points.len() { heading(points[k + 1], points[k + 2]) } else { out };
    let bends_ok = match (before, after) {
        (Some(a), Some(b)) => turn(a, b) <= 1,
        (Some(_), None) => true,
        _ => false,
    };
    if bends_ok && trace.path_ok(layer, &moved) {
        *points = moved;
    }
}

/// The right angles of `points` that `chamfer` leaves.
fn uncut_right_angles(trace: &Trace, layer: usize, points: &[Pt]) -> usize {
    let mut cut = points.to_vec();
    chamfer(trace, layer, &mut cut, &mut Stats::default());
    right_angles_at(&cut).len()
}

/// The interior vertices of `points` where it turns 90 degrees.
pub fn right_angles_at(points: &[Pt]) -> Vec<usize> {
    (1..points.len().saturating_sub(1))
        .filter(|&k| {
            matches!((heading(points[k - 1], points[k]), heading(points[k], points[k + 1])),
                     (Some(a), Some(b)) if turn(a, b) == 2)
        })
        .collect()
}

/// Count what the style gate refuses.
fn audit(points: &[Pt], allow_diagonal: bool, ends: Ends, stats: &mut Stats) {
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
    match end_turns(points, ends) {
        2 => stats.right_angles += 1,
        t if t >= 3 => stats.acute += 1,
        _ => {}
    }
}

/// Optimise `runs` in place and gate the result; `Err` names the style failure.  `ends` are the
/// tracks already ending at the first run's first and the last run's last point.
pub fn finalize(
    trace: &Trace,
    runs: &mut [Run],
    allow_diagonal: bool,
    ends: Ends,
) -> Result<Stats, (String, Stats)> {
    let mut stats = Stats::default();
    let last = runs.len().saturating_sub(1);
    for (k, run) in runs.iter_mut().enumerate() {
        let ends = Ends {
            first: if k == 0 { ends.first } else { &[] },
            last: if k == last { ends.last } else { &[] },
        };
        run.points = simplify(&run.points);
        shorten(
            trace,
            run.layer,
            &mut run.points,
            allow_diagonal,
            ends,
            &mut stats,
        );
        if allow_diagonal {
            chamfer(trace, run.layer, &mut run.points, &mut stats);
        }
    }
    gate(runs, allow_diagonal, ends, stats)
}

/// The style gate over finished `runs` (`stats` carries the optimiser's counts).
pub fn gate(
    runs: &[Run],
    allow_diagonal: bool,
    ends: Ends,
    mut stats: Stats,
) -> Result<Stats, (String, Stats)> {
    let last = runs.len().saturating_sub(1);
    for (k, run) in runs.iter().enumerate() {
        let ends = Ends {
            first: if k == 0 { ends.first } else { &[] },
            last: if k == last { ends.last } else { &[] },
        };
        audit(&run.points, allow_diagonal, ends, &mut stats);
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::geom::mm_to_nm;

    fn pts(mm: &[[f64; 2]]) -> Vec<Pt> {
        mm.iter().map(|p| Pt::new(mm_to_nm(p[0]), mm_to_nm(p[1]))).collect()
    }

    #[test]
    fn audit_counts_a_right_angle_against_copper_already_at_the_ends() {
        // rec7: +3V3 landed on a kept track end, /SD_D0 on a via with a track leaving it; each
        // run alone bends only 45 degrees.
        for (run, end, track) in [
            ([[105.9969, 95.025], [105.9969, 93.1831], [106.9, 92.28]], [106.9, 92.28], [106.5, 91.88]),
            ([[128.8, 81.49], [128.8, 90.005], [129.2, 90.405]], [129.2, 90.405], [128.6, 91.005]),
        ] {
            let [end, track] = [pts(&[end])[0], pts(&[track])[0]];
            let dirs = [heading(end, track).unwrap()];
            let mut stats = Stats::default();
            audit(&pts(&run), true, Ends { first: &[], last: &dirs }, &mut stats);
            assert_eq!((stats.right_angles, stats.acute), (1, 0));
        }
    }
}
