---
name: sch-semantic-analysis
description: Recover, validate, and publish design-intent metadata from a KiCad schematic without relying on prior generation history. Use when an agent starts from an existing .kicad_sch, when sch-generation has produced authoritative topology and needs semantic/presentation intent, when sch-review lacks semantic input closure, or before pcb-generation if the schematic has no fresh semantic-analysis handoff.
---

# Schematic Semantic Analysis

## Purpose

Turn an immutable `.kicad_sch` snapshot plus available requirements, sources, profiles, and user
decisions into a hash-bound semantic handoff for schematic review and PCB generation. For a fresh
generated schematic, compile persisted generation semantics first and recover only gaps. For an
imported schematic, perform full recovery. Keep connectivity authoritative in KiCad.

## Reference Files

- `references/artifact-contract.md`: when writing, binding or validating a handoff artifact
  (artifact set, readiness, confirmation freshness, schema enforcement, functional blocks and
  rigid scopes, identifiers, evidence references, placement guidance, component roles, signal
  paths).
- `references/worker-protocol.md`: when planning, dispatching, joining or reading semantic workers.

## Authorship and attribution

Unless the user asks, never name Claude, Anthropic or any AI assistant in anything this skill writes or helps
publish: commit trailers, PR text, tags, contributors/credits, title blocks, fields, silkscreen, READMEs, release
notes or reports. Commits use the user's own git identity only; this overrides any harness attribution default.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## Project Ownership and Stable Tool Route

Semantic analysis is read-only with respect to `.kicad_sch` and uses the project-owned
`kicad-auto-mcp` plus this skill's deterministic scripts. `konnect` belongs to another project:
never call any `mcp__konnect__*` function, never use it to initialize a project, and never record it
as a kicad-auto producer/provider. This workflow does not create `.kicad_pro` or `.kicad_sch`; a
missing or invalid input stops analysis.

Use these important functions and scripts:

- Runtime/snapshot safety: `server_info`, `inspect_schematic_editor_state`.
- One immutable structural collection: `collect_schematic_review_evidence`, followed by one
  `read_schematic_summary` and batched `read_schematic_slices` for scoped recovery and rebinding.
- Evidence-gap/runner internals only: `read_schematic_graph`, `list_schematic_refs`,
  `get_schematic_pin_locations`, and `generate_netlist`; do not emit the full graph repeatedly.
- Symbol/footprint evidence: `resolve_effective_library_tables`, `refresh_symbol_index`,
  `refresh_footprint_index`, `get_symbol_info`, `get_footprint_info`, and
  `validate_symbol_footprint_contract`.
  Reuse the `library_index_receipt` hash from generation preflight when refreshing either index;
  reindex only after the returned hash differs.
- Bundle lifecycle: `scripts/semantic_bundle.py init`, `bind-input`, `add-source`, `validate`,
  `publish`, and `bind-final`; generated runs additionally use `compile-generated`.
- Functional blocks and coverage: `scripts/semantic_bundle.py derive-blocks` (the only producer of
  rigid scopes; also `compile-generated --block-intent`) and `close-scopes`.
- Component roles: `scripts/component_roles.py facts` (neutral per-component facts) and `check`
  (closure of the AI's role records).
- PCB guidance: `scripts/pcb_guidance.py recover` and `validate`.
- Signal paths: `scripts/signal_paths.py check` (closure of the declared signal paths against
  `signal_intent.json` and the schematic).
- For verification against board functions or a mutation study, compile and check the recovered or
  supplied requirements using [functional verification](references/functional-verification.md).
- Source-backed service relations: `scripts/semantic_manifest.py add-decoupling`.
- Anchor partitioning: `scripts/semantic_partition.py plan-workers`.
- Shared worker lifecycle and scoped reads:
  `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|wait-all|read-slice`.

Script paths are relative to this skill's directory; sibling skills sit next to it. The
`python3 scripts/<name>.py` form works with any interpreter: inside a kicad-auto checkout it re-runs
itself under `uv run --frozen --project <kicad-auto>/kicad-auto-mcp` (so `uv` must be on `PATH`);
an installed skill re-runs through `kicad-auto-mcp python`.

Use live discovery only to confirm these named functions and their schemas after a
backend/configuration change; never enumerate all MCP tools during normal analysis. A missing
required function is a capability/restart gap; do not search another server for a substitute.

## Operating Rules

1. Never modify the source schematic. Freeze its hash and derive all analysis from that snapshot.
2. Prefer persisted generation semantics when they are fresh and uniquely rebound. Re-analyze only
   missing, stale, or unbound scope; never silently replace a user-confirmed or source-backed claim.
   Confirmation freshness uses the handoff's normalized projection and partition dependency map:
   an unrelated decision may require only a rebind, while a touched ID reanalyzes the listed
   semantic partitions. A circuit change since analysis -- connectivity, net names,
   or a semantic field on an electrical part such as MPN -- classifies as `reanalysis_needed`; its `affected_object_refs`
   name the objects to re-analyze. Project netclass changes preserve freshness. For revised pinless
   mechanical parts, `rebind_needed` lists the old and new values by reference. Run
   `rebind_semantic_handoff` to refresh object references and footprint contracts. The prior
   role description stays in the handoff and the revisions are recorded in its provenance.
3. Derive electrical facts from the schematic graph/netlist. Do not infer functional membership
   from block frames, coordinates, reference prefixes, net names alone, or visual proximity alone.
4. Require datasheet, reference-design, organization-profile, or user evidence for chip-specific
   pin roles, required peripherals, parameter claims, and PCB `must` constraints. AI inference may
   create a candidate with confidence and provenance, but cannot create authoritative evidence.
5. Preserve uncertainty. Missing requirements, ambiguous devices, unclear service relations,
   mechanical intent, and special-net classification become coverage gaps or confirmation items.
6. Do not mark the handoff complete while an object or relation used by PCB guidance is missing,
   ambiguous, stale, or unsupported.
7. When compiling `pcb_guidance.v3`, split flow-through/direct-connectivity requirements into
   `schematic_constraints` with source authority and object refs. Keep PCB-only adjacency,
   distance, length, layer, return-path, and keepout geometry in `deferred_pcb_checks`; a
   high-confidence source-backed `must` constraint is eligible for the schematic hard gate.
8. Compile `power_tree.v1` when the design contains power rails. Preserve exact net identity,
   source/sink pin roles, decoupling ownership, evidence, and forbidden bridges. Same-voltage
   independent domains must be separate schematic nets; unresolved direction or exact-MPN/module
   pinout is a blocking power scope, not a candidate routing hint.

## Parallel Recovery Boundary

After the orchestrator freezes one immutable input hash, select the route:

- `generated_compile`: run `compile-generated` first (it already derives decoupling relations and
  the power tree from the connectivity contract), write the block intent and run `derive-blocks`,
  then recover only the remaining `gap_scopes`. `plan-workers --analysis-mode generated_compile`
  returns `serial_orchestrator` for a single-page design under 60 components: recover those scopes
  yourself and record them with `close-scopes --recovered-serially`; dispatch workers only above
  that threshold;
- `imported_recovery`: recover source/MPN evidence, symbol-footprint contracts, and primary anchors,
  then dispatch the read-only anchor scopes that jointly cover blocks, interfaces, services, and
  placement guidance.

Outside the generated serial route, use the scale-aware plan from
`semantic_partition.py plan-workers`: a single-page design with fewer
than 30 components, at most one interface, and no complex power tree uses one `semantic.scope.all`
worker; multi-page, multi-interface, or complex-power designs use one worker per top-level primary
anchor. Never split an anchor into separate blocks/interfaces/decoupling/guidance workers or arbitrary
raw-file slices. One selected worker owns all applicable semantic result kinds for its bounded object
set. External-interface connectors own attached protection and interface guidance, power converters/
LDOs own input/output capacitors, and MCU/SoC/module anchors own local decoupling, reset/boot/strap,
and antenna scope. Workers receive hash-bound shared inputs, non-overlapping scopes, and
`fork_turns="none"`; they never modify shared state. If a worker cannot be started, record its gap
and recover it serially; do not silently drop it. Dispatch, receipts, joins and packet reads follow
`references/worker-protocol.md`.

Keep input freeze, authoritative object rebinding, conflict resolution, artifact merge,
`semantic_bundle.py validate`, final binding, and publish under one serial owner. Reject a worker
result if its schematic/input hash changed or if its scope conflicts with another result; preserve
the conflict as uncertainty instead of choosing silently. Parallel drafts do not constitute a
semantic handoff until the serial owner validates and publishes them.

## Context Reset at Workflow Steps

Authoritative state is the staging bundle on disk. Between workflow steps you may drop the history
and re-derive from staging; never compress it into a prose summary first. Recovered semantics that
exist only as a conversational summary are unbound claims this skill refuses to publish.

Carry across a reset only these fields, verbatim:

- the user's request, the selected route (`generated_compile` or `imported_recovery`), and
  `analysis_id`;
- project root, `.kicad_sch` path, staging path;
- the frozen schematic hash, topology fingerprint, and bound input artifact hashes;
- `kind` + `path` + `sha256` for each artifact already written or bound with `bind-input`;
- the anchor plan path, plus which anchor scopes are dispatched, joined, or recorded as gaps;
- open confirmation IDs.

Re-derive everything else from staging; re-read bounded slices through
`python3 ../sch-generation/scripts/worker_protocol.py read-slice`, never from memory. Record a
worker gap, an unstartable dispatch, or a scope recovered serially in staging before any reset
(`close-scopes --recovered-serially` writes `coverage.recovered_serially`). Once a worker result is
joined, keep its packet path and hash and drop the receipt body.

## Workflow

1. Resolve, freeze, and select the analysis route.
   - Require project root and one `.kicad_sch`; report hierarchy, buses, unresolved multi-unit
     devices, and hidden-power ambiguity as unsupported or scoped gaps.
   - Locate any fresh generation handoff, prior semantic handoff, project spec, sources/profiles,
     constraints, footprint assignments, and confirmation state.
   - Record the schematic hash, normalized topology fingerprint, tool versions, and every input
     artifact hash before analysis.
   - If fresh generation artifacts are present, initialize with `--mode generated`, run
     `compile-generated`, and map only its gap scopes onto the top-level anchor plan. Otherwise
     initialize imported recovery, recover the primary anchors, and build the same anchor plan.

2. Collect authoritative structure.
   - Call project-owned `collect_schematic_review_evidence` once to collect the immutable graph,
     object refs, pin facts, normalized netlist, ERC/static summaries and artifact refs. Use one
     `read_schematic_summary` and a single `read_schematic_slices` batch for subsequent bounded
     access; carry the returned snapshot binding into every affected-slice query.
   - Rebind persisted object refs by UUID/`mcp_ref` first. Mark missing or ambiguous bindings;
     reference text or coordinates alone are not sufficient for destructive or authoritative use.

3. Recover semantic intent.
   - Identify functional blocks, ordered members, boundary ports, interfaces, endpoint roles,
     local nets, flow, and served-pin relationships from connectivity, device roles, requirements,
     and evidence.
   - Recover primary anchors before dispatch or block assignment. Each top-level block must have exactly one
     `anchor_object_ref` and `anchor_kind`: IC/MCU/SoC/module, power converter/LDO, an
     external-interface connector that is an independent boundary, or the transistor of a
     discrete level shifter. Publish
     `parent_block_id`, `block_level` (`top_level` or `subfunction`), and `service_relations` for
     every block. Top-level anchors have `parent_block_id=null`; a subfunction has the same anchor
     as its parent.
   - Assign passive and control circuits by graph-derived service relationships, never by physical
     proximity, reference prefix, existing frames, or net names alone. EN/BOOT/strap control
     belongs to its MCU/SoC/module; decoupling to its served IC power pins; LDO capacitors to the
     LDO; and USB-C CC/VBUS protection/ESD to the connector interface. For interface ESD also
     serving an MCU, keep connector ownership and record the protected downstream endpoint.
     Multiple served anchors without a unique explicit interface/power relation are
     `shared_boundary`/coverage evidence, not a new passive-only block.
   - A user-declared independent passive/control module is the only exception. Record a
     `user_confirmed` reason; otherwise an unanchored or passive-only top-level candidate fails
     validation or is downgraded to a subfunction/boundary finding. Subfunctions may retain useful
     names such as `boot_reset`, `native_usb`, or `decoupling`, but do not imply a peer frame.
   - Every functional block must publish `rigid_block_scope.v2`, produced only by
     `semantic_bundle.py derive-blocks` from a `semantic_block_intent.v1` document; never parse the
     `.kicad_sch` or hand-write UUID lists. Kinds, scope shape, members, imported-run hints and
     mechanical parts: `references/artifact-contract.md` "Functional blocks and rigid scopes". A
     same-name global label is boundary evidence only; it must never claim remote geometry. The
     final presentation receipt compares this scope with the native KiCad group and blocks on
     missing or unowned UUIDs.
   - Recover first-class service relations such as `decoupling_service`; bind provider and consumer
     pins, rail, evidence, confidence, and the approved constraint-profile ID.
   - Bind each power-tree endpoint to the graph-derived net and pin facts. A pin labelled `3V3`,
     `VDD`, or `OUT` is not promoted to source/sink without datasheet or user evidence.
   - Classify PCB-relevant nets only with evidence. Unknown is safer than guessing. A
     single-ended signal's class goes on its signal path (next step); `pcb_guidance.v3`'s
     `special_net_classification` holds only differential pairs (entry shape:
     `references/artifact-contract.md`). On a 2-layer board with no defined stackup, declare
     coupling and equal length only -- never impedance -- because there is no impedance to control
     without a stackup.
   - Declare signal intent and signal paths (`references/artifact-contract.md` "Signal intent and
     signal paths"). A generated run already has `signal_intent.json` (`compile-generated` copies
     it); a recover run writes `<staging>/signal_intent.json` (`signal_intent.v1`, with
     `analysis_id`) together with the paths. Write one signal path per member signal, a direct one
     with `series_elements: []`, and list in `non_series_passives` every two-pin passive between two
     signal nets that is in series on no path. Put `signal_paths`, `non_series_passives` and
     `special_net_classification` into one JSON object, the `--signal-declaration` of
     `pcb_guidance.py recover`.
     - Run `python3 scripts/signal_paths.py check --staging <staging> --schematic <kicad_sch>`
       until it exits 0 (`pass`). On a conflict fix the step its `return_to` names
       (`stage_4_topology` or `requirements`); never move a part between blocks or change an owner
       here to make the paths close.
   - Recover mechanical anchors, placement locks, edge intent, proximity/service constraints, and
     other PCB guidance only from project/user/source evidence.
   - Compile device-level placement through `scripts/pcb_guidance.py` from exact-MPN datasheet
     placement requirements plus uniquely rebound schematic objects. Generated runs consume fresh
     placement-analysis evidence; imported runs recover equivalent inputs. Neither route may
     invent placement evidence.
   - Classify every component yourself, one by one, and write one record per reference into
     `<staging>/component_roles.json` (`component_roles.v1`; fields:
     `references/artifact-contract.md` "Component roles"). No program decides what a part is.
     - Start from `python3 scripts/component_roles.py facts --schematic <kicad_sch> --output
       <file>`. Read the facts, and where they do not settle it, look the part up through the
       `datasheets` skill and the source store (a web page persisted with `source_store.py add
       --url` is a valid source).
     - A vertical header or top-entry JST-XH (`B*B-XH`) mates `up`, so its connector intent is
       `vertical`/`up`, never `outward`; side-entry `S*B-XH` is `right_angle`/`outward`.
     - Only what you genuinely cannot decide goes into `needs_user` (one question per record).
       Ask all open questions at once in one batched question, record the answers as
       `user_confirmed` sources, and drop the `needs_user` fields.
     - Run `python3 scripts/component_roles.py check --staging <staging> --schematic <kicad_sch>`
       until it reports `closed: true`, then run `pcb_guidance.py recover` and `validate` with the
       roles, signal intent, semantic manifest and (recover) signal declaration (flags: `--help`;
       inputs: `references/artifact-contract.md` "Recovery input for `pcb_guidance.py recover`").
       Recover writes the complete `pcb_guidance.v3` into `--staging` and merges its placement
       scopes into the staging's coverage (readiness recomputed, the scopes derive-blocks closed
       kept), signal path closure included; edit neither file by hand.
   - Publish directional relations (`left_of`, `right_of`, `above`, `below`), access intent,
     served pin/pad groups, distance bounds, and physical/land-pattern/keepout envelopes as
     first-class guidance. Do not collapse them into an undirected functional block.

4. Audit coverage.
   - Compare recovered artifacts against actual components, interfaces, power-pin groups,
     footprints, and relations in the graph.
   - Separate `file_fact`, `source_supported`, `user_confirmed`, `import_inferred`, and `unknown`
     provenance. Record confidence and evidence refs for every inferred item.
   - Compile `covered_scopes`, `degraded_scopes`, `blocked_scopes`, and unresolved confirmation
     items. A partial handoff is useful evidence but cannot unlock the missing PCB scopes.
   - Missing exact MPN, variant conflict, non-unique binding, stale source hash, or unsupported
     authoritative evidence blocks the affected `pcb_placement.*` scope. AI inference remains a
     `candidate`; only datasheet/source/organization evidence or a fresh user confirmation may
     publish PCB `must`.
   - `pcb_ready=true` requires `pcb_placement.antenna` to be closed (`not_applicable` for a design
     with no onboard antenna), `pcb_placement.component_roles` to be `complete` (a record for every
     placed component and no open `needs_user`) and `pcb_placement.signal_paths` to be `complete`
     (signal path closure `pass`). The handoff validator rejects a ready handoff that leaves any of
     them open.
   - Every artifact has exactly one accepted schema (`references/artifact-contract.md` "Schema
     enforcement"). An old-format handoff fails validation, rebind and every PCB consumer with
     `semantic_binding_invalid`; re-run the analysis instead of editing versions.

5. Publish the immutable handoff.
   - For both generated and imported schematics run `scripts/semantic_bundle.py init` (the
     standalone path uses `analysis_id` and never a synthetic `generation_id`), bind every consumed
     input with `scripts/semantic_bundle.py bind-input --staging <staging> --kind <kind> --artifact <path>`,
     which copies external files into the bundle. `pcb_guidance.py recover` records its own consumed inputs.
     Write the artifact set defined in `references/artifact-contract.md`, run
     `scripts/pcb_guidance.py validate`, then run `scripts/semantic_bundle.py validate` and
     `publish`. Both commands derive the state from errors, readiness, coverage and closure. Use `bind-final` for the final unique object-binding receipt. Publish atomically
     under `.kicad-auto/design-data/semantics/<analysis-id>/`.
   - The init handoff stores the normalized confirmation projection and partition dependency map;
     mark explicitly unowned confirmations with `semantic_partitions: []` so later decisions do
     not invalidate unrelated semantic partitions. Without a confirmation queue, omit
     `--confirmation-state-sha256`; init binds the empty projection.
   - Before either `validate` or `publish` succeeds, require the semantic presentation contract to
     close in one pass: `member_object_refs` exactly equals the movable-symbol object refs in each
     rigid scope; every top-level anchor is a member; every subfunction inherits its top-level parent anchor without listing it;
     every subfunction member and owned UUID is merged into that parent's complete scope; and
     top-level scopes compile to non-overlapping final native-group UUID sets. Fix these errors
     before entering generation presentation; do not defer them to final bundle validation.
   - Publish explicit `coverage.readiness.schematic_ready` and `pcb_ready`. A generated handoff may
     be globally `partial` yet `schematic_ready=true` when only PCB mechanics/guidance are missing.
     Publish global `ready` only when both readiness gates and artifact closure are complete.

6. Hand off to callers.
   - For `sch-generation`, require `schematic_ready=true`; return semantic and presentation intent
     bound to the frozen topology. Do not block on PCB-only gaps.
   - The handoff published before schematic presentation is provisional, though it stays `fresh`
     (`freshness_basis: "field_projection"`) through presentation edits; readers bind its
     objects to the current snapshot themselves, and generation's `finalize-and-publish` binds
     them to the final bytes. No rebind or `bind-final` follows a presentation edit. Do not
     mutate or republish the projection-bound core.
   - For an imported schematic, run `sch-review` against the schematic plus this handoff before
     asking the user to update the PCB manually in KiCad.
   - For `pcb-generation`, require `pcb_ready=true` before the verified manual-update workspace
     entry. Never fall back to an unanalysed or schematic-only-ready handoff.

## Stop Conditions

Stop with `partial`, `blocked`, or `needs_user` on stale inputs, ambiguous object binding, missing
core-device evidence, unresolved functional-block membership required by PCB placement, unknown
special-net classification required by routing, missing constraint provenance, unsupported
schematic structure, or a high-risk confirmation. Report the smallest action that can close each
gap.
