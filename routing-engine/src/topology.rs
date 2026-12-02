//! Topology: which connections join one net's pads, in what order, onto what copper.
//!
//! The net's pads and its existing copper (kept in `incremental` mode, ripped in `replace`
//! mode unless locked) fall into connected components by real contact.  Components are then
//! joined one connection at a time, each from *any* copper of one component to *any* copper of
//! another -- a pad, a via, a track's end (never at an acute junction), or a track it meets in
//! a T -- so islands join at their cheapest ends and the tree grows Steiner points where they
//! pay instead of running pad to pad:
//!
//! - `euclidean_mst`: Kruskal over the closest pad pair of every two components; an edge is
//!   routed from the end whose component has less copper (then the end in the tighter spot)
//!   onto any copper of the other component, and a failed edge falls through to the next
//!   (re-selection).
//! - `routed_cost_mst`: the first `ROUTED_COST_K` candidates are all routed and the cheapest
//!   kept; a candidate whose lower bound already loses to a routed one is skipped.
//! - `source_rooted_tree`: every connection lands on the source pad's component.  A known
//!   low-current sink joining on its own (`sinks`) uses the branch width; the rest the trunk.
//!
//! A net on a declared signal path (`trunk_pads`: its driver or host, receivers and series-element
//! pins on this net) routes its trunk first: the trunk pads join by the strategy above among
//! themselves, the net's other pads (pull-ups, pull-downs, test points: its branches) standing
//! as obstacles so the main path never runs through them (a join that only fits across one is
//! retried without them).  Then every branch attaches onto the trunk's copper -- a T onto its
//! nearest track, also through a via (`lattice`) -- and never pad to pad; a branch is priced
//! without the reference term (`CostModel::without_reference`), which guards the main path.
//!
//! After each connection the enclosure check runs (`escape`); a sealing connection is retried
//! once with the sealed pad's corridor hard, then counts as failed.

use crate::board::ViaType;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::escape::{Access, Neck, NeckPolicy};
use crate::finalize::{Run, Trace};
use crate::geom::{BBox, Nm, Pt, Shape};
use crate::lattice::{Attempt, Connection, Found, Outcome, Target};
use crate::negotiate::Shared;
use crate::octi::heading;
use crate::search::{Deadline, Stop};
use std::collections::HashSet;
use std::sync::Arc;

const ROUTED_COST_K: usize = 4;
/// The net a branch pad is kept off the trunk as: no real net, so every net keeps its clearance.
const KEPT_OFF_NET: i64 = i64::MIN;
/// Candidates tried per join before the components are reported unjoinable.
const MAX_TRIES: usize = 6;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Strategy {
    EuclideanMst,
    RoutedCostMst,
    SourceRootedTree,
}

impl Strategy {
    pub fn parse(name: &str) -> Result<Strategy, String> {
        match name {
            "euclidean_mst" => Ok(Strategy::EuclideanMst),
            "routed_cost_mst" => Ok(Strategy::RoutedCostMst),
            "source_rooted_tree" => Ok(Strategy::SourceRootedTree),
            other => Err(format!("unknown topology strategy {other:?}")),
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Strategy::EuclideanMst => "euclidean_mst",
            Strategy::RoutedCostMst => "routed_cost_mst",
            Strategy::SourceRootedTree => "source_rooted_tree",
        }
    }
}

pub struct NetRequest {
    pub pads: Vec<usize>,
    pub layers: Vec<usize>,
    pub allow_vias: bool,
    /// The class every new via is placed as (`auto`: the legal class of its two layers).
    pub via_type: ViaType,
    pub allow_diagonal: bool,
    pub grid: Nm,
    pub min_grid: Nm,
    pub cost: crate::cost::CostModel,
    /// Per connection (`Budget::of` its straight-line length).
    pub budget: crate::search::Budget,
    pub strategy: Strategy,
    pub sources: Vec<usize>,
    /// Branch half-width and the pads that are known low-current sinks.
    pub branch: Option<(Nm, HashSet<usize>)>,
    pub replace: bool,
    pub partial_ok: bool,
    /// How each net's pin-field pads may be left (this net's, and the pads it must not seal).
    pub necks: Arc<NeckPolicy>,
    /// Bounds every connection's lattice (a pair's fan-out region).
    pub window: Option<BBox>,
    /// The pads of a declared signal path's trunk on this net (none, or two or more).
    pub trunk_pads: Vec<usize>,
    /// The cost model of the net's branch connections (with `trunk_pads`).
    pub branch_cost: Option<crate::cost::CostModel>,
    /// Re-route a corner the style gate refuses before failing the connection (a pair's
    /// fan-out has other poses instead).
    pub repair_corners: bool,
}

struct Component {
    pads: Vec<usize>,
    targets: Vec<Target>,
}

/// One routed connection.
pub struct Joined {
    pub start_pad: usize,
    /// A pad of the component the connection joined (the target pad itself for a pad target).
    pub end_pad: usize,
    /// The start component's copper it left from, when not the start pad.
    pub from: Option<Target>,
    pub target: Target,
    pub found: Found,
    pub half_width: Nm,
    pub attempts: Vec<Attempt>,
    /// Another net's pad this connection first sealed (and was rerouted around).
    pub avoided_seal: Option<usize>,
    /// Neck stubs out of pin fields: `(layer, pad centre, end, half-width)`.
    pub necks: Vec<(usize, Pt, Pt, Nm)>,
}

/// A join that could not be made.
pub struct Open {
    pub start_pad: usize,
    pub end_pad: usize,
    pub stop: Stop,
    pub kind: &'static str,
    pub reason: String,
    pub sealed_pad: Option<usize>,
    pub attempts: Vec<Attempt>,
    pub half_width: Nm,
}

pub struct NetResult {
    pub net: i64,
    pub joined: Vec<Joined>,
    /// The copper the joined connections add (tracks and vias).
    pub added: Vec<Copper>,
    pub open: Vec<Open>,
    pub removed: Vec<(String, Kind)>,
    pub initial_components: usize,
    pub scene: Scene,
    pub access_count: usize,
    /// Branch pads a signal-path trunk had to run across because it found no way round them
    /// (the kept-off attempt failed and the plain one crossed them): a placement problem, not a
    /// clean trunk.
    pub trunk_through_branch_pads: Vec<usize>,
}

impl NetResult {
    /// The search nodes every attempt expanded, on the connections that failed as well.
    pub fn expanded(&self) -> usize {
        self.joined.iter().flat_map(|j| &j.attempts).chain(self.open.iter().flat_map(|o| &o.attempts))
            .map(|a| a.expanded)
            .sum()
    }
}

/// Pad `pad`'s copper as an obstacle of no net of the batch (`KEPT_OFF_NET`).
fn pad_copper(session: &Session, pad: usize) -> Option<Copper> {
    let id = &session.board.pads[pad].id;
    let mut c = session
        .copper()
        .iter()
        .find(|c| c.kind == Kind::Pad && &c.object_id == id)?
        .clone();
    c.net = KEPT_OFF_NET;
    c.object_id = format!("kept-off:{id}");
    Some(c)
}

fn pad_target(session: &Session, pad: usize) -> Target {
    let p = &session.board.pads[pad];
    let b = p.shape.bbox();
    Target {
        layers: p.layers,
        a: p.center,
        b: p.center,
        reach: ((b.x1 - b.x0).max(b.y1 - b.y0)) / 2,
        kind: "pad",
        object: p.id.clone(),
        dirs: vec![],
    }
}

/// A via, or a track and (when octilinear) its two ends, as connection ends.
fn copper_targets(c: &Copper) -> Vec<Target> {
    let layer = c.layers.trailing_zeros() as usize;
    let at = |a: Pt, b: Pt, kind, dirs| Target {
        layers: c.layers,
        a,
        b,
        reach: c.shape.radius,
        kind,
        object: c.object_id.clone(),
        dirs,
    };
    match (&c.kind, &c.shape.core) {
        (Kind::Via, crate::geom::Core::Point(p)) => vec![at(*p, *p, "via", vec![])],
        (Kind::Track, crate::geom::Core::Segment(a, b)) if a != b => {
            let mut out = vec![at(*a, *b, "track", vec![])];
            if let (Some(ab), Some(ba)) = (heading(*a, *b), heading(*b, *a)) {
                out.push(at(*a, *a, "track", vec![(layer, ab)]));
                out.push(at(*b, *b, "track", vec![(layer, ba)]));
            }
            out
        }
        _ => vec![],
    }
}

/// Give every via and track end of a component the headings of all its tracks ending at that
/// point, so copper landing on any one of them meets each of those tracks (pads stay free: a
/// track entering a pad is not a corner).
fn share_junctions(targets: &mut [Target]) {
    let mut ends: Vec<(Pt, (usize, usize))> = targets
        .iter()
        .filter(|t| t.kind == "track" && t.is_point())
        .flat_map(|t| t.dirs.iter().map(move |d| (t.a, *d)))
        .collect();
    ends.sort_by_key(|(p, d)| (p.x, p.y, *d));
    ends.dedup();
    for t in targets
        .iter_mut()
        .filter(|t| t.is_point() && t.kind != "pad")
    {
        t.dirs = ends
            .iter()
            .filter(|(p, _)| *p == t.a)
            .map(|(_, d)| *d)
            .collect();
    }
}

fn touch(a: &Copper, b: &Copper) -> bool {
    a.layers & b.layers != 0
        && a.bbox().inflate(1_000).overlaps(&b.bbox())
        && a.shape.dist(&b.shape) <= 1_000.0
}

/// The net's copper as `Copper` (pads, kept tracks and vias) and its components over `pads`.
fn components(
    session: &Session,
    net: i64,
    pads: &[usize],
    gone: &HashSet<String>,
) -> Vec<Component> {
    let board = &session.board;
    let mut items: Vec<(Option<usize>, Copper)> = vec![];
    for (i, item) in session.copper().iter().enumerate() {
        let keep = item.net == net
            && matches!(item.kind, Kind::Pad | Kind::Track | Kind::Via)
            && !gone.contains(&item.object_id);
        if keep {
            let pad = (item.kind == Kind::Pad)
                .then(|| board.pads.iter().position(|p| p.id == item.object_id))
                .flatten();
            items.push((pad, session.copper()[i].clone()));
        }
    }
    let mut parent: Vec<usize> = (0..items.len()).collect();
    fn find(parent: &mut [usize], x: usize) -> usize {
        let mut r = x;
        while parent[r] != r {
            r = parent[r];
        }
        let mut y = x;
        while parent[y] != r {
            let next = parent[y];
            parent[y] = r;
            y = next;
        }
        r
    }
    for i in 0..items.len() {
        for j in i + 1..items.len() {
            if touch(&items[i].1, &items[j].1) {
                let (a, b) = (find(&mut parent, i), find(&mut parent, j));
                parent[a.max(b)] = a.min(b);
            }
        }
    }
    let mut roots: Vec<usize> = vec![];
    let mut comps: Vec<Component> = vec![];
    for &pad in pads {
        let Some(k) = items.iter().position(|(p, _)| *p == Some(pad)) else {
            continue;
        };
        let r = find(&mut parent, k);
        match roots.iter().position(|x| *x == r) {
            Some(c) => comps[c].pads.push(pad),
            None => {
                roots.push(r);
                comps.push(Component {
                    pads: vec![pad],
                    targets: vec![],
                });
            }
        }
    }
    for (c, &r) in roots.iter().enumerate() {
        for k in 0..items.len() {
            if find(&mut parent, k) != r {
                continue;
            }
            match items[k].0 {
                Some(pad) => comps[c].targets.push(pad_target(session, pad)),
                None => comps[c].targets.extend(copper_targets(&items[k].1)),
            }
        }
        share_junctions(&mut comps[c].targets);
    }
    comps
}

/// Reuse the detailed router's copper components after the proposed removals. Only
/// point terminals (pads, via centres and track ends) can anchor a sampled guide.
pub(crate) fn component_anchors(
    session: &Session, net: i64, pads: [usize; 2], gone: &HashSet<String>,
) -> Option<[Vec<(Pt, u64)>; 2]> {
    let groups = components(session, net, &pads, gone);
    let [left, right] = groups.as_slice() else { return None };
    Some([left, right].map(|group| {
        group.targets.iter().filter(|t| t.is_point()).map(|t| (t.a, t.layers)).collect()
    }))
}

/// Copper a finished connection adds (tracks and vias), for later probes and targets.
fn added_copper(
    session: &Session,
    net: i64,
    runs: &[Run],
    half_width: Nm,
    via: (Nm, Nm),
    via_type: ViaType,
    tag: &str,
) -> Vec<Copper> {
    let mut out = vec![];
    for (k, run) in runs.iter().enumerate() {
        for w in run.points.windows(2) {
            out.push(Copper {
                kind: Kind::Track,
                object_id: format!("{tag}:t{}", out.len()),
                net,
                layers: 1 << run.layer,
                shape: Shape::capsule(w[0], w[1], half_width),
                hole: None,
                unplated: false,
                floor: 0,
            });
        }
        if k + 1 < runs.len() {
            let at = *run.points.last().expect("points");
            let (_, layers) = session
                .board
                .via_between(via_type, run.layer, runs[k + 1].layer)
                .expect("the search places only vias its type allows");
            out.push(Copper {
                kind: Kind::Via,
                object_id: format!("{tag}:v{}", out.len()),
                net,
                layers,
                shape: Shape::circle(at, via.0 / 2),
                hole: Some(Shape::circle(at, via.1 / 2)),
                unplated: false,
                floor: 0,
            });
        }
    }
    out
}

fn crowding(session: &Session, pad: usize) -> f64 {
    let me = &session.board.pads[pad];
    session
        .board
        .pads
        .iter()
        .filter(|p| p.net != me.net && p.layers & me.layers != 0)
        .map(|p| p.center.dist(me.center))
        .fold(f64::INFINITY, f64::min)
}

/// `(lower bound, start component's copper count, crowding, start pad, from, to)`.
type Candidate = (f64, usize, f64, usize, usize, usize);

/// Route one net over the board as `base` changes it (removed objects; in negotiation also other
/// nets' accepted copper), priced by `shared` in negotiation, every search stopping at
/// `deadline`.
pub fn route_net(
    session: &Session,
    req: &NetRequest,
    base: &Scene,
    shared: Option<&Shared>,
    deadline: Deadline,
) -> Result<NetResult, String> {
    let board = &session.board;
    let net = board.pads[req.pads[0]].net;
    if net <= 0 || req.pads.iter().any(|&p| board.pads[p].net != net) {
        return Err("route: every pad of a net must be on that one (connected) net".into());
    }
    let selected: u64 = req.layers.iter().fold(0, |m, l| m | (1 << l));
    if let Some(&p) = req
        .pads
        .iter()
        .find(|&&p| board.pads[p].layers & selected == 0)
    {
        return Err(format!(
            "route: pad {} has no copper on the selected layers",
            board.pads[p].id
        ));
    }
    let mut scene = base.clone();
    let mut removed = vec![];
    if req.replace {
        for t in board
            .tracks
            .iter()
            .filter(|t| t.net == net && !t.locked && !base.gone.contains(&t.id))
        {
            scene.gone.insert(t.id.clone());
            removed.push((t.id.clone(), Kind::Track));
        }
        for v in board
            .vias
            .iter()
            .filter(|v| v.net == net && !v.locked && !base.gone.contains(&v.id))
        {
            scene.gone.insert(v.id.clone());
            removed.push((v.id.clone(), Kind::Via));
        }
    }
    let mut comps = components(session, net, &req.pads, &scene.gone);
    let initial_components = comps.len();
    let trunk = session.rules.track_width(net) / 2;
    let via = session.rules.via_for(net);
    let soft: Vec<&Copper> = shared.map(|s| s.soft.all().collect()).unwrap_or_default();
    let mut access = Access::build(session, &scene, &soft, net, trunk, req.necks.clone());
    let access_count = access.corridors.len();
    let root = req
        .sources
        .first()
        .and_then(|s| comps.iter().position(|c| c.pads.contains(s)));
    if req.strategy == Strategy::SourceRootedTree && root.is_none() {
        return Err("route: source_rooted_tree needs a source pad among the net's pads".into());
    }
    let mut joined: Vec<Joined> = vec![];
    let mut added_all: Vec<Copper> = vec![];
    let mut through_branch: Vec<usize> = vec![];
    let mut open: Vec<Open> = vec![];
    let mut failed: HashSet<(usize, usize)> = HashSet::new();
    let crowd: Vec<f64> = (0..board.pads.len())
        .map(|p| {
            if req.pads.contains(&p) {
                crowding(session, p)
            } else {
                0.0
            }
        })
        .collect();
    // Component ids stay stable: a joined component's targets move into its partner.
    let mut alive: Vec<bool> = vec![true; comps.len()];
    let mut root = root;
    let on_trunk = |c: &Component| c.pads.iter().any(|p| req.trunk_pads.contains(p));
    while alive.iter().filter(|a| **a).count() > 1 {
        // Signal path: the trunk while its pads lie apart, then every branch onto it.
        let trunk_comps: Vec<usize> = (0..comps.len())
            .filter(|&c| alive[c] && on_trunk(&comps[c]))
            .collect();
        let trunk_phase = trunk_comps.len() > 1;
        let branch_phase = !req.trunk_pads.is_empty() && !trunk_phase;
        let mut cands: Vec<Candidate> = vec![];
        for x in (0..comps.len()).filter(|&x| alive[x]) {
            for y in (0..comps.len()).filter(|&y| alive[y] && y != x) {
                if root.is_some_and(|r| req.strategy == Strategy::SourceRootedTree && y != r)
                    || failed.contains(&(x, y))
                    || (trunk_phase && !(trunk_comps.contains(&x) && trunk_comps.contains(&y)))
                    || (branch_phase && !trunk_comps.contains(&y))
                {
                    continue;
                }
                for &p in &comps[x].pads {
                    if trunk_phase && !req.trunk_pads.contains(&p) {
                        continue;
                    }
                    let c = board.pads[p].center;
                    // MST: the pad-pair distance (Kruskal order); otherwise the lower bound to
                    // any copper of the target component.
                    let d = if req.strategy == Strategy::EuclideanMst && !branch_phase {
                        comps[y]
                            .pads
                            .iter()
                            .map(|&q| board.pads[q].center.dist(c))
                            .fold(f64::INFINITY, f64::min)
                    } else {
                        comps[y]
                            .targets
                            .iter()
                            .map(|t| point_dist(t, c))
                            .fold(f64::INFINITY, f64::min)
                    };
                    cands.push((d, comps[x].targets.len(), crowd[p], p, x, y));
                }
            }
        }
        cands.sort_by(|a, b| {
            a.0.total_cmp(&b.0)
                .then(a.1.cmp(&b.1))
                .then(a.2.total_cmp(&b.2))
                .then(a.3.cmp(&b.3))
                .then(a.5.cmp(&b.5))
        });
        // One candidate per pair of components: its best start pad.  An MST edge starts from
        // the component with less copper (so it can tee onto the larger tree), then from the end
        // in the tighter spot.
        let mut seen = HashSet::new();
        let unordered = req.strategy == Strategy::EuclideanMst && !branch_phase;
        cands.retain(|c| {
            seen.insert(if unordered {
                (c.4.min(c.5), c.4.max(c.5))
            } else {
                (c.4, c.5)
            })
        });
        if cands.is_empty() {
            break;
        }
        let tries = if req.strategy == Strategy::RoutedCostMst {
            ROUTED_COST_K
        } else {
            1
        };
        let mut best: Option<(Joined, Vec<Copper>, usize, usize, Vec<usize>)> = None;
        let mut first_failure: Option<Open> = None;
        for (tried, cand) in cands.iter().take(MAX_TRIES).enumerate() {
            if best
                .as_ref()
                .is_some_and(|(j, ..)| cand.0 >= j.found.cost as f64)
                || (best.is_some() && tried >= tries)
            {
                break;
            }
            let (_, _, _, pad, x, y) = *cand;
            let half_width = match &req.branch {
                Some((hw, sinks)) if comps[x].pads.len() == 1 && sinks.contains(&pad) => *hw,
                _ => trunk,
            };
            let cost = match (&req.branch_cost, branch_phase) {
                (Some(c), true) => c,
                _ => &req.cost,
            };
            let attempt = |scene: &Scene, access: &mut Access| {
                connect(
                    session,
                    req,
                    cost,
                    scene,
                    shared,
                    deadline,
                    access,
                    pad,
                    &comps[x].targets,
                    &comps[y].targets,
                    half_width,
                    via,
                    net,
                    joined.len(),
                )
            };
            let mut crossed = vec![];
            let outcome = if trunk_phase {
                // The branch pads still apart stand as another net's pads would.
                let branch_pads: Vec<usize> = (0..comps.len())
                    .filter(|&c| alive[c] && !on_trunk(&comps[c]))
                    .flat_map(|c| comps[c].pads.iter().copied())
                    .collect();
                let mut kept_off = scene.clone();
                kept_off
                    .copper
                    .extend(branch_pads.iter().filter_map(|&p| pad_copper(session, p)));
                attempt(&kept_off, &mut access).or_else(|_| {
                    let plain = attempt(&scene, &mut access);
                    if let Ok((_, added)) = &plain {
                        crossed = branch_pads
                            .iter()
                            .copied()
                            .filter(|&p| {
                                pad_copper(session, p).is_some_and(|pad| {
                                    added.iter().any(|a| a.shape.dist(&pad.shape) <= 0.0)
                                })
                            })
                            .collect();
                    }
                    plain
                })
            } else {
                attempt(&scene, &mut access)
            };
            match outcome {
                Ok((mut j, added)) => {
                    j.end_pad = if j.target.kind == "pad" {
                        board
                            .pads
                            .iter()
                            .position(|p| p.id == j.target.object)
                            .unwrap_or(comps[y].pads[0])
                    } else {
                        comps[y].pads[0]
                    };
                    if best
                        .as_ref()
                        .is_none_or(|(b, ..)| j.found.cost < b.found.cost)
                    {
                        best = Some((j, added, x, y, crossed));
                    }
                }
                Err(mut o) => {
                    failed.insert((x, y));
                    if req.strategy != Strategy::SourceRootedTree {
                        failed.insert((y, x));
                    }
                    o.end_pad = comps[y].pads[0];
                    first_failure.get_or_insert(o);
                }
            }
        }
        match best {
            Some((j, added, x, y, crossed)) => {
                through_branch.extend(crossed);
                let targets: Vec<Target> = added.iter().flat_map(copper_targets).collect();
                let moved = std::mem::take(&mut comps[x].targets);
                let pads = std::mem::take(&mut comps[x].pads);
                comps[y].targets.extend(moved);
                comps[y].targets.extend(targets);
                share_junctions(&mut comps[y].targets);
                comps[y].pads.extend(pads);
                alive[x] = false;
                if root == Some(x) {
                    root = Some(y);
                }
                scene.copper.extend(added.iter().cloned());
                added_all.extend(added);
                // The merged component has new copper: its failed pairs may join now.
                failed.retain(|(a, b)| ![x, y].contains(a) && ![x, y].contains(b));
                joined.push(j);
            }
            None => {
                if let Some(o) = first_failure {
                    open.push(o);
                }
                if !req.partial_ok {
                    break;
                }
            }
        }
    }
    // Whatever stays apart is open (once per unjoined component, against the largest one).
    let main = (0..comps.len())
        .filter(|&c| alive[c])
        .max_by_key(|&c| (comps[c].pads.len(), usize::MAX - c));
    if let Some(m) = main {
        for c in (0..comps.len()).filter(|&c| alive[c] && c != m) {
            if !open
                .iter()
                .any(|o| comps[c].pads.contains(&o.start_pad) || comps[c].pads.contains(&o.end_pad))
            {
                open.push(Open {
                    start_pad: comps[c].pads[0],
                    end_pad: comps[m].pads[0],
                    stop: Stop::Exhausted,
                    kind: "not_attempted",
                    reason: "an earlier connection of the net failed".into(),
                    sealed_pad: None,
                    attempts: vec![],
                    half_width: trunk,
                });
            }
        }
    }
    through_branch.sort_unstable();
    through_branch.dedup();
    Ok(NetResult {
        net,
        joined,
        added: added_all,
        open,
        removed,
        initial_components,
        scene,
        access_count,
        trunk_through_branch_pads: through_branch,
    })
}

fn point_dist(t: &Target, p: Pt) -> f64 {
    crate::geom::point_segment_dist(p, t.a, t.b)
}

/// Route one connection; when it fails on geometry with an end pad in a pin field and the
/// request allows a neck, once more from (or into) neck stubs out of those pads.
#[allow(clippy::too_many_arguments)]
pub fn connect(
    session: &Session,
    req: &NetRequest,
    cost: &crate::cost::CostModel,
    scene: &Scene,
    shared: Option<&Shared>,
    deadline: Deadline,
    access: &mut Access,
    pad: usize,
    sources: &[Target],
    targets: &[Target],
    half_width: Nm,
    via: (Nm, Nm),
    net: i64,
    index: usize,
) -> Result<(Joined, Vec<Copper>), Open> {
    let first = connect_once(
        session, req, cost, scene, shared, deadline, access, pad, sources, targets, half_width, via,
        net, index,
    );
    let failure = match first {
        Err(o) if req.necks.of(net) != Neck::Off && o.kind == "geometry" => o,
        other => return other,
    };
    let board = &session.board;
    let mut ends: Vec<(usize, bool)> = vec![(pad, true)];
    for t in targets.iter().filter(|t| t.kind == "pad") {
        if let Some(q) = board.pads.iter().position(|p| p.id == t.object) {
            ends.push((q, false));
        }
    }
    let (mut sources, mut targets) = (sources.to_vec(), targets.to_vec());
    let mut necks = vec![];
    for (p, from) in ends {
        let Some(neck_hw) = req.necks.half_width(session, scene, p, half_width) else {
            continue;
        };
        let Some((layer, k, end)) =
            crate::escape::neck_stub(session, scene, p, &req.layers, half_width, neck_hw)
        else {
            continue;
        };
        let center = board.pads[p].center;
        // The stub's end, as the track end it is: left or entered along the stub's heading.
        let end_target = Target {
            layers: 1 << layer,
            a: end,
            b: end,
            reach: neck_hw,
            kind: "track",
            object: format!("neck:{}", board.pads[p].id),
            dirs: vec![(layer, (k + 4) % 8)],
        };
        if from {
            sources.push(end_target)
        } else {
            targets.push(end_target)
        }
        necks.push((layer, center, end, neck_hw));
    }
    if necks.is_empty() {
        return Err(failure);
    }
    let mut necked = scene.clone();
    necked.copper.extend(
        necks
            .iter()
            .map(|&(layer, a, b, hw)| neck_copper(net, layer, a, b, hw)),
    );
    match connect_once(
        session, req, cost, &necked, shared, deadline, access, pad, &sources, &targets, half_width,
        via, net, index,
    ) {
        Ok((mut j, mut added)) => {
            added.extend(
                necks
                    .iter()
                    .map(|&(layer, a, b, hw)| neck_copper(net, layer, a, b, hw)),
            );
            j.necks = necks;
            Ok((j, added))
        }
        Err(_) => Err(failure),
    }
}

/// Fold a sub-width jog at either end of a connection into the pad it leaves or enters
/// (`finalize::fold_jog_into_pad`).
fn fold_end_jogs(trace: &Trace, session: &Session, pad: usize, found: &mut Found, target: &Target) {
    let board = &session.board;
    let single = found.runs.len() == 1;
    if found.source.is_none() {
        let run = &mut found.runs[0];
        let out = if single { target.dirs.iter().find(|d| d.0 == run.layer).map(|d| d.1) } else { None };
        crate::finalize::fold_jog_into_pad(trace, run.layer, &board.pads[pad], &mut run.points, out);
    }
    if target.kind == "pad" {
        if let Some(end) = board.pads.iter().position(|p| p.id == target.object) {
            let run = found.runs.last_mut().expect("a route has a run");
            run.points.reverse();
            crate::finalize::fold_jog_into_pad(trace, run.layer, &board.pads[end], &mut run.points, None);
            run.points.reverse();
        }
    }
}

fn neck_copper(net: i64, layer: usize, a: Pt, b: Pt, half_width: Nm) -> Copper {
    Copper {
        kind: Kind::Track,
        object_id: format!("neck:{}:{}", a.x, a.y),
        net,
        layers: 1 << layer,
        shape: Shape::capsule(a, b, half_width),
        hole: None,
        unplated: false,
        floor: 0,
    }
}

/// Route one connection and run the enclosure check, retrying once with a sealed pad's corridor
/// made hard.
#[allow(clippy::too_many_arguments)]
fn connect_once(
    session: &Session,
    req: &NetRequest,
    cost: &crate::cost::CostModel,
    scene: &Scene,
    shared: Option<&Shared>,
    deadline: Deadline,
    access: &mut Access,
    pad: usize,
    sources: &[Target],
    targets: &[Target],
    half_width: Nm,
    via: (Nm, Nm),
    net: i64,
    index: usize,
) -> Result<(Joined, Vec<Copper>), Open> {
    let start = &session.board.pads[pad];
    let mut sealed_pad = None;
    for _ in 0..2 {
        let conn = Connection {
            trace: Trace {
                session,
                scene,
                access,
                cost,
                net,
                half_width,
                prices: Default::default(),
                shared,
            },
            start: start.center,
            start_layers: start.layers,
            sources,
            targets,
            layers: req.layers.clone(),
            allow_vias: req.allow_vias,
            allow_diagonal: req.allow_diagonal,
            via,
            via_type: req.via_type,
            grid: req.grid,
            min_grid: req.min_grid,
            budget: req.budget.of(
                targets.iter().map(|t| point_dist(t, start.center)).fold(f64::INFINITY, f64::min),
                req.grid,
            ),
            deadline,
            window: req.window,
            start_dirs: &[],
            max_turn: 2,
            repair: req.repair_corners,
        };
        match conn.solve() {
            Outcome::Found(mut found, attempts) => {
                let target = &targets[found.target];
                fold_end_jogs(&conn.trace, session, pad, &mut found, target);
                let added = added_copper(
                    session,
                    net,
                    &found.runs,
                    half_width,
                    via,
                    req.via_type,
                    &format!("route:{index}"),
                );
                if let Some(sealed) = access.sealed(session, scene, &added) {
                    sealed_pad = Some(sealed);
                    access.harden(sealed);
                    continue;
                }
                let target = targets[found.target].clone();
                let from = found.source.map(|si| sources[si].clone());
                return Ok((
                    Joined {
                        start_pad: pad,
                        end_pad: pad,
                        from,
                        target,
                        found,
                        half_width,
                        attempts,
                        avoided_seal: sealed_pad,
                        necks: vec![],
                    },
                    added,
                ));
            }
            Outcome::Failed {
                stop,
                attempts,
                reason,
            } => {
                let kind = match (stop, sealed_pad) {
                    (_, Some(_)) => "enclosure",
                    (Stop::Exhausted, _) => "geometry",
                    (Stop::Budget, _) => "budget",
                    (Stop::Deadline, _) => "timeout",
                    (Stop::Found, _) => "style",
                };
                return Err(Open {
                    start_pad: pad,
                    end_pad: pad,
                    stop,
                    kind,
                    reason,
                    sealed_pad,
                    attempts,
                    half_width,
                });
            }
        }
    }
    Err(Open {
        start_pad: pad,
        end_pad: pad,
        stop: Stop::Found,
        kind: "enclosure",
        reason: "every route found seals another net's pad".into(),
        sealed_pad,
        attempts: vec![],
        half_width,
    })
}
