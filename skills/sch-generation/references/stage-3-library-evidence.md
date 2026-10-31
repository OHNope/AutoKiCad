# Stage 3: Library Contracts, Receipts, and Placement Evidence

Enter with frozen component/source decisions. Exit when every physical symbol has a current
table-resolved symbol/footprint contract and every exact core MPN has placement-analysis evidence.

## Sequence

1. Resolve effective symbol and footprint tables and current indexes.
2. Normalize package intent by exact MPN, symbol identity, package family/code, pad/pin count, body
   size, pitch, exposed-pad intent, lock state, and datasheet-evidence hash.
3. Deduplicate only identical intents. Submit unique intents to `resolve_footprints_batch` in
   bounded chunks; use the single-part candidate route only for an interactive one-off decision.
4. Hard-filter category/library, package geometry, pitch, pad count, exposed-pad intent, and
   pin-pad contract before ranking. Never construct or guess a library ID.
5. Require `disk_found`, table resolution, exact valid library IDs, and the exact symbol-pin to
   footprint-pad contract. Preserve user/organization locks without bypassing validation.
6. Create or consume a fresh resolution receipt bound to the selected symbol ID, exact footprint
   ID, datasheet evidence, table/index identities, and contract. Share it only across truly
   identical intents with unchanged evidence. A receipt expires 24 h after creation
   (`expires_at_epoch`; override with `KICAD_AUTO_FOOTPRINT_RECEIPT_TTL_SECONDS`). Before expiry it
   is still rejected whenever its table, index, resource or binding hash changed, so the deadline
   is not a freshness check. It only has to outlast the run up to the last receipt consumer, a
   topology write or footprint assignment. An expired receipt fails with status `expired`;
   resolve again. Before a topology_write receipt exists, recover as described in
   `resume-revise.md` by reopening `library_contract`; after it, use
   `refresh_library_contract_artifacts` (see below).
7. Produce `footprint_assignment.json` with the `build_footprint_assignment` MCP tool, never by
   hand. Pass one row per placed non-power symbol: `reference`, `symbol_lib_id`,
   `footprint_lib_id`, `exact_mpn` (`null` for a generic part), `datasheet_evidence_hash`
   (required with `exact_mpn`; omit it on a generic row, see
   [sources-footprints.md](sources-footprints.md#datasheet-evidence-hash)), `variant_status`, optional `core_device`/`selection_reason`, and exactly one of the resolver's
   `resolution_id` or `locked_exact_footprint: true` (a locked footprint gets a fresh receipt
   through the same contract validation). Rows of one identical intent pass the same
   `resolution_id`. The tool revalidates every receipt against its row, writes the full receipt
   inline, the canonical `object_ref_id` `object.<Reference>` (see [handoff.md](handoff.md#object-identity))
   and generic rows as `variant_status: generic`, `binding_status: unbound` without an MPN binding.
   It is all-or-nothing: `row_errors` name every rejected row (`receipt_status: expired` means
   resolve again) and nothing is written. Submit its `output_artifacts` unchanged as the
   `library_contract_receipt` to `complete_schematic_generation_phase`; the phase gate validates
   the content against `footprint_assignment.v1` and the canonical object refs, not only the
   hash. `bundle.py assign-footprint` is the per-object CLI form of the same item builder for a
   staging directory outside an active workflow.
8. Run the documented placement-evidence collector immediately after exact MPN and footprint
   assignment. Treat its output as semantic-analysis evidence, never PCB coordinates or a second
   constraint manifest.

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

Build the symbol with `create_project_symbol_from_pin_table`, never by hand-writing S-expressions
or library tables. Pass the full pin table (pad number, vendor pin name, electrical type,
optional body side), the footprint's `footprint_lib_id`, the source row as `vendor_source` (with a
`locator` naming the page/table), the lock as `user_lock_id`, and `properties.MPN`. A footprint
that lives in the project goes in as `footprint_library` (`{nickname, path}` of an existing
`libraries/<nick>.pretty`); other footprint provenance goes in `footprint_metadata` (a
connector's mating face belongs in its semantic component role record, not here).
Dry-run first, then apply with `dry_run=false`. The tool:

- refuses unless every symbol pin has a footprint pad and every pad a pin (list mechanical pads in
  `allowed_unconnected_pad_numbers`); nothing is written on a failed contract;
- writes `libraries/<library_nickname>.kicad_sym` and registers it, and the footprint library, in
  the project `sym-lib-table`/`fp-lib-table` with `${KIPRJMOD}` URIs;
- records the symbol's source, lock and pin-table hash in `libraries/manifest.json`, validated
  against `references/schemas/project_library_manifest.v1.schema.json`.

The new `symbol_lib_id` then goes through the normal sequence above: `resolve_footprint_candidates`
or `locked_exact_footprint: true` in `build_footprint_assignment`, with the vendor source's hash as
the row's `datasheet_evidence_hash`.

## Repair after topology

Once a `topology_write` receipt exists, `reopen_generation_phase(library_contract)` is refused
because the schematic no longer matches that phase's input. Use
`refresh_library_contract_artifacts` with the same rows and a reason instead (expired receipts,
format fixes). It requires an unchanged bound topology (the connectivity contract's topology
fingerprint, or the topology_write schematic bytes before that), rows that match every placed
symbol's library IDs and MPN, and a content-valid result. It keeps the superseded file under
`workflow-artifacts/`, rebinds the library and topology receipts, discards `semantic_analysis` and
later receipts because the semantic handoff binds the old hash, and returns a rotated token. Then
redo stage 5 from `compile-generated`.

## Exit blockers

- stale or incomplete receipt;
- unresolved or guessed library ID;
- package/variant/pin-pad mismatch;
- footprint lock conflict;
- missing exact-MPN placement evidence required by downstream semantic analysis.

## Before completing `library_contract`

- The collector needs the Stage 2 datasheet extractions. Every `degraded` gap carries a
  `reason_code`. `extraction_not_cached`, `extraction_version_stale`,
  `extraction_score_below_minimum`, or a skeleton extraction without a placement section is a
  Stage 2 gap: run `$datasheets` for that MPN and collect again. Keep such a `degraded` entry only
  for a part that has no datasheet at all, and record why.
- A gap with `severity: info` and `reason_code: no_placement_guidance_in_source` is not a gap to
  repair: the part has a current, substantive extraction and its datasheet simply gives no
  placement guidance (CAN transceiver, load switch, ESD diode). It does not degrade coverage.
- A `blocking` gap reading "placement provenance does not resolve to persisted source refs: ..."
  names its cause after the colon. For a `revision mismatch` against a source persisted with an
  empty revision, republish the extraction citing `revision_unavailable: true`; for any other
  mismatch, cite the persisted revision string exactly.
- Run `bundle.py validate-artifact --staging <staging>` and fix every error.
