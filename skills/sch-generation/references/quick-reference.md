# Quick reference: a normal `new` run

One page for the usual path. It names the calls in order; the stage file holds the rules. Open a
stage file when you enter that stage, and any other reference only when a step names it or fails.
`B` is `bundle.py`, `V` is `B validate-artifact --staging <staging>` (read-only, exit 2 on errors).

## Always

- MCP via project-owned `kicad-auto-mcp` only; read each tool's live schema before first use;
  never read `.py` source to discover an API.
- Mutations: dry-run once, apply once by `plan_id`; two same-class failures → one aggregate
  diagnostic, stop. No caller coordinates; anchor to pin `mcp_ref`s.
- Never copy artifacts from another project or an unpublished `gen-*`; shapes come from
  [examples/](examples/README.md) and `B schema --artifact <kind>`, or from the producer.
- Run `V` before every phase completion and fix every error.

## Stages

| # | Phase(s) | Calls, in order | Writes | Gate |
| --- | --- | --- | --- | --- |
| 1 | `requirements` | `server_info` → `inspect_schematic_editor_state` → `initialize_kicad_project` (if missing) → `schematic_generation_preflight` → `record_component_preferences` → `B init` → `begin_schematic_generation_workflow` → `V` → `build_requirements_receipt` (submit its `output_artifacts`) | `project_spec.json`, `topology_draft.json` | workflow bound |
| 2 | `source_mpn_evidence` | `resolve_component_preferences` (all needs, once) → `source_store.py add\|batch` per MPN → **`$datasheets` (`datasheet_extract.py publish`) for every core MPN whose `datasheet_extract.py locate` exits 2** → `board_spec.py` → `V` → `validate_source_evidence_closure` (phase token; submit its `output_artifacts`) | `source_refs`, `parameter_results`, `project_spec.core_parts/board_spec` | exact MPNs + extractions |
| 3 | `library_contract` | `resolve_effective_library_tables` (summary) → `resolve_footprints_batch` (10–20 intents/chunk) → `build_footprint_assignment` (sole producer; rows keyed `object.<Reference>`; submit its `output_artifacts` as `library_contract_receipt`) → `placement_evidence.py collect` (no core part `degraded` for a missing extraction) → `V` | `footprint_assignment`, `placement_analysis_evidence` | receipts fresh |
| 4 | `topology_write` | see below | `topology_spec`, connectivity contract | — |
| 4 | `connectivity_contract` | `prepare_connectivity_contract` (once; keep its `receipt_id`) → `commit_connectivity_gate` | receipt | `gate_passed` |
| 4 | `power_flags` | `precheck_power_flags` → `close_power_flags` (same `receipt_id`) | receipt | semantic authority |
| 5 | `semantic_analysis` | `$sch-semantic-analysis --mode generated` → `bind-input` ×6 → `compile-generated` → gap workers → `B attach-semantic --explain` → `B attach-semantic` → `V` | handoff ref | `schematic_ready` |
| 6 | `presentation` | `compile_semantic_presentation_transaction` → dry-run/apply → `run_schematic_presentation_lint` → render → `V` → `validate_semantic_presentation_coverage` → complete | groups/frames | topology unchanged; the provisional handoff stays fresh by its projection, no rebind |
| 7 | `erc_static_roundtrip`, `immutable_publish` | `audit_generation_evidence_closure` → `finalize_schematic_verification` → `B report` → `V` → `B finalize-and-publish` → `$sch-review` | published bundle | `sch2pcb_allowed` |

## Stage 4 `topology_write` (≈8–15 writes, one stage result)

1. `batch_add_schematic_symbols` (all physical symbols; second batch only for split-out modules)
2. `reflow_schematic_blocks` (≤1 pass, only if crowded; before any label)
3. `batch_add_standard_power_symbols` (every rail and GND)
4. `batch_add_schematic_net_labels` (block-boundary signals)
5. `place_block_attached_parts` per block (declared decoupling/pull-up/pull-down/shunt/series
   parts and chains, planned together and wired to each owner pin; `advisories` keep their labels)
6. `add_no_connects_to_unused_pins`
7. `add_schematic_symbol` `power:PWR_FLAG` ×N (only `external_supply` /
   `passive_conversion_output` rails; anchor to the source pin)
8. write the contract (from
   [examples/connectivity_contract.json](examples/connectivity_contract.json), with
   `power_tree`) → `V --artifact connectivity_contract --path <c>`
   → `build_topology_write_receipt` (writes `topology_spec.json`) → complete

A delete that retracts an earlier write is a repair (budget: two).

## Recovery

- Footprint receipts expire 24 h after creation (`KICAD_AUTO_FOOTPRINT_RECEIPT_TTL_SECONDS`);
  `receipt_status: expired` means resolve again.
- Library contract wrong or expired before a `topology_write` receipt exists: reopen
  `library_contract` ([resume-revise.md](resume-revise.md)). After it, with topology unchanged:
  `refresh_library_contract_artifacts`, then redo Stage 5 from `compile-generated`.
- Interrupted: `inspect_and_classify_generation_state` → `resume_generation_workflow`.

## Library lookups

- `resolve_effective_library_tables`: keep `response_profile=summary`. For detail, filter
  (`table_kinds`, `scope=project|global`, `names`, `name_prefix`) before asking for `full`; an
  unfiltered `full` is ~150k characters.
- `search_symbols`: natural words are fine (`"power switch SOT-23-5"`); the default
  `match_mode=auto` falls back to partial matches and reports `unmatched_terms`. Narrow with
  `package="SOT-23-5"` or `pin_names=["EN","FLG"]`. Do not grep KiCad library files.

## Read only when

| Situation | Reference |
| --- | --- |
| resume / revise / additive change | [continuation-revision.md](continuation-revision.md), [resume-revise.md](resume-revise.md) |
| new repo or monorepo child | [git-checkpoints.md](git-checkpoints.md), [multi-subproject-git.md](multi-subproject-git.md) |
| parallel workers | [concurrency.md](concurrency.md), [worker-result-packet.md](worker-result-packet.md) |
| a decision needs the user | [confirmation.md](confirmation.md) |
| source acquisition or footprint edge case | [sources-footprints.md](sources-footprints.md) |
| choosing a part | [component-preferences.md](component-preferences.md) |
| bundle states / CLI details | [handoff.md](handoff.md), `B contract` |
