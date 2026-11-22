# SCH review contracts

[中文](README.zh-CN.md)

This directory holds the executable contracts of `sch review`;
`skills/sch-review/references/report-schema.md` is the prose description of the same contract, and
where fields differ, the schemas in this directory win.

- `schemas/sch_review_check_registry.v1.schema.json`: the required check registry.

## Gate integrity

`required_checks` are owned by `check_registry.json` and are not decided by an agent-written
`review_inputs.json`; `gate_result.registry_hash` records that registry's hash. A check result with
`provider_mode="qualified"` counts toward coverage only when `coverage_claims` contains that check id,
its `evidence_refs` point at an artifact that really exists in staging, and its `artifact_hash` matches
that file's current hash.

## Interface with pcb generation

`gate_result.sch2pcb_allowed` is the only field the PCB side accepts:
`create_pcb_generation_workspace_from_manual_update` requires `status="pass"`, `sch2pcb_allowed=true`,
`required_check_coverage=1.0`, and that the review is still valid for the current `.kicad_sch`: either
`gate_result.input_hashes.schematic` equals the current file hash, or the semantic review still applies and any affected deterministic checks pass. See `../pcb-generation/adapter-contract.md` for details.

## Schematic projection

When publishing a review, `review_bundle.py` writes `schematic_projection.json`
(`schematic_projection.v1`) into the review directory, and its hash is recorded in
`gate_result.input_hashes.schematic_projection`. The projection is based on the netlist KiCad exports
and is split into layers: `connectivity` (which pins are connected, no-connects, PWR_FLAG, without net
names), `net_naming` (the net name and netclass of each connected set), `parts` (all component fields,
library parts and pin types keyed by symbol UUID), and `presentation` (symbol poses, wires, labels,
junctions, no-connect positions). Only content recording the export environment is stripped from the
netlist (the design header, library file paths, format version, net codes, the `Sheetfile`
property); each check compares its declared fields. Structural content binds all checks. When KiCad cannot export a
netlist, no projection is written, and the PCB side accepts only a byte-identical schematic.
