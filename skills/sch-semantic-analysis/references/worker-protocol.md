# Semantic Worker Protocol

Semantic recovery reuses sch-generation's `worker_dispatch.v1`, `worker_receipt.v1`, and
`worker_run_record.v1` protocol. Read
[the shared worker protocol](../../sch-generation/references/worker-result-packet.md) before
dispatch. Semantic results use `semantic_recovery_packet.v1`; see its
[public schema](../../sch-generation/references/schemas/semantic_recovery_packet.v1.schema.json).

## Scale-aware partitioning

For a single-page design with fewer than 30 components, at most one interface, and no complex
power tree, create one `semantic.scope.all` worker. For multi-page, multi-interface, or complex
power designs, create one worker scope per recovered top-level `anchor_object_ref`; never create
separate blocks, interfaces, decoupling, or guidance workers over the same anchor. The anchor
worker owns all applicable semantic result kinds for its bounded object set. Use the deterministic
planner:

```bash
python3 scripts/semantic_partition.py plan-workers \
  --recovery <semantic-block-recovery.json> \
  --objects <object-refs-or-items.json> \
  --gap-scope <compiler-gap-scope> [--gap-scope <compiler-gap-scope> ...] \
  [--analysis-mode generated_compile]
```

### Generated-mode serial route

In a generated run the orchestrator already owns the full design intent, and `derive-blocks`
compiles blocks, rigid scopes and decoupling relations deterministically. Pass the handoff's
`--analysis-mode generated_compile`. For a single-page design with fewer than 60 components the
plan's `scale.mode` is `serial_orchestrator`: `partitions` is empty and `serial_scopes` lists the
same anchor scopes. Do not dispatch workers. Recover each listed gap yourself, then record it with
`semantic_bundle.py close-scopes --scope <scope> --recovered-serially`, which adds the scope to
`coverage.recovered_serially`. Above the threshold, or in an imported run, the worker rules below
apply unchanged.

Typical ownership is:

- `J1` / external-interface connector: USB-C, CC, connector-owned protection/ESD, interface
  endpoints, and USB placement/routing guidance. Protection may name the downstream MCU endpoint,
  but remains connector-owned.
- `U3` / LDO or power converter: regulator block, input/output capacitors, served rails, and power
  placement guidance.
- `U1` / MCU, SoC, IC, or module: local decoupling, reset/boot/strap functions, internal/native
  peripheral roles, module antenna facts, and device placement guidance. An external connector
  interface remains owned by its connector anchor.

An object that cannot be uniquely owned is a `boundary_object_ref` or `shared_boundary` finding;
workers must not duplicate or silently claim it. The serial orchestrator resolves the smallest
cited cross-anchor slice and preserves unresolved conflicts as coverage gaps.
Any `unplanned_anchors` entry is a dispatch blocker; close its object binding or duplicate-anchor
error before launching workers.

## Dispatch and return

Store the immutable collected evidence/input packet once by content hash with the shared
`python3 ../sch-generation/scripts/worker_protocol.py store` command. Explicitly call `spawn_agent` (or the available sub-agent
launcher) for each planned anchor scope rather than recovering semantics in the main conversation;
the only exception is a `serial_orchestrator` plan. Each dispatch must:

- use `fork_mode: "none"`, and the launcher must use `fork_turns="none"`;
- bind the frozen schematic `snapshot_sha256` and the shared input packet path/hash;
- use the non-overlapping planner scope (`semantic.scope.all` for small designs or
  `semantic.anchor.<object-ref>` for scaled designs);
- bind a timezone-aware `deadline_at` and reserve `failure_packet_path` in addition to the result
  and run-record paths;
- set `output_packet.schema_version` to `semantic_recovery_packet.v1`;
- reserve a unique `run_record_path`;
- set `conversational_return.max_bytes` to at most `1024`.

The worker writes its complete packet to `output_packet.path` and returns no analysis prose. Close
every dispatch with the shared `python3 ../sch-generation/scripts/worker_protocol.py receipt` command, supplying runtime token
counters when available. After the bounded wait, call `python3 ../sch-generation/scripts/worker_protocol.py settle`; it writes a
hash-bound failure packet and run record instead of leaving a successful-looking dispatch open.
This always persists a run record; unavailable input/output/cached token counters remain `null`, so
they cannot support a token-saving claim.

When more than one dispatch exists, use `python3 ../sch-generation/scripts/worker_protocol.py wait-all` once to
join the group. The caller receives one aggregate status and any pending paths; it must not poll
each receipt independently. The Runner performs snapshot freshness once and announces
`snapshot freshness already passed` in the packet; semantic workers do not repeat that check.

The conversational return is only the five-field `worker_receipt.v1`:

```json
{"status":"complete","packet_path":"workers/J1/result.json","packet_sha256":"sha256:...","finding_count":4,"blocking_count":0}
```

## Indexed packet consumption

Each semantic result packet contains one compact `index` of at most 4096 serialized bytes. Every
entry identifies one complete result-kind slice such as `/results/interfaces`, or one bounded item
such as `/results/pcb_guidance/2`; unindexed fields are not readable through the protocol. Every
published result must be reachable either through its whole collection or through indexed items.
Inspect the index first, then read only the slice needed for a merge, conflict, blocker, or
confirmation:

```bash
python3 ../sch-generation/scripts/worker_protocol.py read-slice \
  <packet-path> --sha256 <receipt-packet-sha256> --pointer /index --max-bytes 4096

python3 ../sch-generation/scripts/worker_protocol.py read-slice \
  <packet-path> --sha256 <receipt-packet-sha256> \
  --pointer /results/interfaces --max-bytes 4096
```

The reader verifies the receipt hash, accepts only indexed RFC 6901 JSON Pointers, and refuses a
selected slice larger than 4096 bytes. Do not read or paste the entire packet into the main
conversation. Large provider responses, graph dumps, guidance drafts, and evidence remain in
hash-bound artifacts referenced by locators.

Once a result is merged, the receipt is droppable: keep the packet path and hash and let the receipt
body go with the rest of the conversation, since the packet and `worker_run_record.v1` are the
durable record. Persist a gap, an unresolved conflict, or a scope recovered serially in staging
before that point; a fact that lives only in the conversation does not survive a context reset.
