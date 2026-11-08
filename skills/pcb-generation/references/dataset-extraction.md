# Dataset extraction (end of every generation run)

Every sch-generation and pcb-generation run ends by adding its cases to the dataset store
(`~/.kicad-auto/datasets`, or `$KICAD_AUTO_DATASET_ROOT`). It is not a workflow phase: on the
schematic side it runs after `immutable_publish` and `--export-reports`, before the final message;
on the PCB side after `publish_pcb_generation_bundle`, or after the final checkpoint for a
candidate-only run. A blocked or rejected run is extracted too, as a `failure` case.

## Who does what

1. Dispatch one read-only worker through `../sch-generation/scripts/worker_protocol.py` with
   `output_packet.schema_version = "dataset_extraction_packet.v1"`. Its inputs are paths and
   hashes only (the run's design files, the plan/semantic/review artifacts it should read, the
   evaluator receipts). It writes case drafts to scratch and returns the packet:
   `{schema_version, packet_id, dispatch_sha256, scope, input_artifacts, status,
   case_drafts: [{path, sha256, files: {layout_path: source path}}], blockers}`, where
   `packet_id` is the dispatch's `dispatch_id`, `scope` its `scope_id`, and `input_artifacts`
   lists the dispatched input packet among the refs it read.
2. The orchestrator validates it: `python3 ../sch-generation/scripts/dataset_extraction_packet.py <packet> <root>`
   (also run by `worker_protocol.py settle`).
3. The orchestrator stores each draft (the only writer):
   `python3 ../sch-generation/scripts/dataset_store.py ingest --draft <draft> --file <layout_path>=<path> ...`.

## The case draft (`dataset_case.v1` without `case_id`, `split` and dependency hashes)

- `schema_version`: `dataset_case.v1` (the validator refuses a draft without it).
- `case_type`: `whole_board` (finished board plus its copper-stripped copy, made with
  `../build-routing-test/scripts/strip_copper.py`), `local` (one key signal_path or finding
  region, in the routing benchmark's `real_*` request shape: nets, tool, arguments, groups, pairs),
  `decision` (AI-declared component roles, signal classes, placement intent with their evidence)
  or `failure` (tool error, API gap, rejected bundle).
- `source`: `{project, family, run_id}`. `family` is the original board or project family: the
  store fixes calibration/validation per family, so regions of one board stay in one set.
- `dependencies`: every file the case consumed, recursively -- board, `.kicad_pro`, `.kicad_dru`,
  schematic, the planning artifacts a request names (a special-route `plan_artifact`), the
  semantic handoff documents, configs and project library files -- each
  `{layout_path, role}` with `role` in `board|project|design_rules|schematic|planning|semantic|
  config|library|evidence`. A request refers to inputs only by `layout_path`.
- `versions`: `{tool_build, kicad, engine, evaluators: {name: version}}` (null when unused).
- `request`: what to re-run on the restored layout (tool and arguments), when the case has one.
- `observed_metrics`: `{evaluator: {evaluator_version, values}}` from the existing evaluators
  (route quality, differential pairs, acid angles, post-fill, placement validation, pad distances,
  DRC/ERC counts, static checks, presentation lint) and the new checks. They are observations, not
  answers.
- `expected_constraints`: from the prompt, datasheets or the user, each with
  `source: {kind, ref}` and either `compiled: {check, ref, op, value...}` (one evaluator call plus
  a comparison) or `text` (left for model judgement).
- `adjudicated_labels`: always `[]` for now.
- `failure_reason` (failure cases only): `{category: api|schema|confirmation|electrical, detail}`.
  Only an electrical failure could ever become a quality counterexample, and never automatically.

`dataset_store.py restore --case <id> --out <new dir>` rebuilds the layout, writes the case as
`dataset-case.json` at its root and fails on the first missing input; a case is complete only
when it re-runs from that directory alone. A board restored there binds the case's `semantic`
dependencies as its handoff and its `schematic` dependency for parity, as a workspace binds them,
so a pcb-review `init` on the restored board reproduces the case's findings.
