# Confirmation Queue

Store confirmations at `.kicad-auto/confirmations/items.json`, outside immutable generation
bundles. Use `scripts/confirmation.py`.

Create an item for:

- low-confidence requirement or image recognition;
- source/constraint conflict;
- multiple core-part candidates or replacement;
- locked/mismatched footprint replacement;
- unsatisfied requirement or calculation-required value;
- ERC/DRC waiver or hard-rule downgrade request.

Each item must include object IDs, source module, risk/blocking level, evidence, options, default
if unanswered, and expiry/invalidation conditions. High-risk defaults are `defer`,
`reject_change`, or `block_release`, never approval.

`confirmation.py hash` prints `confirmation_state_projection.v1`. The projection hashes only each
item's `confirmation_id`, selected decision `option_id`, object scope, and creation-time
`input_hash`, plus `superseded_by` and `unverified_transcriptions` when present. Audit
reason/timestamp/history are intentionally excluded. An optional
`semantic_partitions` array declares the semantic partitions that consume the item. Omit it for a
legacy/global dependency; use an explicit empty array when the item has no semantic-partition
dependency. `semantic_bundle` persists the resulting partition dependency map, including an
`unassigned_confirmation_ids` list so a changed explicitly unowned item does not invalidate other
partitions. Unknown partition names are treated as global dependencies until the registry is
updated, so a typo cannot weaken freshness.

Decisions are append-audited in the item and include actor, timestamp, selected option, reason,
and input hash. If relevant source, object, schematic, rule version, package, or sheet path changes,
mark the decision stale and reopen it instead of silently reusing it.

## Decisions bind intent and source, not model transcription

When an option adopts a cited source ("use the official map", "follow the reference design"), the
user approves the *source*. Any pin map, pinout or table the model copied into `evidence` is a
transcription that the user did not check. `add` detects such tables (evidence keys ending in
`_map`/`_mapping`/`_pinout`/`_table`, or pin-row text, next to a source-adopting option; list
others explicitly in `transcribed_tables`) and records them under `transcription_checks` as
`unverified`. The projection carries them as `unverified_transcriptions`.

- Never apply, quote as "user-confirmed", or reopen a phase on the strength of an unverified
  table. Read the cited source instead.
- To make a table usable, run `verify-transcription` with an extraction JSON
  (`source_ref`, `source_path` inside the project, `source_sha256`, `locator`, `table`). The
  command re-hashes the source file and compares rows. `verified` is bound to the current table
  value, so editing the table makes it unverified again. `mismatch` exits non-zero and stays
  flagged; correct it by superseding the item, not by editing it in place.

## Supersession

A wrong or outdated decision is replaced, never edited. Add the corrected item, then either decide
it with `--supersedes <old-id>` (repeatable) or link an already-decided item with `supersede`.
Both write `supersedes` on the new item and `superseded_by` plus `status: superseded` on each old
item, with an audit event. Hand-written links are validated too. A link must be bidirectional,
must target a decided item, and must not form a cycle; otherwise every projection consumer fails
closed.

Superseded items keep their decision for audit but are not consumed: they drop out of semantic
partition dependencies (listed under `superseded_confirmation_ids`), do not block generation
preflight, and `view` / the sch-review semantic packet redirect them to the
`effective_confirmation_id`. The projection includes `superseded_by`, so linking a supersession
changes `confirmation_state_sha256` and forces downstream rebind.

## Citing confirmations

`reopen_generation_phase` checks every `conf.*` id in its reason plus its optional
`confirmation_ids`. A reason that claims a user confirmation ("user-confirmed", "approved map")
without citing an id is rejected. Cited items must exist, be decided, not be superseded, and have
no unverified transcribed tables. `prepare_connectivity_contract` applies the same check to
`confirmation_id(s)` fields and `conf.*` ids anywhere in the contract, and fails preparation with
`connectivity_contract_cites_unusable_confirmation`.

```bash
python3 scripts/confirmation.py add --project-root <root> --item item.json
python3 scripts/confirmation.py decide --project-root <root> --id conf.sch.0001 \
  --option keep_current --actor user --reason "..."
python3 scripts/confirmation.py decide --project-root <root> --id conf.sch.0002 \
  --option use_source --actor user --reason "..." --supersedes conf.sch.0001
python3 scripts/confirmation.py supersede --project-root <root> --id conf.sch.0002 \
  --supersedes conf.sch.0001 --actor user --reason "..."
python3 scripts/confirmation.py verify-transcription --project-root <root> --id conf.sch.0002 \
  --key pin_map --extraction extraction.json --actor agent
python3 scripts/confirmation.py view --project-root <root>
python3 scripts/confirmation.py list --project-root <root> --status open
```
