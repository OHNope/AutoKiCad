# Consumer API Reference

How to consume structured datasheet extractions: the `datasheet_features.py` helpers that
sch-generation imports, and direct cache access through `datasheet_extract_cache.py`.  Every lookup
is by exact MPN and needs either `project_dir` or an explicit `extract_dir`; there is no
project-independent fallback cache.

---

## datasheet_features.py

### `get_pcb_placement_requirements(mpn, *, extract_dir=None, project_dir=None) -> dict | None`

Returns sourced device-level PCB placement/mechanical/RF semantics for the exact
MPN, or `None` when the extraction is unavailable or has no placement section.
Family-prefix fallback is never performed, so antenna variants remain distinct.

```python
from datasheet_features import get_pcb_placement_requirements

placement = get_pcb_placement_requirements('EXACT-MPN', project_dir=project_root)
if placement and placement['antenna_type'] == 'onboard_pcb':
    antenna_side = placement['antenna_side']
    keepout = placement['antenna_keepout_region']
```

The geometry is always footprint-local. The function adds
`board_coordinate_generation: consumer_owned` and does not return a selected
board position, board-space bounds, or final rotation.

Each region and constraint is annotated with `provenance_complete`,
`authoritative`, and `publication_status`. A source-strength `must` with missing
source PDF, SHA-256, revision, PDF page, or section stays visible but is always
non-authoritative and `needs_confirmation`. Consumers must not enforce it as a
hard placement rule until provenance is completed.

### `pcb_placement_availability(mpn, *, extract_dir=None, project_dir=None) -> dict`

Explains a `None` from `get_pcb_placement_requirements`.  Returns
`{'available': bool, 'reason': str | None, ...lookup context}`; `reason` is one of
`extraction_not_cached`, `extraction_version_stale`, `extraction_score_below_minimum`,
`extraction_mpn_mismatch`, `placement_section_absent`,
`placement_variant_scope_not_exact_mpn` or `mpn_not_in_placement_applies_to`.  Report the reason
instead of the bare `None`: each one needs a different repair.

### `extraction_coverage(mpn, *, extract_dir=None, project_dir=None) -> dict`

Reports which substantive sections the extraction carries: `present_sections`,
`absent_sections`, `pin_count` and `is_skeleton`.  The extraction score measures what was
extracted, not what was attempted, so a well-scored extraction can still lack pins.  Treat fields
of an absent section, or of a skeleton extraction, as unextracted rather than as "the datasheet is
silent".

### `is_extraction_available(mpn, *, extract_dir=None, project_dir=None) -> bool`

`True` iff a current-version, sufficiently-scored extraction exists for the MPN.

---

## None Contract

A field that is `None` inside a returned dict means the datasheet did not specify it; `False`
means the datasheet explicitly says the feature is absent, and `0` is a numeric zero.  Never read
`None` as `False`.

---

## Direct Cache Access

For fields the helpers do not cover, read the cache directly.

### `resolve_extract_dir(project_dir=None, override_dir=None) -> Path`

Returns `override_dir` when given, otherwise `<project_dir>/.kicad-auto/datasheets/extracted/`.  Raises
`ValueError` when neither is given.

### `get_cached_extraction(extract_dir, mpn) -> dict | None`

Returns the full extraction dict, or `None` if not cached.

```python
from datasheet_extract_cache import get_cached_extraction, resolve_extract_dir

extraction = get_cached_extraction(resolve_extract_dir(project_dir=project_root), mpn)
```

---

## Quality Gate

The helper functions apply a quality gate transparently:
- Extractions with `extraction_metadata.extraction_score < MIN_SCORE` (6.0) are treated as unavailable.
- Extractions with `extraction_metadata.extraction_version < EXTRACTION_VERSION` are stale and treated as unavailable. Schema v2 caches are therefore invalidated by the v3 placement schema upgrade and must be re-extracted; v3 extractions may omit the optional placement object.

A `None` or `available: false` from a helper therefore already covers the score check. For direct cache access, apply the same gate:

```python
from datasheet_extract_cache import get_cached_extraction, EXTRACTION_VERSION, MIN_SCORE

ext = get_cached_extraction(extract_dir, mpn)
if not ext:
    return None  # not cached

meta = ext.get('extraction_metadata') or {}
if (meta.get('extraction_version') or 0) < EXTRACTION_VERSION:
    return None  # stale

if (meta.get('extraction_score') or 0) < MIN_SCORE:
    return None  # below the quality gate
```
