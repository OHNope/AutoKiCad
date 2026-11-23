# Stage 3: Library Contracts, Receipts, and Placement Evidence

Enter with frozen component/source decisions. Exit when every physical symbol has a current
table-resolved symbol/footprint contract and every exact core MPN has placement-analysis evidence.

## Sequence

1. Resolve effective symbol and footprint tables and current indexes. Keep
   `resolve_effective_library_tables` at `summary` and filter before asking for `full`. Find
   symbols with `search_symbols`; do not grep KiCad library files.
2. Normalize package intent by exact MPN, symbol identity, package family/code, pad/pin count, body
   size, pitch, exposed-pad intent, lock state, and datasheet-evidence hash.
3. Deduplicate only identical intents and submit the unique ones to `resolve_footprints_batch` in
   chunks of 10–20 ([sources-footprints.md](sources-footprints.md#footprint-precedence)); use the
   single-part candidate route only for an interactive one-off decision.
4. Hard-filter category/library, package geometry, pitch, pad count, exposed-pad intent, and
   pin-pad contract before ranking. Never construct or guess a library ID.
5. Require `disk_found`, table resolution, exact valid library IDs, and the exact symbol-pin to
   footprint-pad contract. Preserve user/organization locks without bypassing validation.
6. Create or consume a fresh resolution receipt bound to the selected symbol ID, exact footprint
   ID, datasheet evidence, table/index identities, and contract. Share it only across truly
   identical intents with unchanged evidence. A receipt expires 24 h after creation
   (`KICAD_AUTO_FOOTPRINT_RECEIPT_TTL_SECONDS` overrides it) and is rejected earlier whenever its
   table, index, resource or binding hash changed; it only has to outlast the run up to the last
   receipt consumer. An expired receipt (`receipt_status: expired`) means resolve again; recover
   as in [resume-revise.md](resume-revise.md#recovery-decisions).
7. Produce `footprint_assignment.json` with `build_footprint_assignment`, never by hand: one row
   per placed non-power symbol, rows of one identical intent passing the same `resolution_id`, a
   locked footprint as `locked_exact_footprint: true`. For `datasheet_evidence_hash` see
   [sources-footprints.md](sources-footprints.md#datasheet-evidence-hash). Submit its
   `output_artifacts` unchanged as the `library_contract_receipt`; the phase gate validates the
   content against `footprint_assignment.v1` and the canonical object refs
   ([handoff.md](handoff.md#object-identity)).
8. Collect placement evidence right after exact MPN and footprint assignment (see below). Treat
   its output as semantic-analysis evidence, never PCB coordinates or a second constraint
   manifest.

Only genuine virtual `power:*` symbols are footprint-exempt. Do not fabricate an empty footprint or
receipt.

## Missing-library policy

If the exact device is absent, allow at most one alternative existing symbol whose pin semantics
are proven for the selected exact MPN. Validate that symbol and selected footprint through the
effective tables and pin-pad contract. If exact lookup plus that one alternative fail, stop with
`component_library_resolution_failed`; do not try more aliases.

Do not create a project-local component on your own initiative. The one exception is a part with
no vendor KiCad symbol (a stamp or castellated module described only by a pin table) when both
hold:

- a user lock requires it: a `project_spec.locks[]` entry of `kind: symbol` whose `reason` quotes
  the user's request, recorded in Stage 1; and
- the pin table comes from a persisted vendor source (`source_store.py add` or `ingest-private`;
  a vendor schematic or pinout PDF), already a `source_refs.json` row.

If the global library already binds the exact MPN (`global_library.py list-bindings --mpn`),
install that binding instead of authoring: `global_library.py install-component --mpn <MPN>
--project-root <root>` (dry run, then `--apply`) writes its symbol and footprint under their own
lib_ids into `libraries/` and the project tables, and the part then resolves as a global hit.
`create_project_symbol_from_pin_table` refuses with `global_binding_exists` while such a binding is
active; a wrong global copy is retired with `retire-binding` first.

Build the symbol with `create_project_symbol_from_pin_table` (dry-run, then apply), never by
hand-writing S-expressions or library tables. Pass the source row as `vendor_source` with a
`locator` naming the page/table. A connector's mating face belongs in its semantic component role
record, not in `footprint_metadata`. The new `symbol_lib_id` then goes through the normal
sequence above, with the vendor source's hash as the row's `datasheet_evidence_hash`.

## Placement evidence

```bash
python3 scripts/placement_evidence.py collect --staging <staging> --project-root <root>
```

The collector reads `footprint_assignment.json`, `source_refs.json` and `project_spec.json` from
staging (`--help` states the contract) and performs exact-MPN lookup only. A family Value is not
an exact variant; create a confirmation item instead of inheriting placement from a related
suffix. It covers core devices: an assignment item with `core_device: true`, or one whose
`exact_mpn` / `reference` matches a `project_spec.core_parts[]` entry's `mpn` /
`component_ref`. Do not copy the devices into `project_spec.items` or a second list to satisfy
it. When no item is identifiable as core, the `placement.core_scope` gap's `scope_diagnostics`
lists the keys the collector accepted and the keys the assignments had; read those instead of
probing input shapes.

Before completing `library_contract`:

- Every `degraded` gap carries a `reason_code`. `extraction_not_cached`,
  `extraction_version_stale`, `extraction_score_below_minimum`, or a skeleton extraction without
  a placement section is a Stage 2 gap: run `$datasheets` for that MPN and collect again. Keep
  such a `degraded` entry only for a part that has no datasheet at all, and record why.
- A gap with `severity: info` and `reason_code: no_placement_guidance_in_source` is not a gap to
  repair: the datasheet gives no placement guidance, and coverage is not degraded.
- A `blocking` gap reading "placement provenance does not resolve to persisted source refs: ..."
  names its cause after the colon. A provenance binds when its `source_hash` equals a
  `source_refs.json` item's `sha256` and its `revision` equals that item's `revision` exactly.
  For a `revision mismatch` against a source persisted with an empty revision, republish the
  extraction citing `revision: ""` and `revision_unavailable: true`; for any other mismatch,
  cite the persisted revision string exactly.
- Run `bundle.py validate-artifact --staging <staging>` and fix every error.

## Exit blockers

- stale or incomplete receipt;
- unresolved or guessed library ID;
- package/variant/pin-pad mismatch;
- footprint lock conflict;
- missing exact-MPN placement evidence required by downstream semantic analysis.
