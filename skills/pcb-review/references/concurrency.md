# PCB Review Concurrency

Delegation rules (freeze first, worker prohibitions, orchestrator ownership, serial fallback) are
in SKILL.md §Delegation. Every worker receives the snapshot hash and reads only from that snapshot.

## Default parallel scopes

Delegate each independent read-only scope that applies to the board under review to a
fresh-context sub-agent (Codex `spawn_agent` with `fork_turns="none"`, the Claude Code Agent
tool):

- per-check evidence collection for a scoped check family: placement, routing quality, zone and
  post-fill measurement, return path, decoupling geometry;
- datasheet and profile compliance lookup for one component or one rule family;
- visual/semantic review over a cropped structured context plus a local render;
- an independent conflict pass that re-derives one already-collected check from a different
  provider.

Partition by check family or by object group, never by "look at the board again". Two workers must
not claim the same `check_id`, except when the second is explicitly dispatched as a conflict pass
and its result is compiled as corroboration.

## Serial work

The orchestrator reads only the hash-verified JSON Pointer slices it needs from a packet index and
performs the authoritative merge into `review_inputs.json` before `validate` and `publish`.
`pcb-review run` core checks stay serial: they own the DRC run and the snapshot hash assertions.
So do the eleven board checks and the region triage, bound by the same dependency fingerprint; a
worker reviewing a triage region receives the region's render path and slice pointer, never the
board graph.

## Shared worker runtime

Run `python3 ../sch-generation/scripts/worker_protocol.py store|validate-dispatch|receipt|settle|read-slice`
and use the schemas under `../sch-generation/references/schemas/`: `worker_dispatch.v1`,
`worker_findings_packet.v1`, `worker_receipt.v1`, `worker_run_record.v1`. Store shared immutable
inputs once by content hash. Every dispatch declares a timezone-aware `deadline_at` and a separate
`failure_packet_path`; after the bounded wait, call `settle` so a missing or invalid packet becomes a
hash-bound `worker_failure_packet.v1` and `worker_run_record.v1` with `status=failed`. A missing runtime
token counter is `null`, never an estimate.
