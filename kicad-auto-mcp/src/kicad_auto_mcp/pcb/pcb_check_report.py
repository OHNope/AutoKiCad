"""Shared deterministic check report and bounded read-tool projection."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from .pcb_object_boxes import object_bbox
from .pcb_review_policy import policy_digest


class CheckReport:
    def __init__(self, board_hash: str, rules_digest: str, required: set[str]):
        self.required = required
        self.checks = {}
        self.findings = []
        self.evidence = {}
        self.boxes = {}
        self.ids_by_uuid = {}
        self.nets_by_id = {}
        self.objects_by_net = {}
        self.report = {"schema_version": "pcb_check_report.v1", "board_sha256": board_hash,
                       "design_rules_digest": rules_digest, "policy_digest": policy_digest(),
                       "checks": self.checks, "findings": self.findings, "evidence": self.evidence}

    def index_graph(self, graph: dict) -> None:
        for kind in ("footprints", "pads", "tracks", "arcs", "vias", "zones"):
            for row in graph["objects"].get(kind, []):
                oid = row["object_id"]
                if uuid := row.get("kicad_uuid"):
                    self.ids_by_uuid[uuid] = oid
                if net := row.get("net_name"):
                    self.nets_by_id[oid] = net
                    self.objects_by_net.setdefault(net, []).append(oid)
                box = object_bbox(kind, row)
                if box:
                    self.boxes[row["object_id"]] = box

    def check(self, key, status, *, reason="", level="must", mode="qualified", labels=()):
        self.checks[key] = {"check_id": key, "status": status, "reason": reason,
                            "level": level if status in {"fail", "unknown"} else None,
                            "provider_mode": mode, "findings": list(labels)}

    def finding(self, key, finding_id, message, fix_kind, action, *, level="must", outcome="fail",
                objects=(), nets=(), box=None):
        objects = [self.ids_by_uuid.get(oid, oid) for oid in objects]
        nets = list(nets) or sorted({self.nets_by_id[oid] for oid in objects if oid in self.nets_by_id})
        if box is None:
            boxes = [self.boxes[oid] for oid in objects if oid in self.boxes]
            if not boxes:
                boxes = [self.boxes[oid] for net in nets for oid in self.objects_by_net.get(net, [])
                         if oid in self.boxes]
            if boxes:
                box = [fn(b[i] for b in boxes) for i, fn in enumerate((min, min, max, max))]
        self.findings.append({"finding_id": finding_id, "check_id": key, "level": level,
                              "outcome": outcome, "bbox_mm": box, "objects": list(objects),
                              "nets": list(nets), "message": message,
                              "repair_hint": {"fix_kind": fix_kind, "action": action}})

    def finish(self) -> dict:
        for key, row in self.checks.items():
            if row["level"] == "must" and row["status"] in {"unknown", "fail"} and not any(
                    f["check_id"] == key and f["level"] == "must" for f in self.findings):
                self.finding(key, key + ".evidence", row["reason"] or f"{key} {row['status']}.",
                             "manual_review", "Inspect the check evidence and rerun.",
                             outcome=row["status"])
        outcomes = {row["status"] for key, row in self.checks.items() if key in self.required}
        outcomes.update(row["outcome"] for row in self.findings if row["level"] == "must")
        self.report["status"] = ("fail" if "fail" in outcomes else "unknown"
                                 if "unknown" in outcomes else "pass")
        return self.report


def must_items(report: dict) -> list[dict]:
    return [{key: row[key] for key in ("finding_id", "check_id", "bbox_mm", "repair_hint")}
            for row in report["findings"] if row["level"] == "must"]


def full_check_report(report: dict) -> dict:
    return {key: value for key, value in report.items() if key != "evidence"}


def compact_check_report(report: dict) -> dict[str, Any]:
    items = must_items(report)
    summary = {"status": report["status"],
               "checks": {k: v["status"] for k, v in report["checks"].items()},
               "should_counts": dict(Counter(row["check_id"] for row in report["findings"]
                                             if row["level"] == "should")),
               "must_items": items[:25], "must_truncated": max(0, len(items) - 25)}
    while len(json.dumps(summary, ensure_ascii=False).encode()) > 7200 and summary["must_items"]:
        summary["must_items"].pop()
        summary["must_truncated"] += 1
    return summary
