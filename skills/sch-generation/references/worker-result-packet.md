# Component Worker Result Packet

Use a `worker_dispatch.v1` envelope and `component_decision_packet.v1` result for every early
read-only component, datasheet, package, symbol/footprint-contract, or parameter-confirmation
worker. Their schemas are `schemas/worker_dispatch.v1.schema.json` and
`schemas/component_decision_packet.v1.schema.json`.

Semantic recovery uses this same dispatch, run-record, and receipt lifecycle with
`semantic_recovery_packet.v1`; its anchor partition and scoped-read rules are documented in
`../../sch-semantic-analysis/references/worker-protocol.md`. Do not substitute a semantic packet
for an early component decision packet.

Store a large immutable input such as a PDF, extracted page set, library table, or contract
evidence once in the shared content-addressed store. Give every worker the returned relative path
and SHA-256 instead of copying the file into each worker directory:

```bash
python3 scripts/worker_protocol.py store <source> --artifact-root <shared-worker-root>
```

Create one dispatch per non-overlapping scope. It must set `fork_mode` to `none`, bind an immutable
`snapshot_sha256`, record timezone-aware `started_at` and `deadline_at`, name one input packet by
path and hash, set the result schema/path and `max_bytes`, reserve both a `failure_packet_path` and
`run_record_path`, and cap the conversational return at 1024 bytes or less. Validate it before
spawning:

```bash
python3 scripts/worker_protocol.py validate-dispatch <dispatch.json> \
  --artifact-root <shared-worker-root>
```

Spawn the worker with `fork_turns="none"` and provide only the dispatch path plus the immutable
snapshot SHA, scope ID, input packet reference, output schema/path, and byte limits from that
dispatch. Do not paste the root conversation or shared artifacts into the worker prompt.

After the worker writes its result, close the dispatch:

```bash
python3 scripts/worker_protocol.py receipt <dispatch.json> \
  --artifact-root <shared-worker-root> \
  [--wall-time-ms <n>] [--tool-call-count <n>] \
  [--input-tokens <n>] [--output-tokens <n>] [--cached-tokens <n>]
```

The command validates the result packet, its hashes, dispatch/scope/input binding, and output byte
limit. It writes `worker_run_record.v1` at `run_record_path` and prints only
`worker_receipt.v1`. Validate a received component packet independently when needed:

```bash
python3 scripts/worker_packet.py --packet <packet.json> --artifact-root <isolated-scratch-root>
```

The orchestrator must not wait indefinitely for a dispatch accepted by the launcher. Use the
non-blocking settle command once the bounded wait expires:

```bash
python3 scripts/worker_protocol.py settle <dispatch.json> --artifact-root <shared-worker-root>
```

`settle` returns the normal five-field receipt when a valid result exists. Otherwise it writes a
`worker_failure_packet.v1` at `failure_packet_path`, records `failure.code` and the bounded reason
in `worker_run_record.v1`, and returns a `failed` receipt. Before `deadline_at` it returns an
explicit not-ready error and does not sleep. A worker-reported early failure may use
`python3 scripts/worker_protocol.py fail`; an absent packet is therefore always an explicit, inspectable outcome.

For `component_decision_packet.v1`, `worker_findings_packet.v1` and `dataset_extraction_packet.v1`
(the end-of-run dataset worker: [dataset-extraction.md](dataset-extraction.md)), `max_bytes` is strictly limited
to 4096 bytes; use 2048--4096 bytes for normal non-semantic results and keep larger evidence on disk.
Semantic packets may use the larger semantic limit because they are indexed and read by hash-verified
slices. When several dispatches are active, join them through one bounded wait instead of polling each
receipt from the main agent:

```bash
python3 scripts/worker_protocol.py wait-all <dispatch-a.json> <dispatch-b.json> \
  --artifact-root <shared-worker-root> --timeout-seconds 60
```

This packet is a communication boundary, not a generation artifact and not a substitute for the
authoritative `source_refs.json`, `footprint_assignment.json`, or `parameter_results.json`. A
worker writes raw provider/MCP responses, PDF extracts, candidate tables, and large drafts to an
isolated scratch artifact, writes the compact result packet, and returns only the five-field
receipt; the orchestrator validates it and selectively reads a referenced artifact slice when
needed.

## Binding and contents

- Bind the worker to immutable input artifact **relative paths** and SHA-256 values. A changed
  input hash makes the packet stale and it must be rejected.
- When the packet is produced from `worker_dispatch.v1`, include the dispatch file SHA-256 as
  `dispatch_sha256`. Receipt construction rejects a packet from an older dispatch even when its
  scope and input packet happen to be unchanged.
- Every evidence item supplies the scratch artifact relative path, its SHA-256, and a locator such
  as `page:17`, `section:6.4`, `json:/candidates/2`, or `mcp:resolve_footprints_batch#item-3`.
- Each decision names an exact MPN, a short outcome, confidence, and evidence indexes. Use the
  `failures` array for unresolved, conflicting, missing, or unsupported results.
- Do not place raw PDF text, page renders, MCP responses, base64, HTML, candidate dumps, or
  transcripts in any packet field. `outcome` and `reason` are bounded to 480 characters.

The worker's conversational return contains exactly the compact receipt fields below; the packet
file is the source of details:

```json
{
  "status": "complete",
  "packet_path": "workers/power/result.json",
  "packet_sha256": "sha256:...",
  "finding_count": 8,
  "blocking_count": 0
}
```

The orchestrator checks all input and evidence hashes before merge. It merges only concise decision
fields into shared staging artifacts, carries failures to the confirmation/error path, and must not
paste raw artifacts into its own response or another worker prompt.

For semantic packets, use `python3 scripts/worker_protocol.py read-slice` with the receipt's packet SHA-256 and a
pointer published in the packet's bounded index. The command rejects unindexed pointers, a hash
mismatch, or a selected slice over 4096 bytes.

`worker_run_record.v1` records `fork_mode`, dispatch-to-receipt wall time, artifact bytes, tool-call count, and
input/output/cached token counts. `artifact_bytes` is derived from the result packet plus its unique
referenced evidence artifacts. Metrics that the current agent runtime does not expose remain JSON
`null`; never estimate them or report them as measured values.

## Staleness and escalation

Reject a packet when its scope overlaps another worker, an input/evidence artifact is missing or
hash-mismatched, an evidence locator is absent, or failures are not explicit. Re-dispatch only the
affected scope. For a cross-scope conflict, inspect the smallest cited slice, resolve it serially,
and record any user choice in the confirmation queue.
