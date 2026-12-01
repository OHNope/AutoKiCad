//! `route`: nets' pads joined (topology in `topology`, each connection in `lattice`; two or more
//! nets are negotiated together, `negotiate`), then the commit gate: the whole result is checked
//! by `check_copper` once more and refused (fail closed) on any finding.
//!
//! Request: `{nets: [{pad_ids, trunk_pad_ids?}], layers, allow_vias, via_type?: through|blind_buried|microvia|auto
//! (pairs place through vias), search: {grid_mm, max_expansions? (omitted: scaled per
//! connection with its length, `search::Budget`), deadline_ms, allow_diagonal?, min_grid_mm?}, cost?: {roles: {net code: role}, overrides?,
//! layer_directions?}, topology?: {strategy, source_pad_ids?, branch_width_mm?, sinks?},
//! mode?: incremental|replace, partial_ok?, ripup?: {object_ids?, nets?}, order?: [net code],
//! escape?: {neck?, neck_width_mm?, net_neck_widths_mm?: {net code: mm}},
//! negotiation?: {pres_fac?, pres_growth?, hist_fac?, max_rounds?}, pairs?: [{net_pad_groups,
//! pitch_mm, skew_limit_mm?, escape_radius_mm?, neck_width_mm?, enforce_skew?}]}`.  A pair
//! (`pair`) negotiates as one unit; its own unlocked copper is replaced.  A connection with the
//! role's `design_issue_at` vias or more is listed in `design_issues`
//! (`routing.via_count_design_issue`).  A batch answers with every net's report under `nets`,
//! the joint `metrics` (`negotiation_stop_reason`), `negotiation` and, when it did not
//! converge, `congestion_hotspots`.

use crate::proto::coded;
use crate::board::ViaType;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::escape::pin_field;
use crate::geom::{mm_to_nm, nm_to_mm, Pt, Shape};
use crate::lattice::Attempt;
use crate::octi::{heading, length, turn};
use crate::search::{grid_nm, Budget, Deadline, Stop};
use crate::negotiate::Outcome;
use crate::pair::{PairRequest, PairRouted};
use crate::escape::NeckPolicy;
use crate::topology::{route_net, NetRequest, NetResult, Open, Strategy};
use serde_json::{json, Value};
use std::collections::HashSet;

fn mm(p: Pt) -> Value {
    json!([nm_to_mm(p.x), nm_to_mm(p.y)])
}

fn attempts_json(attempts: &[Attempt]) -> Vec<Value> {
    attempts
        .iter()
        .map(
            |a| json!({"grid_mm": nm_to_mm(a.grid), "stop": a.stop.name(), "expanded": a.expanded}),
        )
        .collect()
}

fn num(v: &Value, key: &str, what: &str) -> Result<f64, String> {
    v.get(key)
        .and_then(Value::as_f64)
        .ok_or(format!("{what}.{key} is required"))
}

fn round_mm(nm: f64) -> f64 {
    (nm / 1e3).round() / 1e3
}

/// Track and via removals the request names: `ripup.object_ids` and every unlocked track and via
/// of `ripup.nets`.
pub(crate) fn ripup(s: &Session, v: &Value) -> Result<(Scene, Vec<(String, Kind)>), String> {
    let mut base = Scene::default();
    let mut ripped = vec![];
    let nets: Vec<i64> = v
        .get("nets")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_i64).collect())
        .unwrap_or_default();
    for id in crate::board::string_list(v.get("object_ids")) {
        let (kind, locked) = s.board.tracks.iter().find(|track| track.id == id)
            .map(|track| (Kind::Track, track.locked))
            .or_else(|| s.board.vias.iter().find(|via| via.id == id).map(|via| (Kind::Via, via.locked)))
            .ok_or_else(|| format!("ripup: {id} is not a track or via of the board"))?;
        if locked {
            return Err(coded("locked_copper", format!("ripup: {id} is locked")));
        }
        if base.gone.insert(id.clone()) {
            ripped.push((id, kind));
        }
    }
    let board = &s.board;
    let tracks = board
        .tracks
        .iter()
        .filter(|t| nets.contains(&t.net) && !t.locked)
        .map(|t| (t.id.clone(), Kind::Track));
    let vias = board
        .vias
        .iter()
        .filter(|x| nets.contains(&x.net) && !x.locked)
        .map(|x| (x.id.clone(), Kind::Via));
    for (id, kind) in tracks.chain(vias).collect::<Vec<_>>() {
        if base.gone.insert(id.clone()) {
            ripped.push((id, kind));
        }
    }
    Ok((base, ripped))
}

fn removal_ops(removed: &[(String, Kind)]) -> Vec<Value> {
    removed
        .iter()
        .map(|(id, kind)| json!({"op": if *kind == Kind::Via { "remove_via" } else { "remove_track" }, "target": {"object_id": id}}))
        .collect()
}

/// A bounded single-layer escape to prequalified plane-via sites. Use the same
/// lattice, rule checks and corner finalization as an ordinary routed connection.
pub fn fanout_stub(s: &Session, v: &Value) -> Result<Value, String> {
    let pad = s.board.pads.iter().find(|p| Some(p.id.as_str()) == v["pad_id"].as_str())
        .ok_or("unknown fanout pad")?;
    let layer = s.board.layer_index(v["layer"].as_str().ok_or("layer is required")?)
        .ok_or("unknown fanout layer")?;
    let mask = 1 << layer;
    let width = mm_to_nm(num(v, "width_mm", "fanout")?);
    let reach = mm_to_nm(num(v, "reach_mm", "fanout")?);
    if width <= 0 || reach <= 0 || pad.layers & mask == 0 {
        return Err("invalid fanout width, reach or pad layer".into());
    }
    let mut targets = vec![];
    for value in v["sites"].as_array().ok_or("fanout sites are required")? {
        let p = crate::board::pt(value, "fanout site")?;
        targets.push(crate::lattice::Target { layers: mask, a: p, b: p, reach: 0,
            kind: "via", object: String::new(), dirs: vec![] });
    }
    if targets.is_empty() {
        return Err("fanout sites are empty".into());
    }
    let cost = crate::cost::CostModel::parse(&Value::Null, &s.board)?;
    let scene = Scene::default();
    let access = crate::escape::Access::empty(); // The fanout planner checks the joint set for sealed pads.
    let grid = grid_nm(num(v, "grid_mm", "fanout")?, "fanout.grid_mm")?;
    let conn = crate::lattice::Connection {
        trace: crate::finalize::Trace { session: s, scene: &scene, access: &access, cost: &cost,
            net: pad.net, half_width: width / 2, prices: Default::default(), shared: None },
        start: pad.center, start_layers: mask, sources: &[], targets: &targets, layers: vec![layer],
        allow_vias: false, allow_diagonal: true, via: (0, 0), via_type: ViaType::Through,
        grid, min_grid: grid, budget: Budget::Scaled.of(reach as f64, grid),
        deadline: Deadline::after_ms(num(v, "deadline_ms", "fanout")?, "fanout.deadline_ms")?,
        window: Some(pad.shape.bbox().inflate(reach)), start_dirs: &[], max_turn: 1, repair: true,
    };
    match conn.solve() {
        crate::lattice::Outcome::Found(found, _) => Ok(json!({"status": "found",
            "path": found.runs[0].points.iter().copied().map(mm).collect::<Vec<_>>()})),
        crate::lattice::Outcome::Failed { stop: Stop::Found, .. } => Ok(json!({"status": "style"})),
        crate::lattice::Outcome::Failed { stop, .. } => Ok(json!({"status": stop.name()})),
    }
}

pub fn route(s: &Session, params: &Value) -> Result<Value, String> {
    let nets = params
        .get("nets")
        .and_then(Value::as_array)
        .ok_or("route: nets is required")?;
    let pair_specs = params.get("pairs").and_then(Value::as_array).cloned().unwrap_or_default();
    if nets.is_empty() && pair_specs.is_empty() {
        return Err("route: nets is empty".into());
    }
    let pad = |id: &String| {
        s.board
            .pads
            .iter()
            .position(|p| &p.id == id)
            .ok_or_else(|| coded("unknown_pad", format!("route: unknown pad {id}")))
    };
    let layers = crate::board::string_list(params.get("layers"))
        .iter()
        .map(|name| {
            s.board
                .layer_index(name)
                .ok_or_else(|| format!("route: {name:?} is not a copper layer"))
        })
        .collect::<Result<Vec<_>, _>>()?;
    if layers.is_empty() {
        return Err("route: layers is required".into());
    }
    let allow_vias = params
        .get("allow_vias")
        .and_then(Value::as_bool)
        .ok_or("route: allow_vias is required")?;
    let via_type = ViaType::parse(params.get("via_type").and_then(Value::as_str).unwrap_or("through"))?;
    let search = params.get("search").unwrap_or(&Value::Null);
    let grid_mm = num(search, "grid_mm", "search")?;
    let grid = grid_nm(grid_mm, "search.grid_mm")?;
    let min_grid = match search.get("min_grid_mm").and_then(Value::as_f64) {
        Some(mm) => grid_nm(mm, "search.min_grid_mm")?.min(grid),
        None => mm_to_nm(grid_mm / 4.0).max(1),
    };
    let topology = params.get("topology").cloned().unwrap_or(Value::Null);
    let strategy = Strategy::parse(
        topology
            .get("strategy")
            .and_then(Value::as_str)
            .unwrap_or("euclidean_mst"),
    )?;
    let sources = crate::board::string_list(topology.get("source_pad_ids"))
        .iter()
        .map(pad)
        .collect::<Result<Vec<_>, _>>()?;
    let branch_width = topology
        .get("branch_width_mm")
        .and_then(Value::as_f64)
        .filter(|w| *w > 0.0);
    let sinks = crate::board::string_list(topology.get("sinks"))
        .iter()
        .map(pad)
        .collect::<Result<HashSet<_>, _>>()?;
    let replace = match params
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("incremental")
    {
        "incremental" => false,
        "replace" => true,
        other => {
            return Err(format!(
                "route: mode must be incremental or replace, got {other:?}"
            ))
        }
    };
    let cost = crate::cost::CostModel::parse(params.get("cost").unwrap_or(&Value::Null), &s.board)?;
    let deadline = Deadline::after_ms(num(search, "deadline_ms", "search")?, "search.deadline_ms")?;
    let budget = Budget::parse(search.get("max_expansions"), "search.max_expansions")?;
    let partial_ok = params
        .get("partial_ok")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let necks = std::sync::Arc::new(NeckPolicy::parse(params.get("escape").unwrap_or(&Value::Null)));
    let many = nets.len() + pair_specs.len() > 1;
    let mut reqs = vec![];
    for net in nets {
        let pads = crate::board::string_list(net.get("pad_ids"))
            .iter()
            .map(pad)
            .collect::<Result<Vec<_>, _>>()?;
        if pads.len() < 2 {
            return Err("route: a net needs at least two pads".into());
        }
        let trunk_pads = crate::board::string_list(net.get("trunk_pad_ids"))
            .iter()
            .map(pad)
            .collect::<Result<Vec<_>, _>>()?;
        if !trunk_pads.is_empty()
            && (trunk_pads.len() < 2 || trunk_pads.iter().any(|p| !pads.contains(p)))
        {
            return Err("route: trunk_pad_ids must be two or more of the net's pad_ids".into());
        }
        let branch_cost = (!trunk_pads.is_empty())
            .then(|| cost.without_reference(s.board.pads[pads[0]].net));
        let sources: Vec<usize> = sources
            .iter()
            .copied()
            .filter(|p| pads.contains(p))
            .collect();
        // In a batch only the nets with a source grow from it; the rest keep the MST.
        let strategy = if many && strategy == Strategy::SourceRootedTree && sources.is_empty() {
            Strategy::EuclideanMst
        } else {
            strategy
        };
        reqs.push(NetRequest {
            branch: branch_width.map(|w| {
                (
                    mm_to_nm(w) / 2,
                    sinks.iter().copied().filter(|p| pads.contains(p)).collect(),
                )
            }),
            pads,
            layers: layers.clone(),
            allow_vias,
            via_type,
            allow_diagonal: search
                .get("allow_diagonal")
                .and_then(Value::as_bool)
                .unwrap_or(true),
            grid,
            min_grid,
            cost: cost.clone(),
            budget,
            strategy,
            sources,
            replace,
            // A batch net keeps what it routes; the batch decides at the end.
            partial_ok: partial_ok || many,
            necks: necks.clone(),
            window: None,
            trunk_pads,
            branch_cost,
            repair_corners: true,
        });
    }
    // `order` ranks units by net code: a net by its own position, a pair by the earlier of its
    // two nets, so a pair can route before ordinary nets.  Unnamed units keep request order
    // after the named ones.
    let order: Vec<i64> = params
        .get("order")
        .and_then(Value::as_array)
        .map(|o| o.iter().filter_map(Value::as_i64).collect())
        .unwrap_or_default();
    let rank = |nets: &[i64]| {
        nets.iter()
            .filter_map(|n| order.iter().position(|o| o == n))
            .min()
            .unwrap_or(usize::MAX)
    };
    reqs.sort_by_key(|r| rank(&[s.board.pads[r.pads[0]].net]));
    let pairs = pair_specs
        .iter()
        .map(|v| PairRequest::parse(s, v, layers.clone(), allow_vias, grid, budget, cost.clone(), &necks))
        .collect::<Result<Vec<_>, _>>()?;
    let mut units: Vec<usize> = (0..reqs.len() + pairs.len()).collect();
    units.sort_by_key(|&k| {
        let nets = if k < reqs.len() {
            vec![s.board.pads[reqs[k].pads[0]].net]
        } else {
            pairs[k - reqs.len()].nets().to_vec()
        };
        (rank(&nets), k)
    });
    let (mut base, mut ripped) = ripup(s, params.get("ripup").unwrap_or(&Value::Null))?;
    // A pair replaces its own unlocked copper.
    let pair_nets: Vec<i64> = pairs.iter().flat_map(|r| r.nets()).collect();
    let own = s.board.tracks.iter().filter(|t| pair_nets.contains(&t.net) && !t.locked).map(|t| (t.id.clone(), Kind::Track));
    let own_vias = s.board.vias.iter().filter(|v| pair_nets.contains(&v.net) && !v.locked).map(|v| (v.id.clone(), Kind::Via));
    for (id, kind) in own.chain(own_vias).collect::<Vec<_>>() {
        if base.gone.insert(id.clone()) {
            ripped.push((id, kind));
        }
    }
    if many || !pairs.is_empty() {
        let p = crate::negotiate::Params::parse(params.get("negotiation").unwrap_or(&Value::Null))?;
        return Ok(answer_many(
            s, &reqs, &pairs, &units, &cost, &base, &ripped, &p, deadline, partial_ok,
        ));
    }
    Ok(answer(s, &reqs[0], &base, &ripped, deadline))
}

/// An open connection as a report row: its failure, the pin-field diagnosis when a pad cannot
/// be left at the routed width, the sealed pad of an enclosure, and the board objects on the
/// straight line between its pads.
fn open_json(s: &Session, req: &NetRequest, o: &Open, net: i64, scene: &Scene) -> Value {
    let board = &s.board;
    let (a, b) = (&board.pads[o.start_pad], &board.pads[o.end_pad]);
    let mut kind = o.kind;
    let mut row = json!({"start_pad_id": a.id, "end_pad_id": b.id, "net": net, "status": "not_found",
                         "failure_reason": o.reason, "attempts": attempts_json(&o.attempts)});
    if kind == "geometry" {
        let rows: Vec<Value> = [o.start_pad, o.end_pad]
            .iter()
            .filter_map(|&p| pin_field(s, scene, p, o.half_width))
            .collect();
        if !rows.is_empty() {
            kind = "pin_field_width";
            row["clearance_for_nominal_mm"] = rows
                .iter()
                .filter_map(|r| r["clearance_for_nominal_mm"].as_f64())
                .fold(f64::INFINITY, f64::min)
                .into();
            row["pin_field"] = rows.into();
        }
    }
    if let Some(sealed) = o.sealed_pad {
        let p = &board.pads[sealed];
        row["enclosed_pad"] = p.id.clone().into();
        row["enclosed_pad_net"] = p.net.into();
        row["enclosing_net"] = net.into();
    }
    let mut seen = HashSet::new();
    let mut blockers = vec![];
    for &layer in &req.layers {
        if (a.layers | b.layers) & (1 << layer) == 0 {
            continue;
        }
        let x = Copper {
            kind: Kind::Track,
            object_id: String::new(),
            net,
            layers: 1 << layer,
            shape: Shape::capsule(a.center, b.center, o.half_width),
            hole: None,
            unplated: false,
            floor: 0,
        };
        for f in s.blockers(&x, scene) {
            let id = f["against"]["object_id"]
                .as_str()
                .unwrap_or_default()
                .to_string();
            if seen.insert(id) && blockers.len() < 8 {
                blockers.push(f);
            }
        }
    }
    row["failure_kind"] = kind.into();
    row["failure_evidence"] = json!({"blockers": blockers,
        "proven_unroutable": o.kind == "geometry" && o.stop == Stop::Exhausted});
    row
}

fn merge(mut v: Value, extra: Value) -> Value {
    if let (Some(o), Some(e)) = (v.as_object_mut(), extra.as_object()) {
        o.extend(e.clone());
    }
    v
}

/// One net's routing as a report: its fields, its operations (removals, then the copper), the
/// open connections and design issues.
struct Report {
    base: Value,
    operations: Vec<Value>,
    unrouted: Vec<Value>,
    design_issues: Vec<Value>,
}

fn report(s: &Session, req: &NetRequest, result: &NetResult) -> Report {
    let board = &s.board;
    let net = result.net;
    let (via_size, via_drill) = s.rules.via_for(net);
    let trunk = s.rules.track_width(net) / 2;
    let mut operations = removal_ops(&result.removed);
    let mut connections = vec![];
    let mut paths = vec![];
    let (mut length_nm, mut vias, mut segments, mut bends_45, mut right_angles) =
        (0.0, 0, 0, 0, 0);
    for j in &result.joined {
        let width = nm_to_mm(j.half_width * 2);
        let runs = &j.found.runs;
        let mut conn_paths = vec![];
        for (k, run) in runs.iter().enumerate() {
            let layer = &board.layers[run.layer].name;
            for w in run.points.windows(2) {
                operations.push(
                    json!({"op": "add_track", "arguments": {"start": mm(w[0]), "end": mm(w[1]),
                                       "width_mm": width, "layer": layer, "net": net}}),
                );
            }
            if k + 1 < runs.len() {
                let at = *run.points.last().expect("a run has points");
                let next = runs[k + 1].layer;
                let (class, _) = board
                    .via_between(req.via_type, run.layer, next)
                    .expect("the search places only vias its type allows");
                // The two end layers, top first.
                let (top, bottom) = if class == "through" {
                    (0, board.layers.len() - 1)
                } else {
                    (run.layer.min(next), run.layer.max(next))
                };
                let ends = [&board.layers[top].name, &board.layers[bottom].name];
                operations.push(json!({"op": "add_via", "arguments": {"at": mm(at), "size_mm": nm_to_mm(via_size),
                    "drill_mm": nm_to_mm(via_drill), "layers": ends, "via_type": class, "net": net}}));
            }
            let path = json!({"layer": layer, "points": run.points.iter().map(|p| mm(*p)).collect::<Vec<_>>()});
            conn_paths.push(path.clone());
            paths.push(path);
            length_nm += length(&run.points);
            segments += run.points.len() - 1;
            bends_45 += run
                .points
                .windows(3)
                .filter(|w| matches!((heading(w[0], w[1]), heading(w[1], w[2])), (Some(a), Some(b)) if turn(a, b) == 1))
                .count();
        }
        for &(layer, a, b, hw) in &j.necks {
            let layer = &board.layers[layer].name;
            operations.push(
                json!({"op": "add_track", "arguments": {"start": mm(a), "end": mm(b),
                                   "width_mm": nm_to_mm(2 * hw), "layer": layer, "net": net}}),
            );
            let path = json!({"layer": layer, "points": [mm(a), mm(b)], "width_mm": nm_to_mm(2 * hw), "neck": true});
            conn_paths.push(path.clone());
            paths.push(path);
            length_nm += a.dist(b);
            segments += 1;
        }
        vias += runs.len() - 1;
        right_angles += j.found.right_angles;
        connections.push(json!({"start_pad_id": board.pads[j.start_pad].id, "end_pad_id": board.pads[j.end_pad].id, "net": net,
            "target": {"kind": j.target.kind, "object_id": j.target.object},
            "from": j.from.as_ref().map(|f| json!({"kind": f.kind, "object_id": f.object})), "width_mm": width,
            "shape": j.found.shape, "paths": conn_paths, "via_count": runs.len() - 1,
            "length_mm": round_mm(runs.iter().map(|r| length(&r.points)).sum::<f64>()
                                  + j.necks.iter().map(|n| n.1.dist(n.2)).sum::<f64>()),
            "straight_line_mm": round_mm(board.pads[j.start_pad].center.dist(board.pads[j.end_pad].center)),
            "attempts": attempts_json(&j.attempts)}));
    }
    let unrouted: Vec<Value> = result
        .open
        .iter()
        .map(|o| open_json(s, req, o, net, &result.scene))
        .collect();
    let issue_at = req.cost.of(net).design_issue_at;
    let design_issues: Vec<Value> = result
        .joined
        .iter()
        .filter(|j| j.found.runs.len() > issue_at)
        .map(|j| json!({"kind": "routing.via_count_design_issue", "start_pad_id": board.pads[j.start_pad].id,
                        "via_count": j.found.runs.len() - 1, "design_issue_at": issue_at,
                        "detail": "this many vias on one connection points at placement or the layer stack-up"}))
        .collect();
    let metrics = json!({
        "edge_count": result.joined.len() + result.open.len(), "routed_edge_count": result.joined.len(),
        "unrouted_edge_count": result.open.len(), "segment_count": segments, "via_count": vias,
        "length_mm": round_mm(length_nm), "bends_45": bends_45, "right_angles": right_angles,
        "expanded": result.expanded(), "copper_mode": if req.replace { "replace" } else { "incremental" },
        "preserved_connection_count": req.pads.len() - result.initial_components,
        "tree_attach_count": result.joined.iter().filter(|j| j.target.kind != "pad").count(),
        "branch_edge_count": result.joined.iter().filter(|j| j.half_width != trunk).count(),
        "pin_access_corridors": result.access_count,
        "enclosures_avoided": result.joined.iter().filter(|j| j.avoided_seal.is_some()).count(),
        "neck_count": result.joined.iter().map(|j| j.necks.len()).sum::<usize>(),
        "corner_repair_count": result.joined.iter().map(|j| j.found.repaired_corners).sum::<usize>(),
        "shape": result.joined.first().map(|j| j.found.shape),
        "straight_line_mm": nm_to_mm(board.pads[req.pads[0]].center.dist(board.pads[req.pads[1]].center).round() as i64),
    });
    let kind = if req.trunk_pads.is_empty() { req.strategy.name() } else { "signal_path_trunk" };
    let base = json!({"net": net, "net_name": board.net_name(net), "topology_kind": kind,
                      "pad_ids": req.pads.iter().map(|&p| board.pads[p].id.clone()).collect::<Vec<_>>(),
                      "routing_role": req.cost.role(net).name(),
                      "connections": connections, "paths": paths, "metrics": metrics,
                      "trunk_through_branch_pads": result.trunk_through_branch_pads.iter()
                          .map(|&p| board.pads[p].id.clone()).collect::<Vec<_>>(),
                      "unrouted_connections": unrouted, "design_issues": design_issues});
    Report {
        base,
        operations,
        unrouted,
        design_issues,
    }
}

/// The verdict on finished routing: an incomplete result fails closed unless `partial_ok`, and
/// whatever ships passes `check_copper` as a whole first (the commit gate).
fn verdict(
    s: &Session,
    base: Value,
    operations: Vec<Value>,
    unrouted: &[Value],
    routed: usize,
    partial_ok: bool,
) -> Value {
    let partial = !unrouted.is_empty() && partial_ok && routed > 0;
    if !unrouted.is_empty() && !partial {
        let first = &unrouted[0];
        return merge(
            base,
            json!({"success": false, "status": "not_found", "stage": "search",
            "failure_kind": first["failure_kind"], "failure_reason": first["failure_reason"],
            "failure_evidence": first["failure_evidence"], "pin_field": first.get("pin_field"), "operations": []}),
        );
    }
    // Commit gate: the whole result under `check_copper`, own vias against each other included.
    let gate = match s.check_copper(&operations, &[], &[]) {
        Ok(g) => g,
        Err(e) => {
            return merge(
                base,
                json!({"success": false, "status": "not_found", "stage": "board_check",
                                      "failure_kind": "internal", "failure_reason": e, "operations": []}),
            )
        }
    };
    if gate["clear"] != true {
        return merge(
            base,
            json!({"success": false, "status": "not_found", "stage": "board_check",
            "failure_kind": "geometry", "failure_reason": "the finished route breaks a board rule",
            "failure_evidence": {"findings": gate["findings"]}, "operations": []}),
        );
    }
    if partial {
        let first = &unrouted[0];
        return merge(
            base,
            json!({"success": false, "status": "partially_routed", "partial": true, "stage": "search",
            "failure_kind": first["failure_kind"], "failure_reason": first["failure_reason"], "operations": operations}),
        );
    }
    merge(
        base,
        json!({"success": true, "status": "found", "stage": "done", "operations": operations}),
    )
}

fn input_failure(e: String) -> Value {
    json!({"success": false, "status": "not_found", "failure_kind": "input", "stage": "topology",
           "failure_reason": e, "operations": []})
}

fn answer(s: &Session, req: &NetRequest, base: &Scene, ripped: &[(String, Kind)], deadline: Deadline) -> Value {
    let result = match route_net(s, req, base, None, deadline) {
        Ok(r) => r,
        Err(e) => return input_failure(e),
    };
    let mut r = report(s, req, &result);
    r.base["metrics"]["ripup_object_count"] = ripped.len().into();
    r.base["metrics"]["thermal_spokes_reserved"] = s.thermal_spokes.into();
    let mut operations = removal_ops(ripped);
    operations.extend(r.operations);
    verdict(
        s,
        r.base,
        operations,
        &r.unrouted,
        result.joined.len(),
        req.partial_ok,
    )
}

/// A batch of nets: negotiated, then one verdict over all of them.
/// A pair's report in a batch: one connection per lane, or per lane an open connection carrying
/// the pair's failure.
fn pair_report(s: &Session, req: &PairRequest, r: &PairRouted) -> Report {
    let board = &s.board;
    let v = &r.value;
    let ends = req.pads();
    let mut answer = v.clone();
    answer.as_object_mut().expect("an object").remove("operations");
    let ok = v["success"] == true;
    let mut connections = vec![];
    let mut unrouted = vec![];
    for l in 0..2 {
        let (a, b) = (&board.pads[ends[0][l]], &board.pads[ends[1][l]]);
        let route = &v["routes"][l];
        if ok {
            connections.push(json!({"start_pad_id": a.id, "end_pad_id": b.id, "net": r.nets[l],
                "target": {"kind": "pad", "object_id": b.id}, "shape": "differential_pair",
                "width_mm": nm_to_mm(s.rules.track_width(r.nets[l])),
                "paths": route["paths"], "via_count": route["metrics"]["via_count"],
                "length_mm": route["metrics"]["length_mm"],
                "straight_line_mm": round_mm(a.center.dist(b.center))}));
        } else {
            let mut row = json!({"start_pad_id": a.id, "end_pad_id": b.id, "net": r.nets[l], "status": v["status"],
                "failure_kind": v["failure_kind"], "failure_reason": v["failure_reason"],
                "failure_evidence": {"proven_unroutable": false, "differential_pair": answer}});
            // An enclosure names its pad as a net's open connection does (`open_json`).
            let enclosed = &v["failure_evidence"]["enclosed_pad"];
            if v["failure_kind"] == "enclosure" && enclosed.is_object() {
                row["enclosed_pad"] = enclosed["pad_id"].clone();
                row["enclosed_pad_net"] = enclosed["net"].clone();
                row["enclosing_net"] = r.nets[l].into();
            }
            unrouted.push(row);
        }
    }
    let lengths = &v["metrics"]["lengths_mm"];
    let metrics = json!({
        "edge_count": 2, "routed_edge_count": if ok { 2 } else { 0 }, "unrouted_edge_count": if ok { 0 } else { 2 },
        "via_count": if ok { v["metrics"]["via_counts"].as_array().map_or(0, |c| c.iter().filter_map(Value::as_u64).sum()) } else { 0 },
        "length_mm": if ok { lengths[0].as_f64().unwrap_or(0.0) + lengths[1].as_f64().unwrap_or(0.0) } else { 0.0 },
        "bends_45": 0, "right_angles": 0, "expanded": 0,
    });
    let base = json!({"net": r.nets[0], "pair_nets": r.nets,
                      "net_name": format!("{}/{}", board.net_name(r.nets[0]), board.net_name(r.nets[1])),
                      "topology_kind": "differential_pair",
                      "pad_ids": ends.iter().flatten().map(|&p| board.pads[p].id.clone()).collect::<Vec<_>>(),
                      "connections": connections, "metrics": metrics, "unrouted_connections": unrouted,
                      "differential_pair": answer});
    Report {
        base,
        operations: if ok { v["operations"].as_array().cloned().unwrap_or_default() } else { vec![] },
        unrouted,
        design_issues: vec![],
    }
}

#[allow(clippy::too_many_arguments)]
fn answer_many(
    s: &Session,
    reqs: &[NetRequest],
    pairs: &[PairRequest],
    units: &[usize],
    cost: &crate::cost::CostModel,
    base: &Scene,
    ripped: &[(String, Kind)],
    p: &crate::negotiate::Params,
    deadline: Deadline,
    partial_ok: bool,
) -> Value {
    let neg = match crate::negotiate::negotiate(s, reqs, pairs, units, cost, base, p, deadline) {
        Ok(n) => n,
        Err(e) => return input_failure(e),
    };
    let mut operations = removal_ops(ripped);
    let (mut nets, mut unrouted, mut issues) = (vec![], vec![], vec![]);
    let (
        mut edges,
        mut routed,
        mut vias,
        mut length_mm,
        mut bends_45,
        mut right_angles,
    ) = (0, 0, 0, 0.0, 0, 0);
    for (k, outcome) in neg.results.iter().enumerate() {
        let mut r = match outcome {
            Outcome::Net(result) => report(s, &reqs[k], result),
            Outcome::Pair(result) => pair_report(s, &pairs[k - reqs.len()], result),
        };
        if neg.legalized.contains(&k) {
            // Rerouted with the batch's kept nets as obstacles: open for want of room, not proven.
            for row in r
                .unrouted
                .iter_mut()
                .filter(|row| row["failure_kind"] != "not_attempted")
            {
                row["failure_kind"] = "congestion".into();
                row["failure_evidence"]["proven_unroutable"] = false.into();
                row["failure_reason"] = "no room left by the other nets of the batch (negotiation did not converge; see congestion_hotspots)".into();
            }
            r.base["unrouted_connections"] = r.unrouted.clone().into();
        }
        let m = &r.base["metrics"];
        let count = |key: &str| m[key].as_u64().unwrap_or(0) as usize;
        edges += count("edge_count");
        routed += count("routed_edge_count");
        vias += count("via_count");
        bends_45 += count("bends_45");
        right_angles += count("right_angles");
        length_mm += m["length_mm"].as_f64().unwrap_or(0.0);
        operations.extend(r.operations);
        unrouted.extend(r.unrouted);
        issues.extend(r.design_issues);
        nets.push(r.base);
    }
    let connections: Vec<Value> = nets
        .iter()
        .flat_map(|n| n["connections"].as_array().cloned().unwrap_or_default())
        .collect();
    let metrics = json!({
        "net_count": reqs.len() + 2 * pairs.len(), "pair_count": pairs.len(), "requested_connection_count": edges, "routed_connection_count": routed,
        "unrouted_connection_count": edges - routed, "via_count": vias, "length_mm": (length_mm * 1e3).round() / 1e3,
        // Every round's searches, not only the kept results': the work the batch cost.
        "bends_45": bends_45, "right_angles": right_angles, "expanded": neg.expanded,
        "negotiation_rounds": neg.rounds.len(), "negotiation_stop_reason": neg.stop,
        "ripup_object_count": ripped.len(), "thermal_spokes_reserved": s.thermal_spokes,
    });
    let base = json!({
        "nets": nets, "connections": connections, "unrouted_connections": unrouted, "design_issues": issues,
        "metrics": metrics, "congestion_hotspots": neg.hotspots,
        "negotiation": {"stop_reason": neg.stop, "rounds": neg.rounds, "cell_mm": nm_to_mm(neg.cell),
                        "polished_nets": neg.polished,
                        "legalized_nets": neg.legalized.iter().flat_map(|&k| neg.results[k].copper().into_iter().map(|(net, _)| net)).collect::<Vec<_>>(),
                        "params": {"pres_fac": p.pres_fac, "pres_growth": p.pres_growth, "hist_fac": p.hist_fac,
                                   "max_rounds": p.max_rounds}},
    });
    verdict(s, base, operations, &unrouted, routed, partial_ok)
}
