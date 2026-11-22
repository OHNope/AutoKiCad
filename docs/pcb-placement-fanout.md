# PCB placement fan-out feasibility precheck

[中文](pcb-placement-fanout.zh-CN.md)

> Ownership: the copper-free placement check of the placement stage (`skills/pcb-generation/references/placement.md`); implemented in
> `kicad_auto_mcp/pcb/pcb_placement_fanout.py` and called by the placement gate of `validate_placement`.

## Why it is needed

The placement gate (`validate_placement`) originally answered only "are there courtyard overlaps, is
everything inside the board, are the hard constraints satisfied". It had a blind spot: **it never asked
whether a fine-pitch pin can actually escape from its own footprint**. Take a USB-C receptacle with 16
signal/power pins in a single row at 0.5 mm pitch and only about 0.5 mm from the right side of the pin
row to the right edge of the courtyard: under 0.2 mm track / 0.2 mm clearance rules the pins cannot be
brought out at all, yet it is legal on every placement predicate, `passed=true, blocking=0`. By the
routing stage, A\* hits the wall on the source pin at `expanded=1` with `failure_kind=geometry`, and by
then components can no longer be moved.

This precheck moves the problem forward to placement: for each pin of each multi-pad net it makes only
a **local geometry** judgement (no full route, no A\*) of whether at least one geometrically feasible
escape direction exists. If none does, the placement gate issues a blocking finding with footprint +
net + direction + numbers, so the placement stage can decide to move, swap the part or relax the
rules.

## Algorithm (per pin, local geometry only)

For pin P (belonging to footprint F, in board coordinates):

1. **Pin-field channel** (`cause="pin_field"`, the main criterion):
   - Collect every other-net pad in F (including different-net pins of the same footprint and
     mounting/locating pads) as obstacles;
   - Compute the "valid track centerline interval": the centerline must fall within P's own pad span
     and keep `clearance` from each neighbor above and below (with `track_width/2` already accounted
     for). `vertical_channel = hi - lo` is the vertical channel available for horizontal escape, and
     `horizontal_channel` is symmetric;
   - The "straight-ahead gap" in each direction = the distance from P's edge to the edge of the
     nearest other-net pad of the same footprint in that direction;
   - A direction is open when `gap ≥ track_width + clearance` and the vertical/horizontal channel is
     `≥ 0` (tolerance `CHANNEL_TOLERANCE_MM`). The channel already has `track_width/2 + clearance`
     deducted, so it is sealed only when the channel is empty; the old implementation compared it
     against `track_width + clearance` again, a double deduction that misjudged every 0.5 mm pitch
     connector as sealed (retro sc035hgs A6).
2. **Own envelope band** (informational field `envelope_min_band_mm`): the distance from P's edge to
   F's own envelope boundary minus `track_width + 2*clearance`, taking the minimum over the four
   directions. **On its own it does not seal a direction**: the router does not treat the target
   footprint's own courtyard as an obstacle, and a sparse 0603 whose courtyard hugs its pads is
   routable.
3. **External blocking** (`pcb_placement_access`, judged per copper layer of P): another footprint's
   envelope (only on the side it occupies; a B-side SMD part does not block F-side escape), other-net
   copper on P's layer (pad / track / via), routing keepouts, and the board edge. A direction is sealed
   when the straight-ahead distance is less than the width needed to turn: `track_width + 2*clearance`,
   or `track_width + clearance + edge_clearance` for the board edge (Board Setup
   `min_copper_edge_clearance`). If straight ahead is wide enough but, after turning in, both sides are
   blocked by copper or the board edge within `ACCESS_REACH_MM`, it is sealed as well (a pocket;
   envelopes do not take part in the pocket judgement). `cause` is `foreign_envelope` /
   `foreign_copper` / `keepout` / `board_edge`.
4. **Reachability under minimum rules** (when the gate passes project floors): a class-A seal is
   rechecked with Board Setup `min_track_width`, and a fan-out via site is searched within 1 mm
   (Default netclass via, copper clearance, hole-to-hole clearance, board edge, via keepout, not on a
   pad, reachable by a short track). Only when neither exists is it a blocking `pad_access_closed`,
   listing the blockers; otherwise it is informational, with `access` explaining how it gets out.
5. **Fine-pitch double-row fields** (`field_findings`, `pin_field_escape_capacity`): a pad in a row
   that is sealed on both sides by the pin field and also sealed on the outside by the board edge or
   external blocking can only escape into the channel between the two rows. Channel capacity = via
   sites in the channel (via diameter + clearance determine the number of columns, and
   `max(diameter + clearance, drill + hole_to_hole)` determines the pitch) + the number of tracks that
   can leave at the two ends; when the channel cannot fit "one column of vias + one track", a track
   leaving through a port occupies the whole stretch of channel up to that port. Demand > the maximum
   capacity over any allocation (an optimistic upper bound) proves escape impossible: blocking.
6. **Via tiers** (profile `via_tiers`): when steps 4 and 5 are blocking with the standard via (Default
   netclass), they are recomputed with the fine via the profile has pre-approved. Pads/fields that a
   fine via opens are non-blocking (`via_tier: "fine"`), and their nets, pads and reasons go into
   `via_tier_assignment.fine_via_nets` with `source: "gate_required"`. If the fine via still does not
   work it is blocking, and the finding carries `user_decision_required` and `options` (smaller via at
   extra cost / change the connector / change placement); when the profile has no fine via,
   `fine_via.configured: false`. The tool never goes below the fine via on its own.
   The user may also elect the fine via for one footprint or a list of nets the gate does not require.
   Only after they say so in the conversation, `confirm_pcb_fine_via_use` records it in
   `<project>/.kicad-auto/confirmations/pcb-fine-via-use/` with their words verbatim, bound to the
   profile's fine via and to every affected footprint's reference, library id and pad geometry
   fingerprint; a swap invalidates it (`invalidated_fine_via_confirmations`). Its nets join
   `fine_via_nets` with `source: "user_elected"` (`gate_required` / `user_elected` list the names), and
   pcb-review lists them as a residual risk. An election never unblocks a field the fine via cannot
   escape.
   `assign_fine_vias` writes both kinds as a `kicad_auto_fine_via` rule in the candidate `.kicad_dru`
   (a KiCad 10 custom rule with `opt` so KiCad's interactive router also uses the fine via), and every
   router reads that rule back. What the rule does in DRC is narrower than it looks:
   `apply_pcb_fabrication_profile` refuses a fine via whose diameter or drill is below the Board Setup
   floors, so DRC admits a fine-size via on **every** net; on the listed nets the rule only relaxes
   `min_via_annular_width` when the fine ring is below it. Keeping the fine via on exactly those nets is
   enforced by kicad-auto (routers take the via from the rule, planners refuse while it is unsettled),
   not by DRC.
   This assignment is enforced by the system, not by skill text: the whole-board gate on the workspace
   candidate board records its conclusion in `.kicad-auto/routing-evidence/via-tier-gate.json`, bound to
   a placement fingerprint (footprints/pads/outline, excluding routed copper), a rules fingerprint
   (excluding the fine-via rule itself) and a digest of the accepted fine-via elections. The rule writers
   (`apply_pcb_power_distribution_rules`, `add_local_clearance_rule`, `set_netclass_fields`) re-run the
   via-tier check under the rules they write and commit the verdict and the rule with them. When the
   project has a fine via configured, every plan tool that will place vias checks that record first:
   conclusion not yet written into the rules → `fine_via_assignment_pending`; no record, a moved or
   swapped footprint, or an election recorded since → `fine_via_assignment_unverified`. In both cases
   the `recovery_action` runs `assign_fine_vias` (which reruns the gate's via-tier check, records it and
   writes the rule), without asking the user.

6. **Pad arrays of three or more rows** (`pin_field_escape_unchecked`, BGA/LGA style): identified from
   pad geometry in footprint-local coordinates: unique numbers (a thermal pad array sharing one number
   does not count), similar sizes, a regular grid, and at least one interior pad whose four neighbors
   are all on the grid, which is on a net needing routing and differs in net from some neighbor. The
   double-row model does not evaluate the escape capacity of such arrays, so instead of passing
   silently the gate issues a **blocking** finding "escape capacity not checked" listing the interior
   pads, counted in `gate.escape_capacity_unchecked_count`, with
   `escape_capacity_of_3plus_row_pin_fields` added to `not_checked`. After the user accepts it in the
   conversation, `confirm_pcb_pin_field_escape` records the confirmation in
   `<project>/.kicad-auto/confirmations/pcb-pin-field-escape/`, bound to the reference designator,
   library id and a pad geometry fingerprint (footprint-local coordinates, excluding nets and the
   on-board pose); from then on the finding stays in the gate but is non-blocking (`user_accepted`), and
   pcb-review lists it as a residual risk; a change of library id or pad geometry invalidates it
   (`confirmation_invalidated`, blocking again).

A pin is judged sealed only when **all four directions are sealed**, producing a `pad_escape_closed`
finding.

## Predicted routing corridors (`pcb_placement_corridors.py`)

The checks above look only at footprints and pads and cannot see copper that does not exist yet: the
cam adapter's row of 0402 R1–R4 passed the gate, and only after the MIPI differential pair and the 3V3
trunk were routed did it turn out they were pinched shut. So the gate reserves corridors from existing
intent, as keep-out areas for the bodies of **other** footprints (the copper that owns a corridor is
unrestricted: any footprint with a pad on the corridor's net is exempt). Like envelopes, corridors are
per side: a body only intrudes on corridors on its own side's layer, and THT reaches the other side
only through its drilled pads.

| Kind | Geometry | Source | Intrusion |
| --- | --- | --- | --- |
| `pin_field_escape` | For each fine-pitch row (a row sealed along its length by its own pin field), a fan-out area `ACCESS_REACH_MM` deep outward; for a double-row field channel, `ACCESS_REACH_MM` at each end | pad geometry | warning |
| `differential_pair` | The differential pair centerline given under the current layout by the routing sidecar's coarse corridor planner (the same planner as `plan_global_routes`), `2*track width + copper gap` wide; when the profile gives `coupled_regions` they replace the path, and `escape_regions` are added on top; when the sidecar is unavailable or planning fails, it falls back to a straight band between the P/N pad centroids at each end, noted in `geometry`/`fallback_reason` | semantic handoff `special_net_classification`, or `declared_pairs` (persisted with the workspace) | **blocking** when movable |
| `power_trunk` | Straight bands of a spanning tree rooted at the source pin connecting sinks and decoupling power pins, as wide as the rail track width | `power_tree` + netclass/budget track width > default track width | warning |

How the differential pair path is planned (`pcb_placement_corridors._PairPath`): the whole pair is
treated as one net whose track width is the coupled copper width, with endpoints at the centroid of the
pair's pads on each owner footprint; the pair's own pads and copper, the owner's other pads (the pair
fans out of its own pin field by splitting or necking down, which the pin-field check handles) and
**the pads of every movable footprint that does not own the pair** are not obstacles. The path
therefore follows where the pair would naturally go, and components sitting on it are reported as
intruders rather than routed around (otherwise the corridor would detour around the very components
we want to detect). The board outline and cutouts, keepouts, other nets' copper and the pads of fixed
(locked/anchored) footprints are still obstacles. The coarse grid step is half the coupled width
(clamped to 0.25–0.5 mm), and the first segment leaving an endpoint is aligned to the endpoint's
coordinates to remove grid rounding offsets. Paths are cached by owner pose (reused across gate calls
within the same request) and replanned only after an owner moves. A corridor's side is the union of
the outer layers holding the pair's pads (both sides when it changes layers), a conservative estimate.

Spacing is expressed uniformly as copper gap: `pcb_guidance`'s `target_spacing_mm` is already a gap;
a special routing profile's `target_spacing_mm` is a center-to-center distance, converted to
`center distance - track width` once the track width is known. A corridor record gives
`trace_width_mm`, `gap_mm` and `copper_width_mm`.

Rationale for the blocking levels: differential pair endpoints are fixed by intent, the coupled band is
the minimum width a coupled pair must occupy, a body sitting on it forces a detour and loses skew and
coupling, and moving that component solves it; the fan-out area often holds that IC's own decoupling
parts, tracks can pass under a courtyard, and cases truly sealed by copper are already blocked by
`pad_access_closed` and the channel capacity judgement; the trunk path is only a straight-line
estimate, and routing can reasonably go around. Locked or anchored intruders do not block (no move can
fix them).

`routing_corridors` gives each corridor's polygon, `corridor_intrusions` gives each intrusion
(corridor id, kind, net, shortfall), and `corridors_reserved` is a compact summary (including intents
that produced no corridor and why). Corridor geometry is stored in the owner footprint's local
coordinates (the differential pair path is planned from owner poses), and `layout_pcb_workspace` and
`plan_pcb_pad_distance_refinement` use the same set of corridors: a candidate pose that puts a movable
body into a blocking corridor is rejected (a corridor's endpoints themselves are not rejected for
this); entering a warning corridor is a soft cost `WARNING_CORRIDOR_COST_MM` (2 mm each; layout adds it
to the legalization score and the annealing objective `routing_corridor_penalty`, and the shortening
pass requires that much extra shortening before accepting a move), not a hard rejection.

`declared_pairs` (a validate/preview parameter) is the complete declared set, written to
`declared-pairs.json` at the workspace root (alongside `workspace.json` and the semantic handoff
binding), recording the `pcb_guidance` artifact hash bound at that time; automatic layout and the
shortening pass read the same file. Invalidation rules: passing `declared_pairs` again replaces it
wholesale (`[]` deletes the file); once the workspace binds a different `pcb_guidance`, the file is
considered stale and ignored (`corridors_reserved.declared_pairs.status = stale_semantic_handoff`)
until redeclared; pairs whose nets are no longer on the board are skipped as usual with
`pair_nets_not_on_board`. A board outside a generation workspace is not persisted, and the declaration
applies only to the current call.

## Geometry failure classification table

The `classification` field is a vocabulary shared with Task-C (routing failure classification) and
**must not be renamed**. The placement stage produces only the first three; `budget` is used by
routing, and placement has no search budget, so it never produces it.

| Letter | `classification` | Meaning | Meaning at the placement stage | Handling |
| --- | --- | --- | --- | --- |
| A | `geometry_single_moveable` | Sealed by external blocking | Escape direction blocked by **another** footprint's envelope, other-net copper or a keepout | Blocking (`pad_access_closed`) when there is no minimum-width exit and no via site; displacement can solve it |
| B | `geometry_source_envelope` | Source footprint's own pin field + fine pitch | Pin-field channel sealed by adjacent pins of the same footprint (possibly plus the board edge) (J1 is this case) | Informational for a single pad; `pin_field_escape_capacity` blocking when the whole field lacks capacity |
| C | `geometry_mechanical` | Board edge / keepout / antenna | Escape direction sealed by a board-level keepout or mechanical boundary | Mechanical handling, not placement/routing |
| D | `budget` | Budget cutoff | Not applicable (placement has no search budget) | Retry with more budget on the routing side |

Decision priority: if the sealing causes are only `pin_field`, or `pin_field` + `board_edge` → B;
everything else → A.

## Relationship to routing failure attribution

Routing's `failure_kind=geometry` answers "what did this search prove"; this precheck answers "why it
should have been known at placement time". The two share the `classification` vocabulary, but this
precheck is **upstream** evidence: it proves the pin cannot get out at the source, so routing's
geometry failure is neither a budget problem (D) nor temporary congestion that a different target would
avoid (A applies only when the external footprint is movable). Task-C reads this precheck's
`classification` field to send the same geometry failure down the right repair path.

## Current limits

- **Local geometry only**: no A\*, no global corridor planning (predicted corridors are only a keep-out
  estimate), no evaluation of global congestion. A pin escaping its footprint does not mean its net
  will definitely route; a corridor may still be sealed by other components. Conversely, this
  precheck's sealed is a strong conclusion: it cannot get out at the source.
- **Via escape considers only fan-out vias**: class A recognizes only through-via sites within 1 mm;
  blind/buried/microvias and via-in-pad are not counted. Unrouted tracks (for example a differential
  pair lane not drawn yet) are invisible to the per-pad escape judgement, and a pocket holds only when
  copper already exists; future copper constrains body positions only in the form of predicted
  corridors (see the previous section).
- **Curves and diagonal pin fields**: courtyard/land-pattern arcs and non-axis-aligned pin fields get no
  exact curve judgement; every pad is treated as its rotated axis-aligned bbox, consistent with the
  router's obstacle model.
- **THT**: a thru-hole pad can be escaped from on every copper layer and is an obstacle on every copper
  layer; for a B-side part only the drilled pads block the F side.
- **Sparsely laid out ordinary parts** (0603, SOT-23, etc.): when their courtyard hugs the pads,
  `envelope_min_band_mm` is negative but they are **not** judged sealed (see step 2 of the algorithm),
  avoiding false reports of small routable passives as unescapable.
