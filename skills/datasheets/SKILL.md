---
name: datasheets
description: Extract structured specifications from electronic component datasheet PDFs — pinouts, electrical characteristics, peripherals, topology, and features. Persist extractions in the global component library and expose project-local symlinks; sch-generation reads them for placement evidence, power roles and board specs. Use this skill whenever the user asks to extract, verify, or read specs from a component datasheet, or when a review mentions datasheet coverage, extraction quality, or per-MPN specifications. Also triggers on "extract this datasheet", "what are the specs for MPN X", "verify datasheet extraction", or "check pin functions for part Y".
---

# Datasheets Skill

## Purpose

Extract structured, machine-readable specifications from component datasheet PDFs and make them available to sch-generation and PCB placement. Source PDFs and all derived assets live in the configured global component library (`~/.kicad-auto/library`); a project holds only its manifest and symlinks, never a second extraction payload.

No PDF downloading: source PDFs are supplied by the user or already held in the global library.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## References

- `references/field-extraction-guide.md` — read when choosing PDF pages and locating each field
  (vendor section names, traps, placement/RF evidence).
- `references/extraction-schema.md` — read when writing the extraction JSON (every field, the
  `pcb_placement_requirements` object, provenance and the revision rule).
- `references/quality-scoring.md` — read when a score is low and you need to know what to fix.
- `references/consumer-api.md` — read when consuming an extraction from code (`datasheet_features.py`
  helpers, the None contract, the quality gate).
- `references/design-rule-files.md` — read when a rule file is to be written, and for the
  `design_rules.py` commands.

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

Never construct an extraction file name or test for a file by hand: run
`scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>`, which prints the path and
exits 2 when consumers would not accept the extraction (missing, stale, or below the minimum
score, named in `reason`).

## Scripts

Command-line entry points (each prints one JSON object; `--help` documents the arguments):

- `scripts/datasheet_extract.py` — the only supported writer of extractions:
  ```bash
  python3 scripts/datasheet_extract.py score --extraction <extraction.json> [--expected-pin-count N]
  python3 scripts/datasheet_extract.py publish --project-root <root> --mpn <MPN> \
    --extraction <extraction.json> [--source-pdf <datasheet.pdf>] [--expected-pin-count N]
  python3 scripts/datasheet_extract.py locate --project-root <root> --mpn <MPN>
  ```
- `scripts/design_rules.py` — the shipped design rules: read them for chosen parts (`brief`), judge a
  schematic (`check`), check a new rule file (`validate`)

Every script runs under the `kicad-auto-mcp` uv environment; started with a system `python3` it
re-executes itself under `uv run --frozen`, so `uv` must be on `PATH`.

## Extraction workflow

1. Call the shared exact-MPN resolver used by sch-generation, then resolve the global chain:
   structured JSON, cached text, cached images, original PDF. The resolver materializes only
   symlinks/manifests under `.kicad-auto/`, plus the real-file export of public originals into
   `sources/`; it never creates a second payload cache.
2. On cache miss / stale / low score: read selected PDF pages and extract structured data.
   Placement geometry stays in footprint-local coordinates; never emit final board coordinates.
3. Write the extraction JSON to a scratch file and run `datasheet_extract.py publish`. Below the
   threshold or with validation issues, fix the reported issues and publish again; never write
   into `.kicad-auto/datasheets/extracted/` directly.
4. Consumers query via `datasheet_features.py` (`references/consumer-api.md`).

Every power-related pin states its `pins[].power_role` with page and exact-MPN evidence; for
power-tree consumers that role and the evidence-backed source/sink facts are authoritative. A
missing or conflicting role is a blocking fact for a confirmed rail; do not let PCB placement or
routing infer it from net names or voltages. For sensor modules, resolve the module MPN and adapter
pinout before treating a `3V3` pin as an output.

## Design rules

What a part needs around it is kept as reusable rule files, not re-derived per design. Before reading a
datasheet for that purpose, run `design_rules.py brief --part <MPN>`: use the conditions it returns
with their citations, and read the PDF only for a part in `without_rules` or for what the answer leaves
open. When the user asks to add a part to the shared rules, follow `references/design-rule-files.md`.
Rules are conditions, not circuit templates; concrete pins, values and parts are still resolved from
this run's evidence.

## When to trigger this skill

- **Immediately after source PDFs are added to a project.** Without an extraction, sch-generation has no sourced placement requirements or power-pin roles for that MPN.
- **Before sch-generation or PCB placement on a project** where datasheets are present but `.kicad-auto/datasheets/extracted/` is empty — nothing downstream produces the extractions itself.
- **When a user asks for pin verification** ("verify U1 pin names match datasheet") — this skill's cached extraction is the authoritative source.
