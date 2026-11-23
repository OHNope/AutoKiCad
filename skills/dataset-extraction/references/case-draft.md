# Case draft (`dataset_case.v1` without `case_id`, `split` and dependency hashes)

The extraction worker writes one draft per case; the store fills in the omitted fields on ingest.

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
  semantic handoff documents (with the `inputs/*.json` the handoff binds), configs and project
  library files -- each `{layout_path, role, source_path}` with `role` in `board|project|
  design_rules|schematic|planning|semantic|config|library|evidence|manual_copper` and
  `source_path` the file it comes from (absolute, or relative to the draft's directory; the store
  drops it). A request refers to inputs only by `layout_path`. A case
  whose board carries hand-drawn copper (a pcb-review `pcb.routing.manual_copper.<id>` item)
  includes each such `pcb_manual_copper_justification.v2` as a `manual_copper` dependency, which
  marks the case.
- `versions`: `{tool_build, kicad, engine, evaluators: {name: version}}` (null when unused).
- `request`: what to re-run on the restored layout (tool and arguments), when the case has one.
- `observed_metrics`: `{evaluator: {evaluator_version, values}}`, `evaluator_version` equal to
  `versions.evaluators[evaluator]`, from the existing evaluators
  (route quality, differential pairs, acid angles, post-fill, placement validation, pad distances,
  DRC/ERC counts, static checks, presentation lint) and the new checks. They are observations, not
  answers.
- `expected_constraints`: from the prompt, datasheets or the user, each with
  `source: {kind, ref}` and either `compiled: {check, ref, op, value...}` (one evaluator call plus
  a comparison) or `text` (left for model judgement).
- `adjudicated_labels`: always `[]` for now.
- `failure_reason` (failure cases only): `{category: api|schema|confirmation|electrical, detail}`.
  Only an electrical failure could ever become a quality counterexample, and never automatically.

## Restore

`dataset_store.py restore --case <id> --out <new dir>` rebuilds the layout, writes the case as
`dataset-case.json` at its root and fails on the first missing input; a case is complete only
when it re-runs from that directory alone. A board restored there binds the case's `semantic`
dependencies as its handoff and its `schematic` dependency for parity, as a workspace binds them,
so a pcb-review `init` on the restored board reproduces the case's findings.
