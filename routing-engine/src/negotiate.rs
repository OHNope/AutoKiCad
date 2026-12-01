//! `negotiate`: many nets at once, by PathFinder (McMurchie & Ebeling 1995).
//!
//! Every net of the batch is routed by `topology` as usual, except that the other batch nets'
//! new copper is not an obstacle: it is priced.  The board (pads, existing copper, keepouts, the
//! edge, thermal reservations) stays hard.  The resources are the cells of a fixed grid per
//! layer; a net occupies the cells whose centres its copper covers when grown by half its
//! clearance (vias on every layer), so two nets share a cell only when their copper really is too
//! close.  A step through cells others occupy costs
//!
//! ```text
//! (b + s·hist_fac·h) × (1 + pres_fac·s·others)
//! ```
//!
//! per cell length (`b` the cost model's price, `h` the cell's history, `s` the net's congestion
//! sensitivity).  Round 1 routes every net; each later round reroutes only the nets in an
//! overused cell.  After a round every overused cell's history grows by its overuse (capped at
//! `HISTORY_CAP`), history where no route runs decays by a tenth, and `pres_fac` grows: a net with another way out
//! takes it, the one without pays and stays.  The other nets' copper is also priced by the cost
//! model (interference, parallel runs), so a clock moves away from a power trunk in the batch
//! as it does from one on the board.
//!
//! Stops: `converged` (no overused cell and no rule broken between batch nets, checked exactly),
//! `max_rounds`, `deadline`, or `repeated_state` (the routes and the history came back to a
//! state already seen).  Every round routes its units (nets and pairs together) in the request's
//! unit order, each by its share of the time left (`Deadline::share`: the time left over the
//! units the round still has to route), so a unit that runs out reports `timeout` for itself and
//! the round goes on; what a quick unit leaves passes to the next.  Without convergence the units are made legal in order of (routing tier, fewest
//! contested cells, unit order), each later one rerouted with the earlier ones hard; what then stays open
//! is a `congestion` failure, and the long-contested regions are reported as hotspots.  Last,
//! when there was a contest, each net is rerouted once with the others hard and no congestion
//! price and kept if cheaper (`polish`): history keeps pricing cells after their contest is
//! over, and the detours it caused go.

use crate::check::{Scene, Session};
use crate::copper::{Copper, GridIndex, Kind};
use crate::cost::CostModel;
use crate::escape::Access;
use crate::finalize::Trace;
use crate::geom::{nm_to_mm, point_segment_dist, BBox, Core, Nm, Pt, Shape};
use crate::search::Deadline;
use crate::pair::{route_one, PairRequest, PairRouted};
use crate::topology::{route_net, NetRequest, NetResult};
use serde_json::{json, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::hash::{Hash, Hasher};

const HISTORY_CAP: f64 = 64.0;
/// History below this is forgotten.
const HISTORY_FLOOR: f64 = 0.05;
/// The fast-reject block: a step whose neighbourhood meets no block ever occupied costs nothing.
const BLOCK: Nm = 1_000_000;
/// History count from which a cell counts as a hotspot cell.
const HOT: f64 = 3.0;
const MAX_HOTSPOTS: usize = 8;

/// History weight: the draft's 0.3 lets a contest that shifts by a cell each round go on for
/// ever (two nets that must swap order along a channel); 1.5 to 3 all settle the benchmark
/// batches, 2.0 with the fewest vias (2026-10-13 sweep).
const HIST_FAC: f64 = 2.0;

pub struct Params {
    pub pres_fac: f64,
    pub pres_growth: f64,
    pub hist_fac: f64,
    pub max_rounds: usize,
}

impl Params {
    /// Defaults (history weight `HIST_FAC`) with `negotiation` overrides.
    pub fn parse(v: &Value) -> Result<Params, String> {
        let get = |key: &str, default: f64| -> Result<f64, String> {
            match v.get(key) {
                None | Some(Value::Null) => Ok(default),
                Some(x) => x
                    .as_f64()
                    .filter(|f| f.is_finite() && *f >= 0.0)
                    .ok_or_else(|| format!("negotiation.{key} must be a non-negative number")),
            }
        };
        Ok(Params {
            pres_fac: get("pres_fac", 0.5)?,
            pres_growth: get("pres_growth", 1.5)?,
            hist_fac: get("hist_fac", HIST_FAC)?,
            max_rounds: get("max_rounds", 30.0)?.max(1.0) as usize,
        })
    }
}

type Cell = (u8, i32, i32);

/// Occupancy and history over the cell grid.
pub struct Congestion {
    cell: Nm,
    layers: Vec<u8>,
    occupants: HashMap<Cell, Vec<i64>>,
    history: HashMap<Cell, f64>,
    /// Blocks that ever held an occupant (a superset is fine: it only skips work).
    blocks: HashSet<(u8, i64, i64)>,
    stamped: HashMap<i64, Vec<Cell>>,
    /// Nets ever found in each overused cell, for hotspots.
    contested: HashMap<Cell, BTreeSet<i64>>,
    pres_fac: f64,
    hist_fac: f64,
}

/// The cells of `layer` whose centres lie within `r` of segment `a b`.
fn cells_near(cell: Nm, a: Pt, b: Pt, r: Nm, mut f: impl FnMut(i32, i32)) {
    let (x0, x1) = (
        (a.x.min(b.x) - r).div_euclid(cell),
        (a.x.max(b.x) + r).div_euclid(cell),
    );
    let (y0, y1) = (
        (a.y.min(b.y) - r).div_euclid(cell),
        (a.y.max(b.y) + r).div_euclid(cell),
    );
    for ix in x0..=x1 {
        for iy in y0..=y1 {
            let c = Pt::new(ix * cell + cell / 2, iy * cell + cell / 2);
            if point_segment_dist(c, a, b) <= r as f64 {
                f(ix as i32, iy as i32);
            }
        }
    }
}

fn core_ends(core: &Core) -> Option<(Pt, Pt)> {
    match core {
        Core::Point(p) => Some((*p, *p)),
        Core::Segment(a, b) => Some((*a, *b)),
        _ => None,
    }
}

fn bits(mask: u64) -> impl Iterator<Item = u8> {
    (0..64u8).filter(move |l| mask & (1 << l) != 0)
}

impl Congestion {
    fn new(cell: Nm, layers: Vec<u8>, p: &Params) -> Congestion {
        Congestion {
            cell,
            layers,
            occupants: HashMap::new(),
            history: HashMap::new(),
            blocks: HashSet::new(),
            stamped: HashMap::new(),
            contested: HashMap::new(),
            pres_fac: p.pres_fac,
            hist_fac: p.hist_fac,
        }
    }

    fn stamp(&mut self, net: i64, items: &[Copper], half_clearance: Nm) {
        let cell = self.cell;
        let mut mine = vec![];
        for item in items
            .iter()
            .filter(|c| matches!(c.kind, Kind::Track | Kind::Via))
        {
            let Some((a, b)) = core_ends(&item.shape.core) else {
                continue;
            };
            let r = item.shape.radius + half_clearance;
            let layers: Vec<u8> = bits(item.layers)
                .filter(|l| self.layers.contains(l))
                .collect();
            cells_near(cell, a, b, r, |ix, iy| {
                for &l in &layers {
                    mine.push((l, ix, iy));
                }
            });
            for &l in &layers {
                let bb = item.shape.bbox().inflate(half_clearance);
                for bx in bb.x0.div_euclid(BLOCK)..=bb.x1.div_euclid(BLOCK) {
                    for by in bb.y0.div_euclid(BLOCK)..=bb.y1.div_euclid(BLOCK) {
                        self.blocks.insert((l, bx, by));
                    }
                }
            }
        }
        mine.sort_unstable();
        mine.dedup();
        for &c in &mine {
            self.occupants.entry(c).or_default().push(net);
        }
        self.stamped.insert(net, mine);
    }

    fn unstamp(&mut self, net: i64) {
        for c in self.stamped.remove(&net).unwrap_or_default() {
            if let Some(v) = self.occupants.get_mut(&c) {
                v.retain(|&n| n != net);
                if v.is_empty() {
                    self.occupants.remove(&c);
                }
            }
        }
    }

    /// Cells two or more nets occupy, in cell order, with their nets.
    fn overused(&self) -> Vec<(Cell, Vec<i64>)> {
        let mut out: Vec<(Cell, Vec<i64>)> = self
            .occupants
            .iter()
            .filter(|(_, v)| v.len() > 1)
            .map(|(c, v)| (*c, v.clone()))
            .collect();
        out.sort();
        out
    }

    /// End of a round: history grows on the overused cells; it decays only where no route of
    /// this round runs (a resource nobody priced), so a contest that shifts by a cell keeps its
    /// memory.
    fn charge(&mut self, over: &[(Cell, Vec<i64>)]) {
        for (c, nets) in over {
            let h = self.history.entry(*c).or_default();
            *h = (*h + nets.len().saturating_sub(1).max(1) as f64).min(HISTORY_CAP);
            self.contested
                .entry(*c)
                .or_default()
                .extend(nets.iter().copied());
            let (l, ix, iy) = *c;
            self.blocks.insert((
                l,
                (ix as i64 * self.cell).div_euclid(BLOCK),
                (iy as i64 * self.cell).div_euclid(BLOCK),
            ));
        }
        let occupied = &self.occupants;
        self.history.retain(|c, h| {
            if !occupied.contains_key(c) {
                *h *= 0.9;
            }
            *h >= HISTORY_FLOOR
        });
    }

    /// The most other nets and the most history among the cells within `r` of `q`.
    fn cross(&self, net: i64, layer: u8, q: Pt, r: Nm) -> (usize, f64) {
        let (mut occ, mut hist) = (0, 0.0f64);
        cells_near(self.cell, q, q, r, |ix, iy| {
            let c = (layer, ix, iy);
            if let Some(v) = self.occupants.get(&c) {
                occ = occ.max(v.iter().filter(|&&n| n != net).count());
            }
            if let Some(&h) = self.history.get(&c) {
                hist = hist.max(h);
            }
        });
        (occ, hist)
    }

    fn quiet(&self, layer: u8, bb: BBox) -> bool {
        for bx in bb.x0.div_euclid(BLOCK)..=bb.x1.div_euclid(BLOCK) {
            for by in bb.y0.div_euclid(BLOCK)..=bb.y1.div_euclid(BLOCK) {
                if self.blocks.contains(&(layer, bx, by)) {
                    return false;
                }
            }
        }
        true
    }

    /// What congestion adds to a stretch of `len` on `layer` sampled at `samples`, of base price
    /// `base`.
    fn price(
        &self,
        net: i64,
        s: f64,
        layer: u8,
        samples: &[Pt],
        len: f64,
        base: f64,
        r: Nm,
    ) -> f64 {
        let w = len / samples.len() as f64;
        let b = base / samples.len() as f64;
        let mut extra = 0.0;
        for &q in samples {
            let (occ, hist) = self.cross(net, layer, q, r);
            if occ == 0 && hist == 0.0 {
                continue;
            }
            let h = s * self.hist_fac * hist * w;
            extra += (b + h) * (1.0 + self.pres_fac * s * occ as f64) - b;
        }
        extra
    }
}

/// The other batch nets' current copper: priced by the cost model, never an obstacle.
pub struct Soft {
    items: Vec<Copper>,
    index: GridIndex,
}

impl Soft {
    fn build(items: Vec<Copper>) -> Soft {
        let mut index = GridIndex::new(2_000_000);
        for (i, c) in items.iter().enumerate() {
            index.insert(i as u32, c.bbox());
        }
        Soft { items, index }
    }

    pub fn all(&self) -> impl Iterator<Item = &Copper> {
        self.items.iter()
    }

    pub fn near(&self, b: &BBox) -> impl Iterator<Item = &Copper> {
        let b = *b;
        self.index
            .query(&b)
            .into_iter()
            .map(move |i| &self.items[i as usize])
            .filter(move |c| c.bbox().overlaps(&b))
    }
}

/// What a net routed in negotiation sees of the others.
pub struct Shared<'a> {
    pub first_round: bool,
    pub congestion: &'a Congestion,
    pub soft: &'a Soft,
}

impl Shared<'_> {
    fn reach(trace: &Trace, radius: Nm) -> Nm {
        radius + trace.session.rules.net_clearance(trace.net) / 2
    }

    /// What congestion adds to segment `a b` of base price `base`.
    pub fn segment(&self, trace: &Trace, layer: usize, a: Pt, b: Pt, base: i64) -> i64 {
        let c = self.congestion;
        let r = Self::reach(trace, trace.half_width);
        let mut bb = BBox::empty();
        bb.add(a);
        bb.add(b);
        let len = a.dist(b);
        if len == 0.0 || c.quiet(layer as u8, bb.inflate(r)) {
            return 0;
        }
        let n = (len / c.cell as f64).ceil().max(1.0) as i64;
        let samples: Vec<Pt> = (0..n)
            .map(|k| {
                let t = (2 * k + 1) as f64 / (2 * n) as f64;
                Pt::new(
                    a.x + ((b.x - a.x) as f64 * t).round() as Nm,
                    a.y + ((b.y - a.y) as f64 * t).round() as Nm,
                )
            })
            .collect();
        let s = trace.cost.of(trace.net).congestion;
        c.price(trace.net, s, layer as u8, &samples, len, base as f64, r)
            .round() as i64
    }

    /// What congestion adds to a via of `size` at `p`, on every layer it occupies.
    pub fn via(&self, trace: &Trace, p: Pt, size: Nm, layers: u64) -> i64 {
        let c = self.congestion;
        let r = Self::reach(trace, size / 2);
        let s = trace.cost.of(trace.net).congestion;
        let d = size as f64;
        let bb = BBox {
            x0: p.x,
            y0: p.y,
            x1: p.x,
            y1: p.y,
        }
        .inflate(r);
        c.layers
            .iter()
            .filter(|&&l| layers & (1 << l) != 0 && !c.quiet(l, bb))
            .map(|&l| c.price(trace.net, s, l, &[p], d, d, r))
            .sum::<f64>()
            .round() as i64
    }
}

/// The negotiation's result: every net's final (legal) routing and how it got there.
pub struct Negotiated {
    /// Per unit: the nets in request order, then the pairs.
    pub results: Vec<Outcome>,
    pub stop: &'static str,
    pub rounds: Vec<Value>,
    pub hotspots: Vec<Value>,
    /// Nets rerouted with the others hard after the negotiation did not converge.
    pub legalized: Vec<usize>,
    /// Nets the final pass rerouted more cheaply.
    pub polished: usize,
    pub cell: Nm,
    /// Search nodes expanded by every net search of every round and the polish pass.
    pub expanded: usize,
}

/// A unit's routing: a net, or a differential pair (both lanes, routed as one).
pub enum Outcome {
    Net(NetResult),
    Pair(PairRouted),
}

impl Outcome {
    /// Per net: the copper the unit adds.
    pub fn copper(&self) -> Vec<(i64, &[Copper])> {
        match self {
            Outcome::Net(r) => vec![(r.net, r.added.as_slice())],
            Outcome::Pair(r) => vec![(r.nets[0], r.added[0].as_slice()), (r.nets[1], r.added[1].as_slice())],
        }
    }
}

/// Cells in the gap between two conflicting items: within the pair clearance of both.
fn gap_cells(cell: Nm, x: &Copper, y: &Copper, clearance: Nm) -> Vec<Cell> {
    let mut out = vec![];
    let (Some((a, b)), Some(_)) = (core_ends(&x.shape.core), core_ends(&y.shape.core)) else {
        return out;
    };
    for l in bits(x.layers & y.layers) {
        cells_near(cell, a, b, x.shape.radius + clearance, |ix, iy| {
            let c = Pt::new(ix as Nm * cell + cell / 2, iy as Nm * cell + cell / 2);
            let probe = Shape::circle(c, 0);
            if probe.dist(&x.shape) <= clearance as f64 && probe.dist(&y.shape) <= clearance as f64
            {
                out.push((l, ix, iy));
            }
        });
        if out.is_empty() {
            let at = x.shape.bbox();
            out.push((
                l,
                ((at.x0 + at.x1) / 2).div_euclid(cell) as i32,
                ((at.y0 + at.y1) / 2).div_euclid(cell) as i32,
            ));
        }
    }
    out
}

/// Rules broken between the copper of two different nets, as contested cells.
fn conflicts(s: &Session, cell: Nm, nets: &[(i64, &[Copper])]) -> Vec<(Cell, Vec<i64>)> {
    let mut out: HashMap<Cell, BTreeSet<i64>> = HashMap::new();
    for (i, (na, xa)) in nets.iter().enumerate() {
        for (nb, xb) in &nets[i + 1..] {
            for x in xa.iter() {
                let window = x.bbox().inflate(s.reach() + 1);
                for y in xb.iter().filter(|y| y.bbox().overlaps(&window)) {
                    if s.conflict(x, y) {
                        let clearance = s.rules.pair_clearance(*na, *nb).max(s.rules.hole_to_hole);
                        for c in gap_cells(cell, x, y, clearance) {
                            out.entry(c).or_default().extend([*na, *nb]);
                        }
                    }
                }
            }
        }
    }
    let mut v: Vec<(Cell, Vec<i64>)> = out
        .into_iter()
        .map(|(c, n)| (c, n.into_iter().collect()))
        .collect();
    v.sort();
    v
}

fn state_key(results: &[Option<Outcome>], c: &Congestion) -> u64 {
    let mut h = std::collections::hash_map::DefaultHasher::new();
    for (net, added) in results.iter().flatten().flat_map(|r| r.copper()) {
        net.hash(&mut h);
        for item in added {
            item.layers.hash(&mut h);
            if let Some((a, b)) = core_ends(&item.shape.core) {
                (a.x, a.y, b.x, b.y).hash(&mut h);
            }
        }
    }
    let mut hist: Vec<(&Cell, u64)> = c
        .history
        .iter()
        .map(|(k, v)| (k, (v * 1e3).round() as u64))
        .collect();
    hist.sort();
    hist.hash(&mut h);
    h.finish()
}

fn copper_of(results: &[Option<Outcome>], skip: Option<usize>) -> Vec<Copper> {
    results
        .iter()
        .enumerate()
        .filter(|(i, _)| Some(*i) != skip)
        .flat_map(|(_, r)| r.iter().flat_map(|r| r.copper()))
        .flat_map(|(_, added)| added.iter().cloned())
        .collect()
}

/// A finished net's price under the cost model (no congestion) against `scene`: its runs and
/// its vias.
fn model_cost(s: &Session, req: &NetRequest, scene: &Scene, r: &NetResult) -> i64 {
    let access = Access::empty();
    let role = req.cost.of(r.net);
    let mut total = 0;
    for j in &r.joined {
        let trace = Trace {
            session: s,
            scene,
            access: &access,
            cost: &req.cost,
            net: r.net,
            half_width: j.half_width,
            prices: Default::default(),
            shared: None,
        };
        total += j
            .found
            .runs
            .iter()
            .map(|run| trace.path_cost(run.layer, &run.points))
            .sum::<i64>();
        let runs = &j.found.runs;
        total += (0..runs.len() - 1)
            .map(|k| {
                let at = *runs[k].points.last().expect("a run has points");
                role.via(k).unwrap_or(1 << 40)
                    + crate::cost::reference_via_cost(&req.cost, r.net, at, runs[k].layer, runs[k + 1].layer)
            })
            .sum::<i64>();
    }
    total
}

/// After the negotiation: every net once more with the others as obstacles and no congestion
/// price, kept when it is cheaper and joins no fewer pads.  Removes the detours history leaves
/// where a contest has ended.
fn polish(
    s: &Session,
    reqs: &[NetRequest],
    base: &Scene,
    results: &mut [Outcome],
    deadline: Deadline,
    expanded: &std::cell::Cell<usize>,
) -> Result<usize, String> {
    let mut improved = 0;
    // Nets only: a pair keeps its negotiated route.
    for k in 0..reqs.len() {
        if deadline.passed() {
            break;
        }
        let mut hard = base.clone();
        for (i, r) in results.iter().enumerate() {
            if i != k {
                hard.copper.extend(r.copper().into_iter().flat_map(|(_, a)| a.iter().cloned()));
            }
        }
        let Outcome::Net(old) = &results[k] else { unreachable!("nets come first") };
        let new = route_net(s, &reqs[k], &hard, None, deadline.share(reqs.len() - k))?;
        expanded.set(expanded.get() + new.expanded());
        if new.open.len() <= old.open.len()
            && model_cost(s, &reqs[k], &hard, &new) < model_cost(s, &reqs[k], &hard, old)
        {
            results[k] = Outcome::Net(new);
            improved += 1;
        }
    }
    Ok(improved)
}

#[allow(clippy::too_many_arguments)]
pub fn negotiate(
    s: &Session,
    reqs: &[NetRequest],
    pairs: &[PairRequest],
    units: &[usize],
    cost: &CostModel,
    base: &Scene,
    p: &Params,
    deadline: Deadline,
) -> Result<Negotiated, String> {
    // Units are indexed nets first, then pairs (each pair negotiates as one, both lanes
    // rerouted together); `units` is the order every round routes them in: nets and pairs
    // ranked together by the request's `order`.
    let n = reqs.len() + pairs.len();
    debug_assert_eq!(units.len(), n);
    let nets_of = |k: usize| -> Vec<i64> {
        if k < reqs.len() {
            vec![s.board.pads[reqs[k].pads[0]].net]
        } else {
            pairs[k - reqs.len()].nets().to_vec()
        }
    };
    let half_clearance = |net: i64| s.rules.net_clearance(net) / 2;
    let expanded = std::cell::Cell::new(0usize);
    // Unit `k` by its share of the time left, `left` units (itself included) still to route.
    let route = |k: usize, scene: &Scene, shared: Option<&Shared>, left: usize| -> Result<Outcome, String> {
        let until = deadline.share(left);
        Ok(if k < reqs.len() {
            let result = route_net(s, &reqs[k], scene, shared, until)?;
            expanded.set(expanded.get() + result.expanded());
            Outcome::Net(result)
        } else {
            Outcome::Pair(route_one(s, &pairs[k - reqs.len()], scene, shared, until))
        })
    };
    // Fine enough that two tracks at the minimum pitch never share a cell centre by rounding.
    let cell = (0..n)
        .flat_map(nets_of)
        .map(|net| (s.rules.track_width(net) / 2 + half_clearance(net)) / 2)
        .min()
        .unwrap_or(100_000)
        .clamp(50_000, 125_000);
    let mut layers: Vec<u8> = reqs
        .iter()
        .flat_map(|r| r.layers.iter())
        .chain(pairs.iter().flat_map(|r| r.layers.iter()))
        .map(|&l| l as u8)
        .collect();
    layers.sort_unstable();
    layers.dedup();
    let mut cong = Congestion::new(cell, layers, p);
    let mut results: Vec<Option<Outcome>> = (0..n).map(|_| None).collect();
    let mut dirty = vec![true; n];
    let mut stop = "max_rounds";
    let mut seen = HashSet::new();
    let mut rounds = vec![];
    let mut over = vec![];
    'rounds: for round in 1..=p.max_rounds {
        let mut rerouted = vec![];
        let todo: Vec<usize> = units.iter().copied().filter(|&k| dirty[k]).collect();
        for (done, &k) in todo.iter().enumerate() {
            if deadline.passed() {
                stop = "deadline";
                break 'rounds;
            }
            for net in nets_of(k) {
                cong.unstamp(net);
            }
            let soft = Soft::build(copper_of(&results, Some(k)));
            let shared = Shared {
                first_round: round == 1,
                congestion: &cong,
                soft: &soft,
            };
            let r = route(k, base, Some(&shared), todo.len() - done)?;
            for (net, added) in r.copper() {
                cong.stamp(net, added, half_clearance(net));
                rerouted.push(s.board.net_name(net).to_string());
            }
            results[k] = Some(r);
        }
        over = cong.overused();
        if over.is_empty() {
            let nets: Vec<(i64, &[Copper])> = results.iter().flatten().flat_map(|r| r.copper()).collect();
            over = conflicts(s, cell, &nets);
        }
        let mut bb = BBox::empty();
        for ((_, ix, iy), _) in &over {
            bb.add(Pt::new(*ix as Nm * cell, *iy as Nm * cell));
        }
        let mm = |v: Nm| (nm_to_mm(v) * 10.0).round() / 10.0;
        rounds.push(json!({"round": round, "rerouted": rerouted, "overused_cells": over.len(),
                           "pres_fac": (cong.pres_fac * 1e3).round() / 1e3,
                           "overused_bbox_mm": (!over.is_empty()).then(|| [mm(bb.x0), mm(bb.y0), mm(bb.x1), mm(bb.y1)])}));
        if over.is_empty() {
            stop = "converged";
            break;
        }
        let involved: HashSet<i64> = over
            .iter()
            .flat_map(|(_, nets)| nets.iter().copied())
            .collect();
        dirty = (0..n).map(|k| nets_of(k).iter().any(|net| involved.contains(net))).collect();
        cong.charge(&over);
        if !seen.insert(state_key(&results, &cong)) {
            stop = "repeated_state";
            break;
        }
        cong.pres_fac *= p.pres_growth;
    }
    let hotspots = if stop == "converged" {
        vec![]
    } else {
        hotspots(s, &cong, &over)
    };
    let mut legalized = vec![];
    let mut results: Vec<Outcome> = if stop == "converged" {
        results
            .into_iter()
            .map(|r| r.expect("a converged round routed every unit"))
            .collect()
    } else {
        // Highest tier first (a clock keeps its route, a low-speed net yields), then fewest
        // contested cells, then the unit order; a unit that conflicts with one already kept is
        // rerouted with the kept ones as obstacles.  A pair takes the higher tier of its nets.
        let mut score: HashMap<i64, usize> = HashMap::new();
        for (_, nets) in &over {
            for &net in nets {
                *score.entry(net).or_default() += 1;
            }
        }
        let rank_of: HashMap<usize, usize> = units.iter().enumerate().map(|(r, &k)| (k, r)).collect();
        let tier = |k: usize| nets_of(k).iter().map(|&net| cost.role(net).tier()).min().unwrap_or(2);
        let mut order: Vec<usize> = (0..n).collect();
        order.sort_by_key(|&k| {
            (tier(k),
             nets_of(k).iter().map(|net| score.get(net).copied().unwrap_or(0)).sum::<usize>(),
             rank_of[&k])
        });
        let mut hard = base.clone();
        let mut kept: Vec<Option<Outcome>> = (0..n).map(|_| None).collect();
        for &k in &order {
            let clean = results[k].as_ref().is_some_and(|r| {
                let others: Vec<(i64, &[Copper])> = kept.iter().flatten().flat_map(|o| o.copper()).collect();
                r.copper()
                    .iter()
                    .all(|mine| others.iter().all(|o| conflicts(s, cell, &[*mine, *o]).is_empty()))
            });
            if clean {
                let r = results[k].take().expect("checked");
                hard.copper.extend(r.copper().into_iter().flat_map(|(_, a)| a.iter().cloned()));
                kept[k] = Some(r);
            }
        }
        let mut left = kept.iter().filter(|r| r.is_none()).count();
        for &k in &order {
            if kept[k].is_none() {
                let r = route(k, &hard, None, left)?;
                left -= 1;
                hard.copper.extend(r.copper().into_iter().flat_map(|(_, a)| a.iter().cloned()));
                kept[k] = Some(r);
                legalized.push(k);
            }
        }
        kept.into_iter()
            .map(|r| r.expect("every unit kept or rerouted"))
            .collect()
    };
    let polished = if rounds.len() > 1 {
        polish(s, reqs, base, &mut results, deadline, &expanded)?
    } else {
        0
    };
    Ok(Negotiated {
        results,
        stop,
        rounds,
        hotspots,
        legalized,
        polished,
        cell,
        expanded: expanded.get(),
    })
}

/// Long-contested regions: overused or high-history cells grouped by `BLOCK`, the nets that
/// fought over them, worst first.
fn hotspots(s: &Session, c: &Congestion, over: &[(Cell, Vec<i64>)]) -> Vec<Value> {
    let now: HashMap<Cell, usize> = over
        .iter()
        .map(|(cell, nets)| (*cell, nets.len() - 1))
        .collect();
    let mut cells: Vec<Cell> = c
        .history
        .iter()
        .filter(|(_, &h)| h >= HOT)
        .map(|(k, _)| *k)
        .collect();
    cells.extend(now.keys().copied());
    cells.sort_unstable();
    cells.dedup();
    let block = |&(_, ix, iy): &Cell| {
        (
            (ix as i64 * c.cell).div_euclid(BLOCK),
            (iy as i64 * c.cell).div_euclid(BLOCK),
        )
    };
    let mut groups: Vec<(BTreeSet<(i64, i64)>, Vec<Cell>)> = vec![];
    for cell in cells {
        let b = block(&cell);
        let touching: Vec<usize> = groups
            .iter()
            .enumerate()
            .filter(|(_, g)| {
                g.0.iter()
                    .any(|o| (o.0 - b.0).abs() <= 1 && (o.1 - b.1).abs() <= 1)
            })
            .map(|(i, _)| i)
            .collect();
        let mut merged = (BTreeSet::from([b]), vec![cell]);
        for &i in touching.iter().rev() {
            let g = groups.remove(i);
            merged.0.extend(g.0);
            merged.1.extend(g.1);
        }
        groups.push(merged);
    }
    let mut out: Vec<(f64, Value)> = groups
        .into_iter()
        .map(|(_, cells)| {
            let mut bb = BBox::empty();
            let mut layers = BTreeSet::new();
            let mut nets = BTreeSet::new();
            let (mut total, mut max, mut overused) = (0.0f64, 0.0f64, 0usize);
            for cell @ (l, ix, iy) in &cells {
                bb.add(Pt::new(*ix as Nm * c.cell, *iy as Nm * c.cell));
                bb.add(Pt::new((*ix as Nm + 1) * c.cell, (*iy as Nm + 1) * c.cell));
                layers.insert(*l);
                nets.extend(c.contested.get(cell).into_iter().flatten().copied());
                let h = c.history.get(cell).copied().unwrap_or(0.0);
                total += h;
                max = max.max(h);
                overused += now.get(cell).copied().unwrap_or(0);
            }
            let mm = |v: Nm| (nm_to_mm(v) * 100.0).round() / 100.0;
            (total, json!({
                "bbox_mm": [mm(bb.x0), mm(bb.y0), mm(bb.x1), mm(bb.y1)],
                "center_mm": [mm((bb.x0 + bb.x1) / 2), mm((bb.y0 + bb.y1) / 2)],
                "layers": layers.iter().map(|&l| s.board.layers[l as usize].name.clone()).collect::<Vec<_>>(),
                "nets": nets.iter().map(|&n| s.board.net_name(n).to_string()).collect::<Vec<_>>(),
                "cells": cells.len(), "overuse": overused, "history_max": (max * 10.0).round() / 10.0,
                "history_total": total.round(),
            }))
        })
        .collect();
    out.sort_by(|a, b| b.0.total_cmp(&a.0));
    out.into_iter().take(MAX_HOTSPOTS).map(|(_, v)| v).collect()
}
