//! `check_copper`: the one legality oracle every solver and every commit asks.
//!
//! Planned copper is checked against the board, the overlay copper the caller has accepted but
//! not applied, and the other planned items, under the session's rules, with KiCad's own
//! measures:
//!
//! - **clearance**: copper of two nets keeps the larger of their clearances, edge to edge,
//!   true shapes (rotated, rounded pads), on a shared layer; a courtyard region rule replaces
//!   it for the item pairs its scope covers (`rules`), never below `min_clearance_mm`.
//!   Same-net copper never conflicts.
//! - **hole_clearance**: copper keeps `min_hole_clearance_mm` from the hole of another net, or
//!   from any non-plated hole.
//! - **hole_to_hole**: a new hole keeps `min_hole_to_hole_mm` from every other hole, any net.
//! - **edge_clearance**: copper stays inside the outline, out of cut-outs, and
//!   `edge_clearance_mm` away from both.
//! - **keepout**: a track or via does not touch a rule area that forbids it.
//! - **high_speed_keepout**: a via of an unprotected, non-exempt net keeps the keep-out distance
//!   from copper of the protected nets (a routing policy, reported with its own kind).
//! - **thermal_spoke**: copper of other nets keeps its clearance (at least the zone's) from the
//!   spokes reserved for zone-connected pads (`thermal`).
//! - **via_in_pad**: a new via does not overlap any pad on its layers, own net included (the
//!   pad's rotation-aware box grown by the via radius, as the commit gate measures it).
//!
//! Solvers ask the same rules through `Session::blocked`, which stops at the first hit.

use crate::board::{Board, Forbid};
use crate::copper::{anchor, board_copper, Copper, GridIndex, Kind};
use crate::geom::{arc_polyline, mm_to_nm, nm_to_mm, point_in_polygon, BBox, Core, Nm, Pt, Shape};
use crate::rules::{RegionScope, RuleSet};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

/// Float noise allowance in a distance comparison, far below KiCad's 500 nm DRC epsilon:
/// the oracle is never more lenient than DRC.
const TOLERANCE_NM: f64 = 2.0;
const INDEX_CELL_NM: Nm = 2_000_000;
/// Cells of the board-outline side map.
const SIDE_CELL_NM: Nm = 1_000_000;
/// Findings beyond this are counted, not listed.
const FINDING_LIMIT: usize = 200;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Side {
    In,
    Out,
    /// The outline or a cut-out passes through the cell.
    Edge,
}

/// A loaded board: the model, its rules and its copper, indexed once.
pub struct Session {
    pub board: Board,
    pub rules: RuleSet,
    copper: Vec<Copper>,
    index: GridIndex,
    /// The largest distance any rule asks for; queries search this far.
    reach: Nm,
    /// Each clearance region's polygons as shapes.
    regions: Vec<Vec<Shape>>,
    outline_ring: Shape,
    cutouts: Vec<Shape>,
    /// Which side of the board edge each outline cell lies on (cells off the map are outside).
    sides: HashMap<(i64, i64), Side>,
    /// The reserved thermal spokes (also in `copper`), for reports.
    pub thermal_spokes: usize,
    /// Copper density per layer for the cost model, built on first use.
    density: std::cell::OnceCell<crate::cost::Density>,
}

impl Session {
    pub fn new(board: Board, rules: RuleSet) -> Session {
        let mut copper = board_copper(&board, rules.zones_block);
        let spokes = crate::thermal::reservation(&board, &rules);
        let thermal_spokes = spokes.len();
        copper.extend(spokes);
        let mut index = GridIndex::new(INDEX_CELL_NM);
        for (i, item) in copper.iter().enumerate() {
            index.insert(i as u32, item.bbox());
        }
        let reach = [
            rules.clearance,
            rules.net_clearances.values().copied().max().unwrap_or(0),
            rules.regions.iter().map(|r| r.clearance).max().unwrap_or(0),
            rules.hole_clearance,
            rules.hole_to_hole,
            rules.high_speed_keepout.as_ref().map_or(0, |k| k.distance),
            copper.iter().map(|c| c.floor).max().unwrap_or(0),
        ]
        .into_iter()
        .max()
        .unwrap_or(0);
        let regions = rules
            .regions
            .iter()
            .map(|r| {
                r.polygons
                    .iter()
                    .map(|p| Shape::polygon(p.clone()))
                    .collect()
            })
            .collect();
        let outline_ring = Shape {
            core: Core::Ring(board.outline.outer.clone()),
            radius: 0,
        };
        let cutouts = board
            .outline
            .cutouts
            .iter()
            .map(|c| Shape::polygon(c.clone()))
            .collect();
        let sides = side_map(&board);
        Session {
            board,
            rules,
            copper,
            index,
            reach,
            regions,
            outline_ring,
            cutouts,
            sides,
            thermal_spokes,
            density: std::cell::OnceCell::new(),
        }
    }

    /// The largest distance any rule asks for.
    pub fn reach(&self) -> Nm {
        self.reach
    }

    /// The board's own copper item (pads first, in board order).
    pub fn copper(&self) -> &[Copper] {
        &self.copper
    }

    pub fn density(&self) -> &crate::cost::Density {
        self.density
            .get_or_init(|| crate::cost::Density::build(&self.board, &self.copper))
    }

    /// Board copper whose box meets `b`.
    pub fn near(&self, b: &BBox) -> Vec<&Copper> {
        self.index
            .query(b)
            .into_iter()
            .map(|i| &self.copper[i as usize])
            .filter(|c| c.bbox().overlaps(b))
            .collect()
    }
}

/// Inside / outside / edge for every `SIDE_CELL_NM` cell over the outline's box.
fn side_map(board: &Board) -> HashMap<(i64, i64), Side> {
    let outer = &board.outline.outer;
    let mut sides = HashMap::new();
    if outer.len() < 3 {
        return sides;
    }
    let mut edges = GridIndex::new(SIDE_CELL_NM);
    let mut bounds = BBox::empty();
    for ring in std::iter::once(outer).chain(board.outline.cutouts.iter()) {
        for i in 0..ring.len() {
            let (a, b) = (ring[i], ring[(i + 1) % ring.len()]);
            let mut bb = BBox::empty();
            bb.add(a);
            bb.add(b);
            edges.insert(0, bb);
            bounds.add(a);
        }
    }
    let cell = |v: Nm| v.div_euclid(SIDE_CELL_NM);
    for cx in cell(bounds.x0)..=cell(bounds.x1) {
        for cy in cell(bounds.y0)..=cell(bounds.y1) {
            let b = BBox {
                x0: cx * SIDE_CELL_NM,
                y0: cy * SIDE_CELL_NM,
                x1: (cx + 1) * SIDE_CELL_NM - 1,
                y1: (cy + 1) * SIDE_CELL_NM - 1,
            };
            let side = if !edges.query(&b).is_empty() {
                Side::Edge
            } else {
                let c = Pt::new(b.x0 + SIDE_CELL_NM / 2, b.y0 + SIDE_CELL_NM / 2);
                let inside = point_in_polygon(c, outer)
                    && !board
                        .outline
                        .cutouts
                        .iter()
                        .any(|cut| point_in_polygon(c, cut));
                if inside {
                    Side::In
                } else {
                    Side::Out
                }
            };
            sides.insert((cx, cy), side);
        }
    }
    sides
}

fn point(v: &Value, what: &str) -> Result<Pt, String> {
    if let Some(a) = v.as_array() {
        if let (Some(x), Some(y)) = (
            a.first().and_then(Value::as_f64),
            a.get(1).and_then(Value::as_f64),
        ) {
            return Ok(Pt::from_mm(x, y));
        }
    } else if let (Some(x), Some(y)) = (
        v.get("x_mm").and_then(Value::as_f64),
        v.get("y_mm").and_then(Value::as_f64),
    ) {
        return Ok(Pt::from_mm(x, y));
    }
    Err(format!("{what} must be [x, y] or {{x_mm, y_mm}}"))
}

fn positive(args: &Value, key: &str, what: &str) -> Result<Nm, String> {
    args.get(key)
        .and_then(Value::as_f64)
        .filter(|v| *v > 0.0)
        .map(mm_to_nm)
        .ok_or_else(|| format!("{what}: {key} must be a positive number"))
}

impl Session {
    fn net_of(&self, args: &Value, what: &str) -> Result<i64, String> {
        match args.get("net") {
            Some(Value::Number(n)) => n
                .as_i64()
                .ok_or_else(|| format!("{what}: net must be an integer code")),
            Some(Value::String(name)) => self
                .board
                .nets
                .iter()
                .find(|(_, n)| n == name)
                .map(|(c, _)| *c)
                .ok_or_else(|| format!("{what}: unknown net {name:?}")),
            _ => Err(format!("{what}: net is required")),
        }
    }

    fn layer_bit(&self, args: &Value, what: &str) -> Result<usize, String> {
        let name = args
            .get("layer")
            .and_then(Value::as_str)
            .unwrap_or_default();
        self.board
            .layer_index(name)
            .ok_or_else(|| format!("{what}: {name:?} is not a copper layer of this board"))
    }

    /// Planned copper and removals from patch operations (`label` names the items).
    pub(crate) fn plan(
        &self,
        ops: &[Value],
        label: &str,
    ) -> Result<(Vec<(usize, Copper)>, HashSet<String>), String> {
        let mut copper = vec![];
        let mut removed = HashSet::new();
        for (i, op) in ops.iter().enumerate() {
            let kind = op.get("op").and_then(Value::as_str).unwrap_or_default();
            let what = format!("{label}[{i}] {kind}");
            let args = op.get("arguments").cloned().unwrap_or(Value::Null);
            let id = format!("{label}:{i}");
            match kind {
                "add_track" | "add_arc_track" => {
                    let net = self.net_of(&args, &what)?;
                    let layer = self.layer_bit(&args, &what)?;
                    let width = positive(&args, "width_mm", &what)?;
                    let start = point(args.get("start").unwrap_or(&Value::Null), &what)?;
                    let end = point(args.get("end").unwrap_or(&Value::Null), &what)?;
                    let points = if kind == "add_arc_track" {
                        let mid = point(args.get("mid").unwrap_or(&Value::Null), &what)?;
                        arc_polyline(start, mid, end, crate::board::ARC_TOLERANCE_NM)
                            .unwrap_or_else(|| vec![start, end])
                    } else {
                        vec![start, end]
                    };
                    for w in points.windows(2) {
                        copper.push((
                            i,
                            Copper {
                                kind: Kind::Track,
                                object_id: id.clone(),
                                net,
                                layers: 1 << layer,
                                shape: Shape::capsule(w[0], w[1], width / 2),
                                hole: None,
                                unplated: false,
                                floor: 0,
                            },
                        ));
                    }
                }
                "add_via" => {
                    let net = self.net_of(&args, &what)?;
                    let at = point(args.get("at").unwrap_or(&Value::Null), &what)?;
                    let (size, drill) = (
                        positive(&args, "size_mm", &what)?,
                        positive(&args, "drill_mm", &what)?,
                    );
                    let names = crate::board::string_list(args.get("layers"));
                    let layers = match names.as_slice() {
                        [] => self.board.all_layers(),
                        [a, b] => self
                            .board
                            .span(a, b)
                            .ok_or_else(|| format!("{what}: unknown via layers"))?,
                        _ => return Err(format!("{what}: layers must name the two end layers")),
                    };
                    copper.push((
                        i,
                        Copper {
                            kind: Kind::Via,
                            object_id: id.clone(),
                            net,
                            layers,
                            shape: Shape::circle(at, size / 2),
                            hole: Some(Shape::circle(at, drill / 2)),
                            unplated: false,
                            floor: 0,
                        },
                    ));
                }
                "remove_track" | "remove_via" | "remove_arc_track" => {
                    let target = op
                        .get("target")
                        .and_then(|t| t.get("object_id"))
                        .and_then(Value::as_str);
                    removed.insert(
                        target
                            .ok_or_else(|| format!("{what}: target.object_id is required"))?
                            .to_string(),
                    );
                }
                "fill_zones" => {}
                _ => return Err(format!("{what}: check_copper takes copper operations only")),
            }
        }
        Ok((copper, removed))
    }
}

/// Whether `shape` touches any polygon of a region.
fn touches(shape: &Shape, polygons: &[Shape]) -> bool {
    polygons.iter().any(|poly| shape.dist(poly) <= 0.0)
}

/// Whether a region's scope covers the pair `a`, `b`, in either order (as KiCad evaluates the
/// `.kicad_dru` condition).  Zone fill includes the thermal spokes reserved in it.
fn covers(scope: &RegionScope, a: &Copper, b: &Copper, polygons: &[Shape]) -> bool {
    let fill = |x: &Copper| matches!(x.kind, Kind::Zone | Kind::Thermal);
    match scope {
        RegionScope::Zone(net) => {
            let zone = |x: &Copper| fill(x) && Some(x.net) == *net;
            (zone(a) && touches(&b.shape, polygons)) || (zone(b) && touches(&a.shape, polygons))
        }
        RegionScope::Nets(nets) => {
            !fill(a)
                && !fill(b)
                && (nets.contains(&a.net) || nets.contains(&b.net))
                && touches(&a.shape, polygons)
                && touches(&b.shape, polygons)
        }
    }
}

/// What a solver's probe sees beyond the board: planned copper it has already accepted and
/// board objects it removes.
#[derive(Default, Clone)]
pub struct Scene {
    pub copper: Vec<Copper>,
    pub gone: HashSet<String>,
}

/// Findings of one check: every one (`check_copper`), or only whether there is any (`blocked`).
struct Collect {
    probe: bool,
    keep_first: bool,
    hit: bool,
    list: Vec<Finding>,
}

impl Collect {
    fn new(probe: bool) -> Collect {
        Collect {
            probe,
            keep_first: false,
            hit: false,
            list: vec![],
        }
    }

    /// A probe that keeps the first finding: why a candidate is illegal, at probe cost.
    fn first() -> Collect {
        Collect {
            probe: true,
            keep_first: true,
            hit: false,
            list: vec![],
        }
    }

    fn add(&mut self, finding: impl FnOnce() -> Finding) {
        if !self.probe || (self.keep_first && !self.hit) {
            self.list.push(finding());
        }
        self.hit = true;
    }

    fn done(&self) -> bool {
        self.probe && self.hit
    }
}

struct Finding {
    kind: &'static str,
    op: usize,
    layer: Option<usize>,
    at: Pt,
    required: Nm,
    actual: f64,
    against: Value,
}

impl Session {
    /// The clearance two copper items keep, with courtyard region rules applied.
    pub(crate) fn clearance(&self, a: &Copper, b: &Copper, shared: u64) -> Nm {
        let mut region: Option<Nm> = None;
        for (r, polygons) in self.rules.regions.iter().zip(&self.regions) {
            if r.layers & shared != 0 && covers(&r.scope, a, b, polygons) {
                region = Some(region.map_or(r.clearance, |c| c.max(r.clearance)));
            }
        }
        let rule = match region {
            Some(c) => c.max(self.rules.min_clearance),
            None => self.rules.pair_clearance(a.net, b.net),
        };
        rule.max(a.floor).max(b.floor)
    }

    fn describe(&self, item: &Copper) -> Value {
        json!({"kind": item.kind.name(), "object_id": item.object_id, "net": item.net,
               "net_name": self.board.net_name(item.net)})
    }

    /// Every rule `x` (planned item `op`) breaks against `y`.
    fn pair(&self, op: usize, x: &Copper, y: &Copper, out: &mut Collect) {
        let shared = x.layers & y.layers;
        let layer = (shared != 0).then(|| shared.trailing_zeros() as usize);
        if shared != 0 && x.net != y.net {
            let required = self.clearance(x, y, shared);
            let actual = x.shape.dist(&y.shape);
            if actual + TOLERANCE_NM < required as f64
                || (y.kind == Kind::CopperText && actual <= TOLERANCE_NM)
            {
                let kind = if y.kind == Kind::Thermal || x.kind == Kind::Thermal {
                    "thermal_spoke"
                } else {
                    "clearance"
                };
                out.add(|| Finding {
                    kind,
                    op,
                    layer,
                    at: anchor(&x.shape),
                    required,
                    actual,
                    against: self.describe(y),
                });
                if out.done() {
                    return;
                }
            }
        }
        if x.kind == Kind::Via && y.kind == Kind::Pad && shared != 0 {
            let Core::Point(c) = x.shape.core else {
                unreachable!("a via is a circle")
            };
            let b = y.shape.bbox().inflate(x.shape.radius);
            if b.x0 <= c.x && c.x <= b.x1 && b.y0 <= c.y && c.y <= b.y1 {
                out.add(|| Finding {
                    kind: "via_in_pad",
                    op,
                    layer,
                    at: c,
                    required: 0,
                    actual: 0.0,
                    against: self.describe(y),
                });
                if out.done() {
                    return;
                }
            }
        }
        let hc = self.rules.hole_clearance;
        if hc > 0 || x.unplated || y.unplated {
            // Copper of x against y's hole, and x's hole against y's copper.
            for (copper, hole_owner) in [(x, y), (y, x)] {
                let Some(hole) = &hole_owner.hole else {
                    continue;
                };
                // A via's hole spans its layers; a pad's barrel goes through the board.
                let barrel = if hole_owner.kind == Kind::Via {
                    hole_owner.layers
                } else {
                    self.board.all_layers()
                };
                let mask = copper.layers & barrel;
                if mask == 0 || (copper.net == hole_owner.net && !hole_owner.unplated) {
                    continue;
                }
                let actual = copper.shape.dist(hole);
                // An unset clearance does not make a physical NPTH traversable.  Distance is
                // clamped to zero for intersecting shapes, so conservatively reject contact too.
                if actual + TOLERANCE_NM < hc as f64
                    || (hole_owner.unplated && actual <= TOLERANCE_NM)
                {
                    out.add(|| Finding {
                        kind: "hole_clearance",
                        op,
                        layer: Some(mask.trailing_zeros() as usize),
                        at: anchor(hole),
                        required: hc,
                        actual,
                        against: self.describe(y),
                    });
                    if out.done() {
                        return;
                    }
                }
            }
        }
        if let (Some(hx), Some(hy)) = (&x.hole, &y.hole) {
            let h2h = self.rules.hole_to_hole;
            let actual = hx.dist(hy);
            if h2h > 0 && actual + TOLERANCE_NM < h2h as f64 {
                out.add(|| Finding {
                    kind: "hole_to_hole",
                    op,
                    layer: None,
                    at: anchor(hx),
                    required: h2h,
                    actual,
                    against: self.describe(y),
                });
            }
        }
    }

    /// Whether every outline cell within `edge_clearance` of `x` lies wholly inside the board.
    fn clear_of_edge(&self, x: &Copper) -> bool {
        let b = x.shape.bbox().inflate(self.rules.edge_clearance + 1);
        let cell = |v: Nm| v.div_euclid(SIDE_CELL_NM);
        (cell(b.x0)..=cell(b.x1)).all(|cx| {
            (cell(b.y0)..=cell(b.y1)).all(|cy| self.sides.get(&(cx, cy)) == Some(&Side::In))
        })
    }

    fn edge(&self, op: usize, x: &Copper, out: &mut Collect) {
        let outline = &self.board.outline;
        if outline.outer.len() < 3 || self.clear_of_edge(x) {
            return;
        }
        let required = self.rules.edge_clearance;
        let inside = point_in_polygon(anchor(&x.shape), &outline.outer);
        let boundary = x.shape.dist(&self.outline_ring);
        if !inside || boundary + TOLERANCE_NM < required as f64 {
            out.add(|| Finding {
                kind: "edge_clearance",
                op,
                layer: None,
                at: anchor(&x.shape),
                required,
                actual: if inside { boundary } else { 0.0 },
                against: json!({"kind": "board_edge", "object_id": "board:outline"}),
            });
            return;
        }
        for (i, cut) in self.cutouts.iter().enumerate() {
            let actual = x.shape.dist(cut);
            if actual + TOLERANCE_NM < required as f64 {
                out.add(|| Finding { kind: "edge_clearance", op, layer: None, at: anchor(&x.shape), required, actual,
                                     against: json!({"kind": "board_cutout", "object_id": format!("board:cutout:{i}")}) });
                if out.done() {
                    return;
                }
            }
        }
    }

    fn keepouts(&self, op: usize, x: &Copper, out: &mut Collect) {
        for k in &self.board.keepouts {
            let Forbid { tracks, vias, .. } = k.forbid;
            let forbidden = match x.kind {
                Kind::Track => tracks,
                Kind::Via => vias,
                _ => false,
            };
            if !forbidden || k.layers & x.layers == 0 || k.outline.len() < 3 {
                continue;
            }
            let actual = x.shape.dist(&Shape::polygon(k.outline.clone()));
            if actual <= 0.0 {
                out.add(|| Finding {
                    kind: "keepout",
                    op,
                    layer: Some((k.layers & x.layers).trailing_zeros() as usize),
                    at: anchor(&x.shape),
                    required: 0,
                    actual,
                    against: json!({"kind": "keepout", "object_id": k.id}),
                });
                if out.done() {
                    return;
                }
            }
        }
    }

    fn high_speed(&self, op: usize, x: &Copper, y: &Copper, out: &mut Collect) {
        let Some(k) = &self.rules.high_speed_keepout else {
            return;
        };
        if x.kind != Kind::Via
            || k.nets.contains(&x.net)
            || k.exempt.contains(&x.net)
            || !k.nets.contains(&y.net)
        {
            return;
        }
        let actual = x.shape.dist(&y.shape);
        if actual + TOLERANCE_NM < k.distance as f64 {
            out.add(|| Finding {
                kind: "high_speed_keepout",
                op,
                layer: None,
                at: anchor(&x.shape),
                required: k.distance,
                actual,
                against: self.describe(y),
            });
        }
    }

    /// Every rule planned item `x` (operation `op`) breaks against the board minus `gone` and
    /// against `overlay`.
    fn against_board(
        &self,
        op: usize,
        x: &Copper,
        overlay: &[Copper],
        gone: &HashSet<String>,
        out: &mut Collect,
    ) {
        let window = x.bbox().inflate(self.reach + 1);
        for id in self.index.query(&window) {
            let y = &self.copper[id as usize];
            if (!gone.is_empty() && gone.contains(&y.object_id)) || !y.bbox().overlaps(&window) {
                continue;
            }
            self.pair(op, x, y, out);
            self.high_speed(op, x, y, out);
            if out.done() {
                return;
            }
        }
        for y in overlay {
            if y.bbox().overlaps(&window) {
                self.pair(op, x, y, out);
                self.high_speed(op, x, y, out);
                if out.done() {
                    return;
                }
            }
        }
        self.edge(op, x, out);
        if !out.done() {
            self.keepouts(op, x, out);
        }
    }

    /// Whether planned item `x` breaks any rule against the board as `scene` changes it (the
    /// solvers' legality probe: the rules of `check_copper`, stopping at the first hit).
    pub fn blocked(&self, x: &Copper, scene: &Scene) -> bool {
        let mut out = Collect::new(true);
        self.against_board(0, x, &scene.copper, &scene.gone, &mut out);
        out.hit
    }

    /// Whether two planned items break a rule against each other (clearance, holes, the
    /// high-speed keepout).
    pub fn conflict(&self, x: &Copper, y: &Copper) -> bool {
        let mut out = Collect::new(true);
        self.pair(0, x, y, &mut out);
        if !out.hit {
            self.high_speed(0, x, y, &mut out);
            self.high_speed(0, y, x, &mut out);
        }
        out.hit
    }

    /// Whether copper of a net outside `nets` (board, minus `scene.gone`, or `scene.copper`)
    /// overlaps `shape` on `layers`: what keeps foreign copper from between a pair's lanes.
    pub fn intrudes(&self, shape: &Shape, layers: u64, nets: &[i64], scene: &Scene) -> bool {
        let window = shape.bbox();
        let board = self
            .index
            .query(&window)
            .into_iter()
            .map(|id| &self.copper[id as usize]);
        board.chain(scene.copper.iter()).any(|y| {
            y.layers & layers != 0
                && !nets.contains(&y.net)
                && !scene.gone.contains(&y.object_id)
                && y.bbox().overlaps(&window)
                && y.shape.dist(shape) <= 0.0
        })
    }

    /// The board objects `x` breaks a rule against, for failure evidence.
    pub fn blockers(&self, x: &Copper, scene: &Scene) -> Vec<Value> {
        let mut out = Collect::new(false);
        self.against_board(0, x, &scene.copper, &scene.gone, &mut out);
        out.list
            .into_iter()
            .map(|f| json!({"kind": f.kind, "against": f.against}))
            .collect()
    }

    /// The tightest copper clearance `x` keeps from another net's copper: `(distance - required,
    /// required)` of the worst item within reach, `None` when nothing is near.
    pub fn margin(&self, x: &Copper, scene: &Scene) -> Option<(f64, Nm)> {
        let window = x.bbox().inflate(self.reach + 1);
        let mut worst: Option<(f64, Nm)> = None;
        let board = self
            .index
            .query(&window)
            .into_iter()
            .map(|id| &self.copper[id as usize]);
        for y in board.chain(scene.copper.iter()) {
            if y.net == x.net || x.layers & y.layers == 0 || scene.gone.contains(&y.object_id) {
                continue;
            }
            let required = self.clearance(x, y, x.layers & y.layers);
            let m = x.shape.dist(&y.shape) - required as f64;
            if worst.is_none_or(|(w, _)| m < w) {
                worst = Some((m, required));
            }
        }
        worst
    }

    /// Judge each candidate (a list of copper operations) on its own against the board minus
    /// `removed` plus `extra`: `null` when legal, else the first rule it breaks.  The Python
    /// planners that place copper by their own geometry (plane fan-out, stitching) generate
    /// candidates and ask here, one request per pass, so every clearance is this crate's.
    pub fn judge_candidates(
        &self,
        candidates: &[Value],
        extra: &[Value],
        removed: &[String],
    ) -> Result<Value, String> {
        let (overlay, mut gone) = self.plan(extra, "extra")?;
        gone.extend(removed.iter().cloned());
        let overlay: Vec<Copper> = overlay.into_iter().map(|(_, c)| c).collect();
        let mut verdicts = Vec::with_capacity(candidates.len());
        for (i, candidate) in candidates.iter().enumerate() {
            let ops = candidate
                .as_array()
                .ok_or_else(|| format!("candidates[{i}] must be a list of operations"))?;
            let (planned, _) = self.plan(ops, "candidate")?;
            let mut out = Collect::first();
            for (op, x) in &planned {
                self.against_board(*op, x, &overlay, &gone, &mut out);
                if out.done() {
                    break;
                }
            }
            verdicts.push(match out.list.first() {
                None => Value::Null,
                Some(f) => json!({"kind": f.kind, "operation_index": f.op,
                                  "required_mm": nm_to_mm(f.required),
                                  "actual_mm": f.actual.round() / 1e6, "against": f.against}),
            });
        }
        Ok(json!({"success": true, "verdicts": verdicts}))
    }

    /// The clearance the rules require between two items, each given by net, copper layers and
    /// bounding box (`{"net", "layers", "box": [x0, y0, x1, y1]}` in mm): the larger of their
    /// nets' netclass clearances, or a courtyard rule that applies to the boxes.  For the Python
    /// models that need a number (escape-channel capacity, hug rings), never a rule of their own.
    pub fn required_clearances(&self, pairs: &[Value]) -> Result<Value, String> {
        let item = |v: &Value, what: &str| -> Result<Copper, String> {
            let net = v.get("net").and_then(Value::as_i64).ok_or(format!("{what}: net is required"))?;
            let names = crate::board::string_list(v.get("layers"));
            let layers = if names.is_empty() { self.board.all_layers() } else { self.board.mask_of(&names) };
            let b: Vec<Nm> = v
                .get("box")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_f64).map(mm_to_nm).collect())
                .unwrap_or_default();
            let [x0, y0, x1, y1] = b[..] else {
                return Err(format!("{what}: box must be [x0, y0, x1, y1]"));
            };
            Ok(Copper {
                kind: Kind::Track,
                object_id: what.to_string(),
                net,
                layers,
                shape: Shape::polygon(vec![Pt { x: x0, y: y0 }, Pt { x: x1, y: y0 },
                                           Pt { x: x1, y: y1 }, Pt { x: x0, y: y1 }]),
                hole: None,
                unplated: false,
                floor: 0,
            })
        };
        let mut required = Vec::with_capacity(pairs.len());
        for (i, pair) in pairs.iter().enumerate() {
            let a = item(pair.get("a").unwrap_or(&Value::Null), &format!("pairs[{i}].a"))?;
            let b = item(pair.get("b").unwrap_or(&Value::Null), &format!("pairs[{i}].b"))?;
            let shared = if a.layers & b.layers != 0 { a.layers & b.layers } else { a.layers | b.layers };
            required.push(nm_to_mm(self.clearance(&a, &b, shared)));
        }
        Ok(json!({"success": true, "required_mm": required}))
    }

    /// Check `ops` against the board minus `removed` plus `extra` (accepted overlay copper).
    pub fn check_copper(
        &self,
        ops: &[Value],
        extra: &[Value],
        removed: &[String],
    ) -> Result<Value, String> {
        let (planned, mut gone) = self.plan(ops, "operation")?;
        let (overlay, overlay_gone) = self.plan(extra, "extra")?;
        gone.extend(overlay_gone);
        gone.extend(removed.iter().cloned());
        let mut out = Collect::new(false);
        let overlay: Vec<Copper> = overlay.into_iter().map(|(_, c)| c).collect();
        for (n, (op, x)) in planned.iter().enumerate() {
            let window = x.bbox().inflate(self.reach + 1);
            self.against_board(*op, x, &overlay, &gone, &mut out);
            // Each pair of planned items once, reported on the later operation.
            for (other_op, y) in &planned[..n] {
                if other_op != op && y.bbox().overlaps(&window) {
                    self.pair(*op, x, y, &mut out);
                }
            }
            for (other_op, y) in &planned {
                if other_op != op && y.bbox().overlaps(&window) {
                    self.high_speed(*op, x, y, &mut out);
                }
            }
        }
        let mut findings = out.list;
        findings.sort_by_key(|f| f.op);
        let total = findings.len();
        let listed: Vec<Value> = findings
            .iter()
            .take(FINDING_LIMIT)
            .map(|f| {
                json!({"kind": f.kind, "operation_index": f.op,
                       "layer": f.layer.map(|l| self.board.layers[l].name.clone()),
                       "at": [nm_to_mm(f.at.x), nm_to_mm(f.at.y)],
                       "required_mm": nm_to_mm(f.required),
                       "actual_mm": f.actual.round() / 1e6,
                       "against": f.against})
            })
            .collect();
        Ok(json!({
            "success": true, "stage": "board_check", "clear": total == 0,
            "finding_count": total, "findings": listed,
            "edge_checked": self.board.outline.outer.len() >= 3,
            "thermal_spokes_reserved": self.thermal_spokes,
        }))
    }
}
