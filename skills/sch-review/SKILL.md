---
name: sch-review
description: Review KiCad schematics for the kicad-auto project before sch2pcb or PCB generation, using project-owned kicad-auto-mcp and deterministic review checks. Use when an agent needs to inspect a .kicad_sch file, run ERC or external tools, build a schematic graph, normalize violations into review items, decide whether sch2pcb is allowed, generate suggested fixes or dry-run patch intent, audit datasheet/footprint/parameter readiness, or produce a schematic review JSON/gate report.
---

# Sch Review

## Purpose

Review a KiCad schematic with a tool-first, structured-first workflow. KiCad CLI ERC plus static
file-integrity checks are the MVP hard gate for `sch2pcb`, not broad correctness coverage: CLI ERC
catches the electrical/connectivity problems it reports; GUI editor-load diagnostics, protocol role
and design-intent mistakes need separate static, semantic, datasheet/profile and scoped AI checks.

Produce a clear `gate_result`, structured review items, evidence, and conservative suggested fixes.
Passing the gate is what permits the PCB update from this schematic, whether pcb-generation runs
it (`plan_pcb_update_from_schematic` / `apply_pcb_update_from_schematic`) or a human does it in KiCad.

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

## Project Ownership and Stable Tool Route

Use only the project-owned `kicad-auto-mcp` for core schematic review. `konnect` belongs to another
project: never call any `mcp__konnect__*` function and never list it as a kicad-auto provider,
initializer, fallback, or dependency. Review does not initialize projects or schematics; a missing
or invalid `.kicad_pro`/`.kicad_sch` is an input failure, not permission to create placeholders.

The stable review route is:

- Runtime/snapshot safety: `server_info`, `inspect_schematic_editor_state`.
- Normal immutable evidence collection: `collect_schematic_review_evidence` exactly once, then
  `read_schematic_summary` and batched `read_schematic_slices` for bounded follow-up evidence.
- Runner internals or explicit evidence gaps only: `read_schematic_graph`,
  `list_schematic_refs`, `get_schematic_pin_locations`, `generate_netlist`.
- Required checks: `validate_connectivity_contract`, `run_erc`, `run_schematic_static_checks`,
  `run_schematic_presentation_lint`, `roundtrip_schematic`.
- Library/contract checks: `resolve_effective_library_tables`, `refresh_symbol_index`,
  `refresh_footprint_index`, `get_symbol_info`, `get_footprint_info`, and
  `validate_symbol_footprint_contract`.
- Separately authorized bounded fixes only: `add_no_connect`, `apply_atomic_schematic_patch`,
  `add_schematic_net_label`, `edit_schematic_symbol_properties`, and
  `autoplace_schematic_fields`; follow every applied fix with `roundtrip_schematic` and affected
  slices. These are the whole write surface a review may reach; there is no stub-batch or
  topology-compiling fix tool. A wire or label a fix needs must be written explicitly; a fix that
  would need derived connectivity is a review item for generation to repair.

Use live discovery only to confirm these names and schemas after a backend/configuration change
(restart the MCP client first); never enumerate the full MCP surface in an ordinary review. A
missing required name is `unsupported_mcp_capability` or a restart/build gap, never a cue to search
another server or fall back to the removed legacy KiCAD-MCP-Server.

Always execute review lifecycle commands through the launcher `python3 scripts/sch_review.py`
(relative to this skill's directory). Use its `bundle` subcommand for bundle initialization and
inspection. Never run the review scripts it dispatches to by their own paths; the launcher re-runs
them under the kicad-auto-mcp runtime with any `python3`.

## Reference Files

Read only the part a step needs:

- `references/tool-semantics.md`: when calling or interpreting a review tool (evidence collection
  and slices, connectivity contract, validation envelope, static-check codes, object aliases,
  round-trip after writes).
- `references/report-schema.md`: when writing or reading `preflight_result.v1`, a decline,
  `review_inputs.json`, review items, waivers, suggested fixes, confirmations, the semantic packet
  or the gate decision.
- `references/design-rules.md`: when `schematic.design_rules` fails, asks a question, reports a
  stale answer, or lists an unclassified symbol.
- `references/schemas/preflight_plan.v1.schema.json`, `preflight_input_packet.v1.schema.json`,
  `preflight_result.v1.schema.json`: the runner-owned planned scope, hash-bound worker input and
  normalized worker output.

## Operating Rules

1. Do not approve ERC waivers in this skill. A review may consume a previously approved,
   object-scoped and rule-scoped waiver from the project confirmation/waiver store, but it
   must validate the waiver against the current object, rule, evidence, hashes and expiry.
   Never waive a rule whose policy is `forbidden`.
   Every permitted waiver requires a non-empty reason and exact non-schematic object scope.
   Wildcards, schematic/global scope, project ERC exclusions, and rule severity `ignore/off` are
   forbidden. Mapped ERC may enrich raw violations but must close one-to-one over the raw set.
2. Do not silently auto-fix design semantics. Output suggested fixes and dry-run intent unless the user explicitly asks to apply safe edits.
3. Do not treat AI experience as a datasheet/profile source. Chip-specific `must` rules need datasheet, reference design, organization rule, or user confirmation.
4. Preserve original evidence: ERC messages, object refs, locations, renders, raw snippets, source URLs/paths, and confidence.
5. If an object cannot be uniquely located, mark the item `ambiguous_target` and do not write a fix.

## Parallel Review Boundary

Freeze one immutable review snapshot before delegation. The runner owns the deterministic core
collection and writes `preflight_plan.v1`; it is the only authority that decides which delegated
scope is required. Start the semantic worker only when the plan requires the final semantic check
(the deterministic core is closed); start datasheet/MPN, symbol-footprint, or
presentation/provider-consistency workers only when the plan records a matching deterministic
suspicion. Each planned scope names its worker kind and reasoning effort; one semantic worker covers
every required partition. Join multiple dispatches with `wait_all_agents`.

Every delegated result is written as `preflight_result.v1` and bound to the snapshot and its input
packet, with one top-level deduplicated `source_registry` and `object_registry`; scopes and findings
cite `source_ids`/`object_ids`, never copies of the same source or MCP refs. Workers must not edit
the schematic, apply suggested fixes, mutate shared review staging, decide the final gate, or
publish, and must not repeat the snapshot freshness check the runner already passed. If a planned
worker cannot be started or misses its deadline, record a failed result in the bundle (step 5)
rather than leaving coverage only in conversation.

Agent packets expose only artifact identities (path, `sha256`, item counts) and compact indexes;
complete semantic manifests, library evidence, and provider responses remain artifact-backed.

Keep the one-time authoritative evidence collection, any separately authorized schematic fix,
post-fix snapshot freeze, conflict normalization, final gate compilation, bundle validation, and
publish under one serial owner. Join all worker results before computing coverage, reject stale
hashes, and retain conflicting findings as blocking/unknown evidence. An independent review
preflight supplements but never replaces the canonical ERC/static/round-trip and immutable review
gate. If sub-agents are unavailable, run these scopes serially without weakening coverage.

## Context Reset Between Runner Phases

Authoritative state is the review staging area on disk. Between runner phases you may drop the
history and re-derive from staging; never compress it into a prose summary first. A remembered ERC
count, coverage percentage, or gate verdict is not evidence.

Carry across a reset only these fields, verbatim:

- the user's request and the review objective;
- project root, `.kicad_pro`/`.kicad_sch` paths, staging path;
- the frozen schematic hash, project hash, and semantic-handoff hash;
- the last completed runner phase in
  `collect -> isolated-review -> ingest-and-finalize -> publish`;
- `path` + `sha256` for the core artifact, semantic packet, and any worker findings packet;
- open confirmation IDs and any waiver ID already validated.

Re-derive everything else from `review_inputs.json`, `check_registry.json`, and the staged provider
artifacts. Write preflight coverage that produced no findings, and any scope run serially, into
staging before any reset. Once a worker result is joined, keep its packet path and hash and drop the
receipt body.

## Workflow

1. Identify the project and schematic path.
   - If the user did not provide a path and local context cannot reveal one, ask for the `.kicad_sch` path.
   - Start from the root schematic. Use `read_schematic_graph` to list sheet instances and the `sheet` scope of `read_schematic_slice` for page geometry. Read cross-sheet and bus-member connections from the root KiCad netlist.
   - Resolve a fresh semantic-analysis handoff. For an imported schematic without generation
     history, invoke `$sch-semantic-analysis` first and use its artifact closure instead of
     inventing a synthetic generation history. A presentation-only edit (a moved frame, label or
     field) keeps the handoff fresh: `validate_existing_semantic_handoff` reports
     `freshness_basis: "field_projection"`, and the bundle and runner admit it the same way
     (`gate_result.handoff_freshness_basis`). No bind-final or rebind is needed; collect again only
     because the review evidence binds the current bytes.
   - When an earlier reviewed version exists (a prior file or a git commit), use
     `diff_schematic_files` only to pick what to inspect first; every required check still runs
     against the current schematic.

2. Build `schematic_graph`.
   - If a generation `verification_receipt` and `evidence_closure_receipt` are available, pass
     their paths as optional receipt hints to `collect_schematic_review_evidence`. The server
     hash-checks them against the review snapshot and exposes them as provenance only; a stale or
     failed hint blocks review.
   - Call `collect_schematic_review_evidence` once for the immutable snapshot. The runner persists
     the full graph/refs/pins evidence as artifacts and returns a compact summary plus artifact refs.
     For a generation handoff it also passes the handoff's hash-bound connectivity contract
     (`references/tool-semantics.md`).
   - Use summary-first and one `read_schematic_slices` batch by reference, net, object kind,
     block or violation. Do not re-inject the complete graph, refs, and pin lists unless a concrete
     evidence gap or parser-debug task requires it.
   - Use the structured topology returned by `generate_netlist`; request raw netlist only for a
     scoped fallback or evidence gap.
   - Keep the model-facing component reference or scoped alias for each object; do not copy
     UUID/fingerprint/path fields or full `mcp_ref` objects into the normal review context.

3. Run rule checks.
   - Run `run_erc` and preserve mapped structured violations plus original report data. Normalize
     from mapped ERC so object refs, ambiguity, locations and fix targets survive compilation.
     Label this result `cli_erc_clean`; `--severity-all` does not imply that GUI-only symbol-library
     or editor-load warnings were checked.
   - Audit `.kicad_pro` ERC severity and exclusion configuration. Any globally ignored/disabled
     rule or project exclusion blocks review until removed and, where policy permits, represented
     as an approved object/rule-scoped waiver. Never interpret a suppressed CLI report as clean.
   - Run `run_schematic_static_checks` (codes such as `mechanical_pad_on_signal_net`,
     `grounded_hold_down_*` and `label_on_collinear_wire_joint`: `references/tool-semantics.md`).
     Also require native schematic format, valid placed-symbol `lib_name` usage, and
     non-overlapping functional-block frames.
   - Independently resolve every placed symbol nickname and footprint link through effective
     project/global/nested tables with environment expansion and custom libraries. On-disk presence
     alone is insufficient. Any unresolved placed footprint is `blocks_sch2pcb`.
   - Independently audit exact MPN/package evidence, symbol pins, footprint pads, exposed/NC pads,
     numbering direction and datasheet evidence. A footprint replacement decision is `needs_user`;
     a deterministic contract failure is `fail`.
   - Require whole-sheet grid integrity for symbol origins/pin endpoints, wire endpoints, labels,
     junctions and NC markers. Any off-grid electrical connection object (`off_grid_object`)
     blocks the gate. An off-grid frame/rectangle is the non-blocking presentation finding
     `off_grid_graphic`; fix it, if wanted, with `apply_atomic_schematic_patch` op
     `set_graphic_geometry` and `snap_to_grid: true`.
   - Audit required pins versus real net membership and NC markers, complete passive/all-component
     NC closure, and wire/label/NC collisions at pin endpoints.
   - Run `run_schematic_presentation_lint` for deterministic presentation evidence. Its hard
     geometry findings block presentation readiness: symbol-body overlap, wire through an unrelated
     symbol, frame crossing content, overlapping functional blocks, label-only internal nets, and
     symbol/field obstruction that prevents pin review. Its score and minor text/diagonal/spacing
     findings remain advisory and never replace ERC, topology, or render evidence.
   - Run semantic connectivity / protocol role checks for recognized interfaces. Examples: UART `TX -> RX`, SPI role matching, I2C SDA/SCL plus pullups, USB D+/D- polarity, USB-C CC role resistors, reset/boot default states, LDO enable/feedback roles.
   - Independently audit every PWR_FLAG against the typed power-source contract, authoritative rail
     membership, and schematic pin electrical types. Only an external supply rail with no real
     `power_out` is valid; a flag on an LDO/converter output is a blocking, non-waivable finding.
   - Validate `power_tree.v1` separately from ERC: every confirmed rail needs source/sink direction,
     exact-MPN evidence, decoupling ownership and a net identity. Unknown direction, duplicate net
     identities for supposedly independent rails, or a forbidden bridge present in KiCad connectivity
     is blocking. ERC pass alone never proves a power tree.
   - Render whole-sheet or local evidence when needed for ambiguity, AI semantic review, or user-facing report.
   - A passed generation receipt never suppresses the review's own snapshot, netlist, ERC, static,
     and presentation checks; record the receipt and closure hashes separately in the report.
   - Record `cli_erc_clean`, `static_integrity_clean`, and, only with evidence from an editor that
     reloaded the same snapshot hash, `gui_editor_diagnostics_clean` separately. If Eeschema has the
     target open, report possible stale GUI state rather than treating its dialog as disk evidence.
     Report `library_resolution_clean` and `gui_snapshot_matches_disk` as separate channels; never
     merge CLI, static library resolution and GUI diagnostics into one clean boolean.
   - Do not run KiCad Happy in generation or review. It is a reference-only project for offline
     detector/report benchmarking; its output never enters a review bundle or gate.

   During normal generation loops, keep review lightweight and scoped to the changed block: save /
   re-read, affected-net and required-pin assertions, orphan-label/wire checks, and a local
   topology diff. These checks provide quick correction signals, but are never a final semantic
   verdict. Once all blocks are connected, freeze the candidate and complete the core review. Only
   a clean ERC plus all deterministic core checks permits the final AI semantic review below.

4. Normalize review items.
   - `ingest-and-finalize` normalizes ERC and static findings into review items (rules:
     `references/report-schema.md` "Review Item"). Merge duplicate findings by object/rule/evidence;
     never drop an original violation.

5. Run semantic checks only on scoped context.
   - This is the final review phase, not a loop-time check. The packet-emission portion of `collect` must refuse a
     snapshot with an unresolved ERC, netlist, static-integrity, library, footprint, grid,
     required-pin/NC, hard-presentation, or editor-state core check.
   <!-- semantic-worker-rules -->
   - Check functional blocks against user requirements, datasheet/profile evidence, parameter results, and visible schematic context.
   - Do not assume ERC clean means interface semantics are correct. TX/RX swaps, MOSI/MISO swaps, missing I2C pullups, USB D+/D- swaps, and boot strap mistakes are outside normal KiCad ERC coverage.
   - Prefer structured rules and profiles for protocol checks. Use AI to identify intent, compare evidence, and propose candidate checks; do not let AI be the only basis for a chip-specific `must` violation.
   <!-- /semantic-worker-rules -->
   - Avoid full-file raw text unless MCP schema is missing or local verification requires it.
   - Explicitly call `spawn_agent` with `fork_turns="none"` only for the planned semantic scope, rather than extending the main
     review conversation. First run `python3 scripts/sch_review.py --staging <path> --stage collect`; it
     writes `preflight_plan.json`, and writes `semantic_agent_packet.json` only when the semantic
     scope is required. Pass only that packet, its hash-bound scoped artifact references, and any
     subsequently requested bounded slice to the sub-agent; never its parent conversation or the
     complete graph/netlist.
   - The sub-agent must write `preflight_result.v1`, bound to the packet SHA-256 and schematic
     SHA-256, and return only its path plus compact hash/count metadata; it never pastes the result
     into chat or mutates shared staging. The orchestrator then runs
     `python3 scripts/sch_review.py --staging <path> --stage ingest-and-finalize --preflight-result <path> --tool-call-count <n> --total-tokens <n>`
     once (repeat the option for planned on-demand scopes). This records each isolated-run receipt,
     ingests the results, and compiles the final gate without rerunning providers. A result may
     report findings and evidence but cannot decide the final gate or turn missing source evidence
     into a chip-specific `must` rule. Missing output leaves the planned scope uncovered and fails
     closed; when no worker packet exists, use
     `--stage fail-preflight --scope-kind <kind> --reason <bounded-reason>` to create a
     packet-bound failed `preflight_result.v1`, then ingest that artifact so the failure is part of
     the immutable bundle rather than conversation-only state.
   <!-- semantic-worker-rules -->
   - The semantic worker verifies only deltas and open items. A fact in
     `verified_generation_facts` without an `open` reason was verified by generation against the
     cited pages and the runner re-checked its hashes: do not reopen its PDFs or re-derive it;
     cite it as `ev.fact.<fact_id>` evidence with its `source_ids`, and do not emit a pass finding
     that only restates it. Spend tool calls on each partition's `open_items`, its confirmation
     dependencies, and judgments no fact covers (protocol roles, strap defaults, requirement trace
     gaps); slice only the partition's `objects`/`nets`. Stay within
     `execution_contract.budget`; on exhaustion return unexamined partitions as `unknown` with
     `budget_exhausted`. Pass the harness's own counts for the worker (the task notification's
     tool uses and tokens), never the worker's self-report, as `--tool-call-count` and token
     counters (`--total-tokens` when only a total is known) to `ingest-and-finalize` so the run
     record audits usage against the budget. Supply `--counts-unavailable "<reason>"` alone when the harness lacks counts; rec10's worker reported 22 calls and ~100k tokens
     where the harness measured 27 and 178k.
   <!-- /semantic-worker-rules -->
   - **User explicitly skips the semantic review.** Only when the user says so in chat (for
     example "no need to review, just start" or "skip the review"), and only for `semantic_review`, do not
     spawn the worker and do not fabricate a `preflight_result.v1`. After `collect`, run:
     1. `python3 scripts/sch_review.py --staging <path> --stage decline-preflight --scope-kind semantic_review
        --reason "<the user's words, verbatim>"`. It writes `preflight_declines/*.json`, marks
        `semantic.design_intent` as `declined`, and finalizes; the gate stays `fail`
        (`references/report-schema.md` decline).
     2. `python3 scripts/sch_review.py --staging <path> --stage publish`.
     3. Hand off to `$pcb-generation`, which records the override with
        `confirm_sch_review_gate_override` (`reason` = the same verbatim words) and passes its path
        as `sch_review_gate_override_path`.
     The skip never touches ERC, static, grid, library, netlist or round-trip checks: any failure
     there keeps the review ineligible for the override. A semantic result that already reached a
     verdict (`pass`, `fail`, `needs_user`) or produced blocking `sch.semantic.*` findings cannot
     be declined. Ingesting a real semantic result later replaces the decline.
   <!-- semantic-worker-rules -->
   - Each `design_rules.open_items` entry is a `must` rule the program could not judge. Report one
     finding per entry whose `rule_id` is its `item_id` and whose `level` is `must`: `pass` only with
     `evidence_ids`, else `fail` or `unknown`. Do not re-check a rule listed under `passed`.
   - Complete and report these semantic partitions: requirements traceability; power and
     decoupling; reset/enable and boot straps; interface/protocol roles (for example UART TX/RX,
     SPI, I2C, USB); and datasheet/profile-required supporting circuits. Scope each partition by
     functional block or interface. Ambiguous roles or missing source evidence remain `unknown`
     or need confirmation, never a guessed pass. Judge a block's `kind` against the
     `semantic_manifest.v1` enum and its table in sch-semantic-analysis
     `references/artifact-contract.md` (for example `external_interface`, `storage_interface`,
     `can_transceiver`, `power_input`, `clock_source`, `level_translator`); a kind that contradicts
     the block's anchor and members is a semantic finding, not a reason to fall back to the nearest
     older kind. A top-level `decoupling`, `reset_boot` or `esd_protection` block is a finding.
     When the packet carries `confirmation_partition_dependencies`, each returned partition must
     echo the exact `confirmation_ids` and `input_hashes` it received; a missing or changed
     dependency declaration is rejected.
   <!-- /semantic-worker-rules -->

6. Generate conservative suggested fixes.
   - Suggest low-risk fixes such as no-connect markers, missing labels, field updates, PWR_FLAG notes, and field autoplace.
   - Represent fixes as dry-run intent or review notes unless explicitly asked to apply.
   - Any core part replacement, footprint change, high-risk parameter change, rule downgrade, or waiver must go to confirmation/blocking.

7. Produce the final report.
   - Run `python3 scripts/sch_review.py bundle init` with `--project-path` for the project's `.kicad_pro`. Init checks handoff freshness before creating staging;
     init writes `check_registry.json` and binds the project hash. A review that cannot read the
     project cannot show that no ERC rule was suppressed, so it fails closed.
     Run `python3 scripts/sch_review.py doctor`, then execute the compact flow through the launcher:
     `collect -> planned isolated-review -> ingest-and-finalize -> publish`. The runner owns
     deterministic provider calls, raw artifact capture, preflight plan/result schemas, hashes,
     normalization and `review_inputs.json`;
     do not hand-author provider envelopes or `sch_review.json`. Only `collect` may invoke
     providers; the remaining phases fail closed if its snapshot or artifact hash changes.
     `--stage publish` recompiles and atomically publishes the immutable review under
     `.kicad-auto/reviews/`.
   - Include `gate_result`, required-check coverage, ERC summary, review items, provider
     results and versions, input hashes, suggested fixes, unsupported features, open
     confirmations, and residual risks.
   - State whether the manual schematic-to-board handoff is allowed. Never call an MCP conversion
     tool; after a pass, wait for the user to update and save the PCB in KiCad.

## MVP Gate

Set `gate_result.status` using these rules:

- `pass`: all inputs are fresh, required-check coverage is 100%, every required check has
  sufficient evidence, ERC is clean or only has effective permitted waivers, and no blocking
  finding, confirmation, unknown/error/conflict or relevant unsupported feature remains.
- `fail`: ERC has any unresolved violation, a must-level rule fails, a required source/profile
  is missing, or targets are ambiguous for required checks or fixes. A violation covered by an
  effective permitted waiver remains reported but is not unresolved.
- `needs_user`: a high-risk decision, low-confidence recognition, constraint conflict, footprint replacement, waiver, or core part replacement requires confirmation.
- `unsupported`: a schematic feature, such as unresolved multi-unit or hidden-power behavior, exceeds the available evidence.
- `stale`: the schematic, handoff, confirmation state, rule configuration, registry, or a
  provider/config version no longer matches the hashes bound to the review result.

Provider top-level PASS/FAIL values are never the project gate. A provider/check binding may satisfy a required check only after its version, object mapping, output schema and evidence level have been qualified. Required checks with no successful qualified evidence fail closed.

When in doubt, fail closed and explain the missing evidence or tool gap.

## Implementation Notes

Do not add a generic `KiCadAdapter` between project workflows and `kicad-auto-mcp`. Shared
generation/review mechanics belong in project-owned high-level MCP tools; deterministic run
orchestration and bundle persistence belong in project scripts.
