---
name: datasheets
description: Extract structured specifications from electronic component datasheet PDFs — pinouts, electrical characteristics, peripherals, topology, and features. Persist extractions in the global component library and expose project-local symlinks; sch-generation reads them for placement evidence, power roles and board specs. Use this skill whenever the user asks to extract, verify, or read specs from a component datasheet, or when a review mentions datasheet coverage, extraction quality, or per-MPN specifications. Also triggers on "extract this datasheet", "what are the specs for MPN X", "verify datasheet extraction", or "check pin functions for part Y".
---

# Datasheets Skill

## Purpose

Extract structured, machine-readable specifications from component datasheet PDFs and make them available to sch-generation and PCB placement. Source PDFs and all derived assets live in the configured global component library; legacy project paths are compatibility symlinks, not storage owners.

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file—including `kicad-auto-mcp` source and this skill's `scripts/`—to discover or
reconstruct an API schema, payload, behavior, default, error semantic, capability, workflow order,
or requirement. Treat a documented Python script path as an executable public entry point, not as
API documentation.

Use only this skill and its linked workflow/reference/schema documents, runtime-exposed MCP tool
descriptions and input schemas, capability registries, and documented CLI help/structured output.
If those public surfaces are missing or contradictory, stop and report the MCP/API/documentation
gap; do not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation, and do not treat unexposed behavior found there
as a workflow contract.

## Scope

This skill owns:
- **Extraction schema** — the canonical JSON structure for per-MPN specs, including optional sourced PCB placement semantics. Versioned via `EXTRACTION_VERSION` in `scripts/datasheet_extract_cache.py`.
- **Power-role evidence** — every power-related pin must state whether it is a supply input,
  regulator/converter output, passive power connection, or bidirectional/unknown, with the page
  and exact-MPN evidence needed to build `power_tree.v1`. A voltage value or pin name is not
  direction evidence.
- **PDF page selection** — how to pick the pages most likely to contain pinouts, e-chars, applications, SPICE models, physical dimensions, land patterns, and RF/module placement guidance (`references/field-extraction-guide.md`).
- **Quality scoring** — weighted rubric (pin coverage, voltage ratings, application info, electrical chars, SPICE specs, and optional placement evidence quality).
- **Consumer API** — helpers in `scripts/datasheet_features.py` that sch-generation imports: `get_pcb_placement_requirements`, `pcb_placement_availability`, `extraction_coverage`, `is_extraction_available`.
- **Component fact store** — condition-keyed, incrementally accumulated per-MPN design-intent facts and page hints, via `scripts/component_facts.py`. Separate from extraction: freshness is per predicate, not per file.

## Non-goals

- **No PDF downloading.** Source PDFs are supplied by the user or already held in the global library.
- **Global ownership with project references.** Successful extractions are published directly to
  the configured `~/.kicad-auto/library` store. A project keeps its manifest and a symlink at the
  conventional extraction filename under machine-local `.kicad-auto/`; it does not own a second
  extraction payload.
- **Permanent PDF fallback assets.** The original PDF, per-page layout text, page PNGs, embedded
  images, and PDF metadata are retained globally. Consumers fall back from structured JSON to text,
  images, and finally the original PDF.

## Cache location

```
<project>/
  design.kicad_sch
  sources/
    TPS61023DRLR.pdf        # committed real-file export of a public original (export_project_sources)
  .kicad-auto/datasheets/   # machine-local, never committed
    extracted/
      manifest.json                # extraction manifest: MPN -> file
      TPS61023DRLR_a1b2c3.json     # symlink to the global structured extraction
```

The file name is the MPN sanitized to `[A-Za-z0-9_]` plus a 6-character hash of the raw MPN, so
there is no `<MPN>.json`. Never construct the name or test for a file by hand: run
`scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>`, which prints the path and
exits 2 when consumers would not accept the extraction (missing, stale, or below the minimum
score, named in `reason`).

## Reference guides

- `references/extraction-schema.md` — canonical schema, every field defined
- `references/field-extraction-guide.md` — how to find each field in datasheets from common vendors (TI, ST, NXP, Espressif, Microchip)
- `references/quality-scoring.md` — rubric details, score thresholds
- `references/consumer-api.md` — the consumer helpers and direct cache access
- `references/component-fact-store.md` — condition-keyed fact/page-hint schema, query classification, and the advisory-only reuse rule

## Scripts

Command-line entry points (each prints one JSON object; `--help` documents the arguments):

- `scripts/datasheet_extract.py` — the only supported writer of extractions:
  ```bash
  python3 scripts/datasheet_extract.py score --extraction <extraction.json> [--expected-pin-count N]
  python3 scripts/datasheet_extract.py publish --project-root <root> --mpn <MPN> \
    --extraction <extraction.json> [--source-pdf <datasheet.pdf>] [--expected-pin-count N]
  python3 scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>
  ```
  `score` validates and scores without writing. `publish` validates, scores, stamps
  `extraction_metadata.extraction_score`/`score_breakdown` and, only when the score is at least
  6.0 and validation is clean, publishes to the global library and links the project manifest
  entry; otherwise it prints the issues and exits 2. Its `"mpn"` must equal `--mpn`.
  `--source-pdf` records the PDF's SHA-256 as `extraction_metadata.source_pdf_hash`.
- `scripts/component_facts.py` — condition-keyed component fact store and page hints

Every script runs under the `kicad-auto-mcp` uv environment. Invoked with an interpreter that
lacks its dependencies (a system `python3`), it re-executes itself once with
`uv run --frozen --project <kicad-auto>/kicad-auto-mcp python ...`, keeping the working directory,
so `uv` must be on `PATH`.

Library modules (imported by `datasheet_extract.py` and sch-generation scripts; not called directly):

- `scripts/datasheet_extract_cache.py` — cache manager, resolver, indexer
- `scripts/datasheet_score.py` — extraction quality scoring
- `scripts/datasheet_features.py` — consumer helpers

## Extraction workflow

1. The user or sch-generation requests extraction.
2. This skill calls the shared exact-MPN resolver used by sch-generation, then resolves the global
   chain: structured JSON, cached text, cached images, original PDF. The resolver materializes only
   symlinks/manifests under `.kicad-auto/`, plus the real-file export of public originals into
   `sources/`; it never creates a second payload cache.
3. On cache miss / stale / low score: the extractor reads selected PDF pages and extracts structured data. Placement geometry stays in footprint-local coordinates; the extractor never emits final board coordinates.
4. Write the extraction JSON to a scratch file and run `datasheet_extract.py publish`. It scores
   it and, if the score is ≥ 6.0 and validation is clean, writes it to the global library and
   materializes the project cache filename as a symlink. Below the threshold, fix the reported
   issues and publish again; never write into `.kicad-auto/datasheets/extracted/` directly.
5. Consumers query via `datasheet_features.py`.

For power-tree consumers, `pins[].power_role` and the evidence-backed source/sink facts are
authoritative. A missing or conflicting role is a blocking fact for a confirmed rail; do not let
PCB placement or routing infer it from net names. This is especially important for sensor modules:
the module MPN and adapter pinout must be resolved before treating a `3V3` pin as an output.

## Fact-store workflow

Run this alongside extraction, not instead of it. The fact store records what was understood for a
specific usage so the next design with a similar usage does not re-derive it from scratch.

1. Before reading a datasheet, declare this design's usage conditions and query the store:
   `component_facts.py query --mpn <MPN> --condition <c>... --predicate <p>... --source-hash sha256:<hex>`.
   Always pass `--source-hash` — without it the store cannot check its facts against the document
   you actually hold, and it will return them as reading hints instead of evidence.
2. On a clean hit (`evidence_eligible: true`) use the returned facts directly. Do not re-open the
   original PDF or page images for what the store already answered.
3. For anything in `gaps`, read the pages in `page_hints` first, then the pages the page selection
   in `references/field-extraction-guide.md` points to. `unlocked_by_conditions` names conditions
   the store knows about that this design did not declare.
4. **While those pages are open, re-check any `reverification_targets` entry whose `pdf_page` is
   among them** and report the outcome with `component_facts.py verify`. This costs nothing extra
   and is the only thing keeping the store honest, so do not skip it. Confirmations stamp the fact;
   a contradiction revokes it and you then record the corrected fact.
5. Record what this run actually needed, plus the pages that answered it. Record only what was
   understood for this run — do not read the whole datasheet to pre-populate the store for
   hypothetical future designs. Use `network` for multi-terminal structures rather than flattening
   them into prose, and when you read a value out of the extraction's `application_circuit`, record
   the equivalent fact for the usage at hand: a fact takes precedence over `application_circuit`.
6. Treat `needs_confirmation`, `stale`, and `conflicts` as work to redo, not as answers. Route
   `conflicts` to the confirmation queue; never pick a side.

Facts supply pin-level constraints with provenance. They are not chip-specific circuit templates;
concrete pins, values, and parts are still resolved from this run's evidence.

## When to trigger this skill

- **Immediately after source PDFs are added to a project.** Without an extraction, sch-generation has no sourced placement requirements or power-pin roles for that MPN.
- **Before sch-generation or PCB placement on a project** where datasheets are present but `.kicad-auto/datasheets/extracted/` is empty — nothing downstream produces the extractions itself.
- **When a user asks for pin verification** ("verify U1 pin names match datasheet") — this skill's cached extraction is the authoritative source.
