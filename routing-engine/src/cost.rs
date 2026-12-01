//! Cost model v2: what a piece of track or a via costs, in nanometres of track.
//!
//! Every net has a routing role (`cost.roles`, resolved by Python: user setting, board evidence,
//! netclass name, else `signal_default`); each role has its own prices
//! (defaults in `RoleCost::draft`):
//!
//! - **vias by count**: the k-th via of one connection costs `via_step[k]`; from `via_cap` on a
//!   via is not allowed; `design_issue_at` or more vias is reported as a placement/stack-up
//!   issue (`routing.via_count_design_issue`).
//! - **corners**: 45 degrees and right angles priced (acute corners never searched).
//! - **viscosity**: a step costs `length * (1 + viscosity * density)`, density = the share of the
//!   1 mm window around it that board copper covers on that layer: crowded is slow, not walled.
//! - **layer direction**: signal layers alternate a preferred axis in stack order (F.Cu
//!   horizontal, the next signal layer vertical, ...; planes skipped); a step pays
//!   `layer_direction * (1 - |alignment|)` per unit length.
//! - **cross-layer parallel**: track running over another net's parallel track on a physically
//!   adjacent signal layer (no plane between) pays per unit of overlap.
//! - **interference**: an aggressor x victim table of roles (power and switching nets against
//!   high-speed, clock and analog ones): a preferred spacing beyond the DRC clearance (priced
//!   linearly inside it), same-layer parallel run and adjacent-layer overlap, each per unit
//!   length.  None of it changes a DRC rule.
//! - **congestion sensitivity** (negotiation only): how much a net minds a contested cell
//!   (`negotiate`); high-speed, clock and power nets mind less and keep their passages.
//! - **guides** (`cost.guides`, `routing_guides.v1`): soft corridors per net.  A step outside
//!   every corridor of its net (and outside the pad exemption around the net's pads) costs
//!   `outside_factor` (>= 1) times its price; inside it keeps its price.  It only adds cost, so
//!   the A* heuristic stays a lower bound.  A long segment pays for exactly the length it runs
//!   outside, the same total stepwise A* would sum.
//! - **plane damage** (`cost.planes`, `routing_plane_damage.v1`): track on a layer that will be
//!   poured with the plane net pays `track_factor` per unit length; a via whose antipad leaves
//!   less than `min_web_mm` of copper to another non-plane via's antipad pays `via_penalty_mm`.
//!   The antipad web geometry is this module's own copy; the reference-plane checks keep theirs.
//! - **reference planes** (`cost.references`, `routing_reference_planes.v1`): per signal layer,
//!   the filled copper that references it, as Python's `pcb_reference_plane.ReferenceCopper`
//!   reads it (the adjacent layers' fills, thinner dielectric first; the first region holding a
//!   point names its reference net).  For each listed net and its preferred reference net, track
//!   off that reference pays `track_factor` per unit length, and a via whose two layers see
//!   different reference nets pays `via_change_mm`.  The engine only rasterizes the regions; it
//!   never decides which layer references which.
//! - **connector bodies** (`cost.connector_bodies`, `routing_connector_bodies.v1`): the bodies
//!   of the board's connectors (Python's `pcb_connector_underbody`, whose `should` findings the
//!   term mirrors: routing under a connector is allowed, user rule 2026-10-31).  Track under a
//!   body pays `track_factor` per unit length inside it: a differential pair's lanes (the pair
//!   body, its fan-outs and its tuning) on every layer, unless the pair ends on that connector
//!   (`for_pair`); another net only on the connector's own copper side; the connector's own nets
//!   there only beyond the pad field of a surface-mount connector (`pad_field_mm`), never under a
//!   through-hole housing.  It only adds cost, so the A* heuristic stays a lower bound.
//!
//! Unknown keys under `cost` are refused: a caller relying on a term this engine does not
//! implement must hear so, not get a silently different route.

use crate::board::{Board, LayerKind, LayerMask};
use crate::copper::{Copper, Kind};
use crate::geom::{mm_to_nm, point_in_polygon, BBox, Core, Nm, Pt, Shape};
use serde_json::Value;
use std::collections::HashMap;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Role {
    HighSpeedPair,
    /// A single-ended fast signal: a clock's prices and neighbours, not a pair's via cap.
    HighSpeed,
    Clock,
    PowerTrunk,
    Switching,
    AnalogSensitive,
    SignalDefault,
    LowSpeed,
}

impl Role {
    pub fn parse(name: &str) -> Result<Role, String> {
        Ok(match name {
            "high_speed_pair" => Role::HighSpeedPair,
            "high_speed" => Role::HighSpeed,
            "clock" => Role::Clock,
            "power_trunk" => Role::PowerTrunk,
            "switching" => Role::Switching,
            "analog_sensitive" => Role::AnalogSensitive,
            "signal_default" => Role::SignalDefault,
            "low_speed" => Role::LowSpeed,
            other => return Err(format!("cost: unknown routing role {other:?}")),
        })
    }

    /// The routing tier: 0 routes and stays first (high-speed, clock, analog-sensitive), then 1
    /// (power trunk, switching), 2 (ordinary signal), 3 (low-speed).  The negotiation orders its
    /// units and its legalization by it; Python's `ROLE_TIERS` is the same table.
    pub fn tier(self) -> u8 {
        match self {
            Role::HighSpeedPair | Role::HighSpeed | Role::Clock | Role::AnalogSensitive => 0,
            Role::PowerTrunk | Role::Switching => 1,
            Role::SignalDefault => 2,
            Role::LowSpeed => 3,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Role::HighSpeedPair => "high_speed_pair",
            Role::HighSpeed => "high_speed",
            Role::Clock => "clock",
            Role::PowerTrunk => "power_trunk",
            Role::Switching => "switching",
            Role::AnalogSensitive => "analog_sensitive",
            Role::SignalDefault => "signal_default",
            Role::LowSpeed => "low_speed",
        }
    }
}

#[derive(Clone, Debug)]
pub struct RoleCost {
    /// Price of the 1st, 2nd, ... via (the last repeats).
    pub via_step: Vec<Nm>,
    pub via_cap: usize,
    pub design_issue_at: usize,
    pub bend_45: Nm,
    pub bend_90: Nm,
    pub viscosity: f64,
    /// Per unit length of a step that runs across the layer's preferred axis.
    pub layer_direction: f64,
    /// Per unit length of overlap with another net's track on an adjacent signal layer.
    pub cross_layer_parallel: f64,
    /// Congestion sensitivity `s` in negotiation: how much the net minds sharing a cell; a
    /// net that minds less outbids the others for a contested passage (`negotiate`).
    pub congestion: f64,
}

impl RoleCost {
    fn draft(role: Role) -> RoleCost {
        // The draft defaults per role, with the settled viscosity and layer direction.
        let mm = |v: f64| mm_to_nm(v);
        let (via_step, via_cap) = match role {
            Role::HighSpeedPair => (vec![mm(4.0), mm(15.0)], 2),
            Role::PowerTrunk => (vec![mm(1.0)], 8),
            _ => (vec![mm(2.0), mm(2.0), mm(8.0), mm(40.0)], 6),
        };
        // Congestion sensitivity per role; switching and analog nets take their power and clock
        // neighbours' values.
        let congestion = match role {
            Role::HighSpeedPair => 0.5,
            Role::HighSpeed | Role::Clock | Role::AnalogSensitive => 0.6,
            Role::PowerTrunk | Role::Switching => 0.7,
            Role::SignalDefault => 1.0,
            Role::LowSpeed => 1.3,
        };
        // Viscosity and layer direction at a quarter and a fifth of the draft (2.0, 0.5): the
        // single-net sweep of R4 (variant v3).  Re-evaluated on the negotiated batches in R5
        // (2026-10-13): off, the batches were 15 mm shorter and twice as fast for one more via,
        // but cam-adapter CAM_RST traded a third via for 6.8 mm of track; kept (user decision).
        RoleCost {
            via_step,
            via_cap,
            design_issue_at: 4,
            bend_45: mm(0.3),
            bend_90: mm(5.0),
            viscosity: 0.5,
            layer_direction: 0.1,
            cross_layer_parallel: 0.5,
            congestion,
        }
    }

    pub fn via(&self, k: usize) -> Option<Nm> {
        (k < self.via_cap).then(|| self.via_step[k.min(self.via_step.len() - 1)])
    }
}

/// What an aggressor role does to a victim role.
#[derive(Clone, Copy, Debug, Default)]
pub struct Interference {
    /// Preferred spacing as a multiple of the DRC clearance (0: none).
    pub spacing: f64,
    /// Per unit length of same-layer parallel run within the window.
    pub parallel: f64,
    /// Per unit length of overlap on an adjacent signal layer.
    pub cross_layer: f64,
}

fn draft_table() -> HashMap<(Role, Role), Interference> {
    use Role::*;
    let mut t = HashMap::new();
    let mut put = |a: Role, victims: &[Role], i: Interference| {
        for &v in victims {
            t.insert((a, v), i);
        }
    };
    let i = |spacing, parallel, cross_layer| Interference {
        spacing,
        parallel,
        cross_layer,
    };
    put(PowerTrunk, &[HighSpeedPair, HighSpeed, Clock], i(3.0, 2.0, 2.0));
    put(PowerTrunk, &[AnalogSensitive], i(4.0, 3.0, 3.0));
    put(PowerTrunk, &[SignalDefault], i(0.0, 0.5, 0.0));
    put(Switching, &[HighSpeedPair, HighSpeed, Clock], i(4.0, 3.0, 3.0));
    put(Switching, &[AnalogSensitive], i(5.0, 4.0, 4.0));
    put(Switching, &[SignalDefault], i(0.0, 1.0, 0.0));
    put(Clock, &[HighSpeedPair, HighSpeed], i(0.0, 1.0, 0.0));
    put(Clock, &[AnalogSensitive], i(0.0, 2.0, 0.0));
    put(Clock, &[SignalDefault], i(0.0, 0.5, 0.0));
    t
}

/// Window the parallel-run and density terms look at.
const WINDOW: Nm = 1_000_000;
const DENSITY_CELL: Nm = 250_000;

/// The `cost` keys this engine implements.
pub const COST_KEYS: [&str; 7] =
    ["roles", "overrides", "layer_directions", "guides", "planes", "references", "connector_bodies"];

/// One corridor polyline as capsules, on the layers it applies to.
#[derive(Clone)]
struct Corridor {
    layers: LayerMask,
    capsules: Vec<(Pt, Pt, Nm)>,
}

/// `cost.guides`: per net, the union of its corridors plus the pad exemption circles.
#[derive(Clone, Default)]
pub struct Guides {
    outside_factor: f64,
    ordered: HashMap<i64, Vec<crate::finalize::Run>>,
    by_net: HashMap<i64, Vec<Corridor>>,
    exempt: HashMap<i64, Vec<(Pt, Pt, Nm)>>,
}

/// `cost.planes`: the plane-damage prices.
#[derive(Clone)]
pub struct Planes {
    pour_net: i64,
    pour_layers: LayerMask,
    track_factor: f64,
    antipad_clearance: Nm,
    min_web: Nm,
    via_penalty: Nm,
}

/// `cost.references`: per layer, the reference net of each raster cell (0: none), and what the
/// listed nets pay off their preferred reference.
#[derive(Clone)]
pub struct References {
    origin: Pt,
    cols: i64,
    rows: i64,
    /// Per copper layer, `None` when the request gives it no regions (no reference known).
    cells: Vec<Option<Vec<i64>>>,
    preferred: HashMap<i64, i64>,
    track_factor: f64,
    via_change: Nm,
    ring: Nm,
}

/// Raster pitch of `cost.references`.
const REFERENCE_CELL: Nm = 250_000;

/// One connector's body (`cost.connector_bodies`).
#[derive(Clone)]
struct ConnectorBody {
    footprint_id: String,
    /// The connector's own copper side.
    layer: usize,
    polygons: Vec<Vec<Pt>>,
    bbox: BBox,
    own_nets: std::collections::HashSet<i64>,
    /// A surface-mount connector's pad field, where its own nets leave their pads.
    pad_field: Option<BBox>,
}

/// `cost.connector_bodies`: the bodies and the price per unit length of track under one.
#[derive(Clone)]
pub struct ConnectorBodies {
    bodies: Vec<ConnectorBody>,
    track_factor: f64,
}

#[derive(Clone)]
pub struct CostModel {
    roles: HashMap<i64, Role>,
    guides: Guides,
    planes: Option<Planes>,
    references: Option<std::sync::Arc<References>>,
    connector_bodies: Option<std::sync::Arc<ConnectorBodies>>,
    /// The lanes of a pair (`for_pair`), each with the footprints its pair ends on.
    pair_ends: HashMap<i64, Vec<String>>,
    /// Nets the reference term leaves unpriced here: a signal path's branch connections
    /// (`without_reference`).
    unreferenced: std::collections::HashSet<i64>,
    by_role: HashMap<Role, RoleCost>,
    table: HashMap<(Role, Role), Interference>,
    /// Per layer: the preferred axis (true: horizontal), `None` for a plane.
    axis: Vec<Option<bool>>,
    /// Per layer: the physically adjacent signal layers.
    adjacent: Vec<Vec<usize>>,
}

fn num(v: &Value, key: &str) -> Result<Option<f64>, String> {
    match v.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(x) => x
            .as_f64()
            .filter(|f| f.is_finite() && *f >= 0.0)
            .map(Some)
            .ok_or_else(|| format!("cost.overrides: {key} must be a non-negative number")),
    }
}

impl CostModel {
    /// The reference planes that price `net`, if any.
    fn reference_of(&self, net: i64) -> Option<&References> {
        self.references.as_deref().filter(|_| !self.unreferenced.contains(&net))
    }

    /// This model with `net` unpriced by the reference term: a signal path's branch (a pull-up
    /// or test-point stub) is judged by its length and vias, not by the reference of the
    /// driver-to-receiver path the term protects.
    pub fn without_reference(&self, net: i64) -> CostModel {
        let mut out = self.clone();
        out.unreferenced.insert(net);
        out
    }

    /// This model for the lanes of a pair ending on `footprints`: they pay for every connector
    /// body but those, on every layer (`cost.connector_bodies`).
    pub fn for_pair(&self, nets: [i64; 2], footprints: &[String]) -> CostModel {
        let mut out = self.clone();
        for net in nets {
            out.pair_ends.insert(net, footprints.to_vec());
        }
        out
    }

    /// Whether a connector-body term is set.
    pub fn has_connector_bodies(&self) -> bool {
        self.connector_bodies.is_some()
    }

    /// Whether `p` lies in a connector body a pair lane of `net` pays for (`for_pair`).
    pub fn pair_body_at(&self, net: i64, p: Pt) -> bool {
        let (Some(bodies), Some(ends)) = (&self.connector_bodies, self.pair_ends.get(&net)) else {
            return false;
        };
        bodies.bodies.iter().any(|b| {
            !ends.contains(&b.footprint_id)
                && p.x >= b.bbox.x0 && p.x <= b.bbox.x1 && p.y >= b.bbox.y0 && p.y <= b.bbox.y1
                && b.polygons.iter().any(|poly| point_in_polygon(p, poly))
        })
    }

    /// The draft model with `cost.roles` and `cost.overrides` from the request.
    pub fn parse(cost: &Value, board: &Board) -> Result<CostModel, String> {
        if let Some(keys) = cost.as_object() {
            if let Some(unknown) = keys.keys().find(|k| !COST_KEYS.contains(&k.as_str())) {
                return Err(format!("cost: unknown key {unknown:?}; this engine implements {COST_KEYS:?}"));
            }
        }
        let mut roles = HashMap::new();
        if let Some(map) = cost.get("roles").and_then(Value::as_object) {
            for (code, role) in map {
                let code = code
                    .parse::<i64>()
                    .map_err(|_| format!("cost.roles: {code:?} is not a net code"))?;
                roles.insert(code, Role::parse(role.as_str().unwrap_or_default())?);
            }
        }
        use Role::*;
        let mut by_role: HashMap<Role, RoleCost> = [
            HighSpeedPair,
            HighSpeed,
            Clock,
            PowerTrunk,
            Switching,
            AnalogSensitive,
            SignalDefault,
            LowSpeed,
        ]
        .into_iter()
        .map(|r| (r, RoleCost::draft(r)))
        .collect();
        if let Some(over) = cost.get("overrides").and_then(Value::as_object) {
            for (name, o) in over {
                let c = by_role
                    .get_mut(&Role::parse(name)?)
                    .expect("every role has a profile");
                if let Some(steps) = o.get("via_step_mm").and_then(Value::as_array) {
                    c.via_step = steps
                        .iter()
                        .filter_map(Value::as_f64)
                        .map(mm_to_nm)
                        .collect();
                    if c.via_step.is_empty() {
                        return Err("cost.overrides: via_step_mm must list prices".into());
                    }
                }
                if let Some(v) = num(o, "via_cap")? {
                    c.via_cap = v as usize;
                }
                if let Some(v) = num(o, "design_issue_at")? {
                    c.design_issue_at = v as usize;
                }
                if let Some(v) = num(o, "bend_45_mm")? {
                    c.bend_45 = mm_to_nm(v);
                }
                if let Some(v) = num(o, "bend_90_mm")? {
                    c.bend_90 = mm_to_nm(v);
                }
                if let Some(v) = num(o, "viscosity")? {
                    c.viscosity = v;
                }
                if let Some(v) = num(o, "layer_direction")? {
                    c.layer_direction = v;
                }
                if let Some(v) = num(o, "cross_layer_parallel")? {
                    c.cross_layer_parallel = v;
                }
                if let Some(v) = num(o, "congestion_sensitivity")? {
                    c.congestion = v;
                }
            }
        }
        let mut axis = vec![];
        let mut horizontal = true;
        for l in &board.layers {
            if l.kind == LayerKind::Plane {
                axis.push(None);
            } else {
                axis.push(Some(horizontal));
                horizontal = !horizontal;
            }
        }
        if let Some(dirs) = cost.get("layer_directions").and_then(Value::as_object) {
            for (name, d) in dirs {
                let i = board.layer_index(name).ok_or_else(|| {
                    format!("cost.layer_directions: {name:?} is not a copper layer")
                })?;
                axis[i] = match d.as_str() {
                    Some("horizontal") => Some(true),
                    Some("vertical") => Some(false),
                    _ => return Err("cost.layer_directions: use horizontal or vertical".into()),
                };
            }
        }
        let n = board.layers.len();
        let adjacent = (0..n)
            .map(|l| {
                [l.checked_sub(1), (l + 1 < n).then_some(l + 1)]
                    .into_iter()
                    .flatten()
                    .filter(|&m| {
                        board.layers[m].kind == LayerKind::Signal
                            && board.layers[l].kind == LayerKind::Signal
                    })
                    .collect()
            })
            .collect();
        let guides = match cost.get("guides") {
            None | Some(Value::Null) => Guides::default(),
            Some(v) => Guides::parse(v, board)?,
        };
        let planes = match cost.get("planes") {
            None | Some(Value::Null) => None,
            Some(v) => Some(Planes::parse(v, board)?),
        };
        let references = match cost.get("references") {
            None | Some(Value::Null) => None,
            Some(v) => Some(std::sync::Arc::new(References::parse(v, board)?)),
        };
        let connector_bodies = match cost.get("connector_bodies") {
            None | Some(Value::Null) => None,
            Some(v) => Some(std::sync::Arc::new(ConnectorBodies::parse(v, board)?)),
        };
        Ok(CostModel {
            roles,
            guides,
            planes,
            references,
            connector_bodies,
            pair_ends: HashMap::new(),
            unreferenced: Default::default(),
            by_role,
            table: draft_table(),
            axis,
            adjacent,
        })
    }

    pub fn role(&self, net: i64) -> Role {
        self.roles.get(&net).copied().unwrap_or(Role::SignalDefault)
    }

    pub fn channel(&self, net: i64) -> Option<&[crate::finalize::Run]> {
        self.guides.ordered.get(&net).map(Vec::as_slice)
    }

    pub fn of(&self, net: i64) -> &RoleCost {
        &self.by_role[&self.role(net)]
    }

    /// What `a` and `b` do to each other, the worse direction of the table.
    fn interference(&self, a: Role, b: Role) -> Option<Interference> {
        match (self.table.get(&(a, b)), self.table.get(&(b, a))) {
            (Some(x), Some(y)) => Some(Interference {
                spacing: x.spacing.max(y.spacing),
                parallel: x.parallel.max(y.parallel),
                cross_layer: x.cross_layer.max(y.cross_layer),
            }),
            (Some(x), None) | (None, Some(x)) => Some(*x),
            (None, None) => None,
        }
    }
}

/// Per layer, the share of each `DENSITY_CELL` cell's 1 mm window covered by board copper.
pub struct Density {
    origin: Pt,
    cols: i64,
    rows: i64,
    layers: Vec<Vec<f32>>,
}

impl Density {
    pub fn build(board: &Board, copper: &[Copper]) -> Density {
        let mut b = BBox::empty();
        if board.outline.outer.len() >= 3 {
            board.outline.outer.iter().for_each(|p| b.add(*p));
        } else {
            for c in copper {
                let cb = c.bbox();
                b.add(Pt::new(cb.x0, cb.y0));
                b.add(Pt::new(cb.x1, cb.y1));
            }
        }
        if b.x0 > b.x1 {
            b = BBox {
                x0: 0,
                y0: 0,
                x1: 1,
                y1: 1,
            };
        }
        let origin = Pt::new(b.x0, b.y0);
        let cols = ((b.x1 - b.x0) / DENSITY_CELL + 1).clamp(1, 4000);
        let rows = ((b.y1 - b.y0) / DENSITY_CELL + 1).clamp(1, 4000);
        let mut layers = vec![];
        for l in 0..board.layers.len() {
            let mut cover = vec![0u8; (cols * rows) as usize];
            for c in copper.iter().filter(|c| {
                c.layers & (1 << l) != 0 && matches!(c.kind, Kind::Pad | Kind::Track | Kind::Via)
            }) {
                let cb = c.bbox();
                let (c0, r0) = (
                    (cb.x0 - origin.x) / DENSITY_CELL,
                    (cb.y0 - origin.y) / DENSITY_CELL,
                );
                let (c1, r1) = (
                    (cb.x1 - origin.x) / DENSITY_CELL,
                    (cb.y1 - origin.y) / DENSITY_CELL,
                );
                for r in r0.max(0)..=r1.min(rows - 1) {
                    for col in c0.max(0)..=c1.min(cols - 1) {
                        let p = Pt::new(
                            origin.x + col * DENSITY_CELL + DENSITY_CELL / 2,
                            origin.y + r * DENSITY_CELL + DENSITY_CELL / 2,
                        );
                        if c.shape.dist(&Shape::circle(p, 0)) <= 0.0 {
                            cover[(r * cols + col) as usize] = 1;
                        }
                    }
                }
            }
            // Box-filter mean over the window (summed-area table).
            let w = WINDOW / DENSITY_CELL;
            let mut sat = vec![0u32; ((cols + 1) * (rows + 1)) as usize];
            for r in 0..rows {
                for col in 0..cols {
                    let i = ((r + 1) * (cols + 1) + col + 1) as usize;
                    sat[i] = cover[(r * cols + col) as usize] as u32
                        + sat[i - 1]
                        + sat[i - (cols + 1) as usize]
                        - sat[i - (cols + 2) as usize];
                }
            }
            let mut mean = vec![0f32; (cols * rows) as usize];
            for r in 0..rows {
                for col in 0..cols {
                    let (ra, rb, ca, cb2) = (
                        (r - w).max(0),
                        (r + w + 1).min(rows),
                        (col - w).max(0),
                        (col + w + 1).min(cols),
                    );
                    let at = |rr: i64, cc: i64| sat[(rr * (cols + 1) + cc) as usize] as f32;
                    let sum = at(rb, cb2) - at(ra, cb2) - at(rb, ca) + at(ra, ca);
                    mean[(r * cols + col) as usize] = sum / ((rb - ra) * (cb2 - ca)) as f32;
                }
            }
            layers.push(mean);
        }
        Density {
            origin,
            cols,
            rows,
            layers,
        }
    }

    pub fn at(&self, layer: usize, p: Pt) -> f64 {
        let col = ((p.x - self.origin.x) / DENSITY_CELL).clamp(0, self.cols - 1);
        let row = ((p.y - self.origin.y) / DENSITY_CELL).clamp(0, self.rows - 1);
        self.layers[layer][(row * self.cols + col) as usize] as f64
    }
}

/// Overlap length of two segments that run along one axis family, and the lateral distance
/// between their lines; `None` when they are not parallel.
fn parallel_overlap(a: Pt, b: Pt, c: Pt, d: Pt) -> Option<(f64, f64)> {
    let (ux, uy) = ((b.x - a.x) as f64, (b.y - a.y) as f64);
    let len = ux.hypot(uy);
    let (vx, vy) = ((d.x - c.x) as f64, (d.y - c.y) as f64);
    let vlen = vx.hypot(vy);
    if len == 0.0 || vlen == 0.0 || ((ux * vy - uy * vx) / (len * vlen)).abs() > 1e-3 {
        return None;
    }
    let (ux, uy) = (ux / len, uy / len);
    let t = |p: Pt| (p.x - a.x) as f64 * ux + (p.y - a.y) as f64 * uy;
    let (t0, t1) = (t(c).min(t(d)), t(c).max(t(d)));
    let overlap = t1.min(len) - t0.max(0.0);
    let lateral = ((c.x - a.x) as f64 * uy - (c.y - a.y) as f64 * ux).abs();
    (overlap > 0.0).then_some((overlap, lateral))
}

fn mm(v: &Value, key: &str, what: &str) -> Result<f64, String> {
    v.get(key)
        .and_then(Value::as_f64)
        .filter(|f| f.is_finite() && *f >= 0.0)
        .ok_or_else(|| format!("{what}: {key} must be a non-negative number"))
}

fn layer_mask(v: Option<&Value>, board: &Board, what: &str) -> Result<LayerMask, String> {
    match v {
        None | Some(Value::Null) => Ok((0..board.layers.len()).fold(0, |m, l| m | (1 << l))),
        Some(Value::Array(names)) => names.iter().try_fold(0, |m, name| {
            let name = name.as_str().unwrap_or_default();
            board
                .layer_index(name)
                .map(|l| m | (1 << l))
                .ok_or_else(|| format!("{what}: {name:?} is not a copper layer"))
        }),
        _ => Err(format!("{what}: layers must be a list of copper layer names")),
    }
}

fn require_version(v: &Value, version: &str, what: &str) -> Result<(), String> {
    match v.get("schema_version").and_then(Value::as_str) {
        Some(found) if found == version => Ok(()),
        other => Err(format!("{what}: schema_version must be {version:?}, got {other:?}")),
    }
}

impl Guides {
    fn parse(v: &Value, board: &Board) -> Result<Guides, String> {
        const WHAT: &str = "cost.guides";
        require_version(v, "routing_guides.v1", WHAT)?;
        if v.get("coordinate_system").and_then(Value::as_str) != Some("board_mm") {
            return Err(format!("{WHAT}: coordinate_system must be \"board_mm\""));
        }
        let outside_factor = mm(v, "outside_factor", WHAT)?;
        if outside_factor < 1.0 {
            return Err(format!("{WHAT}: outside_factor must be >= 1 (a guide only adds cost)"));
        }
        let exempt_radius = mm_to_nm(mm(v, "pad_exempt_radius_mm", WHAT)?);
        let mut ordered: HashMap<i64, Vec<crate::finalize::Run>> = HashMap::new();
        let mut by_net: HashMap<i64, Vec<Corridor>> = HashMap::new();
        for c in v.get("corridors").and_then(Value::as_array).ok_or(format!("{WHAT}: corridors must be a list"))? {
            let net = c.get("net").and_then(Value::as_i64).filter(|&n| n > 0)
                .ok_or(format!("{WHAT}: a corridor needs a positive net code"))?;
            let half = mm_to_nm(mm(c, "half_width_mm", WHAT)?);
            if half <= 0 {
                return Err(format!("{WHAT}: half_width_mm must be > 0"));
            }
            let points = c.get("polyline_mm").and_then(Value::as_array)
                .ok_or(format!("{WHAT}: polyline_mm must be a list of [x, y]"))?
                .iter()
                .map(|p| match p.as_array().map(|xy| (xy.first().and_then(Value::as_f64), xy.get(1).and_then(Value::as_f64))) {
                    Some((Some(x), Some(y))) => Ok(Pt::new(mm_to_nm(x), mm_to_nm(y))),
                    _ => Err(format!("{WHAT}: polyline_mm points are [x, y] in mm")),
                })
                .collect::<Result<Vec<Pt>, String>>()?;
            if points.len() < 2 {
                return Err(format!("{WHAT}: polyline_mm needs at least two points"));
            }
            let layers = layer_mask(c.get("layers"), board, WHAT)?;
            if v["try_waypoints"].as_bool() == Some(true) {
                let runs = ordered.entry(net).or_default();
                let layer = layers.trailing_zeros() as usize;
                if layers.count_ones() != 1 || points.windows(2).any(|w| w[0] == w[1]) ||
                    runs.last().is_some_and(|r| r.layer == layer || r.points.last() != points.first()) {
                    return Err(format!("{WHAT}: ordered runs need one layer each and matching transition points"));
                }
                runs.push(crate::finalize::Run { layer, points: points.clone() });
            }
            by_net.entry(net).or_default().push(Corridor {
                layers,
                capsules: points.windows(2).map(|w| (w[0], w[1], half)).collect(),
            });
        }
        let exempt = by_net
            .keys()
            .map(|&net| {
                let pads = board.pads.iter().filter(|p| p.net == net)
                    .map(|p| (p.center, p.center, exempt_radius + p.size.0.max(p.size.1) / 2))
                    .collect();
                (net, pads)
            })
            .collect();
        Ok(Guides { outside_factor, by_net, exempt, ordered })
    }

    /// The share of segment `a`-`b` on `layer` outside every corridor of `net` and every pad
    /// exemption; `None` when the net has no guide.
    fn outside_share(&self, net: i64, layer: usize, a: Pt, b: Pt) -> Option<f64> {
        let corridors = self.by_net.get(&net)?;
        let mut inside: Vec<(f64, f64)> = corridors
            .iter()
            .filter(|c| c.layers & (1 << layer) != 0)
            .flat_map(|c| c.capsules.iter())
            .chain(self.exempt.get(&net).into_iter().flatten())
            .filter_map(|&(c, d, h)| capsule_interval(a, b, c, d, h as f64))
            .collect();
        inside.sort_by(|x, y| x.0.total_cmp(&y.0));
        let (mut covered, mut end) = (0.0, 0.0_f64);
        for (lo, hi) in inside {
            let lo = lo.max(end);
            if hi > lo {
                covered += hi - lo;
                end = hi;
            }
        }
        Some((1.0 - covered).clamp(0.0, 1.0))
    }
}

/// Distance from `p` to segment `c`-`d`, in nm.
fn point_segment(p: (f64, f64), c: Pt, d: Pt) -> f64 {
    let (cx, cy, dx, dy) = (c.x as f64, c.y as f64, (d.x - c.x) as f64, (d.y - c.y) as f64);
    let len2 = dx * dx + dy * dy;
    let t = if len2 == 0.0 { 0.0 } else { (((p.0 - cx) * dx + (p.1 - cy) * dy) / len2).clamp(0.0, 1.0) };
    ((p.0 - cx - t * dx).powi(2) + (p.1 - cy - t * dy).powi(2)).sqrt()
}

/// The parameter interval of segment `a`-`b` within `h` of segment `c`-`d`.  The distance along
/// a line to a convex set is convex, so the set is one interval: find its minimum, then each
/// boundary by bisection.
fn capsule_interval(a: Pt, b: Pt, c: Pt, d: Pt, h: f64) -> Option<(f64, f64)> {
    let r = h as Nm;
    if a.x.min(b.x) > c.x.max(d.x) + r || a.x.max(b.x) < c.x.min(d.x) - r
        || a.y.min(b.y) > c.y.max(d.y) + r || a.y.max(b.y) < c.y.min(d.y) - r {
        return None;
    }
    let at = |t: f64| ((a.x as f64) + t * (b.x - a.x) as f64, (a.y as f64) + t * (b.y - a.y) as f64);
    let dist = |t: f64| point_segment(at(t), c, d);
    let (mut lo, mut hi) = (0.0, 1.0);
    for _ in 0..60 {
        let (m1, m2) = (lo + (hi - lo) / 3.0, hi - (hi - lo) / 3.0);
        if dist(m1) <= dist(m2) { hi = m2 } else { lo = m1 }
    }
    let best = (lo + hi) / 2.0;
    if dist(best) > h {
        return None;
    }
    let edge = |mut inside: f64, mut outside: f64| {
        if dist(outside) <= h {
            return outside;
        }
        for _ in 0..50 {
            let mid = (inside + outside) / 2.0;
            if dist(mid) <= h { inside = mid } else { outside = mid }
        }
        inside
    };
    Some((edge(best, 0.0), edge(best, 1.0)))
}

impl Planes {
    fn parse(v: &Value, board: &Board) -> Result<Planes, String> {
        const WHAT: &str = "cost.planes";
        require_version(v, "routing_plane_damage.v1", WHAT)?;
        let pour_net = v.get("pour_net").and_then(Value::as_i64).filter(|&n| n > 0)
            .ok_or(format!("{WHAT}: pour_net must be the plane net's code"))?;
        let named = v.get("pour_layers").filter(|l| l.is_array())
            .ok_or(format!("{WHAT}: pour_layers must name the layers that will be poured"))?;
        let pour_layers = layer_mask(Some(named), board, WHAT)?;
        Ok(Planes {
            pour_net,
            pour_layers,
            track_factor: mm(v, "track_factor", WHAT)?,
            antipad_clearance: mm_to_nm(mm(v, "antipad_clearance_mm", WHAT)?),
            min_web: mm_to_nm(mm(v, "min_web_mm", WHAT)?),
            via_penalty: mm_to_nm(mm(v, "via_penalty_mm", WHAT)?),
        })
    }
}

impl References {
    fn parse(v: &Value, board: &Board) -> Result<References, String> {
        const WHAT: &str = "cost.references";
        require_version(v, "routing_reference_planes.v1", WHAT)?;
        if v.get("coordinate_system").and_then(Value::as_str) != Some("board_mm") {
            return Err(format!("{WHAT}: coordinate_system must be \"board_mm\""));
        }
        let code = |x: &Value, what: &str| x.as_i64().filter(|&n| n > 0)
            .ok_or_else(|| format!("{WHAT}: {what} must be a positive net code"));
        let mut preferred = HashMap::new();
        for (net, reference) in v.get("nets").and_then(Value::as_object)
            .ok_or(format!("{WHAT}: nets must map net codes to their preferred reference net"))? {
            let net = net.parse::<i64>().map_err(|_| format!("{WHAT}: {net:?} is not a net code"))?;
            preferred.insert(net, code(reference, "a preferred reference")?);
        }
        let mut regions: Vec<(usize, Vec<(i64, Vec<Pt>)>)> = vec![];
        let mut b = BBox::empty();
        for (name, list) in v.get("layers").and_then(Value::as_object)
            .ok_or(format!("{WHAT}: layers must map copper layer names to regions"))? {
            let layer = board.layer_index(name).ok_or_else(|| format!("{WHAT}: {name:?} is not a copper layer"))?;
            let mut rows = vec![];
            for region in list.as_array().ok_or(format!("{WHAT}: {name}: regions must be a list"))? {
                let net = code(region.get("net").unwrap_or(&Value::Null), "a region net")?;
                let points = region.get("polygon_mm").and_then(Value::as_array)
                    .ok_or(format!("{WHAT}: polygon_mm must be a list of [x, y]"))?
                    .iter()
                    .map(|p| match p.as_array().map(|xy| (xy.first().and_then(Value::as_f64), xy.get(1).and_then(Value::as_f64))) {
                        Some((Some(x), Some(y))) => Ok(Pt::new(mm_to_nm(x), mm_to_nm(y))),
                        _ => Err(format!("{WHAT}: polygon_mm points are [x, y] in mm")),
                    })
                    .collect::<Result<Vec<Pt>, String>>()?;
                if points.len() < 3 {
                    return Err(format!("{WHAT}: a region polygon needs at least three points"));
                }
                points.iter().for_each(|p| b.add(*p));
                rows.push((net, points));
            }
            regions.push((layer, rows));
        }
        if b.x0 > b.x1 {
            b = BBox { x0: 0, y0: 0, x1: 1, y1: 1 };
        }
        let origin = Pt::new(b.x0, b.y0);
        let cols = ((b.x1 - b.x0) / REFERENCE_CELL + 1).clamp(1, 4000);
        let rows = ((b.y1 - b.y0) / REFERENCE_CELL + 1).clamp(1, 4000);
        let mut cells = vec![None; board.layers.len()];
        for (layer, list) in regions {
            let mut grid = vec![0i64; (cols * rows) as usize];
            // Last region first, so the first region holding a cell names it.
            for (net, poly) in list.iter().rev() {
                for r in 0..rows {
                    let y = (origin.y + r * REFERENCE_CELL + REFERENCE_CELL / 2) as f64;
                    let mut xs: Vec<f64> = vec![];
                    for k in 0..poly.len() {
                        let (p, q) = (poly[k], poly[(k + 1) % poly.len()]);
                        let (py, qy) = (p.y as f64, q.y as f64);
                        if (py <= y) != (qy <= y) {
                            xs.push(p.x as f64 + (y - py) * (q.x - p.x) as f64 / (qy - py));
                        }
                    }
                    xs.sort_by(f64::total_cmp);
                    for span in xs.as_chunks::<2>().0 {
                        let c0 = ((span[0] - origin.x as f64) / REFERENCE_CELL as f64 - 0.5).ceil().max(0.0) as i64;
                        let c1 = ((span[1] - origin.x as f64) / REFERENCE_CELL as f64 - 0.5).floor() as i64;
                        for c in c0..=c1.min(cols - 1) {
                            grid[(r * cols + c) as usize] = *net;
                        }
                    }
                }
            }
            cells[layer] = Some(grid);
        }
        Ok(References {
            origin,
            cols,
            rows,
            cells,
            preferred,
            track_factor: mm(v, "track_factor", WHAT)?,
            via_change: mm_to_nm(mm(v, "via_change_mm", WHAT)?),
            ring: mm_to_nm(mm(v, "via_ring_mm", WHAT)?),
        })
    }

    /// The reference net under `p` on `layer`: 0 for no reference copper, `None` for a layer the
    /// request gives no regions.
    fn at(&self, layer: usize, p: Pt) -> Option<i64> {
        let grid = self.cells.get(layer)?.as_ref()?;
        let col = (p.x - self.origin.x).div_euclid(REFERENCE_CELL);
        let row = (p.y - self.origin.y).div_euclid(REFERENCE_CELL);
        if col < 0 || row < 0 || col >= self.cols || row >= self.rows {
            return Some(0);
        }
        Some(grid[(row * self.cols + col) as usize])
    }

    /// The share of segment `a`-`b` on `layer` not over `net`'s preferred reference (0 for a
    /// net without one, or a layer without regions).
    fn off_reference_share(&self, net: i64, layer: usize, a: Pt, b: Pt) -> f64 {
        let Some(&want) = self.preferred.get(&net) else { return 0.0 };
        if self.cells.get(layer).is_none_or(Option::is_none) {
            return 0.0;
        }
        let n = ((a.dist(b) / (REFERENCE_CELL as f64 / 2.0)).ceil() as i64).max(1);
        let off = (0..n)
            .filter(|&k| {
                let t = (k as f64 + 0.5) / n as f64;
                let p = Pt::new(a.x + ((b.x - a.x) as f64 * t) as Nm, a.y + ((b.y - a.y) as f64 * t) as Nm);
                self.at(layer, p) != Some(want)
            })
            .count();
        off as f64 / n as f64
    }

    /// The reference most of the 8 ring samples around `p` see on `layer` (as the transition
    /// check reads a via; 0 for none).
    fn around(&self, layer: usize, p: Pt) -> Option<i64> {
        let mut seen: HashMap<i64, usize> = HashMap::new();
        for k in 0..8 {
            let angle = k as f64 * std::f64::consts::TAU / 8.0;
            let q = Pt::new(p.x + (self.ring as f64 * angle.cos()) as Nm, p.y + (self.ring as f64 * angle.sin()) as Nm);
            let net = self.at(layer, q)?;
            if net > 0 {
                *seen.entry(net).or_default() += 1;
            }
        }
        Some(seen.into_iter().max_by_key(|&(net, n)| (n, std::cmp::Reverse(net))).map_or(0, |(net, _)| net))
    }
}

impl ConnectorBodies {
    fn parse(v: &Value, board: &Board) -> Result<ConnectorBodies, String> {
        const WHAT: &str = "cost.connector_bodies";
        require_version(v, "routing_connector_bodies.v1", WHAT)?;
        if v.get("coordinate_system").and_then(Value::as_str) != Some("board_mm") {
            return Err(format!("{WHAT}: coordinate_system must be \"board_mm\""));
        }
        let point = |p: &Value| match p.as_array().map(|xy| (xy.first().and_then(Value::as_f64), xy.get(1).and_then(Value::as_f64))) {
            Some((Some(x), Some(y))) => Ok(Pt::new(mm_to_nm(x), mm_to_nm(y))),
            _ => Err(format!("{WHAT}: points are [x, y] in mm")),
        };
        let mut bodies = vec![];
        for b in v.get("bodies").and_then(Value::as_array).ok_or(format!("{WHAT}: bodies must be a list"))? {
            let footprint_id = b.get("footprint_id").and_then(Value::as_str)
                .ok_or(format!("{WHAT}: a body needs its footprint_id"))?.to_string();
            let name = b.get("layer").and_then(Value::as_str).unwrap_or_default();
            let layer = board.layer_index(name).ok_or_else(|| format!("{WHAT}: {name:?} is not a copper layer"))?;
            let mut bbox = BBox::empty();
            let mut polygons = vec![];
            for poly in b.get("polygons_mm").and_then(Value::as_array).ok_or(format!("{WHAT}: polygons_mm must be a list"))? {
                let points = poly.as_array().ok_or(format!("{WHAT}: a polygon is a list of [x, y]"))?
                    .iter().map(point).collect::<Result<Vec<Pt>, String>>()?;
                if points.len() < 3 {
                    return Err(format!("{WHAT}: a body polygon needs at least three points"));
                }
                points.iter().for_each(|p| bbox.add(*p));
                polygons.push(points);
            }
            if polygons.is_empty() {
                return Err(format!("{WHAT}: body {footprint_id} has no polygon"));
            }
            let own_nets = b.get("own_nets").and_then(Value::as_array).ok_or(format!("{WHAT}: own_nets must list net codes"))?
                .iter().map(|n| n.as_i64().ok_or(format!("{WHAT}: own_nets must list net codes")))
                .collect::<Result<_, String>>()?;
            let pad_field = match b.get("pad_field_mm") {
                None | Some(Value::Null) => None,
                Some(f) => match f.as_array().map(|a| a.iter().filter_map(Value::as_f64).collect::<Vec<f64>>()).as_deref() {
                    Some(&[x0, y0, x1, y1]) if x0 <= x1 && y0 <= y1 => {
                        Some(BBox { x0: mm_to_nm(x0), y0: mm_to_nm(y0), x1: mm_to_nm(x1), y1: mm_to_nm(y1) })
                    }
                    _ => return Err(format!("{WHAT}: pad_field_mm is [x0, y0, x1, y1] or null")),
                },
            };
            bodies.push(ConnectorBody { footprint_id, layer, polygons, bbox, own_nets, pad_field });
        }
        Ok(ConnectorBodies { bodies, track_factor: mm(v, "track_factor", WHAT)? })
    }
}

/// The share of segment `a`-`b` inside `poly` and, with `outside`, outside that box: split at
/// every edge crossing and judged at each piece's middle.
fn inside_share(poly: &[Pt], outside: Option<&BBox>, a: Pt, b: Pt) -> f64 {
    let (dx, dy) = ((b.x - a.x) as f64, (b.y - a.y) as f64);
    let mut ts = vec![0.0, 1.0];
    let mut edge = |p: Pt, q: Pt| {
        let (ex, ey) = ((q.x - p.x) as f64, (q.y - p.y) as f64);
        let det = dx * ey - dy * ex;
        if det.abs() < 1e-9 {
            return;
        }
        let (wx, wy) = ((p.x - a.x) as f64, (p.y - a.y) as f64);
        let t = (wx * ey - wy * ex) / det;
        let u = (wx * dy - wy * dx) / det;
        if (0.0..=1.0).contains(&t) && (0.0..=1.0).contains(&u) {
            ts.push(t);
        }
    };
    for k in 0..poly.len() {
        edge(poly[k], poly[(k + 1) % poly.len()]);
    }
    if let Some(f) = outside {
        let c = [Pt::new(f.x0, f.y0), Pt::new(f.x1, f.y0), Pt::new(f.x1, f.y1), Pt::new(f.x0, f.y1)];
        for k in 0..4 {
            edge(c[k], c[(k + 1) % 4]);
        }
    }
    ts.sort_by(f64::total_cmp);
    ts.windows(2)
        .filter(|w| {
            let t = (w[0] + w[1]) / 2.0;
            let m = Pt::new(a.x + (dx * t) as Nm, a.y + (dy * t) as Nm);
            point_in_polygon(m, poly)
                && outside.is_none_or(|f| !(m.x >= f.x0 && m.x <= f.x1 && m.y >= f.y0 && m.y <= f.y1))
        })
        .map(|w| w[1] - w[0])
        .sum()
}

/// What a segment of `net` on `layer` pays under connector bodies (`cost.connector_bodies`).
pub fn connector_body_cost(model: &CostModel, net: i64, layer: usize, a: Pt, b: Pt) -> i64 {
    let Some(bodies) = &model.connector_bodies else { return 0 };
    let len = a.dist(b);
    let mut seg = BBox::empty();
    seg.add(a);
    seg.add(b);
    let ends = model.pair_ends.get(&net);
    let mut share = 0.0;
    for body in bodies.bodies.iter().filter(|body| body.bbox.overlaps(&seg)) {
        // `None`: this net does not pay here; else the box it is free in.
        let free: Option<Option<&BBox>> = match ends {
            Some(ends) => (!ends.contains(&body.footprint_id)).then_some(None),
            None if body.layer != layer => None,
            None if !body.own_nets.contains(&net) => Some(None),
            None => body.pad_field.as_ref().map(Some),
        };
        if let Some(free) = free {
            share += body.polygons.iter().map(|poly| inside_share(poly, free, a, b)).sum::<f64>();
        }
    }
    (len * share * bodies.track_factor).round() as i64
}

/// What a via of `net` at `p` from layer `from` to layer `to` pays for changing its reference
/// net (`cost.references`): `via_change_mm` when the two layers see different reference nets
/// (no reference copper counts as a reference of its own), 0 otherwise or for unlisted nets.
pub fn reference_via_cost(model: &CostModel, net: i64, p: Pt, from: usize, to: usize) -> i64 {
    let Some(r) = model.reference_of(net).filter(|r| r.preferred.contains_key(&net)) else { return 0 };
    match (r.around(from, p), r.around(to, p)) {
        (Some(x), Some(y)) if x != y => r.via_change,
        _ => 0,
    }
}

/// How far `plane_via_cost` looks for neighbouring vias beyond the via itself.
pub const PLANE_VIA_REACH: Nm = 2_000_000;

/// The plane-damage price of a via of `net` at `at` (diameter `size`) spanning `layers`: for
/// each other non-plane via whose antipad leaves less than `min_web` of plane copper to this
/// one's, `via_penalty`.
pub fn plane_via_cost(model: &CostModel, near: &[&Copper], net: i64, at: Pt, size: Nm, layers: LayerMask) -> i64 {
    let Some(p) = &model.planes else { return 0 };
    if net == p.pour_net || layers & p.pour_layers == 0 {
        return 0;
    }
    let mine = size / 2 + p.antipad_clearance;
    near.iter()
        .filter(|y| matches!(y.kind, Kind::Via) && y.net > 0 && y.net != p.pour_net && y.net != net
                && y.layers & p.pour_layers & layers != 0)
        .filter(|y| {
            let Core::Point(c) = &y.shape.core else { return false };
            let web = at.dist(*c) - (mine + y.shape.radius + p.antipad_clearance) as f64;
            web < p.min_web as f64
        })
        .count() as i64
        * p.via_penalty
}

/// The price of one piece of track for one net: its length plus every v2 term.
pub fn segment_cost(
    model: &CostModel,
    density: &Density,
    near: &[&Copper],
    net: i64,
    layer: usize,
    a: Pt,
    b: Pt,
    half_width: Nm,
    clearance: impl Fn(i64) -> Nm,
) -> i64 {
    let len = a.dist(b);
    if len == 0.0 {
        return 0;
    }
    let me = model.of(net);
    let role = model.role(net);
    let mid = Pt::new((a.x + b.x) / 2, (a.y + b.y) / 2);
    let mut cost = len * (1.0 + me.viscosity * density.at(layer, mid));
    if let Some(p) = model.planes.as_ref().filter(|p| net != p.pour_net && p.pour_layers & (1 << layer) != 0) {
        cost += len * p.track_factor;
    }
    if let Some(r) = model.reference_of(net) {
        cost += len * r.off_reference_share(net, layer, a, b) * r.track_factor;
    }
    if let Some(horizontal) = model.axis[layer] {
        let along = if horizontal {
            (b.x - a.x).abs()
        } else {
            (b.y - a.y).abs()
        } as f64
            / len;
        cost += len * me.layer_direction * (1.0 - along);
    }
    let me_seg = Shape::capsule(a, b, half_width);
    for y in near {
        if y.net == net || y.net <= 0 || !matches!(y.kind, Kind::Track | Kind::Via) {
            continue;
        }
        let same = y.layers & (1 << layer) != 0;
        let adjacent = model.adjacent[layer]
            .iter()
            .any(|&m| y.layers & (1 << m) != 0);
        let hit = model.interference(role, model.role(y.net));
        if let (Core::Segment(c, d), Kind::Track) = (&y.shape.core, y.kind) {
            if let Some((overlap, lateral)) = parallel_overlap(a, b, *c, *d) {
                if adjacent && lateral <= (half_width + y.shape.radius) as f64 {
                    cost +=
                        overlap * (me.cross_layer_parallel + hit.map_or(0.0, |i| i.cross_layer));
                }
                if same && lateral <= WINDOW as f64 {
                    cost += overlap * hit.map_or(0.0, |i| i.parallel);
                }
            }
        }
        if let Some(i) = hit.filter(|i| i.spacing > 0.0 && same) {
            let c = clearance(y.net) as f64;
            let preferred = c * i.spacing;
            let gap = me_seg.dist(&y.shape);
            if gap < preferred {
                cost += len * (preferred - gap) / (preferred - c).max(1.0);
            }
        }
    }
    if let Some(outside) = model.guides.outside_share(net, layer, a, b) {
        cost *= 1.0 + (model.guides.outside_factor - 1.0) * outside;
    }
    cost.round() as i64 + connector_body_cost(model, net, layer, a, b)
}

/// The reach of `segment_cost`'s neighbourhood around a segment.
pub fn reach(model: &CostModel, net: i64, clearance: Nm) -> Nm {
    let spacing = model
        .table
        .iter()
        .filter(|((a, b), _)| *a == model.role(net) || *b == model.role(net))
        .map(|(_, i)| i.spacing)
        .fold(0.0, f64::max);
    WINDOW.max((clearance as f64 * spacing) as Nm)
}

#[cfg(test)]
mod guide_tests {
    use super::*;

    fn guides(factor: f64) -> Guides {
        let corridor = Corridor {
            layers: 1,
            capsules: vec![(Pt::new(0, 0), Pt::new(10_000_000, 0), 1_000_000)],
        };
        Guides { outside_factor: factor, ordered: HashMap::new(), by_net: HashMap::from([(7, vec![corridor])]), exempt: HashMap::new() }
    }

    #[test]
    fn a_segment_inside_the_corridor_has_no_outside_share() {
        let share = guides(2.0).outside_share(7, 0, Pt::new(1_000_000, 0), Pt::new(9_000_000, 500_000));
        assert!(share.unwrap() < 1e-9);
    }

    #[test]
    fn a_detour_pays_only_for_the_length_outside() {
        // From inside the corridor straight up to 4 mm: the first 1 mm is inside.
        let share = guides(2.0).outside_share(7, 0, Pt::new(5_000_000, 0), Pt::new(5_000_000, 4_000_000));
        assert!((share.unwrap() - 0.75).abs() < 1e-6, "{share:?}");
        // Another layer, and another net, carry no guide.
        assert_eq!(guides(2.0).outside_share(7, 1, Pt::new(0, 0), Pt::new(1, 1)), Some(1.0));
        assert_eq!(guides(2.0).outside_share(8, 0, Pt::new(0, 0), Pt::new(1, 1)), None);
    }

    #[test]
    fn tiers_put_clocks_first_and_low_speed_last() {
        assert!(Role::Clock.tier() < Role::SignalDefault.tier());
        assert!(Role::PowerTrunk.tier() < Role::SignalDefault.tier());
        assert!(Role::SignalDefault.tier() < Role::LowSpeed.tier());
        assert_eq!(Role::HighSpeedPair.tier(), Role::AnalogSensitive.tier());
    }
}

#[cfg(test)]
mod reference_tests {
    use super::*;
    use serde_json::json;

    fn model() -> CostModel {
        let graph = json!({"schema_version": "pcb_graph.v1", "source": {"sha256": "t"},
            "board": {"copper_layers": ["F.Cu", "B.Cu"]},
            "objects": {"nets": [], "footprints": [], "pads": [], "tracks": [], "arcs": [], "vias": [],
                        "zones": [], "keepouts": []}});
        let board = Board::parse(&graph).unwrap();
        let square = json!([[0, 0], [10, 0], [10, 10], [0, 10]]);
        let cost = json!({"references": {"schema_version": "routing_reference_planes.v1",
            "coordinate_system": "board_mm", "nets": {"1": 5},
            "layers": {"F.Cu": [{"net": 5, "polygon_mm": square}], "B.Cu": [{"net": 6, "polygon_mm": square}]},
            "track_factor": 1.0, "via_change_mm": 8.0, "via_ring_mm": 0.6}});
        CostModel::parse(&cost, &board).unwrap()
    }

    #[test]
    fn track_off_its_preferred_reference_pays_and_a_via_changing_it_costs() {
        let m = model();
        let r = m.references.as_ref().unwrap();
        let mm = |x: f64, y: f64| Pt::new(mm_to_nm(x), mm_to_nm(y));
        assert_eq!(r.off_reference_share(1, 0, mm(1.0, 1.0), mm(9.0, 1.0)), 0.0);
        assert_eq!(r.off_reference_share(1, 1, mm(1.0, 1.0), mm(9.0, 1.0)), 1.0);
        assert_eq!(r.off_reference_share(1, 0, mm(12.0, 1.0), mm(18.0, 1.0)), 1.0);
        // An unlisted net pays nothing.
        assert_eq!(r.off_reference_share(2, 1, mm(1.0, 1.0), mm(9.0, 1.0)), 0.0);
        assert_eq!(reference_via_cost(&m, 1, mm(5.0, 5.0), 0, 1), mm_to_nm(8.0));
        assert_eq!(reference_via_cost(&m, 1, mm(5.0, 5.0), 0, 0), 0);
        assert_eq!(reference_via_cost(&m, 2, mm(5.0, 5.0), 0, 1), 0);
    }
}
