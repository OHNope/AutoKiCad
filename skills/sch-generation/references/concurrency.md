# Schematic Workflow Concurrency

Use one orchestrator as the sole owner of the active schematic and persistent workflow. When two
or more independent read-only scopes exist, explicitly call `spawn_agent` (or the available
sub-agent launcher) for available sub-agents in parallel
instead of keeping research and preflight work in the main conversation. If spawning is unavailable
or fails, record the serial fallback rather than silently omitting delegation.

Good parallel scopes include:

- local source indexing and exact-MPN/datasheet evidence extraction;
- symbol, footprint, and pin-pad contract preflight;
- candidate semantic/placement artifact drafts split once by top-level primary anchor;
- presentation block-intent drafts that contain relationships and constraints, not coordinates or
  applied edits;
- an independent final-review preflight over a frozen candidate.

During component selection, partition by functional ownership rather than one worker per passive
part: power tree, MCU/module, external interfaces, protection, and each independent peripheral are
good scopes. Each worker returns a bounded component-decision packet containing exact MPNs,
variants considered, source/datasheet evidence hashes, package and footprint constraints,
symbol intent, and unresolved decisions. The orchestrator joins packets, resolves only conflicts
and confirmation-required choices, then sends one serial batch to the library and schematic APIs.

Before dispatching an early component, datasheet, package-contract, or parameter-confirmation
worker, read `worker-result-packet.md`. Workers must write large provider results to isolated
scratch artifacts and return only a hash-bound `component_decision_packet.v1`: relative artifact
paths, SHA-256 values, short decisions, explicit failures, confidence, and evidence locators. Raw
PDF extracts, page images, MCP output, candidate tables, and transcripts must never appear in the
conversational return. Store shared immutable inputs once by content hash, dispatch every agent
with `fork_turns="none"` through `worker_dispatch.v1`, and accept only the five-field
`worker_receipt.v1` conversational return. The orchestrator reads only a cited artifact slice when
a conflict or confirmation requires it, after checking the recorded hash.

Persist `worker_run_record.v1` for every completed or failed dispatch. Every dispatch has a bounded
`deadline_at`; after the wait budget the orchestrator calls `python3 scripts/worker_protocol.py settle` and
records `worker_failure_packet.v1` when no valid packet exists. Compare wall time, output artifact
bytes, tool calls, and runtime-supplied token counters across serial and parallel runs. A missing
runtime counter is `null`, not zero and not an estimate; without runtime-supplied input, output,
and cached token counts, do not claim that total model-token use decreased.

For a group of dispatches, call `python3 scripts/worker_protocol.py wait-all` once. It keeps not-ready workers
inside the bounded loop, joins all receipts, and returns pending paths only when the caller timeout
expires; the main agent should not poll each worker independently.

Semantic workers use the same dispatch/receipt/run-record protocol with
`semantic_recovery_packet.v1`. Plan one non-overlapping worker per primary anchor; never dispatch
separate blocks, interfaces, decoupling, and guidance workers that each reinterpret the same graph.
Keep the complete packet out of the orchestrator context: inspect its ≤1 KB index and retrieve only
needed hash-verified JSON Pointer slices.

Bind every worker to explicit input paths and hashes and give it a bounded, non-overlapping scope.
Workers may return findings, evidence references, or candidate artifacts in isolated scratch
locations. They must not modify the active `.kicad_sch`, shared staging bundle, confirmation/state
store, or published artifacts; call mutating MCP tools; consume or rotate a phase token; freeze a
snapshot; or publish a workflow result. The orchestrator must join the workers, reject results whose
input hash is stale, validate evidence and conflicts, and perform the authoritative merge.

After the merge the receipt is droppable: keep the packet path and hash and let the receipt body go
with the rest of the history, since `worker_run_record.v1` and the packet are the durable record.
Persist a gap, an unresolved conflict, or a serial fallback in staging before that point; a fact
that lives only in the conversation does not survive a context reset.

Keep these operations strictly serial under that sole owner:

- every schematic write;
- snapshot freeze;
- workflow phase transition and token rotation;
- canonical ERC, static, round-trip, and final verification;
- immutable publish and revision close.

Never let two agents modify the same `.kicad_sch` or advance the same workflow phase. Parallel
review preflight is advisory; it never replaces the canonical serial verification and `$sch-review`
gate. If sub-agents are unavailable, execute the same scopes serially and report that no parallel
delegation occurred.
