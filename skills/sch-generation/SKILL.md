---
name: sch-generation
description: Generate, resume, or revise reviewable KiCad schematics with traceable evidence, topology-preserving presentation work, immutable handoffs, round-trip verification, and a mandatory sch-review gate.
---

# SCH Generation

Generate or revise one single-sheet `.kicad_sch`. KiCad connectivity is authoritative; semantic
analysis owns recovered design intent and PCB guidance.

## Authorship and attribution

Unless the user asks, never name Claude, Anthropic or any AI assistant in anything this skill writes or helps
publish: commit trailers, PR text, tags, contributors/credits, title blocks, fields, silkscreen, READMEs, release
notes or reports. Commits use the user's own git identity only; this overrides any harness attribution default.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## Start: choose the smallest valid route

Use only the project-owned `kicad-auto-mcp` for schematic operations. Call `server_info` once,
cache its build hash, and use its `runtime_capabilities.deployed_tools` and `capability_tools`
mapping as the callable inventory.

If the client loses the MCP connection mid-run, continue through the public CLI, never an ad-hoc
script that imports the package:
`uv run --frozen --directory <kicad-auto>/kicad-auto-mcp kicad-auto-mcp call <tool> --json <file|-> --expect-build <cached build hash> --session <run id>`
(`call --help`; `kicad-auto-mcp list` and `describe <tool>` give the tool names and one tool's
live schema). Pass the same `--session` on every call of one run instead of writing envelopes to
temporary directories. Exit 3 / `build_mismatch`: stop and report it, or rerun with
`--allow-dirty` only when the user accepts the newer build, and record `build.git_sha` /
`build.differing_paths` from the envelope wherever the run cites a build.

Script paths are relative to this skill's directory; sibling skills sit next to it
(`../datasheets/...`). Run documented scripts as `python3 scripts/<name>.py ...`; they re-run
themselves under the kicad-auto-mcp environment, which needs `uv` on `PATH` (an installation
outside a checkout uses `kicad-auto-mcp python`).

Choose exactly one mode:

- `new`: no prior generation.
- `resume`: the explicit user-selected active workflow and staging bundle, never the newest
  directory.
- `revise`: a new generation from a published base with connectivity unchanged (placement,
  labels, power symbols, fields, wiring, notes, block presentation).
- `regenerate`: topology/core changes, only when the user explicitly asks for them.

Do not silently flatten hierarchy, buses, unsupported multi-unit parts, or hidden-power-pin
ambiguity. Stop with a concrete limitation instead.

## Non-negotiable boundaries

- One orchestrator is the only writer. Workers are read-only and return hash-bound packets.
- Read a tool's live description and input schema before its first use; cache it only while its
  schema hash, deployment/build hash, and phase token are unchanged. Never reconstruct nested payloads from memory or probe malformed calls for schema.
- Every schematic write a phase grants (each tool with `dry_run`) returns a `plan_id` from a
  successful dry run, and `compile_semantic_presentation_transaction` returns one for its compiled
  transaction. Validate one complete batch, then apply it once with only `plan_id`, `phase_token`
  and `dry_run=false`; do not resend the payload. A plan is bound to the snapshot it was
  validated on and applies once: on `plan_stale` re-read and dry-run again. Verify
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
  A driver script that only calls public tools and CLIs is not an artifact and may be reused,
  but every value it writes (spec fields, evidence refs, coordinates) is re-derived from this
  run's sources: rec10's reused scripts carried an earlier run's `prompt#...` evidence refs.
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

- One project root holds the target `.kicad_pro`; its `.kicad-auto/`, staging, reports and
  workflow state are project-scoped. Do not create placeholders or touch sibling subprojects.
- Never start a second workflow over an active one.
- Before authoring or completing a phase, fetch `get_generation_phase_contract` in compact form;
  read the full contract only when its content hash changes. It names the allowed tool IDs,
  required artifact schemas, transition rules and each phase's `producer_api`. The token rotates
  on every completion; re-read affected schemas after rotation. A withdrawn tool is a gate, not
  an error to probe around.
- Each phase receipt has one producer; submit its `output_artifacts` to
  `complete_schematic_generation_phase`. Otherwise pass only `kind` and `path` so the server
  records the SHA-256; supply a hash only as an explicit stale/tamper guard. Never bind a working
  staging file such as `project_spec.json` or `source_refs.json` as a receipt.

  | Phase | Artifact kind | Producer |
  | --- | --- | --- |
  | `requirements` | `requirements_receipt` | `build_requirements_receipt` |
  | `source_mpn_evidence` | `source_mpn_evidence_receipt` | `validate_source_evidence_closure` with the phase token |
  | `library_contract` | `library_contract_receipt` | `build_footprint_assignment` |
  | `topology_write` | `topology_write_receipt`, `topology_spec` | `build_topology_write_receipt` |

- Every completion re-verifies the whole receipt chain, including the bytes of every artifact an
  earlier phase bound. Never edit a bound artifact after its phase completed; a rewrite fails the
  next completion with `workflow receipt chain is broken`: restore it, or reopen/refresh the
  phase that owns it.
- Once the executing code differs from the build recorded at begin, gated calls fail with
  `build_changed`: stop and report it, and continue only after the user accepts the newer build
  (`resume_generation_workflow` with `acknowledge_build`).
- On interruption call `inspect_and_classify_generation_state`. Resume `resumable` or
  `diagnosis_required` state through `resume_generation_workflow`; `corrupt` is a hard stop.
  Reopen topology only through its documented recovery route
  ([resume-revise.md](references/resume-revise.md#recovery-decisions)) and use the fresh token.
- `immutable_publish` is terminal. After publication, edit fields on existing symbols with
  `edit_schematic_symbol_properties`, `set_schematic_symbol_attributes` or
  `assign_validated_footprint` without a phase token. Preserve Reference and lib_id. These edits
  leave the published receipts immutable. Call `validate_existing_semantic_handoff`, then
  `rebind_semantic_handoff` for `rebind_needed`. Pass the current handoff and review to
  `plan_pcb_update_from_schematic`, which reruns the required deterministic checks.

## Normal run: seven stages

`B` is `python3 scripts/bundle.py`, `V` is `B validate-artifact --staging <staging>`, `R` is
`python3 ../datasheets/scripts/design_rules.py`. Each stage
ends in one phase completion. Model-visible calls are not capped at seven: Stage 4 alone is a
fixed sequence of roughly 8–15 writes. Keep each write batched; do not replace a failed batch
with per-pin, per-net, or per-component loops, and permit at most two aggregate repair results
per stage. Open a stage reference when you enter that stage.

| Stage / phase(s) | Calls, in order | Gate | Reference |
| --- | --- | --- | --- |
| 1 `requirements` | `server_info` → `inspect_schematic_editor_state` → `initialize_kicad_project` (if missing) → `schematic_generation_preflight` → `record_component_preferences` → `B init` → `begin_schematic_generation_workflow` → `V` → `build_requirements_receipt` | workflow bound | [stage-1-bootstrap.md](references/stage-1-bootstrap.md) |
| 2 `source_mpn_evidence` | `resolve_component_preferences` (all needs, once) → `source_store.py add\|batch` per MPN → `$datasheets` for every core MPN whose `datasheet_extract.py locate` exits 2 → `R brief` → `board_spec.py` → `V` → `validate_source_evidence_closure` | exact MPNs + extractions | [stage-2-sources-components.md](references/stage-2-sources-components.md) |
| 3 `library_contract` | `resolve_effective_library_tables` (summary) → `resolve_footprints_batch` (10–20 intents/chunk) → `build_footprint_assignment` → `placement_evidence.py collect` → `V` | receipts fresh, no core part `degraded` for a missing extraction | [stage-3-library-evidence.md](references/stage-3-library-evidence.md) |
| 4 `topology_write`, `connectivity_contract`, `power_flags` | the write sequence → `R check` → contract + `V --artifact connectivity_contract` → `build_topology_write_receipt`; `prepare_connectivity_contract` (once; keep `receipt_id`) → `commit_connectivity_gate`; `precheck_power_flags` → `close_power_flags` | one snapshot passes connectivity and power-flag gates | [stage-4-topology.md](references/stage-4-topology.md), [functional-blocks.md](references/functional-blocks.md) |
| 5 `semantic_analysis` | `$sch-semantic-analysis --mode generated` → `bind-input` ×6 → `compile-generated` → gap workers → `B attach-semantic --explain` → `V` → `validate_and_publish_semantic_handoff` | `schematic_ready` | [stage-5-semantic.md](references/stage-5-semantic.md) |
| 6 `presentation` | `compile_semantic_presentation_transaction` → `apply_presentation_transaction` (dry-run, apply) → `run_schematic_presentation_lint` → render → `V` → `validate_semantic_presentation_coverage` → complete | topology unchanged; lint and coverage pass | [stage-6-presentation.md](references/stage-6-presentation.md) |
| 7 `erc_static_roundtrip`, `immutable_publish` | `audit_generation_evidence_closure` → `finalize_schematic_verification` → `B report` → `V` → `B finalize-and-publish --export-reports` → `$sch-review` → `B export-reports` | `sch2pcb_allowed` | [stage-7-finalize.md](references/stage-7-finalize.md), [handoff.md](references/handoff.md) |

Every part choice in Stages 1, 2 and 4 consults the user's component preference tables first
([component-preferences.md](references/component-preferences.md)). Reuse the preflight
library-index receipt; refresh a symbol/footprint index only after its exact index hash changes.
Use one final `read_schematic_summary` and `read_schematic_slices` batch for affected objects, not
one call per object.

## References by situation

| Situation | Reference |
| --- | --- |
| `resume`, `revise`, an additive post-publish change, or a recovery route | [resume-revise.md](references/resume-revise.md) |
| new project, Git checkpoint or rollback | [git-checkpoints.md](references/git-checkpoints.md) |
| monorepo child project | [multi-subproject-git.md](references/multi-subproject-git.md) |
| parallel read-only work | [concurrency.md](references/concurrency.md), then [worker-result-packet.md](references/worker-result-packet.md) when dispatching |
| persisting or consuming a decision that needs the user | [confirmation.md](references/confirmation.md) |
| source acquisition, footprint precedence, global-library edge cases | [sources-footprints.md](references/sources-footprints.md) |
| bundle layout, states, object identity, `bundle.py` commands | [handoff.md](references/handoff.md), `B contract` |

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

Between the export and that final message, extract the run, blocked runs included, with the
[dataset-extraction](../dataset-extraction/SKILL.md) skill. It is not a workflow phase
(`immutable_publish` stays terminal).
