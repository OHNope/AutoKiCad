# Schematic Workflow Concurrency

Use one orchestrator as the sole owner of the active schematic and persistent workflow. When two
or more independent read-only scopes exist, delegate them to fresh-context sub-agents in parallel
(Codex `spawn_agent` with `fork_turns="none"`, or the host's equivalent) instead of keeping
research and preflight work in the main conversation. If spawning is unavailable or fails, run the
same scopes serially and record that no parallel delegation occurred. Dispatch, packets, receipts
and run records follow [worker-result-packet.md](worker-result-packet.md).

Good parallel scopes include:

- local source indexing and exact-MPN/datasheet evidence extraction;
- symbol, footprint, and pin-pad contract preflight;
- candidate semantic/placement artifact drafts split once by top-level primary anchor;
- presentation block-intent drafts that contain relationships and constraints, not coordinates or
  applied edits;
- an independent final-review preflight over a frozen candidate.

During component selection, partition by functional ownership rather than one worker per passive
part: power tree, MCU/module, external interfaces, protection, and each independent peripheral are
good scopes. Each worker returns a bounded `component_decision_packet.v1` with exact MPNs,
variants considered, evidence hashes, package and footprint constraints, symbol intent, and
unresolved decisions. The orchestrator joins packets, resolves only conflicts and
confirmation-required choices, then sends one serial batch to the library and schematic APIs. It
reads a cited artifact slice only when a conflict or confirmation requires it, after checking the
recorded hash.

Semantic workers use the same protocol with `semantic_recovery_packet.v1`. Plan one
non-overlapping worker per primary anchor; never dispatch separate blocks, interfaces, decoupling,
and guidance workers that each reinterpret the same graph.

Bind every worker to explicit input paths and hashes and give it a bounded, non-overlapping scope.
Workers may return findings, evidence references, or candidate artifacts in isolated scratch
locations. They must not modify the active `.kicad_sch`, shared staging bundle, confirmation/state
store, or published artifacts; call mutating MCP tools; consume or rotate a phase token; freeze a
snapshot; or publish a workflow result. The orchestrator joins the workers, rejects results whose
input hash is stale, validates evidence and conflicts, and performs the authoritative merge.

After the merge the receipt is droppable: keep the packet path and hash. Persist a gap, an
unresolved conflict, or a serial fallback in staging before that point; a fact that lives only in
the conversation does not survive a context reset.

Keep these operations strictly serial under that sole owner:

- every schematic write;
- snapshot freeze;
- workflow phase transition and token rotation;
- canonical ERC, static, round-trip, and final verification;
- immutable publish and revision close.

Never let two agents modify the same `.kicad_sch` or advance the same workflow phase. Parallel
review preflight is advisory; it never replaces the canonical serial verification and `$sch-review`
gate.
