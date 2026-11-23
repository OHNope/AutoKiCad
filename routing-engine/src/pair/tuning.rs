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
/// that breaks the coupling, not a meander).  Bumps keep off the connector bodies the lane pays
/// for (`cost.connector_bodies`) when that adds as much (`off_bodies`).  Returns the length added
/// and the bumps placed.
#[allow(clippy::too_many_arguments)]
pub(super) fn bump(
    pair: &Pair,
    lane: usize,
    runs: &mut Runs,
    need: f64,
    max_h: Nm,
    outs: &dyn Fn(usize) -> Vec<Pt>,
    scene: &Scene,
    kept_off: &dyn Fn(Pt, Pt) -> bool,
    sources: &[Pt],
) -> (f64, usize) {
    if max_h < MIN_BUMP.max(2 * pair.hw) {
        return (0.0, 0);
    }
    let clear = |layer: usize, a: Pt, b: Pt| pair.lane_clear(lane, layer, a, b, scene);
    let place = |runs: &mut Runs, kept_off: &dyn Fn(Pt, Pt) -> bool| {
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
        let added = meander::bump(&m, runs, need, sources);
        (added.0, added)
    };
    off_bodies(pair, pair.nets[lane], runs, kept_off, place)
}

/// The tuners' side of the soft connector-body term: `place` with the corners also kept off the
/// bodies lane `net` pays for, when that adds no less than `place` without; else without.
/// Returns what the kept placement returned.
fn off_bodies<T>(pair: &Pair, net: i64, runs: &mut Runs, kept_off: &dyn Fn(Pt, Pt) -> bool,
                 place: impl Fn(&mut Runs, &dyn Fn(Pt, Pt) -> bool) -> (f64, T)) -> T {
    if !pair.cost.has_connector_bodies() {
        return place(runs, kept_off).1;
    }
    let mut off = runs.clone();
    let avoided = place(&mut off, &|c: Pt, out: Pt| kept_off(c, out) || pair.cost.pair_body_at(net, c));
    let mut free = runs.clone();
    let anyway = place(&mut free, kept_off);
    if avoided.0 + 1.0 >= anyway.0 {
        *runs = off;
        avoided.1
    } else {
        *runs = free;
        anyway.1
    }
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
    // Nor may a bump reach the short lane's own copper elsewhere (a body folded by length bumps
    // faces itself): no corner a track width and a clearance short of it, outward.  Touching
    // copper of one net would cut the bump's length off.
    let own = plain.copper(pair, short);
    let reach = (2 * pair.hw + pair.s.rules.net_clearance(pair.nets[short])) as f64;
    let folded = |c: Pt, out: Pt| {
        let k = reach / ((out.x * out.x + out.y * out.y) as f64).sqrt();
        let probe = Shape::circle(Pt::new(c.x + (out.x as f64 * k) as Nm, c.y + (out.y as f64 * k) as Nm), pair.hw);
        own.iter().any(|y| y.shape.dist(&probe) <= 0.0)
    };
    let mut lanes = plain.clone();
    let sources = skew_sources(pair, plain, short, side);
    let (mut added, mut placed) =
        bump(pair, short, &mut lanes.pieces[1][short], target, gap, &away, &scene, &folded, &sources);
    let mut out = vec![(lanes.clone(), added, placed)];
    if within(need - added) {
        return out;
    }
    for (piece, end) in [(0, 0), (2, 1)] {
        let pad = &pair.s.board.pads[pair.ends[end][short]];
        let on_pad = |c: Pt, out: Pt| pad.shape.dist(&Shape::circle(c, pair.d + pair.hw)) <= 0.0 || folded(c, out);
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
                         &away, &scene, &folded, &sources);
    out.push((lanes, added - body_added + more, placed - body_placed + n));
    out
}

/// Gap between the facing lanes of neighbouring coupled-bump flanks, in track widths.
pub(super) const COUPLED_GAP_WIDTHS: Nm = 3;
/// Bump counts tried past the fewest that could add the length.
const EXTRA_BUMP_COUNTS: usize = 6;
/// Heights tried from the tallest down to the lowest bump.
const HEIGHT_STEPS: usize = 8;
/// Length a lengthened body may fall short of its need and still count as adding it.
pub(super) const LENGTH_TOLERANCE: f64 = 50_000.0;

/// The pair's length target (`length_target_mm`): the lanes' mean length to land in `lo..=hi`
/// with coupled bumps no taller than `max_h`.
#[derive(Clone, Copy)]
pub struct LengthTarget {
    pub lo: Nm,
    pub hi: Nm,
    pub max_h: Nm,
    /// Room kept clear beyond every bump, for the pairs that route round this one afterwards.
    pub headroom: Nm,
}

/// What `lengthen` did: the length added to each lane and the bumps placed.
pub(super) struct Lengthened {
    pub(super) centre: Centre,
    pub(super) added: f64,
    pub(super) bumps: usize,
}

/// Match-group length (user decision 2026-11-17): coupled bumps on the body's centreline, both
/// lanes offset from it, so they add the same length to each lane and no skew (a bump's left
/// and right turns cancel, `corner_skew`).  A bump is a chamfered rectangle (`Flank::Chamfered`)
/// whose every segment is at least a turn long (a length below the lowest such bump's is one
/// 45-degree trapezoid, `Flank::Diagonal`), its facing flanks `COUPLED_GAP_WIDTHS` track
/// widths apart lane to lane, bulging first into the inside of the body's net turn (copper
/// there does not push the pairs nested outside) and else out.  Bumps of one height, the
/// fewest that add `need` first, so the last bump is never cut short.  The skew bumps (`tune`
/// runs on the lengthened lanes) go on the body the length bumps left straight, or with
/// `skew_room` on the bumps' flanks.  Returns the candidates, one per distinct placement over
/// a range of heights: those adding `need` first, fewest bumps first, then the longest of the
/// rest.
pub(super) fn lengthen(pair: &Pair, centre: &Centre, side: i8, rot: i8, need: f64, target: LengthTarget,
                       skew_room: bool) -> Vec<Lengthened> {
    let max_h = target.max_h;
    let chamfer = pair.turn_len;
    let width = 2 * pair.hw;
    let trim = (pair.d as f64 * (std::f64::consts::PI / 8.0).tan()).ceil() as Nm;
    // Flank centrelines `2 c + top` apart: the inner lanes `2 d + width` closer than that,
    // `COUPLED_GAP_WIDTHS` widths apart edge to edge; with `skew_room`, far enough apart for a
    // tall skew bump on each flank's inner lane (`tune`: its height, and the reach its corners
    // keep from the lane's own copper).
    let gap = 2 * pair.d - 2 * pair.hw;
    let edge = if skew_room {
        TALL_BUMP_GAPS * gap + 2 * width + pair.s.rules.net_clearance(pair.nets[0]) + 2 * QUANTUM
    } else {
        COUPLED_GAP_WIDTHS * width
    };
    let top = (2 * pair.d + width + edge - 2 * chamfer).max(pair.turn_len);
    let clear = |layer: usize, a: Pt, b: Pt| {
        let Some(h) = heading(a, b) else { return false };
        // Each lane's offset segment, stretched by the bend trim at both ends (an outer lane's
        // corner reaches past the centreline's).
        let (a, b) = (add(a, neg(along(h, trim))), add(b, along(h, trim)));
        pair.corridor_clear(layer, a, b, &pair.base)
            && (0..2).all(|lane| {
                let o = pair.offsets(h, side, pair.d)[lane];
                pair.lane_clear(lane, layer, add(a, o), add(b, o), &pair.base)
            })
    };
    // `target.headroom` round each corner, outward and to both sides (a pair passing over the
    // bump comes down beside it): no foreign copper within the pair's half width and its
    // clearance of the disk `headroom` out from the corner.
    let layers = pair.layers.iter().fold(0u64, |m, &l| m | 1 << l);
    let reach = pair.d + pair.hw + pair.s.rules.net_clearance(pair.nets[0]);
    let headroom = |c: Pt, out: Pt| {
        if target.headroom <= 0 {
            return false;
        }
        let k = target.headroom as f64 / ((out.x * out.x + out.y * out.y) as f64).sqrt();
        let at = Pt::new(c.x + (out.x as f64 * k) as Nm, c.y + (out.y as f64 * k) as Nm);
        pair.s.intrudes(&Shape::circle(at, target.headroom + reach), layers, &pair.nets, &pair.base)
    };
    let outs = |h: usize| {
        let left = off(h, 1);
        if rot < 0 { vec![neg(left), left] } else { vec![left, neg(left)] }
    };
    let gain = |h: f64| 2.0 * h - (8.0 - 4.0 * std::f64::consts::SQRT_2) * chamfer as f64;
    let lowest = 3 * chamfer;
    if max_h < lowest {
        return vec![];
    }
    let fewest = (need / gain(max_h as f64)).ceil().max(1.0) as usize;
    // The height whose `n` bumps add `need`.
    let height = |n: usize| {
        ((need / n as f64 + (8.0 - 4.0 * std::f64::consts::SQRT_2) * chamfer as f64) / 2.0).min(max_h as f64) as Nm
    };
    let place = |h: Nm, flank: Flank| {
        let at = |runs: &mut Runs, kept_off: &dyn Fn(Pt, Pt) -> bool| {
            let m = Meander {
                max_h: h,
                min_h: match flank {
                    Flank::Chamfered(_) => lowest,
                    Flank::Diagonal => chamfer,
                },
                spacing: top,
                margin: pair.d + pair.hw + pair.turn_len,
                flank,
                outs: &outs,
                clear: &clear,
                kept_off,
            };
            let (added, bumps) = meander::bump(&m, runs, need, &[]);
            (added, (added, bumps))
        };
        // Both lanes follow the centreline, so the positive lane's bodies stand for the pair's.
        let mut runs = centre.runs.clone();
        let (added, bumps) = off_bodies(pair, pair.nets[0], &mut runs, &headroom, at);
        Lengthened { centre: Centre { runs }, added, bumps }
    };
    let mut found: Vec<Lengthened> = vec![];
    // Less than the lowest chamfered bump adds: one 45-degree trapezoid, `2 h (sqrt 2 - 1)`.
    let trapezoid = (need / (2.0 * (std::f64::consts::SQRT_2 - 1.0))) as Nm;
    if height(1) < lowest && trapezoid <= max_h {
        let placed = place(trapezoid, Flank::Diagonal);
        if placed.bumps > 0 {
            found.push(placed);
        }
    }
    // The heights whose `n` bumps add `need`, and steps down from the tallest (the last bump
    // of a pass is cut to what is left, so a taller pass may place fewer, or fit elsewhere).
    let mut heights: Vec<Nm> = (fewest..fewest + EXTRA_BUMP_COUNTS).map(height).collect();
    heights.extend((0..HEIGHT_STEPS).map(|k| max_h - (max_h - lowest) * k as Nm / HEIGHT_STEPS as Nm));
    for h in heights.into_iter().filter(|&h| h >= lowest) {
        let placed = place(h, Flank::Chamfered(chamfer));
        if placed.bumps > 0 && !found.iter().any(|f| f.bumps == placed.bumps && (f.added - placed.added).abs() < 1.0) {
            found.push(placed);
        }
    }
    // Those that add the length first, fewest bumps first (the most body left straight for the
    // skew bumps); then the longest of the rest.
    found.sort_by(|a, b| {
        let full = |l: &Lengthened| l.added >= need - LENGTH_TOLERANCE;
        full(b).cmp(&full(a)).then(if full(a) { a.bumps.cmp(&b.bumps) } else { b.added.total_cmp(&a.added) })
    });
    found
}

