# Sch Review Report Schema

`sch_review.json` is compiled through `python3 scripts/sch_review.py` (including its `bundle` subcommand);
agents and providers write only the
staging `review_inputs.json`. The compiler owns input hashes, ERC normalization, coverage,
`gate_result.status`, and `sch2pcb_allowed`.

All delegated preflight scopes use the same `preflight_result.v1` artifact. The immutable bundle
reports its path/hash under `preflight_results`; it does not keep one conversational-only result
shape per provider. The result has one deduplicated source/object registry, and scopes/findings
refer to registry IDs:

```json
{
  "schema_version": "preflight_result.v1",
  "result_id": "preflight.semantic.usb",
  "packet_sha256": "sha256:...",
  "snapshot_sha256": "sha256:...",
  "scope_kind": "semantic_review",
  "worker_status": "complete",
  "assessment": "pass",
  "source_registry": {"src.usb": {"sha256": null, "local_path": null, "kind": "datasheet", "components": ["J1"], "source_ref": "profile:usb.v1"}},
  "object_registry": {"obj.j1": {"mcp_ref": "mcp:J1", "reference": "J1", "kind": "symbol"}},
  "scopes": [{"scope_id": "interface_protocol_roles", "status": "pass", "source_ids": ["src.usb"], "object_ids": ["obj.j1"], "evidence_ids": []}],
  "findings": [],
  "evidence": [],
  "failures": []
}
```

The runner accepts only `preflight_result.v1` with object-keyed `source_registry` and
`object_registry`. A repeated source or MCP reference is not valid inside a scope/finding.

A missing or timed-out worker is represented by the same contract with `worker_status="failed"`,
`assessment="unknown"`, unknown planned scopes, and a bounded `failures` entry. The runner's
`fail-preflight` stage creates this packet-bound artifact; ingesting it records a blocking review
item instead of leaving the failure only in the orchestrator conversation.

A user's explicit decision to skip the semantic design-intent review is not a worker result. The
`decline-preflight` stage (only `--scope-kind semantic_review`) writes
`preflight_declines/<decline_id>.json`:

```json
{
  "schema_version": "preflight_decline.v1",
  "decline_id": "preflight.semantic_review.user-declined-1a2b3c4d5e6f",
  "scope_kind": "semantic_review", "check_id": "semantic.design_intent",
  "packet_sha256": "sha256:...", "snapshot_sha256": "sha256:...",
  "authority": {"kind": "explicit_user_instruction"},
  "user_statement": "<the user's words, verbatim>", "declined_at": "...",
  "unreviewed_scope_ids": ["requirements_traceability", "..."]
}
```

The compiler validates it against the planned packet and current snapshot, records the check as
`declined`, adds the blocking `sch.preflight.user_declined.<decline_id>` item, the gate reason
`required checks declined by user: semantic.design_intent`, a `preflight_declines` report entry and
a `preflight_scope_declined_by_user` residual risk. The gate stays `fail`; only a separate
`sch_review_gate_override.v3` admits the review to PCB generation.

It enforces that boundary rather than trusting it:

- The required-check list comes from `check_registry.json` (`sch_review_check_registry.v1`), never
  from `review_inputs.json`. Declaring a required check the registry does not own is a validation
  error, and `gate_result.registry_hash` records the registry the gate ran against.
- A `provider_mode: "qualified"` result covers its check only when its `coverage_claims` contain
  the check id, every `evidence_refs` entry resolves inside staging, and `artifact_hash` matches
  that file's current hash. A hand-written result stays uncovered and the gate fails.
- The project file is bound at `init` and hashed. Changing it after initialization is `stale`;
  reviewing without it is a non-waivable `blocks_sch2pcb` finding, because `erc_severities` and
  `erc_exclusions` live there and an unread project cannot show that nothing was suppressed.

Use this reference when producing structured output.

## Top-Level Report

```json
{
  "schema_version": "sch_review.v1",
  "project": {
    "project_path": "",
    "schematic_path": "",
    "sheet_scope": "single_sheet",
    "reviewed_at": "ISO-8601"
  },
  "tooling": {
    "mcp_runtime_checked": true,
    "available_tools": [],
    "missing_tools": [],
    "fallbacks_used": []
  },
  "gate_result": {
    "status": "pass | fail | needs_user | unsupported | stale",
    "sch2pcb_allowed": false,
    "reasons": [],
    "input_hashes": {},
    "registry_hash": "",
    "rule_config_hash": "",
    "provider_versions": {},
    "required_check_coverage": 0.0
  },
  "erc": {
    "clean": false,
    "summary": {"total": 0, "by_severity": {}},
    "raw_report_ref": null
  },
  "diagnostic_channels": {
    "cli_erc_clean": false,
    "library_resolution_clean": false,
    "gui_editor_diagnostics_clean": null,
    "gui_snapshot_matches_disk": null
  },
  "editor_state": {},
  "review_items": [],
  "required_checks": [],
  "check_results": [],
  "provider_results": [],
  "suggested_fixes": [],
  "open_confirmations": [],
  "unsupported_features": [],
  "residual_risks": []
}
```

## Review Item

```json
{
  "review_id": "sch.erc.unconnected_pin.U3.12",
  "source": "kicad_builtin | custom_rule | heuristic | ai_semantic | user_rule | org_rule | datasheet_profile",
  "level": "must | should | prefer | avoid",
  "severity": 1.0,
  "score_delta": 0,
  "object_scope": "schematic | functional_block | component | pin | net | label | wire | field",
  "objects": [],
  "category": "erc | connectivity | protocol_role | datasheet | footprint | parameter | readability | unsupported",
  "message": "",
  "reason": "",
  "evidence": {
    "locations": [],
    "mcp_refs": [],
    "raw_refs": [],
    "render_refs": [],
    "source_refs": [],
    "confidence": 1.0
  },
  "blocking_level": "blocks_sch2pcb | blocks_generation | blocks_release | non_blocking",
  "waiver_allowed": false,
  "suggested_fix_kind": "none | add_no_connect | connect_to_net | add_label | edit_field | set_footprint | add_power_flag | manual_review",
  "suggested_action": ""
}
```

MVP rule: every ERC violation is `level=must` and
`blocking_level=blocks_sch2pcb`. `waiver_allowed` comes from a fixed rule policy. The skill
cannot approve a waiver; it may consume an already approved, still-effective object/rule waiver.
The original violation remains in the report with `covered_by_waiver_id`.

The runner persists `erc.mapped.json` separately from the raw KiCad report. The compiler normalizes
the mapped form and reads `.kicad-auto/confirmations/waivers.json` when present. An approved waiver
must exactly match rule, violation fingerprint, objects, the schematic's electrical fingerprint
(`fingerprints.electrical` of its projection, so presentation edits keep the waiver), policy
hash, a non-empty scoped reason, evidence, approval source, and expiry. Schematic/global or
wildcard object scopes are forbidden. `cli_erc_clean` remains false for waived
violations; the waiver-aware required check is `erc.gate_resolved`.

## Required Check Result

```json
{
  "check_id": "usb_c.cc_pull_down",
  "status": "pass | fail | unknown | error | conflict | not_applicable | not_run | stale",
  "scope": [],
  "provider": "kicad_auto_mcp.run_erc",
  "provider_mode": "shadow | qualified",
  "provider_version": "",
  "rule_version": "",
  "evidence_level": "A | B | C | D",
  "artifact_hash": "",
  "config_hash": "",
  "coverage_claims": [],
  "findings": [],
  "evidence_refs": [],
  "assumptions": []
}
```

Only a qualified provider/check binding at or above the required evidence level satisfies a
required check. A `fail` is covered but blocking. `not_applicable` requires a registry-derived,
reviewable reason. Shadow results never satisfy required coverage.

## Isolated Semantic-Agent Contract

`python3 scripts/sch_review.py --stage collect` freezes the immutable core evidence, writes
`preflight_plan.json`, and writes `semantic_agent_packet.json` only after every deterministic core
check, including ERC, is clean.
`--stage ingest-and-finalize` consumes that state without rerunning providers, so a returned semantic result
cannot be made stale merely by rebuilding its packet. It
contains only the snapshot binding, semantic-handoff reference, a compact inventory, the
already-verified generation facts, per-partition slices, and references to evidence slices. The
orchestrator starts a separate sub-agent with that packet, not the main review conversation or a
complete raw graph. The packet has one ID-keyed `source_registry` (each source's hash appears only
there) and an `evidence_registry` holding only the frozen core artifact; the runner announces
`snapshot freshness already passed`, so the worker does not repeat snapshot freshness work.

- `verified_generation_facts` (`sch_review_verified_facts.v1`) indexes facts the generation run
  already recorded: parameter results, semantic-manifest blocks, constraints, confidence
  annotations, datasheet-backed footprint assignments, project-spec rows, connectivity-contract
  blocks/power tree, and project datasheet extractions under `.kicad-auto/datasheets/extracted`.
  `artifacts` maps `art.<kind>` (or `art.extraction.<MPN>`) to `{path, sha256}` as re-hashed by the
  runner; `facts` groups `fact_id -> {kind, objects, nets, sources, basis?, open?}` by artifact
  key, where a citation is a bare `source_id` or `[source_id, [pages]]`. Statements and values
  are never copied. A fact with `open` is an open item: `stale_artifact` (artifact hash differs
  from the handoff), `stale_source` (source cache invalid/stale or extraction PDF hash differs),
  `no_source`, `trace_requirement`, `open_question`, `low_confidence`, or `status:<value>`.
- `partition_scopes` gives each required partition its `verified_facts`, `open_items`, and bounded
  `objects`/`nets` (48/32, with `truncated` counts); confirmation dependencies stay in the
  top-level `confirmation_partition_dependencies`.
- `artifact_inventory` lists the remaining handoff artifacts as `{key, path, sha256, items?,
  status?}`; artifacts identified in the facts index are not repeated.
- `execution_contract.evidence_reuse` states the policy `verify_deltas_and_open_items_only`:
  never reopen the PDFs behind a verified fact, cite it as evidence
  `{evidence_id: "ev.fact.<fact_id>", ref: <artifact path>, locator: "fact:<fact_id>"}` with its
  `source_ids` on the partition scope, do not emit pass findings that only restate it, and spend
  tool calls on open items, confirmation dependencies and judgments no fact covers.
- `execution_contract.budget` is an advisory `{max_tool_calls, max_total_tokens, source,
  on_exhaustion}`. By default it scales with the open-item count (16 calls + 1 per open item,
  at most 48; 60k tokens + 2k per open item, at most 160k); `collect` accepts
  `--semantic-max-tool-calls` / `--semantic-max-tokens` (0 disables that limit). On exhaustion
  the worker returns unexamined partitions as `unknown` with failure code `budget_exhausted`.

The sub-agent returns this external file and the runner copies its normalized form into the immutable
bundle as `preflight_result.v1`:

```json
{
  "schema_version": "preflight_result.v1",
  "result_id": "preflight.semantic.usb",
  "packet_sha256": "sha256 of semantic_agent_packet.json",
  "snapshot_sha256": "schematic sha256",
  "scope_kind": "semantic_review",
  "worker_status": "complete",
  "assessment": "pass | fail | needs_user | unknown",
  "source_registry": {"src.usb": {"sha256": null, "local_path": null, "kind": "datasheet", "components": ["J1"], "source_ref": "..."}},
  "object_registry": {"obj.j1": {"mcp_ref": "mcp:J1"}},
  "scopes": [{"scope_id": "requirements_traceability", "status": "pass", "source_ids": ["src.usb"], "object_ids": [], "evidence_ids": [], "input_dependencies": {"confirmation_ids": ["conf.sch.0001"], "input_hashes": {"conf.sch.0001": "sha256:..."}}}],
  "findings": [{
    "finding_id": "usb.cc_role.1",
    "rule_id": "usb.cc_role | i2c.pullups | mcu.boot_default | power.decoupling | requirements.coverage",
    "status": "pass | fail | unknown",
    "level": "must | should | prefer",
    "category": "protocol_role | datasheet | parameter",
    "message": "bounded finding summary",
    "source_ids": ["src.usb"], "object_ids": [], "evidence_ids": []
  }],
  "evidence": [],
  "failures": []
}
```

The emitted input packet also contains an `execution_contract`: use `fork_turns="none"`, keep the
result within `max_result_bytes`, use high reasoning only for the semantic scope and low reasoning
for on-demand preflight, and do not return the result body conversationally. The sub-agent
writes the result in isolated scratch and returns only path/hash/count metadata. The orchestrator runs:

```bash
python3 scripts/sch_review.py --staging <path> --stage ingest-and-finalize \
  --preflight-result <path> \
  [--wall-time-ms <n>] [--tool-call-count <n>] \
  [--input-tokens <n>] [--output-tokens <n>] [--cached-tokens <n>] [--total-tokens <n>]
```

The command writes `sch_semantic_agent_run.v1` with fork
mode, wall time, artifact bytes, tool-call count, and runtime-supplied token counters beside the
result in the worker's isolated scratch directory; it does not mutate shared review staging.
Unavailable token counters remain `null`, never estimated. `metrics.total_tokens` is
`--total-tokens` when the runtime reports only a total, else input plus output tokens. The run
record's `budget` repeats the packet limits and marks `tool_calls` / `total_tokens` as `within`,
`exceeded`, `unreported`, or `no_budget`. The orchestrator reads the detailed
result only inside `ingest-and-finalize`, or a cited bounded evidence slice when resolving a conflict.

The result is accepted only when packet and snapshot hashes match, it declares at least one
scope, and a semantic result's `scopes` exactly covers every packet-declared required partition.
Every passing scope and failed `must` finding needs non-empty `source_ids`. A passing overall
result requires every required partition to pass. AI familiarity
is not an authority for a chip-specific rule. The compiled gate, rather than the agent, makes the
final decision. The base required check is
`semantic.design_intent`; projects may add narrower registry-derived checks once their deterministic
profile/evaluator binding exists. The packet also declares mandatory semantic partitions:
requirements traceability, power/decoupling, reset-enable/boot, protocol roles, and
datasheet/profile-required support circuits.

For topology rules that can be closed in the schematic, a finding may declare
`schematic_closable=true` and `source_evidence_confidence="high"`. Together with a non-empty
`source_ids`, these fields allow the runner to promote the registered flow-through rule
IDs (`schematic.flow_through.same_net`, `esd.flow_through_side_separation`) to `level=must` and
`blocking_level=blocks_sch2pcb`. PCB-only distance/length guidance remains deferred.

## Suggested Fix

```json
{
  "fix_id": "fix.sch.add_no_connect.U3.12",
  "status": "suggested | dry_run | applied | rejected | blocked",
  "risk_level": "low | medium | high | critical",
  "source_review_ids": [],
  "target": null,
  "operation": "add_no_connect | apply_atomic_schematic_patch | add_schematic_net_label | edit_schematic_symbol_properties | autoplace_schematic_fields | manual",
  "parameters": {},
  "dry_run_supported": false,
  "requires_user_confirmation": false,
  "requires_recheck": ["schematic_graph", "netlist", "erc"],
  "blocked_reason": null
}
```

Low-risk suggested fixes can be listed without applying. Applying fixes needs explicit user request or project policy.

## Confirmation Item

```json
{
  "confirmation_id": "conf.sch.0001",
  "type": "low_confidence_recognition | footprint_replacement | core_part_replacement | constraint_conflict | erc_waiver | must_rule_downgrade | unsatisfied_requirement",
  "status": "open",
  "blocking_level": "blocks_generation | blocks_sch2pcb | blocks_release | non_blocking",
  "risk_level": "low | medium | high | critical",
  "source_module": "sch_review",
  "objects": [],
  "summary": "",
  "evidence": {},
  "options": [],
  "recommended_option_id": null,
  "default_if_unanswered": "defer",
  "decision": null
}
```

High-risk items default to `defer`, `reject_change`, or `block_release`; never default to approval.

## Gate Decision

`sch2pcb_allowed` is the field PCB generation reads:
`create_pcb_generation_workspace_from_manual_update` requires `status="pass"`,
`sch2pcb_allowed=true`, `required_check_coverage=1.0`, and a review that still holds for the
schematic being taken to PCB: either `gate_result.input_hashes.schematic` equals its hash, or the
two differ only in presentation. Publication writes `schematic_projection.json` beside the report
and records its hash as `gate_result.input_hashes.schematic_projection`; the PCB entry diffs it
against the current schematic. A circuit change (connectivity, net names or netclasses, or any
part field) needs a new review. A presentation-only change is admitted after the entry re-runs the
deterministic ERC, static and presentation checks, so a moved label does not require a re-review.
Only blocking static findings count there: `off_grid_graphic` (an off-grid frame or rectangle) is
a non-blocking presentation finding, while `off_grid_object` (pin, symbol origin, wire, label,
junction, NC) blocks. `gate_result.handoff_freshness_basis` records how the bound handoff still
matched the reviewed schematic: `exact`, or for a semantic handoff `electrical_projection` /
`mechanical_additions`.

Set `sch2pcb_allowed = true` only when:

1. All bound inputs, configuration and provider versions are fresh.
2. Required-check coverage is 100%; no required check is `unknown`, `error`, `conflict`,
   undeclared `not_run`, or backed by insufficient evidence.
3. ERC is clean, or every remaining permitted violation is covered by an effective approved waiver.
4. No review item has `blocking_level` of `blocks_sch2pcb` or `blocks_generation`.
   A release-only blocker does not by itself block creation of a PCB candidate.
5. No `blocks_sch2pcb`/`blocks_generation` confirmation is open.
6. Required datasheet/source/profile, parameter, connectivity and footprint-contract checks pass.
7. No relevant unsupported feature remains.
8. Generation schematic/topology/semantic hashes, library-index hash, footprint receipts and
   datasheet-evidence hashes are all fresh. Any mismatch selects `stale` before other outcomes.

Decision precedence is `stale`, then `unsupported`, then `needs_user`, then `fail`, then `pass`.
Use `needs_user` only when a permitted human decision can resolve the blocker; deterministic
violations and unavailable required evidence are `fail`.

If the user asks for a prose summary, still keep the gate decision explicit.
