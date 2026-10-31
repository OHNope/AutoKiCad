#!/usr/bin/env python3
"""Validate compact, hash-bound results from read-only component workers."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import file_sha256 as sha256  # noqa: E402


HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
CONFIDENCE = {"high", "medium", "low"}
STATUS = {"complete", "partial", "blocked", "failed"}


def safe_relative_path(value: object) -> bool:
    path = Path(value) if isinstance(value, str) and value else None
    return bool(path and not path.is_absolute() and ".." not in path.parts)


def _artifact_errors(value: object, label: str, root: Path | None) -> list[str]:
    if not isinstance(value, dict):
        return [f"{label} must be an object"]
    errors: list[str] = []
    path, digest = value.get("path", value.get("artifact_path")), value.get("sha256", value.get("artifact_sha256"))
    if not safe_relative_path(path):
        errors.append(f"{label} has unsafe artifact path")
    if not isinstance(digest, str) or not HASH.fullmatch(digest):
        errors.append(f"{label} has invalid SHA-256")
    if root and not errors:
        candidate = (root / path).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            errors.append(f"{label} escapes artifact root")
        else:
            if not candidate.is_file():
                errors.append(f"{label} artifact is missing")
            elif sha256(candidate) != digest:
                errors.append(f"{label} artifact hash mismatch")
    return errors


def validate_packet(packet: object, root: Path | None = None) -> list[str]:
    if not isinstance(packet, dict):
        return ["packet must be an object"]
    allowed = {
        "schema_version", "packet_id", "dispatch_sha256", "scope", "input_artifacts",
        "status", "confidence", "decisions", "failures", "evidence",
    }
    errors = [f"unknown packet fields: {sorted(set(packet) - allowed)}"] if set(packet) - allowed else []
    for key in allowed - {"dispatch_sha256"}:
        if key not in packet:
            errors.append(f"missing {key}")
    if packet.get("schema_version") != "component_decision_packet.v1":
        errors.append("unsupported schema_version")
    if not isinstance(packet.get("packet_id"), str) or not packet.get("packet_id").strip():
        errors.append("packet_id is required")
    if "dispatch_sha256" in packet and (
        not isinstance(packet["dispatch_sha256"], str) or not HASH.fullmatch(packet["dispatch_sha256"])
    ):
        errors.append("dispatch_sha256 must be a SHA-256 when supplied")
    if not isinstance(packet.get("scope"), str) or not packet.get("scope").strip() or len(packet.get("scope", "")) > 160:
        errors.append("scope must be a non-empty string of at most 160 characters")
    if packet.get("status") not in STATUS:
        errors.append("invalid status")
    if packet.get("confidence") not in CONFIDENCE:
        errors.append("invalid confidence")
    inputs = packet.get("input_artifacts")
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 24:
        errors.append("input_artifacts must contain 1..24 artifact references")
    else:
        errors.extend(error for index, item in enumerate(inputs) for error in _artifact_errors(item, f"input_artifacts[{index}]", root))
    evidence = packet.get("evidence")
    if not isinstance(evidence, list) or len(evidence) > 80:
        errors.append("evidence must contain at most 80 entries")
        evidence = []
    for index, item in enumerate(evidence):
        errors.extend(_artifact_errors(item, f"evidence[{index}]", root))
        if not isinstance(item, dict) or not isinstance(item.get("locator"), str) or not item["locator"].strip() or len(item["locator"]) > 240:
            errors.append(f"evidence[{index}] requires a bounded locator")
    for key, limit, text_key, exact_mpn in (("decisions", 40, "outcome", True), ("failures", 24, "reason", False)):
        items = packet.get(key)
        if not isinstance(items, list) or len(items) > limit:
            errors.append(f"{key} must contain at most {limit} entries")
            continue
        for index, item in enumerate(items):
            label = f"{key}[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{label} must be an object")
                continue
            allowed_item = {"id", text_key, "confidence", "evidence_refs"} | ({"exact_mpn"} if exact_mpn else set())
            if set(item) - allowed_item:
                errors.append(f"{label} has raw or unknown fields")
            required = allowed_item
            if not required.issubset(item):
                errors.append(f"{label} misses required fields")
            if not isinstance(item.get(text_key), str) or not item.get(text_key).strip() or len(item.get(text_key, "")) > 480:
                errors.append(f"{label}.{text_key} must be a bounded summary")
            if item.get("confidence") not in CONFIDENCE:
                errors.append(f"{label} has invalid confidence")
            refs = item.get("evidence_refs")
            if not isinstance(refs, list) or len(refs) > 12 or any(not isinstance(ref, int) or ref < 0 or ref >= len(evidence) for ref in refs):
                errors.append(f"{label} has invalid evidence_refs")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--packet", required=True, type=Path)
    parser.add_argument("--artifact-root", type=Path)
    args = parser.parse_args()
    packet_path = args.packet.expanduser().resolve()
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    errors = validate_packet(packet, args.artifact_root.expanduser().resolve() if args.artifact_root else None)
    print(json.dumps({"valid": not errors, "packet": str(packet_path), "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
