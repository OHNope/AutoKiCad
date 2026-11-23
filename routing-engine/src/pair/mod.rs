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
//!    checked as its own net (`Session::blocked`, hard pin-access corridors of other nets), a
//!    lane node in a soft corridor costs what the ordinary search charges for one, and no
//!    foreign copper may sit between the lanes (`Session::intrudes`).
//! 3. **Lanes.**  The centreline offset by `±pitch/2` with integer offsets (a diagonal offset
//!    is a whole number of nm on both axes) and bends cut at the offset lines' intersection, so
//!    every lane segment is exactly octilinear.  The whole pair's copper passes `check_copper`
//!    (a failing route bans its pose pair and the search runs again) and the enclosure check,
//!    each lane against its partner (`escape`): a plain body that seals another net's pad is
//!    searched once more with that pad's corridor hard, as an ordinary connection is, and fails
//!    with `enclosure` when it seals again; a tuned or lengthened body that seals is dropped.
//!
//! Skew is measured, predicted per corner (`corner_skew`) and attributed (corners / fan-outs);
//! it is reported, never a routing failure here.  Tuning bumps the short lane away from its
//! partner, which in a turn is the turn's inside; when copper there (a pair nested inside a U)
//! leaves the skew past its budget, the body is searched once more pricing the short lane's steps
//! that have no room for a tall bump (`Room`), so the pair moves out to make that room.

use crate::proto::coded;
use crate::board::ViaType;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::cost::CostModel;
use crate::escape::{Access, Neck, NeckPolicy, STEP_WEIGHT};
use crate::finalize::Trace;
use crate::geom::{mm_to_nm, nm_to_mm, BBox, Nm, Pt, Shape};
use crate::finalize::Run;
use crate::lattice::{z_shapes, Found, Target};
use crate::negotiate::Shared;
use crate::octi::{connectors, heading, turn, DIRS};
use crate::search::{astar, grid_nm, Budget, Deadline, Space, Stop};
use crate::topology::{connect, Joined, NetRequest, Strategy};
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap, HashSet};

mod body;
mod fanout;
mod request;
mod tuning;

use body::*;
use tuning::*;
pub use request::{route_one, route_pair, PairRequest, PairRouted};
pub use tuning::LengthTarget;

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
/// of skew past `skew_limit_mm`.  Skew within the limit is the tuning pass's job and a heavy
/// weight there only makes the search wide (the heuristic cannot see it).
const SKEW_WEIGHT: f64 = 0.1;
const EXCESS_SKEW_WEIGHT: f64 = 4.0;
/// A pose's own fan-out skew past `skew_limit`, per mm (a stronger price floods the body search
/// from the cheap poses that lead nowhere).
const POSE_EXCESS_SKEW_WEIGHT: f64 = 1.0;

/// The pair's geometry is kept to whole multiples of `QUANTUM` on both axes (from a quantized
/// origin), as every meander is.
use crate::meander::{quantize, QUANTUM};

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
    skew_limit: Nm,
    /// The lanes' mean length wanted, if any (`lengthen`).
    length_target: Option<LengthTarget>,
    cost: &'a CostModel,
    budget: Budget,
    deadline: Deadline,
    base: Scene,
    access: [Access; 2],
    necks: std::sync::Arc<NeckPolicy>,
    /// In negotiation: the other batch nets' copper and the congestion, priced.
    shared: Option<&'a Shared<'a>>,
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

    /// What a pose's fan-out skew costs it (the body's state does not know which start it left,
    /// so the start's skew is priced here): a little per mm, more past `skew_limit`.
    fn pose_skew_price(&self, skew: f64) -> f64 {
        SKEW_WEIGHT * skew.abs() + POSE_EXCESS_SKEW_WEIGHT * (skew.abs() - self.skew_limit as f64).max(0.0)
    }

    /// What the predicted skew costs at the goal: a little per mm, much more past `skew_limit`.
    fn skew_price(&self, skew: f64) -> f64 {
        SKEW_WEIGHT * skew.abs() + EXCESS_SKEW_WEIGHT * (skew.abs() - self.skew_limit as f64).max(0.0)
    }

    /// Price of the k-th via pair (the role's via steps; `None` past its cap).
    fn via_price(&self, k: usize) -> i64 {
        self.cost.of(self.nets[0]).via(k).unwrap_or(i64::MAX / 4)
    }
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

/// Lane copper as operations: `(operations, lengths, via counts, paths)`.
type Copperwork = (Vec<Value>, [f64; 2], [usize; 2], [Vec<Value>; 2]);

/// Polylines per layer; consecutive runs meet at a via.
use crate::meander::Runs;
