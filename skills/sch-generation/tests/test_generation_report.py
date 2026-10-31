from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import jsonschema


SKILL = Path(__file__).parents[1]
SCRIPT_DIR = SKILL / "scripts"
SPEC = importlib.util.spec_from_file_location("sch_generation_report_builder", SCRIPT_DIR / "report_builder.py")
report_builder = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(report_builder)

BUNDLE_SPEC = importlib.util.spec_from_file_location("sch_generation_bundle_for_report", SCRIPT_DIR / "bundle.py")
bundle = importlib.util.module_from_spec(BUNDLE_SPEC)
assert BUNDLE_SPEC.loader is not None
BUNDLE_SPEC.loader.exec_module(bundle)


def test_report_binds_source_url_page_screenshot_and_global_cache_marker(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    schematic = root / "main.kicad_sch"
    schematic.write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(type("Args", (), {
        "project_root": str(root), "schematic": schematic.name, "generation_id": "gen-report",
        "topology_fingerprint": "topology-1",
    })())
    staging = root / ".kicad-auto/staging/gen-report"

    pdf = root / "docs" / "u1.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"pdf placeholder")
    cache_root = tmp_path / "global-library" / "assets" / "pdf" / "asset-1"
    page = cache_root / "pages" / "images" / "page-0012.png"
    page.parent.mkdir(parents=True)
    page.write_bytes(b"PNG page 12")
    source_document = bundle.load(staging / "source_refs.json")
    source_document["items"] = [{
        "source_id": "source.u1.datasheet",
        "kind": "datasheet",
        "title": "U1 datasheet",
        "mpn": "U1-EXACT",
        "url": "https://vendor.example/u1.pdf",
        "local_path": str(pdf.relative_to(root)),
        "sha256": bundle.sha256(pdf),
        "cache_key": "source-cache.v1:test",
        "cache_status": "hit",
        "asset_root": str(cache_root),
        "pdf_page": 12,
        "section": "Recommended application circuit",
    }]
    bundle.write_json_atomic(staging / "source_refs.json", source_document)
    bundle.write_json_atomic(staging / "parameter_results.json", {
        "schema_version": "parameter_results.v1", "generation_id": "gen-report", "items": [{
            "param_id": "param.u1.decoupling",
            "message": "Use the recommended local decoupling network.",
            "source_refs": ["source.u1.datasheet"],
            "evidence_refs": ["profile.u1.decoupling"],
            "status": "defaulted",
        }],
    })

    report = report_builder.build_report(staging, "partial")

    assert report["sources"][0]["url"] == "https://vendor.example/u1.pdf"
    assert report["sources"][0]["locator"]["pdf_pages"] == [12]
    assert report["sources"][0]["provenance"]["origin"] == "global_library_cache"
    assert report["sources"][0]["provenance"]["global_cache"] is True
    assert report["evidence"][0]["locator"]["pdf_page"] == 12
    asset = report["evidence"][0]["assets"][0]
    assert asset["page"] == 12
    assert (staging / asset["path"]).read_bytes() == b"PNG page 12"
    assert report["sources"][0]["used_by"]
    assert all(item["kind"] != "generation_report" for item in report["artifacts"])
    markdown = (staging / "generation_report.md").read_text(encoding="utf-8")
    assert "PDF p.12" in markdown
    assert "https://vendor.example/u1.pdf" in markdown

    schema = json.loads((SKILL / "references/schemas/sch_generation_report.v1.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(
        json.loads((staging / "generation_report.json").read_text(encoding="utf-8"))
    )


def test_report_does_not_hide_missing_datasheet_page_locator(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    bundle.init(type("Args", (), {
        "project_root": str(root), "schematic": "main.kicad_sch", "generation_id": "gen-gap",
        "topology_fingerprint": "",
    })())
    staging = root / ".kicad-auto/staging/gen-gap"
    source_document = bundle.load(staging / "source_refs.json")
    source_document["items"] = [{
        "source_id": "source.u2.datasheet", "kind": "datasheet", "title": "U2 datasheet",
        "url": "https://vendor.example/u2.pdf", "mpn": "U2-EXACT",
    }]
    bundle.write_json_atomic(staging / "source_refs.json", source_document)

    report = report_builder.build_report(staging, "blocked")

    assert any("no PDF page locator" in item for item in report["unresolved"])
    assert report["sources"][0]["assets"] == []


def test_export_copies_published_reports_to_a_committed_visible_directory(tmp_path: Path) -> None:
    import subprocess

    root = tmp_path / "project"
    bundle_dir = root / ".kicad-auto" / "generations" / "gen-export"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "generation_report.md").write_text(
        "# report\n![page 2](report-assets/src/page-0002.png)\n", encoding="utf-8")
    review_dir = root / ".kicad-auto" / "reviews" / "review-1"
    review_dir.mkdir(parents=True)
    (review_dir / "sch_review.json").write_text(json.dumps({
        "project": {"generation_id": "gen-export"},
        "gate_result": {"status": "fail", "sch2pcb_allowed": False, "reasons": ["blocking items"]},
        "erc": {"clean": True},
        "review_items": [{"review_id": "sch.x", "level": "must", "category": "erc",
                          "message": "U1.3 unconnected", "blocking_level": "blocks_sch2pcb"}],
    }), encoding="utf-8")
    for command in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"],
                    ["config", "user.name", "t"], ["commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *command], cwd=root, check=True)
    (root / "unrelated.txt").write_text("dirty", encoding="utf-8")

    result = report_builder.export_reports(root, "gen-export", "review-1")

    exported = root / "reports" / "gen-export"
    assert result["project_root"] == str(root.resolve()) and result["git_branch"] == "main"
    assert result["files"] == [str(exported / "generation_report.md"),
                               str(exported / "review_summary.md")]
    report = (exported / "generation_report.md").read_text(encoding="utf-8")
    assert "](../../.kicad-auto/generations/gen-export/report-assets/src/page-0002.png)" in report
    summary = (exported / "review_summary.md").read_text(encoding="utf-8")
    assert "sch2pcb_allowed: **false**" in summary and "U1.3 unconnected" in summary
    committed = subprocess.run(["git", "show", "--name-only", "--format=", "HEAD"], cwd=root,
                               capture_output=True, text=True, check=True).stdout.split()
    assert committed == ["reports/gen-export/generation_report.md",
                         "reports/gen-export/review_summary.md"]
    assert result["git_checkpoint"]["committed"] is True
    # Only the exported files were committed; the user's other work stays untouched.
    status = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True,
                            text=True, check=True).stdout
    assert "unrelated.txt" in status
