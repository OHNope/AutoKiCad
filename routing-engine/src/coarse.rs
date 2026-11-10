//! `plan_global_routes`: a coarse PathFinder over board cells -- a quick estimate of where each
//! net's connections would run and where the board runs out of room, for placement (repair
//! scores, pair-path estimates) and the public `plan_pcb_global_routes`.  Nothing is routed.
//!
//! The board is cut into square cells of `coarse_grid_mm` (0: a quarter of the finest pitch among
//! the requested pads) on each requested layer.  A cell's capacity for a net is how many of its
//! tracks (width plus netclass clearance apart) cross it in one direction without breaking a
//! rule against the board (`Session::blocked`, the router's oracle), a boundary's how many run
//! from one cell centre to the next, a via site's how many of its vias fit in the cell.  Cells near a connection's own pads always let it
//! through (the detailed router owns the escape).  Each net is a Euclidean MST of its pads -- of
//! its trunk pads when it names them (`trunk_pad_ids`, a declared signal path), each other pad
//! (a branch: pull-up, test point) then teeing onto any cell the net already holds, so a branch
//! asks one escape of its own pad and none of the trunk's; each
//! edge is one A* over the cells (4-neighbour steps, layer changes at `via_cost`) priced by
//! PathFinder congestion: `history_penalty * (history + resource_feedback)` plus
//! `present_penalty * overuse`, a net's own cells free.  Rounds re-route every net with the
//! history grown by each round's overflow, up to `max_iterations`, keeping the least overflowed
//! round.  A connection with no path at all fails the plan (`not_found`).
//!
//! `layout_feedback.blocking_clusters` groups the kept round's overflowing resources by touching
//! cells and names the footprints whose pads or keep-outs bound each group;
//! `placement_variable` is whether any group is bounded by a footprint at all (else only board
//! copper, board keep-outs and the edge close it, which no footprint move opens).
//!
//! Request: `{board_graph, rules, nets: [{pad_ids, trunk_pad_ids?}], layers, allow_vias, coarse_grid_mm?,
//! max_iterations?, capacity?, via_cost?, present_penalty?, history_penalty?,
//! resource_feedback?: {key: n}, max_expansions_per_connection?, deadline_ms?}`.  Resource keys
//! (`overflow_resource_feedback`, `resource_feedback`) are `node:<layer>:<x>:<y>`,
//! `edge:<layer>:<x1>:<y1>:<x2>:<y2>` and `via:<x>:<y>` at cell centres in mm, stable for one
//! grid.

use crate::proto::coded;
use crate::board::Pad;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::geom::{nm_to_mm, BBox, Nm, Pt, Shape};
use crate::search::{astar, expansion_budget, grid_nm, Deadline, Space, Stop};
use serde_json::{json, Map, Value};
use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap, HashSet};

type Cell = (i32, i32);

#[derive(Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Debug)]
enum Res {
    Node(i32, i32, u8),
    /// The boundary between cell `(i, j)` and its neighbour along x (`false`) or y (`true`).
    Edge(i32, i32, u8, bool),
    Via(i32, i32),
}

/// The edge resource of a step from `a` to its 4-neighbour `b` on `layer`.
fn edge(a: Cell, b: Cell, layer: u8) -> Res {
    let lo = (a.0.min(b.0), a.1.min(b.1));
    Res::Edge(lo.0, lo.1, layer, a.0 == b.0)
}

struct Params {
    layers: Vec<usize>,
    allow_vias: bool,
    max_iterations: usize,
    capacity: Option<u32>,
    via_cost: i64,
    present: i64,
    history: i64,
    feedback: HashMap<String, i64>,
    budget: usize,
    deadline: Deadline,
}

fn f64_or(v: &Value, key: &str, default: f64) -> f64 {
    v.get(key).and_then(Value::as_f64).unwrap_or(default)
}

/// A quarter of the smallest distance between two requested pads.
fn auto_grid(pads: &[&Pad]) -> Option<Nm> {
    let mut best: Option<f64> = None;
    for (i, a) in pads.iter().enumerate() {
        for b in &pads[i + 1..] {
            let d = a.center.dist(b.center);
            if d > 0.0 && best.is_none_or(|x| d < x) {
                best = Some(d);
            }
        }
    }
    best.map(|d| (d / 4.0) as Nm)
}

/// Union-find root of `x`, halving the path.
fn find(root: &mut [usize], x: usize) -> usize {
    let mut x = x;
    while root[x] != x {
        root[x] = root[root[x]];
        x = root[x];
    }
    x
}

/// A net's connection: `(from, to, tee)`; a tee joins `from` onto any cell the net already
/// holds, `to` (the nearest trunk pad) naming it in reports.
type Link = (usize, usize, bool);

/// The net's connections: the trunk's MST, then every other pad teeing onto it (no trunk: the
/// MST of all pads).
fn links(pads: &[usize], trunk: &[usize], board_pads: &[Pad]) -> Vec<Link> {
    if trunk.is_empty() {
        return mst(pads, board_pads).into_iter().map(|(a, b)| (a, b, false)).collect();
    }
    let mut out: Vec<Link> = mst(trunk, board_pads).into_iter().map(|(a, b)| (a, b, false)).collect();
    for &p in pads.iter().filter(|p| !trunk.contains(p)) {
        let c = board_pads[p].center;
        let near = *trunk
            .iter()
            .min_by(|&&a, &&b| board_pads[a].center.dist(c).total_cmp(&board_pads[b].center.dist(c)))
            .expect("a trunk has pads");
        out.push((p, near, true));
    }
    out
}

/// Kruskal over pad-centre distances, ties broken by pad order.
fn mst(pads: &[usize], board_pads: &[Pad]) -> Vec<(usize, usize)> {
    let mut edges = vec![];
    for i in 0..pads.len() {
        for j in i + 1..pads.len() {
            let d = board_pads[pads[i]].center.dist(board_pads[pads[j]].center);
            edges.push((d, i, j));
        }
    }
    edges.sort_by(|a, b| a.0.total_cmp(&b.0).then((a.1, a.2).cmp(&(b.1, b.2))));
    let mut root: Vec<usize> = (0..pads.len()).collect();
    let mut out = vec![];
    for (_, i, j) in edges {
        let (a, b) = (find(&mut root, i), find(&mut root, j));
        if a != b {
            root[a] = b;
            out.push((pads[i], pads[j]));
        }
    }
    out
}

/// The cells a net may use and what they hold, computed on first use.
struct Grid<'a> {
    s: &'a Session,
    scene: Scene,
    grid: Nm,
    /// Lattice bounds (cells).
    bounds: (i32, i32, i32, i32),
    capacity: Option<u32>,
    caps: RefCell<HashMap<(i64, Res), u32>>,
}

impl Grid<'_> {
    fn at(&self, c: Cell) -> Pt {
        Pt::new(c.0 as Nm * self.grid, c.1 as Nm * self.grid)
    }

    fn cell(&self, p: Pt) -> Cell {
        (
            (p.x as f64 / self.grid as f64).round() as i32,
            (p.y as f64 / self.grid as f64).round() as i32,
        )
    }

    fn inside(&self, c: Cell) -> bool {
        let (x0, y0, x1, y1) = self.bounds;
        c.0 >= x0 && c.0 <= x1 && c.1 >= y0 && c.1 <= y1
    }

    fn free(&self, net: i64, layers: u64, shape: Shape, hole: Option<Shape>) -> bool {
        let x = Copper {
            kind: if hole.is_some() { Kind::Via } else { Kind::Track },
            object_id: String::new(),
            net,
            layers,
            shape,
            hole,
            unplated: false,
            floor: 0,
        };
        !self.s.blocked(&x, &self.scene)
    }

    /// Free lanes of `net`'s track on `layer` running from `a` to `b` (axis-parallel), side by
    /// side a track pitch apart within a cell of the line.
    fn lanes(&self, net: i64, a: Pt, b: Pt, layer: usize) -> u32 {
        let rules = &self.s.rules;
        let width = rules.track_width(net);
        let pitch = width + rules.net_clearance(net);
        let n = (self.grid / 2) / pitch.max(1);
        let along_x = a.y == b.y;
        (-n..=n)
            .filter(|k| {
                let off = k * pitch;
                let (p, q) = if along_x {
                    (Pt::new(a.x, a.y + off), Pt::new(b.x, b.y + off))
                } else {
                    (Pt::new(a.x + off, a.y), Pt::new(b.x + off, b.y))
                };
                self.free(net, 1 << layer, Shape::capsule(p, q, width / 2), None)
            })
            .count() as u32
    }

    fn cap(&self, net: i64, r: Res) -> u32 {
        if let Some(&c) = self.caps.borrow().get(&(net, r)) {
            return c;
        }
        let c = match r {
            // A cell holds as many tracks as cross it in its better direction.
            Res::Node(i, j, l) => {
                let (c, h) = (self.at((i, j)), self.grid / 2);
                let x = self.lanes(net, Pt::new(c.x - h, c.y), Pt::new(c.x + h, c.y), l as usize);
                let y = self.lanes(net, Pt::new(c.x, c.y - h), Pt::new(c.x, c.y + h), l as usize);
                x.max(y)
            }
            // A boundary holds the tracks that run from one cell centre to the other.
            Res::Edge(i, j, l, along_y) => {
                let next = if along_y { (i, j + 1) } else { (i + 1, j) };
                self.lanes(net, self.at((i, j)), self.at(next), l as usize)
            }
            Res::Via(i, j) => {
                let (size, drill) = self.s.rules.via_for(net);
                let site = size + self.s.rules.net_clearance(net);
                let per_axis = (self.grid / site.max(1)).max(1);
                let centre = self.at((i, j));
                let mut free = 0;
                for a in 0..per_axis {
                    for b in 0..per_axis {
                        let p = Pt::new(
                            centre.x - self.grid / 2 + (2 * a + 1) * self.grid / (2 * per_axis),
                            centre.y - self.grid / 2 + (2 * b + 1) * self.grid / (2 * per_axis),
                        );
                        let all = self.s.board.all_layers();
                        if self.free(net, all, Shape::circle(p, size / 2), Some(Shape::circle(p, drill / 2))) {
                            free += 1;
                        }
                    }
                }
                free
            }
        };
        let c = if c > 0 { self.capacity.unwrap_or(c) } else { 0 };
        self.caps.borrow_mut().insert((net, r), c);
        c
    }
}

fn key(g: &Grid, r: Res) -> String {
    let mm = |v: i32| format!("{}", nm_to_mm(v as Nm * g.grid));
    match r {
        Res::Node(i, j, l) => format!("node:{}:{}:{}", g.s.board.layers[l as usize].name, mm(i), mm(j)),
        Res::Edge(i, j, l, along_y) => {
            let (ni, nj) = if along_y { (i, j + 1) } else { (i + 1, j) };
            format!("edge:{}:{}:{}:{}:{}", g.s.board.layers[l as usize].name, mm(i), mm(j), mm(ni), mm(nj))
        }
        Res::Via(i, j) => format!("via:{}:{}", mm(i), mm(j)),
    }
}

/// One round's usage: per resource, the nets using it.
#[derive(Default, Clone)]
struct Usage {
    nets: HashMap<Res, Vec<i64>>,
}

impl Usage {
    fn add(&mut self, r: Res, net: i64) {
        let users = self.nets.entry(r).or_default();
        if !users.contains(&net) {
            users.push(net);
        }
    }
}

struct Edge<'a> {
    g: &'a Grid<'a>,
    p: &'a Params,
    net: i64,
    usage: &'a Usage,
    history: &'a HashMap<Res, i64>,
    feedback: &'a HashMap<Res, i64>,
    /// Cells near the connection's own pads: always passable.
    lenient: HashSet<Cell>,
    goals: HashSet<(i32, i32, u8)>,
    goal_cells: Vec<Cell>,
}

impl Edge<'_> {
    fn price(&self, r: Res) -> Option<i64> {
        let cap = self.g.cap(self.net, r);
        let lenient = match r {
            Res::Node(i, j, _) | Res::Via(i, j) => self.lenient.contains(&(i, j)),
            Res::Edge(i, j, _, along_y) => {
                let next = if along_y { (i, j + 1) } else { (i + 1, j) };
                self.lenient.contains(&(i, j)) && self.lenient.contains(&next)
            }
        };
        if cap == 0 && !lenient {
            return None;
        }
        let users = self.usage.nets.get(&r);
        if users.is_some_and(|u| u.contains(&self.net)) {
            return Some(0);
        }
        let used = users.map_or(0, Vec::len) as i64;
        let over = (used + 1 - cap.max(1) as i64).max(0);
        let hist = self.history.get(&r).copied().unwrap_or(0) + self.feedback.get(&r).copied().unwrap_or(0);
        Some(self.p.history * hist + self.p.present * over)
    }
}

impl Space for Edge<'_> {
    type State = (i32, i32, u8);

    fn successors(&mut self, s: Self::State, out: &mut Vec<(Self::State, i64)>) {
        let (i, j, l) = s;
        for (di, dj) in [(1, 0), (-1, 0), (0, 1), (0, -1)] {
            let n = (i + di, j + dj);
            if !self.g.inside(n) {
                continue;
            }
            let (Some(c), Some(e)) = (self.price(Res::Node(n.0, n.1, l)), self.price(edge((i, j), n, l))) else {
                continue;
            };
            out.push(((n.0, n.1, l), 1 + c + e));
        }
        if self.p.allow_vias {
            let Some(via) = self.price(Res::Via(i, j)) else {
                return;
            };
            for &m in &self.p.layers {
                if m as u8 != l {
                    if let Some(c) = self.price(Res::Node(i, j, m as u8)) {
                        out.push(((i, j, m as u8), self.p.via_cost + via + c));
                    }
                }
            }
        }
    }

    fn heuristic(&self, s: Self::State) -> i64 {
        let d = self
            .goal_cells
            .iter()
            .map(|c| ((c.0 - s.0).abs() + (c.1 - s.1).abs()) as i64)
            .min()
            .unwrap_or(0);
        let off_layer = !self.goals.iter().any(|g| g.2 == s.2);
        d + if off_layer { self.p.via_cost } else { 0 }
    }

    fn is_goal(&self, s: Self::State) -> bool {
        self.goals.contains(&s)
    }
}

/// The cells within a pad's reach (its half-diagonal plus a cell) of its centre.
fn near(g: &Grid, pad: &Pad) -> Vec<Cell> {
    let b = pad.shape.bbox();
    let reach = (((b.x1 - b.x0) as f64).hypot((b.y1 - b.y0) as f64) / 2.0) as Nm + g.grid;
    let c = g.cell(pad.center);
    let n = (reach / g.grid) as i32 + 1;
    let mut out = vec![];
    for di in -n..=n {
        for dj in -n..=n {
            let cell = (c.0 + di, c.1 + dj);
            if g.at(cell).dist(pad.center) <= reach as f64 {
                out.push(cell);
            }
        }
    }
    out
}

struct Routed {
    net: i64,
    start: usize,
    end: usize,
    path: Vec<(i32, i32, u8)>,
}

struct NotFound {
    net: i64,
    start: usize,
    end: usize,
    stop: Stop,
    expanded: usize,
}

/// One round: every connection of every net over `history`.
fn round(
    g: &Grid,
    p: &Params,
    nets: &[(i64, Vec<usize>, Vec<Link>, bool)],
    history: &HashMap<Res, i64>,
    feedback: &HashMap<Res, i64>,
    expanded: &mut usize,
) -> Result<(Vec<Routed>, Usage), NotFound> {
    let pads = &g.s.board.pads;
    let mut usage = Usage::default();
    let mut routed = vec![];
    for (net, _, edges, _) in nets {
        for &(a, b, tee) in edges {
            let layers_of = |pad: &Pad| -> Vec<u8> {
                p.layers.iter().filter(|&&l| pad.layers & (1 << l) != 0).map(|&l| l as u8).collect()
            };
            let (sa, sb) = (g.cell(pads[a].center), g.cell(pads[b].center));
            let mut lenient: HashSet<Cell> = near(g, &pads[a]).into_iter().collect();
            lenient.extend(near(g, &pads[b]));
            let mut goals: HashSet<(i32, i32, u8)> = layers_of(&pads[b]).into_iter().map(|l| (sb.0, sb.1, l)).collect();
            let mut goal_cells = vec![sb];
            if tee {
                // A branch tees onto any cell its net already holds.
                for r in usage.nets.iter().filter(|(_, n)| n.contains(net)).map(|(r, _)| *r) {
                    if let Res::Node(i, j, l) = r {
                        goals.insert((i, j, l));
                        goal_cells.push((i, j));
                    }
                }
            }
            let mut space = Edge {
                g,
                p,
                net: *net,
                usage: &usage,
                history,
                feedback,
                lenient,
                goals,
                goal_cells,
            };
            let starts: Vec<((i32, i32, u8), i64)> =
                layers_of(&pads[a]).into_iter().map(|l| ((sa.0, sa.1, l), 0)).collect();
            let out = astar(&mut space, &starts, p.budget, p.deadline);
            *expanded += out.expanded;
            if out.stop != Stop::Found {
                return Err(NotFound { net: *net, start: a, end: b, stop: out.stop, expanded: out.expanded });
            }
            for w in out.path.windows(2) {
                if w[0].2 != w[1].2 {
                    usage.add(Res::Via(w[0].0, w[0].1), *net);
                }
            }
            for w in out.path.windows(2) {
                if w[0].2 == w[1].2 {
                    usage.add(edge((w[0].0, w[0].1), (w[1].0, w[1].1), w[0].2), *net);
                }
            }
            for &(i, j, l) in &out.path {
                usage.add(Res::Node(i, j, l), *net);
            }
            routed.push(Routed { net: *net, start: a, end: b, path: out.path });
        }
    }
    Ok((routed, usage))
}

/// Overflowing resources: `(resource, usage, capacity, overflow)` -- the capacity the most
/// constrained user sees.
fn overflow(g: &Grid, usage: &Usage) -> Vec<(Res, usize, u32, i64)> {
    let mut out: Vec<(Res, usize, u32, i64)> = usage
        .nets
        .iter()
        .filter_map(|(&r, users)| {
            let cap = users.iter().map(|&n| g.cap(n, r)).min().unwrap_or(0).max(1);
            let over = users.len() as i64 - cap as i64;
            (over > 0).then_some((r, users.len(), cap, over))
        })
        .collect();
    out.sort_by(|a, b| b.3.cmp(&a.3).then(a.0.cmp(&b.0)));
    out
}

/// A pad's escape: per direction, the free lanes of its net leaving it on the plan's layers.
fn escape(g: &Grid, p: &Params, pad: &Pad, demand: usize) -> Value {
    let net = pad.net;
    let b = pad.shape.bbox();
    let (hx, hy) = ((b.x1 - b.x0) / 2, (b.y1 - b.y0) / 2);
    let rules = &g.s.rules;
    let width = rules.track_width(net);
    let pitch = width + rules.net_clearance(net);
    let mut directions = vec![];
    let mut total = 0;
    for (name, dx, dy) in [("x_plus", 1, 0), ("x_minus", -1, 0), ("y_plus", 0, 1), ("y_minus", 0, -1)] {
        let (along, across) = if dx != 0 { (hx, hy) } else { (hy, hx) };
        let n = across / pitch.max(1);
        let reach = along + 2 * pitch;
        let mut cap = 0;
        let mut layers = vec![];
        for &l in p.layers.iter().filter(|&&l| pad.layers & (1 << l) != 0) {
            let mut free = 0;
            for k in -n..=n {
                let off = k * pitch;
                let (a, e) = if dx != 0 {
                    (Pt::new(pad.center.x, pad.center.y + off), Pt::new(pad.center.x + dx * reach, pad.center.y + off))
                } else {
                    (Pt::new(pad.center.x + off, pad.center.y), Pt::new(pad.center.x + off, pad.center.y + dy * reach))
                };
                if g.free(net, 1 << l, Shape::capsule(a, e, width / 2), None) {
                    free += 1;
                }
            }
            if free > 0 {
                layers.push(g.s.board.layers[l].name.clone());
            }
            cap += free;
        }
        total += cap;
        directions.push(json!({"direction": name, "capacity": cap, "layers": layers}));
    }
    json!({"pad_id": pad.id, "reference": pad.reference, "pad_number": pad.number, "demand": demand,
           "capacity": total, "deficit": demand.saturating_sub(total), "directions": directions})
}

/// The cells a resource spans and its layer mask on the plan's layers.
fn span(r: Res, layers: &[usize]) -> (Vec<Cell>, u64) {
    match r {
        Res::Node(i, j, l) => (vec![(i, j)], 1 << l),
        Res::Edge(i, j, l, along_y) => (vec![(i, j), if along_y { (i, j + 1) } else { (i + 1, j) }], 1 << l),
        Res::Via(i, j) => (vec![(i, j)], layers.iter().fold(0, |m, &l| m | 1 << l)),
    }
}

/// The overflowing resources grouped by touching cells (any layer): per group its region (the
/// cells' squares), the nets squeezed into it, and the footprints whose pads or keep-outs come
/// within a track and its clearance of the region -- the objects that leave it short of room.
fn blocking_clusters(g: &Grid, p: &Params, usage: &Usage, over: &[(Res, usize, u32, i64)]) -> Vec<Value> {
    let spans: Vec<(Vec<Cell>, u64)> = over.iter().map(|o| span(o.0, &p.layers)).collect();
    let mut root: Vec<usize> = (0..over.len()).collect();
    for a in 0..over.len() {
        for b in a + 1..over.len() {
            let touch = spans[a].0.iter().any(|x| spans[b].0.iter().any(|y| (x.0 - y.0).abs() <= 1 && (x.1 - y.1).abs() <= 1));
            if touch {
                let (ra, rb) = (find(&mut root, a), find(&mut root, b));
                root[ra] = rb;
            }
        }
    }
    let mut groups: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    for a in 0..over.len() {
        let r = find(&mut root, a);
        groups.entry(r).or_default().push(a);
    }
    let board = &g.s.board;
    let rules = &g.s.rules;
    let mut out: Vec<(i64, Value)> = vec![];
    for members in groups.values() {
        let (mut cells, mut mask, mut nets, mut keys, mut overflow) = (vec![], 0u64, vec![], vec![], 0i64);
        for &m in members {
            cells.extend(spans[m].0.iter().copied());
            mask |= spans[m].1;
            nets.extend(usage.nets[&over[m].0].iter().copied());
            keys.push(key(g, over[m].0));
            overflow += over[m].3;
        }
        nets.sort();
        nets.dedup();
        keys.sort();
        let h = g.grid / 2;
        let mut region = BBox::empty();
        for &c in &cells {
            let q = g.at(c);
            region.add(Pt::new(q.x - h, q.y - h));
            region.add(Pt::new(q.x + h, q.y + h));
        }
        let reach = nets.iter().map(|&n| rules.track_width(n) / 2 + rules.net_clearance(n)).max().unwrap_or(0);
        let near = region.inflate(reach);
        let mut pad_ids = vec![];
        let mut footprints: BTreeMap<&str, &str> = BTreeMap::new();
        for pad in &board.pads {
            if (pad.layers & mask != 0 || pad.hole.is_some()) && pad.shape.bbox().overlaps(&near) {
                pad_ids.push(pad.id.as_str());
                if !pad.footprint_id.is_empty() {
                    footprints.insert(&pad.footprint_id, &pad.reference);
                }
            }
        }
        for k in &board.keepouts {
            let Some(owner) = &k.owner else { continue };
            let mut b = BBox::empty();
            k.outline.iter().for_each(|q| b.add(*q));
            if k.layers & mask != 0 && b.overlaps(&near) {
                let reference = board.footprints.iter().find(|f| &f.id == owner).map_or("", |f| f.reference.as_str());
                footprints.entry(owner).or_insert(reference);
            }
        }
        pad_ids.sort();
        let layers: Vec<&str> = p.layers.iter().filter(|&&l| mask & (1 << l) != 0).map(|&l| board.layers[l].name.as_str()).collect();
        out.push((overflow, json!({
            "region": {"min_x_mm": nm_to_mm(region.x0), "min_y_mm": nm_to_mm(region.y0),
                       "max_x_mm": nm_to_mm(region.x1), "max_y_mm": nm_to_mm(region.y1)},
            "layers": layers, "overflow": overflow, "nets": nets, "resource_keys": keys,
            "footprint_ids": footprints.keys().collect::<Vec<_>>(),
            "references": footprints.values().collect::<Vec<_>>(), "pad_ids": pad_ids})));
    }
    out.sort_by(|a, b| b.0.cmp(&a.0).then(a.1["resource_keys"][0].as_str().cmp(&b.1["resource_keys"][0].as_str())));
    out.into_iter().map(|c| c.1).collect()
}

fn mm(p: Pt) -> Value {
    json!([nm_to_mm(p.x), nm_to_mm(p.y)])
}

fn hotspot(g: &Grid, r: Res, usage: usize, cap: u32, over: i64, history: &HashMap<Res, i64>) -> Value {
    let hist = history.get(&r).copied().unwrap_or(0);
    match r {
        Res::Node(i, j, l) => json!({"kind": "node", "resource_key": key(g, r), "at": mm(g.at((i, j))),
            "layer": g.s.board.layers[l as usize].name, "usage": usage, "capacity": cap, "overflow": over,
            "history_cost": hist}),
        Res::Edge(i, j, l, along_y) => {
            let next = if along_y { (i, j + 1) } else { (i + 1, j) };
            json!({"kind": "edge", "resource_key": key(g, r), "start": mm(g.at((i, j))), "end": mm(g.at(next)),
                "layer": g.s.board.layers[l as usize].name, "usage": usage, "capacity": cap, "overflow": over,
                "history_cost": hist})
        }
        Res::Via(i, j) => json!({"kind": "via", "resource_key": key(g, r), "at": mm(g.at((i, j))),
            "usage": usage, "capacity": cap, "overflow": over, "history_cost": hist}),
    }
}

/// A connection's cells as corridors: one polyline per layer run (corners only) and the via
/// points between them.
fn corridors(g: &Grid, path: &[(i32, i32, u8)]) -> (Vec<Value>, Vec<Value>) {
    let (mut runs, mut vias) = (vec![], vec![]);
    let mut run: Vec<Pt> = vec![];
    let mut layer = path[0].2;
    for &(i, j, l) in path {
        if l != layer {
            vias.push(mm(g.at((i, j))));
            runs.push(json!({"layer": g.s.board.layers[layer as usize].name, "points": run.iter().map(|p| mm(*p)).collect::<Vec<_>>()}));
            run = vec![];
            layer = l;
        }
        let p = g.at((i, j));
        let straight = run.len() >= 2 && {
            let (a, b) = (run[run.len() - 2], run[run.len() - 1]);
            (b.x - a.x).signum() == (p.x - b.x).signum() && (b.y - a.y).signum() == (p.y - b.y).signum()
        };
        if straight {
            run.pop();
        }
        if run.last() != Some(&p) {
            run.push(p);
        }
    }
    runs.push(json!({"layer": g.s.board.layers[layer as usize].name, "points": run.iter().map(|p| mm(*p)).collect::<Vec<_>>()}));
    (runs, vias)
}

pub fn plan_global_routes(s: &Session, params: &Value) -> Result<Value, String> {
    let board = &s.board;
    let entries = params
        .get("nets")
        .and_then(Value::as_array)
        .ok_or("plan_global_routes: nets is required")?;
    let pad_index = |id: &String| {
        board.pads.iter().position(|p| &p.id == id)
            .ok_or_else(|| coded("unknown_pad", format!("plan_global_routes: unknown pad {id}")))
    };
    let mut nets: Vec<(i64, Vec<usize>, Vec<Link>, bool)> = vec![];
    let mut seen = HashSet::new();
    for entry in entries {
        let pads = crate::board::string_list(entry.get("pad_ids")).iter().map(pad_index).collect::<Result<Vec<_>, _>>()?;
        let trunk = crate::board::string_list(entry.get("trunk_pad_ids")).iter().map(pad_index).collect::<Result<Vec<_>, _>>()?;
        if pads.len() < 2 || board.pads[pads[0]].net <= 0 || pads.iter().any(|&p| board.pads[p].net != board.pads[pads[0]].net) {
            return Err("plan_global_routes: each net is two or more pads of one net".into());
        }
        let net = board.pads[pads[0]].net;
        if !trunk.is_empty() && (trunk.len() < 2 || trunk.iter().any(|p| !pads.contains(p))) {
            return Err("plan_global_routes: trunk_pad_ids must be two or more of the net's pad_ids".into());
        }
        if !seen.insert(net) {
            return Err(format!("plan_global_routes: net {net} is listed twice"));
        }
        let edges = links(&pads, &trunk, &board.pads);
        nets.push((net, pads, edges, !trunk.is_empty()));
    }
    nets.sort_by_key(|n| n.0);
    let layer_names = crate::board::string_list(params.get("layers"));
    let layers: Vec<usize> = if layer_names.is_empty() {
        vec![0, board.layers.len() - 1]
    } else {
        layer_names
            .iter()
            .map(|n| board.layer_index(n).ok_or(format!("plan_global_routes: {n:?} is not a copper layer")))
            .collect::<Result<_, _>>()?
    };
    let allow_vias = params.get("allow_vias").and_then(Value::as_bool).unwrap_or(true) && layers.len() > 1;
    let requested: Vec<&Pad> = nets.iter().flat_map(|n| n.1.iter().map(|&p| &board.pads[p])).collect();
    let grid_mm = f64_or(params, "coarse_grid_mm", 0.0);
    let (grid, grid_source) = if grid_mm == 0.0 {
        (auto_grid(&requested).ok_or("plan_global_routes: no pad pitch to derive coarse_grid_mm from")?, "finest_pad_pitch")
    } else {
        (grid_nm(grid_mm, "plan_global_routes: coarse_grid_mm")?, "explicit")
    };
    let p = Params {
        layers,
        allow_vias,
        max_iterations: f64_or(params, "max_iterations", 8.0).max(1.0) as usize,
        capacity: params.get("capacity").and_then(Value::as_u64).map(|c| c as u32),
        via_cost: f64_or(params, "via_cost", 4.0) as i64,
        present: f64_or(params, "present_penalty", 4.0) as i64,
        history: f64_or(params, "history_penalty", 2.0) as i64,
        feedback: params
            .get("resource_feedback")
            .and_then(Value::as_object)
            .map(|m| m.iter().filter_map(|(k, v)| v.as_i64().map(|v| (k.clone(), v))).collect())
            .unwrap_or_default(),
        budget: expansion_budget(
            f64_or(params, "max_expansions_per_connection", 100_000.0),
            "plan_global_routes: max_expansions_per_connection",
        )?,
        deadline: Deadline::after_ms(f64_or(params, "deadline_ms", 60_000.0), "plan_global_routes: deadline_ms")?,
    };
    let mut bb = BBox::empty();
    if board.outline.outer.len() >= 3 {
        board.outline.outer.iter().for_each(|q| bb.add(*q));
    } else {
        s.copper().iter().for_each(|c| {
            let b = c.bbox();
            bb.add(Pt::new(b.x0, b.y0));
            bb.add(Pt::new(b.x1, b.y1));
        });
    }
    let g = Grid {
        s,
        scene: Scene { copper: vec![], gone: HashSet::new() },
        grid,
        bounds: (
            (bb.x0 as f64 / grid as f64).floor() as i32,
            (bb.y0 as f64 / grid as f64).floor() as i32,
            (bb.x1 as f64 / grid as f64).ceil() as i32,
            (bb.y1 as f64 / grid as f64).ceil() as i32,
        ),
        capacity: p.capacity,
        caps: RefCell::new(HashMap::new()),
    };
    // Feedback keys name resources; only those on this grid count.
    let mut feedback = HashMap::new();
    if !p.feedback.is_empty() {
        let (x0, y0, x1, y1) = g.bounds;
        for i in x0..=x1 {
            for j in y0..=y1 {
                let mut rs = vec![Res::Via(i, j)];
                for &l in &p.layers {
                    rs.extend([Res::Node(i, j, l as u8), Res::Edge(i, j, l as u8, false), Res::Edge(i, j, l as u8, true)]);
                }
                for r in rs {
                    if let Some(&v) = p.feedback.get(&key(&g, r)) {
                        feedback.insert(r, v);
                    }
                }
            }
        }
    }
    let context = json!({"board_hash": board.source_sha256,
        "layers": p.layers.iter().map(|&l| board.layers[l].name.clone()).collect::<Vec<_>>(),
        "track_width_mm": nm_to_mm(s.rules.track_width), "clearance_mm": nm_to_mm(s.rules.clearance)});
    // Pad escapes: demand is a pad's degree in its net's tree.
    let mut escapes: BTreeMap<i64, Vec<Value>> = BTreeMap::new();
    for (net, pads, edges, _) in &nets {
        for &pad in pads {
            let demand = edges.iter().filter(|e| e.0 == pad || (e.1 == pad && !e.2)).count();
            escapes.entry(*net).or_default().push(escape(&g, &p, &board.pads[pad], demand));
        }
    }
    let deficits: Vec<Value> = escapes
        .values()
        .flatten()
        .filter(|e| e["deficit"].as_u64().unwrap_or(0) > 0)
        .cloned()
        .collect();
    let deficit_total: u64 = deficits.iter().map(|e| e["deficit"].as_u64().unwrap_or(0)).sum();
    let mut history: HashMap<Res, i64> = HashMap::new();
    let mut expanded = 0;
    let mut best: Option<(i64, usize, Vec<Routed>, Usage, Vec<(Res, usize, u32, i64)>, HashMap<Res, i64>)> = None;
    for iteration in 1..=p.max_iterations {
        let (routed, usage) = match round(&g, &p, &nets, &history, &feedback, &mut expanded) {
            Ok(r) => r,
            Err(nf) => {
                let pads = &board.pads;
                let kind = if nf.stop == Stop::Exhausted { "geometry" } else { "budget" };
                let reason = format!(
                    "no coarse path for net {} from {} to {} ({})",
                    board.net_name(nf.net), pads[nf.start].id, pads[nf.end].id, nf.stop.name());
                let unreached = json!({"net": nf.net, "edge": [pads[nf.start].id, pads[nf.end].id], "expanded": nf.expanded});
                return Ok(json!({"success": false, "status": if kind == "geometry" { "not_found" } else { "budget_exhausted" },
                    "failure_kind": kind, "classification": kind, "failure_reason": reason,
                    "failure_evidence": {"net": nf.net, "start_pad_id": pads[nf.start].id, "end_pad_id": pads[nf.end].id,
                                         "coarse_grid_mm": nm_to_mm(grid)},
                    "planner": "routing-engine.coarse", "iterations": iteration, "context": context,
                    "metrics": {"coarse_grid_mm": nm_to_mm(grid), "coarse_grid_source": grid_source, "expanded": expanded},
                    "layout_feedback": {"schema_version": "pcb_layout_feedback.v1", "required": true,
                        "reason": "global_route_not_found", "failure_kind": kind, "pad_escape_deficits": deficits,
                        "unreached_connections": [unreached], "channel_overflow": [], "blocking_clusters": [],
                        "feedback_resource_count": 0}}));
            }
        };
        let over = overflow(&g, &usage);
        let total: i64 = over.iter().map(|o| o.3).sum();
        let better = best.as_ref().is_none_or(|b| total < b.0);
        let done = over.is_empty();
        let next_history = {
            let mut h = history.clone();
            for o in &over {
                *h.entry(o.0).or_insert(0) += o.3;
            }
            h
        };
        if better {
            best = Some((total, iteration, routed, usage, over, history.clone()));
        }
        if done || p.deadline.passed() {
            break;
        }
        history = next_history;
    }
    let (total, iterations, routed, usage, over, hist) = best.expect("at least one round");
    let routable = total == 0 && deficit_total == 0;
    let hotspots: Vec<Value> = over.iter().map(|o| hotspot(&g, o.0, o.1, o.2, o.3, &hist)).collect();
    let clusters = blocking_clusters(&g, &p, &usage, &over);
    let placement_variable = clusters.iter().any(|c| c["footprint_ids"].as_array().is_some_and(|f| !f.is_empty()));
    let feedback_out: Map<String, Value> = {
        let mut m: Vec<(String, i64)> = over.iter().map(|o| (key(&g, o.0), o.3)).collect();
        m.sort();
        m.into_iter().map(|(k, v)| (k, json!(v))).collect()
    };
    let mut net_reports = vec![];
    let mut order = vec![];
    for (net, pads, edges, trunked) in &nets {
        let mine: Vec<&Routed> = routed.iter().filter(|r| r.net == *net).collect();
        let (mut steps, mut vias, mut net_over, mut net_hist) = (0usize, 0usize, 0i64, 0i64);
        let mut connections = vec![];
        for r in &mine {
            let (runs, via_points) = corridors(&g, &r.path);
            steps += r.path.len() - 1;
            vias += via_points.len();
            for &(i, j, l) in &r.path {
                let res = Res::Node(i, j, l);
                net_over += over.iter().filter(|o| o.0 == res).map(|o| o.3).sum::<i64>();
                net_hist += hist.get(&res).copied().unwrap_or(0);
            }
            connections.push(json!({"start_pad_id": board.pads[r.start].id, "end_pad_id": board.pads[r.end].id,
                "corridors": runs, "via_points": via_points, "grid_step_count": r.path.len() - 1}));
        }
        let escape = escapes.remove(net).unwrap_or_default();
        let deficit: u64 = escape.iter().map(|e| e["deficit"].as_u64().unwrap_or(0)).sum();
        let metrics = json!({"grid_step_count": steps, "via_count": vias, "overflow": net_over,
            "history_cost": net_hist, "pad_escape_deficit": deficit});
        let pad_ids: Vec<&str> = pads.iter().map(|&p| board.pads[p].id.as_str()).collect();
        order.push((deficit, net_over, steps, *net, json!({"net": net, "net_name": board.net_name(*net),
            "pad_ids": pad_ids, "metrics": metrics})));
        net_reports.push(json!({"net": net, "net_name": board.net_name(*net), "pad_ids": pad_ids,
            "topology_kind": if *trunked { "signal_path_trunk" } else { "euclidean_mst" },
            "topology": edges.iter().map(|e| json!({"start_pad_id": board.pads[e.0].id, "end_pad_id": board.pads[e.1].id,
                                                    "attach_to": if e.2 { "net_copper" } else { "pad" }})).collect::<Vec<_>>(),
            "connections": connections, "pad_escape": escape, "metrics": metrics}));
    }
    order.sort_by(|a, b| b.0.cmp(&a.0).then(b.1.cmp(&a.1)).then(b.2.cmp(&a.2)).then(a.3.cmp(&b.3)));
    Ok(json!({
        "success": routable, "status": if routable { "routable" } else { "congested" },
        "classification": if routable { Value::Null } else { json!("unknown") },
        "planner": "routing-engine.coarse", "iterations": iterations,
        "nets": net_reports,
        "detailed_route_order": order.into_iter().map(|o| o.4).collect::<Vec<_>>(),
        "congestion_hotspots": hotspots,
        "overflow_resource_feedback": feedback_out,
        "metrics": {"net_count": nets.len(), "connection_count": routed.len(), "overflow": total,
            "max_resource_usage": over.iter().map(|o| o.1).max().unwrap_or(0), "expanded": expanded,
            "coarse_grid_mm": nm_to_mm(grid), "coarse_grid_source": grid_source, "via_cost": p.via_cost,
            "capacity": p.capacity, "pad_escape_deficit": deficit_total, "feedback_resource_count": feedback.len()},
        "layout_feedback": {"schema_version": "pcb_layout_feedback.v1", "required": !routable,
            "reason": if routable { Value::Null } else { json!("pad_escape_or_channel_capacity") },
            "pad_escape_deficits": deficits, "channel_overflow": hotspots.clone(),
            "blocking_clusters": clusters, "placement_variable": placement_variable,
            "feedback_resource_count": feedback.len()},
        "context": context,
    }))
}
