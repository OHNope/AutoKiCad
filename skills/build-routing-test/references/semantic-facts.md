# facts.json — the board-specific input to the build scripts

`facts.json` is the routing-test-specific projection produced after `$sch-semantic-analysis` has
collected and published the immutable schematic semantic handoff. `scripts/build_semantic.py`
does not create a replacement semantic manifest: it validates/publishes that handoff and writes
`inputs/semantic-handoff-closure.json`. `scripts/build_manifest.py` then records its hash. It is a
**working file** — put it at the template root as `facts.json` while building, and delete it before
shipping the template (or keep it in a `.gitignore`-style scratch location; the template's root
should hold only the immutable artifacts).

## Shape

```json
{
  "template_id": "routing-test-<board>",
  "board_basename": "C06R_ControlBoardv1.01",
  "analysis_id": "sem-<board>-<schematic-sha8>",
  "schematic_sha256": "sha256:<64 hex>",
  "semantic_staging_path": ".kicad-auto/semantic-staging/sem-<board>-<schematic-sha8>",
  "required_service_relation_ids": ["relation.C5_to_ICM20948"],
  "entry_board_sha256": "sha256:<64 hex of the stripped entry board>",
  "created_at": "2026-08-11",
  "purpose": "one-line purpose: what the board is and what the entry is",
  "provenance": {
    "source_dir": "/abs/path/to/source",
    "source_board": "name_init.kicad_pcb",
    "source_board_sha256": "sha256:...",
    "construction_method": "how the entry was built (copper strip method)",
    "manual_reference": "preview/manual-reference.kicad_pcb = ...",
    "note_about_other_candidates": "e.g. update-from-sch board was incomplete"
  },
  "plane_nets": ["+3.3V", "+5V", "GND", "VCC"],
  "power_tree": {
    "schema_version": "power_tree.v1",
    "status": "confirmed",
    "ground_net": "GND",
    "rails": [{
      "rail_id": "rail.sensor_3v3", "net": "+3V3_SENSOR", "nominal_voltage": 3.3,
      "direction": "mixed",
      "source_pins": [{"reference": "U1", "pin": "OUT", "role": "power_out"}],
      "sink_pins": [{"reference": "S1", "pin": "VDD", "role": "power_in"}],
      "decoupling": [{"reference": "C5", "power_pin": "1", "ground_pin": "2"}],
      "evidence_refs": ["source.sensor.module"]
    }],
    "forbidden_bridges": []
  },
  "diff_pairs": [
    {
      "pair_id": "can_bus",
      "positive_net": "CAN_H",
      "negative_net": "CAN_L",
      "authority": "source_board_replay",
      "claim_boundary": "geometry_only_no_impedance",
      "provenance": "source project rules + routed manual-reference geometry",
      "profile_path": "inputs/special-routing-profile-can-bus.json",
      "routing_profile": {
        "schema_version": "special_routing_profile.v1",
        "profile_id": "can-bus-source-replay",
        "kind": "differential_pair",
        "coupling": "continuous",
        "evidence_refs": [{"source": "source_project", "ref": "sha256:...", "note": "..."}],
        "max_skew_mm": 0.5,
        "target_spacing_mm": 0.45,
        "spacing_tolerance_mm": 0.05,
        "trace_width_mm": 0.2,
        "minimum_track_width_mm": 0.2,
        "escape_radius_mm": 1.5,
        "maximum_vias": 0
      },
      "route_groups": [
        {
          "group_id": "transceiver_to_termination",
          "net_pad_groups": [["pad:<CAN_H U4>", "pad:<CAN_H R4>"],
                             ["pad:<CAN_L U4>", "pad:<CAN_L R4>"]],
          "layer": "F.Cu",
          "allow_vias": false
        }
      ],
      "note": "0.45 mm center spacing = 0.20 mm trace + 0.25 mm KiCad edge gap; no impedance claim."
    }
  ],
  "anchors": [
    {"reference": "U3", "anchor_kind": "mcu_module", "role": "central ESP32-S3 controller"}
  ],
  "footprint_map": {
    "U3": "RF_Module:ESP32-S3-WROOM-1",
    "C1": "ControlLibrary:C0603_334"
  },
  "constraints": [
    {"constraint_id": "cs-01", "kind": "grouping", "description": "...", "members": ["U3"],
     "strength": "soft", "provenance": "ai_inference", "confidence": "low"}
  ],
  "source_refs": [
    {"kind": "schematic", "path": "C06R_ControlBoardv1.01.kicad_sch", "role": "immutable snapshot"},
    {"kind": "original_board", "path": "preview/manual-reference.kicad_pcb", "role": "manual reference"}
  ],
  "confidence_annotations": [
    {"item": "special_net_classification.can_bus", "authority": "candidate", "confidence": "low", "evidence": "net names + device roles only"}
  ],
  "errors": [
    {"code": "unresolved_footprint_link", "count": 44, "detail": "custom libs not installed"}
  ],
  "blocked_scopes": ["pcb_placement.antenna",
                     "pcb_placement.component_roles", "pcb.routing.special_nets.impedance"],
  "degraded_scopes": ["pcb.footprints", "pcb.routing.net_classification", "schematic.erc"],
  "unresolved_items": ["erc.power_pin_not_driven:#PWR01", "missing_exact_mpn_and_datasheet_evidence"],
  "readiness_blockers": {
    "schematic": ["..."],
    "pcb": ["missing sourced mechanical evidence unrelated to the preserved board outline", "..."]
  },
  "placement_gate_note": "As-shipped original placement; 30 envelope collisions ... not a defect.",
  "drc_baseline_note": "lib_footprint_issues/mismatch from missing custom libraries (ignorable); ...",
  "design_rules_note": "Two netclasses: Default (0.2 mm, signals) and Power (0.5 mm, +3.3V/+5V via netclass_patterns),
    clearance 0.2 mm and via 0.6/0.3 mm in both. Power width from observed_tracks (matches the source board's 0.5 mm
    power tracks); signal width from the Default netclass. GND stays in Default (poured zone). Width sources recorded
    in the manifest design_rules block.",
  "scope": {
    "allowed": ["isolated_workspace", "pcb_graph_inspection", "pcb.board_scope_routing", "pcb.routing.ordinary_signals"],
    "blocked": ["pcb_placement.antenna", "pcb_placement.component_roles", "pcb.routing.special_nets.impedance"],
    "degraded": ["pcb.footprints", "pcb.routing.net_classification", "schematic.erc", "schematic.functional_blocks"],
    "reason": "Why the scopes are blocked/degraded for this board."
  },
  "invariants": ["Never mutate <board>.* in place.", "Every routing run starts from <entry sha>.", "..."],
  "future_work": ["Add a Power netclass ..."]
}
```

## Rules of thumb

- `semantic_staging_path` points to the frozen `sch-semantic-analysis` staging bundle. Pass it to
  `scripts/build_semantic.py --semantic-staging`; the script publishes the bundle and fails closed
  if the circuit no longer matches the handoff's schematic projection (a presentation-only edit is
  admitted), artifact hashes differ, a pre-projection handoff no longer has its analysed bytes, or
  the `schematic_ready` gate fails.
  An already-published bundle may be consumed with `--semantic-handoff`.
- `required_service_relation_ids` is a list of relation IDs recovered from the schematic semantic
  manifest. It is the explicit assertion that PCB generation must retain those relations. Do not
  populate it by looking at capacitor distances, values, reference prefixes, or PCB copper.
- `decoupling_service` is consumed from `semantic_manifest.items`; its provider/consumer pins,
  rail, evidence, and deferred PCB checks remain intact. The routing-test closure receipt reports
  the relation IDs and authority but does not replace the source relation.
- When `power_tree` is present, it must be byte-for-byte equivalent as JSON to the semantic
  manifest's `power_tree`. Same-voltage domains must retain their exact schematic net identities
  and forbidden bridges; a PCB-only reconstruction is rejected.
- `power_tree` is mandatory for a power-aware template. If it is absent, the routing-test facts and
  semantic coverage must explicitly block `pcb.power_tree`; do not silently treat `plane_nets` as
  source/sink facts.
  `plane_nets` and `diff_pairs` classify the routing carriers; classification is not enough for a
  special route. Every `diff_pairs[]` item must be executable (`routing_profile` + `profile_path` +
  pad-bound `route_groups`) or explicitly blocked (`routing_status: "blocked"` + non-empty `gaps`).
  Mark authority explicitly (candidate vs file_fact vs source_board_replay vs sourced).
- A 2-layer board with no stackup gets **no impedance claim** — only equal-length/coupled for diff
  candidates.
- KiCad `diff_pair_gap` is the copper edge gap. The special profile's `target_spacing_mm` is the
  centerline target: `diff_pair_width + diff_pair_gap` for equal-width traces. Record both so the
  conversion is auditable.
- Every differential `routing_profile` states `coupling`: `continuous`, or
  `independent_fallback_allowed` only when the source shows a low-speed CAN/RS-485/LIN pair that was
  not routed coupled. Evidence notes record why; they never decide it.
- `route_groups[].net_pad_groups` has exactly two polarities and exactly two pad object IDs per
  polarity. Split duplicate connector pads and multi-drop buses into multiple ordered groups.
- Audit pad-centre pitch at both ends of every group. A pitch outside the coupled band requires an
  explicit escape radius and minimum width; equal minimum/trace widths mean spacing-only fan-in/out.
- The board outline is never a blocked or deferred scope in this workflow: it is copied from the
  source and included in every entry graph. Keep antenna/connector scopes blocked when no sourced
  evidence exists. Geometry-ready special routing and impedance authority are separate scopes.
- The `analysis_id` and `board_basename` must be stable: they name the semantic bundle directory and
  the manifest's `semantic.handoff_path`.
