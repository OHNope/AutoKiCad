//! The kicad-auto routing engine.
//!
//! R1 foundation: the typed board model (`board`), the rule set (`rules`), nanometre geometry
//! (`geom`), board copper with its spatial index (`copper`), the legality oracle (`check`,
//! thermal spokes from `thermal`) and the session protocol (`proto`).  R2 single connection:
//! the search kernel (`search`), octilinear helpers (`octi`), one connection to a target set
//! with its clean-shape pre-solver (`lattice`) and the path optimiser with the style gate
//! (`finalize`).  R3 one net: components and join order (`topology`), pin-access reservation,
//! enclosure check and pin-field diagnosis (`escape`), the request and commit gate (`route`).
//! R4 cost model v2: routing roles, staged via prices, viscosity, layer direction, cross-layer
//! parallel and role interference (`cost`).  R5 many nets at once: PathFinder negotiation with
//! congestion hotspots (`negotiate`).  R6 differential pairs: fan-out per lane (`pair::fanout`),
//! coupled body (`pair::body`), skew tuning (`pair::tuning`), requests (`pair::request`)
//! in `pair`.  R7 the coarse planner for placement estimates (`coarse`); every routing method
//! lives here.  Meanders for skew and single-ended length tuning (`meander`, `tune`).  R8 deleted the old router; the read-only review methods are `routing-review`.

pub mod board;
pub mod channels;
pub mod check;
pub mod coarse;
pub mod copper;
pub mod cost;
pub mod escape;
pub mod explain;
pub mod finalize;
pub mod geom;
pub mod lattice;
pub mod meander;
pub mod negotiate;
pub mod octi;
pub mod pair;
pub mod proto;
pub mod route;
pub mod rules;
pub mod search;
pub mod thermal;
pub mod tune;
pub mod topology;
