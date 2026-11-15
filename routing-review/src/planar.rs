//! Planar point/segment/arc predicates and pad outlines shared by connectivity, scoring and the
//! diff-pair review.

use std::f64::consts::TAU;

pub type Point = [f64; 2];

/// Orientation of `(p, q, r)`: the z component of `(q - p) x (r - p)`; zero when collinear.
pub fn orient(p: Point, q: Point, r: Point) -> f64 {
    (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
}

/// `_point_segment_distance` — distance from point to segment.
pub fn point_segment_distance(p: Point, start: Point, end: Point) -> f64 {
    let dx = end[0] - start[0];
    let dy = end[1] - start[1];
    let length_squared = dx * dx + dy * dy;
    if length_squared <= 1e-18 {
        return ((p[0] - start[0]).powi(2) + (p[1] - start[1]).powi(2)).sqrt();
    }
    let factor = (((p[0] - start[0]) * dx + (p[1] - start[1]) * dy) / length_squared).clamp(0.0, 1.0);
    ((p[0] - (start[0] + factor * dx)).powi(2) + (p[1] - (start[1] + factor * dy)).powi(2)).sqrt()
}

/// True when the point lies on the closed segment, within `tolerance`.
pub fn point_on_segment_tol(point: Point, start: Point, end: Point, tolerance: f64) -> bool {
    orient(start, end, point).abs() <= tolerance
        && start[0].min(end[0]) - tolerance <= point[0]
        && point[0] <= start[0].max(end[0]) + tolerance
        && start[1].min(end[1]) - tolerance <= point[1]
        && point[1] <= start[1].max(end[1]) + tolerance
}

/// True when the two closed segments share any point: a proper crossing, an endpoint touch or a
/// collinear overlap, with touches judged within `tolerance`.
pub fn segments_intersect_tol(a: Point, b: Point, c: Point, d: Point, tolerance: f64) -> bool {
    if orient(a, b, c) * orient(a, b, d) < 0.0 && orient(c, d, a) * orient(c, d, b) < 0.0 {
        return true;
    }
    point_on_segment_tol(c, a, b, tolerance)
        || point_on_segment_tol(d, a, b, tolerance)
        || point_on_segment_tol(a, c, d, tolerance)
        || point_on_segment_tol(b, c, d, tolerance)
}

/// Minimum distance between two closed segments; 0.0 when they touch or cross.
pub fn segment_segment_distance_tol(a: Point, b: Point, c: Point, d: Point, tolerance: f64) -> f64 {
    if segments_intersect_tol(a, b, c, d, tolerance) {
        return 0.0;
    }
    point_segment_distance(a, c, d)
        .min(point_segment_distance(b, c, d))
        .min(point_segment_distance(c, a, b))
        .min(point_segment_distance(d, a, b))
}

fn distance(p: Point, q: Point) -> f64 {
    (p[0] - q[0]).hypot(p[1] - q[1])
}

/// Counter-clockwise angle from `from` to `to`, in `[0, 2pi)`.
fn ccw_angle(from: f64, to: f64) -> f64 {
    (to - from).rem_euclid(TAU)
}

/// A circular arc: the points of the circle `center`/`radius` at angles `start ..= start + sweep`
/// (counter-clockwise in the math sense of the file frame, `sweep >= 0`).
#[derive(Clone, Copy, Debug)]
pub struct Arc {
    pub center: Point,
    pub radius: f64,
    pub start: f64,
    pub sweep: f64,
}

impl Arc {
    /// The arc from `start` through `mid` to `end`, as KiCad stores it; `None` when the three
    /// points are collinear, which is the straight piece `start -> end`.
    pub fn through(start: Point, mid: Point, end: Point) -> Option<Arc> {
        let d = 2.0 * orient(start, mid, end);
        if d.abs() <= 1e-12 {
            return None;
        }
        let sq = |p: Point| p[0] * p[0] + p[1] * p[1];
        let center = [
            (sq(start) * (mid[1] - end[1]) + sq(mid) * (end[1] - start[1]) + sq(end) * (start[1] - mid[1])) / d,
            (sq(start) * (end[0] - mid[0]) + sq(mid) * (start[0] - end[0]) + sq(end) * (mid[0] - start[0])) / d,
        ];
        let angle = |p: Point| (p[1] - center[1]).atan2(p[0] - center[0]);
        let (a0, am, a1) = (angle(start), angle(mid), angle(end));
        let sweep = ccw_angle(a0, a1);
        let (start_angle, sweep) =
            if ccw_angle(a0, am) <= sweep { (a0, sweep) } else { (a1, TAU - sweep) };
        Some(Arc { center, radius: distance(start, center), start: start_angle, sweep })
    }

    fn point_at(&self, angle: f64) -> Point {
        [self.center[0] + self.radius * angle.cos(), self.center[1] + self.radius * angle.sin()]
    }

    pub fn ends(&self) -> [Point; 2] {
        [self.point_at(self.start), self.point_at(self.start + self.sweep)]
    }

    fn spans(&self, angle: f64) -> bool {
        ccw_angle(self.start, angle) <= self.sweep + 1e-12
    }

    /// The arc's point in direction `direction` from its centre, if the sweep reaches it.
    fn radial_point(&self, direction: Point) -> Option<Point> {
        let angle = direction[1].atan2(direction[0]);
        self.spans(angle).then(|| self.point_at(angle))
    }

    /// The same arc moved to `center` and turned by `angle` radians.
    fn turned(&self, center: Point, angle: f64) -> Arc {
        Arc { center, start: self.start + angle, ..*self }
    }

    pub fn point_distance(&self, p: Point) -> f64 {
        let v = [p[0] - self.center[0], p[1] - self.center[1]];
        let from_center = v[0].hypot(v[1]);
        if from_center <= 1e-12 {
            return self.radius;
        }
        if self.spans(v[1].atan2(v[0])) {
            return (from_center - self.radius).abs();
        }
        let [a, b] = self.ends();
        distance(p, a).min(distance(p, b))
    }

    /// Distance to the closed segment `a -> b`; 0.0 when they touch or cross.
    pub fn segment_distance(&self, a: Point, b: Point) -> f64 {
        let d = [b[0] - a[0], b[1] - a[1]];
        let length = d[0].hypot(d[1]);
        if length <= 1e-12 {
            return self.point_distance(a);
        }
        // Crossings: |a + t d - center| = radius with t in [0, 1] at an angle the arc spans.
        let f = [a[0] - self.center[0], a[1] - self.center[1]];
        let (qa, qb, qc) = (
            d[0] * d[0] + d[1] * d[1],
            2.0 * (f[0] * d[0] + f[1] * d[1]),
            f[0] * f[0] + f[1] * f[1] - self.radius * self.radius,
        );
        let discriminant = qb * qb - 4.0 * qa * qc;
        if discriminant >= 0.0 {
            let root = discriminant.sqrt();
            for t in [(-qb - root) / (2.0 * qa), (-qb + root) / (2.0 * qa)] {
                if (0.0..=1.0).contains(&t) {
                    let at = [f[0] + t * d[0], f[1] + t * d[1]];
                    if self.spans(at[1].atan2(at[0])) {
                        return 0.0;
                    }
                }
            }
        }
        // Otherwise the nearest pair has an end of one of them, or is the arc point whose
        // tangent runs parallel to the segment.
        let normal = [-d[1] / length, d[0] / length];
        let [p, q] = self.ends();
        let mut best = self
            .point_distance(a)
            .min(self.point_distance(b))
            .min(point_segment_distance(p, a, b))
            .min(point_segment_distance(q, a, b));
        for sign in [1.0, -1.0] {
            if let Some(on_arc) = self.radial_point([sign * normal[0], sign * normal[1]]) {
                best = best.min(point_segment_distance(on_arc, a, b));
            }
        }
        best
    }

    /// Distance to another arc; 0.0 when they touch or cross.
    pub fn arc_distance(&self, other: &Arc) -> f64 {
        let between = [other.center[0] - self.center[0], other.center[1] - self.center[1]];
        let d = between[0].hypot(between[1]);
        if d > 1e-12 && d <= self.radius + other.radius && d >= (self.radius - other.radius).abs() {
            let along = (self.radius * self.radius - other.radius * other.radius + d * d) / (2.0 * d);
            let height = (self.radius * self.radius - along * along).max(0.0).sqrt();
            let u = [between[0] / d, between[1] / d];
            for sign in [1.0, -1.0] {
                let crossing = [
                    self.center[0] + along * u[0] - sign * height * u[1],
                    self.center[1] + along * u[1] + sign * height * u[0],
                ];
                let on = |arc: &Arc| arc.spans((crossing[1] - arc.center[1]).atan2(crossing[0] - arc.center[0]));
                if on(self) && on(other) {
                    return 0.0;
                }
            }
        }
        // Otherwise the nearest pair has an end of one of them, or lies on the line of centres.
        let [p, q] = self.ends();
        let [r, s] = other.ends();
        let mut best = other
            .point_distance(p)
            .min(other.point_distance(q))
            .min(self.point_distance(r))
            .min(self.point_distance(s));
        if d > 1e-12 {
            let u = [between[0] / d, between[1] / d];
            for mine in [1.0, -1.0] {
                for theirs in [1.0, -1.0] {
                    if let (Some(a), Some(b)) = (
                        self.radial_point([mine * u[0], mine * u[1]]),
                        other.radial_point([theirs * u[0], theirs * u[1]]),
                    ) {
                        best = best.min(distance(a, b));
                    }
                }
            }
        }
        best
    }
}

/// A conductor's centreline: a straight piece (a point for a via) or a circular arc.
#[derive(Clone, Copy, Debug)]
pub enum Path {
    Segment(Point, Point),
    Arc(Arc),
}

impl Path {
    /// Centreline-to-centreline distance; 0.0 when they touch or cross.
    pub fn distance(&self, other: &Path) -> f64 {
        match (self, other) {
            (Path::Segment(a, b), Path::Segment(c, d)) => segment_segment_distance_tol(*a, *b, *c, *d, 1e-9),
            (Path::Segment(a, b), Path::Arc(arc)) | (Path::Arc(arc), Path::Segment(a, b)) => {
                arc.segment_distance(*a, *b)
            }
            (Path::Arc(left), Path::Arc(right)) => left.arc_distance(right),
        }
    }
}

/// A pad's copper outline: a `2 half[0] x 2 half[1]` rectangle centred on `center` and turned by
/// `angle_deg`, grown on every side by `radius` (the rounded corners).  A circle is a point grown
/// by its radius, an oval a segment grown by half its width, a rect has no radius.
///
/// The angle turns the way KiCad turns a pad: counter-clockwise as drawn, so clockwise in the
/// y-down file frame.
#[derive(Clone, Copy, Debug)]
pub struct RoundRect {
    pub center: Point,
    pub half: [f64; 2],
    pub angle_deg: f64,
    pub radius: f64,
}

impl RoundRect {
    /// `p` in the outline's own frame, where the core rectangle is axis-aligned at the origin.
    fn local(&self, p: Point) -> Point {
        let (sin, cos) = self.angle_deg.to_radians().sin_cos();
        let (dx, dy) = (p[0] - self.center[0], p[1] - self.center[1]);
        [dx * cos - dy * sin, dx * sin + dy * cos]
    }

    fn core_contains(&self, p: Point) -> bool {
        p[0].abs() <= self.half[0] + 1e-12 && p[1].abs() <= self.half[1] + 1e-12
    }

    fn core_edges(&self) -> [(Point, Point); 4] {
        let [hx, hy] = self.half;
        [
            ([-hx, -hy], [hx, -hy]),
            ([hx, -hy], [hx, hy]),
            ([hx, hy], [-hx, hy]),
            ([-hx, hy], [-hx, -hy]),
        ]
    }

    /// Distance from the copper outline to `path`; 0.0 when the path touches or enters it.
    pub fn path_distance(&self, path: &Path) -> f64 {
        let core = match path {
            Path::Segment(a, b) => {
                let (a, b) = (self.local(*a), self.local(*b));
                if self.core_contains(a) || self.core_contains(b) {
                    0.0
                } else {
                    self.core_edges()
                        .iter()
                        .map(|(p, q)| segment_segment_distance_tol(a, b, *p, *q, 1e-9))
                        .fold(f64::INFINITY, f64::min)
                }
            }
            Path::Arc(arc) => {
                let local = arc.turned(self.local(arc.center), self.angle_deg.to_radians());
                if local.ends().iter().any(|end| self.core_contains(*end)) {
                    0.0
                } else {
                    self.core_edges()
                        .iter()
                        .map(|(p, q)| local.segment_distance(*p, *q))
                        .fold(f64::INFINITY, f64::min)
                }
            }
        };
        (core - self.radius).max(0.0)
    }
}

/// One piece of a pad's copper: a turned rounded rectangle, an arc grown by a radius (a custom
/// pad's arc primitive), or a filled polygon grown by a radius (a custom pad's polygon primitive).
#[derive(Clone, Debug)]
pub enum PadShape {
    Round(RoundRect),
    Stroke(Arc, f64),
    Polygon(Vec<Point>, f64),
}

/// Even-odd containment, boundary included.
pub fn point_in_polygon(p: Point, polygon: &[Point]) -> bool {
    let n = polygon.len();
    if n < 3 {
        return false;
    }
    let mut inside = false;
    for index in 0..n {
        let (a, b) = (polygon[index], polygon[(index + 1) % n]);
        if point_on_segment_tol(p, a, b, 1e-9) {
            return true;
        }
        if (a[1] > p[1]) != (b[1] > p[1]) {
            let crossing = (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0];
            if p[0] < crossing {
                inside = !inside;
            }
        }
    }
    inside
}

impl PadShape {
    /// Distance from this copper to `path`; 0.0 when the path touches or enters it.
    pub fn path_distance(&self, path: &Path) -> f64 {
        match self {
            PadShape::Round(outline) => outline.path_distance(path),
            PadShape::Stroke(arc, radius) => (Path::Arc(*arc).distance(path) - radius).max(0.0),
            PadShape::Polygon(points, radius) => {
                let ends = match path {
                    Path::Segment(a, b) => [*a, *b],
                    Path::Arc(arc) => arc.ends(),
                };
                if ends.iter().any(|end| point_in_polygon(*end, points)) {
                    return 0.0;
                }
                let n = points.len();
                let edge = (0..n)
                    .map(|index| Path::Segment(points[index], points[(index + 1) % n]).distance(path))
                    .fold(f64::INFINITY, f64::min);
                (edge - radius).max(0.0)
            }
        }
    }
}

/// How far a segment's direction may sit from an exact multiple of 45 degrees
/// and still count as octilinear. This is a *numerical* tolerance, not a style
/// allowance: emission rounds interior vertices to 1e-6 mm, which perturbs a
/// true 45-degree leg of length `L` by at most `atan(1e-6 / L)` — about 0.001
/// degrees on the shortest legs a router emits. Anything the eye or a DRC
/// would call an arbitrary angle is orders of magnitude outside it.
pub const OCTILINEAR_TOL_DEG: f64 = 0.05;

/// A segment shorter than this is a rounding artefact whose direction carries no
/// meaning; it is treated as octilinear rather than reported as a violation.
const DEGENERATE_SEG_MM: f64 = 1e-6;

/// True when `a -> b` runs along one of the eight lattice directions.
pub fn is_octilinear(a: [f64; 2], b: [f64; 2]) -> bool {
    let dx = b[0] - a[0];
    let dy = b[1] - a[1];
    if dx.hypot(dy) <= DEGENERATE_SEG_MM {
        return true;
    }
    let deg = dy.atan2(dx).to_degrees().rem_euclid(45.0);
    deg <= OCTILINEAR_TOL_DEG || 45.0 - deg <= OCTILINEAR_TOL_DEG
}
