# Global component library design

[中文](global-library.zh-CN.md)

The global component library is the component knowledge and resource store shared by the five
workflows. It lives at `~/.kicad-auto/library` (`KICAD_AUTO_GLOBAL_LIBRARY_ROOT` overrides the root;
`KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` points at a different config, defaulting to
`resources/global-library.json` inside the `kicad_auto_mcp` package). The implementation is
`kicad_auto_mcp.sch.global_library`. It does two things at once: it keeps immutable raw material and
derived resources, and it accumulates component semantics that can be reused across projects.

## Ownership boundary

The global library owns resource entities; projects own only references.

- Raw PDFs, per-page text/PNG, embedded images, structured extractions, symbol/footprint snapshots,
  bindings and evidence artifacts are all stored in the global library.
- `.kicad-auto/` is local machine state and is never committed (`create_git_checkpoint` writes
  `.kicad-auto/` into the repository's `info/exclude`). Within it, `.kicad-auto/sources/` and
  `.kicad-auto/library_refs/` keep only manifests, lightweight metadata and symlinks to immutable
  global resources, never a second copy of the payload. The exception is user-provided material
  explicitly marked `visibility=project_private`: it stays as real files in
  `.kicad-auto/sources/private/`, must not enter the global library, and is never committed or
  exported.
- The only thing a project exposes publicly is `sources/`: one flat level of real files (never
  symlinks), one per source that has a public download URL (`original_url` is http/https). It is
  exported one-way by `export_project_sources`, and materializing a source also exports that entry
  automatically; files put into `sources/` by hand are only reported as `unmanaged` and are never
  imported, overwritten or deleted. User uploads (`local_ingest`, `project_private`) have no public URL
  and are never exported. The old `datasheets/` symlink view is deprecated and no longer migrated
  automatically; a project that still has that directory must delete it by hand and move
  `datasheets/extracted/` to `.kicad-auto/datasheets/extracted/`.
- The global library is the only global symbol/footprint store on the machine. KiCad's own global
  `fp-lib-table`/`sym-lib-table` are not modified (they are the user's KiCad configuration); library
  tables are changed only inside projects. Originals are not stored anywhere else either (such as
  `~/Documents/<name>/`): the content-addressed snapshot in the global library is that copy, and
  user-provided files have an `ingest-private` record as the traceable original. To publish an external
  library that no project library table references, call `resolve_footprints_batch` with a temporary
  directory containing only the library tables as `project_path`, and delete it after publishing. See
  [sources-footprints.md](../skills/sch-generation/references/sources-footprints.md) for how.
- Only in a standalone deployment without `sch-generation` installed does `datasheet_extract_cache`
  degrade to project-local writes; this is a compatibility exit, not the normal path.

## Storage layout

```
~/.kicad-auto/library/
  manifest.json          # whole-library index: sources / extractions / pdf_assets / symbols /
                         # footprints / bindings / semantic_profiles / artifacts
                         # / component_preferences (a single summary)
  blobs/sha256/<ab>/<sha256><ext>    # content-addressed immutable payloads
  assets/pdf/<sha256>/               # per-page text, page PNG, embedded images, pdfinfo
  records/<collection>/<id>.json     # structured records for each resource type
  records/component_preferences/global.json   # global component preference table (one document, not split by id)
  components/<MPN>/                  # browsable view per exact MPN (hard links, not copies)
    sources/ datasheet-extractions/ kicad/ evidence/ semantics/
  imports/<generation_id>/           # direct artifact view grouped by generation
  vendors/                           # vendor caches: jlcpcb part search (24 h), easyeda footprints (permanent); not evidence
```

`components/<MPN>/` is a view for people and agents to browse directly; it is rebuilt from the
manifest by `_build_component_directory`, and its contents are all hard links. Do not write to it
directly.

## Resource categories

| Category | Record location | Write entry point |
| --- | --- | --- |
| source (datasheet/app note/reference design) | `records/sources/` | `publish_source_directory` |
| PDF derived assets | `records/pdf_assets/` + `assets/pdf/` | `cache_pdf_assets` |
| structured extraction | manifest `extractions` | `publish_extraction_data` / `publish_extraction` |
| symbol / footprint snapshot | `records/symbols/`, `records/footprints/` | `publish_kicad_resource` |
| symbol-footprint binding | `records/bindings/` | `publish_kicad_binding`; retire with `retire_kicad_binding` |
| evidence artifact | manifest `artifacts` | `publish_artifact` |
| semantic profile | `records/semantic_profiles/` | rebuilt automatically by the writes above |
| vendor placement corrections (JLCPCB etc.) | `records/assembly_placement/` | `publish_assembly_placement` (written by `fit_jlcpcb_placement`) |
| component preference table (global layer) | `records/component_preferences/global.json` | `publish_component_preferences` (written by `record_component_preferences`) |

`component_semantic_profile.v1` is a derived index, not authoritative content: it summarizes which
sources, extractions, symbols, footprints and bindings an exact MPN has, so a resolver gets
every entry point in one go. It does not store design intent; `preferred_in` is only a reverse index
listing the global preference ids that currently select that MPN, and the intent itself lives in the
preference table.

## Source cache and component binding identity

Every `records/sources/*.json` and manifest source record must carry explicitly:

- `cache_key`: a stable lookup key generated from the exact MPN, source kind and revision; the content
  hash is stored in the same record's `sha256` and is not mixed into the lookup key.
- `cache_status`: `hit`, `miss`, `stale`, `invalid` or `unknown`. It is `hit` only when the global blob
  exists and the recomputed hash matches the record; a missing blob, a hash mismatch or missing identity
  fields can never count as a clean hit.
- `mpn`, `kind`, `local_path` and `sha256`: these fields form the minimal closure the source registry
  can consume directly.

`source_acquisition_preflight`, source materialization and review packets must propagate the same set
of fields. An agent does not need to search the global library again by source ID; when
`cache_status` is `stale`/`invalid` it must re-acquire or block.

Symbol/footprint semantic evidence no longer expresses "possibly related resources" as three
independent arrays. Every exact component binding must record `exact_mpn`, `symbol_lib_id`,
`footprint_lib_id`, `binding_key` and the two resource hashes together. `binding_key` is the
deterministic identity of that triple; a change to any of the MPN, symbol or footprint produces a
different binding or invalidates the old receipt/resource fingerprint. The component semantic profile
and project references only summarize this kind of atomic binding evidence, and must not stitch old
independent symbol/footprint records back together into new component evidence. A binding record has
exactly one shape: `exact_mpn`, `binding_key`, `component_binding`, the two resource hashes, `status`
and `history` are all required fields, readers do not fall back on missing fields, and there is no old
`mpn` field.

The global library accepts only real manufacturer part numbers. Board features such as test pads,
SolderJumpers, mounting holes, Fiducials and NetTies have no MPN, and placeholder names like
`generic-*` are not MPNs either: they bind a footprint with `exact_mpn=null`, and
`publish_kicad_resource` / `publish_kicad_binding` and receipt creation all report `not_an_exact_mpn`
for them. When writing the schematic, the receipt's `exact_mpn` must equal the write request's
`exact_mpn` or MPN field exactly; Value is never treated as an MPN.

## Binding retirement and supersession

Once published, a binding may already be referenced by project receipts, `footprint_assignment.json`
or review bundles, and "why it was wrong" is itself evidence, so bindings are never deleted, only
retired: one at a time, with a mandatory reason and
actor, the record kept traceable, and explicitly reversible.

- **Retire**: the binding id moves from the component's `bindings` (the active list) to
  `retired_bindings`. The record itself keeps all its content and gains the store-owned fields
  `status=retired`, `retired_at`, `retired_by`, `retired_reason` and `superseded_by`, with the event
  appended to the record's `history`. Every path that reads the active list therefore excludes it
  automatically, including `global_hit`, the trusted binding fast path, the semantic profile, the
  `components/<MPN>/` view and project references, without each reader having to know about
  "retired".
- **Supersede**: `superseded_by` must point to another active binding for the same exact MPN. It is only
  an audit link and does not rewrite any project automatically; the resolver reports the successor's
  footprint lib_id in its diagnostics so the caller can re-resolve with `candidate_lib_ids`.
- **Resource retirement**: `--retire-footprint` / `--retire-symbol` additionally disable that lib_id
  entirely for **this exact MPN** (in any combination), recording it in the component's
  `retired_resources` and removing the resource from that MPN's active lists. The scope is per MPN, not
  per file: the same footprint may be right for another part. When "the resource itself is wrong for
  this part", such as mirrored pin numbering, use resource retirement; retiring only the binding still
  lets the resolver accept the same footprint paired with a different symbol. It refuses to run while
  another active binding still uses that lib_id.
- **No resurrection**: a binding id is determined by (MPN, symbol lib_id, footprint lib_id), and an
  ordinary republish overwrites the record. So `publish_kicad_binding` and `publish_kicad_resource`
  raise `global_binding_retired` when they meet a retired binding or resource; the index scan treats a
  retired footprint as a hard filter (`rejected_by.retired_global_binding`, with
  `retired_global_bindings` in the diagnostics); creating a receipt for a retired triple fails, and a
  receipt issued before retirement is rejected with `binding_retired` when consumed.
- **Reinstate**: `reinstate` restores the binding and the resources retired along with it, and appends
  a `reinstated` event to `history`. If a resource was retired together with a different binding, that
  one must be reinstated first.

`components/<MPN>/kicad/retired/` keeps retired binding records and retired resource snapshots,
separate from the active `kicad/bindings/` and `kicad/footprints/`; the semantic profile's
`retired_bindings` / `retired_resources` summarize the same content.

## Provenance and exclusion by origin

Every symbol/footprint resource records `origin_path` (the file that most recently published it), an
extraction records the project extraction cache directory that published it, and a source records
`origin_metadata_path` (a source published through an `.incoming` temporary directory points at no
project and is reported as unknown). `list-resources --mpn` lists all resources of an exact MPN with
`origin_path`, `origin_exists`, `published_at`/`updated_at` and active/retired status; resources left
behind by an abandoned run show up as active entries with `origin_exists=false`.

Such resources are not necessarily wrong, so they are not retired by default. For a single run, use
`intent.exclude_global_origin_prefixes` on a `resolve_footprints_batch` row to exclude resources
published from certain directories: a binding whose symbol or footprint resource has an `origin_path`
under one of them (compared by whole path components, so `/a/SP4Cam` does not match `/a/SP4Cam-old`)
does not count as a `global_hit`, and that row moves on to the index scan. A machine-wide exclusion
goes in `exclude_origin_prefixes` in the global-library config. Both only affect lookup and do not
modify the manifest; only when a resource itself is wrong does it go through the retirement below.

## Datasheet resource fallback chain

`resolve_datasheet_resources` returns a fallback chain in a fixed order; consumers degrade in order
and never skip a level:

1. `structured_extraction` — the structured JSON extracted by the `datasheets` skill
2. `cached_page_text` — `assets/pdf/<sha>/pages/text/page-NNNN.txt`
3. `cached_page_image` — `assets/pdf/<sha>/pages/images/page-NNNN.png`
4. `original_pdf` — the original PDF

Missing or stale structured JSON does not mean the material is missing. The original PDF and per-page
derived assets are kept permanently, so a whole-file invalidation caused by an extraction schema
upgrade only makes reads slower; it never makes evidence disappear.

## Design rules live in the repository

What a chip or interface needs around it is not kept in the global library. It ships with kicad-auto as
rule files (`kicad_auto_mcp/resources/rules/*.json`), because the rules and the program that reads them
must change version together; Git carries their history. A rule cites its document by `sha256`, page and
quote; the PDF and its page text stay in the global library. Format and commands:
[design-rule-files.md](../skills/datasheets/references/design-rule-files.md).

## Component preference table

### The problem it solves

Two kinds of selection input were long left unrecorded: what the user says in the prompt ("use
TLV75533 for the LDO", "don't use AMS1117"), and organization-level defaults (0402 passives from the
JLCPCB basic library). `project_spec.locks` and `footprint_policy.v1`'s `user_locked` /
`organization_locked` defined these two priority levels long ago, but no storage backed them: the former
lived only in one generation's staging, and the latter was once a passive-part table hard-coded in the
JLCPCB ordering tool. The preference table gives both levels persistent storage, with the same schema
for both (`component_preferences.v1`).

| Layer | Location | Content |
| --- | --- | --- |
| Project | `<project>/component-preferences.json`, at the project root, committed with the repository | Preferences from this project's prompt (`user_request`) and choices the user confirmed along the way (`user_confirmed`) |
| Global | `records/component_preferences/global.json` | Preferences that apply to every project on the machine, including the `organization_default` seed |

Priority: the current prompt (once saved, the project-table entries with `source=user_request`) >
project table > global table > free AI choice. Layer comes before everything: a project-table `prefer`
beats a global-table `must`, and the overridden global entries are listed in the result's `overrides`.

### Design trade-offs

- **The project table lives at the root and is committed with the repository, not in `.kicad-auto/`.**
  Preferences are part of this board's design decisions, on the same level and in the same style as
  `pcb-assembly-order.json`; `.kicad-auto/` is local machine state that is never committed, so putting
  it there would lose it on another machine.
- **The AI's own selections do not go into the table.** The table accepts only `user_request` (which
  must quote the user's words), `user_confirmed` and `organization_default`. The AI's choices stay in
  the generation bundle; otherwise the table would reinforce itself with the AI's guesses, and the next
  selection would take the previous guess as the user's wish.
- **Global writes require `user_confirmed=true`.** Global preferences affect every project on the
  machine, and one mistaken write would quietly contaminate every later design; promoting from the
  project table to global (`promote`) is always a separate explicit question. The `id` is derived from
  content, so after promotion the same preference has the same `id` in both tables, and the provenance
  chain needs no extra field.
- **Same layer, same specificity, disagreeing parts reports a `conflict` rather than picking one
  automatically.** Silently picking one turns a contradiction
  into contamination. On record, if a new `must`/`prefer` has exactly the same match+tags as another
  `must`/`prefer` of the same category in the same table, `replace` must be explicit, reducing
  conflicts at the source. `avoid` is not part of this rule: several avoids in the same scope simply
  accumulate.
- **avoid constrains its own layer and lower layers.** A part preferred by the project table is not
  filtered out by a global avoid, and the overridden avoid goes into `overrides`; when an avoid and a
  prefer in the same layer point at the same part, avoid wins.
- **An undeclared passive rating is not satisfied.** If a need requires `voltage_min_v` /
  `tolerance_max_pct` and the entry does not declare it, it does not match: an unproven rating cannot
  count as satisfied. A resistor with a voltage requirement therefore does not match the seed.
- **The format records only the wish itself, with no bookkeeping.** An entry has only `id`, `level`
  (must/prefer/avoid), `category`, `match`, `tags`, `parts`, `source`, `statement` and an optional
  `reason`; empty fields are not written. There is no status, retirement, history, usage count,
  actor/timestamp: the project table is committed with git, so git log is the history and deleting
  really deletes; the global table relies on `seed_version` to keep deleted seeds from being written
  back. There is no review loop for a wish. The cost is that
  deletions from the global table leave no audit trail; since global writes already require user
  confirmation, that is acceptable.
- **The `id` is derived by the storage layer.** It is computed from level, category, match, tags and
  part identities, and a caller-supplied value is discarded; on load, an `id` that does not match the
  content fails closed (`invalid_preference_table`) and is not repaired.
- **Writes are guarded by a snapshot of the file being replaced.** `expected_snapshot_ref` accepts a
  full `sha256:` digest or the short `snapshot_ref` from an MCP response (`snapshot:<hex>`, prefix
  match); pass null on first creation; a mismatch returns `stale_snapshot`.

Every MPN referenced by a `must`/`prefer` entry is attached to the component record through
`_link_component(..., "preferred_in", id)`, and the link is removed at the next publish after the entry
is deleted; the manifest's `component_preferences` holds only a summary (entry count, categories in
use, `seed_version`, `published_at`, `record_path`, `sha256`).

### Seed

The first time the global table is read by `resolve_component_preferences` or `plan_jlcpcb_order`, if
the table does not exist or has no `seed_version`, the `organization_default` seed is written: 7
JLCPCB basic-library passives (100nF/1nF/1uF 0402, 10uF 0603, 10k/2.2k/100k 0402), each carrying only
`vendor_parts.jlcpcb`, with no invented MPN. The write is idempotent: existing seed ids are skipped, and
so are seeds for which the user already has a must/prefer with the same match+tags (the user's takes
precedence); then `seed_version` is recorded. Seeds the user deleted are never written back. Passives in
JLCPCB order planning are resolved only through the preference table, with no hard-coded runtime truth:
in `plan_jlcpcb_order` the `source` of such rows is `preference:project` or `preference:global`.

### Relationship to the design rules

Design rules are chip knowledge: "what does this chip need", sourced from datasheet evidence. The
preference table is the user's wish: "which part do I want for this kind of need". Neither replaces the
other: after the preference table selects a part, its surrounding circuitry is still determined by the
design rules and datasheet evidence.

Field-level contracts, the controlled vocabulary, the attribute registry and tool usage are in
[../skills/sch-generation/references/component-preferences.md](../skills/sch-generation/references/component-preferences.md).

## Public entry points

`skills/sch-generation/scripts/global_library.py` (the command-line entry point for
`kicad_auto_mcp.sch.global_library`):

```bash
python3 global_library.py import <path>... [--apply]
python3 global_library.py find-sources --mpn <MPN> [--kind datasheet]
python3 global_library.py find-component-preferences
python3 global_library.py materialize-source --source-id <id> --project-root <root>
python3 global_library.py materialize-component --mpn <MPN> --project-root <root>
python3 global_library.py install-component --mpn <MPN> --project-root <root> [--binding-id <id>] [--apply]
python3 global_library.py list-bindings --mpn <MPN>
python3 global_library.py list-resources --mpn <MPN>
python3 global_library.py retire-binding (--binding-id <id> | --mpn <MPN> --footprint-lib-id <lib:fp> [--symbol-lib-id <lib:sym>]) \
    --reason "..." --actor <who> [--superseded-by <binding-id>] [--retire-footprint] [--retire-symbol] [--apply]
python3 global_library.py reinstate-binding --binding-id <id> --reason "..." --actor <who> [--apply]
python3 global_library.py retire-resource --mpn <MPN> --resource-id <id> --reason "..." --actor <who> [--apply]
python3 global_library.py reinstate-resource --mpn <MPN> --resource-id <id> --reason "..." --actor <who> [--apply]
```

Writing commands are dry runs unless `--apply` is given. `retire-resource` retires one content
(`resource_id`); a project-table library is never published to the global library.

## Vendor placement corrections

`records/assembly_placement/` stores the rotation and origin offset of "the footprint the vendor uses
for assembly" relative to the KiCad footprint, addressed by `vendor|vendor_part|pad_fingerprint`: a
correction belongs to "this pad pattern × this vendor part number" and is independent of the board, so
the next board that uses the same combination reuses it directly. `pad_fingerprint` hashes only the
copper pad geometry in the footprint's local coordinate system, so project-private libraries and
footprint copies embedded in board files also hit.

A record carries `verification`: `fit` (automatically fitted) or `visual_confirmed` (confirmed by the
user in the vendor's viewer). Every fit is recomputed and compared against the record: a match is kept;
a mismatching `fit` record is replaced and the old value written to `history`; a `visual_confirmed`
record that disagrees with the new fit is kept and its confirmed value used, while the disagreement is
reported. Lookups and footprint downloads under `vendors/` are only caches, are not in the manifest,
and deleting them only causes a re-download.
