"""Canonical hash helpers for the public MCP contract.

Every digest stored in an artifact, manifest, receipt or response, and every
digest a caller passes in, is ``sha256:<64 lowercase hex>``; nothing accepts a
bare hex digest.  ``sha256_hex``/``digest_hex`` exist only to name things (a
content-addressed file, a cache key), never to store or compare a digest.
Standard library only, so skill scripts can import it.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any


SHA256_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")


def sha256_hex(value: bytes | bytearray | memoryview | str) -> str:
    """Bare hex, for content-addressed names and cache keys only."""
    return hashlib.sha256(value.encode() if isinstance(value, str) else bytes(value)).hexdigest()


def sha256_ref(value: bytes | bytearray | memoryview | str) -> str:
    return "sha256:" + sha256_hex(value)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


@lru_cache(maxsize=1024)
def _hash_file_revision(path: Path, revision: tuple[int, ...]) -> str:
    return file_sha256(path)


def file_revision(path: Path) -> tuple[int, ...]:
    """Identity of a file revision for process-local caches, including in-place edits."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def cached_file_sha256(path: str | Path) -> str:
    """Hash a file once per observed filesystem revision."""
    resolved = Path(path).resolve()
    return _hash_file_revision(resolved, file_revision(resolved))


def canonical_json_bytes(value: Any) -> bytes:
    """Whitespace-free, key-sorted UTF-8 JSON: the form semantic digests bind."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def canonical_json_sha256(value: Any) -> str:
    return sha256_ref(canonical_json_bytes(value))


_MPN_SEPARATORS = re.compile(r"[/\\\s]+")


def normalize_mpn(mpn: str) -> str:
    """The comparison form of an MPN: casefolded, with ``/``, ``\\`` and whitespace as ``-``.

    Vendors and file names spell one part differently (``MCP2562-E/SN`` on the schematic,
    ``MCP2562-E-SN`` in an LCSC datasheet name and the global library), so every MPN comparison
    and the binding key go through this one form.
    """
    return _MPN_SEPARATORS.sub("-", str(mpn).strip().casefold())


def same_mpn(left: Any, right: Any) -> bool:
    """True when two MPN spellings name the same part; empty values equal only each other."""
    return normalize_mpn(left or "") == normalize_mpn(right or "")


def component_binding_key(exact_mpn: str, symbol_lib_id: str, footprint_lib_id: str) -> str:
    """Identity of one exact MPN + symbol + footprint tuple, shared by resolution receipts,
    source evidence, placement semantics and the global library.  The MPN is bound in its
    ``normalize_mpn`` form, so separator spellings of one part share a key."""
    return "component-binding.v1:" + sha256_hex(canonical_json_bytes({
        "exact_mpn": normalize_mpn(exact_mpn),
        "symbol_lib_id": str(symbol_lib_id).strip(),
        "footprint_lib_id": str(footprint_lib_id).strip(),
    }))


# Parts that are copper or mechanical features of the board itself.  They have no manufacturer
# part number, so their display Value ("U0TXD", "CAN_TERM") must never stand in for one.
_NO_MPN_SYMBOL_PREFIXES = ("power:", "Jumper:SolderJumper", "Mechanical:MountingHole",
                           "Mechanical:Fiducial", "Device:NetTie", "NetTie:")
_NO_MPN_FOOTPRINT_PREFIXES = ("Jumper:SolderJumper", "TestPoint:TestPoint_Pad",
                              "TestPoint:TestPoint_THTPad", "TestPoint:TestPoint_Plated_Hole",
                              "MountingHole:", "Fiducial:", "NetTie:")
_PLACEHOLDER_MPN = re.compile(r"^generic(?:[-_ ]|$)", re.IGNORECASE)

#: The ``datasheet_evidence_hash`` of a generic part (``exact_mpn`` null: passives chosen by value,
#: test points, jumpers, mounting holes).  Such a part has no datasheet; its evidence is the KiCad
#: library contract the resolution receipt already binds (symbol, footprint, table and index
#: hashes).  This fixed marker says exactly that, so no run hashes an unrelated file to fill the
#: field.  It is the sha256 of the canonical JSON of GENERIC_PART_EVIDENCE.
GENERIC_PART_EVIDENCE = {"schema_version": "generic_part_evidence.v1",
                         "evidence": "kicad_library_contract"}
GENERIC_PART_EVIDENCE_HASH = canonical_json_sha256(GENERIC_PART_EVIDENCE)


def non_mpn_reason(exact_mpn: str | None, symbol_lib_id: str | None = None,
                   footprint_lib_id: str | None = None) -> str | None:
    """Why ``exact_mpn`` cannot be a manufacturer part number for this part, or None.

    Generic board features (test pads, solder jumpers, mounting holes, fiducials, net ties) bind
    with ``exact_mpn=null``; a placeholder such as ``generic-R`` is not an MPN either.
    """
    mpn = str(exact_mpn or "").strip()
    if not mpn:
        return None
    if _PLACEHOLDER_MPN.match(mpn):
        return f"{mpn!r} is a placeholder, not a manufacturer part number"
    symbol = str(symbol_lib_id or "")
    footprint = str(footprint_lib_id or "")
    if symbol.startswith(_NO_MPN_SYMBOL_PREFIXES) or footprint.startswith(_NO_MPN_FOOTPRINT_PREFIXES):
        return (f"{symbol or footprint} is a generic board feature with no manufacturer part "
                f"number; {mpn!r} would be its display Value, not an MPN")
    return None


def require_digest(value: Any, *, field: str = "hash") -> str:
    """Return ``value`` if it is a canonical digest; anything else is an error."""
    if not isinstance(value, str) or not SHA256_PATTERN.fullmatch(value):
        raise ValueError(f"{field} must be sha256:<64 lowercase hex characters>")
    return value


def digest_hex(digest: str) -> str:
    """The hex part of a canonical digest, for naming a content-addressed file."""
    return require_digest(digest, field="digest").removeprefix("sha256:")


__all__ = ["SHA256_PATTERN", "canonical_json_bytes", "canonical_json_sha256",
           "component_binding_key", "digest_hex", "file_sha256", "require_digest",
           "sha256_hex", "sha256_ref"]
