# Quality Scoring Reference

The scorer (`datasheet_score.py`) evaluates a completed extraction against five base dimensions and an optional PCB placement dimension, returning a total score from 0.0 to 10.0. The score determines whether the extraction is good enough to cache and use for design review.

---

## Thresholds

`MIN_SCORE` is 6.0: an extraction with `total >= 6.0` and no validation issues is accepted; `publish` refuses anything else.

---

## Base and Optional Dimensions

| Dimension | Weight |
|-----------|--------|
| Pin coverage | 35% |
| Voltage ratings | 25% |
| Application info | 20% |
| Electrical characteristics | 10% |
| SPICE specs | 10% |
| PCB placement semantics | 15% when present |

The five base weights sum to 1.0. If `pcb_placement_requirements` is absent, the
total is the base total. If present, **Total** = base total × 85% + PCB
placement × 15%, rounded to one decimal place. Ordinary resistors/regulators
without placement guidance are therefore not penalized.

---

## Dimension Scoring Rules

### Pin Coverage (35%)

Starting score: 10.0.

| Condition | Deduction |
|-----------|-----------|
| No pins in extraction | Score = 0.0 immediately |
| Fewer than 50% of expected pins present | Score = 0.0 immediately |
| Each missing pin (vs expected count) | -2.0 |
| Each pin with name only (no specs, no description, no `required_external`) | -1.0 |

A pin "has specs" if any of these fields is non-null: `voltage_abs_max`, `voltage_operating_min`, `voltage_operating_max`, `current_max_ma`, `threshold_high_v`, `threshold_low_v`. A pin with only `description` or `required_external` (no numeric specs) still avoids the name-only deduction.

If no `--expected-pin-count` is passed, the expected count defaults to the number of pins in the extraction (no missing-pin deduction).

Issues list is capped at 5 entries for readability.

### Voltage Ratings (25%)

Starting score: 10.0.

| Condition | Deduction |
|-----------|-----------|
| `absolute_maximum_ratings` dict missing or empty | -3.0 |
| No key ending in `_max_v` with a non-null value | -2.0 |
| `junction_temp_max_c` missing | -1.0 |
| `recommended_operating_conditions` dict missing or empty | -3.0 |
| `vin_min_v` or `vin_max_v` missing | -1.5 |
| `temp_min_c` or `temp_max_c` missing | -1.0 |

### Application Info (20%)

Starting score: 10.0. If `application_circuit` dict is missing or empty: score = 0.0 immediately.

| Condition | Deduction |
|-----------|-----------|
| `topology` missing | -2.0 |
| Zero component recommendation fields populated | -3.0 |
| Only 1 recommendation field populated (expect 2+) | -1.5 |
| Neither `vout_formula` nor `notes` populated | -2.0 |
| `notes` missing (but `vout_formula` present) | -1.0 |

Recommendation fields counted: `inductor_recommended`, `input_cap_recommended`, `output_cap_recommended`, `feedback_resistor_top_ohm`, `feedback_resistor_bottom_ohm`, `compensation_cap`, `bootstrap_cap`, `decoupling_cap`, and any other key ending in `_recommended`.

### Electrical Characteristics (10%)

Category-dependent. Starting score: 10.0.

If `electrical_characteristics` dict is missing:
- Categories with required fields → score = 0.0
- Categories without required fields → score = 5.0

| Condition | Deduction |
|-----------|-----------|
| Each missing required field for category | -3.0 |
| Each missing optional (nice-to-have) field | -1.0 |

Required and optional fields by category:

| Category | Required | Optional |
|----------|----------|---------|
| `operational_amplifier` | `gbw_hz`, `slew_vus` | `vos_mv`, `aol_db`, `rin_ohms` |
| `comparator` | `prop_delay_ns` | `vos_mv`, `aol_db` |
| `linear_regulator` | `vref_v`, `quiescent_current_ua` | `dropout_mv`, `output_current_max_ma` |
| `switching_regulator` | `vref_v`, `switching_frequency_khz` | `quiescent_current_ua`, `output_current_max_ma` |
| `voltage_reference` | `vref_v`, `vref_accuracy_pct` | `temp_coefficient_ppmk` |
| `microcontroller` | (none) | `quiescent_current_ua`, `io_voltage_max` |
| `esd_protection` | `clamping_voltage_v` | `leakage_current_na`, `capacitance_pf` |
| all others | (none) | (none) |

For categories with no required and no optional fields: if 3+ fields are populated, score = 10.0; if 1–2 fields, score = 7.0; if 0 fields, score = 5.0.

Issues list is capped at 5 entries.

### SPICE Specs (10%)

Starting score: 10.0.

| Condition | Score / Deduction |
|-----------|-------------------|
| `spice_specs` dict missing, but `electrical_characteristics` present | Score = 5.0 |
| `spice_specs` dict missing, no electrical chars either | Score = 0.0 |
| `spice_specs` section is empty (all values null) | Score = 0.0 |
| Each missing required SPICE field for category | -4.0 |
| 1–2 fields populated, no required fields for category | Score capped at 6.0 |

Required SPICE fields by category:

| Category | Required SPICE fields |
|----------|----------------------|
| `operational_amplifier` | `gbw_hz` |
| `linear_regulator` | `vref`, `dropout_mv` |
| `switching_regulator` | `vref` |
| `voltage_reference` | `vref` |
| `comparator` | (none) |
| all others | (none) |

### PCB Placement Semantics (optional, 15%)

The placement score checks exact-MPN binding, `footprint_local` coordinate
semantics, a named local origin, core body/land/antenna/containment fields,
variant-appropriate antenna/keepout status, and complete provenance for `must`
constraints. Missing placement data produces `pcb_placement: null` and does not
change the base score.

A `must` with incomplete provenance (extraction-schema.md §Provenance and
authority) loses score.

---

## Score Interpretation

| Score | Meaning |
|-------|---------|
| >= 8.0 | All critical fields present; high confidence for automated pin audit |
| 6.0 – 7.9 | Sufficient for design review; some optional specs missing |
| < 6.0 | Insufficient; `publish` refuses it |

An extraction at 5.9 from a part with a minimal datasheet (no application circuit section, no SPICE specs) is not the same as 5.9 from a part whose datasheet has everything but was incompletely extracted. Check the `issues` list to distinguish.

---

## Score output

`datasheet_extract.py score` (and `publish`) print the score under `score`:

```python
{
    "total": 8.2,
    "pin_coverage": 9.0,
    "voltage_ratings": 8.5,
    "application_info": 7.0,
    "electrical_characteristics": 8.0,
    "spice_specs": 8.5,
    "pcb_placement": null,
    "issues": ["Pin 3 (BOOT): name only, no specs", ...],
    "sufficient": True   # True if total >= 6.0
}
```

The `issues` list is the union of per-dimension issue strings (capped per dimension). Use it to guide retry attempts — if the issues show "No application circuit information", re-read the application section pages.
