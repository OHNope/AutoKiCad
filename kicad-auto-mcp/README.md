# kicad-auto-mcp

[中文](README.zh-CN.md)

Current authoring compatibility: KiCad 11 and 10.99 development builds; schematic revisions are selected from
the discovered `kicad-cli` major version. New symbols omit invalid library-ID-shaped `lib_name`
fields, and no-connect points use KiCad's angle-free point syntax.

A small, structured-first Python MCP server for `kicad-auto`. It does not depend on the source,
Python package or running process of `KiCAD-MCP-Server`.

Currently provided:

- `server_info`
- `schematic_generation_preflight`
- `begin_schematic_generation_workflow` / `inspect_and_classify_generation_state` /
  `resume_generation_workflow` (re-verifies the receipt/artifact chain, then rotates and issues a
  resume token)
- `initialize_kicad_project` (creates a `.kicad_pro` from the local KiCad official empty-project
  template; never overwrites an existing file)
- `read_schematic_graph`
- `read_schematic_summary` / `read_schematic_slice`
- `generate_netlist`
- `validate_connectivity_contract` (typed `connectivity_contract.v1`; verifies power-rail,
  decoupling, LDO, TVS, CAN and required-pin/NC assertions before ERC)
- `run_erc` (the summary includes `by_type`, `by_reference` and `top_N` by default; full violations
  are kept in an artifact)
- `run_schematic_static_checks`
- `run_schematic_presentation_lint`
- `validate_schematic_milestone`
- `roundtrip_schematic`
- `collect_schematic_review_evidence`
- `reroute_schematic_net`
- `list_schematic_refs`
- `get_schematic_pin_locations`
- `search_symbols` / `get_symbol_info` (multi-word natural queries: each word is matched against the
  library nickname, symbol name, `ki_keywords`/description, default Footprint and `ki_fp_filters`, and
  pin names; `SOT23-5` ≈ `SOT-23-5`; `match_mode=auto` falls back to partial hits ranked by number of
  matched words when nothing matches every word, `all` is a strict filter, and `any` always appends
  partial hits; `package` and `pin_names` are hard filters; the summary's `match` reports
  `all_terms|partial|none` and the words nothing matched, and scoped gives each result's matched words
  and fields)
- `search_footprints` / `get_footprint_info` (the same per-word matching and `match_mode`)
- `resolve_effective_library_tables` (the summary gives only counts, `table_hash` and an artifact with
  the full resolution; `table_kinds`, `scope=all|project|global`, `names` and `name_prefix` filter the
  summary's `matched_counts`/`matched_nicknames` and the scoped/full entries)
- `validate_symbol_footprint_contract`
- `resolve_footprint_candidates` / `resolve_footprints_batch` (hard filters on category, library,
  package family, size and pitch; the batch returns `resolution_id`s; batch results distinguish
  `validated_symbol_default` from `indexed_candidate_scan`, and fall back to the single-part resolver
  when there is neither a default nor a selector)
- Missing-part policy: only existing symbols/footprints resolvable from the effective KiCad library
  tables are used. The AI may propose at most one substitute symbol whose pin semantics have been
  verified; when neither the original part number nor that substitute resolves, it fails with
  `component_library_resolution_failed`. This version does not create project-local
  symbols/footprints.
- `create_schematic`
- `batch_add_schematic_symbols` (the caller submits only block row/order/member order/flow semantics;
  the backend generates final coordinates from symbol size, dynamic row height and the 1.27 mm grid;
  exposes `layout_policy`, `allow_auto_reflow` and `sheet_size_policy`, and does not accept final
  coordinates)
- `preflight_batch_symbol_layout` (no write; returns block sizes, suggested row splits, out-of-bounds
  items and a structured diagnosis for each blocking symbol)
- `add_schematic_symbol` (kept only for `PWR_FLAG` with a typed intent; callers may not submit final
  coordinates for physical symbols) / `delete_schematic_symbol`
- `add_standard_power_symbol` (supports `anchor: <pin_mcp_ref>` anchoring and a prominent
  preview-only status) / `batch_add_standard_power_symbols` / `batch_delete_schematic_symbols`
- `annotate_schematic` / `autoplace_schematic_fields`
- `apply_schematic_patch` / `apply_atomic_schematic_patch` (the latter enforces a snapshot SHA-256
  CAS, UUID-backed `mcp_ref` targets, request/operation IDs and an atomic `changed_refs` receipt)
- `add_schematic_wire` / `add_schematic_net_label` (pin/wire anchors compute grid coordinates
  automatically) / `add_no_connect`
- `delete_schematic_objects`
- `edit_schematic_symbol_properties` / `set_schematic_field_position`
- `move_schematic_symbol` / `rotate_schematic_symbol`
- `validate_schematic_block_layout` (read-only block check; returns the formal
  `schematic_layout_receipt.v1` that `create_schematic_block` requires)
- `resolve_schematic_block_scope` (read-only UUID-bound rigid closure, boundary ports/nets and move
  safety)
- `create_schematic_block` / `create_schematic_block_from_scope` / `fit_block_frame`
  (full rigid scope group; supports `title_only` / `frame` / `group_only`, and runs
  `preflight_presentation` before writing)
- `layout_schematic_block` / `align_schematic_items` / `distribute_schematic_items`
- `move_schematic_block` / `reflow_schematic_blocks` (UUID-bound rigid translation and
  obstacle-avoiding reflow of already-wired regions)
- `layout_and_route_functional_block` (bounded multi-endpoint orthogonal layout and routing with an
  explicit pin-side intent)
- `layout_and_route_semantic_blocks` (consumes the frozen semantic handoff automatically, connects only
  repeated label nets inside a single frame, and pins cross-frame endpoints)
- `apply_presentation_transaction` (batched presentation mutations with one milestone verification)
- `validate_existing_semantic_handoff` / `rebind_semantic_handoff` / `validate_and_publish_semantic_handoff`
  (when the topology fingerprint is unchanged, a new immutable rebind staging can be created from the
  old handoff and fresh object refs; a generated publish checks every direct input binding that the
  generation attach needs before advancing the phase)
- `get_generation_phase_contract` (returns the current phase's allowed APIs, required artifact kinds,
  closed artifact binding schema and token transition rules)
- `build_footprint_assignment` (the only producer of library_contract: per reference row, re-verifies
  the resolution receipt or creates a new receipt for a locked footprint, writes a
  `footprint_assignment.v1` with inline receipts, `object.<Reference>` and generic rows, and returns a
  submittable `library_contract_receipt` binding; the phase gate validates its content against the
  public schema)
- `refresh_library_contract_artifacts` (a controlled repair after topology_write: when the bound
  topology fingerprint is unchanged and the rows match the placed symbols, rewrites
  footprint_assignment in place, re-chains the receipts, discards only the receipts from
  semantic_analysis onward, and rotates the token)
- `build_topology_write_receipt` (validates `topology_spec.v1`, generates the receipt, and directly
  returns submittable `topology_write_receipt` / `topology_spec` hash bindings)
- `route_block_internal_nets`
- `add_no_connects_to_unused_pins` (called in the topology_write and final ERC phases; accepts pin
  `mcp_ref`s)
- `prepare_connectivity_contract`, `commit_connectivity_gate`, `precheck_power_flags`,
  `close_power_flags` (the full contract is prepared once, by path + SHA only; later gates pass only
  the receipt ID; the read-only precheck screens only the ERC power-driver class before closing and
  returns `missing_power_flag_candidates`; a close on the same snapshot reuses the in-process precheck
  result by receipt ID, while a changed snapshot is rechecked, and only then is the phase advanced)
- `reopen_generation_phase` / `apply_safe_erc_fix` (restricted reopening or repair of NC, typed
  PWR_FLAG and orphan power symbols only; `fix` exposes a closed discriminated-union schema keyed by
  `kind`)
- `get_tool_input_schema(api_id)` (returns the full input JSON Schema actually registered by the
  deployed process, a stable schema SHA-256, the service version and the build SHA; an unknown
  API/schema must stop and be reported, never probed with failing calls)
- `pcb_generation_capabilities`
- `read_pcb_generation_graph`
- `create_pcb_generation_workspace`
- `create_pcb_generation_workspace_from_manual_update`
- `inspect_kicad_auto_records` / `clean_kicad_auto_records` / `reset_kicad_auto_history`
- `export_project_release`
- `apply_pcb_workspace_patch`
- `draw_pcb_workspace_board_outline`
- `create_pcb_workspace_gnd_zone`
- `update_pcb_workspace_zone` / `analyze_pcb_postfill`
- `inspect_pcb_generation_workspace` / `resume_pcb_generation_workspace` /
  `checkpoint_pcb_generation_workspace`
- `publish_pcb_generation_bundle` / `confirm_pcb_active_publication` /
  `publish_pcb_candidate_to_active`
- `plan_pcb_global_routes`

The MCP input schemas use closed nested JSON Schemas for `power_flag_intent`, `apply_safe_erc_fix.fix`,
pin/wire label anchors, generation `output_artifacts[]` and required-pin references; input validation
errors carry `json_pointer`, `expected_fields`, `enum` and `expected_schema`, so callers do not need to
read the Python implementation or probe for required fields with dry runs.

Every MCP JSON response has `null`, empty arrays, empty strings and objects left empty after cleanup
removed recursively at the transport boundary (except schema-required fields; `false` and `0` are
kept). Default model responses do not output the full integrity/topology SHAs that only the backend
validates, nor placeholder text such as `<integrity-ref>`; the full values are still kept in explicit
`full` responses or background receipts. Ordinary phase-completion artifacts need only `kind + path`;
the server reads the file at the gate, computes SHA-256 and writes a persistent receipt. Callers may
optionally pass a known SHA as a concurrency/tamper check, but no longer need to compute it by hand.
Timestamps are stored only in the full background records of workflows/artifacts; compact/summary
workflow responses do not return timestamps.
- `plan_pcb_negotiated_routes` / `route_pcb_workspace_negotiated`
- `plan_pcb_signal_route` / `route_pcb_workspace_signal`
- `plan_pcb_multi_pad_route` / `route_pcb_workspace_net`
- `plan_pcb_special_routes` / `route_pcb_workspace_special`
- `plan_pcb_joint_displacement` / `repair_pcb_workspace_joint_displacement`
- `plan_pcb_multilayer_signal_route` / `route_pcb_workspace_multilayer_signal`
- `record_pcb_manual_copper_justification` / `list_pcb_manual_copper` / `apply_pcb_workspace_patch(manual_copper_id=...)`
- `add_pcb_workspace_board_outline_arc`
- `check_pcb_target_pad_connectivity`

Write operations default to dry-run and return a uniform `PatchPlan` / `WriteResult`. On apply they
back up the original file, re-read it, export before/after netlists and run ERC; an operation that
declares itself topology-preserving is rolled back atomically if the fingerprint changes. The
authoritative electrical topology comes from the netlist exported by `kicad-cli`; the built-in
S-expression parser handles object reads, pin transforms and deterministic patches.

Electrical connections are written explicitly by the AI as symbols, wires, labels and no-connects;
the server no longer compiles a full `symbols/connections/no_connects` topology or persists a topology
`plan_id`. Each write proves its semantic correctness through the KiCad netlist, ERC, static checks and
the net membership of the target pins. `power:*` virtual symbols are exempt from footprints but must
still be connected by explicit wires/labels.

The connectivity contract may include `local_connection_requirements`: for USB/differential pairs,
buttons/RC and other critical local nets, declare at least two pin `mcp_ref`s and choose a
`connectivity_mode` explicitly. `same_named_net` accepts same-name net membership in KiCad's
authoritative netlist (including exact pin-anchored labels); `direct_local_wires` requires those pins to
be joined by physical wires into one geometrically connected component. A design that cannot satisfy
the chosen mode must provide an explicit waiver with a `reason`.

Every generation verifier's failure responses and persisted receipts satisfy diagnostic closure:
whenever `status=failed`, at least one of `failure_reasons`, `findings` or `provider_error` is
non-empty. Structured `failure_reasons[]` use `error_code`, `failure_type` (`schema` / `contract` /
`netlist` / `provider`), `json_pointer`, `conflicting_path`, `expected`, `actual` and
`suggested_correction`. For example, when `ground_net` also appears in `power_rails[2]`, it returns
`ground_net_power_rail_conflict` pointing at `/ground_net` and `/power_rails/2`; the caller should fix
the input first and must not blindly retry with the same manifest and schematic hash.

`run_schematic_static_checks` blocks `multiple_net_names`, `rail_merge` and `capacitor_pins_same_net`
directly, before ERC. `server_info` uses `kicad_auto_mcp_server_info.v2` to return the build git SHA,
the runtime capability schema and the tool names actually registered by the current process.
Background operation progress/cancel, cross-request queue fences and trace spans are not implemented
yet; the runtime contract returns `false` for these fields explicitly, and callers must not infer
support.

Ordinary writes run only fast candidate checks by default: symbol/pin structure, verified footprint
contract paths, connection intent, grid and obvious overlaps, without a full ERC.
`validate_schematic_milestone` still accepts only the three enum values `initial_topology`,
`critical_repair` and `final_publish`, but the normal atomic topology path no longer calls
`initial_topology`: on one final snapshot it runs, in order, the offline contract schema, all-block
aggregate connectivity and the whole-contract workflow gate. `critical_repair` is only for bounded
critical repairs, and final publication uses a dedicated verifier. Milestone writes that need a full
before/after comparison reuse the pre-change baseline while the schematic and its validation
dependencies are unchanged. Repeated calls at the same milestone reuse the result directly.

Any new schematic generation must call `schematic_generation_preflight` first. It reads only local
capabilities, the KiCad/project format, the effective footprint index and the confirmation queue. If
any check fails it returns `next_action=stop`, with `may_download_sources=false` and
`may_parse_components=false`.

Follow the [sch-generation workflow](../skills/sch-generation/SKILL.md) for the generation stages and bounded repair loop.

Schematic reads are artifact-backed and compact-first by default: `collect_schematic_review_evidence`
returns only counts, a topology/check status summary and a background artifact by default; the full
topology fingerprint and evidence are kept only under an explicit `full` or in background receipts.
The review runner explicitly requests the full evidence and saves it as an artifact. Its default
`include_roundtrip=false` does not store a duplicate roundtrip stage view in the artifact; even when
enabled, that view only reuses the netlist/ERC/static results collected in the same call and does not
call the KiCad CLI again. Standalone post-write verification uses `roundtrip_schematic`.

The symbol/footprint library index is likewise reused in-process per effective project, KiCad major
and `library_index_hash`. `library_index_status` no longer re-reads all library tables on a hit; after
a library file or table changes, call `refresh_symbol_index` / `refresh_footprint_index` explicitly to
invalidate and rebuild the cache. To locate a single part, net or violation, use `read_schematic_slice`
with a snapshot hash and an item limit; do not inject the full graph into the model context.

Large-result APIs (workflow inspection, phase contract, semantic presentation coverage, review
evidence, `roundtrip_schematic`, final verification and PCB mutations) uniformly accept
`response_profile=compact | summary | full` and `artifact_backed=true`. `compact` is the default; on
success it does not inline the receipt chain, UUID membership, full connectivity result, graph, labels,
NC or netlist. On failure it returns only the first `max_failure_items` UUID-stripped diagnostics plus
a full artifact pointer. `full` is only for explicit local runners, debugging or artifact rebuilds.
Default success previews do not return parser-generated coordinates; coordinates from deterministic
layout, label anchors and batch placement are kept in receipt artifacts and only enter the caller's
context under an explicit `full`/locating read or in failure diagnostics.

The schematic batch-write APIs (`batch_add_schematic_symbols`, `add_no_connects_to_unused_pins`) also
accept `response_profile`, defaulting to `compact`: they return only `counts`, before/after snapshot
hashes, the gate conclusion and an `artifact_id`; `plan.operations`, `changed_refs` and the per-object
lists inside each check are folded into `<key>_count`, and the full receipt stays in the artifact. On
failure they additionally keep the first 3 diagnostics such as findings/collisions, plus all
`blocked_items` (up to 20).

Dry-run validation of batch writes no longer requires resending the payload. After a successful dry
run, `preflight_batch_symbol_layout` and `batch_add_schematic_symbols`,
`batch_add_standard_power_symbols`, `batch_add_schematic_net_labels` and
`add_no_connects_to_unused_pins` return a server-issued `plan_id` (content-addressed, recorded under
`.kicad-auto/write-plans/`). The apply call passes the `plan_id` instead of resending
`symbols`/`labels`/`required_pins`: the server writes the operations it validated itself and rechecks
the snapshot hash the plan is bound to. If the schematic changed in the meantime it returns
`stale_write_plan`, and a second apply of the same plan returns `write_plan_already_applied`. The
write's own concurrency-identity fields such as `request_id` must still be provided as usual.

The compact return of a PCB mutation additionally contains the before/after board SHAs, counts,
acceptance/gate, patch/graph artifact refs and an active-board isolation audit; it does not inline the
full PCB graph, DRC, connectivity or workspace manifest. An artifact ref keeps the artifact ID, schema
version, hash and workspace-relative path; the full content is read through
`list_pcb_generation_artifacts` / `read_pcb_generation_artifact` by JSON Pointer with an item limit.
`read_pcb_generation_graph` likewise returns only the snapshot/counts and the graph artifact by
default; afterwards use `read_pcb_generation_graph_slice` for bounded reads by reference, net name,
object ID or object kind, filtering semantics explicitly with `projection=footprint_pose_compact`
(pose), `projection=placement_envelope_compact` (exact occupancy geometry: the placed courtyard polygon
and footprint keepout outline, without the land pattern's per-pad polygons), `exact_refs_only`,
`include_pads`, `include_envelopes`, `include_geometry` and `max_items_by_kind`. The valid values of
`projection` are now written into the schema rather than only checked at call time. Besides
`drc_clean` and counts, the `gate` in a PCB mutation's compact return carries per-type
`drc_violation_types` counts, so attributing violations does not require re-reading the response
artifact from disk. Workspace artifacts are read with `list_pcb_generation_artifacts` /
`read_pcb_generation_artifact` by artifact ID, JSON Pointer and item limit: placement timing, DRC,
soft constraints, patches, graphs and checkpoints; a compact ref keeps the artifact ID, schema
version, hash and workspace-relative path. `max_items` bounds only list length, not the size of each
item, so `read_pcb_generation_artifact` also has field projections: `fields` keeps only the named
top-level fields and `drop_fields` removes bulky ones (both apply to the object the pointer hits itself
and to each element of an array); when the field names are unknown, `projection="field_names"` returns
the field names and the JSON byte size of each field without returning any leaf content. This way a
single oversized `component_blocks` entry no longer has to be saved to disk and read with `jq`.
`plan_pcb_initial_layout` returns a `plan_id` of a `pcb_layout_plan.v1` on a workspace candidate, and
`layout_pcb_workspace` accepts only that `plan_id`; the server verifies freshness and then replays the
operations. Every PCB apply accepts only the planner's `plan_id` and apply-time parameters; it accepts
no planning parameters and does not re-solve. Patch receipts are explicitly declared as
`patch_receipt.v3`, so consumers no longer guess the type from a `patch-*.json` file name alone.

The intended default write surface is explicit, auditable symbol/wire/label/no-connect operations.
The compiled presentation-plan interfaces (including `compile_schematic_presentation`) have been
removed from the MCP tool surface and the normal generation flow, and the unused one-shot compiler
implementation has been deleted as well. Only the bounded layout, reroute, frame and
`apply_presentation_transaction` interfaces are used now; all of them must maintain the topology
guard.

PCB generation currently supports, in an isolated candidate workspace: ordinary and source-bound
special-route candidates, tracks and arc tracks on the board's declared copper layers,
through/blind-buried/microvias, footprint move/rotate, bounded joint repair, straight/curved
`Edge.Cuts`, zone create/update/native fill, and post-fill evidence. Zone fill runs through a
KiCad IPC explicit-zone refill; without that provider the capability explicitly returns
unsupported. Every apply checks workspace/active board freshness, re-parses after saving, runs KiCad
DRC and confirms that the active board hash did not change. By default copper pours are created and
filled as a separate finishing mutation after track routing is complete and a routed candidate has
been chosen; they do not enter the pre-fill or repair feedback loop of ordinary layout/routing. After
filling, the actual `filled_polygon` is read to report islands, pad membership, estimated
cross-section copper necks and sampled return paths; this evidence does not replace field solving,
thermal simulation or manufacturing sign-off. Curves use deterministic polygonization with a
tolerance; analytic exact curves and 3D mechanical accessibility remain explicitly unsupported.

Schematic-to-PCB synchronization is not done by the MCP. After the user manually runs "Update PCB from
Schematic" in KiCad and saves, `create_pcb_generation_workspace_from_manual_update` takes the finished
`.kicad_sch`, the `.kicad_pcb` saved after the manual update, and a fresh
`sch_semantic_analysis_handoff.v1`. It first validates semantic artifact closure and the topology
fingerprint, then checks cross-file correspondence by reference + pin/pad number + net, and finally
creates an isolated candidate bound to every input hash. If presentation changed only the schematic
SHA and not the topology, the entry accepts the original semantic core and
`final_object_binding_receipt_path`, validating the receipt's handoff hash, final schematic hash,
topology and unique object binding without requiring the semantic core to be resent. A missing
semantic handoff returns `semantic_analysis_required`; a partial handoff opens only the scopes its
coverage lists explicitly. The board-only entry can still use `create_pcb_generation_workspace`. The
layout tool's input schema exposes every `board_outline_source` enum value, and the two generic PCB
patch tools expose the full discriminated-union schema keyed by `op`. `board_outline_source` must be
explicitly `existing_saved_edge_cuts`, `project_mechanical_spec`, `imported_enclosure_constraint` or
`user_confirmed_dimensions`; the value only declares provenance, and the board file must still already
have a closed, usable `Edge.Cuts`. When omitted, it returns `needs_user` /
`board_outline_source_missing`; the source is never defaulted just because an `Edge.Cuts` was
detected.

The board size is the user's decision, recorded in `pcb-board-outline.json` next to the project; the
write tool is `record_pcb_board_outline_intent`. There are two modes: `fixed` is a fixed size, where
the outline bbox must be equal within tolerance; `max_envelope` is a maximum size, where layout and
routing happen first without an outline and the outline drawn at the end must not exceed the limit.
When the user is unsure, the AI recommends a size using the `suggestion` returned by
`check_pcb_board_outline_intent` and asks the user, recording it after the user confirms. A recorded
decision can close the semantic `pcb.mechanical.board_outline` blocker at entry. The decision's
`mounting_holes` pin footprints by reference to an inset from a named outline corner or to an
explicit position, with their drill or pad size; `draw_pcb_workspace_board_outline` places and locks
them in the same transaction, and a moved, missing or wrongly sized hole fails as
`mounting_hole_mismatch`. An outline that exceeds the limit is rejected at draw time; publication
fails closed when there is no decision or the outline violates it.

`inspect_kicad_auto_records` and `clean_kicad_auto_records` view and clear old run records. Cleaning
defaults to `dry_run=true` and by default selects only temporary records such as staging/workspace;
when published history is explicitly included, it still keeps the active generation closure, the
schematic review bound to it, and sources, confirmations, waivers, profiles and design-data.
If the active pointer in an old `state.json` itself needs clearing, use `reset_kicad_auto_history`. It
first verifies by hash and copies the active generation's project spec, semantic manifest,
constraint/source refs and footprint/parameter/object semantic artifacts into
`.kicad-auto/design-data/detached-<generation-id>/`, then detaches the active run pointer and clears
the generation/review history; it fails closed when preservable semantics are missing or a hash does
not match.

`export_project_release` publishes a finished project into a checkout of its public repository
without its local Git history: it reads only what is committed at `HEAD` (published files that differ
from `HEAD` refuse with `release_source_dirty`) and takes an allowlist -- the KiCad project files and
sub-sheets, the libraries and 3D models they reference through `${KIPRJMOD}`, the sources
`export_project_sources` exported, and root README/LICENSE. Every other tracked path (prompts, run
notes, generation reports, kicad-auto side files, hand-added sources) is listed in `excluded` unless
named in `include`; `exclude` withholds selected paths (a source with a URL that is not meant for the public, for instance). The target keeps its dot paths (`.git`, `.github/`, `.gitignore`) and, when the
project has none, its LICENSE; every other file mirrors the export, and a dirty target refuses with
`release_target_dirty`. `mode="stealth"` also removes the hidden `kicad_auto_*` properties, the
`kicad_auto` key of the `.kicad_pro`, kicad-auto generator names and `.kicad_dru` rule names, then
refuses to apply (`release_trace_remaining`) while any kicad-auto mention is left in the resulting
tree; stealth files cannot be fed back into kicad-auto. The tool never commits or pushes.
Temporarily, while the workspace runs KiCad 10.99 nightly and releases are opened with KiCad 10.0,
every published KiCad file is written in the 10.0 format (`app/release_kicad10.py`; a construct
10.0 cannot express refuses with `release_format_unsupported`). Delete that step once KiCad 11 is
released.

The router builds a deterministic cardinal-grid A* from pad UUIDs and can explicitly enable 45-degree
octilinear moves with whole-segment collision checks; it inflates other-net pads/tracks/vias/keepouts
by track width + clearance. The two-terminal multilayer API can explicitly choose board copper layers
and through/blind-buried/microvias. Multi-pad ordinary nets can use a deterministic Euclidean MST or a
spanning tree based on real obstacle-aware pair route costs, planning edge by edge on a temporary
board and committing atomically as one workspace patch only after everything succeeds. After apply,
straight-track/through-via copper connectivity evidence is saved separately.

`plan_pcb_global_routes` provides fast read-only global planning for ordinary signal nets the caller
selects explicitly: on a coarse `F.Cu/B.Cu` grid it uses deterministic PathFinder-style negotiated
congestion and returns each MST connection's corridor, congestion hot spots and detailed-route order.
`plan_pcb_negotiated_routes` compiles these corridors into soft guides for detailed A*, records
node/edge/via resource occupancy, and in an isolated temporary candidate adjusts net order by blocking
dependency closure, accumulates detailed history cost and runs bounded rip-up/reroute. Only when the
whole group of nets succeeds does it return one atomic operation set of exact-ID removals + new
copper; `route_pcb_workspace_negotiated` then commits it once through a workspace transaction, saves
and re-reads, runs DRC and saves connectivity evidence per net. Existing copper may be deleted only
through UUID-backed track/via IDs that the caller provides explicitly; there is no fuzzy rip-up by net
name.

Normalized coarse capacity is still a layout/routability estimate, not a proof of exact channel width.
The special router uses source-bound profiles and post-route constraint validation, and does not pose
as a field-solver proof or automatic serpentine synthesis. Feedback-driven local trust-region
displacement freezes hard locks/anchors, releases incident copper by exact UUID, and commits the move
together with a full affected-net reroute as one workspace patch. The project does not integrate
Freerouting, KiCadRoutingTools or any other third-party autorouter candidate provider; the routing
runtime and roadmap remain an in-house closed loop.

## Toolset profiles

Profiles are `all` (default), `sch`, `pcb`, `sch-review` and `pcb-review`. Counts are not listed
here because they change with every tool: `kicad-auto-mcp --list-profiles` prints each profile's
tools from the runtime registry, and `server_info` reports the active profile's count.
`--profile` makes the process register only the tools one workflow needs:

```bash
uv run kicad-auto-mcp --profile sch
```

The environment variable `KICAD_AUTO_MCP_PROFILE` is equivalent; `--profile` takes precedence.
`--list-profiles` prints each profile's full tool list. **Register only one profile per session**;
registering several gives the client their union, which is the same as not trimming at all.

On top of that, after `begin_schematic_generation_workflow` each phase exposes only that phase's
`allowed_api_ids` and emits `notifications/tools/list_changed`; the visible size of a single phase
drops to 20--33 tools (2.4k--10.4k tokens). Visibility is a context optimization; the server-side gate
is authoritative: a client that ignores the notification and calls an out-of-phase tool gets a
structured `tool_not_allowed_in_phase` rejection. The full design is in `docs/mcp-toolsets.md`.

## Running

```bash
uv sync
uv run kicad-auto-mcp
```

The PCB routing tools also need a release build of the Cargo workspace at the repository root
(`routing-engine` and `routing-review`):

```bash
cargo build --release   # at the repository root
```

The service looks upward from its install path for the workspace's `target/release/`; when the
binaries are elsewhere, set `KICAD_AUTO_ROUTING_ENGINE_BIN` / `KICAD_AUTO_ROUTING_REVIEW_BIN`.

Example Codex configuration:

```toml
[mcp_servers.kicad-auto]
command = "sh"
args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp --profile sch"]
env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
```

Set `KICAD_AUTO_REPO` to the local clone path. Do not commit a machine-specific path.

Claude Code discovers this service automatically through `.mcp.json` at the repository root; no
extra configuration is needed:

```json
{
  "mcpServers": {
    "kicad-auto": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "./kicad-auto-mcp", "kicad-auto-mcp"]
    }
  }
}
```

The committed `.mcp.json` keeps the default `all` profile. To trim per workflow, append
`"--profile", "sch"` (or `pcb` / `sch-review` / `pcb-review`) to the end of `args` and restart the
session. Claude Code already loads MCP tool schemas lazily, so profile sharding gains less on that
client than on Codex.

The service starts with the repository root as its working directory, which is why the relative path
`./kicad-auto-mcp` is used here; the file contains no machine-specific path and is safe to commit. The
first time the project is opened on a machine, Claude Code asks whether to trust this project-scoped
server; after confirming, restart the session to see the tools.

On the Claude Code side, the skills must be symlinked into `~/.claude/skills/` separately; the
repository does not do this automatically:

```bash
for s in /path/to/kicad-auto/skills/*/; do ln -sfn "$s" ~/.claude/skills/"$(basename "$s")"; done
```

### Route a PCB workspace

After applying the special routes, run `kicad-auto-mcp route-copper WORKSPACE` to fan out
poured rails. To follow fan-out immediately with a selected ordinary routing batch, add
`--signals ordinary.json` with the arguments for `plan_pcb_negotiated_routes`, for example
`{"nets":["SCL","SDA"],"selected_layers":["F.Cu","B.Cu"]}`. Each apply uses a fresh candidate
plan. The command saves zone fills and revisits any deferred plane left open after signal routing.
The JSON result includes per-net and whole-board opens from KiCad.
`board_connected` describes connectivity across all nets, including nets outside the batch.

### CLI fallback after an MCP disconnect

When a client loses its MCP connection mid-run, continue with `kicad-auto-mcp call`; do not write
your own script that imports `kicad_auto_mcp.server`:

```bash
uv run --frozen --directory "$KICAD_AUTO_REPO/kicad-auto-mcp" kicad-auto-mcp call list_schematic_refs --json args.json --expect-build 8d99f92
```

The call goes through the same `tools/call` handling as a stdio client: input schema validation, the
workflow phase gate (reading the on-disk phase from `--workflow-schematic` or the `schematic_path` in
the arguments), response compaction and output schema validation. `--json` accepts a file, `-`
(stdin) or inline JSON starting with `{`, defaulting to `{}`. stdout prints one
`kicad_auto_mcp_cli_call.v2` envelope. `arguments` contains the request object as parsed from JSON. `build` records the `git_sha`, `dirty` and `dirty_paths` that
actually executed (looking only at `kicad-auto-mcp/src`, the dependency lock, and the `routing-engine`
and `routing-review` sources); `--out FILE` saves an extra copy. `--expect-build SHA` (or
`KICAD_AUTO_MCP_EXPECT_BUILD`) refuses to run when the executing source differs from that build, exit
3; `--allow-dirty` lets it through and records the differences in `build.differing_paths`. Other
exits: 0 success, 1 tool error, 2 arguments unreadable. The MCP server itself also pins its build
identity at startup; `server_info`'s `build_git_sha` / `build_dirty` describe the code the process
loaded, not a HEAD that moved afterwards.

Every `call` appends one `kicad_auto_mcp_cli_run_log.v1` record to
`<project>/.kicad-auto/run-logs/<session>.jsonl`: `tool`, `started_at`, `duration_ms`,
`build_git_sha` / `build_dirty`, `is_error` (with `error_code`), `exit_status`, the arguments'
`args_sha256` (only the hash is stored, not the arguments) and the envelope's `output_path`. The
project is the nearest `*.kicad_pro` directory containing the first path among the arguments'
`project_path` / `project_root` / `schematic_path` / `board_path` / `pcb_path` (then
`--workflow-schematic`); a workspace path inside `.kicad-auto` is attributed to its enclosing project;
when there is none it writes to `~/.kicad-auto/run-logs`. The session name comes from `--session`, then
`KICAD_AUTO_MCP_SESSION_ID`, and otherwise defaults to the UTC date. Without `--out`, the envelope is
written to `run-logs/<session>/<UTC time>-<tool>.json`. `--no-run-log` or `KICAD_AUTO_MCP_RUN_LOG=off`
turns off both the record and the default envelope file; a failed log write only warns on stderr and
does not change the exit.

Open the root `.kicad_sch` to read or review the hierarchy. `read_schematic_graph` lists placed
sheet instances. Use their `sheet_path` or `name_path` with the `sheet` scope of
`read_schematic_slice`. Full graphs expose sheet pins, bus segments, entries, aliases and declared
members. Reused sheets carry instance-specific references and units. The root KiCad netlist supplies
electrical connections, including individual bus members. Review snapshots cover all reachable sheet
files. Schematic authoring and geometry edits target one physical file per operation.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `KICAD_AUTO_MCP_PROFILE` | Which tool profile to register; `--profile` takes precedence. |
| `KICAD_AUTO_MCP_EXPECT_BUILD` | Default `--expect-build` for `kicad-auto-mcp call`. |
| `KICAD_AUTO_MCP_GIT_SHA` | Overrides the build SHA reported by `server_info` / the CLI envelope (for non-git deployments). |
| `KICAD_AUTO_MCP_SESSION_ID` | Client session identifier, written verbatim into `client_session_id` in local profiling records. One server process serves several agent sessions, and `server_session_id` cannot tell them apart. Also the default session name for the `kicad-auto-mcp call` run log. |
| `KICAD_AUTO_MCP_RUN_LOG` | When set to `off`, `kicad-auto-mcp call` writes neither the run log nor the default envelope file. |
| `KICAD_AUTO_MCP_RUN_LOG_DIR` | Run-log directory when the arguments contain no project path; defaults to `~/.kicad-auto/run-logs`. |
| `KICAD_AUTO_LIBRARY_INDEX_CACHE` | Cross-process library index cache directory; defaults to `~/.kicad-auto/cache/library-index`; set to `off` (or empty) to disable. |
| `KICAD_AUTO_GLOBAL_LIBRARY_ROOT` | Global component library root; defaults to `~/.kicad-auto/library`. |
| `KICAD_AUTO_ROUTING_ENGINE_BIN` / `KICAD_AUTO_ROUTING_REVIEW_BIN` | Paths to the routing engine and copper checker binaries; by default each crate's `target/{release,debug}` is searched upward from the install path. |
| `KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` | Global component library config file; defaults to the in-package `resources/global-library.json`. |
| `KICAD_SYMBOL_DIR` / `KICAD_FOOTPRINT_DIR` | On-disk fallback roots when no KiCad library tables are configured. |

The library index cache is validated against "effective library tables + the mtime of each symbol
library file + the mtime of each `.pretty` directory", so adding/removing/replacing a footprint
invalidates it automatically. It cannot see a `.kicad_mod` rewritten in place; in that case clear it
with `refresh_footprint_index`. The index also carries each footprint's `descr`/`tags` and each
symbol's `ki_keywords`/description (KiCad 8+ `Description`, older `ki_description`), default
Footprint, `ki_fp_filters` and pin names, so `search_footprints` / `search_symbols` can match
descriptive words that never appear in the library ID (`tactile`, `6mm`, `SOT-23-5`, `FLG`). The cache
format is `kicad_auto_library_index.v2`; old v1 cache files are not reused and are rebuilt
automatically on first use.
