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
  bindings, evidence artifacts and the component fact store are all stored in the global library.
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
  degrade to project-local writes; this is a compatibility exit, not the normal path. The component
  fact store has no such exit: cross-project reuse is its only reason to exist, a project-local fact
  store is meaningless, and it fails outright when the global library is unavailable.

## Storage layout

```
~/.kicad-auto/library/
  manifest.json          # whole-library index: sources / extractions / pdf_assets / symbols /
                         # footprints / bindings / semantic_profiles / component_facts / artifacts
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
| component fact store | `records/component_facts/` | `publish_component_facts` |
| vendor placement corrections (JLCPCB etc.) | `records/assembly_placement/` | `publish_assembly_placement` (written by `fit_jlcpcb_placement`) |
| component preference table (global layer) | `records/component_preferences/global.json` | `publish_component_preferences` (written by `record_component_preferences`) |

`component_semantic_profile.v1` is a derived index, not authoritative content: it summarizes which
sources, extractions, symbols, footprints, bindings and fact store an exact MPN has, so a resolver gets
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
retired. This mirrors the fact store's `revoke_fact`: one at a time, with a mandatory reason and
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

## Component fact store

### The problem it solves

A structured extraction is "what this datasheet says", at whole-file granularity: when
`extraction_version` falls behind `EXTRACTION_VERSION` the whole file is invalidated, and when the
score is below `MIN_SCORE` the whole file is unusable. That model is right for one-shot extraction, but
it cannot carry gradual accumulation: every schema extension knocks down everything gathered before.

The fact store answers a different question: **"for using this chip this way in this design, what do
we already know and what is still missing"**. Its record unit is not `MPN → fact` but
`MPN → (condition set, fact)`. Whether a GPIO is used, or must have surrounding circuitry, is not a
property of the chip but of "chip × this usage"; an incremental library without a condition dimension
quickly contradicts itself, recording the same GPIO as `must` once and `unused` another time.

### Condition scope

A fact applies only when its `conditions` are a **subset** of the condition set the caller declares.
An unconditional fact (`conditions: []`) always applies. Declaring extra conditions does not affect
matching.

When several facts apply to the same subject + predicate, the one with more specific conditions (more
conditions) wins and the rest go into `overridden`. **Equally specific facts whose `object`s disagree
are not decided automatically**: both go into `needs_confirmation`, and a `conflicts` record is
produced for the confirmation queue to handle. Self-contradiction is the most common way this kind of
incremental store dies, and silently picking one turns a contradiction into contamination.

`unlocked_by_conditions` in the query result lists condition names that "exist in the library but are
not unlocked by the current conditions", so the caller knows the knowledge exists but its scope does
not match.

### What is recorded and what is not

The record unit of a fact is a **pin-level constraint**, not a netlist.

| Content | Predicate | Status |
| --- | --- | --- |
| Decoupling capacitor value/count/per pin + return net | `decoupling` | recorded |
| Pull direction/resistance + **which rail it pulls to** | `pull` | recorded |
| Other required external components | `requires_external` | recorded |
| Strapping level, sampling time, forbidden states | `strap_state` | recorded |
| Disposition of unused pins | `unused_disposition` | recorded |
| Multi-terminal structures such as feedback dividers, crystal load, USB termination | `network` | structure recorded, see below |
| **Switches / buttons / connectors** | — | **not recorded** |

`pull.net` and `decoupling.return_net` are required. The other end of a connection cannot be implied by
convention: "pull-up" is ambiguous when a chip has several supply domains, and a default return to GND
is an assumption nobody ever recorded.

Switches are not recorded because **they are not a datasheet requirement on the chip**. The datasheet
says "IO0 is sampled at reset and must be high for SPI boot"; it does not say to put a button here. A
button is a design decision that belongs in `conditions` (`manual_boot_control`) and the
functional-block contract, not in chip knowledge. Write it into a chip fact, and that fact is wrong the
next time a board without a button is built.

### `network`: multi-terminal structures

Multi-terminal structures use `network`, whose object is a small subgraph: `nodes` + `edges` +
`formula`.

**Concrete values are recorded.** Most component values are not really calculated by anyone: the
USB-C CC pin's Rd = 5.1k comes from the Type-C specification, 100nF per supply pin comes from the
datasheet, and crystal load capacitance comes from the crystal's datasheet. Copying these is correct,
so the values are stored directly.

Only one kind of value cannot be stored: **a value that holds only at one operating point but carries
no condition**. TPS61023's 1M/845k divider is correct for a 5V output and wrong for a 3.3V output;
recording it unconditionally hands the next design a value that is simply wrong.

This is **a question of right and wrong, not of precision**: hobby boards fall into it just as much as
production boards. The axis that separates cases is not "hobby vs commercial" but "what does this value
depend on".

| `value_source` | Meaning | `value` |
| --- | --- | --- |
| `datasheet_fixed` | Fixed by the device or a specification, independent of anything | required |
| `design_calculated` | Depends on the target operating point | **may be stored once `conditions` are declared**; otherwise omitted, with a `formula` given |

Three normal ways to write it:

1. **Universal value** — `datasheet_fixed`, value stored, no conditions needed.
2. **The datasheet gives an instance value for some operating point** — `datasheet_fixed`, value stored,
   `conditions: ["vout_5v0"]`. You are copying the row of the datasheet table for the target voltage,
   not calculating.
3. **The datasheet gives only a formula** — `design_calculated` with a `formula` and no value; or, after
   calculating, with the value and a note of which operating point it was calculated for, so the next
   design at the same operating point can reuse it directly.

Because conditions are part of a fact's identity, the same divider at 5V and at 3.3V is two coexisting
facts that never overwrite each other.

This is also the concrete form of the line "not chip-specific circuit templates" in
[functional-blocks.md](../skills/sch-generation/references/functional-blocks.md): it is not "values
may not be recorded" but **record clearly under which conditions the value holds**. An unconditional
operating-point value is what a template is.

### Ownership versus `application_circuit`

The extraction schema's `application_circuit` can express part of the same content
(`decoupling_cap`, `feedback_resistor_top_ohm`, `vout_formula` and so on). The authoritative mapping is
`APPLICATION_CIRCUIT_OVERLAP` in `component_facts.py`, printable with `component_facts.py schema`.

Rule: **facts first; `application_circuit` is the fallback when no fact applies.**

The two layers are not redundant: `application_circuit` holds the whole datasheet's unconditional
recommended values, at whole-file granularity, invalidated wholesale with `EXTRACTION_VERSION`; facts
are scoped by usage, traced one by one to a page and the original text, and can be reviewed and revoked
individually. Getting a value from `application_circuit` is itself the signal "a fact should be
recorded for the current usage"; this is how the incremental library fills up, with no separate
migration process.

### Per-predicate freshness

`PREDICATE_VERSIONS` records a separate schema version for each predicate's `object` payload. Bumping
one of them invalidates only the facts using that predicate, and the rest stay fresh. This is the most
fundamental difference between the fact store and the extraction cache, and the precondition for it to
keep accumulating. **Do not bump every predicate at once to force a whole-library refresh**: that is
the same as falling back to whole-file invalidation.

### Version safety

Every `datasheet_fact` must carry locatable provenance: a `source_hash` (`sha256:<64 hex>`) plus the
`evidence` text, and a fact missing either one may not be stored. Assertions that cannot be reviewed
are exactly the path by which a shared library silently contaminates every downstream board.

Queries pass the `current_source_hash` the current project actually uses. When it differs from the hash
the fact recorded, the fact is **downgraded to `needs_confirmation` rather than discarded**: the part
did not change, the document did, and the old fact is still the best starting point; it just no longer
proves itself. This rule ensures cache reuse never bypasses a fail-closed gate.

### Revocation granularity

`revoke_fact` retires one fact at a time, moving it into `history` after recording the reason and
actor. Correcting one bad extraction does not require throwing away all other knowledge about the part.
Superseded old records also go into `history`, capped by `MAX_HISTORY_ENTRIES`.

### Page hints

`page_hints` are bucketed by `source_hash` and record "which pages once answered which topic". They are
pure acceleration: no `guidance_strength`, no provenance, and they never enter the evidence chain.
After a datasheet revision the hash changes, the hints lapse naturally, and reading falls back to the
page selection in the datasheets skill's `field-extraction-guide.md`. A wrong hint costs at most a few extra pages; it cannot
contaminate the library.

### Trust by default; safety comes from review on a miss

`evidence_eligible` returned by `query_facts` **defaults to `true`**, controlled by
`component_facts.evidence_eligible` in `global-library.json`. A clean hit does not require re-reading
the original PDF and page images.

"Distrust by default" is deliberately not used as the safety mechanism here. A library that is never
trusted is pure overhead: the full datasheet is read anyway, with the write cost added on top. And "run
a few projects first, then decide whether to turn it on" is a manual judgement that no mechanism ever
triggers, which in practice means it is never turned on.

The real safety mechanism is **incidental review on a miss** (`verify_facts`). A cache miss sends the
reader back to the datasheet, and the pages it opens usually already carry earlier recorded facts;
reviewing them costs nothing extra because the pages are already open. **The library therefore audits
itself in proportion to how often it fails**: the less complete its answers, the more it gets
reviewed.

- `confirmed`: a fact observed to still hold; `verification.count` is incremented and stamped with a
  timestamp and the source_hash.
- `contradicted`: `{fact_id, reason, evidence}`, revoked immediately. The current reader has the
  document in hand and stands on better ground than the earlier judgement. The revoked record goes into
  `history` together with the contradicting evidence, traceable and reversible, and the caller then
  records the corrected fact.

### Where this loop cannot reach

Review happens only on a miss, so **a fact that is both wrong and always hit is never reviewed**: the
place where risk concentrates is exactly the place the audit does not cover.

So every fact records `verification.count` and `last_verified_at`. `count == 0` means it has never been
independently reviewed since it was written. That does not make it untrustworthy, but it is visible in
the query result's `unverified`, and `reverification_targets` gives a review list ordered by "fewest
audits first, longest since last review first", with `pdf_page` attached. When a reader goes back to
the PDF because of a gap, the facts on the list that fall on the pages it is about to open can be
reviewed for free.

This is the full condition that makes trust by default hold up: **a continuously running mechanical
audit + explicit visibility of the audit's blind spots**, not a manual "observe for a while first".

### Limits of trust

Trust by default is not unconditional trust. In the following cases `evidence_eligible` is forced to
`false`; the first three are all **the library itself reporting that it does not know**, which is a
different thing from "not trusting the library":

1. `conflicts` — equally specific facts contradict each other.
2. `source_hash_mismatch` — the document version the fact was recorded from differs from this one;
   downgraded to `needs_confirmation`.
3. `stale` — the predicate schema has been upgraded and the fact must be re-extracted.
4. **The caller did not declare `current_source_hash`** — without saying which version of the
   document it holds, it cannot be told that the fact agrees with that document. The fact is still
   returned (as a hint about which pages to read) but not as evidence. Otherwise "not passing a hash"
   would become the easiest way around the version check, and under trust by default that path would be
   the most costly.

### Store-owned fields

`fact_id`, `conditions`, `verification`, `revoked`, `revoked_reason` and `superseded_by` are owned by
the storage layer and always recomputed on record; values supplied by the caller are discarded. If
accepted, each of these fields would make a fact look more reliable than it is: a forged id lets one
fact overwrite an unrelated one; a forged `verification.count` sinks a never-reviewed fact to the
bottom of the review list, **putting exactly the one that most needs checking permanently last**; a
forged `revoked` leaves a zombie record in the active list that nobody serves and nobody reviews.

### Why no vector retrieval

The reuse hit path is an exact-key lookup on `(mpn, conditions)` plus set operations, not a similarity
problem. Approximate retrieval would be a downgrade here, for three reasons:

1. **Vector retrieval has no "miss" state.** The fact store runs precisely on "a definite no → triggers
   reading the PDF → extraction → written back to the library". That definite "no" is the engine. Top-k
   approximate matching always returns results and can never tell "the library really has this fact"
   from "the library has a fact that looks like it", so the library would stop growing because it never
   reports what is missing.
2. **It cannot fail closed.** Every gate in the repository fails closed, and approximate retrieval's
   output has, in principle, no decidable boundary for a gate to use.
3. **The provenance granularity does not match.** A gate needs each fact bound to
   `source_hash + pdf_page + section + evidence`, not a chunk similarity score.

The only place vectors might come in is page selection for datasheets without a TOC or with
irregular section names, which currently falls back to keyword hits in the cached per-page text.
Ranking by embeddings of the cached per-page text could raise the hit rate, and it affects only which
pages are read; a bad ranking only wastes tokens. This is an optional enhancement, not a current
dependency.

Scale judgement: the global library currently has about 30 components, and any vector scheme is a net
loss. The trigger for real re-evaluation is cross-MPN analogy ("how did I wire the EN pin on the LDOs
I've handled") becoming a real need, and even then it should be an exploration tool, not an evidence
source fed to the generator.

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
  automatically.** The same discipline as the fact store: silently picking one turns a contradiction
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
  back. The fact store needs those things because facts are chip knowledge that must be reviewed and
  traced to evidence; the preference table is the user's wish, with no review loop. The cost is that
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

### Relationship to the fact store

The fact store is chip knowledge: "what does this chip need when used this way", recorded by
`MPN × conditions`, sourced from datasheet evidence. The preference table is the user's wish: "which
part do I want for this kind of need", recorded by `category × match × tags`, sourced from the user.
Neither replaces the other: after the preference table selects a part, its surrounding circuitry is
still determined by the fact store and datasheet evidence; and the fact store can never infer "which
part the user wants". The matching discipline is the same (condition subsets, more specific wins,
equal-specificity conflicts are not decided), but the preference table's category is a controlled
vocabulary and passive attributes have a registry and comparison direction, while the fact condition
vocabulary is still free strings.

Field-level contracts, the controlled vocabulary, the attribute registry and tool usage are in
[../skills/sch-generation/references/component-preferences.md](../skills/sch-generation/references/component-preferences.md).

## Public entry points

`skills/datasheets/scripts/component_facts.py`:

```bash
python3 component_facts.py schema
python3 component_facts.py query --mpn <MPN> [--condition C]... [--predicate P]... [--source-hash sha256:...]
python3 component_facts.py record --mpn <MPN> --facts facts.json --actor <who>
python3 component_facts.py verify --mpn <MPN> --source-hash sha256:... [--confirmed fact.xxx]... [--contradicted c.json]
python3 component_facts.py revoke --mpn <MPN> --fact-id fact.xxx --reason "..." --actor <who>
python3 component_facts.py hints --mpn <MPN> --source-hash sha256:... --hints hints.json
python3 component_facts.py list --mpn <MPN>
```

`skills/sch-generation/scripts/global_library.py` (the command-line entry point for
`kicad_auto_mcp.sch.global_library`):

```bash
python3 global_library.py import <path>... [--apply]
python3 global_library.py find-sources --mpn <MPN> [--kind datasheet]
python3 global_library.py find-component-facts --mpn <MPN>
python3 global_library.py find-component-preferences
python3 global_library.py materialize-source --source-id <id> --project-root <root>
python3 global_library.py materialize-component --mpn <MPN> --project-root <root>
python3 global_library.py install-footprint --mpn <MPN> --project-root <root> --library <nickname> [--footprint-lib-id <lib:fp>]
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

The field-level schema is in [../skills/datasheets/references/component-fact-store.md](../skills/datasheets/references/component-fact-store.md).

## Open decisions and experiments

1. The condition vocabulary is currently free strings, exposed only through the
   `condition_vocabulary` summary. Whether a controlled vocabulary is needed, constraining condition
   names per component category, depends on how far condition names actually diverge in the first few
   real projects. Observe first; do not build the table in advance.
2. The real coverage of the review loop is unknown. Observe in real runs whether readers really do
   review the facts on the same page on a miss, whether the `unverified` share falls over time, and
   whether "frequently hit and never reviewed" facts pile up. If the pile-up is significant, consider
   adding age-based forced review then (the extraction cache's `DEFAULT_MAX_AGE_DAYS` is a reference),
   but do not build it in advance.
3. Who writes facts is not settled yet. Currently the `datasheets` skill owns the schema and entry
   points, but `sch-generation` only really fixes this usage and its condition set in stage-3/stage-4.
   Where incidental recording lands should be confirmed in real runs, without planting write points in
   several places in advance.
4. The relationship between facts and the `functional-blocks.md` contract must stay one-way: facts are
   an evidence cache, not chip circuit templates. The principle
   `contracts prevent omissions; they are not chip-specific circuit templates` is not relaxed because
   the fact store exists; facts provide pin-level constraints, and the concrete pin/value/part is still
   resolved from this run's evidence.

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
