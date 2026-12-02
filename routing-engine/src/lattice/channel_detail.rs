//! Detail an explicitly selected, ordered channel before the whole-window lattice search.
//! A missed waypoint discards the candidate. The planner's original search remains available.

use super::*;

impl Connection<'_> {
    /// Two octilinear elbows approximate a guide leg. Subdivide only where an elbow hits
    /// copper or would enter at an acute angle. Each accepted segment uses the live trace.
    fn channel_leg(&self, layer: usize, points: &mut Vec<Pt>, end: Pt) -> bool {
        let start = *points.last().unwrap();
        if self.deadline.passed() {
            return false;
        }
        let previous = points.iter().rev().nth(1).and_then(|&p| heading(p, start));
        let best = connectors(start, end, self.allow_diagonal)
            .into_iter()
            .filter_map(|path| {
                let bend = previous
                    .zip(first_heading(&path))
                    .map_or(0, |(a, b)| turn(a, b));
                (bend <= self.max_turn && self.trace.path_ok(layer, &path)).then_some((bend, path))
            })
            .min_by_key(|(bend, _)| *bend);
        if let Some((_, path)) = best {
            points.extend_from_slice(&path[1..]);
            return true;
        }
        if start.dist(end) <= self.grid as f64 {
            return false;
        }
        let middle = Pt::new((start.x + end.x) / 2, (start.y + end.y) / 2);
        if middle == start || middle == end {
            return false;
        }
        self.channel_leg(layer, points, middle) && self.channel_leg(layer, points, end)
    }

    pub(super) fn channel_shape(&self) -> Option<Found> {
        let mut guides = self.trace.cost.channel(self.trace.net)?.to_vec();
        if self.window.is_some() || (guides.len() > 1 && !self.allow_vias) {
            return None;
        }
        // Public guides round to four decimal millimetres. Rebind a selected endpoint
        // to exact copper on the source component, including its vias and track ends.
        let matches = |a: Pt, b: Pt| (a.x - b.x).abs() <= 50 && (a.y - b.y).abs() <= 50;
        let starts = self.start_points();
        let bind_start = |point: Pt, layer: usize| {
            starts
                .iter()
                .copied()
                .find(|(p, layers, _)| matches(*p, point) && layers & (1 << layer) != 0)
        };
        let first = guides.first()?;
        let (start, _, source) = if let Some(bound) = bind_start(first.points[0], first.layer) {
            bound
        } else {
            let last = guides.last()?;
            let bound = bind_start(*last.points.last()?, last.layer)?;
            guides.reverse();
            for guide in &mut guides {
                guide.points.reverse();
            }
            bound
        };
        guides[0].points[0] = start;
        let goal = guides.last()?;
        let target = self.targets.iter().position(|t| {
            t.is_point()
                && matches(t.a, *goal.points.last().unwrap())
                && t.layers & (1 << goal.layer) != 0
        })?;
        *guides.last_mut()?.points.last_mut()? = self.targets[target].a;
        let mut runs: Vec<Run> = vec![];
        let mut vias = vec![];
        let mut cost = 0;
        for (i, guide) in guides.iter().enumerate() {
            if !self.layers.contains(&guide.layer) {
                return None;
            }
            let start = guide.points[0];
            if i > 0 {
                let via_cost = self.trace.cost.of(self.trace.net).via(i - 1)?;
                let (_, layers) = self.trace.session.board.via_between(
                    self.via_type,
                    runs[i - 1].layer,
                    guide.layer,
                )?;
                let via = Copper {
                    kind: Kind::Via,
                    object_id: String::new(),
                    net: self.trace.net,
                    layers,
                    shape: Shape::circle(start, self.via.0 / 2),
                    hole: Some(Shape::circle(start, self.via.1 / 2)),
                    unplated: false,
                    floor: 0,
                };
                if self.trace.session.blocked(&via, self.trace.scene)
                    || vias
                        .iter()
                        .any(|earlier| self.trace.session.conflict(&via, earlier))
                {
                    return None;
                }
                vias.push(via);
                cost += via_cost
                    + self.trace.plane_via_cost(start, self.via.0, layers)
                    + crate::cost::reference_via_cost(
                        self.trace.cost,
                        self.trace.net,
                        start,
                        runs[i - 1].layer,
                        guide.layer,
                    )
                    + self
                        .trace
                        .shared
                        .map_or(0, |s| s.via(&self.trace, start, self.via.0, layers));
            }
            let mut points = vec![start];
            for &end in &guide.points[1..] {
                if !self.channel_leg(guide.layer, &mut points, end) {
                    return None;
                }
            }
            let points = simplify(&points);
            cost += self.trace.path_cost(guide.layer, &points);
            runs.push(Run {
                layer: guide.layer,
                points,
            });
        }
        Some(Found {
            runs,
            cost,
            shape: "local_channel",
            source,
            target,
            right_angles: 0,
            repaired_corners: 0,
        })
    }
}
