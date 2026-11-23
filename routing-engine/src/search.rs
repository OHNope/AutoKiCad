//! The search kernel: one A* over a pluggable state space, bounded by an expansion budget and a
//! required deadline.
//!
//! A `Space` says what a state is (lattice node, layer, heading, and later via count or a pair's
//! side), which moves leave it at what integer cost, and which states finish.  Ties break on
//! `f`, then the larger `g`, then insertion order, so a search never depends on hash order.
//! Running out of budget or time is never a geometric verdict: only `Stop::Exhausted` (every
//! reachable state expanded) says the space has no path.

use crate::proto::coded;
use crate::geom::{mm_to_nm, Nm};
use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::hash::Hash;
use std::time::{Duration, Instant};

/// The coarsest search pitch a request may ask for: no board is a metre across, and anything
/// wider would overflow lattice coordinates.
const MAX_GRID_MM: f64 = 1000.0;

/// A request's search pitch in nm: finite, positive, at most `MAX_GRID_MM` and at least 1 nm
/// once quantised (a pitch that rounds to zero would divide by zero in every lattice).
pub fn grid_nm(mm: f64, what: &str) -> Result<Nm, String> {
    if !(mm.is_finite() && mm > 0.0 && mm <= MAX_GRID_MM) {
        return Err(coded("invalid_grid", format!("{what} must be a positive pitch of at most {MAX_GRID_MM} mm, got {mm}")));
    }
    let nm = mm_to_nm(mm);
    if nm < 1 {
        return Err(coded("invalid_grid", format!("{what} must be at least 1 nm, got {mm} mm")));
    }
    Ok(nm)
}

/// A request's expansion budget: a positive whole number of expansions.
pub fn expansion_budget(count: f64, what: &str) -> Result<usize, String> {
    if !(count.is_finite() && count >= 1.0 && count.fract() == 0.0) {
        return Err(coded("invalid_budget", format!("{what} must be a positive whole number, got {count}")));
    }
    Ok(count as usize)
}

/// The fewest expansions a scaled budget gives a connection (the old fixed default).
const SCALED_FLOOR: usize = 250_000;
/// Expansions a scaled budget gives per grid step of a connection's straight-line length: the
/// C-109J rerun (2026-11) needed about 2M for 30-40 mm lines on a 0.1 mm grid, where 250k
/// covered the short ones.
const SCALED_PER_STEP: f64 = 5_000.0;

/// The per-connection expansion budget of a request: the caller's `max_expansions`, else
/// (`Scaled`) the connection's straight-line length in grid steps times `SCALED_PER_STEP`,
/// never below `SCALED_FLOOR`.  The one place the default budget is decided.
#[derive(Clone, Copy, Debug)]
pub enum Budget {
    Fixed(usize),
    Scaled,
}

impl Budget {
    /// `max_expansions` as a request states it: absent or null scales, else a positive whole
    /// number.
    pub fn parse(v: Option<&serde_json::Value>, what: &str) -> Result<Budget, String> {
        match v {
            None | Some(serde_json::Value::Null) => Ok(Budget::Scaled),
            Some(x) => {
                let n = x.as_f64().ok_or_else(|| coded("invalid_budget", format!("{what} must be a positive whole number, got {x}")))?;
                expansion_budget(n, what).map(Budget::Fixed)
            }
        }
    }

    /// The budget of one connection `span` long (nm, straight line) searched on `grid`.
    pub fn of(self, span: f64, grid: Nm) -> usize {
        match self {
            Budget::Fixed(n) => n,
            Budget::Scaled => SCALED_FLOOR.max((SCALED_PER_STEP * span / grid.max(1) as f64) as usize),
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Deadline {
    end: Instant,
}

impl Deadline {
    /// `ms` milliseconds from now, as a request states it: finite, positive and within the
    /// clock's range.
    pub fn after_ms(ms: f64, what: &str) -> Result<Deadline, String> {
        if !(ms.is_finite() && ms > 0.0) {
            return Err(coded("invalid_deadline", format!("{what} must be a positive number of milliseconds, got {ms}")));
        }
        Duration::try_from_secs_f64(ms / 1e3)
            .ok()
            .and_then(|span| Instant::now().checked_add(span))
            .map(|end| Deadline { end })
            .ok_or_else(|| coded("invalid_deadline", format!("{what} is beyond the clock's range, got {ms}")))
    }

    pub fn passed(&self) -> bool {
        Instant::now() >= self.end
    }

    /// One unit's share of what is left, `parts` units still to run: now plus the time left
    /// over `parts`, never past this deadline.  Asked again for the next unit, it hands that
    /// unit what this one left unspent.
    pub fn share(&self, parts: usize) -> Deadline {
        let now = Instant::now();
        let left = self.end.saturating_duration_since(now);
        Deadline { end: (now + left / parts.max(1) as u32).min(self.end) }
    }

    pub fn remaining_ms(&self) -> u64 {
        self.end
            .saturating_duration_since(Instant::now())
            .as_millis() as u64
    }
}

pub trait Space {
    type State: Copy + Eq + Hash;
    /// Append every move out of `s` as `(next, cost >= 0)`.
    fn successors(&mut self, s: Self::State, out: &mut Vec<(Self::State, i64)>);
    /// A lower bound of the remaining cost (0 is always admissible).
    fn heuristic(&self, s: Self::State) -> i64;
    fn is_goal(&self, s: Self::State) -> bool;
    /// Whether an expanded state is expanded again when a cheaper way to it turns up.  With a
    /// weighted heuristic that can re-expand whole regions; a large space (a pair's body) gives
    /// it up for the first way found.
    fn reopen(&self) -> bool {
        true
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stop {
    Found,
    /// Every reachable state was expanded: no path in this space.
    Exhausted,
    Budget,
    Deadline,
}

impl Stop {
    pub fn name(self) -> &'static str {
        match self {
            Stop::Found => "found",
            Stop::Exhausted => "exhausted",
            Stop::Budget => "budget",
            Stop::Deadline => "deadline",
        }
    }
}

pub struct Outcome<S> {
    pub stop: Stop,
    /// Start to goal, inclusive (empty unless found).
    pub path: Vec<S>,
    pub cost: i64,
    pub expanded: usize,
}

/// Deadline checks are this many expansions apart.
const CLOCK_EVERY: usize = 256;

pub fn astar<P: Space>(
    space: &mut P,
    starts: &[(P::State, i64)],
    budget: usize,
    deadline: Deadline,
) -> Outcome<P::State> {
    // Every pushed state, its parent's index, and per state its best g and live index.
    let mut states: Vec<P::State> = vec![];
    let mut parents: Vec<Option<usize>> = vec![];
    let mut best: HashMap<P::State, (i64, usize)> = HashMap::new();
    let mut open: BinaryHeap<Reverse<(i64, Reverse<i64>, usize)>> = BinaryHeap::new();
    for &(s, g) in starts {
        if best.get(&s).is_some_and(|b| b.0 <= g) {
            continue;
        }
        let id = states.len();
        states.push(s);
        parents.push(None);
        best.insert(s, (g, id));
        open.push(Reverse((g + space.heuristic(s), Reverse(g), id)));
    }
    let mut expanded = 0;
    let mut moves = vec![];
    let reopen = space.reopen();
    let mut closed: HashSet<P::State> = HashSet::new();
    while let Some(Reverse((_, Reverse(g), id))) = open.pop() {
        let s = states[id];
        if best.get(&s).is_none_or(|b| b.1 != id) {
            continue; // superseded entry
        }
        if space.is_goal(s) {
            let mut path = vec![s];
            let mut at = parents[id];
            while let Some(p) = at {
                path.push(states[p]);
                at = parents[p];
            }
            path.reverse();
            return Outcome {
                stop: Stop::Found,
                path,
                cost: g,
                expanded,
            };
        }
        if !reopen && !closed.insert(s) {
            continue;
        }
        expanded += 1;
        if expanded > budget {
            return Outcome {
                stop: Stop::Budget,
                path: vec![],
                cost: 0,
                expanded,
            };
        }
        if expanded % CLOCK_EVERY == 0 && deadline.passed() {
            return Outcome {
                stop: Stop::Deadline,
                path: vec![],
                cost: 0,
                expanded,
            };
        }
        moves.clear();
        space.successors(s, &mut moves);
        for &(next, cost) in &moves {
            let ng = g + cost;
            if (!reopen && closed.contains(&next)) || best.get(&next).is_some_and(|b| b.0 <= ng) {
                continue;
            }
            let nid = states.len();
            states.push(next);
            parents.push(Some(id));
            best.insert(next, (ng, nid));
            open.push(Reverse((ng + space.heuristic(next), Reverse(ng), nid)));
        }
    }
    Outcome {
        stop: Stop::Exhausted,
        path: vec![],
        cost: 0,
        expanded,
    }
}
