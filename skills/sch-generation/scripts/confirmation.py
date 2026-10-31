#!/usr/bin/env python3
"""Persistent project confirmation queue."""

from __future__ import annotations
import argparse, datetime as dt, hashlib, json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _kicad_auto_env  # noqa: E402,F401  (makes kicad_auto_mcp importable)
from kicad_auto_mcp.api import (  # noqa: E402
    write_json_atomic as write, CONFIRMATION_PROJECTION_SCHEMA, confirmation_state_projection,
    confirmation_state_sha256, TRANSCRIPTION_MISMATCH, TRANSCRIPTION_UNVERIFIED,
    TRANSCRIPTION_VERIFIED, compare_transcription, confirmation_decision_view, supersession_index,
    transcribed_table_keys, unverified_transcriptions, value_sha256,
)


def now(): return dt.datetime.now(dt.timezone.utc).isoformat()
def store_path(root): return Path(root).expanduser().resolve() / ".kicad-auto/confirmations/items.json"
def read(path):
    if not path.exists(): return {"schema_version": "confirmation_queue.v1", "items": []}
    with path.open(encoding="utf-8") as f: return json.load(f)
def digest(value): return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def add(args):
    path = store_path(args.project_root); queue = read(path)
    with Path(args.item).open(encoding="utf-8") as f: item = json.load(f)
    required = {"confirmation_id", "type", "blocking_level", "risk_level", "source_module", "summary", "options", "default_if_unanswered"}
    missing = sorted(required - item.keys())
    if missing: raise ValueError("missing fields: " + ", ".join(missing))
    if any(x.get("confirmation_id") == item["confirmation_id"] for x in queue["items"]): raise ValueError("duplicate confirmation_id")
    if {"supersedes", "superseded_by", "transcription_checks"} & item.keys():
        raise ValueError("supersedes/superseded_by/transcription_checks are written by decide --supersedes, supersede and verify-transcription")
    item.setdefault("status", "open"); item.setdefault("objects", []); item.setdefault("evidence", {})
    item.setdefault("recommended_option_id", None); item.setdefault("decision", None); item.setdefault("history", [])
    # A table the model transcribed next to a "use the cited source" option is not what the user
    # approves; mark it unverified until verify-transcription binds it to the source.
    tables = transcribed_table_keys(item)
    if tables:
        item["transcription_checks"] = {key: {"status": TRANSCRIPTION_UNVERIFIED, "table_sha256": value_sha256(item["evidence"][key]),
                                              "reason": "model transcription; not checked against the cited source"} for key in tables}
        print(f"warning: evidence {tables} marked unverified; the decision binds the cited source, not this transcription", file=sys.stderr)
    item["created_at"] = now(); item["input_hash"] = digest({k: v for k, v in item.items() if k not in {"history", "decision"}})
    queue["items"].append(item); write(path, queue); print(item["confirmation_id"]); return 0


def find(queue, identifier):
    item = next((x for x in queue["items"] if x.get("confirmation_id") == identifier), None)
    if not item: raise ValueError(f"confirmation not found: {identifier}")
    return item


def link_supersession(queue, new_id, old_ids, actor, reason):
    """Retire ``old_ids`` in favour of the decided ``new_id``; links are written on both sides."""
    new = find(queue, new_id)
    if new.get("superseded_by"): raise ValueError(f"{new_id} is itself superseded by {new['superseded_by']}")
    if new.get("status") != "decided" or not isinstance(new.get("decision"), dict): raise ValueError(f"{new_id} must be decided before it can supersede")
    for old_id in old_ids:
        old = find(queue, old_id)
        if old_id == new_id: raise ValueError("an item cannot supersede itself")
        if old.get("superseded_by") not in (None, new_id): raise ValueError(f"{old_id} is already superseded by {old['superseded_by']}")
        if old.get("superseded_by") == new_id: continue
        event = {"event": "superseded", "superseded_by": new_id, "previous_status": old.get("status"), "actor": actor, "reason": reason, "at": now()}
        old["superseded_by"] = new_id; old["status"] = "superseded"; old.setdefault("history", []).append(event)
        new.setdefault("supersedes", [])
        if old_id not in new["supersedes"]: new["supersedes"].append(old_id)
    new.setdefault("history", []).append({"event": "supersedes", "supersedes": list(old_ids), "actor": actor, "reason": reason, "at": now()})
    supersession_index(queue["items"])  # reject cycles before anything is written


def decide(args):
    path = store_path(args.project_root); queue = read(path)
    item = find(queue, args.id)
    if item.get("superseded_by"): raise ValueError(f"{args.id} is superseded by {item['superseded_by']}; decide that item instead")
    valid = {x.get("option_id") for x in item.get("options", [])}
    if args.option not in valid: raise ValueError("option is not declared by confirmation")
    decision = {"option_id": args.option, "actor": args.actor, "reason": args.reason, "decided_at": now(), "input_hash": item["input_hash"]}
    item["history"].append(decision); item["decision"] = decision; item["status"] = "decided"
    if args.supersedes: link_supersession(queue, args.id, args.supersedes, args.actor, args.reason)
    write(path, queue)
    unverified = unverified_transcriptions(item)
    if unverified: print(f"warning: {args.id} decides intent only; transcribed {sorted(unverified)} remain unverified", file=sys.stderr)
    print(json.dumps({**decision, "supersedes": item.get("supersedes", []), "unverified_transcriptions": unverified,
                      "confirmation_state_sha256": confirmation_state_sha256(queue)}, ensure_ascii=False))
    return 0


def supersede(args):
    path = store_path(args.project_root); queue = read(path)
    link_supersession(queue, args.id, args.supersedes, args.actor, args.reason)
    write(path, queue)
    print(json.dumps({"confirmation_id": args.id, "supersedes": find(queue, args.id)["supersedes"],
                      "confirmation_state_sha256": confirmation_state_sha256(queue)}, ensure_ascii=False))
    return 0


def verify_transcription(args):
    """Compare an evidence table with a hash-bound extraction from the cited source file."""
    root = Path(args.project_root).expanduser().resolve(); path = store_path(root); queue = read(path)
    item = find(queue, args.id); evidence = item.get("evidence") or {}
    if args.key not in evidence: raise ValueError(f"evidence has no key {args.key}")
    with Path(args.extraction).open(encoding="utf-8") as f: extraction = json.load(f)
    missing = sorted({"source_ref", "source_path", "source_sha256", "locator", "table"} - extraction.keys())
    if missing: raise ValueError("extraction missing fields: " + ", ".join(missing))
    # Keep the lexical path inside the project; project source links may point into the library.
    source = Path(os.path.normpath(root / extraction["source_path"]))
    if root not in (source, *source.parents): raise ValueError("extraction source_path must stay inside the project root")
    if not source.is_file(): raise ValueError(f"cited source file not found: {source}")
    actual = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    if actual != str(extraction["source_sha256"]):  # digests are always spelled sha256:<hex>
        raise ValueError(f"source_sha256 does not match {source} ({actual})")
    mismatches = compare_transcription(evidence[args.key], extraction["table"])
    status = TRANSCRIPTION_MISMATCH if mismatches else TRANSCRIPTION_VERIFIED
    check = {"status": status, "table_sha256": value_sha256(evidence[args.key]), "source_ref": extraction["source_ref"],
             "source_path": extraction["source_path"], "source_sha256": actual, "locator": extraction["locator"],
             "extracted_table": extraction["table"], "extraction_sha256": digest(extraction), "mismatches": mismatches,
             "actor": args.actor, "checked_at": now()}
    item.setdefault("transcription_checks", {})[args.key] = check
    declared = item.setdefault("transcribed_tables", [])
    if args.key not in declared: declared.append(args.key)
    item.setdefault("history", []).append({"event": "transcription_check", "key": args.key, "status": status, "actor": args.actor, "at": check["checked_at"]})
    write(path, queue)
    print(json.dumps({"confirmation_id": args.id, "key": args.key, "status": status, "mismatches": mismatches,
                      "confirmation_state_sha256": confirmation_state_sha256(queue)}, ensure_ascii=False, indent=2))
    if mismatches: print(f"error: {args.key} disagrees with {extraction['source_ref']}; supersede {args.id} with a corrected item", file=sys.stderr)
    return 2 if mismatches else 0


def view(args):
    print(json.dumps(confirmation_decision_view(read(store_path(args.project_root))), ensure_ascii=False, indent=2)); return 0


def hash_state(args):
    queue = read(store_path(args.project_root))
    print(json.dumps({
        "schema_version": CONFIRMATION_PROJECTION_SCHEMA,
        "confirmation_state_sha256": confirmation_state_sha256(queue),
        "projection": confirmation_state_projection(queue),
    }, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def list_items(args):
    items = read(store_path(args.project_root))["items"]
    if args.status: items = [x for x in items if x.get("status") == args.status]
    print(json.dumps(items, ensure_ascii=False, indent=2)); return 0


def main():
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="command", required=True)
    a = sub.add_parser("add"); a.add_argument("--project-root", required=True); a.add_argument("--item", required=True); a.set_defaults(func=add)
    d = sub.add_parser("decide"); d.add_argument("--project-root", required=True); d.add_argument("--id", required=True); d.add_argument("--option", required=True); d.add_argument("--actor", required=True); d.add_argument("--reason", required=True)
    d.add_argument("--supersedes", action="append", default=[], help="earlier confirmation_id this decision replaces (repeatable)"); d.set_defaults(func=decide)
    s = sub.add_parser("supersede", help="retire earlier items in favour of a decided item")
    s.add_argument("--project-root", required=True); s.add_argument("--id", required=True, help="the decided superseding item")
    s.add_argument("--supersedes", action="append", required=True, help="confirmation_id to retire (repeatable)")
    s.add_argument("--actor", required=True); s.add_argument("--reason", required=True); s.set_defaults(func=supersede)
    v = sub.add_parser("verify-transcription", help="bind an evidence table to a hash-checked extraction from its cited source")
    v.add_argument("--project-root", required=True); v.add_argument("--id", required=True); v.add_argument("--key", required=True, help="evidence key holding the table")
    v.add_argument("--extraction", required=True, help="JSON: source_ref, source_path, source_sha256, locator, table"); v.add_argument("--actor", required=True); v.set_defaults(func=verify_transcription)
    w = sub.add_parser("view", help="print active decisions with superseded items redirected"); w.add_argument("--project-root", required=True); w.set_defaults(func=view)
    l = sub.add_parser("list"); l.add_argument("--project-root", required=True); l.add_argument("--status"); l.set_defaults(func=list_items)
    h = sub.add_parser("hash", help="print the normalized confirmation projection and its hash")
    h.add_argument("--project-root", required=True); h.set_defaults(func=hash_state)
    args = p.parse_args()
    try: return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc: print(f"error: {exc}", file=sys.stderr); return 2
if __name__ == "__main__": raise SystemExit(main())
