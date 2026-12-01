//! The typed board model, built once from a `pcb_graph.v1` document.
//!
//! The engine never parses `.kicad_pcb`; Python's `read_pcb_graph` does, and this module turns
//! its JSON into typed objects in nanometres: copper layers in stack order (a bit mask per
//! object), pads with their real oriented shape, tracks, arcs (as chords), vias with their
//! layer span, zones, keep-outs and the board outline.  Pad orientation is the pad's own
//! `rotation_deg` (the file angle, footprint rotation included), never the footprint angle.

use crate::geom::{arc_polyline, mm_to_nm, Nm, Pt, Shape};
use serde_json::Value;

pub const GRAPH_SCHEMA: &str = "pcb_graph.v1";
/// Chord tolerance for arcs, outline curves and circular cut-outs.
pub const ARC_TOLERANCE_NM: Nm = 1_000;

/// Copper layers as bits in stack order (bit 0 = F.Cu).
pub type LayerMask = u64;

/// The via class a request may place (`via_type`), or `auto`: the class that legally joins the
/// two layers of each transition.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ViaType {
    Through,
    BlindBuried,
    Microvia,
    Auto,
}

impl ViaType {
    pub fn parse(name: &str) -> Result<ViaType, String> {
        match name {
            "through" => Ok(ViaType::Through),
            "blind_buried" => Ok(ViaType::BlindBuried),
            "microvia" => Ok(ViaType::Microvia),
            "auto" => Ok(ViaType::Auto),
            _ => Err(format!(
                "via_type must be through, blind_buried, microvia or auto, got {name:?}"
            )),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LayerKind {
    Signal,
    /// A plane (`power` in the board file): routed copper of other nets is not expected on it.
    Plane,
}

#[derive(Clone, Debug)]
pub struct Layer {
    pub name: String,
    pub kind: LayerKind,
}

#[derive(Clone, Debug)]
pub struct Hole {
    pub shape: Shape,
}

#[derive(Clone, Debug)]
pub struct Pad {
    pub id: String,
    pub reference: String,
    pub number: String,
    pub footprint_id: String,
    pub net: i64,
    pub layers: LayerMask,
    pub center: Pt,
    pub shape: Shape,
    pub hole: Option<Hole>,
    /// False for a non-plated hole (NPTH): it has no copper and belongs to no net.
    pub plated: bool,
    /// The file's pad shape name (`circle`, `rect`, ...), its size and angle, for thermal spokes.
    pub shape_name: String,
    pub size: (Nm, Nm),
    pub angle_deg: f64,
    pub thru_hole: bool,
    /// Pad (or footprint) overrides of the zone connection and its thermal relief.
    pub zone_connect: Option<String>,
    pub thermal_gap: Option<Nm>,
    pub thermal_bridge: Option<Nm>,
    pub thermal_angle_deg: Option<f64>,
}

#[derive(Clone, Debug)]
pub struct Track {
    pub id: String,
    pub net: i64,
    pub layer: usize,
    /// One segment, or the chords of an arc.
    pub points: Vec<Pt>,
    pub width: Nm,
    pub locked: bool,
}

#[derive(Clone, Debug)]
pub struct Via {
    pub id: String,
    pub net: i64,
    pub at: Pt,
    pub size: Nm,
    pub drill: Nm,
    pub layers: LayerMask,
    pub locked: bool,
}

#[derive(Clone, Debug)]
pub struct Zone {
    pub id: String,
    pub teardrop: bool,
    pub net: i64,
    pub layers: LayerMask,
    pub outline: Vec<Pt>,
    /// The zone's own clearance (0 when it states none) and fill settings, `None` when unset.
    pub clearance: Nm,
    pub min_thickness: Option<Nm>,
    pub pad_connection: Option<String>,
    pub thermal_gap: Option<Nm>,
    pub thermal_bridge: Option<Nm>,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Forbid {
    pub tracks: bool,
    pub vias: bool,
    pub pads: bool,
    pub copperpour: bool,
}

#[derive(Clone, Debug)]
pub struct Keepout {
    pub id: String,
    /// The footprint whose keep-out this is, `None` for a board rule area.
    pub owner: Option<String>,
    pub layers: LayerMask,
    pub outline: Vec<Pt>,
    pub forbid: Forbid,
}

#[derive(Clone, Debug)]
pub struct Footprint {
    pub id: String,
    pub reference: String,
    /// The placed courtyard (`placement_envelope.placed_geometry`), board coordinates.
    pub courtyard: Vec<Vec<Pt>>,
}

#[derive(Clone, Debug, Default)]
pub struct Outline {
    /// Empty when the board has no closed outline.
    pub outer: Vec<Pt>,
    pub cutouts: Vec<Vec<Pt>>,
}

#[derive(Clone, Debug)]
pub struct Board {
    pub source_sha256: String,
    pub layers: Vec<Layer>,
    pub nets: Vec<(i64, String)>,
    pub footprints: Vec<Footprint>,
    pub pads: Vec<Pad>,
    pub tracks: Vec<Track>,
    pub copper_text: Vec<(usize, Shape)>,
    pub vias: Vec<Via>,
    pub zones: Vec<Zone>,
    pub keepouts: Vec<Keepout>,
    pub outline: Outline,
}

fn field<'a>(v: &'a Value, key: &str, what: &str) -> Result<&'a Value, String> {
    v.get(key)
        .filter(|x| !x.is_null())
        .ok_or_else(|| format!("{what}: missing {key}"))
}

fn num(v: &Value, key: &str, what: &str) -> Result<f64, String> {
    field(v, key, what)?
        .as_f64()
        .ok_or_else(|| format!("{what}: {key} must be a number"))
}

fn text(v: &Value, key: &str) -> String {
    v.get(key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string()
}

/// A positive length in nm, `None` when absent, null or not positive.
fn opt_len(v: &Value, key: &str) -> Option<Nm> {
    v.get(key)
        .and_then(Value::as_f64)
        .filter(|x| *x > 0.0)
        .map(mm_to_nm)
}

pub(crate) fn pt(v: &Value, what: &str) -> Result<Pt, String> {
    if let Some(a) = v.as_array() {
        let x = a.first().and_then(Value::as_f64);
        let y = a.get(1).and_then(Value::as_f64);
        return match (x, y) {
            (Some(x), Some(y)) => Ok(Pt::from_mm(x, y)),
            _ => Err(format!("{what}: point must be [x, y]")),
        };
    }
    Ok(Pt::from_mm(num(v, "x_mm", what)?, num(v, "y_mm", what)?))
}

fn ring(v: Option<&Value>, what: &str) -> Result<Vec<Pt>, String> {
    let mut points = v
        .and_then(Value::as_array)
        .map(|a| a.iter().map(|p| pt(p, what)).collect::<Result<Vec<_>, _>>())
        .transpose()?
        .unwrap_or_default();
    if points.len() > 1 && points.first() == points.last() {
        points.pop();
    }
    Ok(points)
}

impl Board {
    pub fn pours(&self) -> impl Iterator<Item = &Zone> {
        self.zones.iter().filter(|z| !z.teardrop)
    }

    pub fn layer_index(&self, name: &str) -> Option<usize> {
        self.layers.iter().position(|l| l.name == name)
    }

    pub fn all_layers(&self) -> LayerMask {
        if self.layers.len() >= 64 {
            u64::MAX
        } else {
            (1u64 << self.layers.len()) - 1
        }
    }

    /// The mask of a KiCad layer list: `*.Cu` is every copper layer, `F&B.Cu` the outer two.
    pub fn mask_of(&self, names: &[String]) -> LayerMask {
        let mut mask = 0;
        for name in names {
            match name.as_str() {
                "*.Cu" => mask |= self.all_layers(),
                "F&B.Cu" => {
                    mask |= 1;
                    mask |= 1 << (self.layers.len() - 1);
                }
                _ => {
                    if let Some(i) = self.layer_index(name) {
                        mask |= 1 << i;
                    }
                }
            }
        }
        mask
    }

    /// The only via class that legally joins layers `a` and `b`: outer to outer is `through`,
    /// an outer layer to its neighbour `microvia`, any other span `blind_buried`.
    pub fn via_class(&self, a: usize, b: usize) -> &'static str {
        let (lo, hi, last) = (a.min(b), a.max(b), self.layers.len() - 1);
        if lo == 0 && hi == last {
            "through"
        } else if hi - lo == 1 && (lo == 0 || hi == last) {
            "microvia"
        } else {
            "blind_buried"
        }
    }

    /// A via of type `t` from layer `a` to layer `b`: the class it is placed as and the layers
    /// it occupies (`None`: `t` cannot join them -- a microvia spans one outer layer and its
    /// neighbour).  A through via, and a blind/buried one spanning the whole stack, occupy
    /// every layer.
    pub fn via_between(&self, t: ViaType, a: usize, b: usize) -> Option<(&'static str, LayerMask)> {
        let class = self.via_class(a, b);
        let kind = match t {
            ViaType::Through => "through",
            ViaType::Microvia if class != "microvia" => return None,
            ViaType::BlindBuried if class == "microvia" => "blind_buried",
            ViaType::Microvia | ViaType::BlindBuried | ViaType::Auto => class,
        };
        let (lo, hi) = (a.min(b), a.max(b));
        let span = if kind == "through" {
            self.all_layers()
        } else {
            (lo..=hi).fold(0, |m, k| m | (1 << k))
        };
        Some((kind, span))
    }

    /// Every copper layer between two named layers, inclusive (a via's span).
    pub fn span(&self, a: &str, b: &str) -> Option<LayerMask> {
        let (i, j) = (self.layer_index(a)?, self.layer_index(b)?);
        let (lo, hi) = (i.min(j), i.max(j));
        Some((lo..=hi).fold(0, |m, k| m | (1 << k)))
    }

    pub fn parse(graph: &Value) -> Result<Board, String> {
        let schema = text(graph, "schema_version");
        if schema != GRAPH_SCHEMA {
            return Err(format!(
                "board_graph schema_version must be {GRAPH_SCHEMA}, got {schema:?}"
            ));
        }
        let info = field(graph, "board", "board_graph")?;
        let types = info.get("copper_layer_types");
        let layers = field(info, "copper_layers", "board")?
            .as_array()
            .ok_or("board.copper_layers must be a list")?
            .iter()
            .map(|l| {
                let name = l.as_str().unwrap_or_default().to_string();
                let kind = match types.and_then(|t| t.get(&name)).and_then(Value::as_str) {
                    Some("power") | Some("mixed_plane") => LayerKind::Plane,
                    _ => LayerKind::Signal,
                };
                Layer { name, kind }
            })
            .collect::<Vec<_>>();
        if layers.is_empty() || layers.len() > 64 {
            return Err("board.copper_layers must list 1 to 64 copper layers".into());
        }
        let mut board = Board {
            source_sha256: graph
                .get("source")
                .map(|s| text(s, "sha256"))
                .unwrap_or_default(),
            layers,
            nets: vec![],
            footprints: vec![],
            pads: vec![],
            tracks: vec![],
            copper_text: vec![],
            vias: vec![],
            zones: vec![],
            keepouts: vec![],
            outline: Outline::default(),
        };
        let objects = field(graph, "objects", "board_graph")?;
        let list = |key: &str| {
            objects
                .get(key)
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
        };
        for n in list("nets") {
            board.nets.push((
                n.get("code").and_then(Value::as_i64).unwrap_or(0),
                text(&n, "name"),
            ));
        }
        for f in list("footprints") {
            let placed = f
                .get("placement_envelope")
                .and_then(|e| e.get("placed_geometry"));
            let courtyard = placed
                .and_then(|g| g.get("polygons"))
                .and_then(Value::as_array)
                .map(|polys| {
                    polys
                        .iter()
                        .map(|p| ring(Some(p), "courtyard"))
                        .collect::<Result<Vec<_>, _>>()
                })
                .transpose()?
                .unwrap_or_default();
            board.footprints.push(Footprint {
                id: text(&f, "object_id"),
                reference: text(&f, "reference"),
                courtyard,
            });
            for k in f
                .get("footprint_keepouts")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
            {
                let mut keepout = board.keepout(&k, "placed_outline")?;
                keepout.owner = Some(text(&f, "object_id"));
                board.keepouts.push(keepout);
            }
        }
        for p in list("pads") {
            board.pads.push(board.pad(&p)?);
        }
        for t in list("tracks") {
            let what = "track";
            let layer = board.layer_index(&text(&t, "layer"));
            let Some(layer) = layer else { continue };
            board.tracks.push(Track {
                id: text(&t, "object_id"),
                net: t.get("net").and_then(Value::as_i64).unwrap_or(0),
                layer,
                points: vec![
                    pt(field(&t, "start", what)?, what)?,
                    pt(field(&t, "end", what)?, what)?,
                ],
                width: mm_to_nm(num(&t, "width_mm", what)?),
                locked: t.get("locked").and_then(Value::as_bool).unwrap_or(false),
            });
        }
        for a in list("arcs") {
            let what = "arc";
            let Some(layer) = board.layer_index(&text(&a, "layer")) else {
                continue;
            };
            let (s, m, e) = (
                pt(field(&a, "start", what)?, what)?,
                pt(field(&a, "mid", what)?, what)?,
                pt(field(&a, "end", what)?, what)?,
            );
            board.tracks.push(Track {
                id: text(&a, "object_id"),
                net: a.get("net").and_then(Value::as_i64).unwrap_or(0),
                layer,
                points: arc_polyline(s, m, e, ARC_TOLERANCE_NM).unwrap_or_else(|| vec![s, e]),
                width: mm_to_nm(num(&a, "width_mm", what)?),
                locked: a.get("locked").and_then(Value::as_bool).unwrap_or(false),
            });
        }
        let text_layers = string_list(info.get("copper_text_layers"));
        let plotted_text = list("copper_text");
        for layer in &text_layers {
            if !plotted_text.iter().any(|item| item.get("layer").and_then(Value::as_str) == Some(layer)) {
                return Err(format!("missing plotted copper text for {layer}"));
            }
        }
        // The SVG coordinates and widths are rounded to 0.0001 mm by pcbnew.
        const PLOT_ROUNDING_NM: Nm = 100;
        for text in &plotted_text {
            let layer_name = self::text(text, "layer");
            let layer = board.layer_index(&layer_name)
                .ok_or_else(|| format!("copper text: unknown layer {layer_name}"))?;
            let paths = field(text, "paths", "copper text")?.as_array()
                .ok_or("copper text: paths must be a list")?;
            for path in paths {
                let stroke = num(path, "stroke_mm", "copper text")?;
                let points = field(path, "points", "copper text")?.as_array()
                    .ok_or("copper text: points must be a list")?
                    .iter().map(|p| pt(p, "copper text")).collect::<Result<Vec<_>, _>>()?;
                if stroke > 0.0 && points.len() >= 2 {
                    let radius = mm_to_nm(stroke / 2.0) + PLOT_ROUNDING_NM;
                    board.copper_text.extend(points.windows(2)
                        .map(|pair| (layer, Shape::capsule(pair[0], pair[1], radius))));
                } else if stroke == 0.0 && points.len() >= 3 {
                    let mut shape = Shape::polygon(points);
                    shape.radius = PLOT_ROUNDING_NM;
                    board.copper_text.push((layer, shape));
                } else {
                    return Err("copper text: invalid path".into());
                }
            }
        }
        for v in list("vias") {
            board.vias.push(board.via(&v)?);
        }
        for z in list("zones") {
            let names = string_list(z.get("layers"));
            board.zones.push(Zone {
                id: text(&z, "object_id"),
                teardrop: z.get("teardrop_type").is_some(),
                net: z.get("net").and_then(Value::as_i64).unwrap_or(0),
                layers: board.mask_of(&names),
                outline: ring(z.get("outline"), "zone")?,
                clearance: opt_len(&z, "clearance_mm").unwrap_or(0),
                min_thickness: opt_len(&z, "min_thickness_mm"),
                pad_connection: z
                    .get("pad_connection")
                    .and_then(Value::as_str)
                    .map(String::from),
                thermal_gap: opt_len(&z, "thermal_gap_mm"),
                thermal_bridge: opt_len(&z, "thermal_bridge_width_mm"),
            });
        }
        for k in list("keepouts") {
            board.keepouts.push(board.keepout(&k, "outline")?);
        }
        if let Some(geometry) = info.get("outline_geometry") {
            board.outline.outer = ring(geometry.get("outer"), "outline")?;
            for c in geometry
                .get("cutouts")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
            {
                board.outline.cutouts.push(ring(Some(&c), "cutout")?);
            }
            for c in geometry
                .get("circular_cutouts")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
            {
                let center = pt(field(&c, "center", "circular cutout")?, "circular cutout")?;
                let r = mm_to_nm(num(&c, "radius_mm", "circular cutout")?);
                board.outline.cutouts.push(circle_ring(center, r));
            }
        }
        Ok(board)
    }

    fn pad(&self, p: &Value) -> Result<Pad, String> {
        let what = "pad";
        let center = pt(field(p, "position", what)?, what)?;
        let size = field(p, "size", what)?;
        let (w, h) = (
            mm_to_nm(num(size, "x_mm", what)?),
            mm_to_nm(num(size, "y_mm", what)?),
        );
        let angle = p.get("rotation_deg").and_then(Value::as_f64).unwrap_or(0.0);
        let corner = match text(p, "shape").as_str() {
            "circle" | "oval" => w.min(h) / 2,
            "roundrect" => {
                let ratio = p
                    .get("roundrect_rratio")
                    .and_then(Value::as_f64)
                    .unwrap_or(0.0);
                (w.min(h) as f64 * ratio).round() as Nm
            }
            // rect, trapezoid, chamfered and custom (a box covering every primitive) stay square.
            _ => 0,
        };
        let shape = Shape::rounded_rect(center, w, h, angle, corner);
        let hole = match p.get("drill").filter(|d| d.is_object()) {
            Some(drill) => {
                let (dx, dy) = (
                    mm_to_nm(num(drill, "x_mm", "pad drill")?),
                    mm_to_nm(num(drill, "y_mm", "pad drill")?),
                );
                (dx > 0).then(|| Hole {
                    shape: Shape::rounded_rect(center, dx, dy.max(1), angle, dx.min(dy) / 2),
                })
            }
            None => None,
        };
        let pad_type = text(p, "pad_type");
        let plated = pad_type != "np_thru_hole";
        let layers = if plated {
            self.mask_of(&string_list(p.get("layers")))
        } else {
            0
        };
        Ok(Pad {
            id: text(p, "object_id"),
            reference: text(p, "reference"),
            number: text(p, "number"),
            footprint_id: text(p, "footprint_id"),
            net: p.get("net").and_then(Value::as_i64).unwrap_or(0),
            // A drilled pad with no copper layer listed still reaches every layer through its barrel.
            layers: if plated && layers == 0 && hole.is_some() {
                self.all_layers()
            } else {
                layers
            },
            center,
            shape,
            hole,
            plated,
            shape_name: text(p, "shape"),
            size: (w, h),
            angle_deg: angle,
            thru_hole: pad_type == "thru_hole",
            zone_connect: p
                .get("zone_connect")
                .and_then(Value::as_str)
                .map(String::from),
            thermal_gap: opt_len(p, "thermal_gap_mm"),
            thermal_bridge: opt_len(p, "thermal_bridge_width_mm"),
            thermal_angle_deg: p.get("thermal_bridge_angle_deg").and_then(Value::as_f64),
        })
    }

    fn via(&self, v: &Value) -> Result<Via, String> {
        let what = "via";
        let names = string_list(v.get("layers"));
        let layers = match names.as_slice() {
            [a, b] => self.span(a, b).unwrap_or_else(|| self.all_layers()),
            _ => self.all_layers(),
        };
        Ok(Via {
            id: text(v, "object_id"),
            net: v.get("net").and_then(Value::as_i64).unwrap_or(0),
            at: pt(field(v, "position", what)?, what)?,
            size: mm_to_nm(num(v, "size_mm", what)?),
            drill: mm_to_nm(num(v, "drill_mm", what)?),
            layers,
            locked: v.get("locked").and_then(Value::as_bool).unwrap_or(false),
        })
    }

    fn keepout(&self, k: &Value, outline_key: &str) -> Result<Keepout, String> {
        let forbid = k.get("forbid").cloned().unwrap_or(Value::Null);
        let flag = |name: &str| forbid.get(name).and_then(Value::as_bool).unwrap_or(false);
        Ok(Keepout {
            id: text(k, "object_id"),
            owner: None,
            layers: self.mask_of(&string_list(k.get("layers"))),
            outline: ring(k.get(outline_key), "keepout")?,
            forbid: Forbid {
                tracks: flag("tracks"),
                vias: flag("vias"),
                pads: flag("pads"),
                copperpour: flag("copperpour"),
            },
        })
    }

    pub fn net_name(&self, code: i64) -> &str {
        self.nets
            .iter()
            .find(|(c, _)| *c == code)
            .map(|(_, n)| n.as_str())
            .unwrap_or("")
    }
}

pub fn string_list(v: Option<&Value>) -> Vec<String> {
    v.and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default()
}

pub fn circle_ring(center: Pt, r: Nm) -> Vec<Pt> {
    let step = 2.0 * (1.0 - (ARC_TOLERANCE_NM as f64 / r.max(1) as f64).min(1.0)).acos();
    let n = ((std::f64::consts::TAU / step.max(1e-3)).ceil() as usize).clamp(8, 720);
    // Vertices on a circle slightly larger than r so the chords never cut into the circle.
    let rr = r as f64 / (std::f64::consts::PI / n as f64).cos();
    (0..n)
        .map(|i| {
            let a = std::f64::consts::TAU * i as f64 / n as f64;
            Pt::new(
                center.x + (rr * a.cos()).round() as Nm,
                center.y + (rr * a.sin()).round() as Nm,
            )
        })
        .collect()
}
