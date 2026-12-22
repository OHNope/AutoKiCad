//! Copper items and the per-board spatial index every legality query goes through.
//!
//! A board's pads, tracks (arcs as chords), vias and blocking zones become `Copper` items:
//! a shape on a set of layers, a net, and the drilled hole when there is one.  Planned copper
//! (request operations, accepted-but-unapplied overlay copper) uses the same type, so one
//! clearance computation serves board-vs-plan and plan-vs-plan alike.

use crate::legality::board::{Board, LayerMask};
use crate::legality::geom::{BBox, Nm, Pt, Shape};
use std::collections::HashMap;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Pad,
    Track,
    Via,
    Zone,
    CopperText,
    /// A thermal spoke another net's copper must leave alone (`thermal`).
    Thermal,
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Kind::Pad => "pad",
            Kind::Track => "track",
            Kind::Via => "via",
            Kind::Zone => "zone",
            Kind::CopperText => "copper_text",
            Kind::Thermal => "thermal_spoke",
        }
    }
}

#[derive(Clone, Debug)]
pub struct Copper {
    pub kind: Kind,
    /// The board object id, or `operation:<i>` / `extra:<i>` for planned copper.
    pub object_id: String,
    pub net: i64,
    pub layers: LayerMask,
    pub shape: Shape,
    pub hole: Option<Shape>,
    /// A hole with no plating (NPTH): no net owns it, so hole clearance applies to every net.
    pub unplated: bool,
    /// The least clearance other nets keep from this item whatever their rules say (a thermal
    /// spoke's zone clearance), 0 for none.
    pub floor: Nm,
}

impl Copper {
    pub fn bbox(&self) -> BBox {
        let b = self.shape.bbox();
        match &self.hole {
            Some(h) => {
                let hb = h.bbox();
                BBox {
                    x0: b.x0.min(hb.x0),
                    y0: b.y0.min(hb.y0),
                    x1: b.x1.max(hb.x1),
                    y1: b.y1.max(hb.y1),
                }
            }
            None => b,
        }
    }
}

/// The board's own copper, one item per pad, track segment, via and (when they block) zone.
pub fn board_copper(board: &Board, zones_block: bool) -> Vec<Copper> {
    let mut items = vec![];
    for pad in &board.pads {
        items.push(Copper {
            kind: Kind::Pad,
            object_id: pad.id.clone(),
            net: pad.net,
            layers: pad.layers,
            shape: pad.shape.clone(),
            hole: pad.hole.as_ref().map(|h| h.shape.clone()),
            unplated: !pad.plated,
            floor: 0,
        });
    }
    for track in &board.tracks {
        for w in track.points.windows(2) {
            items.push(Copper {
                kind: Kind::Track,
                object_id: track.id.clone(),
                net: track.net,
                layers: 1 << track.layer,
                shape: Shape::capsule(w[0], w[1], track.width / 2),
                hole: None,
                unplated: false,
                floor: 0,
            });
        }
    }
    for via in &board.vias {
        items.push(Copper {
            kind: Kind::Via,
            object_id: via.id.clone(),
            net: via.net,
            layers: via.layers,
            shape: Shape::circle(via.at, via.size / 2),
            hole: Some(Shape::circle(via.at, via.drill / 2)),
            unplated: false,
            floor: 0,
        });
    }
    for (layer, shape) in &board.copper_text {
        items.push(Copper {
            kind: Kind::CopperText,
            object_id: format!("copper_text:{}", board.layers[*layer].name),
            net: 0,
            layers: 1 << layer,
            shape: shape.clone(),
            hole: None,
            unplated: false,
            floor: 0,
        });
    }
    if zones_block {
        for zone in &board.zones {
            if zone.outline.len() >= 3 {
                items.push(Copper {
                    kind: Kind::Zone,
                    object_id: zone.id.clone(),
                    net: zone.net,
                    layers: zone.layers,
                    shape: Shape::polygon(zone.outline.clone()),
                    hole: None,
                    unplated: false,
                    floor: 0,
                });
            }
        }
    }
    items
}

/// A uniform grid over item bounding boxes.
#[derive(Clone, Debug)]
pub struct GridIndex {
    cell: Nm,
    buckets: HashMap<(i64, i64), Vec<u32>>,
}

impl GridIndex {
    pub fn new(cell: Nm) -> GridIndex {
        GridIndex {
            cell: cell.max(1),
            buckets: HashMap::new(),
        }
    }

    fn cells(&self, b: &BBox) -> impl Iterator<Item = (i64, i64)> {
        let c = self.cell;
        let (x0, x1, y0, y1) = (
            b.x0.div_euclid(c),
            b.x1.div_euclid(c),
            b.y0.div_euclid(c),
            b.y1.div_euclid(c),
        );
        (x0..=x1).flat_map(move |x| (y0..=y1).map(move |y| (x, y)))
    }

    pub fn insert(&mut self, id: u32, b: BBox) {
        let cells: Vec<_> = self.cells(&b).collect();
        for key in cells {
            let bucket = self.buckets.entry(key).or_default();
            if bucket.last().is_none_or(|&last| last < id) {
                bucket.push(id);
            } else if let Err(slot) = bucket.binary_search(&id) {
                bucket.insert(slot, id);
            }
        }
    }

    /// Ids whose boxes may overlap `b`, ascending and without repeats.
    pub fn query(&self, b: &BBox) -> Vec<u32> {
        self.query_ids(b).collect()
    }

    pub(crate) fn query_ids(&self, b: &BBox) -> impl Iterator<Item = u32> + '_ {
        let mut buckets = self.cells(b).filter_map(|key| self.buckets.get(&key));
        let first = buckets.next().map(Vec::as_slice).unwrap_or(&[]);
        let mut borrowed = first;
        let mut merged = Vec::new();
        if let Some(second) = buckets.next() {
            merged.extend_from_slice(first);
            merged.extend_from_slice(second);
            for bucket in buckets {
                merged.extend_from_slice(bucket);
            }
            merged.sort_unstable();
            merged.dedup();
            borrowed = &[];
        }
        borrowed.iter().copied().chain(merged)
    }
}

/// The point of `shape`'s core closest to the origin of the board -- a stable place to report.
pub fn anchor(shape: &Shape) -> Pt {
    match &shape.core {
        crate::legality::geom::Core::Point(p) => *p,
        crate::legality::geom::Core::Segment(a, b) => Pt::new((a.x + b.x) / 2, (a.y + b.y) / 2),
        crate::legality::geom::Core::Polygon(poly) | crate::legality::geom::Core::Ring(poly) => poly[0],
    }
}
