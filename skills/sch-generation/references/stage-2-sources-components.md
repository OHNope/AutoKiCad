# Stage 2: Sources and Component Decisions

Enter with a requirements receipt and no blocking confirmation. Exit with exact core MPN/source
evidence, applicable functional-block contracts, and parameter decisions persisted in staging.

## Sequence

1. Partition independent component research by functional ownership when parallel workers are
   available. Keep one orchestrator, store common immutable inputs once by content hash, dispatch
   with `fork_turns="none"`, and validate every returned receipt and packet using
   `worker-result-packet.md`.
2. Before choosing each core device, state its need (category, attributes, tags) and call
   `resolve_component_preferences` once for all of them
   ([component-preferences.md](component-preferences.md)). A `hit` is adopted by tier: project
   before global, then the most specific entry. When a `prefer` hit cannot be used because its
   evidence or library resolution is unavailable, choose another part and record a `deviation`
   naming the preference id and the reason. A `must` hit that cannot be used is a blocker or a
   confirmation, never a silent substitution, and a `conflict` is a confirmation. Check every
   part you choose freely with `proposed_mpn` and do not use one reported `avoided` or
   `conflicts_with_must`.
3. Preserve user-selected core parts unless evidence creates a conflict. Bind each non-generic core
   device to an exact MPN/manufacturer and persisted datasheet, reference design, approved profile,
   or equivalent source.
4. For each exact MPN, first persist explicitly user-supplied private material with
   `source_store.py ingest-private` as described in `sources-footprints.md`. Otherwise perform the
   mandatory global-library lookup/materialization before any web, browser, URL, PDF, or local-file
   acquisition action.
5. Consume the exact-MPN resource chain in order: structured extraction, cached per-page text,
   cached render/image, then original PDF.
6. Make sure every core MPN has a structured datasheet extraction before step 10 and before
   Stage 3. Nothing in sch-generation produces one. Check each core MPN with
   `../datasheets/scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>`; the
   extraction file name is derived from the MPN, so never test for `<MPN>.json` by hand. When it
   exits 2 for a persisted datasheet, run `$datasheets` for that MPN now: write the extraction
   JSON, then persist it with
   `../datasheets/scripts/datasheet_extract.py publish --project-root <root> --mpn <MPN> --extraction <file> --source-pdf <persisted pdf>`,
   which scores it, refuses a score below 6.0, publishes it globally and links it into the
   project. Cite each provenance `revision` exactly as the persisted source records it, or
   `revision_unavailable: true` when that revision is empty (`../datasheets/references/extraction-schema.md`).
   Without extractions `board_spec.py` merges nothing and Stage 3's
   `placement_evidence.py collect` reports `degraded` for every core part.
7. Instantiate only functional-block contracts triggered by requirements and selected parts.
   Resolve concrete pins, values, roles, and evidence; contracts prevent omissions but are not
   chip-specific templates.
8. Record every value/parameter as `source_selected`, `user_confirmed`,
   `calculation_required`, or `blocked`. Do not implement an ad hoc second calculator.
9. Merge validated worker decisions into `source_refs.json`, `parameter_results.json`,
   `project_spec.json`, `topology_draft.json`, confirmations, and errors. When a confirmation is
   consumed by semantic analysis, set its `semantic_partitions`; use an explicit empty array for
   a decision that has no semantic-partition dependency. Persist explicit empty
   `items` arrays where required. Each selected core device is one `project_spec.core_parts` entry
   with its exact `mpn` and `component_ref`; do not duplicate it into `items` or a second
   component list, and do not write `topology_spec.json` here.
10. Synthesize `project_spec.board_spec` from the step 6 core-part datasheet extractions
   with `board_spec.py --project-spec <staging>/project_spec.json --project-dir <root>`. It edits
   the working `project_spec.json` in place, which is safe here because the requirements receipt
   is a frozen copy; never run it after `source_mpn_evidence` completes. This is
   the board-level maxima (`max_working_current_amps`, `max_concern_frequency_hz`) that Stage 1
   could not write eagerly; the script is additive and leaves an existing `board_spec` untouched
   when no component contributes a value. An unchanged `board_spec` with core parts present means
   an extraction is missing: return to step 6.
11. Run `bundle.py validate-artifact --staging <staging>` and fix every error. Then call
    `validate_source_evidence_closure` with `source_refs_path=<staging>/source_refs.json` and the
    current phase token. A passed closure returns `output_artifacts` holding the
    `source_mpn_evidence_receipt`; submit them to `complete_schematic_generation_phase`. A failed
    closure returns no binding: fix its findings and call it again.

## Exit blockers

- unresolved exact core MPN or variant;
- missing/mismatched core-device evidence;
- source conflict or unsafe substitution;
- calculation-required value needed to author safely;
- unresolved user/organization lock conflict, or an unusable `must` preference or unresolved
  preference `conflict` without a confirmation;
- incomplete worker evidence hash/locator closure;
- a core MPN with a persisted datasheet but no structured extraction.

Do not enter library resolution while a core decision or required parameter is blocked.
