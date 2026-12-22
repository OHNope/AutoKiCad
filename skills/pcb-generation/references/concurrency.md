# PCB Generation Concurrency and Budget

The delegation rule is SKILL operating rule 10. Delegation is the default for read-only work and
forbidden for mutation: one orchestrator owns the workspace, every patch and the candidate's
identity. The trigger is what would enter the conversation, not net or footprint count: delegate
when a scope will digest more than one plan, connectivity or DRC artifact, run more than one
region study, or read a congestion bundle. Run serially only a scope that reads one bounded
compact envelope (one region slice, one apply receipt, a single distance report on a small board).

## Serial, single-owner operations

Never delegate and never parallelise these:

- any workspace mutation: every `apply_*` / `layout_pcb_workspace` /
  `refine_pcb_workspace_pad_distance` / `stitch_pcb_workspace_vias` call, every footprint move, zone creation or fill;
- workspace creation, resume, checkpoint, bundle publish, and active-board publish;
- the save/reopen/round-trip, DRC, connectivity and active-hash audit that closes a mutation;
- freshness decisions and confirmation resolution;
- the decision to remove working copper or move a part for a connection, even though the analysis
  behind it can be delegated.

Two agents must never hold the same workspace. A sub-agent that wants a mutation reports the intent
with exact object IDs and a reason; the orchestrator decides and performs it.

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

- **region study**: one worker per region, no shared nets. It reads the slice and render and returns
  proposed `operations` with `must_join` as a JSON file; the orchestrator previews and commits them;
- congestion-region interpretation over a `report_pcb_congestion_region` output, proposing per
  connection the remedy of `routing.md` step 5 and the exact IDs it rests on;
- escape analysis for a named pad set;
- route-quality interpretation over an existing `pcb_route_quality.v1`, especially which `low` and
  `medium` confidence nets deserve a second look;
- differential-pair review over an existing `pcb_diff_pair_quality.v1`;
- drafting a candidate `style_profile.v1` from review reasons and their `maps_to` factors.

## Every routing dispatch prompt must carry this block

Every prompt that dispatches routing work to a sub-agent (Codex `spawn_agent`, the Claude Code Agent
tool, or the host's equivalent) must contain the following, verbatim:

> **Your scope is read-only.** Never mutate a workspace, never resolve a freshness decision, never
> confirm a mutation: report intent, the orchestrator performs it. If your scope would digest more
> than one connectivity artifact or a full DRC transcript, return that part to the orchestrator
> instead. (A fresh-context worker per read-only scope; on Codex that is `fork_turns="none"`.)
>
> **You decide geometry, not a tool.** Take every coordinate, alias, net and width from
> `read_pcb_region_slice`, the graph slice or `read_pcb_design_rules`, never from an image. Return
> copper as `operations` plus the `must_join` pad pairs, for the region and nets you were given only.
>
> **A `sealed` verdict closes the straight line, not the connection.** Before proposing to remove
> copper or move a part, check: ① the blocker is nearer the centreline than the required width;
> ② `explain_pcb_obstacle` shows it at its true shape; ③ `render_pcb_region` shows it there. If one
> fails, the arguments or the model are wrong; report that.
>
> **Read `drc_cross_check` on every `report_pcb_open_connections`.** `status: "disagree"` means
> DRC and this report contradict each other and **DRC is the authority**; `"no_drc_evidence"`
> means the report is not adjudicable yet.
>
> **Return set:** per connection, the proposed copper or the objects that close it on each usable
> layer; the board hash you read; the `drc_cross_check` status of any connectivity claim.

## What workers return

`worker_findings_packet.v1` in an isolated scratch artifact, plus the five-field
`worker_receipt.v1` conversationally. Plan payloads, DRC text and graph slices stay on disk and are cited by path and hash. Pass across the
boundary only identifiers, paths and hashes, never free-text summaries of board state. A
constraint, pose, repair or profile proposal is a `candidates` result the orchestrator validates,
never something the worker applies, and a worker's remembered number is never evidence. Workers must
not call a mutating MCP tool, touch `workspace.json`, consume a checkpoint, publish, approve a
confirmation, or relax a rule.

### Mandatory return set (routing)

Mandatory in **both** a worker's packet and a routing agent's final report, and the content of the
run record (`RUN.md`):

1. **Profiling aggregate** over `.kicad-auto/profiling/mcp-calls.jsonl`: per-API call count, total
   ms, and share of total server time, plus the single slowest call. A `rejected` apply was refused by
   one of its checks and wrote nothing: count it as its own outcome, never as `error`.
2. **Every copper commit**: the connections it joined (`must_join`), the previews it took, and its
   `validation.checks`.
3. **Every connection still open**, with the objects that close it and the remedies tried.
4. **The candidate hash chain**: base board hash, then each mutation's before/after pair in order,
   and the `plan_id` of every plan cited.
5. **Discarded attempts, on the same terms as kept ones**, with the reason for discarding. This is the
   item most likely to be dropped and the most valuable one.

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
| `cache_hit` | `null` means "not applicable", not "missed" |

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

Two workers proposing copper that overlaps is the expected conflict, not an error. The orchestrator
previews both batches in one patch and redraws the connections its findings name.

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
