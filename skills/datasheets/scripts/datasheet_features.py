"""Consumer helper API for datasheet extractions.

Thin wrapper over datasheet_extract_cache.  sch-generation's placement evidence reads PCB
placement requirements and extraction coverage through it.

Contract:
  - Returns a dict of feature fields on cache hit with sufficient score.
  - Returns None on cache miss, stale entry, low score, or wrong schema version.
  - Individual fields within the dict may be None (datasheet didn't specify).
  - Consumers MUST distinguish None (unknown) from False (explicitly no).

Zero external dependencies — stdlib only.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Optional

from datasheet_extract_cache import (
    resolve_extract_dir,
    get_cached_extraction,
    EXTRACTION_VERSION,
    MIN_SCORE,
)
from datasheet_score import provenance_is_authoritative


# Sections a consumer reads fields out of.  Category, mpn, package and the metadata block are
# excluded: they are present even in an extraction that recorded nothing else.
_SUBSTANTIVE_SECTIONS = (
    'pins', 'features', 'peripherals', 'electrical_characteristics',
    'absolute_maximum_ratings', 'recommended_operating_conditions',
    'application_circuit', 'spice_specs', 'pcb_placement_requirements',
)


def _load_with_reason(mpn, extract_dir=None, project_dir=None):
    """Load the cached extraction for mpn, and say why when it is unusable.

    Returns ``(extraction, reason, context)``. ``extraction`` is the dict only when the
    entry exists in cache, its ``extraction_version`` is current, and its
    ``extraction_score`` clears ``MIN_SCORE``; otherwise it is None and ``reason`` names
    which of those failed. ``context`` always reports where the lookup searched, because a
    caller that only sees None cannot tell a missing extraction from one it went looking
    for under the wrong project.
    """
    if extract_dir is None:
        extract_dir = resolve_extract_dir(project_dir=project_dir)
    context = {'mpn': mpn, 'extract_dir': str(extract_dir)}
    ext = get_cached_extraction(extract_dir, mpn)
    if not ext:
        return None, 'extraction_not_cached', context
    meta = ext.get('extraction_metadata') or {}
    version = meta.get('extraction_version') or 0
    score = meta.get('extraction_score') or 0
    context = dict(context, extraction_version=version, extraction_score=score)
    if version < EXTRACTION_VERSION:
        return None, 'extraction_version_stale', dict(
            context, required_version=EXTRACTION_VERSION)
    if score < MIN_SCORE:
        return None, 'extraction_score_below_minimum', dict(context, min_score=MIN_SCORE)
    return ext, None, context


def _load(mpn, extract_dir=None, project_dir=None):
    """Resolve extract dir and load the cached extraction for mpn.

    Returns the extraction dict only if:
      - The entry exists in cache
      - extraction_metadata.extraction_version >= EXTRACTION_VERSION
      - extraction_metadata.score >= MIN_SCORE

    Returns None otherwise.
    """
    return _load_with_reason(mpn, extract_dir=extract_dir,
                             project_dir=project_dir)[0]


def _annotate_authority(requirement, inherited_provenance=None):
    """Annotate a requirement copy with publication authority.

    A ``must`` remains visible as extracted evidence, but is never marked
    authoritative unless its effective provenance includes source PDF, SHA-256,
    PDF page, section, and a revision or ``revision_unavailable: true``. Consumers can therefore surface incomplete
    hard guidance for confirmation without enforcing it as a design rule.
    """
    if not isinstance(requirement, dict):
        return
    provenance = requirement.get('provenance') or inherited_provenance
    strength = requirement.get('guidance_strength')
    provenance_complete = provenance_is_authoritative(provenance)
    requirement['provenance_complete'] = provenance_complete
    requirement['authoritative'] = provenance_complete
    if strength == 'must' and not provenance_complete:
        requirement['publication_status'] = 'needs_confirmation'
    else:
        requirement['publication_status'] = 'publishable'


def get_pcb_placement_requirements(
        mpn, *, extract_dir=None,
        project_dir=None) -> Optional[dict]:
    """Return sourced footprint-local PCB placement semantics for exact ``mpn``.

    The result never transforms local geometry into board coordinates. Exact MPN
    cache lookup is used, so family prefixes and antenna variants are not merged.
    Returns ``None`` when the extraction is unavailable or contains no placement
    section.
    """
    return _placement_lookup(mpn, extract_dir=extract_dir,
                             project_dir=project_dir)[0]


def pcb_placement_availability(mpn, *, extract_dir=None,
                               project_dir=None) -> dict:
    """Explain what ``get_pcb_placement_requirements`` did for ``mpn``.

    That accessor answers None for five unrelated situations — no extraction cached, a
    stale or low-scoring one, an extraction for a different MPN, one with no placement
    section, and one whose placement is scoped to a family rather than this exact part.
    Each needs a different repair, so a consumer that reports the bare None makes its
    reader open the extraction JSON to find out which it hit.

    Returns ``{'available': bool, 'reason': str | None, ...lookup context}``, where
    ``reason`` is one of ``extraction_not_cached``, ``extraction_version_stale``,
    ``extraction_score_below_minimum``, ``extraction_mpn_mismatch``,
    ``placement_section_absent``, ``placement_variant_scope_not_exact_mpn``, or
    ``mpn_not_in_placement_applies_to``.
    """
    placement, reason, context = _placement_lookup(
        mpn, extract_dir=extract_dir, project_dir=project_dir)
    return dict(context, available=placement is not None, reason=reason)


def _placement_lookup(mpn, *, extract_dir=None, project_dir=None):
    """Resolve exact-MPN placement semantics and the reason when there are none.

    Returns ``(placement, reason, context)``.  Both the accessor and the availability
    report read this one function, so the published reason can never describe a check the
    accessor does not actually make.
    """
    ext, reason, context = _load_with_reason(
        mpn, extract_dir=extract_dir, project_dir=project_dir)
    if not ext:
        return None, reason, context
    extracted_mpn = str(ext.get('mpn', ''))
    if extracted_mpn.casefold() != str(mpn).casefold():
        return None, 'extraction_mpn_mismatch', dict(context, extraction_mpn=extracted_mpn)
    placement = ext.get('pcb_placement_requirements')
    if not isinstance(placement, dict):
        return None, 'placement_section_absent', context
    variant_scope = placement.get('variant_scope')
    if variant_scope != 'exact_mpn':
        return None, 'placement_variant_scope_not_exact_mpn', dict(
            context, variant_scope=variant_scope)
    applies_to = placement.get('applies_to_mpns') or []
    if not any(str(value).casefold() == str(mpn).casefold() for value in applies_to):
        return None, 'mpn_not_in_placement_applies_to', dict(
            context, applies_to_mpns=list(applies_to))

    result = deepcopy(placement)
    top_provenance = result.get('provenance')
    _annotate_authority(result)

    for name in ('preferred_board_edge', 'board_edge_anchor_feature',
                 'board_containment'):
        _annotate_authority(result.get(name), top_provenance)
    for name in ('physical_body_region', 'land_pattern_region',
                 'antenna_physical_region', 'antenna_keepout_region'):
        _annotate_authority(result.get(name), top_provenance)
    for requirement in result.get('clearance_requirements') or []:
        _annotate_authority(requirement, top_provenance)

    result['board_coordinate_generation'] = 'consumer_owned'
    return result, None, context


def is_extraction_available(mpn, *, extract_dir=None, project_dir=None) -> bool:
    """True iff a current-version, sufficiently-scored extraction exists for mpn."""
    return _load(mpn, extract_dir=extract_dir,
                 project_dir=project_dir) is not None


def extraction_coverage(mpn, *, extract_dir=None,
                        project_dir=None) -> dict:
    """Report which sections an extraction actually carries.

    This module's contract asks consumers to read a None field as "the datasheet did not
    say", but ``extraction_score`` measures the sections that were extracted rather than
    the ones that were attempted: ESP32-S3-WROOM-1-N8 scores 9.0 with ``pins: []`` and no
    ``peripherals`` section at all, so a pin or peripheral lookup would answer all-None for a part
    whose datasheet documents every one of those fields. Consulting coverage is how a
    consumer tells an unextracted section from a silent datasheet.

    Returns ``{'available': bool, 'reason': str | None, 'present_sections': [...],
    'absent_sections': [...], 'pin_count': int, 'is_skeleton': bool, ...lookup context}``.
    ``is_skeleton`` is True when the extraction carries no pins and at most one other
    substantive section — treat those fields as unextracted, not as unknown.
    """
    ext, reason, context = _load_with_reason(
        mpn, extract_dir=extract_dir, project_dir=project_dir)
    if not ext:
        return dict(context, available=False, reason=reason, present_sections=[],
                    absent_sections=list(_SUBSTANTIVE_SECTIONS), pin_count=0,
                    is_skeleton=True)
    present = [name for name in _SUBSTANTIVE_SECTIONS if ext.get(name)]
    pin_count = len(ext.get('pins') or [])
    return dict(
        context, available=True, reason=None, present_sections=present,
        absent_sections=[name for name in _SUBSTANTIVE_SECTIONS if name not in present],
        pin_count=pin_count,
        is_skeleton=pin_count == 0 and len([
            name for name in present if name != 'pins']) <= 1,
    )
