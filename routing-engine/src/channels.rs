//! A local Delaunay roadmap. Its paths are soft guides for the octilinear solver.
//! Only the sampled graph can be disconnected; it cannot establish geometric impossibility.

use crate::board::Pad;
use crate::check::{Scene, Session};
use crate::copper::{Copper, Kind};
use crate::geom::{mm_to_nm, nm_to_mm, BBox, Nm, Pt, Shape};
use crate::octi::DIRS;
use crate::search::Deadline;
use delaunator::{triangulate, Point};
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::{BTreeSet, BinaryHeap};

struct Probe<'a> {
    session: &'a Session,
    scene: Scene,
    net: i64,
    width: Nm,
}

impl Probe<'_> {
    fn track(&self, layer: usize, a: Pt, b: Pt) -> Copper {
        Copper {
            kind: Kind::Track,
            object_id: String::new(),
            net: self.net,
            layers: 1 << layer,
            shape: Shape::capsule(a, b, self.width / 2),
            hole: None,
            unplated: false,
            floor: 0,
        }
    }

    fn clear(&self, layer: usize, a: Pt, b: Pt) -> bool {
        !self.session.blocked(&self.track(layer, a, b), &self.scene)
    }

    fn via_clear(&self, p: Pt) -> bool {
        let (size, drill) = self.session.rules.via_for(self.net);
        let via = Copper {
            kind: Kind::Via,
            object_id: String::new(),
            net: self.net,
            layers: self.session.board.all_layers(),
            shape: Shape::circle(p, size / 2),
            hole: Some(Shape::circle(p, drill / 2)),
            unplated: false,
            floor: 0,
        };
        !self.session.blocked(&via, &self.scene)
    }
}

fn xy(p: Pt) -> [f64; 2] {
    [nm_to_mm(p.x), nm_to_mm(p.y)]
}

/// Sample past the end of the pad in each octilinear direction. The evidence names the
/// objects that conflict with that whole stub, independently of any long-distance path.
fn exits(probe: &Probe, pad: &Pad, layers: &[usize], sites: &mut BTreeSet<Pt>) -> Vec<Value> {
    let mut rows = Vec::new();
    let bounds = pad.shape.bbox();
    for &(dx, dy) in &DIRS {
        let half_x = (bounds.x1 - bounds.x0) / 2;
        let half_y = (bounds.y1 - bounds.y0) / 2;
        let to_edge = match (dx, dy) {
            (0, _) => half_y,
            (_, 0) => half_x,
            _ => half_x.min(half_y),
        };
        let reach = to_edge + probe.session.rules.net_clearance(pad.net) + probe.width;
        let end = Pt::new(pad.center.x + dx * reach, pad.center.y + dy * reach);
        for extra in [0, reach / 2, reach, reach + 500_000, reach + 1_000_000] {
            sites.insert(Pt::new(
                pad.center.x + dx * extra,
                pad.center.y + dy * extra,
            ));
        }
        for &layer in layers.iter().filter(|&&l| pad.layers & (1 << l) != 0) {
            let blockers = probe
                .session
                .blockers(&probe.track(layer, pad.center, end), &probe.scene);
            rows.push(
                json!({"layer": probe.session.board.layers[layer].name, "to_mm": xy(end),
                "direction": [dx,dy], "clear": blockers.is_empty(), "blockers": blockers}),
            );
        }
    }
    rows
}

struct Edge {
    to: usize,
    cost: Nm,
    id: usize,
}

struct Roadmap {
    edges: Vec<Vec<Edge>>,
    prices: Vec<Nm>,
}

impl Roadmap {
    fn link(&mut self, a: usize, b: usize, cost: Nm) {
        let id = self.prices.len();
        self.prices.push(0);
        self.edges[a].push(Edge { to: b, cost, id });
        self.edges[b].push(Edge { to: a, cost, id });
    }

    fn shortest(
        &mut self,
        starts: &[usize],
        goals: &[usize],
        deadline: Deadline,
    ) -> Option<Vec<usize>> {
        let mut distance = vec![i64::MAX; self.edges.len()];
        let mut parent = vec![None; self.edges.len()];
        let mut queue = BinaryHeap::new();
        for &start in starts {
            distance[start] = 0;
            queue.push(Reverse((0, start)));
        }
        while let Some(Reverse((cost, node))) = queue.pop() {
            if deadline.passed() {
                return None;
            }
            if cost != distance[node] {
                continue;
            }
            if goals.contains(&node) {
                let mut path = vec![node];
                while let Some((prev, edge)) = parent[*path.last().unwrap()] {
                    self.prices[edge] += distance[*path.last().unwrap()] - distance[prev];
                    path.push(prev);
                }
                path.reverse();
                return Some(path);
            }
            for edge in &self.edges[node] {
                let next = cost + edge.cost + self.prices[edge.id];
                if next < distance[edge.to] {
                    distance[edge.to] = next;
                    parent[edge.to] = Some((node, edge.id));
                    queue.push(Reverse((next, edge.to)));
                }
            }
        }
        None
    }
}

fn build(probe: &Probe, points: &[Pt], layers: &[usize], deadline: Deadline) -> Option<Roadmap> {
    let count = points.len();
    let mut graph = Roadmap {
        edges: (0..layers.len() * count).map(|_| vec![]).collect(),
        prices: vec![],
    };
    let mut legal_layers = vec![Vec::new(); count];
    for (side, &layer) in layers.iter().enumerate() {
        let mut ids = Vec::new();
        let mut coords = Vec::new();
        for (i, &p) in points.iter().enumerate() {
            if deadline.passed() {
                return None;
            }
            if probe.clear(layer, p, p) {
                ids.push(i);
                coords.push(Point {
                    x: p.x as f64,
                    y: p.y as f64,
                });
                legal_layers[i].push(side);
            }
        }
        let mesh = triangulate(&coords);
        for (edge, &opposite) in mesh.halfedges.iter().enumerate() {
            if deadline.passed() {
                return None;
            }
            if opposite < edge {
                continue;
            }
            let a = ids[mesh.triangles[edge]];
            let b = ids[mesh.triangles[delaunator::next_halfedge(edge)]];
            if probe.clear(layer, points[a], points[b]) {
                graph.link(
                    side * count + a,
                    side * count + b,
                    points[a].dist(points[b]).round() as Nm,
                );
            }
        }
    }
    for (i, sides) in legal_layers.iter().enumerate() {
        if deadline.passed() {
            return None;
        }
        if sides.len() > 1 && probe.via_clear(points[i]) {
            for (j, &a) in sides.iter().enumerate() {
                for &b in &sides[..j] {
                    graph.link(a * count + i, b * count + i, 3_000_000);
                }
            }
        }
    }
    Some(graph)
}

fn candidate(
    probe: &Probe,
    points: &[Pt],
    layers: &[usize],
    path: &[usize],
    pitch: Nm,
    deadline: Deadline,
) -> Option<Value> {
    let mut corridors = vec![];
    let mut transitions = vec![];
    let mut length = 0.0;
    let mut start = 0;
    let at = |i: usize| points[path[i] % points.len()];
    while start < path.len() {
        let side = path[start] / points.len();
        let layer = layers[side];
        let end = start
            + path[start..]
                .iter()
                .take_while(|&&n| n / points.len() == side)
                .count()
            - 1;
        let mut polyline = vec![xy(at(start))];
        let mut i = start;
        while i < end {
            let j = (i + 1..=end)
                .rev()
                .take_while(|_| !deadline.passed())
                .find(|&j| probe.clear(layer, at(i), at(j)))?;
            length += at(i).dist(at(j));
            polyline.push(xy(at(j)));
            i = j;
        }
        if polyline.len() > 1 {
            corridors.push(json!({"net":probe.session.board.net_name(probe.net), "layers":[probe.session.board.layers[layer].name],
                "polyline_mm":polyline, "half_width_mm":0.75*nm_to_mm(pitch)}));
        }
        if end + 1 < path.len() {
            transitions.push(xy(at(end)));
        }
        start = end + 1;
    }
    Some(
        json!({"guides":{"corridors":corridors,"try_waypoints":true}, "length_mm":length/1e6, "through_via_sites_mm":transitions}),
    )
}

pub fn local_channels(s: &Session, params: &Value) -> Result<Value, String> {
    let pad = |key: &str| {
        s.board
            .pads
            .iter()
            .position(|p| Some(p.id.as_str()) == params[key].as_str())
            .ok_or_else(|| format!("unknown pad in {key}"))
    };
    let pair = [pad("start_pad_id")?, pad("end_pad_id")?];
    let [a, b] = pair.map(|i| &s.board.pads[i]);
    if a.net <= 0 || a.net != b.net || a.center == b.center {
        return Err("local channels require distinct positions on one named net".into());
    }
    let layers: Vec<_> = crate::board::string_list(params.get("layers"))
        .iter()
        .map(|name| {
            s.board
                .layer_index(name)
                .ok_or_else(|| format!("unknown layer {name}"))
        })
        .collect::<Result<_, _>>()?;
    if layers.is_empty() || layers.iter().collect::<BTreeSet<_>>().len() != layers.len() {
        return Err("local channels need distinct copper layers".into());
    }
    let margin = mm_to_nm(params["margin_mm"].as_f64().ok_or("missing margin_mm")?);
    let pitch = mm_to_nm(params["pitch_mm"].as_f64().ok_or("missing pitch_mm")?);
    if pitch <= 0 || margin < 0 {
        return Err("invalid sampling dimensions".into());
    }
    let deadline = Deadline::after_ms(
        params["deadline_ms"]
            .as_f64()
            .ok_or("missing deadline_ms")?,
        "deadline_ms",
    )?;
    let probe = Probe {
        session: s,
        scene: crate::route::ripup(s, &params["ripup"])?.0,
        net: a.net,
        width: s.rules.track_width(a.net),
    };
    let mut sites = BTreeSet::new();
    let access = [
        exits(&probe, a, &layers, &mut sites),
        exits(&probe, b, &layers, &mut sites),
    ];
    let mut window = BBox::empty();
    window.add(a.center);
    window.add(b.center);
    window = window.inflate(margin);
    sites.retain(|p| window.x0 <= p.x && p.x <= window.x1 && window.y0 <= p.y && p.y <= window.y1);
    let result = |sites: usize, edges: usize, candidates: Vec<Value>, status: &str| {
        json!({"success":true,"board_sha256":s.board.source_sha256,"net":s.board.net_name(a.net),
        "window_mm":[xy(Pt::new(window.x0,window.y0)),xy(Pt::new(window.x1,window.y1))],
        "pitch_mm":nm_to_mm(pitch),"sites":sites,"legal_edges":edges,"status":status,
        "start_exits":access[0],"end_exits":access[1],"candidates":candidates})
    };
    let anchors = if params["use_connected_copper"].as_bool() == Some(true) {
        let Some(groups) = crate::topology::component_anchors(s, a.net, pair, &probe.scene.gone)
        else {
            return Ok(result(sites.len(), 0, vec![], "already_connected"));
        };
        groups
    } else {
        [vec![(a.center, a.layers)], vec![(b.center, b.layers)]]
    };
    for &(p, _) in anchors.iter().flatten() {
        if window.x0 <= p.x && p.x <= window.x1 && window.y0 <= p.y && p.y <= window.y1 {
            sites.insert(p);
        }
    }
    for (row, y) in (window.y0..=window.y1).step_by(pitch as usize).enumerate() {
        let offset = (row % 2) as Nm * pitch / 2;
        for x in (window.x0 + offset..=window.x1).step_by(pitch as usize) {
            if deadline.passed() {
                return Ok(result(sites.len(), 0, vec![], "deadline"));
            }
            sites.insert(Pt::new(x, y));
        }
    }
    let points: Vec<_> = sites.into_iter().collect();
    let Some(mut graph) = build(&probe, &points, &layers, deadline) else {
        return Ok(result(points.len(), 0, vec![], "deadline"));
    };
    let [starts, goals] = anchors.map(|group| {
        let mut nodes = BTreeSet::new();
        for (point, mask) in group {
            if let Ok(i) = points.binary_search(&point) {
                nodes.extend(
                    layers
                        .iter()
                        .enumerate()
                        .filter(|(_, layer)| mask & (1 << **layer) != 0)
                        .map(|(side, _)| side * points.len() + i),
                );
            }
        }
        nodes.into_iter().collect::<Vec<_>>()
    });
    let mut candidates = vec![];
    for _ in 0..3 {
        let Some(path) = graph.shortest(&starts, &goals, deadline) else {
            break;
        };
        let Some(option) = candidate(&probe, &points, &layers, &path, pitch, deadline) else {
            break;
        };
        if !candidates.contains(&option) {
            candidates.push(option);
        }
    }
    let status = if deadline.passed() {
        "deadline"
    } else if candidates.is_empty() {
        "no_sampled_path"
    } else {
        "found"
    };
    Ok(result(points.len(), graph.prices.len(), candidates, status))
}
