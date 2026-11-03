# PCB Generation Concurrency

Delegate a read-only scope when it will digest more than one plan artifact or DRC transcript;
otherwise run it inline. Mutation is never delegated. One orchestrator owns the
workspace, every patch, and the candidate's identity; everything that only *reads* the frozen
candidate belongs in a sub-agent so that plan output, capacity maps, per-net geometry and DRC
transcripts never accumulate in the main conversation.

## Serial, single-owner operations

Never delegate and never parallelise these:

- any `apply_*` / `route_*` / `repair_*` / `layout_pcb_workspace` call, or any other workspace
  mutation;
- workspace creation, resume, checkpoint, bundle publish, and active-board publish;
- the save/reopen/round-trip, DRC, connectivity and active-hash audit that closes a mutation;
- freshness decisions and confirmation resolution.

Two agents must never hold the same workspace. A sub-agent that needs a mutation reports the
intent; the orchestrator performs it.

## Default parallel scopes

Delegate each independent read-only scope to a fresh-context sub-agent when the host supports
one — for example Codex `spawn_agent` with `fork_turns="none"`, or the Claude Code Agent tool — and
otherwise run it serially without dropping scope. Scopes:

- placement study over a frozen candidate: constraint drafts, block partitioning proposals,
  legalization conflict explanation;
- routing study: per-net corridor and congestion interpretation, escape-failure analysis, ordering
  proposals derived from an already-produced global plan;
- post-fill measurement interpretation over an existing `analyze_pcb_postfill` artifact;
- translating one `pcb_review.v1` repair intent into a concrete tool call proposal, per the mapping
  table in `../../docs/contracts/pcb-review/README.md`;
- compiling `pcb_guidance.v3` items and signal paths into candidate `placement_constraints.v1` drafts, one anchor
  per worker.

Each worker gets the candidate board hash plus the exact artifacts it may read, and a scope that
does not overlap another worker's objects.

## What workers return

`worker_findings_packet.v1` in an isolated scratch artifact, plus the five-field
`worker_receipt.v1` conversationally. Plan payloads, capacity grids, corridor dumps, DRC text and
graph slices stay on disk and are cited by path and hash. A constraint or plan proposal is a
`candidates` result — a proposal the orchestrator validates, never something the worker applies.

Workers must not call a mutating MCP tool, touch `workspace.json`, consume a checkpoint, publish,
approve a confirmation, or relax a rule.

## Joining

The orchestrator rejects any packet whose bound candidate hash is stale, reads only the
hash-verified JSON Pointer slices it needs, resolves conflicts between proposals itself, and then
issues the serial mutation. Nothing a worker returns is evidence of a mutation: only the
orchestrator's own post-apply round-trip, DRC and connectivity artifacts are.

A joined receipt is itself droppable. Once the packet is joined, keep its path and hash and let the
receipt body go with the rest of the history; the packet on disk is the durable record. Anything
that must outlive the conversation — a gap, a conflict left unresolved, a scope run serially —
belongs in the workspace record before that happens.

If sub-agents are unavailable or a dispatch fails, run the same scopes serially and record that no
parallel delegation occurred.

## Shared worker runtime

Run `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|read-slice`
and use the schemas under `../sch-generation/references/schemas/`: `worker_dispatch.v1`,
`worker_findings_packet.v1`, `worker_receipt.v1`, `worker_run_record.v1`. Store shared immutable
inputs once by content hash. Every dispatch declares `deadline_at` and a distinct
`failure_packet_path`; close it through `receipt` or, after the bounded wait, `settle` so
`worker_run_record.v1` is always persisted, including a hash-bound failure packet when no valid result exists.
