//! The pair request: parsing, routing one pair or several, and reporting what blocked it.

use super::*;

/// One pair to route: its ends and nets, and how.
pub struct PairRequest {
    ends: [[usize; 2]; 2],
    nets: [i64; 2],
    pitch: Nm,
    pub layers: Vec<usize>,
    allow_vias: bool,
    grid: Nm,
    budget: Budget,
    cost: CostModel,
    escape_radius: Nm,
    skew_limit: Nm,
    length_target: Option<LengthTarget>,
    /// The request's neck rule, with the pair's own nets necked at `neck_width_mm` (else not).
    necks: std::sync::Arc<NeckPolicy>,
    /// Whether a skew past `skew_limit` fails the pair (a special route's skew is judged by its
    /// planner, which measures it as the review does).
    enforce_skew: bool,
}

/// A routed or failed pair: its answer and, per lane, the copper it adds.
pub struct PairRouted {
    pub value: Value,
    pub nets: [i64; 2],
    pub added: [Vec<Copper>; 2],
}

impl PairRequest {
    pub fn nets(&self) -> [i64; 2] {
        self.nets
    }

    /// The pads of both ends (positive, negative).
    pub fn pads(&self) -> [[usize; 2]; 2] {
        self.ends
    }

    /// The pair fields of `v` (`net_pad_groups` with two pads per polarity, `pitch_mm`,
    /// `skew_limit_mm`, `escape_radius_mm`, `neck_width_mm`, `enforce_skew`, and
    /// `length_target_mm: [lo, hi]` with `length_bump_height_mm` and `length_headroom_mm`); the layers, vias and
    /// search and the other nets' neck rule as the caller has them.
    #[allow(clippy::too_many_arguments)]
    pub fn parse(
        s: &Session,
        v: &Value,
        layers: Vec<usize>,
        allow_vias: bool,
        grid: Nm,
        budget: Budget,
        cost: CostModel,
        necks: &NeckPolicy,
    ) -> Result<PairRequest, String> {
        let groups = v
            .get("net_pad_groups")
            .and_then(Value::as_array)
            .ok_or("pair: net_pad_groups is required")?;
        let pad = |id: &String| {
            s.board
                .pads
                .iter()
                .position(|p| &p.id == id)
                .ok_or_else(|| coded("unknown_pad", format!("pair: unknown pad {id}")))
        };
        let groups: Vec<Vec<usize>> = groups
            .iter()
            .map(|g| crate::board::string_list(Some(g)).iter().map(pad).collect::<Result<Vec<_>, _>>())
            .collect::<Result<_, _>>()?;
        let [p, n] = groups.as_slice() else {
            return Err("pair: two pad groups (positive, negative)".into());
        };
        let ([p0, p1], [n0, n1]) = (p.as_slice(), n.as_slice()) else {
            return Err("pair: two pads per polarity".into());
        };
        let c = |a: usize| s.board.pads[a].center;
        // The pairing of the ends that keeps each end's pads together.
        let ends = if c(*p0).dist(c(*n0)) + c(*p1).dist(c(*n1)) <= c(*p0).dist(c(*n1)) + c(*p1).dist(c(*n0)) {
            [[*p0, *n0], [*p1, *n1]]
        } else {
            [[*p0, *n1], [*p1, *n0]]
        };
        let nets = [s.board.pads[*p0].net, s.board.pads[*n0].net];
        let footprints: Vec<String> = ends.iter().flatten().map(|&p| s.board.pads[p].footprint_id.clone()).collect();
        Ok(PairRequest {
            ends,
            nets,
            pitch: match num(v, "pitch_mm").ok_or("pair: pitch_mm is required")? {
                mm if mm.is_finite() && mm > 0.0 => mm_to_nm(mm),
                mm => return Err(format!("pair: pitch_mm must be positive, got {mm}")),
            },
            layers,
            allow_vias,
            grid,
            budget,
            cost: cost.for_pair(nets, &footprints),
            escape_radius: mm_to_nm(num(v, "escape_radius_mm").unwrap_or(0.0)),
            skew_limit: mm_to_nm(num(v, "skew_limit_mm").unwrap_or(0.0)),
            length_target: length_target(v)?,
            necks: std::sync::Arc::new(necks.with(&nets, match num(v, "neck_width_mm") {
                Some(w) if w > 0.0 => Neck::HalfWidth(mm_to_nm(w) / 2),
                _ => Neck::Off,
            })),
            enforce_skew: v.get("enforce_skew").and_then(Value::as_bool).unwrap_or(false),
        })
    }
}

/// `length_target_mm: [lo, hi]` (the lanes' mean, `lo <= hi`), the tallest coupled bump,
/// `length_bump_height_mm`, and the room kept clear past every bump, `length_headroom_mm`.
fn length_target(v: &Value) -> Result<Option<LengthTarget>, String> {
    let Some(target) = v.get("length_target_mm").filter(|t| !t.is_null()) else {
        return Ok(None);
    };
    let bounds: Vec<f64> = target.as_array().map(|a| a.iter().filter_map(Value::as_f64).collect()).unwrap_or_default();
    let [lo, hi] = bounds.as_slice() else {
        return Err(coded("invalid_request", "pair: length_target_mm must be [lo, hi]"));
    };
    if !(*lo > 0.0 && lo <= hi) {
        return Err(coded("invalid_request", format!("pair: length_target_mm needs 0 < lo <= hi, got [{lo}, {hi}]")));
    }
    let max_h = num(v, "length_bump_height_mm")
        .filter(|h| *h > 0.0)
        .ok_or_else(|| coded("invalid_request", "pair: length_target_mm needs a positive length_bump_height_mm"))?;
    let headroom = num(v, "length_headroom_mm").unwrap_or(0.0);
    Ok(Some(LengthTarget { lo: mm_to_nm(*lo), hi: mm_to_nm(*hi), max_h: mm_to_nm(max_h), headroom: mm_to_nm(headroom) }))
}

pub fn route_pair(s: &Session, params: &Value) -> Result<Value, String> {
    let layers = crate::board::string_list(params.get("layers"))
        .iter()
        .map(|name| s.board.layer_index(name).ok_or_else(|| format!("route_pair: {name:?} is not a copper layer")))
        .collect::<Result<Vec<_>, _>>()?;
    if layers.is_empty() {
        return Err("route_pair: layers is required".into());
    }
    let search = params.get("search").unwrap_or(&Value::Null);
    let grid = grid_nm(num(search, "grid_mm").ok_or("route_pair: search.grid_mm is required")?, "route_pair: search.grid_mm")?;
    let budget = Budget::parse(search.get("max_expansions"), "route_pair: search.max_expansions")?;
    let deadline = Deadline::after_ms(
        num(search, "deadline_ms").ok_or("route_pair: search.deadline_ms is required")?,
        "route_pair: search.deadline_ms",
    )?;
    let cost = CostModel::parse(params.get("cost").unwrap_or(&Value::Null), &s.board)?;
    let allow_vias = params.get("allow_vias").and_then(Value::as_bool).unwrap_or(false);
    let necks = NeckPolicy::parse(params.get("escape").unwrap_or(&Value::Null));
    let req = PairRequest::parse(s, params, layers, allow_vias, grid, budget, cost, &necks)?;
    Ok(route_one(s, &req, &Scene::default(), None, deadline).value)
}

/// Route one pair over `base` by `deadline`; in negotiation `shared` prices the other batch
/// nets' copper and the congestion.  The pair's own unlocked copper is replaced.
pub fn route_one(s: &Session, req: &PairRequest, base: &Scene, shared: Option<&Shared>, deadline: Deadline) -> PairRouted {
    let nets = req.nets;
    let (grid, pitch) = (req.grid, req.pitch);
    let hw = s.rules.track_width(nets[0]) / 2;
    // Down to whole quanta: a hair tighter, never wider than asked.
    let d = pitch / 2 / QUANTUM * QUANTUM;
    let via = s.rules.via_for(nets[0]);
    let clearance = s.rules.pair_clearance(nets[0], nets[1]);
    // The two vias of a layer change: copper, holes and each hole to the other's copper apart.
    let via_pitch = (via.0 + clearance)
        .max(via.1 + s.rules.hole_to_hole)
        .max((via.0 + via.1) / 2 + s.rules.hole_clearance)
        .max(pitch);
    // Vias on the lanes when they fit there, else at least a micron out (no sliver ramps).
    let via_half = if via_pitch <= 2 * d {
        d
    } else {
        (((via_pitch + 1) / 2).max(d + 1_000) + QUANTUM - 1) / QUANTUM * QUANTUM
    };
    let ramp = via_half - d;
    let trim = (d as f64 * (std::f64::consts::PI / 8.0).tan()).ceil() as Nm;
    let turn_len = (2 * trim).max(ramp + trim) + 1_000;
    let k = ((turn_len as f64) / grid as f64).ceil().max(1.0) as i32;
    let mut base = base.clone();
    for t in s.board.tracks.iter().filter(|t| nets.contains(&t.net) && !t.locked) {
        base.gone.insert(t.id.clone());
    }
    for v in s.board.vias.iter().filter(|v| nets.contains(&v.net) && !v.locked) {
        base.gone.insert(v.id.clone());
    }
    let origin = {
        let (a, b) = (s.board.pads[req.ends[0][0]].center, s.board.pads[req.ends[0][1]].center);
        Pt::new(quantize((a.x + b.x) as f64 / 2.0), quantize((a.y + b.y) as f64 / 2.0))
    };
    let soft: Vec<&Copper> = shared.map_or(vec![], |sh| sh.soft.all().collect());
    let access = [0usize, 1].map(|l| Access::build(s, &base, &soft, nets[l], hw, req.necks.clone()).without_net(nets[1 - l]));
    let mut pair = Pair {
        s,
        nets,
        ends: req.ends,
        d,
        hw,
        grid,
        origin,
        layers: req.layers.clone(),
        allow_vias: req.allow_vias,
        via,
        via_half,
        ramp,
        k,
        turn_len,
        escape_radius: req.escape_radius,
        skew_limit: req.skew_limit,
        length_target: req.length_target,
        cost: &req.cost,
        budget: req.budget,
        deadline,
        base,
        access,
        necks: req.necks.clone(),
        shared,
    };
    let (mut value, added) = solve(&mut pair);
    let skew = value["metrics"]["skew_mm"].as_f64().unwrap_or(0.0);
    if value["success"] == true && req.enforce_skew && skew > nm_to_mm(req.skew_limit) + 1e-6 {
        value["success"] = false.into();
        value["status"] = "constraint_not_met".into();
        value["stage"] = "skew".into();
        value["failure_kind"] = "skew".into();
        value["failure_reason"] =
            format!("skew {skew:.3} mm past skew_limit_mm {:.3} after tuning (sources: skew_sources)", nm_to_mm(req.skew_limit)).into();
        return PairRouted { value, nets, added: [vec![], vec![]] };
    }
    PairRouted { value, nets, added }
}

/// What stands in a pair-wide corridor straight between the ends, per layer (other nets only):
/// where a pair that found no body would have run.
pub(super) fn blocking_objects(pair: &Pair) -> Vec<Value> {
    let (a, b) = (pair.midpoint(0), pair.midpoint(1));
    let mut seen = HashSet::new();
    let mut out = vec![];
    for &layer in &pair.layers {
        let corridor = track_copper(pair.nets[0], layer, a, b, pair.d + pair.hw);
        for finding in pair.s.blockers(&corridor, &pair.base) {
            let against = &finding["against"];
            let id = against["object_id"].as_str().unwrap_or_default().to_string();
            if pair.nets.iter().any(|&n| against["net"] == n) || !seen.insert(id.clone()) || out.len() >= 8 {
                continue;
            }
            let reference = pair.s.board.pads.iter().find(|p| p.id == id).map(|p| p.reference.clone());
            out.push(json!({"object_id": id, "reference": reference, "kind": against["kind"],
                            "layer": pair.s.board.layers[layer].name, "net": against["net_name"]}));
        }
    }
    out
}

/// A route whose tuning left its skew past the budget, searched once more keeping room for tall
/// bumps beside its short lane (`Room`): the short lane's bumps bulge away from its partner,
/// which in a turn is the turn's inside, where a nested pair may run.  The route with the less
/// skew is kept, its `bump_room_mm` stating the room kept.
fn roomier(pair: &Pair, starts: &[Pose], goals: &[Pose], found: (Value, [Vec<Copper>; 2])) -> (Value, [Vec<Copper>; 2]) {
    let skew = |v: &Value| mm_to_nm(v["metrics"]["skew_mm"].as_f64().unwrap_or(0.0)) as f64;
    let gap = 2 * pair.d - 2 * pair.hw;
    if skew(&found.0) <= skew_budget(pair) || gap < MIN_BUMP {
        return found;
    }
    let lengths = &found.0["metrics"]["lengths_mm"];
    let lane = (lengths[0].as_f64() > lengths[1].as_f64()) as usize;
    let room = Room { lane, height: TALL_BUMP_GAPS * gap };
    let Some((mut route, added)) = body(pair, starts, goals, &pair.base, Some(&room))
        .ok()
        .and_then(|(path, si, gi)| emit(pair, &path, &starts[si], &goals[gi]).ok())
        .filter(|(route, _)| skew(route) < skew(&found.0))
    else {
        return found;
    };
    route["bump_room_mm"] = round6(nm_to_mm(room.height)).into();
    (route, added)
}

/// The two stages, retried over other poses: the answer and, per lane, its copper (none on a
/// failure).  A plain body that seals another net's pad (`emit`) is searched once more with that
/// pad's corridor hard in both lanes, as `topology` retries a connection; one that seals again,
/// or finds no body round the corridor, fails with `enclosure`.
pub(super) fn solve(pair: &mut Pair) -> (Value, [Vec<Copper>; 2]) {
    let none = || [vec![], vec![]];
    let ((mut starts, mut start_rejected, mut start_lazies), (mut goals, mut goal_rejected, mut goal_lazies)) =
        (pair.poses(0), pair.poses(1));
    let mut refused = vec![];
    let mut sealed: Option<usize> = None;
    let nets = pair.nets;
    let session = pair.s;
    let board = &session.board;
    let enclosed = |pad: Option<usize>| pad.map(|p| json!({"pad_id": board.pads[p].id, "net": board.pads[p].net}));
    let failure = |stage: &str, kind: &str, reason: String, evidence: Value, context: Value| {
        json!({"success": false, "status": "not_found", "kind": "differential_pair", "router": "routing-engine.pair",
               "stage": stage, "failure_kind": kind, "failure_reason": reason, "failure_evidence": evidence,
               "operations": [], "nets": nets, "context": context})
    };
    for _ in 0..MAX_ATTEMPTS {
        let context = json!({"poses": [
            {"accepted": starts.len(), "rejected": start_rejected},
            {"accepted": goals.len(), "rejected": goal_rejected}]});
        for (label, poses) in [("start", &starts), ("end", &goals)] {
            if poses.is_empty() {
                return (failure("escape", "geometry", format!("no lane pair leaves the {label} pads"),
                                json!({"kind": "no_escape", "endpoint": label, "refused_routes": refused}), context),
                        none());
            }
        }
        let (path, si, gi) = match body(pair, &starts, &goals, &pair.base, None) {
            Ok(found) => found,
            Err((Stop::Exhausted, expanded)) => {
                // No body between these poses: the next lazy poses (fan-outs that need a
                // search, further out or on other layers), if any route.
                let more = pair.promote(&mut start_lazies, &mut starts, &mut start_rejected, true)
                    | pair.promote(&mut goal_lazies, &mut goals, &mut goal_rejected, true);
                if more {
                    continue;
                }
                let (kind, reason) = match sealed {
                    Some(_) => ("enclosure", "no coupled centreline round the corridor of the pad the first body sealed"),
                    None => ("geometry", "no coupled centreline between the fan-outs"),
                };
                return (failure("search", kind, reason.into(),
                                json!({"expanded": expanded, "refused_routes": refused,
                                       "blocking_objects": blocking_objects(pair), "enclosed_pad": enclosed(sealed)}),
                                context),
                        none());
            }
            Err((stop, expanded)) => {
                let (kind, reason) = if stop == Stop::Budget {
                    ("budget", "the coupled search spent its budget")
                } else {
                    ("timeout", "deadline reached")
                };
                return (failure("search", kind, reason.into(), json!({"expanded": expanded, "refused_routes": refused}),
                                context),
                        none());
            }
        };
        let finding = match emit(pair, &path, &starts[si], &goals[gi]) {
            Ok(found) => {
                let (mut route, added) = roomier(pair, &starts, &goals, found);
                route["context"] = context;
                if let Some(pad) = enclosed(sealed) {
                    route["avoided_seal"] = pad;
                }
                return (route, added);
            }
            Err(finding) => finding,
        };
        if let Some(pad) = finding["sealed_pad"].as_u64().map(|p| p as usize) {
            if sealed.is_some() {
                return (failure("board_check", "enclosure", "every coupled body found seals another net's pad".into(),
                                json!({"enclosed_pad": enclosed(Some(pad)), "refused_routes": refused}), context),
                        none());
            }
            sealed = Some(pad);
            for access in pair.access.iter_mut() {
                access.harden(pad);
            }
            continue;
        }
        // The body does not see the fan-outs: search again between these two poses with their
        // fan-outs in the way (a lane's own net never is).
        let mut scene = pair.base.clone();
        for pose in [&starts[si], &goals[gi]] {
            for lane in pose.lanes.iter().flatten() {
                scene.copper.extend(lane.copper.iter().cloned());
            }
        }
        let retried = body(pair, &starts[si..=si], &goals[gi..=gi], &scene, None)
            .ok()
            .and_then(|(path, _, _)| emit(pair, &path, &starts[si], &goals[gi]).ok());
        if let Some(found) = retried {
            let (mut route, added) = roomier(pair, &starts[si..=si], &goals[gi..=gi], found);
            route["context"] = context;
            return (route, added);
        }
        // Drop the pose nearer the first broken rule.
        let at = &finding["findings"][0]["at"];
        let at = Pt::new(mm_to_nm(at[0].as_f64().unwrap_or(0.0)), mm_to_nm(at[1].as_f64().unwrap_or(0.0)));
        refused.push(finding);
        if at.dist(starts[si].at) < at.dist(goals[gi].at) {
            starts.remove(si);
        } else {
            goals.remove(gi);
        }
    }
    let context = json!({"poses": [
        {"accepted": starts.len(), "rejected": start_rejected},
        {"accepted": goals.len(), "rejected": goal_rejected}]});
    let kind = if sealed.is_some() { "enclosure" } else { "geometry" };
    (failure("board_check", kind, "no coupled route whose fan-outs and copper pass".into(),
             json!({"refused_routes": refused, "enclosed_pad": enclosed(sealed)}), context),
     none())
}
