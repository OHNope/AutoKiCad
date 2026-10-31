# PCB Displacement Concurrency

Delegate a read-only scope when it will digest more than one plan artifact or DRC transcript;
otherwise run it inline. Mutation is never delegated. One orchestrator owns the workspace, every
patch and the candidate's identity.

A sub-agent costs a cold start, a re-derivation of the workspace binding, a findings packet written
and re-read, and a validation pass against the live candidate. On a small board a single distance
report is smaller than that overhead, so it stays inline; the criterion is the volume that would
enter the conversation, not the footprint count. Delegation saves orchestrator context, not total
tokens.

## Serial, single-owner operations

Never delegate and never parallelise:

- any workspace mutation, including `refine_pcb_workspace_pad_distance` and every footprint
  move/rotate applied through the `pcb-generation` workspace transaction;
- the save/reopen round-trip and hash audit that closes a mutation;
- freshness decisions, confirmation resolution, and the handoff back to `$pcb-generation`,
  which sequences `$pcb-routing` next.

Two agents must never hold the same workspace. A sub-agent that wants a move reports the intent
with exact object IDs and a reason; the orchestrator decides and applies it.

## Default parallel scopes

Delegate each independent read-only scope that meets the criterion to a fresh-context sub-agent
when the host supports one (Codex `spawn_agent` with `fork_turns="none"`, the Claude Code Agent
tool); otherwise run it serially without dropping scope. Scopes:

- **Distance triage.** Give a worker the distance report path and hash. It returns, per top-ranked
  connection, a judgement of `intended` or `placement_mistake` with the evidence, plus a proposed
  pose change. It never applies one.
- **Bridge audit.** A worker checks that every `bridged_duplicate` really is copper-reachable on
  the footprint and flags any group whose `max_intra_footprint_span_mm` is large enough that the
  owed bridge is itself a routing cost.
- **Per-block placement study.** One worker per functional block, reading only that block's
  terminals and constraints, proposing an arrangement.
- **Refinement plan review.** A worker reads the refinement plan artifact and reports which moves
  contradict a design intent the orchestrator stated, so the orchestrator can restrict
  `footprint_ids` and replan.

Scopes must not overlap on the same footprint set. Two workers proposing poses for the same
footprint produce a conflict the orchestrator has to resolve by hand, which costs more than running
them serially.

## Worker contract

Workers write `worker_findings_packet.v1` to disk inside the workspace and return the five-field
`worker_receipt.v1`. The orchestrator joins by `path` + `sha256`, validates the proposals against
the live candidate, and drops the receipt body. A worker's proposal is a candidate, not applied
work, and a worker's remembered number is never evidence — the orchestrator re-reads the artifact.

Pass across the boundary only identifiers, paths and hashes: workspace path, candidate hash,
report/plan artifact `path` + `sha256`, and the exact object IDs in scope. Never pass free-text
summaries of board state.

If sub-agents are unavailable, run the same scopes serially and record in the workspace that no
delegation occurred. A conversational note alone does not survive a context reset.
