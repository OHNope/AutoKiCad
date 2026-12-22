# Stage 2: Sources and Component Decisions

Enter with a requirements receipt and no blocking confirmation. Exit with exact core MPN/source
evidence, applicable functional-block contracts, and parameter decisions persisted in staging.

## Sequence

1. Partition independent component research by functional ownership when parallel workers are
   available ([concurrency.md](concurrency.md)).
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
4. Acquire each exact MPN's source local-first, as in
   [sources-footprints.md](sources-footprints.md#source-ingestion): user-supplied private material
   first, then the global library, and only then external acquisition.
5. Make sure every core MPN has a structured datasheet extraction before step 10 and before
   Stage 3. Nothing in sch-generation produces one. Check each core MPN with
   `../datasheets/scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>`; never
   test for `<MPN>.json` by hand. When it exits 2 for a persisted datasheet, run `$datasheets`
   for that MPN now: write the extraction JSON, then persist it with
   `../datasheets/scripts/datasheet_extract.py publish --project-root <root> --mpn <MPN> --extraction <file> --source-pdf <persisted pdf>`,
   which refuses a score below 6.0. Cite each provenance `revision` exactly as the persisted
   source records it, or `revision_unavailable: true` when that revision is empty
   (`../datasheets/references/extraction-schema.md`).
6. Run `../datasheets/scripts/design_rules.py brief --part <MPN>...` once for all core MPNs, with
   `--interface` for each interface the board has. Carry its `rules` and `notes` into the blocks and
   parameters below, citing the listed page. Take each entry of `asks` from the requirements, or put
   it in the confirmation queue when the answer changes the circuit; keep the user's exact words,
   because Stage 4 records the answer with `source: user` and those words as `statement` (nothing
   under `.kicad-auto/` can be its source). Parts in `without_rules` get their
   conditions from the datasheet.
7. Instantiate only functional-block contracts triggered by requirements and selected parts
   ([functional-blocks.md](functional-blocks.md)).
8. Record every value/parameter with a status from
   [sources-footprints.md](sources-footprints.md#value-policy). Do not implement an ad hoc second
   calculator.
9. Merge validated worker decisions into `source_refs.json`, `parameter_results.json`,
   `project_spec.json`, `topology_draft.json`, confirmations, and errors. When a confirmation is
   consumed by semantic analysis, set its `semantic_partitions`; use an explicit empty array for
   a decision that has no semantic-partition dependency. Persist explicit empty `items` arrays
   where required. Each selected core device is one `project_spec.core_parts` entry with its exact
   `mpn` and `component_ref`; do not duplicate it into `items` or a second component list, and do
   not write `topology_spec.json` here.
10. Synthesize `project_spec.board_spec` from the core-part extractions with
   `board_spec.py --project-spec <staging>/project_spec.json --project-dir <root>`. It edits the
   working `project_spec.json` in place; never run it after `source_mpn_evidence` completes. An
   unchanged `board_spec` with core parts present means an extraction is missing: return to
   step 5.
11. Run `bundle.py validate-artifact --staging <staging>`. Then call
    `validate_source_evidence_closure` with `source_refs_path=<staging>/source_refs.json` and the
    current phase token and submit its `output_artifacts`. A failed closure returns no binding:
    fix its findings and call it again.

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
