//! Meanders: length added to routed track by bumps on its straight segments.
//!
//! One placement loop serves the differential pair's skew tuning (`pair::tuning`, a 45-degree
//! trapezoid that keeps the lanes coupled) and single-ended length tuning (`tune`, a rectangular
//! bump with 45-degree chamfers on all four corners, twice the length per bump).  A bump is laid
//! on one segment, clear of the segment's ends by `margin`, bulging to the first side `outs`
//! offers where every corner segment is `clear` and no corner is `kept_off`.  Every corner is
//! octilinear and no corner is sharper than 90 degrees, so a meander never makes a right-angle
//! or acute junction at a pad (it stays `margin` away from the segment ends).

use crate::geom::{point_segment_dist, Nm, Pt};
use crate::octi::{heading, DIRS};

/// A routed connection's tracks: `(layer, polyline)` per run.
pub type Runs = Vec<(usize, Vec<Pt>)>;

/// Geometry is kept to whole multiples of this on both axes, so 45-degree segments stay exact
/// when coordinates are rounded to 0.1 um (as MCP responses are).
pub const QUANTUM: Nm = 100;

pub fn quantize(v: f64) -> Nm {
    (v / QUANTUM as f64).round() as Nm * QUANTUM
}

/// A bump's flanks.
#[derive(Clone, Copy)]
pub enum Flank {
    /// 45-degree flanks: adds `2 h (sqrt 2 - 1)` over `2 h + top` of segment.
    Diagonal,
    /// Flanks across the segment with a 45-degree chamfer of this size at each of the four
    /// corners: adds `2 h - (8 - 4 sqrt 2) c` over `4 c + top` of segment.
    Chamfered(Nm),
}

pub struct Meander<'a> {
    /// The tallest bump.
    pub max_h: Nm,
    /// The lowest bump worth placing.
    pub min_h: Nm,
    /// A bump's flat top, and the gap to the next bump.
    pub spacing: Nm,
    /// Distance kept from each end of the segment.
    pub margin: Nm,
    pub flank: Flank,
    /// Per heading, the unit outward normals to try, in order.
    pub outs: &'a dyn Fn(usize) -> Vec<Pt>,
    /// Whether a corner segment on a layer is legal.
    pub clear: &'a dyn Fn(usize, Pt, Pt) -> bool,
    /// Whether a corner (and the outward normal its bump bulges along) must stay off.
    pub kept_off: &'a dyn Fn(Pt, Pt) -> bool,
}

impl Meander<'_> {
    /// Length one bump of height `hb` adds, with chamfer `cb` (both in heading steps).
    fn gain(&self, hb: f64, cb: f64) -> f64 {
        match self.flank {
            Flank::Diagonal => 2.0 * (std::f64::consts::SQRT_2 - 1.0) * hb,
            Flank::Chamfered(_) => 2.0 * hb - (8.0 - 4.0 * std::f64::consts::SQRT_2) * cb,
        }
    }

    /// The height of the bump that adds `want` (nm).
    fn height_for(&self, want: f64) -> f64 {
        match self.flank {
            Flank::Diagonal => want / (2.0 * (std::f64::consts::SQRT_2 - 1.0)),
            Flank::Chamfered(c) => (want + (8.0 - 4.0 * std::f64::consts::SQRT_2) * c as f64) / 2.0,
        }
    }

    /// The lowest bump placed: `min_h`, and for a chamfered flank three chamfers.
    fn lowest(&self) -> Nm {
        match self.flank {
            Flank::Diagonal => self.min_h,
            Flank::Chamfered(c) => self.min_h.max(3 * c),
        }
    }
}

/// Bumps on `runs`' straight segments adding up to `need`.  Segments nearest `sources` (where
/// the length was lost) go first, each filled from its end nearest them, then the longest.
/// Returns the length added and the bumps placed.
pub fn bump(m: &Meander, runs: &mut Runs, need: f64, sources: &[Pt]) -> (f64, usize) {
    if m.max_h < m.lowest() {
        return (0.0, 0);
    }
    let near = |p: Pt| sources.iter().map(|&s| s.dist(p)).fold(f64::INFINITY, f64::min);
    // (run, index, heading, length, distance to the nearest source, filled from its far end).
    let mut segs: Vec<(usize, usize, usize, Nm, Nm, bool)> = vec![];
    for (r, (_, pts)) in runs.iter().enumerate() {
        for k in 0..pts.len().saturating_sub(1) {
            if let Some(h) = heading(pts[k], pts[k + 1]) {
                let dist = sources
                    .iter()
                    .map(|&s| point_segment_dist(s, pts[k], pts[k + 1]))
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
        // Whole quanta, so a diagonal bump's corners stay on the quantum grid.
        let steps = |v: f64| quantize(v / unit);
        let (a, u) = if reverse { (pts[k + 1], (-DIRS[h].0, -DIRS[h].1)) } else { (pts[k], DIRS[h]) };
        let len = (pts[k + 1].x - pts[k].x).abs().max((pts[k + 1].y - pts[k].y).abs());
        // Corners in segment order, whichever end the bumps were laid from.
        let along = |c: &Pt| (c.x - pts[k].x) * DIRS[h].0 + (c.y - pts[k].y) * DIRS[h].1;
        let (fb, mb) = (steps(m.spacing as f64).max(QUANTUM), steps(m.margin as f64) + QUANTUM);
        let cb = match m.flank {
            Flank::Diagonal => 0,
            Flank::Chamfered(c) => steps(c as f64).max(QUANTUM),
        };
        let mut inserted = vec![];
        let mut t = mb;
        loop {
            let want = m.height_for(remaining).min(m.max_h as f64);
            if want < m.lowest() as f64 {
                inserted.sort_by_key(along);
                plan.push((r, k, inserted));
                break 'segments;
            }
            let hb = steps(want)
                .min((m.max_h as f64 / unit) as Nm / QUANTUM * QUANTUM)
                .max(QUANTUM)
                .max(match m.flank {
                    Flank::Diagonal => QUANTUM,
                    Flank::Chamfered(_) => 3 * cb,
                });
            let width = match m.flank {
                Flank::Diagonal => 2 * hb + fb,
                Flank::Chamfered(_) => 4 * cb + fb,
            };
            if t + width + mb > len {
                break;
            }
            let fits = (m.outs)(h).into_iter().find_map(|out| {
                let at = |dt: Nm, up: Nm| Pt::new(a.x + u.0 * (t + dt) + out.x * up, a.y + u.1 * (t + dt) + out.y * up);
                let corners: Vec<Pt> = match m.flank {
                    Flank::Diagonal => vec![at(0, 0), at(hb, hb), at(hb + fb, hb), at(2 * hb + fb, 0)],
                    Flank::Chamfered(_) => vec![
                        at(0, 0), at(cb, cb), at(cb, hb - cb), at(2 * cb, hb),
                        at(2 * cb + fb, hb), at(3 * cb + fb, hb - cb), at(3 * cb + fb, cb), at(4 * cb + fb, 0),
                    ],
                };
                (corners.iter().all(|&c| !(m.kept_off)(c, out))
                    && corners.windows(2).all(|w| (m.clear)(layer, w[0], w[1])))
                .then_some(corners)
            });
            match fits {
                Some(corners) => {
                    inserted.extend_from_slice(&corners);
                    placed += 1;
                    remaining -= m.gain(hb as f64, cb as f64) * unit;
                    t += width + fb;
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
