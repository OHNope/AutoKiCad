"""
Cache manager for structured datasheet extractions.

Stores pre-extracted datasheet specs in the shared global component library.
The project-local cache lives in machine-local `.kicad-auto/` (never committed); it
is a view materialized from the global library, not a second payload owner.  Source
PDFs a project publishes are exported separately to its flat `sources/` directory.

Directory structure:
    <project>/
      design.kicad_sch
      sources/                 # committed real-file PDFs (export_project_sources)
      .kicad-auto/datasheets/
        extracted/
          manifest.json             # extraction cache index: MPN -> file
          TPS61023DRLR_a1b2c3.json  # symlink to the global extraction (_sanitize_mpn + .json)

The extraction resolution during review:
    1. Check cache (.kicad-auto/datasheets/extracted/) — instant if fresh
    2. If stale or missing → the agent reads PDF pages and extracts
    3. Score extraction → cache if sufficient (score >= 6.0)

Schema v4 (EXTRACTION_VERSION=4, 2026-08-19):
  pins[].power_role: explicit input/output/passive/bidirectional/unknown power direction.
  It is evidence-bearing and is not inferred from a net name.

Schema v3 (EXTRACTION_VERSION=3, 2026-07-14):
  pcb_placement_requirements: optional, provenance-bearing footprint-local
    mechanical/RF placement semantics. It never contains final board coordinates.

Schema v2 fields remain unchanged:
  pins[].function: canonical pin category, one of:
    'VIN' | 'VOUT' | 'EN' | 'PG' | 'SW' | 'FB' | 'GND' | 'IO' |
    'CLK' | 'RESET' | 'OTHER' | None
  features.has_pg: bool | None — part has a power-good output pin
  features.has_soft_start: bool | None — integrated soft-start
  features.iss_time_us: float | None — soft-start time (microseconds)
  peripherals.usb: {speed, native_phy, series_r_required} | None (MCUs only)
    speed: 'FS' | 'HS' | 'SS' | None
    native_phy: bool | None
    series_r_required: bool | None
  topology: 'boost' | 'buck' | 'ldo' | 'mcu' | 'sensor' | 'adc' |
            'mosfet' | 'bjt' | 'other' | None

Per-pin V_IH/V_IL thresholds already live in pins[].threshold_high_v
and pins[].threshold_low_v (v1 schema, no change needed).

All v2 fields are nullable. None means 'datasheet didn't specify or
extraction couldn't verify', distinct from explicit False.
"""

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import find_extraction as _find_global_extraction  # noqa: E402
from kicad_auto_mcp.api import materialize_extraction as _materialize_global_extraction  # noqa: E402
from kicad_auto_mcp.api import materialize_datasheet_resources as _materialize_datasheet_resources  # noqa: E402
from kicad_auto_mcp.api import publish_extraction_data as _publish_global_extraction_data  # noqa: E402

# Bump this when the extraction schema changes to trigger re-extraction
# v3 (2026-07-14): added optional pcb_placement_requirements with local
# geometry, containment, board-edge, clearance, provenance, and confidence.
# v2 (2026-04-15): added peripherals.usb, electrical.en_v_ih_max/en_v_il_min,
# electrical.iss_time_us, features.has_pg, features.has_soft_start,
# pins[].function (functional category) and top-level topology for
# structured consumer access via datasheet_features.py.
EXTRACTION_VERSION = 4

# Extractions older than this are considered stale (days)
DEFAULT_MAX_AGE_DAYS = 90

# Minimum acceptable score; below this, retry is attempted
MIN_SCORE = 6.0

# Maximum retry attempts for low-scoring extractions
MAX_RETRIES = 3


# ---------------------------------------------------------------------------
# Directory resolution
# ---------------------------------------------------------------------------

PROJECT_EXTRACT_DIR = Path(".kicad-auto") / "datasheets" / "extracted"


def resolve_extract_dir(project_dir=None, override_dir=None):
    """Return the project's ``.kicad-auto/datasheets/extracted/`` directory, or ``override_dir``.

    Raises ``ValueError`` when neither is given: there is no project-independent cache to fall
    back to, and guessing one would report every extraction as missing.
    """
    if override_dir:
        return Path(override_dir)
    if project_dir:
        return Path(project_dir) / PROJECT_EXTRACT_DIR
    raise ValueError("resolve_extract_dir needs project_dir or override_dir")


def _materialize_project_resources(mpn, extract_dir):
    """Materialize the global resource chain for ``mpn`` into the project owning ``extract_dir``."""
    path = Path(extract_dir).resolve()
    if path.parts[-3:] == PROJECT_EXTRACT_DIR.parts:
        project = path.parents[2]
    elif path.parts[-2:] == ("datasheets", "extracted"):  # pre-.kicad-auto layout
        project = path.parent.parent
    else:
        project = path.parent
    return _materialize_datasheet_resources(
        mpn, project, extraction_filename=f"{_sanitize_mpn(mpn)}.json",
    )


# ---------------------------------------------------------------------------
# PDF hashing for cache invalidation
# ---------------------------------------------------------------------------

def _pdf_hash(pdf_path):
    """Compute SHA-256 hash of a PDF file.

    Args:
        pdf_path: Path to the PDF file

    Returns:
        "sha256:<hex>" string, or None if file doesn't exist
    """
    try:
        h = hashlib.sha256()
        with open(pdf_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return f"sha256:{h.hexdigest()}"
    except OSError:
        return None


# ---------------------------------------------------------------------------
# MPN normalization (matches spice_model_generator.sanitize_mpn)
# ---------------------------------------------------------------------------

def _sanitize_mpn(mpn):
    """Convert an MPN to a safe filename component.

    Appends a short hash to avoid collisions when different MPNs
    sanitize to the same string (e.g., STM32F-103 vs STM32F/103).
    """
    import hashlib
    clean = re.sub(r'[^A-Za-z0-9_]', '_', mpn.strip())
    h = hashlib.md5(mpn.strip().encode()).hexdigest()[:6]
    return f"{clean}_{h}"


# ---------------------------------------------------------------------------
# In-memory cache for manifest.json (avoids re-reading on every call)
# ---------------------------------------------------------------------------

MANIFEST_FILENAME = "manifest.json"

_index_cache = {}  # extract_dir_str → (mtime, parsed_index)


def _load_index(extract_dir):
    """Load the extraction manifest with mtime-based in-memory caching.

    Args:
        extract_dir: Path to datasheets/extracted/

    Returns:
        Parsed manifest dict, or empty structure if not found
    """
    index_path = Path(extract_dir) / MANIFEST_FILENAME
    cache_key = str(extract_dir)

    try:
        if not index_path.exists():
            return {"version": EXTRACTION_VERSION, "last_updated": "", "extractions": {}}

        mtime = index_path.stat().st_mtime
        cached = _index_cache.get(cache_key)
        if cached and cached[0] == mtime:
            return cached[1]

        with open(index_path) as f:
            index = json.load(f)
        _index_cache[cache_key] = (mtime, index)
        return index
    except (json.JSONDecodeError, OSError):
        return {"version": EXTRACTION_VERSION, "last_updated": "", "extractions": {}}


def _save_index(extract_dir, index):
    """Write the extraction manifest atomically.

    Args:
        extract_dir: Path to datasheets/extracted/
        index: Manifest dict to save
    """
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    index["last_updated"] = datetime.now().astimezone().isoformat(timespec='seconds')
    index["version"] = EXTRACTION_VERSION

    new_path = extract_dir / MANIFEST_FILENAME
    tmp = new_path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(index, f, indent=2)
    tmp.rename(new_path)

    # Invalidate in-memory cache
    _index_cache.pop(str(extract_dir), None)


# ---------------------------------------------------------------------------
# Cache read / write / invalidation
# ---------------------------------------------------------------------------

def get_cached_extraction(extract_dir, mpn):
    """Retrieve a cached extraction by MPN.

    Args:
        extract_dir: Path to datasheets/extracted/
        mpn: Manufacturer part number

    Returns:
        Parsed extraction dict, or None if not cached
    """
    index = _load_index(extract_dir)
    key = _sanitize_mpn(mpn)

    entry = index.get("extractions", {}).get(key)
    if not entry:
        # Try case-insensitive match
        for k, v in index.get("extractions", {}).items():
            if k.upper() == key.upper():
                entry = v
                break
    if not entry:
        global_path = _find_global_extraction(mpn)
        if not global_path:
            return None
        try:
            json_path = Path(extract_dir) / f"{key}.json"
            _materialize_project_resources(mpn, extract_dir)
            if not json_path.exists():
                _materialize_global_extraction(mpn, json_path)
            with open(json_path if json_path.exists() else global_path) as f:
                extraction = json.load(f)
            index.setdefault("extractions", {})[key] = _index_entry(json_path.name, mpn, extraction)
            _save_index(extract_dir, index)
            return extraction
        except (json.JSONDecodeError, OSError):
            return None

    json_file = Path(extract_dir) / entry.get("file", "")
    if not json_file.exists():
        global_path = _find_global_extraction(mpn)
        if global_path:
            try:
                with open(global_path) as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return None

    if entry.get("resource_owner") == "global_library":
        _refresh_superseded_link(extract_dir, index, key, mpn, json_file)

    try:
        with open(json_file) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _index_entry(filename, mpn, extraction):
    """Describe one cached extraction for the project index; the global library owns its payload."""
    meta = extraction.get("extraction_metadata", {})
    return {
        "file": filename,
        "mpn": mpn,
        "category": extraction.get("category", ""),
        "source_pdf": meta.get("source_pdf", ""),
        "source_pdf_hash": meta.get("source_pdf_hash", ""),
        "extraction_date": meta.get("extraction_date", ""),
        "extraction_score": meta.get("extraction_score", 0),
        "extraction_version": meta.get("extraction_version", 0),
        "pin_count": len(extraction.get("pins", [])),
        "resource_owner": "global_library",
    }


def _points_at_current_payload(local_path, global_path):
    """True when the project cache entry already holds the current global payload."""
    try:
        if local_path.resolve(strict=False) == Path(global_path).resolve(strict=False):
            return True
        # A project configured to copy rather than symlink is current whenever the bytes
        # match, so compare content instead of location.
        return _file_sha256(local_path) == _file_sha256(global_path)
    except OSError:
        return True


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


def _refresh_superseded_link(extract_dir, index, key, mpn, json_file):
    """Re-point a project cache entry that still names a superseded global blob.

    A project materializes the link once and then reads it on every lookup, so a
    republished extraction used to stay invisible to every project that had already used
    that part: the link still resolved, and nothing re-checked it against the global
    manifest.  ``global_library.materialize_datasheet_resources`` already guards the
    original-PDF link this way; this is the structured-extraction equivalent.

    Only global-library-owned entries are refreshed — a project that owns its own
    extraction keeps it.
    """
    try:
        global_path = _find_global_extraction(mpn)
    except (OSError, ValueError):
        return
    if global_path is None or _points_at_current_payload(json_file, global_path):
        return
    try:
        _materialize_global_extraction(mpn, json_file)
        with open(json_file) as stream:
            extraction = json.load(stream)
    except (json.JSONDecodeError, OSError, ValueError):
        return
    # The index caches score and pin count for list_cached_extractions, so refreshing the
    # link without refreshing those would just move the staleness one field over.
    index.setdefault("extractions", {})[key] = _index_entry(json_file.name, mpn, extraction)
    _save_index(extract_dir, index)


def cache_extraction(extract_dir, mpn, extraction, source_pdf=None):
    """Save an extraction to the cache.

    Publishes extraction JSON to the global library, materializes the conventional
    project cache filename as a symlink, and updates the project index. If
    source_pdf is provided, computes and stores its hash for invalidation.

    Args:
        extract_dir: Path to datasheets/extracted/
        mpn: Manufacturer part number
        extraction: Complete extraction dict (with extraction_metadata)
        source_pdf: Optional path to the source PDF file
    """
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    key = _sanitize_mpn(mpn)
    filename = f"{key}.json"
    json_path = extract_dir / filename

    # Compute PDF hash if source provided
    if source_pdf:
        pdf_hash = _pdf_hash(source_pdf)
        if pdf_hash:
            extraction.setdefault("extraction_metadata", {})["source_pdf_hash"] = pdf_hash

    # Ensure metadata has required fields
    meta = extraction.setdefault("extraction_metadata", {})
    meta.setdefault("extraction_date", datetime.now(timezone.utc).isoformat())
    meta.setdefault("extraction_version", EXTRACTION_VERSION)
    meta.setdefault("retry_count", 0)

    # The global library owns the extraction payload. The project cache keeps only
    # its manifest plus a symlink at the conventional filename consumers read.
    published = _publish_global_extraction_data(
        mpn, extraction, origin_path=str(extract_dir.resolve()))
    if not published.get("enabled"):
        raise ValueError("global datasheet extraction publication is disabled")
    _materialize_global_extraction(mpn, json_path)

    # Update index
    index = _load_index(extract_dir)
    index.setdefault("extractions", {})[key] = _index_entry(filename, mpn, extraction)
    _save_index(extract_dir, index)


def is_extraction_stale(extract_dir, mpn, datasheets_dir=None):
    """Check if an extraction needs to be refreshed.

    Stale conditions (any one triggers):
    1. Source PDF has changed (sha256 hash mismatch)
    2. Extraction version < current code version (schema upgrade)
    3. Score < MIN_SCORE and retry_count < MAX_RETRIES (worth retrying)
    4. Extraction older than DEFAULT_MAX_AGE_DAYS

    Args:
        extract_dir: Path to datasheets/extracted/
        mpn: Manufacturer part number
        datasheets_dir: Path to datasheets/ (for PDF hash comparison)

    Returns:
        (is_stale: bool, reason: str) — reason is "" if not stale
    """
    extraction = get_cached_extraction(extract_dir, mpn)
    if extraction is None:
        return True, "not_cached"

    meta = extraction.get("extraction_metadata", {})

    # Check version
    version = meta.get("extraction_version", 0)
    if version < EXTRACTION_VERSION:
        return True, f"schema_upgrade (v{version} < v{EXTRACTION_VERSION})"

    # Check PDF hash
    if datasheets_dir:
        source_pdf_name = meta.get("source_pdf", "")
        if source_pdf_name:
            pdf_path = Path(datasheets_dir) / source_pdf_name
            if pdf_path.exists():
                current_hash = _pdf_hash(pdf_path)
                stored_hash = meta.get("source_pdf_hash", "")
                if current_hash and stored_hash and current_hash != stored_hash:
                    return True, "pdf_changed"

    # Check score + retry budget
    score = meta.get("extraction_score", 0)
    retries = meta.get("retry_count", 0)
    if score < MIN_SCORE and retries < MAX_RETRIES:
        return True, f"low_score ({score:.1f} < {MIN_SCORE}, retry {retries+1}/{MAX_RETRIES})"

    # Check age
    date_str = meta.get("extraction_date", "")
    if date_str:
        try:
            # Handle both timezone-aware and naive datetime strings
            ext_date = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            age_days = (datetime.now(timezone.utc) - ext_date).days
            if age_days > DEFAULT_MAX_AGE_DAYS:
                return True, f"age ({age_days} days > {DEFAULT_MAX_AGE_DAYS})"
        except (ValueError, TypeError):
            pass

    return False, ""


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------

_V2_STRUCTURE = {
    'topology': ('boost', 'buck', 'ldo', 'mcu', 'sensor', 'adc',
                 'mosfet', 'bjt', 'other', None),
    'pin_function': ('VIN', 'VOUT', 'EN', 'PG', 'SW', 'FB', 'GND',
                     'IO', 'CLK', 'RESET', 'OTHER', None),
    'usb_speed': ('FS', 'HS', 'SS', None),
}

_V3_STRUCTURE = {
    'antenna_type': ('onboard_pcb', 'external_connector', 'none', 'unknown'),
    'antenna_side': ('local_top', 'local_right', 'local_bottom', 'local_left',
                     'none', 'unknown'),
    'placement_role': ('rf_module', 'module', 'component', 'connector',
                       'mechanical', 'unknown'),
    'guidance_strength': ('must', 'recommended', 'preferred'),
    'region_status': ('known', 'unknown', 'needs_confirmation', 'not_applicable'),
    'fact_type': ('datasheet_fact', 'file_fact'),
    'confidence': ('high', 'medium', 'low', 'unknown'),
    'clearance_type': ('copper', 'traces', 'components', 'enclosure',
                       'board_material', 'other'),
    'distance_status': ('known', 'unknown', 'needs_confirmation', 'not_applicable'),
}

_V4_STRUCTURE = {
    'power_role': ('power_input', 'power_output', 'power_passive',
                   'power_bidirectional', 'power_unknown', None),
}

_FORBIDDEN_BOARD_COORDINATE_KEYS = {
    'board_position', 'board_coordinates', 'board_x_mm', 'board_y_mm',
    'final_rotation_deg', 'board_space_geometry',
}


def _validate_provenance(provenance, path, issues):
    """Validate a provenance object without requiring every optional source."""
    if provenance is None:
        return
    if not isinstance(provenance, dict):
        issues.append(f"{path}: expected object")
        return
    sha256 = provenance.get('source_hash')
    if sha256 is not None and not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', str(sha256)):
        issues.append(f"{path}.source_hash: expected sha256:<64 hex>")
    unavailable = provenance.get('revision_unavailable')
    if unavailable is not None and not isinstance(unavailable, bool):
        issues.append(f"{path}.revision_unavailable: expected boolean")
    elif unavailable and provenance.get('revision') not in (None, ''):
        issues.append(f"{path}.revision_unavailable: true contradicts revision "
                      f"{provenance.get('revision')!r}")
    pdf_page = provenance.get('pdf_page')
    if pdf_page is not None and (not isinstance(pdf_page, int) or pdf_page < 1):
        issues.append(f"{path}.pdf_page: expected positive integer")


def validate_extraction(extraction):
    """Validate the current extraction schema's optional structured fields.

    Missing ``pcb_placement_requirements`` is valid for parts without placement
    guidance. Validation checks shape and enums only; authority publication is
    decided by ``datasheet_features.get_pcb_placement_requirements``.
    """
    issues = validate_v2_extraction(extraction)
    for pin in extraction.get('pins', []) or []:
        role = pin.get('power_role')
        if role is not None and role not in _V4_STRUCTURE['power_role']:
            issues.append(f"pins[{pin.get('number')}].power_role: unexpected {role!r}")
    placement = extraction.get('pcb_placement_requirements')
    if placement is None:
        return issues
    if not isinstance(placement, dict):
        return issues + ['pcb_placement_requirements: expected object or null']

    def _find_forbidden_board_keys(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f'{path}.{key}'
                if key in _FORBIDDEN_BOARD_COORDINATE_KEYS:
                    issues.append(f'{child_path}: final board coordinates are forbidden')
                _find_forbidden_board_keys(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                _find_forbidden_board_keys(child, f'{path}[{index}]')

    _find_forbidden_board_keys(placement, 'pcb_placement_requirements')

    if placement.get('variant_scope') != 'exact_mpn':
        issues.append(
            "pcb_placement_requirements.variant_scope: must be 'exact_mpn'"
        )
    applies_to = placement.get('applies_to_mpns')
    if not isinstance(applies_to, list) or not all(
        isinstance(value, str) and value for value in applies_to
    ):
        issues.append('pcb_placement_requirements.applies_to_mpns: expected non-empty string array')
    elif extraction.get('mpn') not in applies_to:
        issues.append('pcb_placement_requirements.applies_to_mpns: must include top-level mpn')

    for field in ('antenna_type', 'antenna_side', 'placement_role',
                  'guidance_strength', 'confidence'):
        value = placement.get(field)
        allowed = _V3_STRUCTURE[field]
        if value is None:
            issues.append(f"pcb_placement_requirements.{field}: required")
        elif value not in allowed:
            issues.append(f"pcb_placement_requirements.{field}: unexpected {value!r}")

    coordinate_system = placement.get('coordinate_system')
    if not isinstance(coordinate_system, dict):
        issues.append('pcb_placement_requirements.coordinate_system: expected object')
    elif coordinate_system.get('kind') != 'footprint_local':
        issues.append(
            'pcb_placement_requirements.coordinate_system.kind: '
            "must be 'footprint_local'"
        )
    elif not coordinate_system.get('origin_feature'):
        issues.append(
            'pcb_placement_requirements.coordinate_system.origin_feature: required'
        )

    for field in ('required_rotations_deg', 'allowed_rotations_deg'):
        rotations = placement.get(field)
        if not isinstance(rotations, list) or any(
            not isinstance(value, (int, float)) or not 0 <= value < 360
            for value in rotations or []
        ):
            issues.append(f"pcb_placement_requirements.{field}: expected 0..359 degree array")

    for name in ('physical_body_region', 'land_pattern_region',
                 'antenna_physical_region', 'antenna_keepout_region'):
        region = placement.get(name)
        if region is None:
            continue
        if not isinstance(region, dict):
            issues.append(f"pcb_placement_requirements.{name}: expected object")
            continue
        status = region.get('status')
        if status not in _V3_STRUCTURE['region_status']:
            issues.append(f"pcb_placement_requirements.{name}.status: unexpected {status!r}")
        fact_type = region.get('fact_type')
        if fact_type is not None and fact_type not in _V3_STRUCTURE['fact_type']:
            issues.append(f"pcb_placement_requirements.{name}.fact_type: unexpected {fact_type!r}")
        provenance = region.get('provenance') or {}
        if (fact_type == 'file_fact' and
                provenance.get('source_document_type') in ('datasheet', 'hardware_design_guide')):
            issues.append(
                f"pcb_placement_requirements.{name}: file_fact cannot use "
                'datasheet provenance'
            )
        if status != 'known' and region.get('geometry') is not None:
            issues.append(
                f"pcb_placement_requirements.{name}.geometry: "
                f"must be null when status is {status!r}"
            )
        if status == 'known' and not isinstance(region.get('geometry'), dict):
            issues.append(
                f"pcb_placement_requirements.{name}.geometry: required when status is 'known'"
            )
        strength = region.get('guidance_strength')
        if strength not in _V3_STRUCTURE['guidance_strength']:
            issues.append(
                f"pcb_placement_requirements.{name}.guidance_strength: unexpected {strength!r}"
            )
        confidence = region.get('confidence')
        if confidence not in _V3_STRUCTURE['confidence']:
            issues.append(
                f"pcb_placement_requirements.{name}.confidence: unexpected {confidence!r}"
            )
        _validate_provenance(
            region.get('provenance'),
            f"pcb_placement_requirements.{name}.provenance",
            issues,
        )

    constraints = placement.get('clearance_requirements') or []
    if not isinstance(constraints, list):
        issues.append('pcb_placement_requirements.clearance_requirements: expected array')
    else:
        for index, constraint in enumerate(constraints):
            path = f'pcb_placement_requirements.clearance_requirements[{index}]'
            if not isinstance(constraint, dict):
                issues.append(f'{path}: expected object')
                continue
            strength = constraint.get('guidance_strength')
            if strength not in _V3_STRUCTURE['guidance_strength']:
                issues.append(f'{path}.guidance_strength: unexpected {strength!r}')
            clearance_type = constraint.get('clearance_type')
            if clearance_type not in _V3_STRUCTURE['clearance_type']:
                issues.append(f'{path}.clearance_type: unexpected {clearance_type!r}')
            distance_status = constraint.get('distance_status')
            if distance_status not in _V3_STRUCTURE['distance_status']:
                issues.append(f'{path}.distance_status: unexpected {distance_status!r}')
            distance = constraint.get('minimum_distance_mm')
            if distance is not None and not isinstance(distance, (int, float)):
                issues.append(f'{path}.minimum_distance_mm: expected number or null')
            confidence = constraint.get('confidence')
            if confidence not in _V3_STRUCTURE['confidence']:
                issues.append(f'{path}.confidence: unexpected {confidence!r}')
            _validate_provenance(constraint.get('provenance'), f'{path}.provenance', issues)

    containment = placement.get('board_containment')
    if not isinstance(containment, dict):
        issues.append('pcb_placement_requirements.board_containment: expected object')
    else:
        for field in ('body_must_be_inside_board', 'pads_must_be_inside_board'):
            if containment.get(field) not in (True, False, None):
                issues.append(
                    f'pcb_placement_requirements.board_containment.{field}: '
                    'expected boolean or null'
                )
        for field in ('allowed_overhang_regions', 'recommended_overhang_regions'):
            value = containment.get(field)
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                issues.append(
                    f'pcb_placement_requirements.board_containment.{field}: '
                    'expected string array'
                )

    _validate_provenance(
        placement.get('provenance'),
        'pcb_placement_requirements.provenance',
        issues,
    )
    return issues


def validate_v2_extraction(extraction):
    """Check that a v2 extraction has well-formed optional fields.

    Returns a list of issues (strings). Empty list = valid. Does not
    complain about missing fields (all are nullable) — only about
    wrong types or out-of-range values.
    """
    issues = []
    topo = extraction.get('topology')
    if topo is not None and topo not in _V2_STRUCTURE['topology']:
        issues.append(f"topology: unexpected value {topo!r}")
    for pin in extraction.get('pins', []) or []:
        fn = pin.get('function')
        if fn is not None and fn not in _V2_STRUCTURE['pin_function']:
            issues.append(
                f"pins[{pin.get('number')}].function: unexpected {fn!r}"
            )
    peripherals = extraction.get('peripherals') or {}
    usb = peripherals.get('usb')
    if isinstance(usb, dict):
        speed = usb.get('speed')
        if speed is not None and speed not in _V2_STRUCTURE['usb_speed']:
            issues.append(
                f"peripherals.usb.speed: unexpected {speed!r}"
            )
    return issues
