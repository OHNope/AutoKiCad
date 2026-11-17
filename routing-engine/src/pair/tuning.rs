//! Skew: the per-corner prediction and the bump tuning that adds length to the short lane.

use super::*;
use crate::meander::{self, Flank, Meander};

/// Body skew (positive minus negative lane) of `rot` 45-degree turns with the positive lane on
/// `side` (+1 left): each lane is `2 d tan(22.5°)` off the centreline, so the inner lane is
/// `4 d tan(22.5°)` shorter than the outer.
pub(super) fn corner_skew(d: Nm, side: i8, rot: i8) -> f64 {
    -(side as f64) * 4.0 * d as f64 * (std::f64::consts::PI / 8.0).tan() * rot as f64
}

/// Skew tuning (bumps, user decision 2026-10-12): 45-degree trapezoid bumps (`meander`) on lane
/// `lane`'s straight segments in `runs`, adding up to `need`: no taller than `max_h`, bulging to
/// the first of `outs(heading)` where the bump is clear of `scene` and none of its corners is
/// `kept_off`.  A bump's top and the gap to the next one are `BUMP_SPACING_WIDTHS` track widths,
/// and a pass whose `max_h` is below one track width places nothing (a lower bump is a sawtooth
/// that breaks the coupling, not a meander).  Returns the length added and the bumps placed.
#[allow(clippy::too_many_arguments)]
pub(super) fn bump(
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
    if max_h < MIN_BUMP.max(2 * pair.hw) {
        return (0.0, 0);
    }
    let clear = |layer: usize, a: Pt, b: Pt| pair.lane_clear(lane, layer, a, b, scene);
    let m = Meander {
        max_h,
        min_h: MIN_BUMP,
        spacing: BUMP_SPACING_WIDTHS * 2 * pair.hw,
        margin: pair.d + pair.hw,
        flank: Flank::Diagonal,
        outs,
        clear: &clear,
        kept_off,
    };
    meander::bump(&m, runs, need, sources)
}

/// Skew below this is left alone, whatever `skew_limit` allows.
pub(super) const TUNE_TOLERANCE: Nm = 10_000;
/// A bump's flat top and the gap between neighbouring bumps, in track widths.
pub(super) const BUMP_SPACING_WIDTHS: Nm = 3;
/// The lowest bump worth placing.
pub(super) const MIN_BUMP: Nm = 20_000;
/// A fan-out's bumps (no partner to stay coupled to) may be this many gaps tall.
pub(super) const FAN_BUMP_GAPS: Nm = 4;
/// The tallest body bump, in gaps, when bumps within the coupling window fall short.
pub(super) const TALL_BUMP_GAPS: Nm = 2;

/// The skew a pair may keep untuned: `skew_limit`, never below `TUNE_TOLERANCE`.
pub(super) fn skew_budget(pair: &Pair) -> f64 {
    TUNE_TOLERANCE.max(pair.skew_limit) as f64
}

/// Where lane `short` lost length to its partner: its body corners on the inside of a turn, and
/// the body ends whose fan-out is the shorter of the two.
pub(super) fn skew_sources(pair: &Pair, lanes: &Lanes, short: usize, side: i8) -> Vec<Pt> {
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
pub(super) fn tune(pair: &Pair, plain: &Lanes, skew: f64, side: i8) -> Vec<(Lanes, f64, usize)> {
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
