# Canonical artifact examples

These are the only artifact files to copy a shape from. `tests/test_canonical_examples.py` keeps
them passing `bundle.py validate-artifact` and, for the connectivity contract, the same validator
`prepare_connectivity_contract` runs, against a 5 V → 3.3 V LDO circuit (J1 in, U1 LDO, C1/C2,
J2 out, U1 pin 4 NC).

| File | Stage | Notes |
| --- | --- | --- |
| `project_spec.json` | 1–2 | Typed fields; `items` stays `[]`; core parts only in `core_parts`. |
| `connectivity_contract.json` | 4 | Includes `power_tree.v1`, PWR_FLAGs and `direct_local_wires`. `devices[kind=ldo].pins` must use the role keys `IN`, `OUT`, `GND`, `EN`; the schema's `device` description lists every kind the validator knows (`ldo`, `tvs`, `can_interface`) and what any other kind gets. |

Do not hand-write these; run their producer and validate the result:

- `source_refs.json`: `source_store.py add|batch|ingest-private`.
- `footprint_assignment.json`: `build_footprint_assignment` (MCP; `bundle.py assign-footprint`
  outside an active workflow), never a copied item list. Object IDs are `object.<Reference>`.
- `placement_analysis_evidence.json`: `placement_evidence.py collect`.
- `topology_spec.json`: `build_topology_write_receipt` writes it from the applied snapshot and
  binds it.

Never use another project's staging directory, an unpublished `gen-*` bundle, or an earlier run's
artifacts as a template, even from the same repository: an artifact that has not passed
`bundle.py finalize-and-publish` may carry a shape the current gates reject. A published bundle
under `.kicad-auto/generations/gen-<id>/` is valid only for the code version that published it;
prefer these examples plus `bundle.py schema --artifact <kind>`.
