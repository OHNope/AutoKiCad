//! Routing roles and their interaction prices.

use crate::geom::{mm_to_nm, Nm};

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
    pub(super) const ALL: [Role; 8] = [
        Self::HighSpeedPair,
        Self::HighSpeed,
        Self::Clock,
        Self::PowerTrunk,
        Self::Switching,
        Self::AnalogSensitive,
        Self::SignalDefault,
        Self::LowSpeed,
    ];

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
    pub(super) fn draft(role: Role) -> RoleCost {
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

/// Symmetric pair prices and maximum spacing, compiled once from the role rules.
#[derive(Clone)]
pub(super) struct Interactions {
    pub prices: [[Option<Interference>; Role::ALL.len()]; Role::ALL.len()],
    pub spacing: [f64; Role::ALL.len()],
}

pub(super) fn draft_table() -> Interactions {
    use Role::*;
    let mut t = Interactions {
        prices: [[None; Role::ALL.len()]; Role::ALL.len()],
        spacing: [0.0; Role::ALL.len()],
    };
    let mut put = |a: Role, victims: &[Role], i: Interference| {
        for &v in victims {
            let (a, b) = (a as usize, v as usize);
            let old = t.prices[a][b].unwrap_or_default();
            let pair = Some(Interference {
                spacing: old.spacing.max(i.spacing),
                parallel: old.parallel.max(i.parallel),
                cross_layer: old.cross_layer.max(i.cross_layer),
            });
            t.prices[a][b] = pair;
            t.prices[b][a] = pair;
            t.spacing[a] = t.spacing[a].max(i.spacing);
            t.spacing[b] = t.spacing[b].max(i.spacing);
        }
    };
    let i = |spacing, parallel, cross_layer| Interference {
        spacing,
        parallel,
        cross_layer,
    };
    put(
        PowerTrunk,
        &[HighSpeedPair, HighSpeed, Clock],
        i(3.0, 2.0, 2.0),
    );
    put(PowerTrunk, &[AnalogSensitive], i(4.0, 3.0, 3.0));
    put(PowerTrunk, &[SignalDefault], i(0.0, 0.5, 0.0));
    put(
        Switching,
        &[HighSpeedPair, HighSpeed, Clock],
        i(4.0, 3.0, 3.0),
    );
    put(Switching, &[AnalogSensitive], i(5.0, 4.0, 4.0));
    put(Switching, &[SignalDefault], i(0.0, 1.0, 0.0));
    put(Clock, &[HighSpeedPair, HighSpeed], i(0.0, 1.0, 0.0));
    put(Clock, &[AnalogSensitive], i(0.0, 2.0, 0.0));
    put(Clock, &[SignalDefault], i(0.0, 0.5, 0.0));
    t
}
