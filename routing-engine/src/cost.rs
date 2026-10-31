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

use crate::board::{Board, LayerKind};
use crate::copper::{Copper, Kind};
use crate::geom::{mm_to_nm, BBox, Core, Nm, Pt, Shape};
use serde_json::Value;
use std::collections::HashMap;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Role {
    HighSpeedPair,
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
            "clock" => Role::Clock,
            "power_trunk" => Role::PowerTrunk,
            "switching" => Role::Switching,
            "analog_sensitive" => Role::AnalogSensitive,
            "signal_default" => Role::SignalDefault,
            "low_speed" => Role::LowSpeed,
            other => return Err(format!("cost: unknown routing role {other:?}")),
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Role::HighSpeedPair => "high_speed_pair",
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
            Role::Clock | Role::AnalogSensitive => 0.6,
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
    put(PowerTrunk, &[HighSpeedPair, Clock], i(3.0, 2.0, 2.0));
    put(PowerTrunk, &[AnalogSensitive], i(4.0, 3.0, 3.0));
    put(PowerTrunk, &[SignalDefault], i(0.0, 0.5, 0.0));
    put(Switching, &[HighSpeedPair, Clock], i(4.0, 3.0, 3.0));
    put(Switching, &[AnalogSensitive], i(5.0, 4.0, 4.0));
    put(Switching, &[SignalDefault], i(0.0, 1.0, 0.0));
    put(Clock, &[HighSpeedPair], i(0.0, 1.0, 0.0));
    put(Clock, &[AnalogSensitive], i(0.0, 2.0, 0.0));
    put(Clock, &[SignalDefault], i(0.0, 0.5, 0.0));
    t
}

/// Window the parallel-run and density terms look at.
const WINDOW: Nm = 1_000_000;
const DENSITY_CELL: Nm = 250_000;

#[derive(Clone)]
pub struct CostModel {
    roles: HashMap<i64, Role>,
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
    /// The draft model with `cost.roles` and `cost.overrides` from the request.
    pub fn parse(cost: &Value, board: &Board) -> Result<CostModel, String> {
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
        Ok(CostModel {
            roles,
            by_role,
            table: draft_table(),
            axis,
            adjacent,
        })
    }

    pub fn role(&self, net: i64) -> Role {
        self.roles.get(&net).copied().unwrap_or(Role::SignalDefault)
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
    cost.round() as i64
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
