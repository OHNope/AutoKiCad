# Generation Handoff

Use `scripts/bundle.py` and the JSON Schemas under `references/schemas/`. `bundle.py contract` is
the authoritative machine-readable description of every command's inputs, side effects, state
transitions and exit statuses, and `bundle.py schema --artifact <kind>` prints any artifact's
schema; use them instead of inspecting script or test implementation.

## Project layout

```text
project/
  board.kicad_sch
  .kicad-auto/
    state.json
    staging/gen-<id>/
      handoff_manifest.json
      topology_draft.json
      generation_report.json
      generation_report.md
      report-assets/
      workflow-artifacts/
    generations/gen-<id>/
    confirmations/items.json
    sources/
```

`gen-<id>` is the canonical naming rule; the complete directory name is the generation ID.
`bundle.py init` creates exactly one unpublished generation directory, and
`begin_schematic_generation_workflow` binds that same directory. Do not also initialize
`.kicad-auto/generation/<id>`, a second staging directory, or a manually assembled handoff
template. Machine-produced phase receipts live under `workflow-artifacts/`; generation artifacts
such as `project_spec.json` and `topology_spec.json` remain at the staging root.

Every `candidate_ready` bundle contains `handoff_manifest.json`, `schematic_snapshot.kicad_sch`,
`generation_report.json`, `generation_report.md` (a non-authoritative view of the JSON report),
`project_spec.json`, `topology_spec.json`, `semantic_manifest.json`, `constraint_set.json`,
`source_refs.json`, `footprint_assignment.json`, `parameter_results.json`,
`confidence_annotations.json`, `generation_errors.json`, `object_refs.json` and
`placement_analysis_evidence.json`. Artifacts use `{schema_version, generation_id, items: []}`
unless their schema says otherwise. Published bundles are immutable. Review creates a separate
bundle and links it by generation ID and hashes; it never edits generation artifacts.

`bundle.py report --staging <staging> [--state <state>]` regenerates the report at any stage. A
source used as a datasheet must carry a 1-based page locator when the report is to show a page
image; missing page locators and unavailable cached images stay in the report's `unresolved`
list. The report is a projection: the handoff manifest, source registry, schematic, and
verification receipts stay authoritative.

The manifest references one fresh `sch_semantic_analysis_handoff.v1`, bound to the analysed
topology fingerprint and analysis-snapshot hash. At publication the final object binding receipt
must match the final snapshot SHA-256, the unchanged topology fingerprint, the semantic-handoff
hash, and unique final bindings for every authoritative semantic object. GUI diagnostics in
`verification_evidence` remain `null` until reload/reopen of that exact snapshot is proven.

`semantic_manifest.json` is produced by `$sch-semantic-analysis` with its `semantic_manifest.v1`
schema; generation does not own a second semantic writer. Decoupling relations are first-class
items, added through the semantic-analysis skill:

```bash
python3 ../sch-semantic-analysis/scripts/semantic_manifest.py add-decoupling \
  --manifest <staging>/semantic_manifest.json \
  --relation-id relation.decouple.u1.vdd1.c5 \
  --capacitor-ref object.C5 --capacitor-power-pin 1 --capacitor-ground-pin 2 \
  --device-ref object.U1 --device-power-pin VDD1 --rail +3V3 \
  --source-ref source.u1.datasheet --evidence-ref profile.u1.decoupling \
  --constraint-profile-id project.decoupling.default.v1
```

## Object identity

Every generation artifact names a placed symbol by one `object_ref_id`: `object.<Reference>`, with
the KiCad reference spelled exactly as annotated (`object.U1`, `object.C10`). `object_refs.json`,
`footprint_assignment.json`, `semantic_manifest.json`, `constraint_set.json`, sch-semantic-analysis
`compile-generated` object refs, `bind-final` receipts and `bundle.py finalize` all use this one
spelling. Power and flag symbols (`#PWR01`, `#FLG01`) have no object ref. A lower-case
`object.u1` is only a read-side alias; `ref:U1`, bare `U1` and UUIDs are not object refs.

## States

- `candidate_ready`: schematic is safely parseable and all round-trip checks passed. This is not
  `sch2pcb_ready`. The referenced semantic handoff is `schematic_ready`; PCB-only gaps remain
  explicit as `pcb_blockers` until `pcb_ready`.
- `partial`: the candidate is safely parseable and a fresh semantic handoff exists, but a
  schematic-required semantic scope remains incomplete.
- `blocked`: a parseable partial candidate/evidence exists, but generation cannot safely finish
  because a schematic-required source, variant/footprint contract, or object binding failed.
- `failed`: no safe schematic candidate exists; diagnostics only.

## Commands

```bash
python3 scripts/bundle.py init --project-root <root> --schematic <path>
python3 scripts/bundle.py assign-footprint --staging <staging> --reference <ref> \
  --resolution-id <resolution_id> --selection-reason "<why>"
python3 scripts/bundle.py attach-semantic --staging <staging> \
  --handoff <semantic-handoff> --explain
python3 scripts/bundle.py finalize-and-publish --staging <staging> \
  --semantic-handoff <workflow-handoff> \
  --verification-receipt <verification-receipt.json> \
  --phase-token <immutable-publish-token>
python3 scripts/bundle.py explain --staging <staging-dir> --state candidate_ready \
  --phase-token <immutable-publish-token>
```

`finalize-and-publish` is the normal `candidate_ready` entry: it runs attach, finalize, validate
and publish in one invocation and returns the only terminal receipt; no phase-completion call is
valid after it. The separate `attach-semantic`, `finalize`, `validate` and `publish` commands are
for bounded diagnosis. `assign-footprint` is the per-object CLI form of
`build_footprint_assignment` for a staging directory outside an active workflow.

`explain` is read-only and exits `0` when the requested state is ready and `2` when gaps remain.
A gap's `classification` says where to act: `staging_copy_stale` means `finalize` /
`finalize-and-publish` refreshes that staging copy, so do not edit it;
`authoritative_artifact_defect` points to the absolute source artifact (`authoritative_path`) that
must be corrected before finalization; `unresolved` means the origin could not be established and
stays fail-closed.
