# PCB Generation Concurrency and Budget

The delegation rule is SKILL operating rule 10. Delegation is the default for read-only work and
forbidden for mutation: one orchestrator owns the workspace, every patch and the candidate's
identity. The trigger is what would enter the conversation, not net or footprint count: delegate
when a scope will digest more than one plan, connectivity or DRC artifact, run more than one trial
solve, or read a corridor set or occupancy dump. Run serially only a scope that reads one bounded
compact envelope (one pilot, one open connection's `blockers`, one apply receipt, a single distance
report on a small board).

## Serial, single-owner operations

Never delegate and never parallelise these:

- any workspace mutation: every `apply_*` / `route_*` / `repair_*` / `layout_pcb_workspace` /
  `refine_pcb_workspace_pad_distance` call, every footprint move, zone creation or fill;
- workspace creation, resume, checkpoint, bundle publish, and active-board publish;
- the save/reopen/round-trip, DRC, connectivity and active-hash audit that closes a mutation;
- freshness decisions and confirmation resolution;
- the decision to escalate from rip-up to displacement: it consumes the repair budget and destroys
  copper, so it stays with the orchestrator even though the analysis behind it can be delegated.

Two agents must never hold the same workspace. A sub-agent that wants a mutation reports the intent
with exact object IDs and a reason; the orchestrator decides and performs it. Do not delegate a
trial solve that another worker or the orchestrator may run on the same workspace at the same time.

## Default parallel scopes

Delegate each independent read-only scope to a fresh-context sub-agent when the host supports one
(Codex `spawn_agent` with `fork_turns="none"`, the Claude Code Agent tool); otherwise run it
serially without dropping scope. Each worker gets the candidate board hash plus the exact artifacts
it may read; scopes must not overlap on the same footprints or nets (two workers proposing for one
object is a conflict the orchestrator resolves by hand).

Workspace and review:

- translating one `pcb_review.v1` repair intent into a concrete tool call proposal, per the mapping
  table in `../../../docs/contracts/pcb-review/README.md`;
- compiling `pcb_guidance.v3` items and signal paths into candidate `placement_constraints.v1`
  drafts, one anchor per worker;
- post-fill measurement interpretation over an existing `analyze_pcb_postfill` artifact.

Placement (`placement.md`):

- **distance triage**: per top-ranked connection of a distance report, `intended` or
  `placement_mistake` with the evidence, plus a proposed pose change (never applied);
- **bridge audit**: every `bridged_duplicate` really is copper-reachable on the footprint, and any
  group whose `max_intra_footprint_span_mm` makes the owed bridge itself a routing cost;
- **per-block placement study**: one worker per functional block, reading only that block's
  terminals and constraints, proposing an arrangement, constraint drafts or a legalization-conflict
  explanation;
- **refinement plan review**: which moves of a refinement plan contradict a stated design intent,
  so the orchestrator can restrict `footprint_ids` and replan.

Routing (`routing.md`):

- corridor and congestion interpretation over an already-produced global plan, one net group per
  worker;
- congestion-region interpretation over a `report_pcb_congestion_region` output (several failing
  connections beside the negotiated plan's open connections and `blockers`), proposing per
  connection the routing rule 14 repair class (rip-and-re-route on the freed layer / displacement /
  placement-invariant expected-open) and the exact IDs it rests on;
- escape-failure analysis for a named pad set;
- blocker triage: the proposed repair (rip-up, displacement or re-plan) for a failed connection,
  with the exact IDs it rests on;
- route-quality interpretation over an existing `pcb_route_quality.v1`, especially which `low` and
  `medium` confidence nets deserve a repair round;
- differential-pair review over an existing `pcb_diff_pair_quality.v1`;
- drafting a candidate `style_profile.v1` from review reasons and their `maps_to` factors.

## Routing pilot pass

`plan_pcb_negotiated_routes` refuses a solve over more than **3 nets** (a pair counts two) unless a
pilot has been recorded with the same routing parameters whose nets are a subset of the solve's:
`success: false`, `error: "pilot_pass_required"`, with `net_count`, `pilot_max_nets`,
`board_sha256` and `keyed_on`; nothing is solved or mutated. If you hit it, run the ≤3-net pilot —
do not work around it.

A solve at or under 3 nets records itself as the pilot, with a verdict read from its own outcome:
`viable` when it succeeded and did not stop on `time_budget_exhausted`, `rejected` otherwise. There
is no argument that asserts viability, and a *rejected* pilot still satisfies the gate: the
requirement is that the parameters were measured. A passing call reports the `pilot` block
(`satisfied`, `pilot_verdict`, `satisfied_by`). The ledger lives at
`.kicad-auto/routing-evidence/pilots.json` beside the board and is keyed by the routing parameters
plus the pilot's nets, not the board hash: zones, fan-out or an unrelated patch between pilot and
main pass do not discard it; changing a solve-affecting parameter does. A `plan_id` replay is
exempt.

**Scope.** 2–3 representative connections, `time_budget_ms` around 30000 (never above the
transport ceiling). Pick the representatives in this order:

1. the **finest-pitch connector escape** on the board — the lower bound on board-wide parameter
   viability;
2. the longest span, which exercises corridor availability rather than escape geometry;
3. one net crossing the densest channel, if the global plan already named a congestion hotspot.

**Call a parameter set viable when** the finest-pitch escape connection reaches `routed` (not the
board, the escape), `negotiation_stop_reason` is not `time_budget_exhausted`, and per-round wall
time on 2–3 nets is well under a second (a viable board-wide reference is ~1.5 s per round; a
pathological one is ~100× that).

**When the finest-pitch escape hosts a differential pair with a sourced timing budget, the pilot
pre-verifies the special route on it**: `plan_pcb_special_routes` (read-only) with a `differential_pair` profile carrying the
escape geometry (`escape_radius_mm` + `minimum_track_width_mm`, spacing-only or neckdown), not the
negotiated router. For a pair without a timing budget, use routing rule 4 in `routing.md`.
A pair that fails the escape pre-verify means the **escape** is the binding
constraint: a `blocked`/`needs_user` report carrying the escape geometry and the finest `grid_mm`
tried — **never** a licence to drop the pair into the ordinary negotiated group.

**Reject `allow_vias=false` outright unless a sourced requirement demands single-layer copper**;
never override the ordinary planners' `allow_vias=true`, `layer="auto"` defaults in a worker prompt
without that requirement.

**Escalate the grid by scope, not board-wide**: take the finer grid to the net subset that needs it
and leave the rest coarse.

Record the pilot's parameters and verdict in the run record before the full solve starts, whether it
passed or failed. A rejected parameter set is the most reusable thing the pilot produces. The pilot
stays in the main conversation: it is one cheap call whose entire output is a parameter verdict.

## Every routing dispatch prompt must carry this block

Every prompt that dispatches routing work to a sub-agent (Codex `spawn_agent`, the Claude Code Agent
tool, or the host's equivalent) must contain the following, verbatim:

> **Your scope is read-only. You MUST delegate upward — return the work to the orchestrator — when
> your scope will digest more than one negotiated-plan artifact, more than one connectivity
> artifact, or a full DRC transcript, or run more than one trial solve, or read a global plan's
> corridor set or occupancy dump.** "More than one artifact" is the trigger, not the artifact's
> size. Never mutate a workspace, never resolve a freshness decision, never confirm a mutation —
> report intent, the orchestrator performs it. (A fresh-context worker per read-only scope; on
> Codex that is `fork_turns="none"`.)
>
> **Stuck detection:** if the same connection fails with the same signature (`failure_kind` +
> blocker object set + verdict) a second time, STOP — do not run a third repair. Re-verify the
> diagnostic model (sealed three-gate checklist) and report, do not re-run.
>
> **A `sealed` verdict is the three-gate checklist, all three must pass:** ① no blocker
> track/via has `distance_from_centerline_mm` > `required_width_mm`; ② `explain_pcb_obstacle`
> shows each blocker's keep-out as the true shape of the real object; ③ `render_pcb_region` shows the blocker copper on the corridor. Any
> gate failing → the model or arguments are wrong; report it, never rip up or displace on a false
> seal.
>
> **Pilot first.** The server enforces this: a negotiated solve over more than 3 nets
> returns `error: "pilot_pass_required"` until a ≤3-net pilot is recorded for the same parameters. If
> you hit that error, run the ≤3-net pilot — do not work around it.
>
> **Read `drc_cross_check` on every `report_pcb_open_connections`.** `status: "disagree"` means
> DRC and this report contradict each other and **DRC is the authority**; `"no_drc_evidence"`
> means the report is not adjudicable yet. Never act on an open connection without checking it.
>
> **Return set:** the connection outcomes (routed/unrouted with failure_kind), any failure
> signatures, the pilot verdict, the `drc_cross_check` status of any connectivity claim, the
> `route_order_resolution.source` any solve used, and which gate of the three-gate checklist
> decided any sealed verdict — not the plan artifacts themselves.

## What workers return

`worker_findings_packet.v1` in an isolated scratch artifact, plus the five-field
`worker_receipt.v1` conversationally. Plan payloads, capacity grids, corridor dumps, occupancy
lists, DRC text and graph slices stay on disk and are cited by path and hash. Pass across the
boundary only identifiers, paths and hashes, never free-text summaries of board state. A
constraint, pose, repair or profile proposal is a `candidates` result the orchestrator validates,
never something the worker applies, and a worker's remembered number is never evidence. Workers must
not call a mutating MCP tool, touch `workspace.json`, consume a checkpoint, publish, approve a
confirmation, or relax a rule.

### Mandatory return set (routing)

Mandatory in **both** a worker's packet and a routing agent's final report, and the content of the
run record (`RUN.md`):

1. **Profiling aggregate** over `.kicad-auto/profiling/mcp-calls.jsonl`: per-API call count, total
   ms, and share of total server time, plus the single slowest call. Count `partial` and `rejected`
   as their own outcomes, never as `error`: a salvage pass committed copper, and a `rejected` apply
   was refused by its DRC or connectivity gate and rolled back.
2. **Every plan's `metrics` verbatim** — `detailed_iterations`, `negotiation_stop_reason`,
   `routed_connection_count` — beside the parameters actually passed (`grid_mm`, `allow_vias`,
   `layer`, `time_budget_ms`, `route_order`) and the call's elapsed ms. Parameters without metrics,
   or metrics without parameters, are unusable.
3. **Every apply's `validation.checks.connectivity`** (status and `pairs`/`open` counts) and the
   patch's connectivity artifact (`pad_checks`). `plan.routed_connections` is not connectivity
   evidence.
4. **The candidate hash chain**: base board hash, then each mutation's before/after pair in order,
   and the `plan_id` of every plan cited.
5. **Discarded passes, on the same terms as kept ones** — parameters, elapsed ms, metrics, and the
   reason for discarding. This is the item most likely to be dropped and the most valuable one.

Never paste a plan body into the report.

### `mcp-calls.jsonl` fields the aggregate reads

Every MCP call except `server_info` / `get_tool_input_schema` appends one JSON line
(`schema_version` `kicad_auto_mcp_profile.v4`):

| field | meaning |
|---|---|
| `api` | the MCP tool name |
| `total_ms` | wall clock for the whole call (`== durations_ms.total`; `durations_ms` is a map of nested stage buckets — never sum it) |
| `transport_status` | `ok` / `error` |
| `application_status` | `ok` / `partial` / `rejected` / `canceled` / `error` / `not_returned` |
| `result_status` | the tool's own `status` when the outcome was `partial` or `rejected` |
| `cache_hit` | `null` means "not applicable", not "missed": routing tools have no cache |

## Budgeting one agent

Estimate before dispatching: expected tool calls × typical compact envelope, plus the artifact bytes
the scope will actually read. Never read a plan artifact whole — `read_pcb_generation_artifact`
takes a `json_pointer` plus `fields` / `drop_fields` / `projection` / `max_items`. If the estimate
exceeds roughly half a session budget, split the scope across workers.

**Write through to disk after each pass, before starting the next.** The dispatch declares where the
run record lives; the worker appends the mandatory return set for a pass as soon as that pass ends.
A worker that batches its writing to the end converts a session cap into a total loss.

## Joining

The orchestrator rejects any packet whose bound candidate hash is stale, reads only the
hash-verified JSON Pointer slices it needs, resolves conflicts between proposals itself, and then
issues the serial mutation. Nothing a worker returns is evidence of a mutation: only the
orchestrator's own post-apply round-trip, DRC and connectivity artifacts are.

Two workers proposing rip-ups that overlap in copper is the expected conflict, not an error. The
orchestrator takes the union of the exact UUIDs and re-negotiates the combined net closure once,
rather than applying either proposal.

Once a packet is joined, keep its path and hash and drop the receipt body; the packet on disk is
the durable record. Anything that must outlive the conversation (a gap, an unresolved conflict, a
connection left unrouted, a scope run serially) belongs in the workspace record first. If
sub-agents are unavailable or a dispatch fails, run the same scopes serially and record that no
parallel delegation occurred.

## Shared worker runtime

Run `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|read-slice`
and use the schemas under `../sch-generation/references/schemas/`: `worker_dispatch.v1`,
`worker_findings_packet.v1`, `worker_receipt.v1`, `worker_run_record.v1`. Store shared immutable
inputs once by content hash. Every dispatch declares `deadline_at` and a distinct
`failure_packet_path`; close it through `receipt` or, after the bounded wait, `settle` so
`worker_run_record.v1` is always persisted, including a hash-bound failure packet when no valid
result exists.
