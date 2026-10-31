//! Thermal-spoke reservation for zone-connected pads.
//!
//! A pad joined to a same-net zone by thermal relief connects through spokes: copper bridges
//! `thermal_bridge_width` wide that cross the relief gap along the pad's axes (45 degrees off
//! them for a round pad) and land in the fill.  KiCad drops a spoke whose landing is knocked
//! out by foreign copper or left thinner than `min_thickness`, and DRC reports
//! `starved_thermal` when fewer than `min_resolved_spokes` survive.  A track can be
//! clearance-legal and still take the room a spoke needs, so for every thermally connected pad
//! the spokes that are *viable* on the board as loaded (body and landing clear of foreign
//! copper, the landing's fill reaching the rest of the pour or other same-net copper) are
//! ranked, and the best `min(viable, min_spokes)` become copper every other net keeps its
//! clearance from (never less than the zone's own clearance): a capsule from the pad edge
//! across the gap and one `min_thickness` into the fill.  Spare spokes stay free.
//!
//! The model is the old router's (deleted in R8; `routing-review/src/thermal.rs` keeps it for
//! `explain_obstacle`, sc035hgs 2026-10-08) on
//! true pad shapes.

use crate::board::{Board, Pad, Zone};
use crate::copper::{Copper, GridIndex, Kind};
use crate::geom::{point_in_polygon, BBox, Core, Nm, Pt, Shape};
use crate::rules::RuleSet;
use std::collections::{BinaryHeap, HashSet};

/// KiCad's defaults when a zone states no thermal gap / spoke width / minimum thickness.
const DEFAULT_THERMAL_NM: Nm = 500_000;
const DEFAULT_MIN_THICKNESS_NM: Nm = 250_000;
/// A landing whose fill reaches this far joins the pour.
const FLOOD_RADIUS_NM: f64 = 1_500_000.0;
/// KiCad's spoke test point sits this far past the relief gap (`zone_filler`).
const SPOKE_TEST_EPSILON_NM: f64 = 40_000.0;
const CELL_NM: Nm = 500_000;
const EPS: f64 = 1.0;

struct Item {
    net: i64,
    shape: Shape,
    /// The pad's index, to tell a spoke's own pad and other same-net pads apart.
    pad: Option<usize>,
}

/// Copper of one layer, indexed for neighbourhood queries.
struct LayerCopper {
    items: Vec<Item>,
    keepouts: Vec<Vec<Pt>>,
    index: GridIndex,
}

impl LayerCopper {
    fn new(board: &Board, layer: usize) -> LayerCopper {
        let bit = 1u64 << layer;
        let mut items = vec![];
        for (i, pad) in board.pads.iter().enumerate() {
            if pad.layers & bit != 0 {
                items.push(Item {
                    net: pad.net,
                    shape: pad.shape.clone(),
                    pad: Some(i),
                });
            }
            if let Some(hole) = &pad.hole {
                if pad.net <= 0 {
                    items.push(Item {
                        net: -1,
                        shape: hole.shape.clone(),
                        pad: None,
                    });
                }
            }
        }
        for t in board.tracks.iter().filter(|t| t.layer == layer) {
            for w in t.points.windows(2) {
                items.push(Item {
                    net: t.net,
                    shape: Shape::capsule(w[0], w[1], t.width / 2),
                    pad: None,
                });
            }
        }
        for v in board.vias.iter().filter(|v| v.layers & bit != 0) {
            items.push(Item {
                net: v.net,
                shape: Shape::circle(v.at, v.size / 2),
                pad: None,
            });
        }
        let keepouts = board
            .keepouts
            .iter()
            .filter(|k| k.forbid.copperpour && k.layers & bit != 0 && k.outline.len() >= 3)
            .map(|k| k.outline.clone())
            .collect();
        let mut index = GridIndex::new(CELL_NM);
        for (i, item) in items.iter().enumerate() {
            index.insert(i as u32, item.shape.bbox());
        }
        LayerCopper {
            items,
            keepouts,
            index,
        }
    }

    fn near(&self, b: BBox) -> impl Iterator<Item = &Item> {
        self.index
            .query(&b)
            .into_iter()
            .map(move |i| &self.items[i as usize])
    }
}

/// One zone on one layer with its fill settings.
struct ZoneLayer<'a> {
    zone: &'a Zone,
    /// The zone outline's boundary.
    ring: Shape,
    rings: &'a [Shape],
    edge_clearance: f64,
    clear: f64,
    gap: f64,
    bridge: f64,
    min_thickness: f64,
}

/// The connection a zone makes to one of its pads, KiCad order: pad, then footprint (both
/// folded into the pad's `zone_connect`), then the zone.
fn pad_connection<'a>(pad: &'a Pad, zone: &'a Zone) -> &'a str {
    let mode = pad
        .zone_connect
        .as_deref()
        .or(zone.pad_connection.as_deref())
        .unwrap_or("thermal");
    match mode {
        "thru_hole_only" if pad.thru_hole => "thermal",
        "thru_hole_only" => "solid",
        other => other,
    }
}

fn at(p: Pt) -> Shape {
    Shape::circle(p, 0)
}

fn offset(c: Pt, d: (f64, f64), t: f64) -> Pt {
    Pt::new(c.x + (d.0 * t).round() as Nm, c.y + (d.1 * t).round() as Nm)
}

struct Spoke {
    edge: Pt,
    reserved_end: Pt,
    radius: Nm,
    escaped: bool,
    room: f64,
    viable: bool,
}

/// Where fill of `min_thickness` can stand: inside the zone, off the board edge, out of
/// copper-pour keep-outs, clear of foreign copper and of this pad's relief gap.
struct Probe<'a> {
    pad_index: usize,
    own: &'a Shape,
    gap: f64,
    z: &'a ZoneLayer<'a>,
    copper: &'a LayerCopper,
}

impl Probe<'_> {
    /// `(fillable, touches other same-net copper, clearance room to foreign copper)` for a fill
    /// disk of radius `min_thickness/2` at `p`.
    fn at(&self, p: Pt, step: f64) -> (bool, bool, f64) {
        let half = self.z.min_thickness / 2.0;
        let probe = at(p);
        if !point_in_polygon(p, &self.z.zone.outline)
            || self.z.ring.dist(&probe) < half - EPS
            || self
                .z
                .rings
                .iter()
                .any(|ring| ring.dist(&probe) < self.z.edge_clearance + half - EPS)
            || self.copper.keepouts.iter().any(|k| point_in_polygon(p, k))
            || self.own.dist(&probe) < self.gap + half - EPS
        {
            return (false, false, 0.0);
        }
        let need = self.z.clear + half;
        let reach = (need + self.gap + step).ceil() as Nm;
        let mut room = f64::INFINITY;
        let mut joins = false;
        let window = BBox {
            x0: p.x,
            y0: p.y,
            x1: p.x,
            y1: p.y,
        }
        .inflate(reach);
        for item in self.copper.near(window) {
            let distance = item.shape.dist(&probe);
            if item.net == self.z.zone.net && item.net > 0 {
                // Other copper of the zone's net: a pad joins through its own relief gap, a
                // track or via directly.
                if item.pad != Some(self.pad_index) {
                    let r = half + step + if item.pad.is_some() { self.gap } else { 0.0 };
                    joins |= distance <= r;
                }
                continue;
            }
            room = room.min(distance - self.z.clear);
            if distance < need - EPS {
                return (false, false, room);
            }
        }
        (true, joins, room)
    }
}

/// The centre of a fill disk (radius `min_thickness/2`) holding the spoke test point, searched
/// on a small grid around it; `None` when no disk fits, i.e. KiCad would drop the spoke.
fn landing_disk(test: Pt, probe: &Probe) -> Option<Pt> {
    let r = probe.z.min_thickness / 2.0;
    let mut candidates = vec![];
    for i in -4i32..=4 {
        for j in -4i32..=4 {
            let (dx, dy) = (i as f64 * r / 4.0, j as f64 * r / 4.0);
            if dx.hypot(dy) <= r - 100.0 {
                candidates.push((
                    dx.hypot(dy),
                    Pt::new(test.x + dx.round() as Nm, test.y + dy.round() as Nm),
                ));
            }
        }
    }
    candidates.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    candidates
        .into_iter()
        .map(|(_, p)| p)
        .find(|p| probe.at(*p, 0.0).0)
}

/// Can the fill at a landing reach the rest of the pour?  A best-first flood (furthest point
/// first) over fill-disk centres succeeds when it leaves a `FLOOD_RADIUS_NM` disk or touches
/// other copper of the zone's net.  `(joined, escaped, room)`.
fn flood_joins_pour(start: Pt, probe: &Probe) -> (bool, bool, f64) {
    let step = (probe.z.min_thickness / 4.0).clamp(25_000.0, 50_000.0);
    let n = (FLOOD_RADIUS_NM / step).ceil() as i64;
    let (fillable, joins, room) = probe.at(start, step);
    if !fillable {
        return (false, false, room.max(0.0));
    }
    if joins {
        return (true, false, room);
    }
    let mut seen: HashSet<(i64, i64)> = HashSet::from([(0, 0)]);
    let mut heap: BinaryHeap<(i64, i64, i64)> = BinaryHeap::from([(0, 0, 0)]);
    while let Some((_, i, j)) = heap.pop() {
        for (di, dj) in [
            (1, 0),
            (-1, 0),
            (0, 1),
            (0, -1),
            (1, 1),
            (1, -1),
            (-1, 1),
            (-1, -1),
        ] {
            let (a, b) = (i + di, j + dj);
            if a * a + b * b > n * n || !seen.insert((a, b)) {
                continue;
            }
            let p = Pt::new(
                start.x + (a as f64 * step) as Nm,
                start.y + (b as f64 * step) as Nm,
            );
            let (fillable, joins, _) = probe.at(p, step);
            if !fillable {
                continue;
            }
            if joins {
                return (true, false, room);
            }
            if ((a * a + b * b) as f64).sqrt() * step >= FLOOD_RADIUS_NM - step {
                return (true, true, room);
            }
            heap.push((a * a + b * b, a, b));
        }
    }
    (false, false, room)
}

/// The four spoke candidates of one pad in one zone layer.
fn pad_spokes(pad_index: usize, pad: &Pad, z: &ZoneLayer, copper: &LayerCopper) -> Vec<Spoke> {
    let gap = pad.thermal_gap.map_or(z.gap, |g| g as f64);
    let bridge = pad.thermal_bridge.map_or(z.bridge, |b| b as f64);
    let round = pad.shape_name == "circle";
    let spoke_angle = pad
        .thermal_angle_deg
        .unwrap_or(if round { 45.0 } else { 90.0 });
    let theta = pad.angle_deg.to_radians();
    let (u, v) = ((theta.cos(), -theta.sin()), (theta.sin(), theta.cos()));
    let (sx, sy) = (pad.size.0 as f64, pad.size.1 as f64);
    let mt = z.min_thickness;
    let radius = (bridge.max(mt) / 2.0).round() as Nm;
    let mut out = vec![];
    for k in 0..4 {
        let deg = pad.angle_deg + spoke_angle + 90.0 * k as f64;
        let d = (deg.to_radians().cos(), -deg.to_radians().sin());
        // How far the pad copper reaches along d (the spoke starts there).
        let reach = if round {
            sx.max(sy) / 2.0
        } else {
            (d.0 * u.0 + d.1 * u.1).abs() * sx / 2.0 + (d.0 * v.0 + d.1 * v.1).abs() * sy / 2.0
        };
        let edge = offset(pad.center, d, reach);
        let test = offset(pad.center, d, reach + gap + SPOKE_TEST_EPSILON_NM);
        let reserved_end = offset(pad.center, d, reach + gap + mt);
        // KiCad subtracts foreign clearance holes from the spoke, then drops whatever is thinner
        // than `min_thickness`: the body survives while a `min_thickness` strip of it stays clear.
        let body_need = z.clear + (mt - bridge.max(mt) / 2.0).max(0.0);
        let body = Shape::capsule(edge, test, 0);
        let window = body.bbox().inflate(body_need.ceil() as Nm);
        let body_clear = copper.near(window).all(|item| {
            (item.net == z.zone.net && item.net > 0) || item.shape.dist(&body) >= body_need - EPS
        });
        let probe = Probe {
            pad_index,
            own: &pad.shape,
            gap,
            z,
            copper,
        };
        let mut spoke = Spoke {
            edge,
            reserved_end,
            radius,
            escaped: false,
            room: 0.0,
            viable: false,
        };
        if body_clear {
            if let Some(start) = landing_disk(test, &probe) {
                let (joined, escaped, room) = flood_joins_pour(start, &probe);
                spoke.viable = joined;
                spoke.escaped = escaped;
                spoke.room = room;
            }
        }
        out.push(spoke);
    }
    out
}

/// The reserved spokes of `board` under `rules`, as copper of the pad's net.
pub fn reservation(board: &Board, rules: &RuleSet) -> Vec<Copper> {
    let min_spokes = rules.thermal_min_spokes.max(0) as usize;
    if min_spokes == 0 {
        return vec![];
    }
    let mut rings: Vec<Shape> = vec![];
    if board.outline.outer.len() >= 3 {
        rings.push(Shape {
            core: Core::Ring(board.outline.outer.clone()),
            radius: 0,
        });
    }
    for cut in &board.outline.cutouts {
        rings.push(Shape {
            core: Core::Ring(cut.clone()),
            radius: 0,
        });
    }
    let mut layers: Vec<Option<LayerCopper>> = (0..board.layers.len()).map(|_| None).collect();
    let mut seen: HashSet<(usize, usize)> = HashSet::new();
    let mut out = vec![];
    for zone in board
        .zones
        .iter()
        .filter(|z| z.net > 0 && z.outline.len() >= 3)
    {
        for layer in (0..board.layers.len()).filter(|l| zone.layers & (1 << l) != 0) {
            let z = ZoneLayer {
                zone,
                ring: Shape {
                    core: Core::Ring(zone.outline.clone()),
                    radius: 0,
                },
                rings: &rings,
                edge_clearance: rules.edge_clearance as f64,
                clear: zone.clearance.max(rules.clearance) as f64,
                gap: zone.thermal_gap.unwrap_or(DEFAULT_THERMAL_NM) as f64,
                bridge: zone.thermal_bridge.unwrap_or(DEFAULT_THERMAL_NM) as f64,
                min_thickness: zone.min_thickness.unwrap_or(DEFAULT_MIN_THICKNESS_NM) as f64,
            };
            for (pi, pad) in board.pads.iter().enumerate() {
                if pad.net != zone.net
                    || pad.layers & (1 << layer) == 0
                    || !point_in_polygon(pad.center, &zone.outline)
                    || pad_connection(pad, zone) != "thermal"
                    || seen.contains(&(pi, layer))
                {
                    continue;
                }
                // A same-net zone on this layer that connects the pad solidly wins.
                let solid = board.zones.iter().any(|other| {
                    other.net == zone.net
                        && other.layers & (1 << layer) != 0
                        && pad_connection(pad, other) == "solid"
                        && point_in_polygon(pad.center, &other.outline)
                });
                if solid {
                    continue;
                }
                seen.insert((pi, layer));
                let copper = layers[layer].get_or_insert_with(|| LayerCopper::new(board, layer));
                let spokes = pad_spokes(pi, pad, &z, copper);
                // Landing in the open pour first, then the roomier landing.
                let mut viable: Vec<&Spoke> = spokes.iter().filter(|s| s.viable).collect();
                viable.sort_by(|a, b| b.escaped.cmp(&a.escaped).then(b.room.total_cmp(&a.room)));
                for s in viable.into_iter().take(min_spokes) {
                    out.push(Copper {
                        kind: Kind::Thermal,
                        object_id: format!(
                            "thermal_spoke:{}.{}@{}",
                            pad.reference, pad.number, board.layers[layer].name
                        ),
                        net: pad.net,
                        layers: 1 << layer,
                        shape: Shape::capsule(s.edge, s.reserved_end, s.radius),
                        hole: None,
                        unplated: false,
                        floor: zone.clearance,
                    });
                }
            }
        }
    }
    out
}
