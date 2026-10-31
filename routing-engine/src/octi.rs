//! Octilinear (0/45/90/135 degree) path helpers shared by the solvers and `finalize`.

use crate::geom::{Nm, Pt};

/// The eight headings, 45 degrees apart: index 0 is +x, then counter-clockwise in the board's
/// y-down frame as listed.
pub const DIRS: [(i64, i64); 8] = [
    (1, 0),
    (1, 1),
    (0, 1),
    (-1, 1),
    (-1, 0),
    (-1, -1),
    (0, -1),
    (1, -1),
];

/// The heading of `a -> b` when it is octilinear, else `None` (also for a zero vector).
pub fn heading(a: Pt, b: Pt) -> Option<usize> {
    let (dx, dy) = (b.x - a.x, b.y - a.y);
    if dx == 0 && dy == 0 {
        return None;
    }
    if dx != 0 && dy != 0 && dx.abs() != dy.abs() {
        return None;
    }
    DIRS.iter()
        .position(|&(ux, uy)| ux == dx.signum() && uy == dy.signum())
}

/// The turn between two headings in 45-degree units (0 straight on, 2 a right angle, 3 an acute
/// corner, 4 a reversal).
pub fn turn(a: usize, b: usize) -> usize {
    let d = (a as i64 - b as i64).unsigned_abs() as usize % 8;
    d.min(8 - d)
}

pub fn length(points: &[Pt]) -> f64 {
    points.windows(2).map(|w| w[0].dist(w[1])).sum()
}

/// The octilinear ways from `a` to `b` with at most one corner: the straight segment when the
/// vector is octilinear, else the two-segment shapes (diagonal first and axis first; with
/// `allow_diagonal` false, the two axis L shapes).
pub fn connectors(a: Pt, b: Pt, allow_diagonal: bool) -> Vec<Vec<Pt>> {
    let (dx, dy) = (b.x - a.x, b.y - a.y);
    if dx == 0 && dy == 0 {
        return vec![];
    }
    let straight = dx == 0 || dy == 0 || (allow_diagonal && dx.abs() == dy.abs());
    if straight {
        return vec![vec![a, b]];
    }
    if !allow_diagonal {
        return vec![vec![a, Pt::new(b.x, a.y), b], vec![a, Pt::new(a.x, b.y), b]];
    }
    let m: Nm = dx.abs().min(dy.abs());
    let diag = (dx.signum() * m, dy.signum() * m);
    vec![
        vec![a, Pt::new(a.x + diag.0, a.y + diag.1), b],
        vec![a, Pt::new(b.x - diag.0, b.y - diag.1), b],
    ]
}

/// `points` without repeated points and without vertices that continue straight on.
pub fn simplify(points: &[Pt]) -> Vec<Pt> {
    let mut out: Vec<Pt> = vec![];
    for &p in points {
        if out.last() == Some(&p) {
            continue;
        }
        if out.len() >= 2 {
            let (a, b) = (out[out.len() - 2], out[out.len() - 1]);
            if heading(a, b).is_some() && heading(a, b) == heading(b, p) {
                out.pop();
            }
        }
        out.push(p);
    }
    out
}
