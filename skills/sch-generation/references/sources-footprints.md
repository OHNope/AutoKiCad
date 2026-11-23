# Sources and Footprints

## Source ingestion

`--kind` is one of `datasheet`, `reference_design`, `application_note`,
`hardware_design_guide`, `schematic`, `mechanical_drawing`, `pinout`, `product_page`, `standard`,
`kicad_footprint`, `kicad_symbol_library`, `user_confirmation` or `private_vendor_material`; any
other kind is refused (`unknown_source_kind`).

The shared global library defaults to `~/.kicad-auto/library` (`KICAD_AUTO_GLOBAL_LIBRARY_CONFIG`
selects another config file, `KICAD_AUTO_GLOBAL_LIBRARY_ROOT` overrides only its root). Originals,
extraction JSON, and symbol/footprint evidence are content-addressed and indexed by exact MPN;
`components/<exact-mpn>/` holds them as directly browsable real files. Project-local source refs
remain the handoff authority. `.kicad-auto/` is machine-local and never committed. Ordinary
sources in a project are symlinks to immutable global blobs; downloads and generated extraction
payloads are never staged as real files inside the project. Sources with a public download URL are
additionally copied as flat real files into the project's committed `sources/` (one-way; see
`export_project_sources`).

### Project-private user material

When a user pastes or supplies non-public manufacturer material, persist it before using it as
evidence. Do not put the text only in a chat summary, upload it to the global library, or search the
web for a replacement. Supply `--mpn` whenever it is known; without it the source is saved as
`unbound` and cannot close a core-device evidence decision:

```bash
python3 scripts/source_store.py ingest-private --project-root <root> --mpn <exact-mpn> \
  --kind private_vendor_material --file <user-supplied-file> --title <short-title>

python3 scripts/source_store.py ingest-private --project-root <root> --mpn <exact-mpn> \
  --kind private_vendor_material --stdin --filename vendor-note.md --title <short-title>
```

The result is a regular `source_refs` row with `visibility=project_private`; the original is a
real file under `.kicad-auto/sources/private/` and is never published to the global library,
committed, or exported. Re-ingesting the same bytes with an exact `--mpn` upgrades a previously
unbound record; a different exact MPN or source kind for existing bytes is a conflict rather than
a silent reassignment.

Do not over-review this path. After persistence, extract only facts needed by the requested circuit.
The source may not support hard core-device decisions when its exact MPN is absent or when it
conflicts with already selected hard evidence; those are the only source-resolution blockers.

### Mandatory local-first datasheet decision

For every exact MPN without applicable project-private material, make the global-library decision
before any external search or navigation (web/PDF search, a manufacturer or distributor page, an
existing URL, direct `curl`/browser download). The normal first action is:

```bash
python3 scripts/source_store.py materialize --project-root <root> --mpn <exact-mpn> --kind datasheet
```

If it materializes a source, treat it as the selected source; do not look online for another PDF.
To acquire a source, use `source_store.py add` or `batch`: they run the exact-MPN/kind preflight
before opening a local file or URL. A `global_hit` (`network_accessed=false`) is final for this
run. Only a recorded `global_miss`, `global_stale`, `revision_mismatch`, or user-requested
`--force-refresh` authorizes external acquisition. An unresolved exact MPN is a source-resolution
blocker, not permission to search by family name.

Consumers read a datasheet's structured extraction first, then cached page text, cached page
images, and only then the original PDF.

```bash
python3 scripts/source_store.py add --project-root <root> --file datasheet.pdf \
  --kind datasheet --mpn ESP32-S3-WROOM-1 --manufacturer Espressif \
  --revision v1.3 --url https://...
```

`--url` may be used without `--file` to download (system `curl`; never disable TLS verification).
Verify that manufacturer, exact MPN/variant, package, and revision apply. A generic family page is
an index, not final evidence. For a component set, submit one JSON array with
`source_store.py batch --items-file <items.json>`; failures are isolated per item.

Missing source for a core device blocks formal generation. Generic passives may use an approved
organization profile, but still require concrete MPN/ratings before release when project policy
requires it.

Import existing project evidence or materialize a source without downloading it again:

```bash
python3 scripts/global_library.py import <project>/.kicad-auto/sources <staging-dir>          # dry run: lists what it would publish
python3 scripts/global_library.py import <project>/.kicad-auto/sources <staging-dir> --apply  # writes
python3 scripts/source_store.py materialize --project-root <root> --source-id <source-id>
python3 scripts/global_library.py materialize-component --project-root <root> --mpn <exact-mpn>
```

A repeated materialization returns `status=already_materialized`; one that finds a published
record with unfinished project references repairs them and returns `status=partial_recovered`.
`materialize-component` only links references under `.kicad-auto/library_refs/`; it never puts a
symbol or footprint into the project's `libraries/` (that is `install-component`, below).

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
table-resolved `footprint` library ID and its `footprint_resolution_id` receipt; a receipt alone is
never an acceptable footprint assignment. An explicit user/organization exact-ID lock bypasses
candidate selection only; existence, table resolution and contract checks still run.

### Datasheet-evidence hash

The `datasheet_evidence_hash` names the evidence a part was chosen from:

- An exact-MPN part: the `sha256` of its persisted datasheet `source_refs` row (for a
  project-symbol part, the vendor source the pin table came from). Never the hash of
  `parameter_results.json` or another derived staging file.
- A generic part (`exact_mpn: null`: passives chosen by value, test points, jumpers, mounting
  holes): omit the field; the resolver and `build_footprint_assignment` fill the fixed
  generic-part evidence marker
  `sha256:b9f41663b01e1af5d9ae0b44e6a5c095b4a36710dd9233449e62feee6b70c49e`. An exact-MPN row that
  omits the hash or passes the marker is refused.

Reuse one representative's receipt for exact-identical package intents only while its table/index
hash and contract result remain valid for every assigned reference. Record each
`resolve_footprints_batch` chunk's size, elapsed time, index hash and outcome in staging
diagnostics.

An exact-MPN batch hit reuses the published symbol-footprint binding when its table resolution and
stored binding-contract, symbol-resource and footprint-resource SHA-256 fingerprints are
unchanged; AI does not then review library correctness. Any identity change returns the item to
deterministic parsing and contract validation.

### Global resources: exclusion, retirement

Every global resource records where it was published from:

```bash
python3 scripts/global_library.py list-resources --mpn <exact-mpn>
```

lists symbols, footprints, bindings, extractions and sources with `origin_path`, `origin_exists`
(false once the publishing project is gone), `published_at`/`updated_at`, and active/retired
status. To keep one run from reusing resources an abandoned run left behind without retiring them
for everyone, put the abandoned project directory in `intent.exclude_global_origin_prefixes` of
each `resolve_footprints_batch` row; such a binding is not offered as a `global_hit` and the row
resolves through the index scan. A machine-wide exclusion goes in the global-library config as
`exclude_origin_prefixes`. Retire a binding only when it is wrong for the part.

A published binding that turns out to be wrong (for example, mirrored pin numbering against the
manufacturer drawing) is retired. It is never deleted or hand-edited in the library:

```bash
python3 scripts/global_library.py list-bindings --mpn <exact-mpn>
python3 scripts/global_library.py retire-binding --mpn <exact-mpn> --footprint-lib-id <lib:fp> \
  --reason "..." --actor <who> [--superseded-by <binding-id>] [--retire-footprint] [--apply]
python3 scripts/global_library.py reinstate-binding --binding-id <id> --reason "..." --actor <who> [--apply]
python3 scripts/global_library.py retire-resource --mpn <exact-mpn> --resource-id <symbol.|footprint.id> \
  --reason "..." --actor <who> [--apply]
python3 scripts/global_library.py reinstate-resource --mpn <exact-mpn> --resource-id <id> --reason "..." --actor <who> [--apply]
```

Every command that writes the global library is a dry run without `--apply`: run it once, read
the reported change, then repeat with `--apply`. Never probe the CLI with a guessed argument and
`--apply`. `retire-resource` retires one content (one `resource_id` from `list-resources`) while a
same-named resource with other content stays active. `--retire-footprint` also forbids that
footprint for this MPN with any symbol; use it when the footprint itself is wrong for the part.
`--superseded-by` links the replacing active binding of the same exact MPN. A retired binding
never yields `global_hit`; `resolution_diagnostics.retired_global_bindings` carries the reason plus
`superseded_by_footprint_lib_id`: re-resolve with that ID in `candidate_lib_ids`. A receipt issued
before the retirement is rejected with status `binding_retired`. Only `reinstate-binding` undoes a
retirement. See `docs/global-library.md` for the record fields.

A resource that resolves through the project's library table (a project nickname such as
`SP4Cam:S013`) is never published to the global library
(`global_library: {published: false, reason: project_library}`).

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
  `symbols/`, `footprints/` and `bindings/`, then discard the directory. `resolve_footprints_batch`
  writes the binding; a bare `create_footprint_resolution_receipt` does not.
- A footprint that a project actually uses lives in that project's `libraries/` and project tables,
  so the project opens on another machine.
- A global binding published from another project's `libraries/` keeps that project's nicknames
  and never resolves here until it is installed:

  ```bash
  python3 scripts/global_library.py install-component --mpn <exact-mpn> --project-root <root> \
    [--binding-id <id>] [--apply]
  ```

  It copies the bound symbol and footprint byte for byte to `libraries/<nickname>.kicad_sym` and
  `libraries/<nickname>.pretty/` under the binding's own lib_ids, registers both in the project
  tables and records the binding in `libraries/manifest.json` `installed_bindings[]`; dry run
  without `--apply`, and a repeat changes nothing. A different same-named symbol, footprint or
  table entry is refused (`project_library_conflict`).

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
run `check_footprint_pad_nets` on the schematic.

A connector footprint does not record which side the cable or mating board enters from, and no
tool guesses it from the footprint name. The connector's mounting style, footprint-local mating
face and access intent go into its `component_roles.v1` record in semantic analysis
(`sch-semantic-analysis` `references/artifact-contract.md` "Component roles"), never into
`libraries/manifest.json`. The manifest's full shape is the public schema
`references/schemas/project_library_manifest.v1.schema.json`.

Assigning a new, resolvable footprint copies its library BOM and position-file inclusion flags to the symbol. Explicit `in_bom` and `in_pos_files` arguments override the defaults. An unresolved footprint leaves the symbol’s flags in place and is reported by static review. Reassigning the same footprint preserves subsequent attribute edits.
