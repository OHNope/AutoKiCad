# PCB Review Report Contract

`python3 scripts/pcb_review.py validate` compiles `pcb_review.json`. Providers and agents write only staging
artifacts and `review_inputs.json`; they must not hand-author the gate. The executable contract is
`../../../docs/contracts/pcb-review/schemas/pcb_review.v1.schema.json`; this document explains it.

The compiler enforces that boundary rather than trusting it:

- The required-check list comes from `check_registry.json`
  (`pcb_review_check_registry.v2`: `required_checks`, a list of check ids the review policy owns,
  and `dependencies`, the fingerprint bound at `init`), never from `review_inputs.json`. A v1
  registry is rejected. Declaring a required check the
  registry does not own is a validation error, and `gate_result.registry_hash` records the registry.
- A `provider_mode: "qualified"` result covers its check only when every `evidence_refs` entry
  resolves to a file inside staging and `artifact_hash` matches that file's current hash. A
  hand-written result with no real artifact stays uncovered and the gate fails.

## Gate-owned fields

```json
{
  "schema_version": "pcb_review.v1",
  "project": {"board_path": "", "project_path": "", "review_id": "", "reviewed_at": ""},
  "gate_result": {
    "status": "pass | fail | needs_user | unsupported | stale",
    "release_allowed": false,
    "generation_iteration_allowed": true,
    "reasons": [],
    "input_hashes": {},
    "dependencies": {"schema_version": "pcb_review_dependencies.v1",
                     "inputs": {"board": "", "design_rules": "", "semantic_handoff": "",
                                "signal_paths": "", "stackup": ""},
                     "policy": "", "fingerprint": ""},
    "required_check_coverage": 0.0
  },
  "drc": {"clean": false, "error_count": 0, "warning_count": 0, "footprint_intrinsic_count": 0,
          "schematic_parity_count": 0, "by_type": [], "summary": {}, "raw_report_ref": null},
  "pcb_graph": {"schema_version": "pcb_graph.v1", "counts": {}, "artifact_ref": "pcb_graph.json"},
  "triage": {"artifact_ref": "pcb_review_triage.json", "route_quality": "read | unavailable",
             "top_regions": [], "overview": {}, "reported_regions": 0,
             "board_level_findings": 0},
  "required_checks": [],
  "check_results": [],
  "review_items": [],
  "repair_intents": [],
  "provider_results": [],
  "open_confirmations": [],
  "unsupported_features": [],
  "residual_risks": []
}
```

`gate_result.release_allowed` is the only field that grants release, and
`gate_result.input_hashes.board` is the reviewed-board binding that PCB generation publication
checks against its candidate hash. Never publish a bundle whose board hash was not compiled from
the reviewed snapshot. When a schematic is bound, `input_hashes.schematic` is the root schematic
and `input_hashes.schematic_hierarchy` covers it with every sub-sheet; `tooling.schematic_parity`
names the binding source (`workspace_input_closure`, `board_sibling`, `explicit` or `none`).
`tooling.delegation` records how the scoped work ran: `{"mode": "parallel" | "serial" |
"unrecorded", "serial_scopes": []}` (`init` writes `unrecorded`; any other shape fails validation).

`gate_result.dependencies` binds everything the review read: the board, the design rules (the
canonical digest of the sibling `.kicad_pro`'s `net_settings` and `board.design_settings` plus the
sibling `.kicad_dru` file hash), the semantic handoff, its `signal_paths` and the stackup (`"none"`
for a semantic input a board-only entry legitimately lacks), plus the review policy digest
(required checks, each check's version and thresholds, signal-class weights, triage policy).
`init` records it, `run` and `validate`/`publish` recompute it and compile `stale` on any drift,
and PCB publication refuses a candidate whose current fingerprint differs (`review_stale`, with
the drifted kinds). So a rule write, a changed `signal_paths` or a policy upgrade stales a review
whose board hash still matches. Its inputs are also copied into `input_hashes`;
`input_hashes.project` stays the raw project file hash for audit only (KiCad rewrites `meta` on
open, so it is not a binding).

`triage` summarizes `pcb_review_triage.json`: the top regions (blockers first, then by score) with
their staging-relative render paths, the count of the regions only reported, and the count of
board-level findings. Ranking never changes a check status or the gate.

## Check result

Required fields are `check_id`, `status`, `level`, `reason`, `provider`, `provider_mode`,
`provider_version`, `evidence_level`, `artifact_hash`, `coverage_claims`, and `evidence_refs`.
Status is one of four:

| status | when | gate |
|---|---|---|
| `pass` | computed and within threshold | satisfies |
| `fail` | computed and over threshold | blocks at `level: must`; reported at `should` |
| `unknown` | should be computed but cannot (input missing, reference undecidable, path unresolvable, a provider error, conflict or stale input) | blocks at `must`; reported and ranked at `should` |
| `not_applicable` | the board legitimately lacks the input (a board-only entry has no semantic handoff or schematic) | satisfies; `reason` is required |

`level` is `must`, `should` or `null` (on `pass`/`not_applicable`); a check that cannot run at
all is `unknown` at `must`. Only qualified results cover a required check; any other status is a
validation error.

## Review item

Use object scope `board`, `footprint`, `pad`, `net`, `track`, `segment`, `via`, `zone`, `keepout`,
or `rule`. Preserve rule ID, objects, positions, layers, nets, raw evidence refs, render refs,
confidence, blocking level, waiver policy, and suggested action. Blocking levels are
`blocks_generation`, `blocks_release`, or `non_blocking`.

Optional `maps_to` lists the registered routing factor IDs a finding can be acted on through, for
example `["turn_cost_90", "metric_weight_right_angle_count"]` for a right-angle bend. Populate it
whenever the finding has an executable factor so generation can turn the reason into a strategy or
repair change; omit it when no registered factor applies. Read the authoritative ID list from
`pcb_routing_style_registry`; an invented ID has no execution path.

Every unresolved error-severity DRC violation (a missing severity counts as error) and every
unconnected item is `must` and `blocks_release`; `drc.clean` is false exactly when one exists.
The exception is an error-severity violation whose every cited item belongs to one footprint
(its malformed courtyard, its pad against its own NPTH hole, its own undersized drills, a gap
between two of its pads): generation moves footprints only whole, so the defect came with the
input footprint. Ownership is decided by the cited KiCad uuids against the board's footprint index
(`drc.footprint_owners.json` beside the raw report), never by KiCad's English descriptions; a cited
uuid the index does not hold keeps the finding blocking. It counts in `drc.footprint_intrinsic_count` (`by_type` severity
`footprint_intrinsic`), not in `error_count`, and compiles to one
`pcb.drc.footprint_intrinsic.<ref>.<type>` item: `should`, `non_blocking`, category
`library_footprint`, plus one `residual_risks` line listing them. Unconnected items are never
intrinsic. The MCP post-publication DRC gate and workspace DRC deltas apply the same rule
(`footprint_intrinsic_count`). Warning-severity findings compile to one `non_blocking` item per type (`pcb.drc.warning.<type>`)
with counts, object samples and every raw ref; they never block release.

`pcb.placement.pin_field_escape` gives every 3+-row pad array one
`pcb.placement.pin_field_escape.<ref>` item: `non_blocking` (plus a `residual_risks` entry) when
the user's `confirm_pcb_pin_field_escape` acceptance still matches the footprint, otherwise
`must`/`blocks_release` with `suggested_fix_kind: "user_confirmation"` and `waiver_allowed: false`.

Schematic parity entries are not DRC errors or warnings: `drc.error_count`, `warning_count` and
`by_type` leave them out and `drc.schematic_parity_count` counts them, so `drc.clean` describes
layout rules only. They belong to `pcb.schematic.parity` and compile to one
`pcb.schematic.parity.<type>.<digest>` item each, with `evidence.kicad_severity` kept. Whatever that
severity, `missing_footprint`, `extra_footprint`, `duplicate_footprints`, `net_conflict`,
`footprint_symbol_mismatch` (footprint, value, DNP, exclude-from-BOM) and any unlisted type are
`must`/`blocks_release`; `footprint_symbol_field_mismatch` and `footprint_filters_mismatch` follow
their severity, so a `warning` stays `should`/`non_blocking`. A parity check without evidence adds
`pcb.schematic.parity.unavailable` (no schematic bound, `non_blocking`), or `.stale`, `.error` or
`.ignored_rules` (the project's rule severities `ignore` a blocking type; all `blocks_release`). Set `blocks_generation` only when
continuing automated generation would be unsafe or meaningless, such as stale/ambiguous board
identity or an unsupported mutation target. A normal routing DRC failure may still allow another
generation/repair iteration.

## Repair intent

```json
{
  "repair_id": "repair.pcb.reroute.net-usb-dp",
  "status": "suggested | dry_run | applied | rejected | blocked",
  "risk_level": "low | medium | high | critical",
  "source_review_ids": [],
  "scope": "zone | segment | net | local_placement | global_layout | manual",
  "targets": [],
  "operation": "zone_repair | reroute | merge_collinear_tracks | add_return_via | move_footprint | adjust_rule | manual",
  "parameters": {},
  "requires_user_confirmation": false,
  "requires_recheck": ["pcb.drc.clean"],
  "blocked_reason": null
}
```

The MVP only emits suggestions. Footprint replacement, locked-object movement, waiver, rule
relaxation, or high-risk electrical changes require confirmation.

No MCP tool consumes this artifact yet; PCB generation translates it by hand. The binding
`scope`/`operation` to generation-tool mapping, and the freshness and object-rebinding rules that
translation must satisfy, live in `../../../docs/contracts/pcb-review/README.md`.
