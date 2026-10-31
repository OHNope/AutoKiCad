"""
Quality scoring for structured datasheet extractions.

Evaluates an extraction JSON against a completeness rubric across five base
dimensions: pin coverage, voltage ratings, operating conditions, application
info, and SPICE-relevant specs, plus an optional PCB placement dimension.
Returns a weighted score 0.0-10.0 with
per-dimension breakdown and a list of specific issues found.

The scoring is deterministic — same input always produces same score. It
runs after Claude performs the extraction and tells Claude (and the cache
manager) whether the extraction is good enough or needs a retry.
"""


# ---------------------------------------------------------------------------
# Category-specific electrical characteristic requirements
# ---------------------------------------------------------------------------

_ECHAR_REQUIREMENTS = {
    # category: (required_fields, nice_to_have_fields)
    "operational_amplifier": (
        ["gbw_hz", "slew_vus"],
        ["vos_mv", "aol_db", "rin_ohms"],
    ),
    "comparator": (
        ["prop_delay_ns"],
        ["vos_mv", "aol_db"],
    ),
    "linear_regulator": (
        ["vref_v", "quiescent_current_ua"],
        ["dropout_mv", "output_current_max_ma"],
    ),
    "switching_regulator": (
        ["vref_v", "switching_frequency_khz"],
        ["quiescent_current_ua", "output_current_max_ma"],
    ),
    "voltage_reference": (
        ["vref_v", "vref_accuracy_pct"],
        ["temp_coefficient_ppmk"],
    ),
    "microcontroller": (
        [],  # MCUs have diverse e-chars, no universal required set
        ["quiescent_current_ua", "io_voltage_max"],
    ),
    "esd_protection": (
        ["clamping_voltage_v"],
        ["leakage_current_na", "capacitance_pf"],
    ),
}

# Fallback for categories not listed above
_ECHAR_DEFAULT = ([], [])


# ---------------------------------------------------------------------------
# SPICE spec requirements per category
# ---------------------------------------------------------------------------

_SPICE_REQUIREMENTS = {
    "operational_amplifier": ["gbw_hz"],
    "comparator": [],  # comparators rarely need SPICE behavioral models
    "linear_regulator": ["vref", "dropout_mv"],
    "switching_regulator": ["vref"],
    "voltage_reference": ["vref"],
}

_PROVENANCE_FIELDS = ('source_pdf', 'source_hash', 'pdf_page', 'section')


def provenance_is_authoritative(provenance):
    """True when ``provenance`` can back a ``must`` requirement.

    It needs the source PDF, its SHA-256, the PDF page and section, plus either the document's
    revision string or ``revision_unavailable: true`` for a document that carries none (a
    distributor copy, an undated catalog). The hash already pins the exact bytes; the explicit
    flag keeps a forgotten revision distinguishable from an absent one.
    """
    if not isinstance(provenance, dict):
        return False
    if any(provenance.get(field) in (None, '') for field in _PROVENANCE_FIELDS):
        return False
    return provenance.get('revision') not in (None, '') or provenance.get('revision_unavailable') is True


# ---------------------------------------------------------------------------
# Scoring functions
# ---------------------------------------------------------------------------

def _score_pin_coverage(extraction, expected_pin_count=None):
    """Score pin coverage (0-10).

    10.0 = all pins present with name, type, and at least one electrical spec.
    Deductions: -2 per missing pin, -1 per pin with name only (no specs).
    0.0 if fewer than 50% of expected pins documented.
    """
    pins = extraction.get("pins", [])
    if not pins:
        return 0.0, ["No pins documented"]

    num_pins = len(pins)
    expected = expected_pin_count or num_pins  # if no expected count, use what we have

    # Check if we have enough pins
    if expected > 0 and num_pins < expected * 0.5:
        return 0.0, [f"Only {num_pins}/{expected} pins documented (<50%)"]

    issues = []
    pins_with_specs = 0
    pins_with_name_only = 0

    for pin in pins:
        has_name = bool(pin.get("name"))
        has_electrical = any([
            pin.get("voltage_abs_max") is not None,
            pin.get("voltage_operating_min") is not None,
            pin.get("voltage_operating_max") is not None,
            pin.get("current_max_ma") is not None,
            pin.get("threshold_high_v") is not None,
            pin.get("threshold_low_v") is not None,
        ])
        has_description = bool(pin.get("description"))
        has_required = bool(pin.get("required_external"))

        if has_name and (has_electrical or has_description or has_required):
            pins_with_specs += 1
        elif has_name:
            pins_with_name_only += 1
            issues.append(f"Pin {pin.get('number', '?')} ({pin.get('name', '?')}): name only, no specs")
        else:
            issues.append(f"Pin {pin.get('number', '?')}: missing name")

    # Calculate score
    if expected == 0:
        return 10.0, []

    missing = max(0, expected - num_pins)
    score = 10.0
    score -= missing * 2.0  # -2 per missing pin
    score -= pins_with_name_only * 1.0  # -1 per name-only pin

    if missing > 0:
        issues.insert(0, f"{missing} pin(s) missing from extraction")

    return max(0.0, min(10.0, score)), issues[:5]  # cap issues for readability


def _score_voltage_ratings(extraction):
    """Score voltage/thermal ratings completeness (0-10).

    10.0 = abs max has vin_max + junction_temp, operating has vin range + temp range.
    """
    abs_max = extraction.get("absolute_maximum_ratings", {})
    operating = extraction.get("recommended_operating_conditions", {})
    issues = []
    score = 10.0

    # Absolute maximum ratings
    if not abs_max:
        score -= 3.0
        issues.append("No absolute maximum ratings")
    else:
        if abs_max.get("junction_temp_max_c") is None:
            score -= 1.0
            issues.append("Missing junction temperature max")
        # Check for at least one voltage abs max
        voltage_keys = [k for k in abs_max if k.endswith("_max_v") and abs_max[k] is not None]
        if not voltage_keys:
            score -= 2.0
            issues.append("No voltage absolute maximum ratings")

    # Recommended operating conditions
    if not operating:
        score -= 3.0
        issues.append("No recommended operating conditions")
    else:
        if operating.get("vin_min_v") is None or operating.get("vin_max_v") is None:
            score -= 1.5
            issues.append("Missing input voltage operating range")
        if operating.get("temp_min_c") is None or operating.get("temp_max_c") is None:
            score -= 1.0
            issues.append("Missing operating temperature range")

    return max(0.0, min(10.0, score)), issues


def _score_application_info(extraction):
    """Score application circuit information (0-10).

    10.0 = has topology + 2+ component recommendations + formula/notes.
    """
    app = extraction.get("application_circuit", {})
    issues = []
    score = 10.0

    if not app:
        return 0.0, ["No application circuit information"]

    if not app.get("topology"):
        score -= 2.0
        issues.append("Missing circuit topology")

    # Count component recommendations
    rec_fields = [
        "inductor_recommended", "input_cap_recommended", "output_cap_recommended",
        "feedback_resistor_top_ohm", "feedback_resistor_bottom_ohm",
        "compensation_cap", "bootstrap_cap", "decoupling_cap",
    ]
    recs = sum(1 for f in rec_fields if app.get(f))
    # Also count any key ending in _recommended
    recs += sum(1 for k, v in app.items()
                if k.endswith("_recommended") and k not in rec_fields and v)

    if recs == 0:
        score -= 3.0
        issues.append("No component recommendations")
    elif recs == 1:
        score -= 1.5
        issues.append("Only 1 component recommendation (expect 2+)")

    if not app.get("vout_formula") and not app.get("notes"):
        score -= 2.0
        issues.append("No formula or application notes")
    elif not app.get("notes"):
        score -= 1.0
        issues.append("No layout/application notes")

    return max(0.0, min(10.0, score)), issues


def _score_electrical_chars(extraction):
    """Score electrical characteristics (0-10), category-dependent.

    Uses category-specific required/nice-to-have field lists.
    """
    category = extraction.get("category", "")
    echars = extraction.get("electrical_characteristics", {})
    issues = []

    required, nice = _ECHAR_REQUIREMENTS.get(category, _ECHAR_DEFAULT)

    if not echars:
        if required:
            return 0.0, [f"No electrical characteristics (need {', '.join(required)})"]
        return 5.0, ["No electrical characteristics (none strictly required for this category)"]

    score = 10.0

    # Check required fields
    for field in required:
        if echars.get(field) is None:
            score -= 3.0
            issues.append(f"Missing required: {field}")

    # Check nice-to-have fields
    for field in nice:
        if echars.get(field) is None:
            score -= 1.0
            issues.append(f"Missing optional: {field}")

    # Bonus: if category has no requirements but we got some data, that's good
    if not required and not nice:
        populated = sum(1 for v in echars.values() if v is not None)
        if populated >= 3:
            score = 10.0
        elif populated >= 1:
            score = 7.0
        else:
            score = 5.0

    return max(0.0, min(10.0, score)), issues[:5]


def _score_spice_specs(extraction):
    """Score SPICE-relevant specs (0-10).

    10.0 = enough fields for the component category's behavioral model.
    """
    category = extraction.get("category", "")
    spice = extraction.get("spice_specs", {})
    issues = []

    if not spice:
        # Check if we can derive from electrical_characteristics
        echars = extraction.get("electrical_characteristics", {})
        if echars:
            # Some specs can be pulled from e-chars
            return 5.0, ["No spice_specs section (could derive from electrical_characteristics)"]
        return 0.0, ["No SPICE-relevant specs"]

    required = _SPICE_REQUIREMENTS.get(category, [])
    score = 10.0

    for field in required:
        if spice.get(field) is None:
            score -= 4.0
            issues.append(f"Missing SPICE spec: {field}")

    # Count populated fields
    populated = sum(1 for v in spice.values() if v is not None)
    if populated == 0:
        return 0.0, ["spice_specs section is empty"]
    elif populated <= 2 and not required:
        score = min(score, 6.0)

    return max(0.0, min(10.0, score)), issues


def _score_pcb_placement(extraction):
    """Score optional mechanical/RF placement semantics.

    ``None`` means not applicable/not extracted and does not change the legacy
    score. A present section is assessed for exact-MPN scope, footprint-local
    geometry semantics, variant-specific antenna handling, and provenance.
    """
    placement = extraction.get('pcb_placement_requirements')
    if placement is None:
        return None, []
    if not isinstance(placement, dict):
        return 0.0, ['pcb_placement_requirements is not an object']

    score = 10.0
    issues = []
    mpn = extraction.get('mpn')
    applies_to = placement.get('applies_to_mpns') or []
    if placement.get('variant_scope') != 'exact_mpn' or mpn not in applies_to:
        score -= 3.0
        issues.append('Placement semantics are not bound to the exact extraction MPN')

    coordinate_system = placement.get('coordinate_system') or {}
    if coordinate_system.get('kind') != 'footprint_local':
        score -= 2.0
        issues.append('Placement geometry is not explicitly footprint-local')
    if not coordinate_system.get('origin_feature'):
        score -= 1.0
        issues.append('Missing local coordinate origin feature')

    for field in ('placement_role', 'antenna_type', 'antenna_side',
                  'physical_body_region', 'land_pattern_region',
                  'board_containment', 'confidence'):
        if placement.get(field) is None:
            score -= 0.5
            issues.append(f'Missing placement field: {field}')

    antenna_type = placement.get('antenna_type')
    antenna_region = placement.get('antenna_physical_region') or {}
    keepout_region = placement.get('antenna_keepout_region') or {}
    if antenna_type == 'onboard_pcb':
        if antenna_region.get('status') not in ('known', 'needs_confirmation'):
            score -= 1.0
            issues.append('On-board antenna has no physical region status')
        if keepout_region.get('status') not in ('known', 'needs_confirmation'):
            score -= 1.0
            issues.append('On-board antenna has no keepout region status')
    elif antenna_type in ('external_connector', 'none'):
        if keepout_region.get('status') not in ('not_applicable', 'unknown',
                                                'needs_confirmation'):
            score -= 1.5
            issues.append('Non-onboard antenna publishes an unexplained antenna keepout')

    requirements = [placement]
    requirements.extend(
        placement.get(name) for name in (
            'preferred_board_edge', 'board_edge_anchor_feature',
            'board_containment', 'physical_body_region', 'land_pattern_region',
            'antenna_physical_region', 'antenna_keepout_region',
        )
        if isinstance(placement.get(name), dict)
    )
    requirements.extend(placement.get('clearance_requirements') or [])
    for requirement in requirements:
        if not isinstance(requirement, dict):
            score -= 0.5
            issues.append('Malformed clearance requirement')
            continue
        if requirement.get('guidance_strength') != 'must':
            continue
        if not provenance_is_authoritative(requirement.get('provenance')):
            score -= 2.0
            issues.append('Must constraint lacks authoritative provenance')

    return max(0.0, min(10.0, score)), issues[:8]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def score_extraction(extraction, expected_pin_count=None):
    """Score a datasheet extraction for completeness.

    Evaluates across five base dimensions and, when present, the optional PCB
    placement dimension. Parts without placement guidance retain the legacy
    weighting and score. Returns a 0.0-10.0 total with per-dimension scores and
    specific issues.

    Args:
        extraction: Parsed extraction JSON dict
        expected_pin_count: If known (from schematic), used for pin coverage

    Returns:
        {
            "total": 8.2,
            "pin_coverage": 9.0,
            "voltage_ratings": 8.5,
            "application_info": 7.0,
            "electrical_characteristics": 8.0,
            "spice_specs": 8.5,
            "issues": ["Missing abs max for SW pin", ...],
            "sufficient": True  # True if total >= 6.0
        }
    """
    pin_score, pin_issues = _score_pin_coverage(extraction, expected_pin_count)
    volt_score, volt_issues = _score_voltage_ratings(extraction)
    app_score, app_issues = _score_application_info(extraction)
    echar_score, echar_issues = _score_electrical_chars(extraction)
    spice_score, spice_issues = _score_spice_specs(extraction)
    placement_score, placement_issues = _score_pcb_placement(extraction)

    # Weighted average (weights sum to 1.0)
    base_total = (
        pin_score * 0.35 +
        volt_score * 0.25 +
        app_score * 0.20 +
        echar_score * 0.10 +
        spice_score * 0.10
    )
    total = base_total if placement_score is None else (
        base_total * 0.85 + placement_score * 0.15
    )

    all_issues = (pin_issues + volt_issues + app_issues + echar_issues +
                  spice_issues + placement_issues)

    return {
        "total": round(total, 1),
        "pin_coverage": round(pin_score, 1),
        "voltage_ratings": round(volt_score, 1),
        "application_info": round(app_score, 1),
        "electrical_characteristics": round(echar_score, 1),
        "spice_specs": round(spice_score, 1),
        "pcb_placement": (None if placement_score is None
                          else round(placement_score, 1)),
        "issues": all_issues,
        "sufficient": total >= 6.0,
    }
