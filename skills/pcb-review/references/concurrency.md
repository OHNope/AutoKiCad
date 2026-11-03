# PCB Review Concurrency

Delegation is the default, not an optimisation. A PCB carries far more raw material than a review
conclusion needs — full DRC reports, per-net copper geometry, post-fill polygons, renders — and
pulling that into the main conversation both crowds out the gate reasoning and makes the review
harder to audit. Keep the orchestrator holding board identity, the compiled gate, and nothing else
it did not need to read.

## Freeze first, then delegate

Bind the board hash and initialise the immutable staging area before dispatching anything. Every
worker receives the snapshot hash and reads only from that snapshot. A worker whose bound input
hash no longer matches is rejected, not merged.

## Default parallel scopes

Delegate each independent read-only scope that applies to the board under review to a
fresh-context sub-agent when the host supports one (Codex `spawn_agent` with `fork_turns="none"`,
the Claude Code Agent tool); otherwise run it serially without dropping scope:

- per-check evidence collection for a scoped check family: placement, routing quality, zone and
  post-fill measurement, return path, decoupling geometry;
- datasheet and profile compliance lookup for one component or one rule family;
- visual/semantic review over a cropped structured context plus a local render;
- an independent conflict pass that re-derives one already-collected check from a different
  provider.

Partition by check family or by object group, never by "look at the board again". Two workers must
not claim the same `check_id`, except when the second is explicitly dispatched as a conflict pass
and its result is compiled as corroboration.

## What workers may and may not do

Workers return `worker_findings_packet.v1` written to an isolated scratch artifact, and only the
five-field `worker_receipt.v1` in the conversational return. Raw DRC output, per-net geometry
dumps, render bytes, and provider transcripts never appear in a conversational return; they stay in
staging and are cited by path and hash.

Workers must not: modify the board or any file outside their scratch scope; write
`review_inputs.json` or `check_registry.json`; decide a check's `provider_mode`; compute or edit
the gate; publish; or resolve a confirmation.

## The orchestrator stays the sole owner

The orchestrator joins receipts, rejects stale ones, reads only the hash-verified JSON Pointer
slices it needs from a packet index, and performs the authoritative merge into `review_inputs.json`
before running `python3 scripts/pcb_review.py validate` and `publish`. Coverage, evidence qualification, and the
gate remain serial and single-owner. `pcb-review run` core checks stay serial: they own the DRC
run and the snapshot hash assertions. So do the ten board checks and the region triage, which read
the same snapshot and are bound by the same dependency fingerprint; a worker reviewing a triage
region receives the region's render path and slice pointer, never the board graph.

If sub-agents are unavailable or a dispatch fails, run the same scopes serially and record it as
`review_inputs.json` `tooling.delegation = {"mode": "serial", "serial_scopes": [...]}` (the
compiled report carries it). Never silently drop a scope because delegation was unavailable.

Once merged into `review_inputs.json`, a receipt is droppable: keep the packet path and hash and let
the receipt body go with the rest of the history. Record the serial fallback, an empty check family,
and any unresolved conflict in staging first — a fact that lives only in the conversation does not
survive a context reset, and coverage is computed from staging.

## Shared worker runtime

Run `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|read-slice`
and use the schemas under `../sch-generation/references/schemas/`: `worker_dispatch.v1`,
`worker_findings_packet.v1`, `worker_receipt.v1`, `worker_run_record.v1`. Store shared immutable
inputs once by content hash. Every dispatch declares a timezone-aware `deadline_at` and a separate
`failure_packet_path`; after the bounded wait, call `settle` so a missing or invalid packet becomes a
hash-bound `worker_failure_packet.v1` and `worker_run_record.v1` with `status=failed`. A missing runtime
token counter is `null`, never an estimate.
