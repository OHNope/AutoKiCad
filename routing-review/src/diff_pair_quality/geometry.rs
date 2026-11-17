//! Pair copper geometry measurements: chains, coupling, spacing, and layer symmetry.

use super::*;
use crate::planar::*;

// --- geometry ---------------------------------------------------------------

fn round6(v: f64) -> f64 {
    py_round_digits(v, 6)
}

/// `_chains`: order one polarity's segments into traversable chains.
fn chains(segments: &[Segment], via_points: &HashSet<(i64, i64)>) -> Vec<Vec<Segment>> {
    let key = |layer: &str, point: [f64; 2]| -> (String, i64, i64) {
        if via_points.contains(&(
            (point[0] * 1e6).round() as i64,
            (point[1] * 1e6).round() as i64,
        )) {
            (
                "*".to_string(),
                (point[0] * 1e6).round() as i64,
                (point[1] * 1e6).round() as i64,
            )
        } else {
            (
                layer.to_string(),
                (point[0] * 1e6).round() as i64,
                (point[1] * 1e6).round() as i64,
            )
        }
    };
    let mut incident: HashMap<(String, i64, i64), Vec<usize>> = HashMap::new();
    for (index, seg) in segments.iter().enumerate() {
        incident
            .entry(key(&seg.layer, seg.start))
            .or_default()
            .push(index);
        incident
            .entry(key(&seg.layer, seg.end))
            .or_default()
            .push(index);
    }
    let mut unused: HashSet<usize> = (0..segments.len()).collect();
    let mut out: Vec<Vec<Segment>> = Vec::new();
    let walk = |start_key: (String, i64, i64),
                incident: &HashMap<(String, i64, i64), Vec<usize>>,
                unused: &mut HashSet<usize>|
     -> Vec<Segment> {
        let mut chain: Vec<Segment> = Vec::new();
        let mut key = start_key;
        loop {
            let available: Vec<usize> = incident
                .get(&key)
                .cloned()
                .unwrap_or_default()
                .into_iter()
                .filter(|i| unused.contains(i))
                .collect();
            if available.is_empty() {
                return chain;
            }
            let index = *available.iter().min().unwrap();
            unused.remove(&index);
            let segment = segments[index].clone();
            let node = [key.1 as f64 / 1e6, key.2 as f64 / 1e6];
            let far = if segment.start == node {
                segment.end
            } else {
                segment.start
            };
            let layer = segment.layer.clone();
            chain.push(Segment {
                from: Some(node),
                to: Some(far),
                ..segment
            });
            let far_key = ((far[0] * 1e6).round() as i64, (far[1] * 1e6).round() as i64);
            key = if via_points.contains(&far_key) {
                ("*".to_string(), far_key.0, far_key.1)
            } else {
                (layer, far_key.0, far_key.1)
            };
            if incident.get(&key).map(|v| v.len()).unwrap_or(0) != 2 {
                return chain;
            }
        }
    };
    let mut keys: Vec<(String, i64, i64)> = incident.keys().cloned().collect();
    keys.sort();
    for key in &keys {
        if let Some(members) = incident.get(key) {
            if members.len() == 1 && members[0] < segments.len() && unused.contains(&members[0]) {
                let chain = walk(key.clone(), &incident, &mut unused);
                if !chain.is_empty() {
                    out.push(chain);
                }
            }
        }
    }
    for key in &keys {
        if let Some(members) = incident.get(key) {
            if members.iter().any(|i| unused.contains(i)) {
                let chain = walk(key.clone(), &incident, &mut unused);
                if !chain.is_empty() {
                    out.push(chain);
                }
            }
        }
    }
    out
}

/// `_samples`: midpoint-sample a chain at a fixed arc step.
fn samples(chain: &[Segment], step_mm: f64) -> Vec<Value> {
    let mut result: Vec<Value> = Vec::new();
    for segment in chain {
        let length = segment.length_mm;
        let count = ((length / step_mm).ceil() as usize).max(1);
        let span = length / count as f64;
        let start = segment.from.unwrap_or(segment.start);
        let end = segment.to.unwrap_or(segment.end);
        for index in 0..count {
            let ratio = (index as f64 + 0.5) * span / length;
            result.push(json!({
                "point": [start[0] + (end[0] - start[0]) * ratio, start[1] + (end[1] - start[1]) * ratio],
                "layer": segment.layer,
                "width_mm": segment.width_mm,
                "weight_mm": span,
            }));
        }
    }
    result
}

fn edge_gap(point: [f64; 2], width_mm: f64, others: &[Value]) -> Option<f64> {
    if others.is_empty() {
        return None;
    }
    let mut min = f64::INFINITY;
    for other in others {
        let start = point_of(other.get("start").unwrap_or(&Value::Null));
        let end = point_of(other.get("end").unwrap_or(&Value::Null));
        let w = f64_of(other, "width_mm");
        let d = point_segment_distance(point, start, end) - (width_mm + w) / 2.0;
        if d < min {
            min = d;
        }
    }
    Some(min.max(0.0))
}

fn centerline_gap(point: [f64; 2], others: &[Value]) -> Option<f64> {
    if others.is_empty() {
        return None;
    }
    others
        .iter()
        .map(|other| {
            let start = point_of(other.get("start").unwrap_or(&Value::Null));
            let end = point_of(other.get("end").unwrap_or(&Value::Null));
            point_segment_distance(point, start, end)
        })
        .reduce(f64::min)
}

fn point_in_pair_regions(point: [f64; 2], regions: &Value) -> bool {
    regions
        .as_array()
        .map(|items| {
            items.iter().any(|region| {
                if let Some(bbox) = region.get("bbox_mm").and_then(|value| value.as_array()) {
                    if bbox.len() == 4 {
                        return point[0] >= bbox[0].as_f64().unwrap_or(f64::INFINITY)
                            && point[1] >= bbox[1].as_f64().unwrap_or(f64::INFINITY)
                            && point[0] <= bbox[2].as_f64().unwrap_or(f64::NEG_INFINITY)
                            && point[1] <= bbox[3].as_f64().unwrap_or(f64::NEG_INFINITY);
                    }
                }
                let center = region.get("center_mm").and_then(|value| value.as_array());
                let radius = region.get("radius_mm").and_then(|value| value.as_f64());
                match (center, radius) {
                    (Some(center), Some(radius)) if center.len() == 2 => {
                        let dx = point[0] - center[0].as_f64().unwrap_or(f64::INFINITY);
                        let dy = point[1] - center[1].as_f64().unwrap_or(f64::INFINITY);
                        dx * dx + dy * dy <= radius * radius
                    }
                    _ => false,
                }
            })
        })
        .unwrap_or(false)
}

/// `_coupling`: split one polarity's copper into coupled and uncoupled arc length.
fn coupling(
    segments: &[Segment],
    others: &[Segment],
    window_mm: f64,
    step_mm: f64,
    via_points: &HashSet<(i64, i64)>,
    coupled_regions: &Value,
    escape_regions: &Value,
) -> Value {
    let mut by_layer: HashMap<String, Vec<Value>> = HashMap::new();
    for other in others {
        by_layer
            .entry(other.layer.clone())
            .or_default()
            .push(json!({
                "start": other.start, "end": other.end, "width_mm": other.width_mm,
            }));
    }
    let mut coupled = 0.0f64;
    let mut uncoupled = 0.0f64;
    let mut longest = 0.0f64;
    let mut gaps: Vec<f64> = Vec::new();
    let mut centerline_gaps: Vec<f64> = Vec::new();
    let mut escape_length = 0.0f64;
    let mut outside_declared_regions = 0.0f64;
    let has_coupled_regions = coupled_regions
        .as_array()
        .map(|v| !v.is_empty())
        .unwrap_or(false);
    for chain in chains(segments, via_points) {
        let mut run = 0.0f64;
        for sample in samples(&chain, step_mm) {
            let point = point_of(sample.get("point").unwrap_or(&Value::Null));
            let weight = sample["weight_mm"].as_f64().unwrap_or(0.0);
            if point_in_pair_regions(point, escape_regions) {
                escape_length += weight;
                longest = longest.max(run);
                run = 0.0;
                continue;
            }
            if has_coupled_regions && !point_in_pair_regions(point, coupled_regions) {
                outside_declared_regions += weight;
                longest = longest.max(run);
                run = 0.0;
                continue;
            }
            let width = sample["width_mm"].as_f64().unwrap_or(0.0);
            let layer = sample["layer"].as_str().unwrap_or("");
            let gap = edge_gap(
                point,
                width,
                by_layer.get(layer).map(|v| v.as_slice()).unwrap_or(&[]),
            );
            let centerline = centerline_gap(
                point,
                by_layer.get(layer).map(|v| v.as_slice()).unwrap_or(&[]),
            );
            if let Some(g) = gap {
                if g <= window_mm {
                    coupled += weight;
                    gaps.push(g);
                    if let Some(centerline) = centerline {
                        centerline_gaps.push(centerline);
                    }
                    longest = longest.max(run);
                    run = 0.0;
                } else {
                    uncoupled += weight;
                    run += weight;
                }
            } else {
                uncoupled += weight;
                run += weight;
            }
        }
        longest = longest.max(run);
    }
    let mean = if gaps.is_empty() {
        None
    } else {
        Some(gaps.iter().sum::<f64>() / gaps.len() as f64)
    };
    let variance = if gaps.is_empty() {
        None
    } else {
        Some(
            gaps.iter()
                .map(|v| (v - mean.unwrap()).powi(2))
                .sum::<f64>()
                / gaps.len() as f64,
        )
    };
    let centerline_mean = if centerline_gaps.is_empty() {
        None
    } else {
        Some(centerline_gaps.iter().sum::<f64>() / centerline_gaps.len() as f64)
    };
    let centerline_variance = centerline_mean.map(|m| {
        centerline_gaps.iter().map(|v| (v - m).powi(2)).sum::<f64>() / centerline_gaps.len() as f64
    });
    json!({
        "coupled_length_mm": coupled, "uncoupled_length_mm": uncoupled,
        "escape_length_mm": escape_length,
        "outside_declared_regions_length_mm": outside_declared_regions,
        "longest_uncoupled_span_mm": longest, "sample_count": gaps.len() as i64,
        "gap_min_mm": if gaps.is_empty() { Value::Null } else { json!(gaps.iter().cloned().fold(f64::INFINITY, f64::min)) },
        "gap_max_mm": if gaps.is_empty() { Value::Null } else { json!(gaps.iter().cloned().fold(0.0f64, f64::max)) },
        "gap_mean_mm": if let Some(m) = mean { json!(m) } else { Value::Null },
        "gap_stddev_mm": if let Some(v) = variance { json!(v.sqrt()) } else { Value::Null },
        "centerline_gap_min_mm": if centerline_gaps.is_empty() { Value::Null } else { json!(centerline_gaps.iter().cloned().fold(f64::INFINITY, f64::min)) },
        "centerline_gap_max_mm": if centerline_gaps.is_empty() { Value::Null } else { json!(centerline_gaps.iter().cloned().fold(0.0f64, f64::max)) },
        "centerline_gap_mean_mm": if let Some(m) = centerline_mean { json!(m) } else { Value::Null },
        "centerline_gap_stddev_mm": if let Some(v) = centerline_variance { json!(v.sqrt()) } else { Value::Null },
    })
}

fn layer_sequence(segments: &[Segment], via_points: &HashSet<(i64, i64)>) -> Vec<String> {
    let chains = chains(segments, via_points);
    if chains.is_empty() {
        return Vec::new();
    }
    let mut longest = chains
        .iter()
        .max_by(|a, b| {
            let la: f64 = a.iter().map(|s| s.length_mm).sum();
            let lb: f64 = b.iter().map(|s| s.length_mm).sum();
            la.partial_cmp(&lb)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.len().cmp(&b.len()))
        })
        .cloned()
        .unwrap_or_default();
    // Chain traversal starts at whichever endpoint the index reaches first, so
    // orient by geometry: two halves of one pair then read in the same
    // direction and their layer sequences are comparable.
    if let (Some(from), Some(to)) = (
        longest.first().and_then(|s| s.from),
        longest.last().and_then(|s| s.to),
    ) {
        if from[0] > to[0] || (from[0] == to[0] && from[1] > to[1]) {
            longest = longest
                .iter()
                .rev()
                .map(|s| Segment {
                    from: s.to,
                    to: s.from,
                    ..s.clone()
                })
                .collect();
        }
    }
    let mut sequence: Vec<String> = Vec::new();
    for seg in &longest {
        if sequence.last().map(|s| s != &seg.layer).unwrap_or(true) {
            sequence.push(seg.layer.clone());
        }
    }
    sequence
}

/// The trace width carrying the most routed length, so escape necks do not
/// shift it.
fn routed_width<'a>(segments: impl Iterator<Item = &'a Segment>) -> Option<f64> {
    let mut by_width: Vec<(f64, f64)> = Vec::new();
    for segment in segments {
        match by_width.iter_mut().find(|(w, _)| (w - segment.width_mm).abs() < 1e-6) {
            Some(entry) => entry.1 += segment.length_mm,
            None => by_width.push((segment.width_mm, segment.length_mm)),
        }
    }
    by_width.into_iter().max_by(|a, b| a.1.total_cmp(&b.1)).map(|(w, _)| w)
}

/// The pad a declared pair node names (`REF.NUM` alias or `pad:<uuid>` object id).
fn node_pad<'a>(pads: &'a [Value], id: &str) -> Option<&'a Value> {
    pads.iter().find(|pad| {
        pad["object_id"].as_str() == Some(id)
            || format!(
                "{}.{}",
                pad["reference"].as_str().unwrap_or(""),
                pad["number"].as_str().unwrap_or("")
            ) == id
    })
}

type Key = (String, i64, i64);

fn at_key(point: [f64; 2]) -> (i64, i64) {
    ((point[0] * 1e6).round() as i64, (point[1] * 1e6).round() as i64)
}

/// `segments` cut at every point where other copper joins them mid-way: another segment's end on
/// the same layer, a via, or a node pad's centre (a lane that runs on over its pad).  Each piece
/// keeps its track's identity.
fn split_at_joins(segments: &[Segment], via_points: &HashSet<(i64, i64)>, pads: &[&Value]) -> Vec<Segment> {
    let mut cuts: Vec<(Option<String>, [f64; 2])> = Vec::new();
    for seg in segments {
        cuts.push((Some(seg.layer.clone()), seg.start));
        cuts.push((Some(seg.layer.clone()), seg.end));
    }
    for at in via_points {
        cuts.push((None, [at.0 as f64 / 1e6, at.1 as f64 / 1e6]));
    }
    // A lane that runs on over a node pad is cut where it passes the pad's centre closest, when
    // that point is on the pad's copper.
    for pad in pads {
        let centre = rounded_point(&pad["position"]);
        let layers: Vec<String> = pad["layers"]
            .as_array()
            .map(|a| a.iter().filter_map(|l| l.as_str().map(String::from)).collect())
            .unwrap_or_default();
        let through = layers.iter().any(|l| l.starts_with('*'));
        let outlines = crate::geometry::pad_outlines(pad);
        for seg in segments {
            if !(through || layers.contains(&seg.layer)) {
                continue;
            }
            let along = ((centre[0] - seg.start[0]) * seg.direction[0] + (centre[1] - seg.start[1]) * seg.direction[1])
                .clamp(0.0, seg.length_mm);
            let foot = [round6(seg.start[0] + seg.direction[0] * along), round6(seg.start[1] + seg.direction[1] * along)];
            if outlines.iter().any(|o| o.path_distance(&Path::Segment(foot, foot)) <= 1e-9) {
                cuts.push((Some(seg.layer.clone()), foot));
            }
        }
    }
    let mut out = Vec::new();
    for seg in segments {
        let mut along: Vec<(f64, [f64; 2])> = cuts
            .iter()
            .filter(|(layer, _)| layer.as_ref().is_none_or(|l| *l == seg.layer))
            .filter_map(|(_, point)| {
                let t = (point[0] - seg.start[0]) * seg.direction[0] + (point[1] - seg.start[1]) * seg.direction[1];
                (t > 1e-6 && t < seg.length_mm - 1e-6
                    && point_segment_distance(*point, seg.start, seg.end) <= 1e-4)
                    .then_some((t, *point))
            })
            .collect();
        along.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        along.dedup_by(|a, b| at_key(a.1) == at_key(b.1));
        let mut from = seg.start;
        for (_, point) in along.into_iter().chain(std::iter::once((0.0, seg.end))) {
            let length = ((point[0] - from[0]).powi(2) + (point[1] - from[1]).powi(2)).sqrt();
            if length > 1e-9 {
                out.push(Segment { start: from, end: point, length_mm: length, ..seg.clone() });
            }
            from = point;
        }
    }
    out
}

/// One polarity's copper as a graph whose nodes are segment ends (a via end joins every layer).
struct CopperGraph<'a> {
    segments: &'a [Segment],
    via_points: &'a HashSet<(i64, i64)>,
    adjacent: HashMap<Key, Vec<(usize, Key)>>,
}

impl<'a> CopperGraph<'a> {
    fn new(segments: &'a [Segment], via_points: &'a HashSet<(i64, i64)>) -> Self {
        let mut graph = CopperGraph { segments, via_points, adjacent: HashMap::new() };
        for (index, seg) in segments.iter().enumerate() {
            let (a, b) = (graph.key(&seg.layer, seg.start), graph.key(&seg.layer, seg.end));
            graph.adjacent.entry(a.clone()).or_default().push((index, b.clone()));
            graph.adjacent.entry(b).or_default().push((index, a));
        }
        graph
    }

    fn key(&self, layer: &str, point: [f64; 2]) -> Key {
        let at = at_key(point);
        if self.via_points.contains(&at) {
            ("*".to_string(), at.0, at.1)
        } else {
            (layer.to_string(), at.0, at.1)
        }
    }

    /// The segment ends on the pad's copper (its real outline, reached by the segment's width) on
    /// one of its layers.
    fn touching(&self, pad: &Value) -> HashSet<Key> {
        let layers: Vec<&str> = pad["layers"]
            .as_array()
            .map(|a| a.iter().filter_map(|l| l.as_str()).collect())
            .unwrap_or_default();
        let through = layers.iter().any(|l| l.starts_with('*'));
        let outlines = crate::geometry::pad_outlines(pad);
        let mut found = HashSet::new();
        for seg in self.segments {
            if !(through || layers.contains(&seg.layer.as_str())) {
                continue;
            }
            for end in [seg.start, seg.end] {
                if outlines.iter().any(|o| o.path_distance(&Path::Segment(end, end)) <= seg.width_mm / 2.0 + 1e-6) {
                    found.insert(self.key(&seg.layer, end));
                }
            }
        }
        found
    }

    /// The shortest copper path between two pads, as segment indices; `None` when the copper does
    /// not join them.
    fn shortest(&self, from: &Value, to: &Value) -> Option<HashSet<usize>> {
        let (start, goal) = (self.touching(from), self.touching(to));
        let mut distance: HashMap<Key, f64> = start.iter().map(|k| (k.clone(), 0.0)).collect();
        let mut previous: HashMap<Key, (usize, Key)> = HashMap::new();
        let mut done: HashSet<Key> = HashSet::new();
        let reached = loop {
            let next = distance
                .iter()
                .filter(|(k, _)| !done.contains(*k))
                .min_by(|a, b| a.1.partial_cmp(b.1).unwrap_or(std::cmp::Ordering::Equal).then(a.0.cmp(b.0)))
                .map(|(k, d)| (k.clone(), *d));
            let (node, dist) = next?;
            if goal.contains(&node) {
                break node;
            }
            done.insert(node.clone());
            for (index, other) in self.adjacent.get(&node).cloned().unwrap_or_default() {
                let candidate = dist + self.segments[index].length_mm;
                if distance.get(&other).is_none_or(|d| candidate < *d) {
                    distance.insert(other.clone(), candidate);
                    previous.insert(other, (index, node.clone()));
                }
            }
        };
        let mut path = HashSet::new();
        let mut node = reached;
        while let Some((index, from)) = previous.get(&node).cloned() {
            if start.contains(&node) {
                break;
            }
            path.insert(index);
            node = from;
        }
        Some(path)
    }
}

/// The legs on the tree path between the pair's two ends: `pair_ends` when declared, else the
/// two leaves of a leg tree that is a plain path (identification refuses a branching tree without
/// `pair_ends`).  Every other leg is a stub.
pub(super) fn trunk_legs(legs: &[(usize, usize)], node_count: usize, ends: Option<(usize, usize)>) -> Option<Vec<usize>> {
    let (from, to) = match ends {
        Some(ends) => ends,
        None => {
            let leaves: Vec<usize> = (0..node_count)
                .filter(|&node| legs.iter().filter(|(a, b)| *a == node || *b == node).count() == 1)
                .collect();
            if leaves.len() != 2 {
                return None;
            }
            (leaves[0], leaves[1])
        }
    };
    // Depth-first over the tree, carrying the legs walked; each node is entered once.
    let mut seen: HashSet<usize> = HashSet::from([from]);
    let mut stack: Vec<(usize, Vec<usize>)> = vec![(from, Vec::new())];
    while let Some((node, walked)) = stack.pop() {
        if node == to {
            return Some(walked);
        }
        for (leg, (a, b)) in legs.iter().enumerate() {
            let next = if *a == node { *b } else if *b == node { *a } else { continue };
            if seen.insert(next) {
                let mut walked = walked.clone();
                walked.push(leg);
                stack.push((next, walked));
            }
        }
    }
    None
}

/// Each polarity measured along the declared legs, as an xSignal between the pair's two ends: the
/// trunk copper (every trunk leg's shortest path between its node pads) and its length, and the
/// stub copper beyond it.  A branch to any other pad (a test point) is in neither.  `None` when a
/// node pad is missing or the copper does not reach it, so the caller measures the whole net.
struct DeclaredLengths {
    positive: (Vec<Segment>, HashSet<(i64, i64)>),
    negative: (Vec<Segment>, HashSet<(i64, i64)>),
    positive_length: f64,
    negative_length: f64,
    trunk_nodes: Vec<usize>,
    positive_stub: f64,
    negative_stub: f64,
}

fn declared_lengths(
    target: &Value,
    pads: &[Value],
    positive: &[Segment],
    negative: &[Segment],
    positive_vias: &HashSet<(i64, i64)>,
    negative_vias: &HashSet<(i64, i64)>,
) -> Option<DeclaredLengths> {
    let nodes = target["pair_nodes"].as_array()?;
    if nodes.len() < 2 {
        return None;
    }
    let pad_of = |node: &Value, field: &str| node.get(field).and_then(|v| v.as_str()).and_then(|id| node_pad(pads, id));
    let node_pads: Vec<(&Value, &Value)> = nodes
        .iter()
        .map(|n| Some((pad_of(n, "positive_pad_id")?, pad_of(n, "negative_pad_id")?)))
        .collect::<Option<_>>()?;
    let legs: Vec<(usize, usize)> = match target["pair_legs"].as_array() {
        Some(legs) if !legs.is_empty() => legs
            .iter()
            .map(|leg| Some((leg.get(0)?.as_u64()? as usize, leg.get(1)?.as_u64()? as usize)))
            .collect::<Option<_>>()?,
        _ => (1..nodes.len()).map(|i| (i - 1, i)).collect(),
    };
    let ends = target["pair_ends"].as_array().filter(|e| e.len() == 2).and_then(|e| {
        Some((e[0].as_u64()? as usize, e[1].as_u64()? as usize))
    });
    let trunk = trunk_legs(&legs, nodes.len(), ends)?;
    let measure = |segments: &[Segment], vias: &HashSet<(i64, i64)>, slot: usize| {
        let node_side: Vec<&Value> = node_pads.iter().map(|pn| if slot == 0 { pn.0 } else { pn.1 }).collect();
        let split = split_at_joins(segments, vias, &node_side);
        let graph = CopperGraph::new(&split, vias);
        let per_leg: Vec<HashSet<usize>> = legs
            .iter()
            .map(|(a, b)| graph.shortest(node_side[*a], node_side[*b]))
            .collect::<Option<_>>()?;
        let union = |legs: &[usize]| -> HashSet<usize> { legs.iter().flat_map(|i| per_leg[*i].iter().copied()).collect() };
        let trunk_set = union(&trunk);
        let length: f64 = trunk_set.iter().map(|i| split[*i].length_mm).sum();
        let all: HashSet<usize> = union(&(0..legs.len()).collect::<Vec<_>>());
        let stub: f64 = all.difference(&trunk_set).map(|i| split[*i].length_mm).sum();
        let mut kept: Vec<usize> = trunk_set.into_iter().collect();
        kept.sort();
        let copper: Vec<Segment> = kept.iter().map(|i| split[*i].clone()).collect();
        let on_path: HashSet<(i64, i64)> = vias
            .iter()
            .filter(|at| copper.iter().any(|s| at_key(s.start) == **at || at_key(s.end) == **at))
            .cloned()
            .collect();
        Some(((copper, on_path), length, stub))
    };
    let (positive_copper, positive_length, positive_stub) = measure(positive, positive_vias, 0)?;
    let (negative_copper, negative_length, negative_stub) = measure(negative, negative_vias, 1)?;
    let mut trunk_nodes: Vec<usize> = trunk.iter().flat_map(|i| [legs[*i].0, legs[*i].1]).collect();
    trunk_nodes.sort();
    trunk_nodes.dedup();
    Some(DeclaredLengths {
        positive: positive_copper,
        negative: negative_copper,
        positive_length,
        negative_length,
        trunk_nodes,
        positive_stub,
        negative_stub,
    })
}

pub(super) fn pair_geometry(
    pair: &Value,
    graph: &Value,
    segs: &[Segment],
    sample_step_mm: f64,
    coupling_window_mm: Option<f64>,
) -> Value {
    let positive_net = pair["nets"]["positive"]["net"].as_i64().unwrap_or(0);
    let negative_net = pair["nets"]["negative"]["net"].as_i64().unwrap_or(0);
    let mut positive: Vec<Segment> = segs
        .iter()
        .filter(|s| s.net == positive_net)
        .cloned()
        .collect();
    let mut negative: Vec<Segment> = segs
        .iter()
        .filter(|s| s.net == negative_net)
        .cloned()
        .collect();
    let mut vias: HashMap<i64, i64> = HashMap::new();
    let mut via_points: HashMap<i64, HashSet<(i64, i64)>> = HashMap::new();
    if let Some(via_list) = graph
        .get("objects")
        .and_then(|o| o.get("vias"))
        .and_then(|v| v.as_array())
    {
        for via in via_list {
            let code = via.get("net").and_then(|v| v.as_i64()).unwrap_or(0);
            if code != positive_net && code != negative_net {
                continue;
            }
            *vias.entry(code).or_insert(0) += 1;
            let p = rounded_point(via.get("position").unwrap_or(&Value::Null));
            via_points
                .entry(code)
                .or_default()
                .insert(((p[0] * 1e6).round() as i64, (p[1] * 1e6).round() as i64));
        }
    }
    let mut positive_vias = via_points.get(&positive_net).cloned().unwrap_or_default();
    let mut negative_vias = via_points.get(&negative_net).cloned().unwrap_or_default();
    let pads: Vec<Value> = graph
        .get("objects")
        .and_then(|o| o.get("pads"))
        .and_then(|p| p.as_array())
        .cloned()
        .unwrap_or_default();
    // Declared pair nodes bound the pair: measure each polarity along its declared trunk only.
    let declared = declared_lengths(&pair["target"], &pads, &positive, &negative, &positive_vias, &negative_vias);
    if let Some(found) = &declared {
        vias.insert(positive_net, found.positive.1.len() as i64);
        vias.insert(negative_net, found.negative.1.len() as i64);
        (positive, positive_vias) = found.positive.clone();
        (negative, negative_vias) = found.negative.clone();
    }
    // Targets are the copper gap (edge to edge) and the centre-to-centre
    // pitch; a source that states only one gets the other from the routed
    // trace width.
    let trace_width = routed_width(positive.iter().chain(&negative));
    let declared_gap = pair["target"]["target_gap_mm"].as_f64();
    let declared_pitch = pair["target"]["target_pitch_mm"].as_f64();
    let target_gap = declared_gap.or_else(|| Some(declared_pitch? - trace_width?));
    let target_pitch = declared_pitch.or_else(|| Some(declared_gap? + trace_width?));
    let (window, window_source) = if let Some(w) = coupling_window_mm {
        (w, "caller".to_string())
    } else if let Some(g) = target_gap {
        (
            g * COUPLING_WINDOW_GAP_FACTOR,
            "target_gap_scaled".to_string(),
        )
    } else {
        (DEFAULT_COUPLING_WINDOW_MM, "assumed_default".to_string())
    };
    let coupled_regions = pair["target"]
        .get("coupled_regions")
        .cloned()
        .unwrap_or_else(|| json!([]));
    let escape_regions = pair["target"]
        .get("escape_regions")
        .cloned()
        .unwrap_or_else(|| json!([]));
    let forward = coupling(
        &positive,
        &negative,
        window,
        sample_step_mm,
        &positive_vias,
        &coupled_regions,
        &escape_regions,
    );
    let reverse = coupling(
        &negative,
        &positive,
        window,
        sample_step_mm,
        &negative_vias,
        &coupled_regions,
        &escape_regions,
    );
    let mut gaps: Vec<f64> = Vec::new();
    for value in [&forward, &reverse] {
        if let Some(g) = value.get("gap_min_mm").and_then(|v| v.as_f64()) {
            if g.is_finite() {
                gaps.push(g);
            }
        }
    }
    let mut maxima: Vec<f64> = Vec::new();
    for value in [&forward, &reverse] {
        if let Some(g) = value.get("gap_max_mm").and_then(|v| v.as_f64()) {
            maxima.push(g);
        }
    }
    let mut weights: Vec<(f64, i64)> = Vec::new();
    for value in [&forward, &reverse] {
        if let Some(m) = value.get("gap_mean_mm").and_then(|v| v.as_f64()) {
            weights.push((
                m,
                value
                    .get("sample_count")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0),
            ));
        }
    }
    let total_samples: i64 = weights.iter().map(|(_, c)| c).sum();
    let mean = if total_samples > 0 {
        Some(weights.iter().map(|(m, c)| m * *c as f64).sum::<f64>() / total_samples as f64)
    } else {
        None
    };
    let centerline_min = [&forward, &reverse]
        .iter()
        .filter_map(|v| v.get("centerline_gap_min_mm").and_then(|x| x.as_f64()))
        .filter(|x| x.is_finite())
        .reduce(f64::min);
    let centerline_max = [&forward, &reverse]
        .iter()
        .filter_map(|v| v.get("centerline_gap_max_mm").and_then(|x| x.as_f64()))
        .filter(|x| x.is_finite())
        .reduce(f64::max);
    let centerline_weights: Vec<(f64, i64)> = [&forward, &reverse]
        .iter()
        .filter_map(|v| {
            Some((
                v.get("centerline_gap_mean_mm")?.as_f64()?,
                v.get("sample_count")?.as_i64()?,
            ))
        })
        .collect();
    let centerline_sample_count: i64 = centerline_weights.iter().map(|(_, c)| c).sum();
    let centerline_mean = if centerline_sample_count > 0 {
        Some(
            centerline_weights
                .iter()
                .map(|(m, c)| m * *c as f64)
                .sum::<f64>()
                / centerline_sample_count as f64,
        )
    } else {
        None
    };
    let centerline_stddevs: Vec<f64> = [&forward, &reverse]
        .iter()
        .filter_map(|v| v.get("centerline_gap_stddev_mm").and_then(|x| x.as_f64()))
        .filter(|x| x.is_finite())
        .collect();
    let stddevs: Vec<f64> = [&forward, &reverse]
        .iter()
        .filter_map(|v| v.get("gap_stddev_mm").and_then(|x| x.as_f64()))
        .filter(|x| x.is_finite())
        .collect();
    let (positive_length, negative_length) = match &declared {
        Some(found) => (found.positive_length, found.negative_length),
        None => (positive.iter().map(|s| s.length_mm).sum(), negative.iter().map(|s| s.length_mm).sum()),
    };
    // Per copper layer, what a delay model needs (the trunk only, when the pair declares one).
    let layer_lengths = |copper: &[Segment]| {
        let mut out: std::collections::BTreeMap<String, f64> = std::collections::BTreeMap::new();
        for s in copper {
            *out.entry(s.layer.clone()).or_insert(0.0) += s.length_mm;
        }
        out.into_iter().map(|(k, v)| (k, json!(round6(v)))).collect::<Map<String, Value>>()
    };
    let mismatch = (positive_length - negative_length).abs();
    let shorter = positive_length.min(negative_length);
    let positive_layers = layer_sequence(&positive, &positive_vias);
    let negative_layers = layer_sequence(&negative, &negative_vias);
    let (_, pos_right) = bend_report(&positive, &pads);
    let (_, neg_right) = bend_report(&negative, &pads);
    let positive_bends: i64 = pos_right.len() as i64;
    let negative_bends: i64 = neg_right.len() as i64;
    let (forward_coupled, forward_uncoupled, forward_longest) = (
        forward["coupled_length_mm"].as_f64().unwrap_or(0.0),
        forward["uncoupled_length_mm"].as_f64().unwrap_or(0.0),
        forward["longest_uncoupled_span_mm"].as_f64().unwrap_or(0.0),
    );
    let (reverse_coupled, reverse_uncoupled, reverse_longest) = (
        reverse["coupled_length_mm"].as_f64().unwrap_or(0.0),
        reverse["uncoupled_length_mm"].as_f64().unwrap_or(0.0),
        reverse["longest_uncoupled_span_mm"].as_f64().unwrap_or(0.0),
    );
    let shared: Vec<String> = positive_layers
        .iter()
        .filter(|l| negative_layers.contains(l))
        .cloned()
        .collect();
    json!({
        "coupling_window_mm": round6(window), "coupling_window_source": window_source,
        "sample_step_mm": sample_step_mm,
        "routed": {
            "positive_length_mm": round6(positive_length),
            "negative_length_mm": round6(negative_length),
            "positive_segment_count": positive.len() as i64,
            "negative_segment_count": negative.len() as i64,
            "positive_layer_lengths_mm": layer_lengths(&positive),
            "negative_layer_lengths_mm": layer_lengths(&negative),
        },
        "length_mismatch_mm": round6(mismatch),
        "length_scope": match &declared {
            Some(found) => json!({"kind": "declared_trunk", "trunk_nodes": found.trunk_nodes,
                                  "positive_stub_length_mm": round6(found.positive_stub),
                                  "negative_stub_length_mm": round6(found.negative_stub)}),
            None if pair["target"]["pair_nodes"].as_array().is_some_and(|n| n.len() >= 2) => json!({
                "kind": "whole_net",
                "reason": "the declared node pads are not all joined by copper along pair_legs"}),
            None => json!({"kind": "whole_net"}),
        },
        "length_mismatch_ratio": if shorter > 1e-9 { Some(round6(mismatch / shorter)) } else { None },
        "coupled_length_mm": Some(round6(forward_coupled.max(reverse_coupled))),
        "uncoupled_length_mm": Some(round6(forward_uncoupled.max(reverse_uncoupled))),
        "escape_length_mm": Some(round6(
            forward["escape_length_mm"].as_f64().unwrap_or(0.0)
                .max(reverse["escape_length_mm"].as_f64().unwrap_or(0.0)))),
        "outside_declared_regions_length_mm": Some(round6(
            forward["outside_declared_regions_length_mm"].as_f64().unwrap_or(0.0)
                .max(reverse["outside_declared_regions_length_mm"].as_f64().unwrap_or(0.0)))),
        "region_semantics": {
            "coupled_regions": coupled_regions,
            "escape_regions": escape_regions,
        },
        "longest_uncoupled_span_mm": Some(round6(forward_longest.max(reverse_longest))),
        "gap_mm": {
            "min": if gaps.is_empty() { Value::Null } else { json!(round6(gaps.iter().cloned().fold(f64::INFINITY, f64::min))) },
            "max": if maxima.is_empty() { Value::Null } else { json!(round6(maxima.iter().cloned().fold(0.0f64, f64::max))) },
            "mean": if let Some(m) = mean { json!(round6(m)) } else { Value::Null },
            "stddev": if stddevs.is_empty() { Value::Null } else { json!(round6(stddevs.iter().cloned().fold(0.0f64, f64::max))) },
            "target_mm": if let Some(t) = target_gap { json!(round6(t)) } else { Value::Null },
            "target_deviation_mm": if let (Some(m), Some(t)) = (mean, target_gap) {
                json!(round6((m - t).abs()))
            } else { Value::Null },
            "measurement": "copper_edge_gap",
            "trace_width_mm": trace_width.map(round6),
            "centerline_min": if let Some(v) = centerline_min { json!(round6(v)) } else { Value::Null },
            "centerline_max": if let Some(v) = centerline_max { json!(round6(v)) } else { Value::Null },
            "centerline_mean": if let Some(v) = centerline_mean { json!(round6(v)) } else { Value::Null },
            "centerline_stddev": if centerline_stddevs.is_empty() { Value::Null } else { json!(round6(centerline_stddevs.iter().cloned().fold(0.0f64, f64::max))) },
            "centerline_target_mm": if let Some(t) = target_pitch { json!(round6(t)) } else { Value::Null },
            "centerline_target_deviation_mm": if let (Some(m), Some(t)) = (centerline_mean, target_pitch) {
                json!(round6((m - t).abs()))
            } else { Value::Null },
            "sample_count": total_samples,
        },
        "symmetry": {
            "positive_via_count": vias.get(&positive_net).copied().unwrap_or(0),
            "negative_via_count": vias.get(&negative_net).copied().unwrap_or(0),
            "via_count_difference": (vias.get(&positive_net).copied().unwrap_or(0) - vias.get(&negative_net).copied().unwrap_or(0)).abs(),
            "positive_layer_sequence": positive_layers,
            "negative_layer_sequence": negative_layers,
            "layer_sequence_match": positive_layers == negative_layers,
            "shared_layers": shared,
            "positive_bend_count": positive_bends,
            "negative_bend_count": negative_bends,
            "bend_count_difference": (positive_bends - negative_bends).abs(),
        },
    })
}
