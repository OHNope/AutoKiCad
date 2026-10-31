//! Planar geometry in integer nanometres (KiCad's internal unit).
//!
//! Coordinates are `i64` nm; millimetres exist only at the protocol boundary (`mm_to_nm`,
//! `nm_to_mm`).  Orientation tests are exact (`i128`); distances are `f64` nm computed from
//! exact integer differences, so a distance is off by far less than a nanometre.
//!
//! Every copper or keep-out shape is a *core* (point, segment or polygon) inflated by a radius:
//! a track is a segment with half its width, a via a point with its radius, a rounded
//! rectangle the rectangle shrunk by its corner radius plus that radius.  The distance between
//! two shapes is the distance between their cores minus both radii (0 when they overlap) --
//! KiCad's own clearance distance, rounded corners included.

pub type Nm = i64;

pub const NM_PER_MM: f64 = 1_000_000.0;

pub fn mm_to_nm(mm: f64) -> Nm {
    (mm * NM_PER_MM).round() as Nm
}

pub fn nm_to_mm(nm: Nm) -> f64 {
    nm as f64 / NM_PER_MM
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Pt {
    pub x: Nm,
    pub y: Nm,
}

impl Pt {
    pub const fn new(x: Nm, y: Nm) -> Pt {
        Pt { x, y }
    }

    pub fn from_mm(x: f64, y: f64) -> Pt {
        Pt::new(mm_to_nm(x), mm_to_nm(y))
    }

    pub fn dist(self, other: Pt) -> f64 {
        ((self.x - other.x) as f64).hypot((self.y - other.y) as f64)
    }
}

/// Exact orientation of `(p, q, r)`: positive when `r` is counter-clockwise of `p -> q` in a
/// y-up frame (clockwise on screen, where KiCad's y points down).
pub fn orient(p: Pt, q: Pt, r: Pt) -> i128 {
    (q.x - p.x) as i128 * (r.y - p.y) as i128 - (q.y - p.y) as i128 * (r.x - p.x) as i128
}

fn on_segment_bbox(p: Pt, a: Pt, b: Pt) -> bool {
    a.x.min(b.x) <= p.x && p.x <= a.x.max(b.x) && a.y.min(b.y) <= p.y && p.y <= a.y.max(b.y)
}

/// Whether the closed segments `ab` and `cd` share a point (exact).
pub fn segments_intersect(a: Pt, b: Pt, c: Pt, d: Pt) -> bool {
    let (o1, o2, o3, o4) = (
        orient(a, b, c),
        orient(a, b, d),
        orient(c, d, a),
        orient(c, d, b),
    );
    if ((o1 > 0 && o2 < 0) || (o1 < 0 && o2 > 0)) && ((o3 > 0 && o4 < 0) || (o3 < 0 && o4 > 0)) {
        return true;
    }
    (o1 == 0 && on_segment_bbox(c, a, b))
        || (o2 == 0 && on_segment_bbox(d, a, b))
        || (o3 == 0 && on_segment_bbox(a, c, d))
        || (o4 == 0 && on_segment_bbox(b, c, d))
}

pub fn point_segment_dist(p: Pt, a: Pt, b: Pt) -> f64 {
    let (dx, dy) = ((b.x - a.x) as f64, (b.y - a.y) as f64);
    let (px, py) = ((p.x - a.x) as f64, (p.y - a.y) as f64);
    let len2 = dx * dx + dy * dy;
    if len2 == 0.0 {
        return px.hypot(py);
    }
    let t = ((px * dx + py * dy) / len2).clamp(0.0, 1.0);
    (px - t * dx).hypot(py - t * dy)
}

pub fn segment_segment_dist(a: Pt, b: Pt, c: Pt, d: Pt) -> f64 {
    if segments_intersect(a, b, c, d) {
        return 0.0;
    }
    point_segment_dist(a, c, d)
        .min(point_segment_dist(b, c, d))
        .min(point_segment_dist(c, a, b))
        .min(point_segment_dist(d, a, b))
}

/// Even-odd containment; a point on the boundary counts as inside.
pub fn point_in_polygon(p: Pt, poly: &[Pt]) -> bool {
    let n = poly.len();
    if n < 3 {
        return false;
    }
    let mut inside = false;
    for i in 0..n {
        let (a, b) = (poly[i], poly[(i + 1) % n]);
        if orient(a, b, p) == 0 && on_segment_bbox(p, a, b) {
            return true;
        }
        if (a.y > p.y) != (b.y > p.y) {
            // x of the edge at p.y, compared exactly: p.x < a.x + (p.y - a.y) * dx / dy
            let lhs = (p.x - a.x) as i128 * (b.y - a.y) as i128;
            let rhs = (p.y - a.y) as i128 * (b.x - a.x) as i128;
            let left = if b.y > a.y { lhs < rhs } else { lhs > rhs };
            if left {
                inside = !inside;
            }
        }
    }
    inside
}

/// The non-inflated part of a shape.
#[derive(Clone, Debug)]
pub enum Core {
    Point(Pt),
    Segment(Pt, Pt),
    /// A simple polygon (closed ring, no repeated last vertex), filled.
    Polygon(Vec<Pt>),
    /// The same closed ring without its interior: a polygon's boundary.
    Ring(Vec<Pt>),
}

impl Core {
    fn edges(&self) -> Vec<(Pt, Pt)> {
        match self {
            Core::Point(p) => vec![(*p, *p)],
            Core::Segment(a, b) => vec![(*a, *b)],
            Core::Polygon(poly) | Core::Ring(poly) => (0..poly.len())
                .map(|i| (poly[i], poly[(i + 1) % poly.len()]))
                .collect(),
        }
    }

    fn any_point(&self) -> Pt {
        match self {
            Core::Point(p) | Core::Segment(p, _) => *p,
            Core::Polygon(poly) | Core::Ring(poly) => poly[0],
        }
    }

    fn contains(&self, p: Pt) -> bool {
        matches!(self, Core::Polygon(poly) if point_in_polygon(p, poly))
    }

    pub fn bbox(&self) -> BBox {
        let mut b = BBox::empty();
        match self {
            Core::Point(p) => b.add(*p),
            Core::Segment(p, q) => {
                b.add(*p);
                b.add(*q);
            }
            Core::Polygon(poly) | Core::Ring(poly) => poly.iter().for_each(|p| b.add(*p)),
        }
        b
    }
}

/// Distance between two cores, 0 when they touch or one contains the other.
pub fn core_dist(a: &Core, b: &Core) -> f64 {
    if a.contains(b.any_point()) || b.contains(a.any_point()) {
        return 0.0;
    }
    let mut best = f64::INFINITY;
    for (p, q) in a.edges() {
        for (r, s) in b.edges() {
            best = best.min(segment_segment_dist(p, q, r, s));
            if best == 0.0 {
                return 0.0;
            }
        }
    }
    best
}

/// A core inflated by `radius` nm.
#[derive(Clone, Debug)]
pub struct Shape {
    pub core: Core,
    pub radius: Nm,
}

impl Shape {
    pub fn circle(center: Pt, radius: Nm) -> Shape {
        Shape {
            core: Core::Point(center),
            radius,
        }
    }

    pub fn capsule(a: Pt, b: Pt, radius: Nm) -> Shape {
        Shape {
            core: Core::Segment(a, b),
            radius,
        }
    }

    pub fn polygon(points: Vec<Pt>) -> Shape {
        Shape {
            core: Core::Polygon(points),
            radius: 0,
        }
    }

    /// A rectangle `w x h` centred on `center`, turned `angle_deg` the way KiCad turns a pad
    /// (counter-clockwise on screen), with corners rounded to `corner` nm.
    pub fn rounded_rect(center: Pt, w: Nm, h: Nm, angle_deg: f64, corner: Nm) -> Shape {
        let corner = corner.clamp(0, w.min(h) / 2);
        let (hx, hy) = ((w / 2 - corner) as f64, (h / 2 - corner) as f64);
        let pts = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
            .iter()
            .map(|&(x, y)| rotate(center, x, y, angle_deg))
            .collect::<Vec<_>>();
        let core = if hx <= 0.0 && hy <= 0.0 {
            Core::Point(center)
        } else if hx <= 0.0 || hy <= 0.0 {
            // Fully rounded in one direction: an oval (capsule) along the long axis.
            if hx <= 0.0 {
                Core::Segment(
                    rotate(center, 0.0, -hy, angle_deg),
                    rotate(center, 0.0, hy, angle_deg),
                )
            } else {
                Core::Segment(
                    rotate(center, -hx, 0.0, angle_deg),
                    rotate(center, hx, 0.0, angle_deg),
                )
            }
        } else {
            Core::Polygon(pts)
        };
        Shape {
            core,
            radius: corner,
        }
    }

    pub fn bbox(&self) -> BBox {
        self.core.bbox().inflate(self.radius)
    }

    /// Edge-to-edge distance in nm (0 when the shapes overlap).
    pub fn dist(&self, other: &Shape) -> f64 {
        (core_dist(&self.core, &other.core) - self.radius as f64 - other.radius as f64).max(0.0)
    }
}

/// `(x, y)` relative to `center`, turned `angle_deg` counter-clockwise on screen (y down).
pub fn rotate(center: Pt, x: f64, y: f64, angle_deg: f64) -> Pt {
    let (s, c) = (-angle_deg).to_radians().sin_cos();
    Pt::new(
        center.x + (x * c - y * s).round() as Nm,
        center.y + (x * s + y * c).round() as Nm,
    )
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BBox {
    pub x0: Nm,
    pub y0: Nm,
    pub x1: Nm,
    pub y1: Nm,
}

impl BBox {
    pub fn empty() -> BBox {
        BBox {
            x0: Nm::MAX,
            y0: Nm::MAX,
            x1: Nm::MIN,
            y1: Nm::MIN,
        }
    }

    pub fn add(&mut self, p: Pt) {
        self.x0 = self.x0.min(p.x);
        self.y0 = self.y0.min(p.y);
        self.x1 = self.x1.max(p.x);
        self.y1 = self.y1.max(p.y);
    }

    pub fn inflate(self, by: Nm) -> BBox {
        BBox {
            x0: self.x0 - by,
            y0: self.y0 - by,
            x1: self.x1 + by,
            y1: self.y1 + by,
        }
    }

    pub fn overlaps(&self, other: &BBox) -> bool {
        self.x0 <= other.x1 && other.x0 <= self.x1 && self.y0 <= other.y1 && other.y0 <= self.y1
    }
}

/// An arc through `start`, `mid`, `end` as chords whose sagitta stays under `tolerance` nm;
/// `None` when the three points are collinear (a straight track).
pub fn arc_polyline(start: Pt, mid: Pt, end: Pt, tolerance: Nm) -> Option<Vec<Pt>> {
    let (ax, ay, bx, by, cx, cy) = (
        start.x as f64,
        start.y as f64,
        mid.x as f64,
        mid.y as f64,
        end.x as f64,
        end.y as f64,
    );
    let d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by));
    if d.abs() < 1e-6 {
        return None;
    }
    let ux = ((ax * ax + ay * ay) * (by - cy)
        + (bx * bx + by * by) * (cy - ay)
        + (cx * cx + cy * cy) * (ay - by))
        / d;
    let uy = ((ax * ax + ay * ay) * (cx - bx)
        + (bx * bx + by * by) * (ax - cx)
        + (cx * cx + cy * cy) * (bx - ax))
        / d;
    let r = (ax - ux).hypot(ay - uy);
    let angle = |x: f64, y: f64| (y - uy).atan2(x - ux);
    let (a0, a1, a2) = (angle(ax, ay), angle(bx, by), angle(cx, cy));
    // Sweep from start to end through mid.
    let tau = std::f64::consts::TAU;
    let norm = |a: f64| a.rem_euclid(tau);
    let ccw = norm(a1 - a0) <= norm(a2 - a0);
    let sweep = if ccw { norm(a2 - a0) } else { -norm(a0 - a2) };
    let step = 2.0 * (1.0 - (tolerance.max(1) as f64 / r).min(1.0)).acos();
    let n = ((sweep.abs() / step.max(1e-6)).ceil() as usize).clamp(1, 512);
    Some(
        (0..=n)
            .map(|i| {
                if i == 0 {
                    return start;
                }
                if i == n {
                    return end;
                }
                let a = a0 + sweep * i as f64 / n as f64;
                Pt::new(
                    (ux + r * a.cos()).round() as Nm,
                    (uy + r * a.sin()).round() as Nm,
                )
            })
            .collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rounded_corner_distance_is_euclidean() {
        // A 1 x 1 mm rect with 0.25 mm corners; a point 0.5 mm diagonally beyond the corner
        // of the bounding box is further than 0.5 mm from the rounded copper.
        let rect = Shape::rounded_rect(Pt::new(0, 0), 1_000_000, 1_000_000, 0.0, 250_000);
        let probe = Shape::circle(Pt::new(853_553, 853_553), 0);
        let expected = (853_553f64 - 250_000.0).hypot(853_553.0 - 250_000.0) - 250_000.0;
        assert!((rect.dist(&probe) - expected).abs() < 2.0);
    }
}
