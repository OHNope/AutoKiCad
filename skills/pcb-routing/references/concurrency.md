# PCB Routing Concurrency and Budget

This document covers two things that are usually confused with each other: **not solving the wrong
problem twice** (the pilot pass, which applies at every board size) and **where the reading happens**
(delegation, gated by operating rule 12).

Delegation is the default for read-only work and forbidden for mutation. One orchestrator owns the
workspace, every patch, and the candidate's identity; everything that only *reads* the frozen
candidate belongs in a sub-agent so that corridor maps, per-net capacity grids, occupancy dumps and
DRC transcripts never accumulate in the main conversation.

## Keep the response envelope bounded

`response_profile="compact"` and `artifact_backed=True` are the defaults on every routing tool, so
the full payload lands in `.kicad-auto/response-artifacts/` and the model sees an envelope.
`_connection_compact` caps each connection's blocker lists at 8 entries and reports the true count
beside them, `_ROUTE_PLAN_MAX_ITEMS = 32` bounds the inline connection and order lists,
a coarse plan's `blocking_clusters` is reduced to a count, and `read_pcb_generation_artifact` refuses to run
without a `json_pointer` and additionally takes `fields` / `drop_fields` / `projection` / `max_items`.
The transport projection also removes ordinary artifact paths/SHA receipts and native `pad:<uuid>`
values; only `plan_artifact.sha256` remains inline because the next apply requires it. Use
`response_profile="full"` only for explicit local debugging or artifact reconstruction.

A single negotiated-plan artifact can still run into hundreds of KB on disk, but that evidence stays
addressable through the artifact reader rather than being copied into the conversation. The token
lever for solving remains the pilot pass below; compact output is the default safety boundary.

## Pilot pass before the full-board solve

**This is a hard gate in the main flow (SKILL.md Workflow step 3): the first routing batch is at
most 3 nets, and a full-board solve must not open until the pilot's parameters are recorded as
viable in the run record.** Do not skip it for a small board, a familiar layout, or because the
previous run used the same parameters — the pilot also re-validates that the current board and
binary still behave (a stale sidecar is caught here, before a full-board solve burns on a wrong
obstacle model).

**The server enforces this now.** `plan_pcb_negotiated_routes` returns
`error: "pilot_pass_required"` and solves nothing when the
selected net count exceeds 3 and no pilot has been recorded for the same parameters. A solve at or
under 3 nets records itself as the pilot, with a verdict read from its own outcome — there is no flag
to pass; `route_pcb_workspace_negotiated` only replays a gated plan by `plan_id`. The ledger is keyed by routing parameters; the pilot's nets must be a subset of the solve's,
so one pilot per parameter set is enough and pose nudges do not re-arm it; then prefer large
negotiated batches within the time ceiling. What follows is why the gate exists and how to make that
pilot informative.

The pilot is keyed by routing parameters (its nets a subset of the solve's), not by board hash: board changes between the
pilot and the main pass (zones, fan-out, an unrelated patch) do not discard it. Changing a
solve-affecting parameter does.

**Do not open with a full-board solve at unproven parameters.** Run one cheap pilot first. The
measurement this rests on — 78% of one run's server time in two discarded passes, and the
per-pass numbers behind the viability thresholds below — is
`measured-evidence.md` §E1, §E3, §E4. Read it only if you are minded to skip the pilot.

**Scope.** 2–3 representative connections, `time_budget_ms` around 30000 (never above the
transport ceiling in `tool-semantics.md` "Time budget and plan responses"), `detailed_iterations` low.
Pick the representatives in this order:

1. the **finest-pitch connector escape** on the board — it is the lower bound on board-wide parameter
   viability, and everything else is slack by comparison. On the test board that is J1's USB-C
   0.5 mm pitch escape, i.e. `/usb_m` and `/usb_p`;
2. the longest span, which exercises corridor availability rather than escape geometry;
3. one net crossing the densest channel, if the global plan already named a congestion hotspot.

**Read these fields, in this order.** `success` / `status` / `failure_kind` for the pilot
connections; `context.routing_lattice` (`step_mm`, `finest_step_mm`, `levels`, `aligned_pad_count`,
`target_pad_count`); `metrics.history_resource_count`; `metrics.detailed_iterations` and
`negotiation_stop_reason`; and the wall time divided by the iterations actually run.

**Call a parameter set viable when all of these hold:**

- the finest-pitch escape connection reaches `routed` — not the board, the escape;
- `negotiation_stop_reason` is convergence, not `time_budget_exhausted`;
- per-iteration wall time on 2–3 nets is well under a second (a viable board-wide reference is
  ~1.5 s/iteration; a pathological one is ~100× that);
- `history_resource_count` is not several times what a comparable viable pass reported. *Inferred,
  not measured:* the **ratio** is the signal, not the absolute number, which scales with the net
  set. Reference values: `measured-evidence.md` §E3.

**When the finest-pitch escape hosts a differential pair, the pilot must pre-verify the *special*
route on it, not just the negotiated one.** The escape representative is the pair's escape by
definition — on the test board `/usb_m` and `/usb_p` are a differential pair — so the pilot's
verdict on them must come from `plan_pcb_special_routes` (read-only) with a `differential_pair`
profile carrying the escape geometry (`escape_radius_mm` + `minimum_track_width_mm`, either
spacing-only or neckdown), not
from the negotiated router. A pair that fails the escape pre-verify means the **escape**, not the
layout or the parameter set, is the binding constraint: that is a `blocked`/`needs_user` report
carrying the escape geometry and the finest `grid_mm` tried — **never** a licence to drop the pair
into the ordinary negotiated group, which routes the two polarities independently and restores the
skew the special router removes by construction.

**Reject `allow_vias=false` outright unless a sourced requirement demands single-layer copper.** It
is the measured pathology of finding 1; every ordinary planner (`plan_pcb_signal_route`,
`plan_pcb_multi_pad_route`, `plan_pcb_negotiated_routes`) defaults to `allow_vias=true`,
`layer="auto"`, so never override them in a worker prompt without that requirement.

**Escalate the grid by scope, not board-wide.** A `geometry` verdict at a ≤0.5 mm pitch pad escape
with `grid_mm > pitch/4` is a grid verdict, not a closed-geometry verdict — the multi-level lattice
already reaches a far finer `finest_step_mm` while aligning only a handful of target pads. Take the
finer grid to the net subset that needs it and leave the rest coarse; `measured-evidence.md` §E4 is
what board-wide fine costs. *Inferred, not measured:* no scoped-grid pass has been run, and the
saving a pilot buys has not been measured either — only the time it would have been spending
against.

Record the pilot's parameters and verdict in the run record before the full solve starts, whether it
passed or failed. A rejected parameter set is the most reusable thing the pilot produces.

## When to delegate

Net count is the wrong dimension: a board the retired 40-net threshold called "run it serially"
still burned a quarter-million tokens in its worker, because the work was digesting several large
plan artifacts across several trial solves (`measured-evidence.md` §E2).

Size the decision on what has to be *read* and how many times the solve is *retried*:

- **MUST delegate** (operating rule 12) when the scope will digest more than one negotiated-plan
  artifact, more than one connectivity artifact, or a full DRC transcript, or run more than one
  trial solve, or read a global plan's corridor set or occupancy dump. "More than one artifact" is
  the trigger, not the artifact's size: two plan artifacts digest in a sub-agent even when each is
  small, because the cost is tokens-in-context over several reads, not bytes on disk.
- **A `report_pcb_congestion_region` over many failing connections is exactly such a
  multi-artifact digest.** Its `open_connections[]` carries per-connection verdicts and
  `primary_blockers[]`, but applying operating rule 14's decision ladder must read that output
  **beside** the negotiated plan's open connections and their `blockers` to classify each blocker
  as a rip-and-re-route, a displacement, or placement-invariant — two artifacts, one decision. When
  the region report covers several connections, delegate the interpretation (blocker classification
  plus the proposed rule 14 repair class per connection) to a sub-agent and keep only the bounded
  verdict in the main conversation.
- **Run serially** only when the scope reads a bounded compact envelope and nothing else — a single
  pilot pass, a single open connection's `blockers`, one apply receipt.

Those bounds are calibrated on one run; treat them as a floor to re-measure, not a constant. The
pilot pass itself stays in the main conversation: it is one cheap call whose entire output is a
parameter verdict.

## Every routing dispatch prompt must carry this block

The worker prompt is where the gates get skipped. Every prompt that dispatches routing work to a
sub-agent (Codex `spawn_agent`, the Claude Code Agent tool, or the host's equivalent) must contain
the following, verbatim, so a worker cannot silently drop a rule its orchestrator "assumed":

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

## Serial, single-owner operations

Never delegate and never parallelise these:

- any `route_*` / `repair_*` / `apply_*` call, zone creation or fill, or any other workspace
  mutation;
- the save/reopen/round-trip, DRC, connectivity and active-hash audit that closes a mutation;
- freshness decisions and confirmation resolution;
- the decision to escalate from rip-up to displacement. It consumes the repair budget and destroys
  copper, so it belongs to the orchestrator even though the analysis behind it can be delegated.

Two agents must never hold the same workspace. A sub-agent that needs a mutation reports the
intent; the orchestrator performs it.

## Default parallel scopes

Delegate each independent read-only scope to a fresh-context sub-agent when the host supports one
(Codex `spawn_agent` with `fork_turns="none"`, the Claude Code Agent tool); otherwise run it serially
without dropping scope. Scopes:

- corridor and congestion interpretation over an already-produced global plan, one net group per
  worker;
- congestion-region interpretation over a `report_pcb_congestion_region` output: reading
  `congested_regions[]`, `open_connections[]` and `congestion_points[]` alongside the negotiated
  plan's open connections and `blockers` to propose, per connection, the operating rule 14 repair class
  (rip-and-re-route on the freed layer / displacement / placement-invariant expected-open) and the
  exact IDs it rests on;
- escape-failure analysis for a named pad set;
- blocker triage: reading the `blockers` of a failed connection and returning the proposed repair
  (rip-up, displacement or re-plan) with the exact IDs it rests on;
- route-quality interpretation over an existing `pcb_route_quality.v1`, especially selecting which
  `low` and `medium` confidence nets deserve a repair round;
- differential-pair review over an existing `pcb_diff_pair_quality.v1`;
- post-fill measurement interpretation over an existing `analyze_pcb_postfill` artifact;
- drafting a candidate `style_profile.v1` from review reasons and their `maps_to` factors.

Each worker gets the candidate board hash plus the exact artifacts it may read, and a scope that
does not overlap another worker's nets.

Do **not** delegate a trial solve that another worker or the orchestrator may run on the same
workspace at the same time: each solve is a full negotiated route against the candidate, so it is
neither read-only in cost nor safe to run twice concurrently.

## What workers return

`worker_findings_packet.v1` in an isolated scratch artifact, plus the five-field
`worker_receipt.v1` conversationally. Corridor dumps, capacity grids, occupancy lists, DRC text and
graph slices stay on disk and are cited by path and hash. A repair or profile proposal is a
`candidates` result — a proposal the orchestrator validates, never something the worker applies.

Workers must not call a mutating MCP tool, touch `workspace.json`, consume a checkpoint, publish,
approve a confirmation, or relax a rule.

### Mandatory return set

Free-form worker reports are not enough. In the r3 run the worker's report omitted the raw metrics
it already held, and the orchestrator re-derived the profiling analysis itself over a dozen extra
tool calls. The same omission hits the orchestrator when a routing agent's **final report** drops
the return set: the r3 parent had to re-derive the profiling aggregate from `.kicad-auto/profiling`
logs because the report omitted it. The list below is mandatory in **both** a worker's packet and a
routing agent's final report — these numbers are already in the writer's context, so returning them
costs almost nothing. The same list is what the run record (`RUN.md`) must contain, so a worker
that writes its run record has already produced the return set.

1. **Profiling aggregate** over `.kicad-auto/profiling/mcp-calls.jsonl`: per-API call count, total
   ms, and share of total server time, plus the single slowest call. Report `status` as recorded.
   A success rate must count `partial` and `rejected` as their own outcomes, never as `error`:
   a salvage pass committed copper, and a `rejected` apply was refused by its DRC or
   connectivity gate and rolled back. `mark_cache_hit()` is never
   called from the routing tools, so a run of `cache_hit: false` means "not instrumented", not
   "missed".
2. **Every plan's `metrics` verbatim** — `history_resource_count`, `detailed_iterations`,
   `negotiation_stop_reason`, `routed_connection_count` — beside the parameters actually passed
   (`grid_mm`, `allow_vias`, `layer`, `time_budget_ms`, `detailed_iterations`, `route_order`) and
   the call's elapsed ms. Parameters without metrics, or metrics without parameters, are unusable.
3. **Every apply receipt's `gate.per_net_connections`** (`pad_count`, `checked_connections`,
   `connected`; the native `root_pad_id` is intentionally omitted from the compact envelope).
   `plan.routed_connections` is not connectivity evidence: in
   r3 the SW1 EN bridge appeared there while the apply receipt reported `connected: false`, which
   undercounted the open connections by one.
4. **The candidate hash chain**: base board sha256, then each mutation's before/after pair in order,
   and the artifact `path` + `sha256` for every plan and connectivity artifact cited.
5. **Discarded passes, on the same terms as kept ones** — parameters, elapsed ms, metrics, and the
   reason for discarding. This is the item most likely to be dropped and the most valuable one: the
   two discarded r3 passes are 78% of the run's server time and the entire evidence base for the
   pilot-pass rule above.

Cite artifacts by path and sha256; never paste a plan body into the report. A 273–425 KB plan
artifact read whole is roughly 70–110 k tokens.

### `mcp-calls.jsonl` record schema

Every MCP call (except `server_info` / `get_tool_input_schema`) appends one compact JSON line to
`.kicad-auto/profiling/mcp-calls.jsonl`. **Read the per-call wall time from `durations_ms.total`
(or its twin `total_ms`) — never from a guessed field.** The two previous misreads of this file
were exactly that: one agent summed `durations_ms` (which is a *map* of nested stage buckets, one
of whose keys is `total`), another read `total_ms` as if it were per-stage. They are equal by
construction (`total_ms` is copied into `durations_ms.total`).

Each line is a flat object:

| field | type | meaning |
|---|---|---|
| `schema_version` | str | `kicad_auto_mcp_profile.v4` |
| `api` | str | the MCP tool name (e.g. `plan_pcb_negotiated_routes`) |
| `request_id` | str | hex, echoed by the client when it sets `KICAD_AUTO_MCP_PROFILE_REQUEST_ID` |
| `correlation` | dict | run/workflow attribution (path, project root, run id when one exists) |
| `snapshot_hash` | str\|null | `sha256:` of the schematic/board argument, else null |
| `server_session_id`, `server_started_at`, `server_pid` | | server identity |
| `client_session_id` | str\|null | set from `KICAD_AUTO_MCP_SESSION_ID`; null when the client sent none |
| `input_size` | dict | bounded argument-size audit |
| `cold_start` | bool | first call for this tool in the server process |
| `startup_mode` | str | `cold` / `warm` |
| `server_uptime_ms` | number | ms since server start |
| `durations_ms` | dict | per-nested-stage ms buckets, **plus the `total` key** |
| `total_ms` | number | wall clock for the whole call (`== durations_ms.total`) |
| `cache_hit` | bool\|null | **null = "not applicable", not "missed"**: routing tools never call `mark_cache_hit()`, so `false` on a routing call means "not instrumented" |
| `retry_count` | int | 0 unless the caller passed it |
| `transport_status` | str | `ok` / `error` |
| `application_status` | str | `ok` / `partial` / `rejected` / `canceled` / `error` / `not_returned` |
| `result_status` | str | the tool's own `status` when the outcome was `partial` or `rejected` |

`partial` and `rejected` are outcomes, not errors, and carry no `error_code`. `partial` means
the designed-for salvage path committed the connections that did route; `rejected`
(`drc_rejected` / `connectivity_rejected`) means the apply's gate refused the candidate and the
workspace was restored, so nothing of that apply is on the board. Count them separately or quote
the recorded values verbatim; folding either into `error` is what made the earlier profiling
aggregates unusable.

## Budgeting one agent

Measured worker budgets, both from the 2026-08-08 runs:

| worker | tokens | tool calls | wall | outcome |
|---|---|---|---|---|
| routing run (10 nets / 25 connections) | 269,043 | 89 | 1550 s | completed |
| Freerouting benchmark | 114,176 | 39 | 756 s | **cut off at the session cap** |

Estimate before dispatching: expected tool calls x typical compact envelope, plus the artifact bytes
the scope will actually read. Never read a plan artifact whole — that is what `json_pointer` plus
`fields` / `drop_fields` / `projection` / `max_items` are for. If the estimate exceeds roughly half a
session budget, split the scope across workers rather than hoping.

**Write through to disk after each pass, before starting the next.** The dispatch declares where the
run record lives; the worker appends the mandatory return set for a pass as soon as that pass ends,
not at the end of the run. The Freerouting worker hit its session cap and still lost nothing,
because its `RUN.md` was already complete on disk when the cap arrived. A worker that batches its
writing to the end converts a cap into a total loss.

## Joining

The orchestrator rejects any packet whose bound candidate hash is stale, reads only the
hash-verified JSON Pointer slices it needs, resolves conflicts between proposals itself, and then
issues the serial mutation. Nothing a worker returns is evidence of a mutation: only the
orchestrator's own post-apply round-trip, DRC and connectivity artifacts are.

Two workers proposing rip-ups that overlap in copper is the expected conflict, not an error. The
orchestrator resolves it by taking the union of the exact UUIDs and re-negotiating the combined net
closure once, rather than applying either proposal.

A joined receipt is itself droppable. Once the packet is joined, keep its path and hash and let the
receipt body go with the rest of the history; the packet on disk is the durable record. Anything
that must outlive the conversation — a connection left unrouted, a blocker with no viable repair
path, a scope run serially — belongs in the workspace record before that happens.

If sub-agents are unavailable or a dispatch fails, run the same scopes serially and record that no
parallel delegation occurred.

## Shared worker runtime

Run `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|read-slice`
and use the schemas under `../sch-generation/references/schemas/`: `worker_dispatch.v1`,
`worker_findings_packet.v1`, `worker_receipt.v1`, `worker_run_record.v1`. Store shared immutable
inputs once by content hash. Every dispatch declares `deadline_at` and a distinct
`failure_packet_path`; close it through `receipt` or, after the bounded wait, `settle` so
`worker_run_record.v1` is always persisted, including a hash-bound failure packet when no valid
result exists.
