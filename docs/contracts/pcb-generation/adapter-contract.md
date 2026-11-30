# PCB generation Adapter capability contract v1

[中文](adapter-contract.zh-CN.md)

This document defines the boundary between the `pcb generation` executor and the KiCad file/API/MCP
implementation. The Adapter turns validated structured intent into KiCad mutations and proves that
after round-trip a mutation can still be located, re-checked and rolled back. AI, GA, A* and placement
algorithms must not bypass the Adapter to modify the active `.kicad_pcb` directly.

## Capability discovery

At startup the Adapter must return a versioned capability manifest containing at least:

- `adapter_version`, the KiCad version, and the execution mode `headless | ipc`.
- Supported input PCB versions and layer types.
- Supported `graph_patch.v1` operations, with each one's `dry_run`, transaction and round-trip
  capabilities.
- Zone fill, DRC, render, connectivity extraction and object rebinding capabilities.
- Known unsupported features and limitations; a tool merely existing or a process succeeding may not
  stand in for a capability claim.

The runner should compile the required capabilities per milestone. When a required capability is
missing it returns `unsupported` and must not automatically fall back to rewriting the whole raw
S-expression. A local raw fallback may exist only as a registered, testable Adapter operation.

## M0 required capabilities

Internal M0 must provide:

1. Read and normalize the board, project rules, footprints, pads, nets, tracks, arcs, vias, zones,
   keepouts and board outline.
2. Generate a stable `object_ref_id` for boards, footprints, pads, nets and copper objects, and report
   `bound | missing | ambiguous` after saving and reopening.
3. Run `add_track`, `remove_track`, `add_via` and `remove_via` in an isolated candidate copy.
4. Save, reopen, re-parse, and generate a new `pcb_graph.v1` and board hash.
5. Run KiCad DRC, keep the raw report and normalize the violations; run deterministic copper
   connectivity/unrouted checks.
6. Verify before and after a mutation that the active board hash is unchanged, and be able to publish
   the selected candidate snapshot atomically.

M0 does not require `move_footprint`, zone mutations or zone fill, but the capability manifest must
explicitly report them as unsupported and must not silently ignore the corresponding operations.

The project's current Adapter implements a limited set of mechanical/copper-pour capabilities on top
of internal M0: `add_board_outline` accepts only closed straight-line polygons and generates
UUID-backed `Edge.Cuts` segments, and `remove_board_edge` deletes only by exact UUID; `add_zone` and
`remove_zone` support `F.Cu` / `B.Cu`, and `fill_zones` must use KiCad IPC explicit-zone refill and then reopen. If that provider is unavailable, the
capability must mark `zone_fill` as `unsupported`. Currently only the presence and count of filled
polygons are extracted, with no claim to review islands, minimum copper necks, thermals, return paths
or advanced zone connectivity; these are deferred optional checks that no longer block the ordinary
Public MVP.

After routing, `apply_pcb_workspace_patch` accepts
`{"op":"fill_zones","arguments":{"teardrops":true}}` to enable native teardrops on net-connected
pads and vias. Set it to `false` to disable them. Both preserve each item's shape parameters.
A plain `fill_zones` keeps the board's settings. Track-width transitions follow KiCad's project
setting. A board can generate teardrops before its first plane is added.

KiCad regenerates the contours against the staged tracks, filled pours and project clearance rules.
The adapter refills the live zones by ID, saves and reopens the candidate, and compares authored zone
UUIDs and the number of derived zones. `detail.zone_fill.teardrop_count` and
`filled_teardrop_count` count copper-layer teardrops and those with saved copper, respectively.
An explicit teardrop switch requires final DRC and rejects new blocking errors or new opens on any net.

## Manual schematic-to-board handover

The Adapter and MCP provide no `sch2pcb`, `sync_schematic_to_board` or equivalent write tool. That
step is always performed and saved manually by the user in KiCad, because the update scope, conflict
handling, footprint changes and the policy for keeping an existing layout need human judgement.

1. Before the manual update, the published `sch_review.v1` must satisfy `status=pass`,
   `sch2pcb_allowed=true` and 100% required check coverage, with its bound inputs still fresh. This is
   enforced by `create_pcb_generation_workspace_from_manual_update`: `sch_review_path` must be passed,
   and the review must still be valid for the current `.kicad_sch`. When
   `gate_result.input_hashes.schematic` equals the current hash it is valid directly; otherwise the
   entry compares the `schematic_projection.json` in the review directory (hash in
   `input_hashes.schematic_projection`) against the projection of the current schematic. Changes to structural inputs or semantic worker fields require a new review.
   Presentation or deterministic-only field changes rerun deterministic checks. ERC waivers bind
   ERC's field fingerprint. After a BOM or position-file edit, rebase the workspace to synchronize
   candidate footprints, run pcb-review, then publish. Adding only components that connect to no net (a pinless `Mechanical:MountingHole`: it
   creates no net node, existing components are unchanged field by field, and the new libpart has no
   pins) likewise does not count as a circuit change and is let through by the same deterministic
   checks, with the basis recorded as `mechanical_additions` listing the new reference designators; a
   `MountingHole_Pad` with a pad pin is still a circuit change. The semantic handoff stays fresh when
   its core binds the final schematic and the only changes are these new symbols
   (`freshness_basis="semantic_core_plus_mechanical_additions"`). For the remaining presentation-only
   cases, the handoff's own `schematic_projection.json` proves the circuit unchanged, and the entry
   automatically binds the semantic objects to the current snapshot
   (`freshness_basis="field_projection"`), with no need for a final object binding receipt or a
   rebind. Field revisions on existing pinless parts require a semantic rebind for current object
   and footprint evidence. The gate records the old and new values under `mechanical_revisions`
   and reruns deterministic checks including KiCad round-trip before allowing the PCB update.
   Netclasses resolved from project rules do not affect schematic freshness.
   The basis for letting it through (`exact`, `field_projection`, `mechanical_additions` or
   `mechanical_revisions`) is written to `sch_review_equivalence` in the workspace's
   `input_closure.json`. A missing review returns `sch_review_required`.
   Only with the user's explicit confirmation may `confirm_sch_review_gate_override` record a separate
   `sch_review_gate_override.v3` for exactly one kind of failure: under full coverage the only failing
   check is `semantic.design_intent`, and every blocking item comes from the semantic preflight scope,
   either a worker result of failed/partial/unknown (no conclusion) or an explicit skip by the user
   recorded by `sch-review --stage decline-preflight` (`preflight_decline.v1`, which keeps the user's
   words verbatim and does not fabricate a worker result). Blocking items are matched structurally by
   review_id against the preflight result/decline, not by comparing wording. The API requires the
   expected SHA-256 of the current schematic and of the review, and rejects ERC/static/library/grid/
   netlist/round-trip failures, semantic findings that already have a conclusion, unresolved
   confirmations and any other gate failure. The skip record also goes into sch_review's
   `preflight_declines` and `residual_risks`, and pcb-review also reports the override as a residual
   risk rather than treating it as a silent pass.
   When the schematic was modified after the review, the override likewise requires the projection
   equivalence above and does not accept the user's verbal assurance. The original review is not
   rewritten; the override path/hash enters the workspace input closure, and replacing it afterwards
   makes it stale.
2. After the user saves the `.kicad_pcb`, the Adapter only creates an isolated workspace from it as an
   existing board; it does not replay or guess the update options used in the GUI. The verified
   manual-update entry is preferred, which also binds the current `.kicad_sch` hash; every later
   mutation rechecks that hash, and the workspace goes stale as soon as the schematic changes.
3. The MCP can identify footprint UUID/reference, pad UUID/number, nets and copper objects from the PCB
   file. Cross-file checking maps schematic reference + pin number to PCB reference + pad number and
   compares the nets; missing, duplicate or ambiguous mappings must block generation.
4. Creating a workspace proves only that the PCB file parses, that the candidate and active hashes are
   bound, and that the active board was not modified; it does not prove the manual synchronization
   itself was complete. Synchronization completeness must be recorded by a separate input closure /
   correspondence check.
5. If the schematic is modified again after the manual update, the old PCB and workspace are both
   stale; the user must update manually again and a new workspace must be created.
6. For an imported schematic with no old generation/review bundle, first run a standalone
   `sch-semantic-analysis` and publish a semantic handoff bound to the current schematic hash, and only
   then let the user update the PCB manually. The workspace entry verifies both the handoff's freshness
   and the reference + pin/pad + net correspondence between the current netlist and the PCB graph.
   Without a fresh semantic handoff it returns `semantic_analysis_required` and must not open routing
   directly; a partial handoff opens only the structural/semantic scope its coverage lists explicitly,
   and keeps the degraded/blocked conclusions for functional-block, decoupling-service, constraint
   provenance, mechanical intent, special-net classification and confirmation.
7. For an imported PCB with no `Edge.Cuts` defined yet, a separate `preboard_relative_placement`
   workspace entry is provided. That entry must bind a fresh semantic handoff, the current
   schematic/PCB correspondence and the active board hash; partial semantic coverage may enter relative
   placement but must not pose as `pcb_ready` or release closure. Pre-board global placement may write
   only an isolated candidate, and leaves mechanical containment, edge access, antenna proof and
   board-outline provenance to the later board-aware stage.

## Public MVP required capabilities

The public `pcb generation MVP` adds, on top of M0:

1. `move_footprint` and `rotate_footprint`, keeping reference, path, pad/net and lock state traceable.
2. The board outline, courtyard, keepout, mechanical lock and layer-side geometry queries that
   placement legalization needs. Pre-board relative displacement of an imported PCB may run without
   `Edge.Cuts`, however: this mode skips only mechanical containment/edge access, and must still run
   courtyard/Fab/pad envelope collision, footprint keepouts, lock/anchor freezing and semantic relative
   constraints; the temporary search window must not be treated as the board outline.
   `functional_block.anchor_object_ref` is a semantic reference object inside the block and is not the
   same as a PCB mechanical lock; only existing locked/edge-anchor facts in the graph can freeze its
   position.
3. Support `add_zone`, `remove_zone` and `fill_zones` after the routed candidate is selected;
   `update_zone` may come later.
4. Distinguish the zone outline, the actual filled polygons and fill freshness.
5. After fill, save, reopen and run the actual KiCad DRC; zone pad connectivity is a required check
   only when the provider is reliable. Islands, minimum copper necks, thermals, GND stitching and
   return paths are optional/unknown by default.
6. Placement/track mutations do not trigger a fill. Only zone mutations after the routed candidate is
   selected fill, rebuild the graph and run the deferred required checks.

## Extended generation capability

Since 2026-07-26 the Adapter adds the following fail-closed capabilities on top of the Public MVP:

1. The lifecycle APIs must handle inspect/resume, immutable checkpoints, generation bundle publish
   and active-board publish separately. Active publish is not an ordinary workspace mutation; it must
   require a release-granting PCB review, a candidate/active hash CAS, a persisted confirmation ID, a
   recoverable backup and post-publish round-trip/DRC. Both publish entry points consume
   `pcb_review.v1`: release is granted by `gate_result.status="pass"` plus
   `gate_result.release_allowed=true` (the historical `release_ready` is kept as an alias), and
   `gate_result.input_hashes.board` must equal `expected_candidate_sha256`. When the review manifest
   records no board hash, or records a different board's, publish must fail closed before any write: a
   passing review does not by itself prove that "the review was of this candidate board". The
   candidate's recomputed dependency fingerprint (board, design rules from `.kicad_pro`
   `net_settings`/`board.design_settings` plus `.kicad_dru`, semantic handoff, `signal_paths`,
   stackup, and the review policy digest) must equal the review's `gate_result.dependencies`,
   otherwise it likewise fails closed before writing with `review_stale`; a review that does not
   record that field is rejected outright.
2. `update_zone` accepts only an exact UUID target, and an update invalidates the old fill; fresh
   filled-polygon evidence can be produced only when the same transaction explicitly requests
   `fill_zones`. The post-fill analyzer must distinguish authoritative file geometry, deterministic
   estimates and uncovered field/thermal claims.
3. Special routing must use `special_routing_profile.v1` with a non-empty source. Differential,
   length-matched, impedance, high-current, RF, clock and sensitive analog routing all go through
   separate tool surfaces; the ordinary router does not automatically swallow special nets because
   these APIs were added. A `reference_board_bundle` may bind only a hand-made board that passed
   hash, placement and pad/net correspondence checks, closed over the target nets as a geometry-only
   feasibility floor. A candidate may return committable operations only when every declared
   constraint passes post-validation.
4. Joint placement repair must bind the complete footprint UUID set and the incident-net closure. Joint
   translate, rotate and position swap together with deleting/rerouting the affected copper form one
   workspace transaction; locked/anchored targets fail closed.
5. Graph/mutation accept copper layers from the board layer table, arc tracks, Edge.Cuts arcs, and
   through, blind/buried and adjacent-layer microvias. The router must receive the selected layer
   set/via type explicitly. Curve polygonization must return tolerance/evidence quality and must not
   claim to be analytically exact.

## Design rule closure

KiCad resolves netclasses, clearances and custom rules from the same-named files next to the board. An
isolated candidate must copy `.kicad_pro` and `.kicad_dru` along with the board; otherwise DRC actually
checks KiCad's default rules, and "DRC clean" cannot prove the project constraints.

1. On workspace creation, copy those sidecars and record in `manifest.design_rules` the `source`
   (`project | kicad_defaults`) and each source file's path and hash.
2. When there is no `.kicad_pro` next to the active board, `source` is `kicad_defaults`, and that
   limitation must be returned explicitly; the caller must not be left believing DRC used the project
   rules.
3. A change to the hash of any bound rules file counts as a project rules change: the workspace goes
   stale immediately, and apply must fail closed.
4. On the PCB review side likewise, DRC evidence can be qualified only when the board's `.kicad_pro`
   exists next to it; otherwise it is recorded as `shadow`/`unknown` and does not cover the required
   check.

## Mutation transaction

Every workspace mutation follows one order, under the project's writer lock:

1. Take the lock and recover any interrupted commit (`<workspace>/.txn/journal.json`).
2. Open the workspace and re-check the candidate hash and every bound input (active board, design
   rules, schematic, semantic handoff, placement constraints); a stale workspace is refused with
   `workspace_stale`.
3. Load and re-check the plan (planner kind, digest, board and rule bindings), or resolve the direct
   operations; resolve every target to a unique binding, failing closed when missing or ambiguous.
4. Stage a copy of the candidate with its rule sidecars under `.txn/<operation_id>/stage` and run the
   operations there; the active board and the candidate are not touched.
5. Re-read the staged board and run every check the operation's policy names on it (DRC delta,
   connectivity, ...).
6. Judge by policy. A required check that rejects, or that could not be judged, refuses the apply
   (`validation_rejected` / `validation_unavailable`): nothing is written, and the evidence is kept
   under `operations/<operation_id>/failure_evidence.json`. No rejected candidate is kept.
7. Re-check the protected inputs, then commit: write the journal, the candidate, sidecars, graph,
   constraints and `patch-NNNN.json`, and replace `workspace.json` last. That replacement is the
   commit point.

The guarantee is exception atomicity and crash recovery (the next lock holder finishes or undoes the
commit from the journal); there is no promise across a power loss. A recovery that itself fails marks
the workspace `recovery_required` and every later mutation returns `workspace_recovery_required`.

## Negotiated ordinary-signal routing

Ordinary multi-net routing uses the project's own coarse global + corridor-guided detailed
architecture, and does not integrate or fall back to a third-party autorouter provider. A global
corridor is a soft guide, not copper, DRC or a proof of exact capacity.

1. Every detailed route should output node/edge/via resource occupancy and its bound global
   connection/corridor.
2. Each negotiation round must derive an isolated scratch candidate from the same immutable board
   snapshot; a failed round must not append half-finished copper to the workspace candidate.
3. Copper newly generated inside the candidate may be discarded along with the whole scratch candidate.
   Deleting pre-existing copper requires the caller to provide UUID-backed exact track/via object
   refs, and the Adapter must verify that they belong to a selected net.
4. Only when every selected net in the group is generated successfully may the runner compile the
   exact removals and all additions into one workspace patch; after apply, saving and reopening, object
   rebinding, KiCad DRC, per-net connectivity and the active hash audit are still required.
5. Exhausted negotiation returns the blocking dependency closure, global hotspots and layout feedback;
   it does not automatically relax rules, add layers, widen rip-up fuzzily or move hard-locked
   footprints.

Ordinary routing may also run at the pre-board stage. Without `Edge.Cuts`, the Adapter derives a
deterministic `preboard_search_window` with fixed padding from the existing footprint envelopes, pads,
keepouts, tracks and vias, used only to bound the path search; it is not a mechanical outline, an
edge-access proof or release geometry. Edge.Cuts that exist but are incomplete/unsupported must still
fail closed rather than degrade into a guessed window.

## Local footprint displacement repair

Local displacement may consume only `pcb_layout_feedback.v1` or footprint UUIDs the caller binds
explicitly, and searches within a bounded trust region. Mechanical/user hard locks and layout anchors
must stay frozen. Before moving a footprint, all of its incident nets must be computed; any existing
track/via may join the deletion closure only by exact UUID. If the incident nets do not all appear in
the ordinary-signal pad groups the caller provides explicitly, the repair must fail closed and must not
delete copper the current router cannot rebuild.

A workspace repair first applies the exact copper removals and the footprint move on a separate
scratch board, then completes the negotiated reroute of the affected ordinary nets. Only when the
displacement and every reroute succeed together may the removals, the move and the new copper be
compiled into one workspace patch. After apply, saving and reopening, per-pad connectivity, DRC, object
rebinding and the active-board hash audit are still required; a failed candidate must not leave behind
a moved footprint or half-finished copper.

## Mutation result

An apply returns an `apply_outcome.v1` (`schemas/apply_outcome.v1.schema.json`), projected onto the
wire:

- `previewed`, `committed` and `no_change` are `success: true`; `applied` is true only when committed.
- `rejected` and `not_applicable` are the error envelope (`success: false`, `error_code`, `message`,
  `reason`, `recovery_action`), returned as an MCP `isError` result, with the outcome summary beside it.
- `validation` lists every check of the operation's policy (`required` or `advisory`) and its status;
  `effects` names the written states (`board`, `project_rules`) before and after and counts the ops;
  `remaining` lists what a committed partial left open; `detail` carries the operation's own results.
- `receipt` is the committed `patch_receipt.v3` (`schemas/patch_receipt.v3.schema.json`), the
  persisted record of the operations, their results, the validation, the effects and the DRC delta.

The fields above are the complete contract of the persisted mutation receipt; they do not mean the MCP
must inline the full objects. Every PCB apply accepts `response_profile=compact | full`, defaulting to
`compact`; `full` adds the complete outcome. A layout plan's compact envelope returns one
`placement_receipt.v2`, containing counts, timing, gate and warnings, plus the `plan_id`, `candidate_id`, `constraints_sha256/source`, clearance
provenance and operation status used for plan/apply binding; the compact envelopes of other mutations
likewise must not inline operations, the full acceptance, DRC or graph. The full operation results,
DRC, connectivity, manifest and `pcb_graph.v1` are kept in hash-bound artifacts; a patch receipt only
references a separate graph artifact and must not embed the full graph again. The model reads the
fields it needs through an artifact ref and an explicit non-root JSON Pointer; `full` is only for local
runners, explicit debugging or artifact rebuilds.

Default, compact and summary envelopes have an 8,192-byte budget, measured as minified UTF-8
JSON after wire projection. Board-independent discovery has a 16,384-byte budget. Schema lookup
also carries the requested schema. A workspace entry reports the constraint count and the
`artifacts.placement_constraints` locator. For an apply, pass `detail_artifact` as the
`artifact_id` to `read_pcb_generation_artifact` with the workspace directory. Point at
`/detail/placement_validation/gate`, `/detail/drc_delta/newly_introduced_violations` or
`/detail/operation_results` and select the fields needed. A committed `patch_receipt.v3` contains the complete detail at `/detail`. Other receipt
types, previews and refusals persist complete detail in a separate `pcb_apply_detail.v1` artifact.
The artifact ID resolves under the supplied root. A real workspace can also supply a relative path. For placement
validation and preview, the returned `artifact` holds the complete report, including moved
footprints and findings. Preview summary lists up to three moved poses, three collisions,
three nets and four connections, with counts for the complete lists. For schematic update planning, read `/provider/report` from
`response_artifact` with the board's parent directory as the workspace.

Graph and region slices expose `matched_count`, `returned_count` and `truncated`. When a
prefix is returned, `truncated_by` identifies `max_items` or `byte_budget`. Narrow the
rectangle or select specific nets, references, layers or kinds to retrieve other objects.
Explicit graph `projection="full", debug_full_projection=true` includes the selected geometry.

Region slices (`pcb_region_slice.v2`) echo the selected `layers` and `nets` in `scope`.
A via spans the copper layers between its ends. A net filter retains footprints with a pad
on a requested net and excludes board edges and keepouts. An unknown net returns
`invalid_filter` with the count of known nets. Successful `read_pcb_drc_report` responses
carry a `by_type` count map in every profile, including an empty map on a clean board.

Workspace JSON artifacts get a scoped inventory from `list_pcb_generation_artifacts` and are then read
with bounds by `read_pcb_generation_artifact(artifact_id, json_pointer, max_items)`. When the inventory returns `next_offset`, pass it as `offset` on the next page. An `artifact_slice_too_large` refusal calls for a narrower pointer, field selection or item count. A persisted PCB
artifact ref keeps `artifact_id`, `schema_version`, the full `sha256` and the workspace-relative path;
but compact/summary model envelopes keep only the artifact locator, removing ordinary artifacts'
absolute paths and full SHAs; SHAs are read on demand through the artifact reader. A plan is a
content-addressed `plan_envelope.v1` (`schemas/plan_envelope.v1.schema.json`) referenced by its
`plan:<kind>:<digest>` id; an apply loads and re-checks it inside the writer lock, and a plan an
earlier apply consumed is `plan_stale` with `consumed_by`. Compact/summary reads must not request the artifact root. `max_items` bounds only list
length; the size of each item is bounded by the `fields` / `drop_fields` field projections;
`projection="field_names"` returns only field names, kinds and the JSON byte size of each field, with
no leaf content, as a probing read when the field names are unknown. `fields` and `drop_fields` are
mutually exclusive, and unknown field names fail closed and report the available fields. The top-level
schema of `patch-*.json` must be `patch_receipt.v3`; it must not be inferred to be `graph_patch.v1`
from the file name alone.

A long-running placement operation must have an `operation_id` and a persisted
`pcb_generation_operation.v1` receipt. `max_runtime_ms` and `cancel_pcb_generation_operation` use a
cooperative safety boundary; a timeout or cancel before the commit point is a `rejected` outcome
(`operation_timeout` / `operation_canceled`) that wrote nothing, keeping a `status="canceled"`
receipt and the aborted profiling record.

## Operation safety

- AI may only produce `graph_patch.v1` or bounded parameters; it may not submit arbitrary code, shell
  commands or unregistered S-expression rewrites.
- `remove_*` must point at exact object refs; fuzzy bulk deletion by net name or region is forbidden.
- `move_footprint` / `rotate_footprint` must return `needs_user` when they meet a user, organization or
  mechanical hard lock.
- The Adapter must not relax clearances, change the layer count, replace footprints or approve
  waivers; these belong to separate confirmation flows.
- `fill_zones` is a post-routing derived geometry update; after fill it must save, reopen and run the
  actual DRC. Advanced actual-copper extraction runs only under a special profile or an explicit
  required capability, and does not enter the main ordinary layout/routing loop.
- A provider or KiCad process exiting successfully only means the call completed; it does not mean the
  mutation, DRC or connectivity is correct.

## Freshness and publication

A mutation result is valid only for the recorded base board, project rules, constraint set, netclasses,
confirmation state and Adapter/KiCad versions. Once any required input hash changes, the result is
stale.

Workers have no authority to publish the active board. The runner may only choose one immutable
snapshot that passed round-trip and improves on the best review vector, and publish a
`pcb_generation_bundle.v2`. Replacing the active board with the best snapshot is an explicit, auditable
publish action, and the hash, reopen and required gates should be verified again after the
replacement.
