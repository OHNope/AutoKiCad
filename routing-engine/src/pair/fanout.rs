//! Fan-out: each end's lanes from their pads to a pose (`fan_out`, `poses`, `promote`, `route_fan_outs`, `clean_fan_outs`, `fan_outs`).

use super::*;

impl Pair<'_> {
    /// Lane `lane` of end `e` from its pad to `target` on `layer`, arriving within 45 degrees
    /// of `dir`.
    pub(super) fn fan_out(
        &self,
        e: usize,
        lane: usize,
        layer: usize,
        target: Pt,
        dir: usize,
        scene: &Scene,
    ) -> Option<Lane> {
        let pad = self.ends[e][lane];
        let center = self.s.board.pads[pad].center;
        if center == target && self.s.board.pads[pad].layers & (1 << layer) != 0 {
            // The lane starts on its pad: nothing to fan out.
            let found = Found { runs: vec![Run { layer, points: vec![center] }], shape: "none", cost: 0, target: 0,
                                source: None, right_angles: 0, repaired_corners: 0 };
            let target = Target { layers: 1 << layer, a: center, b: center, reach: self.hw, kind: "lane",
                                  object: "pose".into(), dirs: vec![(layer, dir)] };
            let joined = Joined { start_pad: pad, end_pad: pad, from: None, target, found, half_width: self.hw,
                                  attempts: vec![], avoided_seal: None, necks: vec![] };
            return Some(Lane { joined, copper: vec![], length: 0.0 });
        }
        let mut window = BBox::empty();
        window.add(center);
        window.add(target);
        let req = NetRequest {
            pads: vec![pad],
            layers: self.layers.clone(),
            allow_vias: self.allow_vias,
            via_type: ViaType::Through,
            allow_diagonal: true,
            // One pitch: a fan-out that does not fit at the pair's grid is not worth three
            // exhaustive searches of its window.
            grid: self.grid,
            min_grid: self.grid,
            cost: self.cost.clone(),
            budget: Budget::Fixed(FANOUT_BUDGET.min(self.budget.of(center.dist(target), self.grid))),
            strategy: Strategy::EuclideanMst,
            sources: vec![],
            branch: None,
            replace: false,
            partial_ok: false,
            necks: self.necks.clone(),
            window: Some(window.inflate(FANOUT_MARGIN)),
            trunk_pads: vec![],
            branch_cost: None,
            repair_corners: false,
        };
        let targets = [Target {
            layers: 1 << layer,
            a: target,
            b: target,
            reach: self.hw,
            kind: "lane",
            object: "pose".into(),
            dirs: vec![(layer, dir)],
        }];
        let mut access = self.access[lane].clone();
        let (joined, copper) = connect(
            self.s,
            &req,
            &req.cost,
            scene,
            self.shared,
            self.deadline,
            &mut access,
            pad,
            &[],
            &targets,
            self.hw,
            self.via,
            self.nets[lane],
            0,
        )
        .ok()?;
        let length = joined
            .found
            .runs
            .iter()
            .map(|r| crate::octi::length(&r.points))
            .sum::<f64>()
            + joined.necks.iter().map(|n| n.1.dist(n.2)).sum::<f64>();
        Some(Lane {
            joined,
            copper,
            length,
        })
    }

    /// The poses of end `e`, from the pads outward: per heading, side and layer the nearest
    /// `SPOTS_PER_POSE` lattice nodes (out along the heading, then up to `POSE_SPREAD` across
    /// it, within the merge region plus `POSE_REACH`) whose lane stubs and corridor are clear,
    /// whose lanes need not cross on one layer and whose lanes reach them as clean shapes;
    /// where none does, the nearest clear node as a pose whose fan-outs are searched only if
    /// the body picks it.
    pub(super) fn poses(&self, e: usize) -> (Vec<Pose>, Vec<Value>, Vec<Pose>) {
        let m = self.midpoint(e);
        // The merge region: lanes may run apart up to the escape radius or the courtyard's edge.
        let court_reach = self
            .courtyards(e)
            .iter()
            .flat_map(|c| c.iter())
            .map(|p| p.dist(m) as Nm)
            .max()
            .unwrap_or(0)
            .min(MAX_MERGE);
        let pad_layers = self.ends[e].iter().fold(u64::MAX, |acc, &p| acc & self.s.board.pads[p].layers);
        // The pads' own layer; with vias every routing layer (a lane may drop through its own
        // via before the pair couples, as hand routing does out of a fine-pitch connector).
        let layers: Vec<usize> = self
            .layers
            .iter()
            .copied()
            .filter(|l| self.allow_vias || pad_layers & (1 << l) != 0)
            .collect();
        let reach = self.escape_radius.max(court_reach) + POSE_REACH;
        let stub = self.turn_len;
        let pads = self.ends[e].map(|p| self.s.board.pads[p].center);
        let octile = |a: Pt, b: Pt| {
            let (dx, dy) = ((a.x - b.x).abs() as f64, (a.y - b.y).abs() as f64);
            dx.max(dy) + (std::f64::consts::SQRT_2 - 1.0) * dx.min(dy)
        };
        // The merge region's edge: lanes that cannot pair up near their pads (vias that do not
        // fit between fine-pitch pads) pair up there, as hand routing does.
        let merge = self.escape_radius.max(court_reach);
        let mut poses: Vec<Pose> = vec![];
        let mut lazies: Vec<Pose> = vec![];
        let mut rejected = vec![];
        for dir in 0..8 {
            // Candidate centres, nearest first: out along the heading, then across it.
            let mut spots: Vec<(Nm, Pt)> = vec![];
            let mut seen = HashSet::new();
            let mut t = 0;
            while t <= reach {
                for k in 0..=POSE_SPREAD / self.grid {
                    for sign in [1, -1] {
                        if k == 0 && sign < 0 {
                            continue;
                        }
                        let lat = sign * k * self.grid;
                        let (i, j) = self.node_at(add(add(m, along(dir, t)), off(dir, lat)));
                        if seen.insert((i, j)) {
                            spots.push((t + lat.abs(), self.at(i, j)));
                        }
                    }
                }
                t += self.grid;
            }
            spots.sort_by_key(|(rank, p)| (*rank, p.x, p.y));
            for side in [1i8, -1] {
                for &layer in &layers {
                    let o = self.offsets(dir, side, self.d);
                    let mut kept = 0;
                    // The nearest clear node, and the nearest on the merge region's edge.
                    let mut lazy: Option<Pose> = None;
                    let mut lazy_edge: Option<Pose> = None;
                    let mut probes = 0;
                    for &(t, c) in &spots {
                        if probes >= CLEAN_PROBES && lazy.is_some() && lazy_edge.is_some() {
                            break;
                        }
                        let tip = add(c, along(dir, stub));
                        let clear = (0..2).all(|l| self.lane_clear(l, layer, add(c, o[l]), add(tip, o[l]), &self.base))
                            && self.corridor_clear(layer, c, tip, &self.base);
                        if !clear {
                            continue;
                        }
                        let lens = [0, 1].map(|l| octile(pads[l], add(c, o[l])));
                        // Lanes that have to cross on their way out need vias.
                        let crossing = segments_cross(pads[0], add(c, o[0]), pads[1], add(c, o[1]));
                        if crossing && !self.allow_vias {
                            continue;
                        }
                        let vias = if pad_layers & (1 << layer) == 0 || crossing { 2 * self.via_price(0) } else { 0 };
                        let delta = lens[0] - lens[1];
                        let cost = (lens[0] + lens[1] + self.pose_skew_price(delta)) as i64 + vias;
                        let tip = add(c, along(dir, stub));
                        // Clean shapes are probed at the nearest clear nodes only; further out a
                        // node is only a candidate for a searched fan-out.
                        probes += 1;
                        let clean = if probes <= CLEAN_PROBES { self.clean_fan_outs(e, layer, dir, c, o, tip) } else { None };
                        match clean {
                            Some(lanes) => {
                                let delta = lanes[0].length - lanes[1].length;
                                let cost = (lanes[0].length + lanes[1].length + self.pose_skew_price(delta)) as i64;
                                poses.push(Pose { end: e, at: c, layer, dir, side, lanes: Some(lanes), cost, delta });
                                kept += 1;
                            }
                            None => {
                                // Its fan-outs searched later, cheapest first (`route_fan_outs`).
                                let pose = || Pose { end: e, at: c, layer, dir, side, lanes: None,
                                                     cost: cost + LAZY_PENALTY, delta };
                                if lazy_edge.is_none() && t >= merge {
                                    lazy_edge = Some(pose());
                                }
                                if lazy.is_none() {
                                    lazy = Some(pose());
                                }
                            }
                        }
                        if kept >= SPOTS_PER_POSE {
                            break;
                        }
                    }
                    if kept == 0 {
                        if let Some(p) = lazy {
                            let near = p.at;
                            lazies.push(p);
                            lazies.extend(lazy_edge.filter(|q| q.at != near));
                            continue;
                        }
                        rejected.push(json!({"heading_deg": dir * 45, "side": side,
                                             "layer": self.s.board.layers[layer].name, "reason": "lane stubs blocked"}));
                    }
                }
            }
        }
        // Poses without clean lanes only where clean ones are short, their fan-outs searched now
        // (cheapest first, until each side has `POSES_PER_SIDE`): the body then only sees poses
        // whose lanes route.  The rest wait for `promote`.
        lazies.sort_by_key(|p| std::cmp::Reverse((p.cost, p.dir, p.side, p.layer)));
        self.promote(&mut lazies, &mut poses, &mut rejected, false);
        (poses, rejected, lazies)
    }

    /// Route the cheapest waiting poses' fan-outs (`lazies`, dearest first) until each side
    /// has `POSES_PER_SIDE` (`more`: that many more) poses or none wait; whether any was added.
    pub(super) fn promote(&self, lazies: &mut Vec<Pose>, poses: &mut Vec<Pose>, rejected: &mut Vec<Value>, more: bool) -> bool {
        let count = |side: i8, poses: &[Pose]| poses.iter().filter(|q| q.side == side).count();
        let want = [1i8, -1].map(|side| if more { count(side, poses) } else { 0 } + POSES_PER_SIDE);
        let before = poses.len();
        let mut kept = vec![];
        while let Some(mut p) = lazies.pop() {
            if count(p.side, poses) >= want[side_index(p.side)] {
                kept.push(p);
                continue;
            }
            if self.route_fan_outs(&mut p) {
                poses.push(p);
            } else {
                rejected.push(json!({"heading_deg": p.dir * 45, "side": p.side,
                                     "layer": self.s.board.layers[p.layer].name, "reason": "no fan-out"}));
            }
            if [1i8, -1].iter().all(|&side| count(side, poses) >= want[side_index(side)]) {
                break;
            }
        }
        lazies.extend(kept.into_iter().rev());
        poses.sort_by_key(|p| (p.cost, p.dir, p.side, p.layer));
        poses.len() > before
    }

    /// Route pose `pose`'s fan-outs (once); `false` when they do not route.
    pub(super) fn route_fan_outs(&self, pose: &mut Pose) -> bool {
        if pose.lanes.is_some() {
            return true;
        }
        let o = self.offsets(pose.dir, pose.side, self.d);
        let tip = add(pose.at, along(pose.dir, self.turn_len));
        match self.fan_outs(pose.end, pose.layer, pose.dir, pose.at, o, tip) {
            Some(lanes) => {
                pose.delta = lanes[0].length - lanes[1].length;
                let vias = lanes.iter().map(|l| l.joined.found.runs.len() as i64 - 1).sum::<i64>();
                pose.cost = (lanes[0].length + lanes[1].length + self.pose_skew_price(pose.delta)).round() as i64
                    + vias * self.via_price(0);
                pose.lanes = Some(lanes);
                true
            }
            None => false,
        }
    }

    /// Both lanes of one pose as clean shapes (straight, one corner or a Z, on the pose's
    /// layer, arriving within 45 degrees of the heading), positive first then the other order:
    /// a few probes, no search.
    pub(super) fn clean_fan_outs(&self, e: usize, layer: usize, dir: usize, c: Pt, o: [Pt; 2], tip: Pt) -> Option<[Lane; 2]> {
        let board = &self.s.board;
        if self.ends[e].iter().any(|&p| board.pads[p].layers & (1 << layer) == 0) {
            return None;
        }
        let stub = |l: usize| track_copper(self.nets[l], layer, add(c, o[l]), add(tip, o[l]), self.hw);
        let lane = |l: usize, scene: &Scene| -> Option<Lane> {
            let pad = self.ends[e][l];
            let (from, to) = (board.pads[pad].center, add(c, o[l]));
            let trace = self.trace(l, scene);
            let mut shapes: Vec<Vec<Pt>> = if from == to { vec![vec![from]] } else { connectors(from, to, true) };
            if from != to {
                shapes.extend(z_shapes(from, to, true));
            }
            let best = shapes
                .into_iter()
                .filter(|pts| pts.len() < 2 || heading(pts[pts.len() - 2], pts[pts.len() - 1]).is_some_and(|h| turn(h, dir) <= 1))
                .filter(|pts| trace.path_ok(layer, pts))
                .min_by_key(|pts| trace.path_cost(layer, pts))?;
            let mut best = best;
            crate::finalize::fold_jog_into_pad(&trace, layer, &board.pads[pad], &mut best, Some(dir));
            let length = crate::octi::length(&best);
            let copper = best.windows(2).map(|w| track_copper(self.nets[l], layer, w[0], w[1], self.hw)).collect();
            let found = Found { runs: vec![Run { layer, points: best }], shape: "clean", cost: length as i64, target: 0,
                                source: None, right_angles: 0, repaired_corners: 0 };
            let target = Target { layers: 1 << layer, a: to, b: to, reach: self.hw, kind: "lane", object: "pose".into(),
                                  dirs: vec![(layer, dir)] };
            let joined = Joined { start_pad: pad, end_pad: pad, from: None, target, found, half_width: self.hw,
                                  attempts: vec![], avoided_seal: None, necks: vec![] };
            Some(Lane { joined, copper, length })
        };
        for order in [[0usize, 1], [1, 0]] {
            let mut scene = self.base.clone();
            scene.copper.push(stub(order[1]));
            let Some(first) = lane(order[0], &scene) else { continue };
            let mut scene = self.base.clone();
            scene.copper.extend(first.copper.iter().cloned());
            scene.copper.push(stub(order[0]));
            let Some(second) = lane(order[1], &scene) else { continue };
            return Some(if order[0] == 0 { [first, second] } else { [second, first] });
        }
        None
    }

    /// Both lanes of one pose, positive first then the other order; each lane routes with the
    /// other lane's start reserved.
    pub(super) fn fan_outs(
        &self,
        e: usize,
        layer: usize,
        dir: usize,
        c: Pt,
        o: [Pt; 2],
        tip: Pt,
    ) -> Option<[Lane; 2]> {
        let stub_copper = |l: usize| Copper {
            kind: Kind::Track,
            object_id: format!("pose:{l}"),
            net: self.nets[l],
            layers: 1 << layer,
            shape: Shape::capsule(add(c, o[l]), add(tip, o[l]), self.hw),
            hole: None,
            unplated: false,
            floor: 0,
        };
        for order in [[0usize, 1], [1, 0]] {
            let mut scene = self.base.clone();
            scene.copper.push(stub_copper(order[1]));
            let Some(first) = self.fan_out(e, order[0], layer, add(c, o[order[0]]), dir, &scene)
            else {
                // Second in the other order it would meet all this and its partner's fan-out.
                return None;
            };
            let mut scene = self.base.clone();
            scene.copper.extend(first.copper.iter().cloned());
            scene.copper.push(stub_copper(order[0]));
            let Some(second) = self.fan_out(e, order[1], layer, add(c, o[order[1]]), dir, &scene)
            else {
                continue;
            };
            return Some(if order[0] == 0 {
                [first, second]
            } else {
                [second, first]
            });
        }
        None
    }

}
