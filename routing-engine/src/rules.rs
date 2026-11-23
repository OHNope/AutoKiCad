//! The design rules of a board session, parsed once and shared by every solver.
//!
//! Every scalar rule is required: a missing field is an error, never a silent default (the old
//! sidecar's 0.25 / 0.2 / 0.8 mm defaults let a tool's via disagree with the project's).  The
//! collections (`net_clearances_mm`, `net_track_widths_mm`, `net_vias_mm`,
//! `local_clearance_regions`, `high_speed_keepout`) may be absent, which means empty.
//!
//! Clearance between two nets is the larger of their clearances; a net's clearance is its
//! `net_clearances_mm` entry, never less than `clearance_mm` (the floor every net gets).  A
//! courtyard clearance region replaces that value for the item pairs its `scope` covers, exactly
//! as the `.kicad_dru` rule kicad-auto writes says (both item orders, as KiCad evaluates it), and
//! never goes below the board's `min_clearance_mm`:
//!
//! - `{"net": N, "items": "zone"}`: N's zone fill (thermal spokes included) against any item that
//!   touches the courtyard.
//! - `{"nets": [...]}`: two non-zone items that both touch the courtyard, one on a listed net.
//!
//! A region without a scope is refused.  A net name the board does not carry matches no copper,
//! as in KiCad.

use crate::board::{string_list, Board, LayerMask};
use crate::geom::{mm_to_nm, Nm, Pt};
use serde_json::Value;
use std::collections::HashMap;

/// The item pairs a courtyard clearance region applies to.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RegionScope {
    /// The zone fill of this net against an item in the courtyard; `None` when the board has no
    /// such net.
    Zone(Option<i64>),
    /// Two non-zone items in the courtyard, one of them on one of these nets.
    Nets(Vec<i64>),
}

#[derive(Clone, Debug)]
pub struct ClearanceRegion {
    pub rule: String,
    pub layers: LayerMask,
    pub clearance: Nm,
    pub polygons: Vec<Vec<Pt>>,
    pub scope: RegionScope,
}

fn region_scope(region: &Value, board: &Board) -> Result<RegionScope, String> {
    let rule = region.get("rule").and_then(Value::as_str).unwrap_or_default();
    let scope = region
        .get("scope")
        .filter(|s| s.is_object())
        .ok_or_else(|| format!("local_clearance_regions: {rule} has no scope"))?;
    let code = |name: &str| board.nets.iter().find(|(_, n)| n == name).map(|(c, _)| *c);
    match (scope.get("items").and_then(Value::as_str), scope.get("net"), scope.get("nets")) {
        (Some("zone"), Some(Value::String(net)), None) => Ok(RegionScope::Zone(code(net.as_str()))),
        (None, None, Some(Value::Array(nets))) if !nets.is_empty() => {
            let names: Vec<&str> = nets.iter().filter_map(Value::as_str).collect();
            if names.len() != nets.len() {
                return Err(format!("local_clearance_regions: {rule}: nets must be names"));
            }
            Ok(RegionScope::Nets(names.into_iter().filter_map(code).collect()))
        }
        _ => Err(format!(
            "local_clearance_regions: {rule}: scope must be {{net, items: zone}} or {{nets}}, \
             got {scope}"
        )),
    }
}

#[derive(Clone, Debug)]
pub struct HighSpeedKeepout {
    pub nets: Vec<i64>,
    pub distance: Nm,
    pub exempt: Vec<i64>,
}

#[derive(Clone, Debug)]
pub struct RuleSet {
    pub track_width: Nm,
    pub clearance: Nm,
    pub min_clearance: Nm,
    pub via_size: Nm,
    pub via_drill: Nm,
    pub hole_to_hole: Nm,
    pub hole_clearance: Nm,
    pub edge_clearance: Nm,
    pub zones_block: bool,
    pub thermal_min_spokes: i64,
    pub net_clearances: HashMap<i64, Nm>,
    pub net_track_widths: HashMap<i64, Nm>,
    pub net_vias: HashMap<i64, (Nm, Nm)>,
    pub regions: Vec<ClearanceRegion>,
    pub high_speed_keepout: Option<HighSpeedKeepout>,
}

pub const REQUIRED_SCALARS: [&str; 9] = [
    "track_width_mm",
    "clearance_mm",
    "min_clearance_mm",
    "via_size_mm",
    "via_drill_mm",
    "min_hole_to_hole_mm",
    "min_hole_clearance_mm",
    "edge_clearance_mm",
    "thermal_min_spokes",
];

fn length(rules: &Value, key: &str) -> Result<Nm, String> {
    let value = rules
        .get(key)
        .ok_or_else(|| format!("rules.{key} is required"))?
        .as_f64()
        .filter(|v| v.is_finite() && *v >= 0.0)
        .ok_or_else(|| format!("rules.{key} must be a non-negative number"))?;
    Ok(mm_to_nm(value))
}

fn code_map(rules: &Value, key: &str) -> Result<HashMap<i64, Nm>, String> {
    let mut map = HashMap::new();
    let Some(obj) = rules.get(key).filter(|v| !v.is_null()) else {
        return Ok(map);
    };
    let obj = obj
        .as_object()
        .ok_or_else(|| format!("rules.{key} must be an object of net code -> mm"))?;
    for (code, value) in obj {
        let code = code
            .trim()
            .parse::<i64>()
            .map_err(|_| format!("rules.{key}: key {code:?} is not a net code"))?;
        let value = value
            .as_f64()
            .filter(|v| v.is_finite() && *v > 0.0)
            .ok_or_else(|| format!("rules.{key}[{code}] must be a positive number"))?;
        map.insert(code, mm_to_nm(value));
    }
    Ok(map)
}

fn codes(v: Option<&Value>) -> Vec<i64> {
    v.and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_i64).collect())
        .unwrap_or_default()
}

impl RuleSet {
    pub fn parse(rules: &Value, board: &Board) -> Result<RuleSet, String> {
        if !rules.is_object() {
            return Err("rules must be an object".into());
        }
        for key in REQUIRED_SCALARS {
            if rules.get(key).is_none_or(Value::is_null) {
                return Err(format!("rules.{key} is required"));
            }
        }
        let zones_block = rules
            .get("zones_block")
            .ok_or("rules.zones_block is required")?
            .as_bool()
            .ok_or("rules.zones_block must be a boolean")?;
        let thermal_min_spokes = rules["thermal_min_spokes"]
            .as_i64()
            .filter(|v| *v >= 0)
            .ok_or("rules.thermal_min_spokes must be a non-negative integer")?;
        let mut net_vias = HashMap::new();
        if let Some(obj) = rules.get("net_vias_mm").filter(|v| !v.is_null()) {
            let obj = obj
                .as_object()
                .ok_or("rules.net_vias_mm must be an object")?;
            for (code, via) in obj {
                let code = code
                    .trim()
                    .parse::<i64>()
                    .map_err(|_| format!("rules.net_vias_mm: bad net code {code:?}"))?;
                net_vias.insert(code, (length(via, "size_mm")?, length(via, "drill_mm")?));
            }
        }
        let mut regions = vec![];
        for region in rules
            .get("local_clearance_regions")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let layers = match region.get("layers").filter(|l| !l.is_null()) {
                None => board.all_layers(),
                Some(l) => board.mask_of(&string_list(Some(l))),
            };
            let scope = region_scope(&region, board)?;
            let polygons = region
                .get("polygons")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
                .iter()
                .map(|poly| {
                    poly.as_array()
                        .map(|pts| {
                            pts.iter()
                                .filter_map(|p| {
                                    Some(Pt::from_mm(
                                        p.get("x_mm")?.as_f64()?,
                                        p.get("y_mm")?.as_f64()?,
                                    ))
                                })
                                .collect::<Vec<_>>()
                        })
                        .unwrap_or_default()
                })
                .filter(|poly| poly.len() >= 3)
                .collect::<Vec<_>>();
            if polygons.is_empty() {
                continue;
            }
            regions.push(ClearanceRegion {
                rule: region
                    .get("rule")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                layers,
                clearance: length(&region, "clearance_mm")?,
                polygons,
                scope,
            });
        }
        let high_speed_keepout = match rules.get("high_speed_keepout").filter(|v| !v.is_null()) {
            None => None,
            Some(k) => {
                let nets = codes(k.get("net_codes"));
                let distance = length(k, "distance_mm")?;
                if nets.is_empty() || distance == 0 {
                    return Err(
                        "high_speed_keepout needs net_codes and a positive distance_mm".into(),
                    );
                }
                Some(HighSpeedKeepout {
                    nets,
                    distance,
                    exempt: codes(k.get("exempt_net_codes")),
                })
            }
        };
        Ok(RuleSet {
            track_width: length(rules, "track_width_mm")?,
            clearance: length(rules, "clearance_mm")?,
            min_clearance: length(rules, "min_clearance_mm")?,
            via_size: length(rules, "via_size_mm")?,
            via_drill: length(rules, "via_drill_mm")?,
            hole_to_hole: length(rules, "min_hole_to_hole_mm")?,
            hole_clearance: length(rules, "min_hole_clearance_mm")?,
            edge_clearance: length(rules, "edge_clearance_mm")?,
            zones_block,
            thermal_min_spokes,
            net_clearances: code_map(rules, "net_clearances_mm")?,
            net_track_widths: code_map(rules, "net_track_widths_mm")?,
            net_vias,
            regions,
            high_speed_keepout,
        })
    }

    /// A net's own clearance: its entry, never below the floor.
    pub fn net_clearance(&self, net: i64) -> Nm {
        self.net_clearances
            .get(&net)
            .copied()
            .unwrap_or(0)
            .max(self.clearance)
    }

    /// Netclass clearance between two nets (no region applied).
    pub fn pair_clearance(&self, a: i64, b: i64) -> Nm {
        self.net_clearance(a).max(self.net_clearance(b))
    }

    pub fn track_width(&self, net: i64) -> Nm {
        self.net_track_widths
            .get(&net)
            .copied()
            .unwrap_or(self.track_width)
    }

    /// `(size, drill)` of the via a net uses: its fine via, else the default.
    pub fn via_for(&self, net: i64) -> (Nm, Nm) {
        self.net_vias
            .get(&net)
            .copied()
            .unwrap_or((self.via_size, self.via_drill))
    }
}
