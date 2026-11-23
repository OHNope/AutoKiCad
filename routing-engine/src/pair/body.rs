//! The coupled body: its search state and space, the distance field heuristic, the centreline and lanes, and their emission as copper.

use super::*;

/// A body state; `i == GOAL_I` is a goal reached, `j` the goal pose.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub(super) struct St {
    pub(super) i: i32,
    pub(super) j: i32,
    pub(super) layer: u8,
    pub(super) dir: u8,
    /// Accumulated 45-degree turns (|rot| <= 4: a turn-back is a U); the goal's skew needs it.
    pub(super) rot: i8,
    pub(super) ahead: u8,
    pub(super) side: i8,
    pub(super) vias: u8,
}

pub(super) const GOAL_I: i32 = i32::MIN;

/// Room kept for skew bumps: lane `lane`'s steps that leave less than `height` clear on its
/// outer side (away from its partner, where its bumps bulge) cost `ROOM_WEIGHT` per nm.
pub(super) struct Room {
    pub(super) lane: usize,
    pub(super) height: Nm,
}

/// What a step of the room-keeping lane without its bump room costs, per nm of step: a run
/// hugging copper on that side costs as much again as its length, so the body moves out when
/// that is shorter than hugging.
const ROOM_WEIGHT: f64 = 1.0;

pub(super) struct Body<'p, 'a> {
    pub(super) pair: &'p Pair<'a>,
    /// What the lanes keep clear of: the board, and the fan-outs of a pose pair being retried.
    pub(super) scene: &'p Scene,
    pub(super) goals: &'p [Pose],
    /// Goal poses by the state that arrives on them: node, layer, arriving heading, side.
    pub(super) goal_at: HashMap<(i32, i32, u8, u8, i8), Vec<usize>>,
    pub(super) window: (i32, i32, i32, i32),
    pub(super) moves: HashMap<(i32, i32, u8, u8, u8, i8), bool>,
    pub(super) vias: HashMap<(i32, i32, u8, u8, u8, i8), bool>,
    /// The bump room kept, and per step whether it is there.
    pub(super) room: Option<&'p Room>,
    pub(super) roomy: HashMap<(i32, i32, u8, u8, u8, i8), bool>,
    /// Per node, heading and side: what both lanes pay to reach it (`passage`).
    pub(super) priced: HashMap<(i32, i32, u8, i8), i64>,
    /// Per body side (+1, -1): cost to the nearest goal that side arrives on, per (layer,
    /// node) over passable nodes (`distance_field`).
    pub(super) field: [Field; 2],
}

impl Body<'_, '_> {
    pub(super) fn step(&self, dir: usize) -> Nm {
        if dir.is_multiple_of(2) {
            self.pair.grid
        } else {
            (self.pair.grid as f64 * std::f64::consts::SQRT_2).round() as Nm
        }
    }

    /// One lattice step from node (i, j) on `layer`, entering along `din` and leaving along
    /// `dout` (a 45-degree bend at the node when they differ), lanes on `side`.
    pub(super) fn move_clear(&mut self, i: i32, j: i32, layer: u8, din: usize, dout: usize, side: i8) -> bool {
        let key = (i, j, layer, din as u8, dout as u8, side);
        let scene = self.scene;
        if let Some(&ok) = self.moves.get(&key) {
            return ok;
        }
        let p = self.pair;
        let (x0, y0, x1, y1) = self.window;
        let (dx, dy) = DIRS[dout];
        let (ni, nj) = (i + dx as i32, j + dy as i32);
        let ok = ni >= x0 && ni <= x1 && nj >= y0 && nj <= y1 && {
            let (a, b) = (p.at(i, j), p.at(ni, nj));
            let (oi, oo) = (p.offsets(din, side, p.d), p.offsets(dout, side, p.d));
            let layer = layer as usize;
            (0..2).all(|l| {
                if din == dout {
                    p.lane_clear(l, layer, add(a, oo[l]), add(b, oo[l]), scene)
                } else {
                    let m = meet(add(a, oi[l]), din, add(a, oo[l]), dout);
                    p.lane_clear(l, layer, add(a, oi[l]), m, scene)
                        && p.lane_clear(l, layer, m, add(b, oo[l]), scene)
                }
            }) && p.corridor_clear(layer, a, b, scene)
        };
        self.moves.insert(key, ok);
        ok
    }

    /// Whether the room-keeping lane of one step (as `move_clear`) has its bump room clear: the
    /// lane widened by the room's height to its outer side.
    #[allow(clippy::too_many_arguments)]
    fn step_roomy(&mut self, room: &Room, i: i32, j: i32, layer: u8, din: usize, dout: usize, side: i8) -> bool {
        let key = (i, j, layer, din as u8, dout as u8, side);
        if let Some(&ok) = self.roomy.get(&key) {
            return ok;
        }
        let p = self.pair;
        let l = room.lane;
        let (dx, dy) = DIRS[dout];
        let (a, b) = (p.at(i, j), p.at(i + dx as i32, j + dy as i32));
        let (oi, oo) = (p.offsets(din, side, p.d)[l], p.offsets(dout, side, p.d)[l]);
        let pieces = if din == dout {
            vec![(add(a, oo), add(b, oo), dout)]
        } else {
            let m = meet(add(a, oi), din, add(a, oo), dout);
            vec![(add(a, oi), m, din), (m, add(b, oo), dout)]
        };
        let ok = pieces.into_iter().all(|(u, v, h)| {
            let up = p.offsets(h, side, room.height / 2)[l];
            !p.s.blocked(&track_copper(p.nets[l], layer as usize, add(u, up), add(v, up), p.hw + room.height / 2),
                         self.scene)
        });
        self.roomy.insert(key, ok);
        ok
    }

    /// What `n` steps along `dir` from (i, j), the first entering along `din`, owe for the bump
    /// room they lack (none without a room to keep).
    #[allow(clippy::too_many_arguments)]
    fn cramped(&mut self, i: i32, j: i32, layer: u8, din: usize, dir: usize, side: i8, n: i32) -> i64 {
        let Some(room) = self.room else {
            return 0;
        };
        let (dx, dy) = DIRS[dir];
        let mut owed = 0;
        for k in 0..n {
            let (ci, cj) = (i + dx as i32 * k, j + dy as i32 * k);
            if !self.step_roomy(room, ci, cj, layer, if k == 0 { din } else { dir }, dir, side) {
                owed += (self.step(dir) as f64 * ROOM_WEIGHT) as i64;
            }
        }
        owed
    }

    /// A via pair at node (i, j) across axis heading `dir`, from `layer` to `to`.
    pub(super) fn via_clear(&mut self, i: i32, j: i32, layer: u8, to: u8, dir: usize, side: i8) -> bool {
        let key = (i, j, layer, to, dir as u8, side);
        let scene = self.scene;
        if let Some(&ok) = self.vias.get(&key) {
            return ok;
        }
        let p = self.pair;
        let c = p.at(i, j);
        let (od, ov) = (p.offsets(dir, side, p.d), p.offsets(dir, side, p.via_half));
        let back = along(dir, p.ramp);
        let session = p.s;
        let via = |l: usize| {
            let at = add(c, ov[l]);
            Copper {
                kind: Kind::Via,
                object_id: String::new(),
                net: p.nets[l],
                layers: session.board.all_layers(),
                shape: Shape::circle(at, p.via.0 / 2),
                hole: Some(Shape::circle(at, p.via.1 / 2)),
                unplated: false,
                floor: 0,
            }
        };
        let vias = [via(0), via(1)];
        let ok = vias.iter().all(|v| !session.blocked(v, scene))
            && !session.conflict(&vias[0], &vias[1])
            && (0..2).all(|l| {
                let hole = add(c, ov[l]);
                p.ramp == 0
                    || (p.lane_clear(
                        l,
                        layer as usize,
                        add(add(c, neg(back)), od[l]),
                        hole,
                        scene,
                    ) && p.lane_clear(l, to as usize, hole, add(add(c, back), od[l]), scene))
            });
        self.vias.insert(key, ok);
        ok
    }

    /// Walk `n` steps along `dir` from (i, j), the first entering along `din`.
    #[allow(clippy::too_many_arguments)]
    pub(super) fn walk(
        &mut self,
        i: i32,
        j: i32,
        layer: u8,
        din: usize,
        dir: usize,
        side: i8,
        n: i32,
    ) -> Option<(i32, i32)> {
        let (dx, dy) = DIRS[dir];
        let (mut ci, mut cj) = (i, j);
        for k in 0..n {
            if !self.move_clear(ci, cj, layer, if k == 0 { din } else { dir }, dir, side) {
                return None;
            }
            ci += dx as i32;
            cj += dy as i32;
        }
        Some((ci, cj))
    }

    /// What the lanes of `n` steps along `dir` from (i, j) pay on their way: per lane and node,
    /// `STEP_WEIGHT` lattice steps for each soft pin-access corridor of another net it stands in,
    /// as `lattice` prices a node (a hard corridor is an obstacle, `Pair::lane_clear`), and the
    /// step into it under a connector body the pair does not end on (`cost.connector_bodies`,
    /// which a pair's lanes pay on every layer, so the price holds for any layer).
    fn passage(&mut self, i: i32, j: i32, dir: usize, side: i8, n: i32) -> i64 {
        let p = self.pair;
        let (dx, dy) = DIRS[dir];
        let mut owed = 0;
        for k in 1..=n {
            let (ci, cj) = (i + dx as i32 * k, j + dy as i32 * k);
            owed += *self.priced.entry((ci, cj, dir as u8, side)).or_insert_with(|| {
                let o = p.offsets(dir, side, p.d);
                let (from, to) = (p.at(ci - dx as i32, cj - dy as i32), p.at(ci, cj));
                (0..2)
                    .map(|l| {
                        p.access[l].at(add(to, o[l])).0 * STEP_WEIGHT * p.grid
                            + crate::cost::connector_body_cost(p.cost, p.nets[l], p.layers[0], add(from, o[l]), add(to, o[l]))
                    })
                    .sum::<i64>()
            });
        }
        owed
    }

    /// In negotiation: what the other batch nets and the congestion add to both lanes from
    /// node (i, j) to (ni, nj) along `dir` on `layer` (`len` long).
    #[allow(clippy::too_many_arguments)]
    pub(super) fn congestion(&self, i: i32, j: i32, ni: i32, nj: i32, layer: u8, dir: usize, side: i8, len: Nm) -> i64 {
        let Some(shared) = self.pair.shared else {
            return 0;
        };
        let p = self.pair;
        let (a, b) = (p.at(i, j), p.at(ni, nj));
        let o = p.offsets(dir, side, p.d);
        (0..2)
            .map(|l| shared.segment(&p.trace(l, self.scene), layer as usize, add(a, o[l]), add(b, o[l]), len))
            .sum()
    }

    /// In negotiation: what congestion adds to the via pair at node (i, j).
    pub(super) fn via_congestion(&self, i: i32, j: i32, dir: usize, side: i8) -> i64 {
        let Some(shared) = self.pair.shared else {
            return 0;
        };
        let p = self.pair;
        let o = p.offsets(dir, side, p.via_half);
        (0..2).map(|l| shared.via(&p.trace(l, self.scene), add(p.at(i, j), o[l]), p.via.0, p.s.board.all_layers()))
            .sum()
    }

    /// The goal's fan-out and the predicted skew (the goal's fan-out and the body's corners;
    /// the start's fan-out is not in the state), dearer past `skew_limit`.
    pub(super) fn goal_cost(&self, s: St, gi: usize) -> i64 {
        let g = &self.goals[gi];
        g.cost + self.pair.skew_price(corner_skew(self.pair.d, s.side, s.rot) + g.delta) as i64
    }
}

impl Space for Body<'_, '_> {
    type State = St;

    fn successors(&mut self, s: St, out: &mut Vec<(St, i64)>) {
        if s.i == GOAL_I {
            return;
        }
        if let Some(goals) = self
            .goal_at
            .get(&(s.i, s.j, s.layer, s.dir, s.side))
            .cloned()
        {
            for gi in goals {
                out.push((St { i: GOAL_I, j: gi as i32, ..s }, self.goal_cost(s, gi)));
            }
        }
        let p = self.pair;
        let dir = s.dir as usize;
        if let Some((ni, nj)) = self.walk(s.i, s.j, s.layer, dir, dir, s.side, 1) {
            out.push((
                St {
                    i: ni,
                    j: nj,
                    ahead: s.ahead.saturating_sub(1),
                    ..s
                },
                self.step(dir)
                    + self.congestion(s.i, s.j, ni, nj, s.layer, dir, s.side, self.step(dir))
                    + self.cramped(s.i, s.j, s.layer, dir, dir, s.side, 1)
                    + self.passage(s.i, s.j, dir, s.side, 1),
            ));
        }
        if s.ahead > 0 {
            return;
        }
        let bend = p.cost.of(p.nets[0]).bend_45;
        for by in [1i8, -1] {
            if (s.rot + by).abs() > 4 {
                continue;
            }
            let to = ((dir as i8 + by).rem_euclid(8)) as usize;
            if let Some((ni, nj)) = self.walk(s.i, s.j, s.layer, dir, to, s.side, p.k) {
                out.push((
                    St {
                        i: ni,
                        j: nj,
                        dir: to as u8,
                        rot: s.rot + by,
                        ahead: 0,
                        ..s
                    },
                    self.step(to) * p.k as Nm
                        + bend
                        + self.congestion(s.i, s.j, ni, nj, s.layer, to, s.side, self.step(to) * p.k as Nm)
                        + self.cramped(s.i, s.j, s.layer, dir, to, s.side, p.k)
                        + self.passage(s.i, s.j, to, s.side, p.k),
                ));
            }
        }
        if p.allow_vias && dir.is_multiple_of(2) && p.layers.len() > 1 {
            let price = p.via_price(s.vias as usize);
            if price < i64::MAX / 4 {
                for &to in &p.layers {
                    let to = to as u8;
                    if to == s.layer || !self.via_clear(s.i, s.j, s.layer, to, dir, s.side) {
                        continue;
                    }
                    if let Some((ni, nj)) = self.walk(s.i, s.j, to, dir, dir, s.side, p.k) {
                        out.push((
                            St {
                                i: ni,
                                j: nj,
                                layer: to,
                                ahead: 0,
                                vias: s.vias + 1,
                                ..s
                            },
                            price
                                + self.cramped(s.i, s.j, to, dir, dir, s.side, p.k)
                                + self.step(dir) * p.k as Nm
                                + self.via_congestion(s.i, s.j, dir, s.side)
                                + self.congestion(s.i, s.j, ni, nj, to, dir, s.side, self.step(dir) * p.k as Nm)
                                + self.passage(s.i, s.j, dir, s.side, p.k),
                        ));
                    }
                }
            }
        }
    }

    fn heuristic(&self, s: St) -> i64 {
        if s.i == GOAL_I {
            return 0;
        }
        (self.field[side_index(s.side)].get(s.layer, s.i, s.j) as f64 * HEURISTIC_WEIGHT) as i64
    }

    fn is_goal(&self, s: St) -> bool {
        s.i == GOAL_I
    }

    fn reopen(&self) -> bool {
        false
    }
}

/// A searched body: its centreline runs (layer, vertices) and the via joints between them.
#[derive(Clone)]
pub(super) struct Centre {
    pub(super) runs: Vec<(usize, Vec<Pt>)>,
}

pub(super) fn centreline(pair: &Pair, path: &[St]) -> Centre {
    let mut runs: Vec<(usize, Vec<Pt>)> =
        vec![(path[0].layer as usize, vec![pair.at(path[0].i, path[0].j)])];
    for w in path.windows(2) {
        let (a, b) = (w[0], w[1]);
        let (pa, pb) = (pair.at(a.i, a.j), pair.at(b.i, b.j));
        if b.layer != a.layer {
            runs.push((b.layer as usize, vec![pa]));
        } else if b.dir != a.dir {
            // A turn at `a`: the bend vertex is `a` itself (already the run's last point).
        }
        let run = &mut runs.last_mut().expect("a run").1;
        if run.last() != Some(&pb) {
            run.push(pb);
        }
    }
    for (_, pts) in runs.iter_mut() {
        let mut out: Vec<Pt> = vec![];
        for &p in pts.iter() {
            let n = out.len();
            if n >= 2 && heading(out[n - 2], out[n - 1]) == heading(out[n - 1], p) {
                out[n - 1] = p;
            } else {
                out.push(p);
            }
        }
        *pts = out;
    }
    Centre { runs }
}

/// Lane `lane`'s polyline per run: the centreline offset to its side, bends at the offset
/// lines' intersections, ramps out to the via pitch at the joints.
pub(super) fn lane_runs(pair: &Pair, centre: &Centre, side: i8, lane: usize) -> Vec<(usize, Vec<Pt>)> {
    let n = centre.runs.len();
    let mut out = vec![];
    for (r, (layer, pts)) in centre.runs.iter().enumerate() {
        let heads: Vec<usize> = pts
            .windows(2)
            .map(|w| heading(w[0], w[1]).expect("octilinear centreline"))
            .collect();
        let o = |h: usize| pair.offsets(h, side, pair.d)[lane];
        let mut lane_pts = vec![];
        if heads.is_empty() {
            out.push((*layer, lane_pts));
            continue;
        }
        if r > 0 {
            let h = heads[0];
            let hole = add(pts[0], pair.offsets(h, side, pair.via_half)[lane]);
            lane_pts.push(hole);
            if pair.ramp > 0 {
                lane_pts.push(add(add(pts[0], along(h, pair.ramp)), o(h)));
            }
        } else {
            lane_pts.push(add(pts[0], o(heads[0])));
        }
        for k in 1..pts.len() - 1 {
            let (h0, h1) = (heads[k - 1], heads[k]);
            lane_pts.push(meet(add(pts[k], o(h0)), h0, add(pts[k], o(h1)), h1));
        }
        let last = *pts.last().expect("points");
        let h = *heads.last().expect("heading");
        if r + 1 < n {
            if pair.ramp > 0 {
                lane_pts.push(add(add(last, neg(along(h, pair.ramp))), o(h)));
            }
            lane_pts.push(add(last, pair.offsets(h, side, pair.via_half)[lane]));
        } else {
            lane_pts.push(add(last, o(h)));
        }
        lane_pts.dedup();
        out.push((*layer, lane_pts));
    }
    out
}

/// Cost-to-go over the body's window: per layer and node, the cheapest octilinear walk to a goal
/// node plus that goal's cost through nodes whose lane span (a disk of half the pitch) no foreign copper enters,
/// a via (the role's first via price) between layers.  The body's heuristic: it sees the
/// obstacles a straight-line distance cannot, so the search does not flood behind them.
pub(super) struct Field {
    pub(super) window: (i32, i32, i32, i32),
    pub(super) width: usize,
    pub(super) layers: Vec<usize>,
    pub(super) cost: Vec<i64>,
}

impl Field {
    pub(super) fn index(&self, layer: u8, i: i32, j: i32) -> Option<usize> {
        let (x0, y0, x1, y1) = self.window;
        let l = self.layers.iter().position(|&x| x == layer as usize)?;
        (i >= x0 && i <= x1 && j >= y0 && j <= y1)
            .then(|| (l * ((y1 - y0 + 1) as usize) + (j - y0) as usize) * self.width + (i - x0) as usize)
    }

    pub(super) fn get(&self, layer: u8, i: i32, j: i32) -> i64 {
        self.index(layer, i, j).map_or(UNREACHED, |k| self.cost[k])
    }
}

/// A node no walk reaches: dear, but finite (the field is only a heuristic).
pub(super) const UNREACHED: i64 = 1 << 40;

pub(super) fn side_index(side: i8) -> usize {
    (side < 0) as usize
}

pub(super) fn distance_field(pair: &Pair, goals: &[&Pose], starts: &[Pose], window: (i32, i32, i32, i32)) -> Field {
    let (x0, y0, x1, y1) = window;
    let (w, h) = ((x1 - x0 + 1) as usize, (y1 - y0 + 1) as usize);
    let layers = pair.layers.clone();
    let mut field = Field { window, width: w, layers: layers.clone(), cost: vec![UNREACHED; w * h * layers.len()] };
    let mut free: Vec<Option<bool>> = vec![None; w * h * layers.len()];
    // The poses' own approaches (checked clear with the poses) pass, whatever their pads do:
    // `k` steps out, and on while the span still touches the pose's own pads (a pose may sit
    // on them).
    let own = |e: usize, at: Pt| {
        let disk = Shape::circle(at, pair.d);
        pair.ends[e].iter().any(|&p| pair.s.board.pads[p].shape.dist(&disk) <= 0.0)
    };
    for p in goals.iter().copied().chain(starts) {
        let (i, j) = pair.node_at(p.at);
        let (dx, dy) = DIRS[p.dir];
        let mut n = 0;
        loop {
            let (ni, nj) = (i + dx as i32 * n, j + dy as i32 * n);
            if n > pair.k && !own(p.end, pair.at(ni, nj)) {
                break;
            }
            match field.index(p.layer as u8, ni, nj) {
                Some(k) => free[k] = Some(true),
                None => break,
            }
            n += 1;
        }
    }
    // Elsewhere a node passes when no foreign copper and no pad (the pair's own included: a
    // lane never crosses its partner's pad) enters the span between the lanes.
    let pads: Vec<&Copper> = pair.s.copper().iter().filter(|c| c.kind == Kind::Pad && pair.nets.contains(&c.net)).collect();
    let mut passable = |k: usize, layer: usize, i: i32, j: i32| -> bool {
        *free[k].get_or_insert_with(|| {
            let disk = Shape::circle(pair.at(i, j), pair.d);
            !pair.s.intrudes(&disk, 1 << layer, &pair.nets, &pair.base)
                && !pads.iter().any(|p| p.layers & (1 << layer) != 0 && p.shape.dist(&disk) <= 0.0)
        })
    };
    let mut heap: BinaryHeap<Reverse<(i64, usize)>> = BinaryHeap::new();
    for g in goals {
        let (i, j) = pair.node_at(g.at);
        // From the goal's own cost (its fan-out), a lower bound of what arriving there costs.
        if let Some(k) = field.index(g.layer as u8, i, j) {
            if g.cost < field.cost[k] {
                field.cost[k] = g.cost;
                heap.push(Reverse((g.cost, k)));
            }
        }
    }
    let plane = w * h;
    let via = if pair.allow_vias { pair.via_price(0) } else { UNREACHED };
    let step = [pair.grid, (pair.grid as f64 * std::f64::consts::SQRT_2).round() as Nm];
    while let Some(Reverse((c, k))) = heap.pop() {
        if c > field.cost[k] {
            continue;
        }
        let (l, rest) = (k / plane, k % plane);
        let (i, j) = (x0 + (rest % w) as i32, y0 + (rest / w) as i32);
        let mut relax = |nk: usize, nc: i64, heap: &mut BinaryHeap<Reverse<(i64, usize)>>| {
            if nc < field.cost[nk] {
                field.cost[nk] = nc;
                heap.push(Reverse((nc, nk)));
            }
        };
        for (d, &(dx, dy)) in DIRS.iter().enumerate() {
            let (ni, nj) = (i + dx as i32, j + dy as i32);
            if ni < x0 || ni > x1 || nj < y0 || nj > y1 {
                continue;
            }
            let nk = l * plane + (nj - y0) as usize * w + (ni - x0) as usize;
            if passable(nk, layers[l], ni, nj) {
                relax(nk, c + step[d % 2], &mut heap);
            }
        }
        if via < UNREACHED {
            for ol in 0..layers.len() {
                let nk = ol * plane + rest;
                if ol != l && passable(nk, layers[ol], i, j) {
                    relax(nk, c + via, &mut heap);
                }
            }
        }
    }
    field
}

/// The cheapest body from a start pose to a goal pose: `(path, start pose, goal pose)`, keeping
/// `room` for bumps where it can.
pub(super) fn body(pair: &Pair, starts: &[Pose], goals: &[Pose], scene: &Scene, room: Option<&Room>) -> Result<(Vec<St>, usize, usize), (Stop, usize)> {
    let mut goal_at: HashMap<(i32, i32, u8, u8, i8), Vec<usize>> = HashMap::new();
    for (gi, g) in goals.iter().enumerate() {
        let (i, j) = pair.node_at(g.at);
        goal_at.entry((i, j, g.layer as u8, ((g.dir + 4) % 8) as u8, -g.side)).or_default().push(gi);
    }
    let mut lo = (i32::MAX, i32::MAX);
    let mut hi = (i32::MIN, i32::MIN);
    for p in starts.iter().chain(goals) {
        let (i, j) = pair.node_at(p.at);
        lo = (lo.0.min(i), lo.1.min(j));
        hi = (hi.0.max(i), hi.1.max(j));
    }
    let margin = ((POSE_REACH + 2_000_000) / pair.grid) as i32 + (hi.0 - lo.0).max(hi.1 - lo.1) / 2;
    let state = |p: &Pose| {
        let (i, j) = pair.node_at(p.at);
        St { i, j, layer: p.layer as u8, dir: p.dir as u8, rot: 0, ahead: pair.k as u8, side: p.side, vias: 0 }
    };
    let start_states: Vec<(St, i64)> = starts.iter().map(|p| (state(p), p.cost)).collect();
    let mut space = Body {
        pair, scene, goals, goal_at,
        window: (lo.0 - margin, lo.1 - margin, hi.0 + margin, hi.1 + margin),
        moves: HashMap::new(), vias: HashMap::new(), room, roomy: HashMap::new(), priced: HashMap::new(),
        field: [1i8, -1].map(|side| {
            let mine: Vec<&Pose> = goals.iter().filter(|g| -g.side == side).collect();
            distance_field(pair, &mine, starts, (lo.0 - margin, lo.1 - margin, hi.0 + margin, hi.1 + margin))
        }),
    };
    let span = pair.midpoint(0).dist(pair.midpoint(1));
    let outcome = astar(&mut space, &start_states, pair.budget.of(span, pair.grid) * BUDGET_FACTOR, pair.deadline);
    if outcome.stop != Stop::Found {
        return Err((outcome.stop, outcome.expanded));
    }
    let path = outcome.path;
    let goal = *path.last().expect("a goal");
    // The cheapest pose with the path's first state (poses share no state but by accident).
    let si = starts.iter().position(|p| state(p) == path[0]).expect("the path starts on a pose");
    Ok((path[..path.len() - 1].to_vec(), si, goal.j as usize))
}

/// Both lanes' copper by piece: `pieces[piece][lane]`, the pieces being the start fan-out, the
/// body and the goal fan-out.
#[derive(Clone)]
pub(super) struct Lanes {
    pub(super) pieces: [[Runs; 2]; 3],
}

impl Lanes {
    pub(super) fn new(start: &Pose, goal: &Pose, body: [Runs; 2]) -> Lanes {
        let fan = |p: &Pose| {
            [0, 1].map(|l| {
                p.lanes.as_ref().expect("routed fan-outs")[l]
                    .joined
                    .found
                    .runs
                    .iter()
                    .map(|r| (r.layer, r.points.clone()))
                    .collect::<Runs>()
            })
        };
        Lanes { pieces: [fan(start), body, fan(goal)] }
    }

    /// Lane `lane`'s copper (tracks and the vias between runs), for clearance probes.
    pub(super) fn copper(&self, pair: &Pair, lane: usize) -> Vec<Copper> {
        let mut out = vec![];
        for runs in self.pieces.iter().map(|p| &p[lane]) {
            for (r, (layer, pts)) in runs.iter().enumerate() {
                out.extend(pts.windows(2).map(|w| track_copper(pair.nets[lane], *layer, w[0], w[1], pair.hw)));
                if r + 1 < runs.len() {
                    let at = *pts.last().expect("points");
                    out.push(Copper { kind: Kind::Via, object_id: String::new(), net: pair.nets[lane],
                                      layers: pair.s.board.all_layers(), shape: Shape::circle(at, pair.via.0 / 2),
                                      hole: Some(Shape::circle(at, pair.via.1 / 2)), unplated: false, floor: 0 });
                }
            }
        }
        out
    }
}

/// The operations of both lanes: their pieces and the poses' neck stubs.
pub(super) fn lane_operations(pair: &Pair, start: &Pose, goal: &Pose, lanes: &Lanes) -> Copperwork {
    let board = &pair.s.board;
    let (via_size, via_drill) = pair.via;
    let all = [board.layers[0].name.clone(), board.layers[board.layers.len() - 1].name.clone()];
    let mut operations = vec![];
    let mut lengths = [0.0f64; 2];
    let mut via_counts = [0usize; 2];
    let mut paths: [Vec<Value>; 2] = [vec![], vec![]];
    for lane in 0..2 {
        let net = pair.nets[lane];
        let emit_run = |layer: usize, pts: &[Pt], hw: Nm, ops: &mut Vec<Value>, paths: &mut Vec<Value>| {
            for w in pts.windows(2) {
                ops.push(json!({"op": "add_track", "arguments": {"start": mm(w[0]), "end": mm(w[1]),
                    "width_mm": nm_to_mm(2 * hw), "layer": board.layers[layer].name, "net": net}}));
            }
            if pts.len() > 1 {
                paths.push(json!({"layer": board.layers[layer].name, "points": pts.iter().map(|p| mm(*p)).collect::<Vec<_>>()}));
            }
            crate::octi::length(pts)
        };
        for runs in lanes.pieces.iter().map(|p| &p[lane]) {
            for (r, (layer, pts)) in runs.iter().enumerate() {
                lengths[lane] += emit_run(*layer, pts, pair.hw, &mut operations, &mut paths[lane]);
                if r + 1 < runs.len() {
                    operations.push(json!({"op": "add_via", "arguments": {"at": mm(*pts.last().expect("points")),
                        "size_mm": nm_to_mm(via_size), "drill_mm": nm_to_mm(via_drill), "layers": all,
                        "via_type": "through", "net": net}}));
                    via_counts[lane] += 1;
                }
            }
        }
        for pose in [start, goal] {
            for &(layer, a, b, hw) in &pose.lanes.as_ref().expect("routed fan-outs")[lane].joined.necks {
                lengths[lane] += emit_run(layer, &[a, b], hw, &mut operations, &mut paths[lane]);
            }
        }
    }
    (operations, lengths, via_counts, paths)
}


/// Whether a pose's two fan-outs cross (on different layers: through a via).
pub(super) fn lanes_cross(pose: &Pose) -> bool {
    let segments = |l: usize| -> Vec<(Pt, Pt)> {
        pose.lanes.as_ref().map_or(vec![], |lanes| {
            lanes[l].joined.found.runs.iter().flat_map(|r| r.points.windows(2).map(|w| (w[0], w[1]))).collect()
        })
    };
    let (a, b) = (segments(0), segments(1));
    a.iter().any(|&(p, q)| b.iter().any(|&(r, t)| segments_cross(p, q, r, t)))
}

/// The pair's copper: fan-outs and body lanes (lengthened to the length target, skew-tuned),
/// checked as a whole.  A lengthened body whose copper fails the check falls back to the plain
/// one; `length_tuning` reports the target, what was added and what is still short.
pub(super) fn emit(pair: &Pair, path: &[St], start: &Pose, goal: &Pose) -> Result<(Value, [Vec<Copper>; 2]), Value> {
    let centre = centreline(pair, path);
    let side = path[0].side;
    let rot = path.last().expect("a state").rot;
    let Some(target) = pair.length_target else {
        return emit_centre(pair, centre, side, rot, start, goal);
    };
    let plain = Lanes::new(start, goal, [lane_runs(pair, &centre, side, 0), lane_runs(pair, &centre, side, 1)]);
    let (_, lengths, _, _) = lane_operations(pair, start, goal, &plain);
    let mean = (lengths[0] + lengths[1]) / 2.0;
    let mut report = json!({"target_mm": [round6(nm_to_mm(target.lo)), round6(nm_to_mm(target.hi))],
                            "plain_mean_mm": round6(mean / 1e6), "added_mm": 0.0, "bumps": 0});
    // The skew tuning adds about the skew past half its budget to the short lane, half of it
    // to the mean.
    let skew = lengths[0] - lengths[1];
    let tuned_mean = mean + (skew.abs() - skew_budget(pair) / 2.0).max(0.0) / 2.0;
    let need = (target.lo + target.hi) as f64 / 2.0 - tuned_mean;
    // The first candidate that adds the length with its skew inside the budget, else the one
    // with the least skew past it, then the least length short.
    let mut found: Option<((bool, i64), (Value, [Vec<Copper>; 2]))> = None;
    if mean < target.lo as f64 && need > 0.0 {
        // Compact bumps first, the skew bumps on what they leave straight; bumps that hold the
        // skew bumps on their flanks after those.
        'variants: for skew_room in [false, true] {
            for longer in lengthen(pair, &centre, side, rot, need, target, skew_room) {
                match emit_centre(pair, longer.centre, side, rot, start, goal) {
                    Ok(routed) => {
                        let left = mm_to_nm(routed.0["metrics"]["skew_mm"].as_f64().unwrap_or(0.0)) as f64;
                        let over = (left - skew_budget(pair)).max(0.0);
                        let short = (need - longer.added).max(0.0);
                        let rank = (over > 0.0, (over + short) as i64);
                        if found.as_ref().is_none_or(|(best, _)| rank < *best) {
                            report["added_mm"] = round6(longer.added / 1e6).into();
                            report["bumps"] = longer.bumps.into();
                            found = Some((rank, routed));
                        }
                        if over == 0.0 && short <= LENGTH_TOLERANCE {
                            break 'variants;
                        }
                    }
                    Err(finding) => report["rejected"] = finding,
                }
            }
        }
    }
    let found = found.map(|(_, routed)| routed);
    let (mut value, added) = match found {
        Some(routed) => routed,
        None => emit_centre(pair, centre, side, rot, start, goal)?,
    };
    let after: f64 = value["metrics"]["lengths_mm"].as_array().map_or(0.0, |l| l.iter().filter_map(Value::as_f64).sum::<f64>() / 2.0);
    report["mean_mm"] = round6(after).into();
    report["short_mm"] = round6((nm_to_mm(target.lo) - after).max(0.0)).into();
    value["length_tuning"] = report;
    Ok((value, added))
}

/// Both lanes' copper: their pieces and the poses' neck stubs.
fn pair_copper(pair: &Pair, lanes: &Lanes, start: &Pose, goal: &Pose) -> [Vec<Copper>; 2] {
    [0, 1].map(|l| {
        let mut copper = lanes.copper(pair, l);
        for pose in [start, goal] {
            let necks = &pose.lanes.as_ref().expect("routed fan-outs")[l].joined.necks;
            copper.extend(necks.iter().map(|&(layer, a, b, hw)| track_copper(pair.nets[l], layer, a, b, hw)));
        }
        copper
    })
}

/// The first `(lane, pad)` whose copper seals another net's reserved pad (`Access::sealed`),
/// judged with the partner lane's copper on the board.
fn sealing(pair: &Pair, copper: &[Vec<Copper>; 2]) -> Option<(usize, usize)> {
    (0..2).find_map(|l| {
        let mut scene = pair.base.clone();
        scene.copper.extend(copper[1 - l].iter().cloned());
        pair.access[l].sealed(pair.s, &scene, &copper[l]).map(|pad| (l, pad))
    })
}

/// `emit` of one centreline.
fn emit_centre(pair: &Pair, centre: Centre, side: i8, rot: i8, start: &Pose, goal: &Pose)
               -> Result<(Value, [Vec<Copper>; 2]), Value> {
    let s = pair.s;
    let board = &s.board;
    let plain = Lanes::new(start, goal, [lane_runs(pair, &centre, side, 0), lane_runs(pair, &centre, side, 1)]);
    let (_, before, _, _) = lane_operations(pair, start, goal, &plain);
    let removed: Vec<String> = pair.base.gone.iter().cloned().collect();
    let check = |work: &Copperwork| -> Result<(), Value> {
        let gate = s.check_copper(&work.0, &[], &removed).map_err(|e| json!({"error": e}))?;
        if gate["clear"] != true {
            return Err(json!({"findings": gate["findings"]}));
        }
        Ok(())
    };
    // The least invasive passing candidate within the skew budget, else the one with the least
    // skew left (the plainest of equals); a bump the probes passed can still break a rule they
    // do not see.  Candidates come plainest first.
    let budget = skew_budget(pair);
    let mut candidates = vec![(plain, 0.0, 0)];
    candidates.extend(tune(pair, &candidates[0].0, before[0] - before[1], side));
    let mut best: Option<(Copperwork, f64, usize, [Vec<Copper>; 2])> = None;
    let mut first_error = None;
    for (k, (lanes, added, placed)) in candidates.into_iter().enumerate() {
        let work = lane_operations(pair, start, goal, &lanes);
        match check(&work) {
            Ok(()) => {
                let left = |w: &Copperwork| (w.1[0] - w.1[1]).abs();
                if best.as_ref().is_none_or(|b| left(&b.0) > budget && left(&work) + 1.0 < left(&b.0)) {
                    // The enclosure check, each lane with its partner in the scene: a plain
                    // body that seals reports the pad (`solve` hardens its corridor and
                    // searches again); a tuned one that seals is dropped.
                    let copper = pair_copper(pair, &lanes, start, goal);
                    if let Some((lane, pad)) = sealing(pair, &copper) {
                        if k == 0 {
                            return Err(json!({"sealed_pad": pad, "lane": lane}));
                        }
                        continue;
                    }
                    best = Some((work, added, placed, copper));
                }
            }
            Err(e) => {
                first_error.get_or_insert(e);
            }
        }
    }
    let Some((work, bumped, bumps_kept, added)) = best else {
        return Err(first_error.expect("a candidate failed"));
    };
    let (operations, lengths, via_counts, paths) = work;
    let corners = corner_skew(pair.d, side, rot);
    let fanouts = start.delta + goal.delta;
    let skew = lengths[0] - lengths[1];
    let coupled: f64 = centre.runs.iter().map(|(_, pts)| crate::octi::length(pts)).sum();
    let names = pair.nets.map(|n| board.net_name(n).to_string());
    let pitch_mm = nm_to_mm(2 * pair.d);
    let poses: Vec<Value> = [start, goal]
        .iter()
        .map(|p| json!({"at": mm(p.at), "layer": board.layers[p.layer].name, "heading_deg": p.dir * 45,
                        "positive_side": p.side}))
        .collect();
    let bumps_mm = bumped;
    Ok((json!({
        "success": true, "status": "found", "kind": "differential_pair", "router": "routing-engine.pair",
        "operations": operations,
        "routes": (0..2).map(|l| json!({"net": pair.nets[l], "net_name": names[l], "paths": paths[l],
            "metrics": {"length_mm": round6(lengths[l] / 1e6), "via_count": via_counts[l]}})).collect::<Vec<_>>(),
        "metrics": {"lengths_mm": [round6(lengths[0] / 1e6), round6(lengths[1] / 1e6)],
                    "skew_mm": round6(skew.abs() / 1e6), "via_counts": via_counts,
                    "coupled_length_mm": round6(coupled / 1e6), "body_via_pairs": centre.runs.len() - 1,
                    "bumps": bumps_kept},
        "skew_mm": round6(skew / 1e6),
        "skew_sources": {"corners_mm": round6(corners / 1e6), "fan_outs_mm": round6(fanouts / 1e6),
                         "bumps_mm": round6(if before[0] < before[1] { bumps_mm } else { -bumps_mm } / 1e6),
                         "net_turn_deg": rot as i32 * 45},
        // How a P/N order the ends disagree on was resolved: a U in the body, or fan-outs that
        // cross through vias.
        "inversion": if rot.abs() == 4 { "turn_back" } else if [start, goal].iter().any(|p| lanes_cross(p)) { "via_swap" } else { "none" },
        "spacing": {"target_mm": pitch_mm, "minimum_mm": pitch_mm, "maximum_mm": pitch_mm,
                    "measurement_scope": "coupled_body", "maximum_enforced": true},
        "poses": poses,
        "nets": pair.nets, "kind_detail": "two_stage",
    }), added))
}
