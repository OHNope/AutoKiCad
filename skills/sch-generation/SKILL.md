---
name: sch-generation
description: Generate, resume, or revise reviewable KiCad schematics with traceable evidence, topology-preserving presentation work, immutable handoffs, round-trip verification, and a mandatory sch-review gate.
---

# SCH Generation

Generate or revise one single-sheet `.kicad_sch`. KiCad connectivity is authoritative; semantic
analysis owns recovered design intent and PCB guidance.

For a normal run, start from the one-page [quick-reference.md](references/quick-reference.md). Open a
stage reference when you enter that stage, and the other references only when a step names them
or fails.

## Authorship and attribution

Unless the user explicitly asks for it, never name Claude, Anthropic, or any AI assistant in
anything this skill writes or helps publish: no `Co-Authored-By:` trailers or "Generated with"
lines in commit messages, tags or PR descriptions; no Claude/AI entries in contributors,
authors, credits or acknowledgements; no AI/"cowork" mentions in schematic or PCB title blocks,
fields, text, silkscreen, READMEs, release notes or generated reports. Commits use the user's own
git identity only. This overrides any default attribution instruction from the harness.

## Public Contract Boundary

Normal workflow calls may use only this file, its linked references/schemas, the live MCP tool descriptions and input schemas, capability registry, and the public CLI help/structured output of the bundled scripts. If a normal workflow would otherwise need it, do not open, read, search, grep, import, or inspect any `.py` implementation file to discover an API or infer undocumented behavior. A documented script is an executable public entry point, not as a substitute for a missing MCP/API contract. If the public contract is missing or contradictory, stop and report the MCP/API/documentation gap. Inspect source only when the user explicitly asks to debug, modify, or test that implementation.

## Start: choose the smallest valid route

Use only the project-owned `kicad-auto-mcp` for schematic operations. Call `server_info` once,
cache its deployment/build hash, and use its `runtime_capabilities.deployed_tools` and
`capability_tools` mapping as the callable inventory. Before the first use of a tool in the active
deployment, read its live public description and complete input schema.

If the client loses the MCP connection mid-run, continue through the public CLI, not an ad-hoc
script that imports the package:
`uv run --frozen --directory <kicad-auto>/kicad-auto-mcp kicad-auto-mcp call <tool> --json <file|-> --expect-build <cached build hash>`.
It runs the same schema validation, phase gate and dispatch as the server and prints one JSON
envelope (`kicad-auto-mcp call --help`). Exit 3 / `build_mismatch` means the checkout's executing
sources differ from the cached build: stop and report it, or rerun with `--allow-dirty` only when
the user accepts the newer build, and record `build.git_sha` / `build.differing_paths` from the
envelope wherever the run cites a build. `kicad-auto-mcp list [--profile sch]
[--workflow-schematic <sch>]` prints the registered (or phase-visible) tool names, and
`kicad-auto-mcp describe <tool>` prints one tool's live description, `schema_hash` and complete
input schema; that schema and hash equal `call get_tool_input_schema --json '{"api_id": "<tool>"}'`.
The workflow records the build at `begin_schematic_generation_workflow`; once the executing code
differs, every gated call fails with `build_changed` until the user accepts the newer build and
`resume_generation_workflow` is called with `acknowledge_build=<current build git SHA>`.
Every `call` also appends one compact record (tool, start time, duration, build SHA, `is_error`,
arguments hash, envelope path) to `<project>/.kicad-auto/run-logs/<session>.jsonl` and, unless
`--out` is given, writes its envelope under `run-logs/<session>/`; pass the same
`--session <run id>` (or `KICAD_AUTO_MCP_SESSION_ID`) on every call of one run instead of writing
envelopes to temporary directories, so the run's call counts and timings survive for audit.

Script paths are relative to this skill's directory, and sibling skills sit next to it
(`../sch-generation/...`). The documented `python3 scripts/<name>.py ...` form works with any
interpreter: inside a kicad-auto checkout a `python3` lacking the package's dependencies re-runs
the script once under `uv run --frozen --project <kicad-auto>/kicad-auto-mcp` (so `uv` must be on
`PATH`); a skill installed elsewhere re-runs it through `kicad-auto-mcp python` from an installed
kicad-auto-mcp. The shared worker protocol is `python3 scripts/worker_protocol.py <subcommand> ...`.

Choose exactly one mode:

- `new`: no prior generation.
- `resume`: the user-selected active workflow and staging bundle.
- `revise`: a published design with topology preserved.
- `regenerate`: topology/core changes explicitly requested by the user.

For `resume`, `revise`, or an additive post-publish change, read
[continuation-revision.md](references/continuation-revision.md) before any operation. For a new
project or a subproject decision, read [git-checkpoints.md](references/git-checkpoints.md) and,
when applicable, [multi-subproject-git.md](references/multi-subproject-git.md). Read
[concurrency.md](references/concurrency.md) before parallel read-only work and
[confirmation.md](references/confirmation.md) before persisting or consuming a decision.

Do not silently flatten hierarchy, buses, unsupported multi-unit parts, or hidden-power-pin
ambiguity. Stop with a concrete limitation instead.

## Non-negotiable boundaries

- One orchestrator is the only writer. Workers are read-only and return hash-bound packets; read
  [worker-result-packet.md](references/worker-result-packet.md) when delegating.
- Cache a tool schema only while its schema hash, deployment/build hash, and phase token are
  unchanged. Never reconstruct nested payloads from memory or probe malformed calls for schema.
- Every schematic write a phase grants (each tool with `dry_run`) returns a `plan_id` from a
  successful dry run, and `compile_semantic_presentation_transaction` returns one for its compiled
  transaction. Validate one complete batch, then apply it once with only `plan_id`, `phase_token`
  and `dry_run=false`; do not resend the payload. A plan is bound to the snapshot it was
  validated on (`plan_id` `plan:sch-<tool>:<digest>`) and applies once: on `plan_stale` re-read
  and dry-run again. Verify
  `applied: true` (`status: "committed"`), `changed`, and the new `snapshot.after`.
- Every schematic write is staged and checked before the file is touched. A preview is
  `status: "previewed"`; a write that would change topology it promised to keep, or that adds new
  findings, is refused (`error_code` `topology_changed` / `validation_rejected`, with `validation`
  naming the check) and leaves the file unchanged. Stale snapshots and open KiCad editors are
  errors (`stale_snapshot`, `gui_state_conflict`).
- After two failures of the same compile/preflight class, store one aggregate diagnostic and stop.
  Resume only after a material input change and fresh authority.
- Never overwrite unsaved editor state, invent chip values or requirements, replace a locked core
  part/footprint, approve a waiver, weaken a hard rule, or publish through a failed
  parse/netlist/remap/hash check.
- Express semantic anchors and placement intent, never caller-authored final symbol, label, wire,
  or PCB coordinates.
- Use standard `power:<rail>` symbols for real rails, never same-name labels; `PWR_FLAG`,
  project-rail and `power_tree.v1` rules live only in
  [stage-4-topology.md](references/stage-4-topology.md).
- Never copy an artifact from another project, an unpublished `gen-*` staging, or an earlier run.
  Take shapes from [examples/](references/examples/README.md) and
  `bundle.py schema --artifact <kind>`, or run the artifact's producer.
- Before completing any phase, run `bundle.py validate-artifact --staging <staging>` on the
  artifacts that phase wrote or changed and fix every error it reports.
- Never use `konnect`, `mcp__konnect__*`, or an MCP `sch2pcb` tool.

## Workflow contract

The authoritative phases are:

`requirements -> source_mpn_evidence -> library_contract -> topology_write ->
connectivity_contract -> power_flags -> semantic_analysis -> presentation ->
erc_static_roundtrip -> immutable_publish`

Read [workflow-contract.md](references/workflow-contract.md) before starting a new generation or
when a phase token changes. It contains the exact phase/token, project initialization, artifact,
and recovery rules. Never start a second workflow over an active one. Use the documented recovery
route to reopen topology. `immutable_publish` is terminal and only `bundle.py finalize-and-publish`
may complete it.

## Normal run: seven stages

Stage numbers below are the reference file numbers; every reference uses them. Each stage ends in
one phase completion. Model-visible calls are not capped at seven: there is no single topology
transaction API, so Stage 4 alone is a fixed sequence of roughly 8–15 project-owned writes (listed
in the stage reference and the quick reference). Keep each write batched; do not replace a failed
batch with per-pin, per-net, or per-component loops, and permit at most two aggregate repair
results per stage.

| Stage | Workflow phase(s) | Reference | Exit evidence |
| --- | --- | --- | --- |
| 1 Bootstrap | `requirements` | [stage-1-bootstrap.md](references/stage-1-bootstrap.md) | Preflight passed, staging initialized, workflow bound, draft report. |
| 2 Sources | `source_mpn_evidence` | [stage-2-sources-components.md](references/stage-2-sources-components.md), [component-preferences.md](references/component-preferences.md) | Exact core MPNs, persisted sources, datasheet extractions, parameters. |
| 3 Library | `library_contract` | [stage-3-library-evidence.md](references/stage-3-library-evidence.md) | Footprint receipts and assignments, placement evidence. |
| 4 Topology | `topology_write`, `connectivity_contract`, `power_flags` | [stage-4-topology.md](references/stage-4-topology.md), [functional-blocks.md](references/functional-blocks.md) | One snapshot passes connectivity and power-flag gates. |
| 5 Semantic | `semantic_analysis` | [stage-5-semantic.md](references/stage-5-semantic.md) | Provisional hash-bound semantic handoff. |
| 6 Presentation | `presentation` | [stage-6-presentation.md](references/stage-6-presentation.md), [presentation.md](references/presentation.md) | Topology unchanged; lint and semantic coverage pass. |
| 7 Finalize | `erc_static_roundtrip`, `immutable_publish` | [stage-7-finalize.md](references/stage-7-finalize.md), [handoff.md](references/handoff.md) | Evidence closure, final verifier, immutable publish, `$sch-review` decision. |

Every part choice in Stages 1, 2 and 4 consults the user's component preference tables first; see
[component-preferences.md](references/component-preferences.md).

Use the phase producers rather than hand-authoring phase receipts: `build_requirements_receipt`
(requirements), `validate_source_evidence_closure` (source_mpn_evidence),
`build_footprint_assignment` (library contract) and `build_topology_write_receipt` (topology). Reuse the preflight library-index receipt; refresh a
symbol/footprint index only after its exact index hash changes. Use one final
`read_schematic_summary` and `read_schematic_slices` batch for affected objects, not one call per
object. Stage 3 footprint acquisition must record its route; use
`resolve_footprint_candidates` with table-derived candidate IDs when a default footprint is absent.

## Context and completion

At a stage boundary, re-derive state from disk rather than carrying prose. Retain only: user
request and mode; project/schematic/staging/workflow IDs; current token plus deployment/schema
hashes; artifact refs; confirmation IDs; and consumed stage/repair counts. Then inspect state and
resume through the server's recovery route. Do not reset inside a stage.

`candidate_ready` requires current hash/reference closure, source/evidence closure, final verifier
evidence, a fresh `schematic_ready` handoff, required-pin/library/footprint closure, native-format
round trip, presentation, static integrity, ERC, and no GUI conflict. ERC alone is never enough.
After immutable publish, `$sch-review` independently checks the current snapshot, netlist,
ERC/static findings, and presentation. Stop at that decision; PCB editing remains user-directed.
Publish with `--export-reports` and export the review summary afterwards, then tell the user the
absolute project path, the Git branch (and worktree, when it is not their main checkout) and the
`reports/<generation-id>/` files; see
[stage-7-finalize.md](references/stage-7-finalize.md#final-message-to-the-user).

Between the export and that final message, extract the run into the dataset store, blocked runs
included: [dataset-extraction.md](references/dataset-extraction.md). It is not a workflow phase
(`immutable_publish` stays terminal); a worker drafts the cases read-only, and the orchestrator
validates and stores them.
