# Stage 1: Requirements, Staging, and Workflow

Enter with the user request, project root, and target `.kicad_sch`. In a parent monorepo, first
select exactly one child directory as the project root; do not treat the monorepo root as the
workflow root. Exit only when capability and environment preflight pass, the mode is explicit,
staging exists, and one persistent workflow is bound to the target.

## Sequence

1. For a new functional child in a monorepo, read `multi-subproject-git.md`, create/select its
   dedicated `<subproject-slug>` branch (no `codex/` or other agent prefix), and ensure its directory has no inherited
   `.kicad-auto/` control-plane state. Carry the branch and child root in the orchestration record;
   do not invent fields in a typed generation artifact.
2. Call `server_info`. Require the project-owned server and every named capability needed through
   the next stage.
3. Inspect editor state. Stop on unsaved or conflicting KiCad GUI state.
4. For `new`, ensure a real `.kicad_pro` exists:
   - use `initialize_kicad_project` when missing;
   - use `initialize_project_git_repository` for an existing non-Git project;
   - call `schematic_generation_preflight` before any source lookup, parsing, staging, or schematic
     write;
   - create a missing `.kicad_sch` only after preflight passes.
5. For `resume`/`revise`, follow `resume-revise.md`; match explicit state and hashes rather than the
   newest directory.
6. Normalize user `must` requirements, part/footprint locks, unsupported scope, and open questions.
   Select `new`, `resume`, `revise`, or explicitly requested `regenerate`. Record every component
   preference sentence of the prompt ("use X for the LDO", "no AMS1117", "0402 passives") in the
   project table with `record_component_preferences(scope="project")`, `source=user_request` and
   the sentence quoted verbatim as `statement`; a `must` is also projected into
   `project_spec.locks` from the `lock_candidates` of a follow-up `resolve_component_preferences`.
   A `revise` rerun of the same sentence is an idempotent no-op; a changed sentence replaces the
   old entry (`op: replace`). See
   [component-preferences.md](component-preferences.md).
7. Initialize exactly one canonical staging bundle at
   `.kicad-auto/staging/gen-<id>/`. The generation ID must use the `gen-<id>` form; do not create a
   second workflow-artifact directory or copy verified artifacts between generation directories.
   Persist known request facts in `project_spec.json` under their own typed fields—`requirements`,
   `locks`, `open_questions`, `core_parts`, and `mechanical_intent`—rather than overloading
   `items`; take the shape from [examples/project_spec.json](examples/project_spec.json) and
   `bundle.py schema --artifact project_spec`, never from another project's staging. Write the
   resumable draft to `topology_draft.json`: intended parts, exact endpoints/nets, block
   membership, locks, and open questions.
   Write the interface intent to `signal_intent.json` (`signal_intent.v1`, schema in
   `$sch-semantic-analysis` `references/schemas/signal_intent.v1.schema.json`) now, before any
   topology exists: per interface its `interface_id`, `host_refs`, `device_refs`, every member
   `signal` (the net name the topology will give it) with `class`
   (`clock|high_speed|data|low_speed|analog`), `direction`, `driver_side`, its `series_parts`
   (`ref`, `role`, `placement` `near_driver|near_receiver`; `[]` for a direct signal) and optional
   `match_group`, the interface's `match_groups` (`group_id`, `reference_signal`, `window_mm`,
   `evidence_refs`) and `evidence_refs`. Name parts by reference and signals by net name only,
   never pin aliases. List every signal of an interface, direct ones too (SD `CMD` and `DAT0-3`
   next to `CLK`); Stage 4 assigns series parts from it and Stage 5 resolves each signal into a
   signal path. A board without such interfaces writes `"interfaces": []`.
8. Begin one workflow with `begin_schematic_generation_workflow`, passing the same generation ID
   and (when requested by the runtime schema) canonical staging path. The begin call validates and
   binds the initialized `handoff_manifest.json`; all generation-owned phase artifacts must remain
   in that staging and their existing hashes flow directly into phase receipts. Or inspect/classify
   and resume the matching active workflow.
9. Run `bundle.py validate-artifact --staging <staging>` and fix every error, then call
   `build_requirements_receipt` with the requirements token and submit its `output_artifacts` to
   `complete_schematic_generation_phase`. The receipt (`requirements_receipt.v2`) holds frozen
   copies of `project_spec.json` and `signal_intent.json`; never bind `project_spec.json` itself,
   which Stage 2 keeps editing. A missing or invalid `signal_intent.json` fails the receipt.

The canonical staging path, generation ID, target schematic, and workflow identity are one binding.
Do not begin phase work while any member is absent or mismatched, and never create an unbound
"temporary" bundle for later attachment.

## Request-time user decisions

A request often already answers a question a later stage would ask: connector edge access ("all
connectors on the board edge, cables from outside"), a connector's mating face, a required project
symbol, an accepted substitution. Persist each such answer once, in Stage 1, so no later stage asks
again:

1. Store the user's sentence verbatim, with the date, as a project-private `user_confirmation`
   source:

   ```text
   printf '%s\n' '<date> user request: "<the sentence, verbatim>"' | \
     python3 scripts/source_store.py ingest-private --project-root <root> \
       --kind user_confirmation --stdin --filename <topic>-<date>.md \
       --title "User decision: <topic>"
   ```

   One file per decision topic. The printed `item` is a regular `source_refs` row
   (`source.private.<sha256>`); Stage 2 merges it into `source_refs.json` with the other sources.
2. Record it in `project_spec.requirements[]` with `source: "user"`, the sentence as `statement`,
   the row's ID as `source_ref`, and a `decision_topic` naming the later question it answers
   (`connector_edge_access`, `connector_mating_face`, `project_symbol`, ...). A decision that
   locks a part, footprint or symbol is also a `project_spec.locks[]` entry.
3. Stage 5 hands the decision to semantic analysis as evidence instead of letting it ask (see
   [stage-5-semantic.md](stage-5-semantic.md#request-time-decisions)).

Do not store an AI reading of the request as a user decision: if the sentence does not settle the
question, it stays an `open_questions[]` item and the later stage asks.

`topology_draft.json` is draft evidence. It is not semantic authority and never permits a tool to
infer an electrical connection that was not explicitly authored and verified. Only Stage 4's
`build_topology_write_receipt` writes `topology_spec.json`, once, from the applied topology
snapshot.

## Exit blockers

- invalid/missing project or schematic target;
- unsupported KiCad major/native format or empty/stale footprint index;
- missing project-owned capability;
- open/stale blocking confirmation;
- ambiguous active workflow/staging/revision;
- missing, non-canonical, or generation-ID-mismatched staging;
- unsaved editor state;
- hierarchy, buses, unsupported multi-unit behavior, or unresolved hidden power pins.

On any blocker, do not download sources or parse components. Persist one aggregate diagnostic and
stop.
