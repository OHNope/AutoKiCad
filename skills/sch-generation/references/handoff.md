# Generation Handoff

Use `scripts/bundle.py` and the JSON Schemas under `references/schemas/`.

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

Every `candidate_ready` bundle contains:

- `handoff_manifest.json`
- `schematic_snapshot.kicad_sch`
- `generation_report.json`
- `generation_report.md` (generated from the JSON report; non-authoritative readable view)
- `project_spec.json`
- `topology_spec.json`
- `semantic_manifest.json`
- `constraint_set.json`
- `source_refs.json`
- `footprint_assignment.json`
- `parameter_results.json`
- `confidence_annotations.json`
- `generation_errors.json`
- `object_refs.json`
- `placement_analysis_evidence.json`

Artifacts use `{schema_version, generation_id, items: []}` unless their schema says otherwise.
Published bundles are immutable. Review creates a separate bundle and links it by generation ID
and hashes; it never edits generation artifacts.

`bundle.py report --staging <staging> [--state <state>]` regenerates the report at any stage. It
walks persisted source/evidence references, retains URLs and hashes, records cache provenance, and
materializes requested datasheet page screenshots under `report-assets/`. A source used as a
datasheet must carry a 1-based page locator when the report is to show a page image; missing page
locators and unavailable cached images are retained in the report's `unresolved` list. The report
is a projection: the handoff manifest, source registry, schematic, and verification receipts stay
authoritative.

`gen-<id>` is the canonical naming rule; the complete directory name is the generation
ID. `bundle.py init` creates exactly one unpublished generation directory, and
`begin_schematic_generation_workflow` must bind that same directory before phase completion. Do not
also initialize `.kicad-auto/generation/<id>`, a second staging directory, or a manually assembled
handoff template. Machine-produced phase receipts live under `workflow-artifacts/`; generation
artifacts such as `project_spec.json` and `topology_spec.json` remain at the staging root.

Initialize staging immediately after request normalization. Write `project_spec.json` as facts are
learned, keeping requirements, locks, open questions, core parts, and mechanical intent in their
own typed fields instead of one overloaded `items` array. Persist `topology_draft.json` before the
first topology compile or authoring batch so an interrupted run can resume the complete draft
rather than reconstructing it from chat memory. The draft records intended parts, exact
endpoints/nets, functional-block membership, locks, and unresolved items; it is draft evidence, not
authority to create connections without explicit pin-level authoring evidence, and it is not a
bundle artifact.

`topology_spec.json` is the as-built spec. `build_topology_write_receipt` writes it once from the
applied topology snapshot and binds it into the `topology_write` receipt, so the published bundle carries exactly
one hash-bound topology description rather than three revisions of the same file.

The manifest also references one fresh `sch_semantic_analysis_handoff.v1`. Its semantic core is
bound to the pre-presentation topology fingerprint and analysis-snapshot hash. After presentation,
generation attaches `final_object_binding_receipt.json`; that receipt must match the final generation
snapshot SHA-256, the unchanged topology fingerprint, the semantic-handoff hash, and unique final
UUID/`mcp_ref` bindings for every authoritative semantic object. `input_hashes` still binds the exact
`placement_analysis_evidence.json` hash. Semantic artifact paths/hashes are validated as a second
closure; generation does not republish their PCB guidance.

Every footprint-assignment item stores the backend candidate list, selection reason, package
evidence, contract result, resolution receipt and library-index hash. `candidate_ready` also binds
`verification_evidence`: disk snapshot hash, CLI ERC result, library-resolution result, GUI reload
state and GUI diagnostics. GUI diagnostics remain `null` until reload/reopen of that exact snapshot
is proven.

`semantic_manifest.json` is produced by `$sch-semantic-analysis` using its dedicated
`semantic_manifest.v1` schema. Decoupling relations are first-class items, not free-form notes.
The generation bundle consumes the published artifact for compatibility; it does not own a second
semantic writer. Add relations through the semantic-analysis skill:

```bash
python3 ../sch-semantic-analysis/scripts/semantic_manifest.py add-decoupling \
  --manifest <staging>/semantic_manifest.json \
  --relation-id relation.decouple.u1.vdd1.c5 \
  --capacitor-ref object.C5 --capacitor-power-pin 1 --capacitor-ground-pin 2 \
  --device-ref object.U1 --device-power-pin VDD1 --rail +3V3 \
  --source-ref source.u1.datasheet --evidence-ref profile.u1.decoupling \
  --constraint-profile-id project.decoupling.default.v1
```

Bundle validation resolves nested provider/consumer component refs against `object_refs.json`,
source refs against `source_refs.json`, functional-block `relation_refs` against relations in the
same manifest, and rejects duplicate relation IDs. Physical PCB claims remain deferred fields.

## Object identity

Every generation artifact names a placed symbol by one `object_ref_id`: `object.<Reference>`, with
the KiCad reference spelled exactly as annotated (`object.U1`, `object.C10`). `object_refs.json`,
`footprint_assignment.json`, `semantic_manifest.json`, `constraint_set.json`, sch-semantic-analysis
`compile-generated` object refs, `bind-final` receipts and `bundle.py finalize` all use this one
spelling. Power and flag symbols (`#PWR01`, `#FLG01`) have no object ref. A lower-case
`object.u1` is only a read-side alias; `ref:U1`, bare `U1` and UUIDs are not object refs. The
library_contract phase gate rejects a `footprint_assignment.json` item whose `object_ref_id` is not
`object.<its reference>`, and `build_footprint_assignment` derives it from the row's reference.

## States

- `candidate_ready`: schematic is safely parseable and all round-trip checks passed. This is not
  `sch2pcb_ready`. The referenced semantic handoff is `schematic_ready`; PCB-only gaps remain
  explicit until `pcb_ready`.
- `partial`: the candidate is safely parseable and a fresh semantic handoff exists, but a
  schematic-required semantic scope remains incomplete.
- `blocked`: a parseable partial candidate/evidence exists, but generation cannot safely finish
  because a schematic-required source, variant/footprint contract, or object binding failed.
  PCB-only gaps remain on `candidate_ready` as `pcb_blockers` instead.
- `failed`: no safe schematic candidate exists; diagnostics only.

## Commands

```bash
python3 scripts/bundle.py contract
python3 scripts/bundle.py schema --artifact footprint_assignment
python3 scripts/bundle.py init --project-root <root> --schematic <path>
python3 scripts/bundle.py assign-footprint --staging <staging> --reference <ref> \
  --resolution-id <resolution_id> --selection-reason "<why>"
python3 scripts/placement_evidence.py collect --staging <staging> --project-root <root>
python3 scripts/bundle.py attach-semantic --staging <staging> \
  --handoff <semantic-handoff> --explain
python3 scripts/bundle.py attach-semantic --staging <staging> --handoff <semantic-handoff>
python3 scripts/bundle.py finalize --staging <staging>
python3 scripts/bundle.py finalize-and-publish --staging <staging> \
  --semantic-handoff <workflow-handoff> \
  --verification-receipt <verification-receipt.json> \
  --phase-token <immutable-publish-token>
python3 scripts/bundle.py explain --staging <staging-dir> --state candidate_ready \
  --phase-token <immutable-publish-token>
python3 scripts/bundle.py validate --staging <staging-dir> --state candidate_ready
python3 scripts/bundle.py publish --staging <staging-dir> --state candidate_ready \
  --phase-token <immutable-publish-token>
```

`contract` is the authoritative machine-readable description of command inputs, filesystem side
effects, state transitions, normalization/migration behavior, and exit statuses. `schema` prints the
public JSON Schema for any generation artifact listed by `contract`. Use these commands instead of
inspecting script or test implementation.

`finalize-and-publish` is the normal `candidate_ready` entry. It replaces the model-visible
`attach-semantic -> finalize -> validate -> publish` chain with one invocation
while preserving the same independently hash-bound receipts and the atomic publication boundary.
Its structured result includes the completed workflow's hash-bound `terminal_receipt`; this is the
only normal terminal receipt and no subsequent phase-completion call is valid. The individual
commands remain available for compatibility and bounded diagnosis.

`explain` is read-only: it does not materialize `schematic_snapshot.kicad_sch` or update the
manifest. It returns JSON containing validation gaps, the semantic/binding/verification/placement
receipt status, and deduplicated suggested actions. Exit status is `0` when the requested state is
ready and `2` when gaps remain.
Each gap may also identify the affected `artifact_kind`, its `authoritative_path`, the
`staging_copy_path` that validation inspected, and a `classification`. `staging_copy_stale` means
the compatibility copy will be refreshed by `bundle.py finalize`/`finalize-and-publish`; it is not
an instruction to edit that copy. `authoritative_artifact_defect` points to the absolute source
artifact that must be corrected before finalization. An `unresolved` classification means the
origin could not be established and must remain fail-closed.

Inside a generation workflow, `footprint_assignment.json` is produced by the
`build_footprint_assignment` MCP tool in `library_contract` and repaired after topology only by
`refresh_library_contract_artifacts` (see [stage-3-library-evidence.md](stage-3-library-evidence.md)).
`assign-footprint` is the per-object CLI form of the same item builder: it builds one object's item
from a fresh resolver `resolution_id`, with `object_ref_id` `object.<Reference>` (an `--object-ref`
that differs is refused), and validates it before writing. Exit status `2` prints JSON errors and
leaves the artifact unchanged. It refuses once a semantic handoff is attached.

`attach-semantic --explain` is a read-only preflight and must pass before the semantic workflow
phase transition. It validates the same schema, topology, freshness, placement evidence, six
generated direct input bindings and `footprint_assignment.json` content as the mutating form, but
does not update staging. The footprint content rules are the ones `validate` applies at
`candidate_ready`, checked against the object inventory finalize will persist. Both forms fail with
the same `footprint_assignment.json:` errors, because attachment locks that artifact's hash.

`attach-semantic` references the semantic handoff in place. It stores the project-relative path,
hash, analysis ID, semantic state, topology fingerprint, and placement-evidence hash in
`handoff_manifest.json`; it does not copy the handoff or its artifacts. `finalize` writes
`final_object_binding_receipt.json` into staging: the supplied `--binding-receipt`, or, when
omitted, one it derives from the final schematic once the projection shows the circuit unchanged.

For `candidate_ready`, `finalize` is the only supported writer of `generation_checks` and
`verification_evidence`. It verifies all receipt hashes, requires the verification receipt to bind
the exact semantic handoff, imports the final evidence, and normalizes the semantic compatibility
views into generation-owned artifacts without weakening the generation footprint/source contracts.
It rejects any check that is not proved by the verifier, semantic handoff, or final binding receipt.
By default it consumes `semantic_analysis_handoff` and `verification_receipt` directly from the
bound workflow artifact chain and `final_object_binding_receipt.json` from staging. The three
receipt-path flags remain explicit overrides for diagnostics and compatibility; they are not a
normal copy workflow.

Publishing recomputes hashes, creates the snapshot if applicable, rechecks verification-to-semantic
freshness, validates path/reference closure, renames the staging directory into the immutable
generations directory, and atomically updates `state.json`.

No command performs implicit schema migration. Unsupported `schema_version` values fail with exit
status `2`. `finalize` performs only the documented compatibility normalization into
generation-owned artifacts; it never rewrites the source semantic handoff. A successful
`candidate_ready` publish also appends the immutable-publish receipt and marks an active hard-state
workflow complete.
