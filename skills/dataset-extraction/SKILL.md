---
name: dataset-extraction
description: Extract a finished or blocked kicad-auto generation run into the content-addressed dataset store (~/.kicad-auto/datasets) as whole_board, local, decision and failure cases — a read-only worker drafts the cases, the orchestrator validates and ingests them, and dataset_store.py restores a case into a re-runnable layout. Use at the end of every sch-generation and pcb-generation run, blocked or rejected runs included, or when restoring a stored case.
---

# Dataset Extraction

Every sch-generation and pcb-generation run ends by adding its cases to the dataset store
(`~/.kicad-auto/datasets`, or `$KICAD_AUTO_DATASET_ROOT`). It is not a workflow phase of either
skill: the schematic side runs it after `immutable_publish` and `--export-reports`, the PCB side
after `publish_pcb_generation_bundle` (or the final checkpoint of a candidate-only run), and both
before their final message. A blocked or rejected run is extracted too, as a `failure` case.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## Workflow

1. Dispatch one read-only worker through `../sch-generation/scripts/worker_protocol.py` with
   `output_packet.schema_version = "dataset_extraction_packet.v1"`. Its inputs are paths and
   hashes only (the run's design files, the plan/semantic/review artifacts it should read, the
   evaluator receipts). It writes case drafts to scratch in the shape of
   [case-draft.md](references/case-draft.md) and returns the packet:
   `{schema_version, packet_id, dispatch_sha256, scope, input_artifacts, status,
   case_drafts: [{path, sha256}], blockers}`, where
   `packet_id` is the dispatch's `dispatch_id`, `scope` its `scope_id`, and `input_artifacts`
   lists the dispatched input packet among the refs it read. Before returning, the worker runs
   `python3 ../sch-generation/scripts/dataset_extraction_packet.py <packet> <artifact-root>` and
   fixes every error it lists.
2. The orchestrator settles the dispatch with `worker_protocol.py settle`, which validates the
   packet and every draft it points to against `dataset_case.v1`.
3. The orchestrator stores each draft (the only writer):
   `python3 scripts/dataset_store.py ingest --draft <draft>`.

## Hard rules

- The worker never writes the dataset; ingest belongs to the orchestrator alone.
- A failure case records its `failure_reason` and is never a quality label; `adjudicated_labels`
  stays `[]`.
- A case is complete only when `python3 scripts/dataset_store.py restore --case <id> --out <new dir>`
  re-runs it from that directory alone ([case-draft.md](references/case-draft.md#restore)).
