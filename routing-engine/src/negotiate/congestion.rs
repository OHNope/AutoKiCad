//! Spatial occupancy and historical congestion prices for negotiated routing.

use super::{Params, Shared, BLOCK, HISTORY_CAP, HISTORY_FLOOR};
use crate::copper::{Copper, Kind};
use crate::finalize::Trace;
use crate::geom::{point_segment_dist, BBox, Core, Nm, Pt};
use std::collections::{BTreeSet, HashMap, HashSet};

pub(super) type Cell = (u8, i32, i32);

const SIDE: i32 = 8;
const TILE_AREA: usize = (SIDE * SIDE) as usize;

#[derive(Default)]
struct Usage {
    nets: Vec<i64>,
    history: f64,
}

fn tile_slot((layer, x, y): Cell) -> (Cell, usize) {
    (
        (layer, x.div_euclid(SIDE), y.div_euclid(SIDE)),
        (x.rem_euclid(SIDE) * SIDE + y.rem_euclid(SIDE)) as usize,
    )
}

/// Occupancy and history over the cell grid.
pub struct Congestion {
    pub(super) cell: Nm,
    layers: Vec<u8>,
    tiles: HashMap<Cell, Box<[Usage; TILE_AREA]>>,
    /// Blocks that ever held an occupant (a superset is fine: it only skips work).
    blocks: HashSet<(u8, i64, i64)>,
    stamped: HashMap<i64, Vec<Cell>>,
    /// Nets ever found in each overused cell, for hotspots.
    pub(super) contested: HashMap<Cell, BTreeSet<i64>>,
    pub(super) pres_fac: f64,
    hist_fac: f64,
}

/// The cells of `layer` whose centres lie within `r` of segment `a b`.
pub(super) fn cells_near(cell: Nm, a: Pt, b: Pt, r: Nm, mut f: impl FnMut(i32, i32)) {
    let (x0, x1) = (
        (a.x.min(b.x) - r).div_euclid(cell),
        (a.x.max(b.x) + r).div_euclid(cell),
    );
    let (y0, y1) = (
        (a.y.min(b.y) - r).div_euclid(cell),
        (a.y.max(b.y) + r).div_euclid(cell),
    );
    for ix in x0..=x1 {
        for iy in y0..=y1 {
            let c = Pt::new(ix * cell + cell / 2, iy * cell + cell / 2);
            if point_segment_dist(c, a, b) <= r as f64 {
                f(ix as i32, iy as i32);
            }
        }
    }
}

pub(super) fn core_ends(core: &Core) -> Option<(Pt, Pt)> {
    match core {
        Core::Point(p) => Some((*p, *p)),
        Core::Segment(a, b) => Some((*a, *b)),
        _ => None,
    }
}

pub(super) fn bits(mask: u64) -> impl Iterator<Item = u8> {
    (0..64u8).filter(move |l| mask & (1 << l) != 0)
}

impl Congestion {
    pub(super) fn new(cell: Nm, layers: Vec<u8>, p: &Params) -> Congestion {
        Congestion {
            cell,
            layers,
            tiles: HashMap::new(),
            blocks: HashSet::new(),
            stamped: HashMap::new(),
            contested: HashMap::new(),
            pres_fac: p.pres_fac,
            hist_fac: p.hist_fac,
        }
    }

    fn usage_mut(&mut self, cell: Cell) -> &mut Usage {
        let (key, slot) = tile_slot(cell);
        &mut self
            .tiles
            .entry(key)
            .or_insert_with(|| Box::new(std::array::from_fn(|_| Usage::default())))[slot]
    }

    fn cells(&self) -> impl Iterator<Item = (Cell, &Usage)> {
        self.tiles.iter().flat_map(|(&(l, bx, by), tile)| {
            tile.iter().enumerate().map(move |(i, usage)| {
                (
                    (l, bx * SIDE + i as i32 / SIDE, by * SIDE + i as i32 % SIDE),
                    usage,
                )
            })
        })
    }

    pub(super) fn history(&self) -> impl Iterator<Item = (Cell, f64)> + '_ {
        self.cells()
            .filter(|(_, u)| u.history > 0.0)
            .map(|(c, u)| (c, u.history))
    }

    pub(super) fn history_at(&self, cell: Cell) -> f64 {
        let (key, slot) = tile_slot(cell);
        self.tiles.get(&key).map_or(0.0, |tile| tile[slot].history)
    }

    pub(super) fn stamp(&mut self, net: i64, items: &[Copper], half_clearance: Nm) {
        let cell = self.cell;
        let mut mine = vec![];
        for item in items
            .iter()
            .filter(|c| matches!(c.kind, Kind::Track | Kind::Via))
        {
            let Some((a, b)) = core_ends(&item.shape.core) else {
                continue;
            };
            let r = item.shape.radius + half_clearance;
            let layers: Vec<u8> = bits(item.layers)
                .filter(|l| self.layers.contains(l))
                .collect();
            cells_near(cell, a, b, r, |ix, iy| {
                for &l in &layers {
                    mine.push((l, ix, iy));
                }
            });
            for &l in &layers {
                let bb = item.shape.bbox().inflate(half_clearance);
                for bx in bb.x0.div_euclid(BLOCK)..=bb.x1.div_euclid(BLOCK) {
                    for by in bb.y0.div_euclid(BLOCK)..=bb.y1.div_euclid(BLOCK) {
                        self.blocks.insert((l, bx, by));
                    }
                }
            }
        }
        mine.sort_unstable();
        mine.dedup();
        for &c in &mine {
            self.usage_mut(c).nets.push(net);
        }
        self.stamped.insert(net, mine);
    }

    pub(super) fn unstamp(&mut self, net: i64) {
        for c in self.stamped.remove(&net).unwrap_or_default() {
            self.usage_mut(c).nets.retain(|&n| n != net);
        }
    }

    /// Cells two or more nets occupy, in cell order, with their nets.
    pub(super) fn overused(&self) -> Vec<(Cell, Vec<i64>)> {
        let mut out: Vec<(Cell, Vec<i64>)> = self
            .cells()
            .filter(|(_, u)| u.nets.len() > 1)
            .map(|(c, u)| (c, u.nets.clone()))
            .collect();
        out.sort();
        out
    }

    /// End of a round: history grows on the overused cells; it decays only where no route of
    /// this round runs (a resource nobody priced), so a contest that shifts by a cell keeps its
    /// memory.
    pub(super) fn charge(&mut self, over: &[(Cell, Vec<i64>)]) {
        for (c, nets) in over {
            let h = &mut self.usage_mut(*c).history;
            *h = (*h + nets.len().saturating_sub(1).max(1) as f64).min(HISTORY_CAP);
            self.contested
                .entry(*c)
                .or_default()
                .extend(nets.iter().copied());
            let (l, ix, iy) = *c;
            self.blocks.insert((
                l,
                (ix as i64 * self.cell).div_euclid(BLOCK),
                (iy as i64 * self.cell).div_euclid(BLOCK),
            ));
        }
        for tile in self.tiles.values_mut() {
            for u in tile
                .iter_mut()
                .filter(|u| u.history > 0.0 && u.nets.is_empty())
            {
                u.history *= 0.9;
                if u.history < HISTORY_FLOOR {
                    u.history = 0.0;
                }
            }
        }
    }

    /// The most other nets and the most history among the cells within `r` of `q`.
    fn cross(&self, net: i64, layer: u8, q: Pt, r: Nm) -> (usize, f64) {
        let (mut occ, mut hist) = (0, 0.0f64);
        let cell = self.cell;
        let bounds = |v: Nm| {
            (
                ((v - r).div_euclid(cell)) as i32,
                ((v + r).div_euclid(cell)) as i32,
            )
        };
        let ((x0, x1), (y0, y1)) = (bounds(q.x), bounds(q.y));
        let radius_squared = (r as f64).powi(2);
        for tx in x0.div_euclid(SIDE)..=x1.div_euclid(SIDE) {
            for ty in y0.div_euclid(SIDE)..=y1.div_euclid(SIDE) {
                let Some(tile) = self.tiles.get(&(layer, tx, ty)) else {
                    continue;
                };
                let (ox, oy) = (tx * SIDE, ty * SIDE);
                for x in x0.max(ox)..=x1.min(ox + SIDE - 1) {
                    let dx = (x as Nm * cell + cell / 2 - q.x) as f64;
                    for y in y0.max(oy)..=y1.min(oy + SIDE - 1) {
                        let dy = (y as Nm * cell + cell / 2 - q.y) as f64;
                        if dx * dx + dy * dy <= radius_squared {
                            let u = &tile[((x - ox) * SIDE + y - oy) as usize];
                            occ = occ.max(u.nets.iter().filter(|&&n| n != net).count());
                            hist = hist.max(u.history);
                        }
                    }
                }
            }
        }
        (occ, hist)
    }

    fn quiet(&self, layer: u8, bb: BBox) -> bool {
        for bx in bb.x0.div_euclid(BLOCK)..=bb.x1.div_euclid(BLOCK) {
            for by in bb.y0.div_euclid(BLOCK)..=bb.y1.div_euclid(BLOCK) {
                if self.blocks.contains(&(layer, bx, by)) {
                    return false;
                }
            }
        }
        true
    }

    /// What congestion adds to a stretch of `len` on `layer` sampled at `samples`, of base price
    /// `base`.
    fn price(
        &self,
        net: i64,
        s: f64,
        layer: u8,
        samples: impl ExactSizeIterator<Item = Pt>,
        len: f64,
        base: f64,
        r: Nm,
    ) -> f64 {
        let w = len / samples.len() as f64;
        let b = base / samples.len() as f64;
        let mut extra = 0.0;
        for q in samples {
            let (occ, hist) = self.cross(net, layer, q, r);
            if occ == 0 && hist == 0.0 {
                continue;
            }
            let h = s * self.hist_fac * hist * w;
            extra += (b + h) * (1.0 + self.pres_fac * s * occ as f64) - b;
        }
        extra
    }
}

impl Shared<'_> {
    fn reach(trace: &Trace, radius: Nm) -> Nm {
        radius + trace.session.rules.net_clearance(trace.net) / 2
    }

    /// What congestion adds to segment `a b` of base price `base`.
    pub fn segment(&self, trace: &Trace, layer: usize, a: Pt, b: Pt, base: i64) -> i64 {
        let c = self.congestion;
        let r = Self::reach(trace, trace.half_width);
        let mut bb = BBox::empty();
        bb.add(a);
        bb.add(b);
        let len = a.dist(b);
        if len == 0.0 || c.quiet(layer as u8, bb.inflate(r)) {
            return 0;
        }
        let n = (len / c.cell as f64).ceil().max(1.0) as i64;
        let samples = (0..n as usize).map(|k| {
            let t = (2 * k + 1) as f64 / (2 * n) as f64;
            Pt::new(
                a.x + ((b.x - a.x) as f64 * t).round() as Nm,
                a.y + ((b.y - a.y) as f64 * t).round() as Nm,
            )
        });
        let s = trace.cost.of(trace.net).congestion;
        c.price(trace.net, s, layer as u8, samples, len, base as f64, r)
            .round() as i64
    }

    /// What congestion adds to a via of `size` at `p`, on every layer it occupies.
    pub fn via(&self, trace: &Trace, p: Pt, size: Nm, layers: u64) -> i64 {
        let c = self.congestion;
        let r = Self::reach(trace, size / 2);
        let s = trace.cost.of(trace.net).congestion;
        let d = size as f64;
        let bb = BBox {
            x0: p.x,
            y0: p.y,
            x1: p.x,
            y1: p.y,
        }
        .inflate(r);
        c.layers
            .iter()
            .filter(|&&l| layers & (1 << l) != 0 && !c.quiet(l, bb))
            .map(|&l| c.price(trace.net, s, l, std::iter::once(p), d, d, r))
            .sum::<f64>()
            .round() as i64
    }
}
