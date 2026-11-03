# Sources and Footprints

## Source ingestion

`--kind` is one of `datasheet`, `reference_design`, `application_note`,
`hardware_design_guide`, `schematic`, `mechanical_drawing`, `pinout`, `product_page`, `standard`,
`kicad_footprint`, `kicad_symbol_library`, `user_confirmation` or `private_vendor_material`; any
other kind is refused (`unknown_source_kind`) before anything is copied or published.

The shared library is configured by the `global-library.json` that ships with `kicad-auto-mcp` and
defaults to `~/.kicad-auto/library`. `KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` selects another config file and
`KICAD_AUTO_GLOBAL_LIBRARY_ROOT` overrides only its root. Originals, extraction JSON, and
symbol/footprint evidence are content-addressed and indexed by exact MPN. Project-local source refs
remain the handoff authority. Ordinary sources/extraction payloads in a project are symlinks to an
immutable global blob. `.kicad-auto/` is machine-local and never committed. Explicit user-provided
private material is the exception: it is a real file under `.kicad-auto/sources/private/` and must
never be published to the global library, committed, or exported. Sources with a public download
URL are additionally copied as flat real files into the project's committed `sources/` (one-way;
see `export_project_sources`). Downloads and generated extraction payloads are staged under the global library; they must
never be staged as real files inside the project.

### Project-private user material

When a user pastes or supplies non-public manufacturer material, persist it before using it as
evidence. Do not put the text only in a chat summary, upload it to the global library, or search the
web for a replacement. Supply `--mpn` whenever it is known; without it the source is saved as
`unbound` and cannot close a core-device evidence decision. Use one of these public CLI forms:

```bash
python3 scripts/source_store.py ingest-private --project-root <root> --mpn <exact-mpn> \
  --kind private_vendor_material --file <user-supplied-file> --title <short-title>

python3 scripts/source_store.py ingest-private --project-root <root> --mpn <exact-mpn> \
  --kind private_vendor_material --stdin --filename vendor-note.md --title <short-title>
```

The command writes the immutable original beneath
`.kicad-auto/sources/private/sha256/<prefix>/<sha256>/`, its adjacent `source.json`, and the small
`.kicad-auto/sources/private/registry.json`. Its result is a regular `source_refs` row containing
the source ID, local path, SHA-256, MPN, kind, `visibility=project_private`, and a precise optional
locator. Like all of `.kicad-auto/`, it stays on this machine: it is never staged, committed, or
exported to `sources/`, so the user keeps the original.
Re-ingesting the same bytes with an exact `--mpn` upgrades a previously unbound record; a different
exact MPN or source kind for existing bytes is a conflict rather than a silent reassignment.

Do not over-review this path. After persistence, extract only facts needed by the requested circuit.
The source may not support hard core-device decisions when its exact MPN is absent or when it
conflicts with already selected hard evidence; those are the only source-resolution blockers.

### Mandatory local-first datasheet decision

For every exact MPN without applicable project-private material, make the global-library decision
before any external search or navigation. This includes a web/PDF search, opening a manufacturer or
distributor page, following an existing URL, and direct `curl`/browser download. The normal first
action is:

```bash
python3 scripts/source_store.py materialize --project-root <root> --mpn <exact-mpn> --kind datasheet
```

If it materializes a source, treat it as the selected source and consume its cached resource chain;
do not look online for another PDF. If the project needs to acquire a source, invoke
`source_store.py add` or `batch` directly. Those commands run the exact-MPN/kind preflight before
they open a local file or URL and return the decision in their JSON result. A `global_hit` has
`network_accessed=false` and is final for this run. Only a recorded `global_miss`, `global_stale`,
`revision_mismatch`, or user-requested `--force-refresh` authorizes external acquisition. An
unresolved exact MPN is a source-resolution blocker, not permission to search by family name.

PDF datasheets retain the original PDF and permanently cache `pdftotext -layout` output split by
page, 120 DPI page renders, embedded raster images, page count, and PDF metadata. Consumers use
`resolve_datasheet_resources(exact_mpn)` and read structured extraction first, then cached page text,
cached page images, and only then the original PDF. This avoids repeated full-PDF parsing while
preserving figures and layout when text extraction is insufficient.

The global library also builds a directly browsable `components/<exact-mpn>/` tree. That directory
contains the actual original PDF/HTML, page text files, page PNGs, embedded images, `.kicad_sym`,
`.kicad_mod`, extraction JSON, semantic profile, and evidence JSON. These are real files (hard-linked
for deduplication), not manifest pointers; opening them never requires resolving a JSON path.

Persist sources before using them as hard evidence:

```bash
python3 scripts/source_store.py add --project-root <root> --file datasheet.pdf \
  --kind datasheet --mpn ESP32-S3-WROOM-1 --manufacturer Espressif \
  --revision v1.3 --url https://...
```

`--url` may be used without `--file` to download. Verify that manufacturer, exact MPN/variant,
package, and revision apply. A generic family page is an index, not final evidence. Store the
original URL, local path, acquisition time, SHA-256, revision, and optional profile ID.

URL acquisition is performed by `source_store.py` through system `curl --fail --location`, so it
uses the operating system CA configuration. Never disable TLS verification. For a component set,
submit one JSON array with `source_store.py batch --items-file <items.json>`; failures are isolated
per item and do not discard successful imports.

Missing source for a core device blocks formal generation. Generic passives may use an approved
organization profile, but still require concrete MPN/ratings before release when project policy
requires it.

Import existing project evidence or materialize a source without downloading it again:

```bash
python3 scripts/global_library.py import <project>/.kicad-auto/sources <staging-dir>          # dry run: lists what it would publish
python3 scripts/global_library.py import <project>/.kicad-auto/sources <staging-dir> --apply  # writes
python3 scripts/source_store.py materialize --project-root <root> --source-id <source-id>
python3 scripts/source_store.py materialize --project-root <root> --mpn <exact-mpn> --kind datasheet
python3 scripts/global_library.py materialize-component --project-root <root> --mpn <exact-mpn>
```

`source_store.py add` is guarded: it performs exact-MPN/kind preflight before opening a URL or
copying an input file. A global hit returns `acquisition_mode=global_hit` and network access is
forbidden. Only `global_miss`, `global_stale`, `revision_mismatch`, or explicit `--force-refresh`
may acquire a new source. Repeated materialization returns `status=already_materialized`; if a
previous run published the global record but did not finish all project references, retry repairs
them atomically and returns `status=partial_recovered`.

## Value policy

Use explicit datasheet/reference-design values first. Record:

- `source_selected`: directly supported by a persisted source or organization rule;
- `user_confirmed`: selected by a persisted, non-superseded confirmation. When that decision
  adopts a cited source, the value comes from the source, not from a table transcribed into the
  confirmation evidence. Use such a table only after `confirmation.py verify-transcription` marks
  it `verified` (see [confirmation.md](confirmation.md));
- `calculation_required`: source requires conditions/formula not handled by generation;
- `blocked`: source missing, conflicting, or unsafe.

Let `$sch-review` providers perform available regulator, divider/feedback, crystal, derating, and
power-budget checks. Store those results in the review bundle, not the generation bundle.

## Footprint precedence

1. User mapping with `lock_state=locked`.
2. Organization mapping with `lock_state=locked`.
3. Exact MPN/package mapping from datasheet or approved profile.
4. Validated KiCad symbol default/filter.
5. Agent-selected candidate with evidence and confidence.

Validate package suffix/variant, pad count/numbers, exposed pad, NC pads, symbol-pin mapping, and
library availability. Never overwrite a lock. Conflicts create a confirmation or block.

User and organization locks are stored in the component preference tables
([component-preferences.md](component-preferences.md)): a project-table `must` backs a
`user_locked` mapping and a global-table `must` an `organization_locked` one, projected into
`project_spec.locks` from `lock_candidates`. When the winning entry's part carries
`symbol_lib_id`/`footprint_lib_id`, use them as `candidate_lib_ids` and lock values; existence,
table resolution and the pin-pad contract are still checked as for any lock.

AI records package intent and evidence; it does not spell a new library ID. Resolve candidates from
the effective KiCad tables, hard-filter geometry/pitch/pad/EP and pin-pad contract, and use name
similarity only to rank survivors. A formal physical-symbol write consumes both the exact
table-resolved `footprint` library ID and an opaque `footprint_resolution_id` receipt containing
that exact ID, symbol identity, library-index hash, table source, valid contract result, and
datasheet-evidence hash. A receipt alone is never an acceptable footprint assignment. Receipts
expire 24 h after creation (`KICAD_AUTO_FOOTPRINT_RECEIPT_TTL_SECONDS` overrides it) and become
stale earlier whenever the table, index or bound resources change. An explicit user/organization exact-ID
lock bypasses candidate selection only; existence, table resolution and contract checks still run.

### Datasheet-evidence hash

The `datasheet_evidence_hash` names the evidence a part was chosen from:

- An exact-MPN part: the `sha256` of its persisted datasheet `source_refs` row (for a
  project-symbol part, the vendor source the pin table came from). Never the hash of
  `parameter_results.json` or another derived staging file.
- A generic part (`exact_mpn: null`: passives chosen by value, test points, jumpers, mounting
  holes): omit the field. `resolve_footprints_batch` and `build_footprint_assignment` fill the
  fixed generic-part evidence marker
  `sha256:b9f41663b01e1af5d9ae0b44e6a5c095b4a36710dd9233449e62feee6b70c49e`, the sha256 of the
  canonical JSON `{"evidence":"kicad_library_contract","schema_version":"generic_part_evidence.v1"}`.
  A generic part has no datasheet; its evidence is the library contract the receipt already binds.
  An exact-MPN row that omits the hash or passes the marker is refused.

Before batching, deduplicate exact-identical package intents (exact MPN, symbol identity, package
geometry, lock state and datasheet-evidence hash). Resolve one representative and reuse its receipt
only while its table/index hash and contract result remain valid for every assigned reference. Give
`build_footprint_assignment` one row per reference with the shared `resolution_id`; each item
records the receipt itself, which is the shared-receipt provenance. Never assemble
`footprint_assignment.json` by hand: the library_contract gate validates it against
`footprint_assignment.v1`, and the producer refuses an expired receipt.

For more than one unique intent, call `resolve_footprints_batch` in chunks of 10--20 intents. It
shares one symbol/footprint index snapshot per chunk and returns best-candidate summaries. A row
with a valid symbol default reports `acquisition_mode=validated_symbol_default`; a row resolved
from `intent.candidate_lib_ids`, `package_family`, `manufacturer_package_code`, or
`approximate_name` reports `acquisition_mode=indexed_candidate_scan`. A symbol with no default and
none of those selectors must use `resolve_footprint_candidates` with explicit candidate library
IDs; the batch resolver never guesses over the full library. Record
each chunk's size, elapsed time, index hash and outcome in staging diagnostics. Full package evidence
remains available through the single-part resolver and receipt validation path.

An exact-MPN batch hit also snapshots the table-resolved symbol library and selected footprint file,
their parsed pin/pad/package summaries, and a reusable semantic profile. The project normally keeps
only `.kicad-auto/library_refs/<id>/reference.json` plus symlinks to these immutable global assets.
The published symbol-footprint binding is reused before any full index build. Reuse verifies exact
table resolution plus the stored binding-contract, symbol-resource and footprint-resource SHA-256
fingerprints. When those identities are unchanged, the backend does not reparse the library files or
recompute the same pin-pad contract, and AI does not review library correctness. Any identity change
invalidates the fast path and returns the item to deterministic parsing and contract validation.

Every global resource records where it was published from. Inspect one exact MPN with

```bash
python3 scripts/global_library.py list-resources --mpn <exact-mpn>
```

which lists symbols, footprints, bindings, extractions and sources with `origin_path`,
`origin_exists` (false once the publishing project is gone), `published_at`/`updated_at`, and
active/retired status. Resources an abandoned run left behind show up as active entries whose
origin no longer exists. To keep one run from reusing them without retiring them for everyone, put
the abandoned project directory in `intent.exclude_global_origin_prefixes` of each
`resolve_footprints_batch` row. A binding whose symbol or footprint resource was published from
under one of those directories (whole path components) is not offered as a `global_hit`, and the
row resolves through the index scan instead. A machine-wide exclusion goes in the global-library
config as `exclude_origin_prefixes`. Retire a binding only when it is wrong for the part.

A published binding that turns out to be wrong (for example, mirrored pin numbering against the
manufacturer drawing) is retired. It is never deleted or hand-edited in the library:

```bash
python3 scripts/global_library.py list-bindings --mpn <exact-mpn>
python3 scripts/global_library.py retire-binding --mpn <exact-mpn> --footprint-lib-id <lib:fp> \
  --reason "..." --actor <who> [--superseded-by <binding-id>] [--retire-footprint] [--apply]
python3 scripts/global_library.py reinstate-binding --binding-id <id> --reason "..." --actor <who> [--apply]
python3 scripts/global_library.py list-resources --mpn <exact-mpn>
python3 scripts/global_library.py retire-resource --mpn <exact-mpn> --resource-id <symbol.|footprint.id> \
  --reason "..." --actor <who> [--apply]
python3 scripts/global_library.py reinstate-resource --mpn <exact-mpn> --resource-id <id> --reason "..." --actor <who> [--apply]
```

Every command that writes the global library is a dry run without `--apply`: run it once, read
the reported change, then repeat with `--apply`. Never probe the CLI with a guessed argument and
`--apply`. `retire-resource` retires one content (one `resource_id` from `list-resources`) while a
same-named resource with other content stays active, which `--retire-footprint` (a whole lib_id)
cannot express. A resource that resolves through the project's library table (a project nickname
such as `SP4Cam:S013`) is never published to the global library; the resolution result reports
`global_library: {published: false, reason: project_library}`.

Reason and actor are required, and the record keeps an append-only `history`. `--superseded-by`
links the replacing active binding of the same exact MPN. `--retire-footprint` also forbids that
footprint for this MPN with any symbol. Use it when the footprint itself is wrong for the part,
because retiring only the binding still allows the same footprint with a different symbol. A
retired binding never yields `global_hit` or the trusted fast path. The indexed scan rejects it as
`rejected_by.retired_global_binding`, and `resolution_diagnostics.retired_global_bindings` carries
the reason plus `superseded_by_footprint_lib_id`. Re-resolve with that ID in `candidate_lib_ids`.
A receipt issued before the retirement is rejected on consumption with status `binding_retired`.
Republishing a retired binding or resource fails with `global_binding_retired`. Only
`reinstate-binding` undoes a retirement. See `docs/global-library.md` for the record fields.

### Adding third-party KiCad libraries to the global library

The kicad-auto global library is the only machine-wide store for symbols and footprints. These rules
apply to vendor downloads, SnapEDA-style files and user/club-supplied libraries alike:

- Never edit KiCad's own global `fp-lib-table`/`sym-lib-table` (the user's KiCad configuration) to
  make a library resolvable or to "install" it. Library tables are edited only per project.
- Do not keep extra copies of the original library files anywhere else (for example
  `~/Documents/<name>/`). The global library's content-addressed snapshots under
  `components/<exact-mpn>/kicad/` are the copy. For user-supplied files, the `ingest-private` record
  described above is the traceable original.
- To publish a library that no project table references, create a throwaway directory (for example
  under `/tmp`) that holds only a `fp-lib-table`/`sym-lib-table` pointing at the files. Call
  `resolve_footprints_batch` with `project_path` set to that directory, the exact MPN,
  `candidate_lib_ids` and the evidence hash. Confirm that `components/<exact-mpn>/kicad/` now has
  `symbols/`, `footprints/` and `bindings/`, then discard the directory; the snapshots do not depend
  on it. `resolve_footprints_batch` writes the binding; a bare `create_footprint_resolution_receipt`
  does not.
- A footprint that a project actually uses lives in that project's `libraries/` and project tables,
  so the project opens on another machine.
- A global footprint published from another project's `libraries/` keeps that project's nickname
  (`OtherProj:Name`) and never resolves here, so the batch reports no global hit for it. Install it
  into this project's library first, then resolve with `candidate_lib_ids` set to the printed
  `footprint_lib_id`:

  ```bash
  python3 scripts/global_library.py install-footprint --mpn <exact-mpn> --project-root <root> \
    --library <project-nickname> [--footprint-lib-id <global lib:fp>]
  ```

  It copies the active snapshot as a real file to `libraries/<nickname>.pretty/` and registers the
  library in the project `fp-lib-table`; several distinct active footprints need
  `--footprint-lib-id`.

### Project-local footprints and mechanical lands

A project-local footprint that numbers a hold-down, mounting or shield land with a contact's pin
number gives that land the contact's net. Pick a pin that is GND in this project's schematic (the
adjacent end contact is usual), or leave the land unnumbered when it must stay unconnected. Never
reuse a supply or signal pin: the router will treat the land as a connection point for that net.

Record each grounded land in the project's `libraries/manifest.json`
(`project_library_manifest.v1`) under the footprint's entry:

```json
"grounded_hold_down_lands": [
  {"local_position_mm": [-9.35, 1.27], "size_mm": [2.6, 3.0], "mapped_schematic_gnd_pin": "1"}
]
```

After authoring or renumbering the footprint, or changing the pin map of a symbol that uses it,
run `check_footprint_pad_nets` on the schematic. It verifies that each `mapped_schematic_gnd_pin`
numbers a footprint pad at the declared position/size and resolves to a ground net for every
placed symbol using the footprint, and flags any large or off-row land that shares a non-ground
pin number. `run_schematic_static_checks` reports the same codes as blocking footprint-contract
findings.

A connector footprint does not record which side the cable or mating board enters from, and no
tool guesses it from the footprint name. The connector's mounting style, footprint-local mating
face and access intent go into its `component_roles.v1` record in semantic analysis
(`sch-semantic-analysis` `references/artifact-contract.md` "Component roles"), never into
`libraries/manifest.json`, whose footprint entries refuse a `mating_face` key. Each `footprints[]`
entry names its footprint as `lib_id` (`Lib:Footprint`); an entry with metadata but no `lib_id`
(including one spelled `library_id`) is refused. The full shape is the public schema
`references/schemas/project_library_manifest.v1.schema.json`.

After exact MPN and footprint assignment, collect placement evidence:

```bash
python3 scripts/placement_evidence.py collect --staging <staging> --project-root <root>
```

The collector performs exact-MPN lookup only. It persists the selected footprint, its library
orientation/local-coordinate convention, datasheet placement semantics, source ref/hash/revision/page,
and known user mechanical intent as `placement_analysis_evidence.v1`. It does not transform geometry
to board coordinates and does not publish PCB constraints. A family Value is not an exact variant;
create a confirmation item instead of inheriting placement from a related suffix.

A provenance binds to a persisted source when its `source_hash` equals a `source_refs.json` item's
`sha256` and its `revision` equals that item's `revision` string exactly. A source persisted with
an empty revision (distributor copies, undated catalogs) is cited with `revision: ""` and
`revision_unavailable: true`, which the hash makes authoritative; see
`../datasheets/references/extraction-schema.md`. An unbound provenance's cause is part of the gap
reason. A core part whose current extraction has no placement section gets an `info` gap
`no_placement_guidance_in_source`, which does not degrade coverage.

It reads three files from `<staging>`: `footprint_assignment.json`, `source_refs.json` and
`project_spec.json`. `placement_evidence.py --help` states the same contract. Collection is
scoped to core devices, identified in either of two ways:

- per assignment item: `core_device` set to `true`; or
- by match against `project_spec.core_parts[]`: the assignment's `exact_mpn` equals a core part's
  `mpn`, or its `reference` equals a core part's `component_ref`.

`project_spec.core_parts[]` is the canonical location; see
`bundle.py schema --artifact project_spec`. Do not also copy the same devices into
`project_spec.items` or a second component list to satisfy the collector.

Each core item also needs `exact_mpn` and `selected_footprint`; `variant_status` other than `exact`,
`footprint_variant_match` of `false`/`mismatch`, or `binding_status` outside `unique`/`resolved`
each raise a gap. When no item is identifiable as core, the `placement.core_scope` gap carries
`scope_diagnostics` listing every key the collector accepted and every key the assignments actually
had — read those two lists rather than probing input shapes.
