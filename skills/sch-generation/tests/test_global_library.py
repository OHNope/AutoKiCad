import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from kicad_auto_mcp.api import (  # noqa: E402
    GlobalBindingRetiredError, cache_pdf_assets, component_binding_key, find_extraction,
    find_kicad_bindings, find_sources, import_paths, materialize_component_reference,
    materialize_component_sources, materialize_extraction, materialize_source, non_mpn_reason,
    publish_extraction, publish_extraction_data, publish_kicad_binding, publish_kicad_resource,
    publish_source_directory, reinstate_kicad_binding, resolve_datasheet_resources,
    retire_kicad_binding, retired_binding_exclusions, source_acquisition_preflight,
)
from source_store import _add as add_source_result  # noqa: E402
from source_store import _ingest_private as ingest_private  # noqa: E402
from source_store import add as add_source  # noqa: E402
from source_store import source_store_batch  # noqa: E402


def _initialize_git_repository(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)


def _write_test_pdf(path: Path, texts: list[str]) -> None:
    font_object = 3 + 2 * len(texts)
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * index} 0 R" for index in range(len(texts)))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(texts)} >>".encode())
    for index, text in enumerate(texts):
        page_object = 3 + 2 * index
        content_object = page_object + 1
        objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                        f"/Resources << /Font << /F1 {font_object} 0 R >> >> "
                        f"/Contents {content_object} 0 R >>").encode())
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend((f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                 f"startxref\n{xref}\n%%EOF\n").encode())
    path.write_bytes(data)


def test_global_library_imports_sources_artifacts_and_materializes(tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    project = tmp_path / "origin"
    source_dir = project / ".kicad-auto" / "sources" / "source.demo.datasheet"
    source_dir.mkdir(parents=True)
    payload = source_dir / "demo.bin"
    payload.write_bytes(b"pdf-data")
    (source_dir / "source.json").write_text(json.dumps({
        "schema_version": "source_ref.v1", "source_id": "source.demo.datasheet",
        "kind": "datasheet", "mpn": "DEMO-1", "manufacturer": "Demo",
        "local_path": ".kicad-auto/sources/source.demo.datasheet/demo.bin",
        "sha256": "placeholder",
    }), encoding="utf-8")
    staging = project / ".kicad-auto" / "staging" / "gen-1"
    staging.mkdir(parents=True)
    (staging / "footprint_assignment.json").write_text(json.dumps({
        "schema_version": "footprint_assignment.v1", "generation_id": "gen-1",
        "items": [{"exact_mpn": "DEMO-1", "symbol_lib_id": "Demo:Part",
                   "footprint_lib_id": "Demo:Package"}],
    }), encoding="utf-8")

    result = import_paths([source_dir.parent, staging], dry_run=False)
    materialized = materialize_source("source.demo.datasheet", tmp_path / "consumer")
    manifest = json.loads((global_root / "manifest.json").read_text(encoding="utf-8"))

    assert result["success"] is True
    assert manifest["components"]["demo-1"]["sources"] == ["source.demo.datasheet"]
    assert manifest["components"]["demo-1"]["artifacts"]
    assert materialized["materialized_from_global"] is True
    assert (global_root / "components" / "DEMO-1" / "sources" /
            "source.demo.datasheet" / "demo.bin").read_bytes() == b"pdf-data"
    materialized_path = Path(tmp_path / "consumer" / materialized["local_path"])
    assert materialized_path.is_symlink()
    assert materialized_path.read_bytes() == b"pdf-data"
    source_record = find_sources("demo-1", "datasheet")[0]
    assert source_record["source_id"] == "source.demo.datasheet"
    assert source_record["cache_key"].startswith("source-cache.v1:")
    assert source_record["cache_status"] == "hit"
    preflight = source_acquisition_preflight("DEMO-1", "datasheet")
    assert preflight["cache_key"] == source_record["cache_key"]
    assert preflight["cache_status"] == "hit"
    assert materialize_component_sources("DEMO-1", tmp_path / "consumer-2", "datasheet")[0][
        "materialized_from_global"
    ] is True

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network used")))
    result = add_source(SimpleNamespace(
        kind="datasheet", mpn="DEMO-1", revision="", force_refresh=False,
        project_root=str(tmp_path / "consumer-3"), file=None,
        url="https://invalid.example/demo.pdf", source_id=None, manufacturer="Demo",
        profile_id=None,
    ))
    assert result == 0
    assert next((tmp_path / "consumer-3" / ".kicad-auto" / "sources").glob("*/demo.bin")).is_symlink()


def test_global_extraction_is_content_addressed_and_resolvable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    extraction = tmp_path / "DEMO-1.json"
    extraction.write_text('{"mpn":"DEMO-1","pins":[]}', encoding="utf-8")

    published = publish_extraction("DEMO-1", extraction)
    fallback = resolve_datasheet_resources("DEMO-1")

    assert published["sha256"].startswith("sha256:")
    assert find_extraction("demo-1").read_text(encoding="utf-8") == extraction.read_text(encoding="utf-8")
    assert fallback["read_order"][-1] == "original_pdf"
    assert fallback["structured_extractions"][0]["path"] == str(find_extraction("DEMO-1"))


def test_generated_extraction_is_written_globally_and_project_gets_symlink(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    published = publish_extraction_data("GLOBAL-ONLY-1", {"mpn": "GLOBAL-ONLY-1", "pins": []})
    project_path = tmp_path / "project" / "datasheets" / "extracted" / "GLOBAL-ONLY-1.json"

    materialized = materialize_extraction("GLOBAL-ONLY-1", project_path)

    assert published["origin_path"] is None
    assert project_path.is_symlink()
    assert project_path.resolve().is_relative_to(global_root)
    assert json.loads(project_path.read_text(encoding="utf-8"))["mpn"] == "GLOBAL-ONLY-1"
    assert materialized["materialization"] == "symlink"
    assert not list((global_root / ".incoming").glob("extraction-*.json"))


def test_republished_extraction_supersedes_record_and_keeps_sibling_resources(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    origin = tmp_path / "origin"
    source_dir = origin / ".kicad-auto" / "sources" / "source.demo.datasheet"
    source_dir.mkdir(parents=True)
    (source_dir / "demo.bin").write_bytes(b"pdf-data")
    (source_dir / "source.json").write_text(json.dumps({
        "schema_version": "source_ref.v1", "source_id": "source.demo.datasheet",
        "kind": "datasheet", "mpn": "REPUB-1", "manufacturer": "Demo",
        "local_path": ".kicad-auto/sources/source.demo.datasheet/demo.bin",
        "sha256": "placeholder",
    }), encoding="utf-8")
    import_paths([source_dir.parent], dry_run=False)
    profile_record = next((global_root / "records" / "semantic_profiles").glob("*.json"))
    component = global_root / "components" / "REPUB-1"
    consumer = tmp_path / "consumer" / "datasheets" / "extracted" / "REPUB-1.json"

    skeleton = publish_extraction_data("REPUB-1", {"mpn": "REPUB-1", "pins": []})
    materialize_extraction("REPUB-1", consumer)
    profile_before = json.loads(profile_record.read_text(encoding="utf-8"))
    complete = publish_extraction_data(
        "REPUB-1", {"mpn": "REPUB-1", "pins": [{"number": "1", "name": "GND"}]})
    profile_after = json.loads(profile_record.read_text(encoding="utf-8"))

    assert complete["sha256"] != skeleton["sha256"]
    assert find_extraction("REPUB-1") == global_root / complete["global_blob"]
    assert json.loads((component / "datasheet-extractions" /
                       "REPUB-1.json").read_text(encoding="utf-8"))["pins"]
    assert (component / "sources" / "source.demo.datasheet" / "demo.bin").read_bytes() == b"pdf-data"

    # The profile names the extraction by stable component key, so republishing rewrites
    # the record without changing anything that identifies which revision it describes.
    assert profile_after["datasheet_extractions"] == profile_before["datasheet_extractions"]
    assert profile_after["updated_at"] > profile_before["updated_at"]
    assert ({key: value for key, value in profile_after.items() if key != "updated_at"} ==
            {key: value for key, value in profile_before.items() if key != "updated_at"})

    # The superseded blob is retained rather than collected, so a project link materialized
    # before the republish keeps resolving -- to the old payload, until it is refreshed.
    assert (global_root / skeleton["global_blob"]).is_file()
    assert consumer.resolve() == (global_root / skeleton["global_blob"]).resolve()
    assert json.loads(consumer.read_text(encoding="utf-8"))["pins"] == []
    materialize_extraction("REPUB-1", consumer)
    assert consumer.resolve() == (global_root / complete["global_blob"]).resolve()

    republished = publish_extraction_data(
        "REPUB-1", {"mpn": "REPUB-1", "pins": [{"number": "1", "name": "GND"}]})
    assert republished["global_blob"] == complete["global_blob"]
    assert len(list((global_root / "blobs").rglob("*.json"))) == 2


def test_private_source_is_a_machine_local_project_asset_not_global_library(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    project = tmp_path / "project"
    _initialize_git_repository(project)
    source = tmp_path / "vendor-note.txt"
    source.write_text("Private package guidance", encoding="utf-8")
    args = SimpleNamespace(
        project_root=str(project), file=str(source), stdin=False, filename=None,
        kind="private_vendor_material", mpn="PRIVATE-1", manufacturer="Vendor",
        revision="A", title="Private package note", locator="section 2",
    )

    first = ingest_private(args)
    second = ingest_private(args)

    stored = project / first["item"]["local_path"]
    registry = json.loads((project / ".kicad-auto/sources/private/registry.json").read_text())
    assert first["status"] == "persisted"
    assert second["status"] == "already_persisted"
    assert first["network_accessed"] is False
    assert stored.read_text(encoding="utf-8") == "Private package guidance"
    assert not stored.is_symlink()
    assert first["item"]["visibility"] == "project_private"
    staged_paths = subprocess.run(
        ["git", "-C", str(project), "diff", "--cached", "--name-only"],
        text=True, capture_output=True, check=True,
    ).stdout.splitlines()
    assert staged_paths == []
    assert not (project / "sources").exists()
    assert registry["items"] == [{
        "source_id": first["item"]["source_id"], "mpn": "PRIVATE-1",
        "kind": "private_vendor_material", "local_path": first["item"]["local_path"],
        "sha256": first["item"]["sha256"], "visibility": "project_private",
    }]
    assert not global_root.exists()
    with pytest.raises(ValueError, match="must not be published"):
        publish_source_directory(stored.parent.parent)


def test_private_source_ingests_when_local_state_is_git_excluded(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _initialize_git_repository(project)
    (project / ".git" / "info" / "exclude").write_text(".kicad-auto/\n", encoding="utf-8")
    source = tmp_path / "vendor-note.txt"
    source.write_text("Private note", encoding="utf-8")
    args = SimpleNamespace(
        project_root=str(project), file=str(source), stdin=False, filename=None,
        kind="private_vendor_material", mpn="PRIVATE-1", manufacturer="",
        revision="", title=None, locator=None,
    )

    result = ingest_private(args)

    assert result["status"] == "persisted"
    assert (project / result["item"]["local_path"]).read_text(encoding="utf-8") == "Private note"


def test_private_source_without_an_mpn_is_retained_but_unbound(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _initialize_git_repository(project)
    source = tmp_path / "vendor-note.txt"
    source.write_text("Private note without an identified part", encoding="utf-8")
    args = SimpleNamespace(
        project_root=str(project), file=str(source), stdin=False, filename=None,
        kind="private_vendor_material", mpn="", manufacturer="",
        revision="", title=None, locator=None,
    )

    result = ingest_private(args)

    assert result["status"] == "persisted"
    assert result["item"]["status"] == "unbound"
    assert result["item"]["cache_key"] is None

    args.mpn = "PRIVATE-1"
    bound = ingest_private(args)
    registry = json.loads((project / ".kicad-auto/sources/private/registry.json").read_text())

    assert bound["item"]["status"] == "persisted"
    assert bound["item"]["mpn"] == "PRIVATE-1"
    assert registry["items"][0]["mpn"] == "PRIVATE-1"


def test_unknown_source_kind_is_refused_before_publication(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    source = tmp_path / "drawing.pdf"
    _write_test_pdf(source, ["Drawing"])
    args = SimpleNamespace(
        kind="drawing", mpn="KIND-1", revision="", force_refresh=False,
        project_root=str(tmp_path / "project"), file=str(source), url=None, source_id=None,
        manufacturer="Demo", profile_id=None, stdin=False, filename=None, title=None, locator=None,
    )

    with pytest.raises(ValueError, match="unknown_source_kind"):
        add_source_result(args)
    with pytest.raises(ValueError, match="unknown_source_kind"):
        ingest_private(args)
    assert find_sources("KIND-1", "drawing") == []


def test_source_add_retry_reports_partial_recovery_then_already_materialized(
        tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    source = tmp_path / "demo.pdf"
    _write_test_pdf(source, ["Retry datasheet"])
    project = tmp_path / "project"
    args = SimpleNamespace(
        kind="datasheet", mpn="RETRY-1", revision="A", force_refresh=False,
        project_root=str(project), file=str(source), url=None, source_id=None,
        manufacturer="Demo", profile_id=None,
    )

    first = add_source_result(args)
    payload = next((project / ".kicad-auto" / "sources").glob("*/demo.pdf"))
    payload.unlink()
    recovered = add_source_result(args)
    repeated = add_source_result(args)

    assert first["status"] == "materialized"
    assert recovered["status"] == "partial_recovered"
    assert payload.is_symlink()
    assert repeated["status"] == "already_materialized"
    # A local file has no public URL: it stays in .kicad-auto and is never exported.
    assert not (project / "sources").exists()
    assert not (project / "datasheets").exists()

    # The payload is ingested globally first and only linked into the project.
    assert payload.resolve().is_relative_to(tmp_path / "global")
    assert not list(project.rglob("*.download"))
    assert not list((tmp_path / "global" / ".incoming").glob("source-*"))


def test_public_source_materialization_exports_a_real_file_to_sources(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    origin = tmp_path / "origin"
    source_dir = origin / ".kicad-auto" / "sources" / "source.datasheet.abc"
    source_dir.mkdir(parents=True)
    _write_test_pdf(source_dir / "document", ["Vendor drawing"])
    (source_dir / "source.json").write_text(json.dumps({
        "schema_version": "source_ref.v1", "source_id": "source.datasheet.abc",
        "kind": "datasheet", "mpn": "PUB-1", "manufacturer": "Vendor",
        "original_url": "https://vendor.example/product/document?id=1",
        "local_path": ".kicad-auto/sources/source.datasheet.abc/document",
        "sha256": "placeholder",
    }), encoding="utf-8")
    import_paths([source_dir.parent], dry_run=False)
    project = tmp_path / "consumer"

    first = materialize_source("source.datasheet.abc", project)
    second = materialize_source("source.datasheet.abc", project)

    exported = project / "sources" / "document.pdf"
    assert first["project_export"] == {"status": "create", "path": "sources/document.pdf"}
    assert second["project_export"]["status"] == "unchanged"
    assert exported.is_file() and not exported.is_symlink()
    assert exported.read_bytes() == (project / first["local_path"]).read_bytes()
    assert (project / first["local_path"]).is_symlink()
    assert sorted(path.name for path in (project / "sources").iterdir()) == ["document.pdf"]
    assert not (project / "datasheets").exists()


def test_source_store_batch_is_per_item_and_idempotent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    source = tmp_path / "batch.bin"
    source.write_bytes(b"batch")
    project = tmp_path / "project"
    items = [
        {"kind": "reference_design", "mpn": "BATCH-1", "file": str(source)},
        {"kind": "datasheet", "mpn": "", "file": str(source)},
    ]

    first = source_store_batch(str(project), items)
    second = source_store_batch(str(project), items[:1])

    assert first["success"] is False
    assert first["items"][0]["status"] == "materialized"
    assert first["items"][1]["status"] == "blocked"
    assert second["success"] is True
    assert second["items"][0]["status"] == "already_materialized"


def test_materialize_source_atomically_updates_existing_symlink_on_refresh(
        tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    project = tmp_path / "project"
    source_id = "source.reference.stable"
    first = tmp_path / "first" / "reference.bin"
    second = tmp_path / "second" / "reference.bin"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"first revision")
    second.write_bytes(b"second revision")

    for path, revision in ((first, "A"), (second, "B")):
        assert add_source(SimpleNamespace(
            kind="reference_design", mpn="REFRESH-1", revision=revision,
            force_refresh=revision == "B", project_root=str(project), file=str(path),
            url=None, source_id=source_id, manufacturer="Demo", profile_id=None,
        )) == 0

    links = list((project / ".kicad-auto" / "sources" / source_id).glob("*.bin"))
    assert len(links) == 1
    current = links[0]
    assert current.is_symlink()
    assert current.read_bytes() == b"second revision"


def test_pdf_assets_persist_page_text_images_and_original_fallback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    pdf = tmp_path / "demo.pdf"
    _write_test_pdf(pdf, ["Datasheet page one", "Datasheet page two"])

    assets = cache_pdf_assets(pdf)

    asset_root = tmp_path / "global" / assets["asset_root"]
    assert assets["page_count"] == 2
    assert len(assets["page_text"]) == len(assets["page_images"]) == 2
    assert "Datasheet page one" in (asset_root / assets["page_text"][0]).read_text(encoding="utf-8")
    assert (asset_root / assets["page_images"][1]).is_file()


def test_kicad_resources_and_component_reference_are_symlinked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    symbol = tmp_path / "demo.kicad_sym"
    footprint = tmp_path / "demo.kicad_mod"
    symbol.write_text('(kicad_symbol_lib (symbol "Demo"))', encoding="utf-8")
    footprint.write_text('(footprint "Demo")', encoding="utf-8")
    symbol_record = publish_kicad_resource(
        "DEMO-1", "symbol", "Demo:Part", symbol, {"pins": []}, table_source="global"
    )
    footprint_record = publish_kicad_resource(
        "DEMO-1", "footprint", "Demo:Package", footprint, {"pads": []}, table_source="global"
    )
    binding = publish_kicad_binding(
        "DEMO-1", symbol_record["resource_id"], footprint_record["resource_id"],
        {"valid": True, "symbol_lib_id": "Demo:Part", "footprint_lib_id": "Demo:Package"},
        "test",
    )

    reference = materialize_component_reference("DEMO-1", tmp_path / "project")

    assert {item["kind"] for item in reference["resources"]} == {
        "symbol", "footprint", "semantic_profile"
    }
    assert all((tmp_path / "project" / item["path"]).is_symlink() for item in reference["resources"])
    assert reference["component_bindings"][0]["exact_mpn"] == "DEMO-1"
    assert reference["component_bindings"][0]["binding_key"] == component_binding_key(
        "DEMO-1", "Demo:Part", "Demo:Package",
    )
    assert binding["binding_key"] == reference["component_bindings"][0]["binding_key"]
    component_root = tmp_path / "global" / "components" / "DEMO-1"
    assert (component_root / "kicad" / "symbols" / "Demo__Part.kicad_sym").is_file()
    assert (component_root / "kicad" / "footprints" / "Demo__Package.kicad_mod").is_file()


def _publish_demo_bindings(tmp_path: Path) -> tuple[dict, dict]:
    """One symbol bound to a mirrored footprint and to its corrected successor."""
    symbol = tmp_path / "demo.kicad_sym"
    symbol.write_text('(kicad_symbol_lib (symbol "Demo"))', encoding="utf-8")
    symbol_id = publish_kicad_resource("DEMO-1", "symbol", "Demo:Part", symbol, {"pins": []}, table_source="global")
    bindings = []
    for name in ("Mirrored", "Correct"):
        footprint = tmp_path / f"{name}.kicad_mod"
        footprint.write_text(f'(footprint "{name}")', encoding="utf-8")
        resource = publish_kicad_resource("DEMO-1", "footprint", f"Demo:{name}", footprint,
                                          {"pads": []}, table_source="global")
        bindings.append(publish_kicad_binding(
            "DEMO-1", symbol_id["resource_id"], resource["resource_id"],
            {"valid": True, "symbol_lib_id": "Demo:Part", "footprint_lib_id": f"Demo:{name}"},
            "test",
        ))
    return bindings[0], bindings[1]


def test_retired_binding_is_excluded_auditable_and_reversible(tmp_path: Path, monkeypatch) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(global_root))
    mirrored, correct = _publish_demo_bindings(tmp_path)
    project = tmp_path / "project"
    before = materialize_component_reference("DEMO-1", project)
    assert len(before["component_bindings"]) == 2

    with pytest.raises(ValueError, match="superseded_by"):
        retire_kicad_binding(mirrored["binding_id"], reason="r", actor="a",
                             superseded_by=mirrored["binding_id"], dry_run=False)
    result = retire_kicad_binding(
        mirrored["binding_id"], reason="pin numbering mirrored", actor="tester",
        superseded_by=correct["binding_id"], retire_footprint=True, dry_run=False
    )
    assert result["status"] == "retired" and result["active_bindings"] == 1

    assert [item["binding_id"] for item in find_kicad_bindings("DEMO-1")] == [correct["binding_id"]]
    audited = {item["binding_id"]: item for item in find_kicad_bindings("DEMO-1", include_retired=True)}
    assert audited[mirrored["binding_id"]]["retired_by"] == "tester"
    assert audited[mirrored["binding_id"]]["superseded_by"] == correct["binding_id"]
    exclusions = retired_binding_exclusions("DEMO-1", "Demo:Part")
    assert exclusions["footprints"]["Demo:Mirrored"]["superseded_by_footprint_lib_id"] == "Demo:Correct"
    assert retired_binding_exclusions("DEMO-2", "Demo:Part")["footprints"] == {}

    view = global_root / "components" / "DEMO-1" / "kicad"
    assert [path.name for path in (view / "footprints").glob("*.kicad_mod")] == ["Demo__Correct.kicad_mod"]
    assert (view / "retired" / "footprints" / "Demo__Mirrored.kicad_mod").is_file()
    assert len(list((view / "bindings").iterdir())) == 1
    assert len(list((view / "retired" / "bindings").iterdir())) == 1
    profile = json.loads((global_root / "components" / "DEMO-1" / "semantics" /
                          "component_semantic_profile.json").read_text(encoding="utf-8"))
    assert [item["footprint_lib_id"] for item in profile["binding_evidence"]] == ["Demo:Correct"]
    assert profile["retired_bindings"][0]["retired_reason"] == "pin numbering mirrored"

    after = materialize_component_reference("DEMO-1", project)
    assert [item["footprint_lib_id"] for item in after["component_bindings"]] == ["Demo:Correct"]
    assert after["retired_component_bindings"][0]["binding_id"] == mirrored["binding_id"]
    footprint_links = [project / item["path"] for item in after["resources"]
                       if item["kind"] == "footprint"]
    assert [path.resolve().read_text(encoding="utf-8") for path in footprint_links] == [
        '(footprint "Correct")'
    ]
    links = project / Path(after["resources"][0]["path"]).parent
    assert len(list(links.iterdir())) == len(after["resources"])

    # A later resolution must not resurrect the retired binding or footprint for this MPN.
    with pytest.raises(GlobalBindingRetiredError):
        publish_kicad_binding("DEMO-1", mirrored["symbol_resource_id"],
                              mirrored["footprint_resource_id"], mirrored["contract"], "test")
    with pytest.raises(GlobalBindingRetiredError):
        publish_kicad_resource("DEMO-1", "footprint", "Demo:Mirrored",
                               tmp_path / "Mirrored.kicad_mod", {"pads": []}, table_source="global")
    publish_kicad_resource("DEMO-2", "footprint", "Demo:Mirrored",
                           tmp_path / "Mirrored.kicad_mod", {"pads": []}, table_source="global")

    restored = reinstate_kicad_binding(mirrored["binding_id"], reason="mistake", actor="tester", dry_run=False)
    assert restored["status"] == "active" and restored["restored_resources"]
    reinstated = next(item for item in find_kicad_bindings("DEMO-1")
                      if item["binding_id"] == mirrored["binding_id"])
    assert [event["event"] for event in reinstated["history"]] == ["retired", "reinstated"]
    assert "retired_reason" not in reinstated
    assert retired_binding_exclusions("DEMO-1", "Demo:Part")["footprints"] == {}


def test_global_library_refuses_a_display_value_as_an_mpn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    footprint = tmp_path / "pad.kicad_mod"
    footprint.write_text('(footprint "Pad")', encoding="utf-8")
    symbol = tmp_path / "tp.kicad_sym"
    symbol.write_text('(kicad_symbol_lib (symbol "TestPoint"))', encoding="utf-8")

    with pytest.raises(ValueError, match="not_an_exact_mpn"):
        publish_kicad_resource("U0TXD", "footprint", "TestPoint:TestPoint_Pad_D1.0mm", footprint, {}, table_source="global")
    with pytest.raises(ValueError, match="not_an_exact_mpn"):
        publish_kicad_resource("CAN_TERM", "symbol", "Jumper:SolderJumper_2_Open", symbol, {}, table_source="global")
    with pytest.raises(ValueError, match="not_an_exact_mpn"):
        publish_kicad_resource("generic-R", "symbol", "Device:R", symbol, {}, table_source="global")
    assert not (tmp_path / "global" / "components").exists()
    assert non_mpn_reason("KRS-9304HV ICS") is None  # a real MPN may contain a space

    # A real part is still published, but not bound to a copper-only footprint.
    symbol_record = publish_kicad_resource("DEMO-1", "symbol", "Demo:Part", symbol, {}, table_source="global")
    manifest_path = tmp_path / "global" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["footprints"]["footprint.pad"] = {"resource_id": "footprint.pad",
                                               "lib_id": "TestPoint:TestPoint_Pad_D1.0mm"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="not_an_exact_mpn"):
        publish_kicad_binding("DEMO-1", symbol_record["resource_id"], "footprint.pad",
                              {"valid": True}, "test")


def test_retire_binding_cli_selects_by_footprint_and_lists_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    mirrored, _ = _publish_demo_bindings(tmp_path)
    script = str(SCRIPTS / "global_library.py")
    missing_reason = subprocess.run(
        [sys.executable, script, "retire-binding", "--mpn", "DEMO-1",
         "--footprint-lib-id", "Demo:Mirrored", "--actor", "tester"],
        capture_output=True, text=True,
    )
    assert missing_reason.returncode != 0 and "--reason" in missing_reason.stderr
    retired = subprocess.run(
        [sys.executable, script, "retire-binding", "--mpn", "DEMO-1",
         "--footprint-lib-id", "Demo:Mirrored", "--reason", "pin numbering mirrored",
         "--actor", "tester"],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(retired.stdout)["binding_id"] == mirrored["binding_id"]
    listed = json.loads(subprocess.run(
        [sys.executable, script, "list-bindings", "--mpn", "DEMO-1"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert [item["footprint_lib_id"] for item in listed["active"]] == ["Demo:Correct"]
    assert listed["retired"][0]["retired_reason"] == "pin numbering mirrored"
    assert listed["retired_resources"] == []


def test_origin_exclusion_skips_an_abandoned_projects_bindings_without_retiring(
        tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    live, abandoned = tmp_path / "live", tmp_path / "abandoned"
    for directory in (live, abandoned):
        directory.mkdir()
    symbol = live / "part.kicad_sym"
    symbol.write_text('(kicad_symbol_lib (symbol "Part"))', encoding="utf-8")
    symbol_id = publish_kicad_resource("ORIG-1", "symbol", "Lib:Part", symbol, {}, table_source="global")["resource_id"]
    for directory, name in ((live, "Kept"), (abandoned, "Stale")):
        footprint = directory / f"{name}.kicad_mod"
        footprint.write_text(f'(footprint "{name}")', encoding="utf-8")
        resource = publish_kicad_resource("ORIG-1", "footprint", f"Lib:{name}", footprint, {}, table_source="global")
        publish_kicad_binding("ORIG-1", symbol_id, resource["resource_id"], {"valid": True}, "test")
    shutil.rmtree(abandoned)

    def footprints(**kwargs) -> list[str]:
        return sorted(item["footprint_lib_id"] for item in find_kicad_bindings("ORIG-1", **kwargs))

    assert footprints() == ["Lib:Kept", "Lib:Stale"]
    assert footprints(exclude_origin_prefixes=[str(abandoned)]) == ["Lib:Kept"]
    # Whole path components: a sibling whose name merely starts the same is not excluded.
    assert footprints(exclude_origin_prefixes=[str(tmp_path / "aband")]) == ["Lib:Kept", "Lib:Stale"]

    listed = json.loads(subprocess.run(
        [sys.executable, str(SCRIPTS / "global_library.py"), "list-resources", "--mpn", "ORIG-1"],
        capture_output=True, text=True, check=True,
    ).stdout)
    stale = next(item for item in listed["bindings"] if item["footprint_lib_id"] == "Lib:Stale")
    assert stale["status"] == "active"
    assert stale["footprint_origin_exists"] is False and stale["symbol_origin_exists"] is True
    assert {item["lib_id"]: item["origin_exists"] for item in listed["footprints"]} == {
        "Lib:Kept": True, "Lib:Stale": False}


def test_project_table_libraries_are_never_published_globally(tmp_path: Path, monkeypatch) -> None:
    from kicad_auto_mcp.core.errors import KicadAutoError

    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    footprint = tmp_path / "S013.kicad_mod"
    footprint.write_text('(footprint "S013")', encoding="utf-8")
    with pytest.raises(KicadAutoError) as refused:
        publish_kicad_resource("S013", "footprint", "SP4Cam:S013", footprint, {}, table_source="project")
    assert refused.value.code == "project_library_not_global"
    assert not (tmp_path / "global" / "manifest.json").exists()


def test_retire_resource_dry_runs_then_retires_one_content(tmp_path: Path, monkeypatch) -> None:
    from kicad_auto_mcp.api import reinstate_kicad_resource, retire_kicad_resource

    monkeypatch.setenv("KICAD_AUTO_GLOBAL_LIBRARY_ROOT", str(tmp_path / "global"))
    old, new = tmp_path / "old.kicad_sym", tmp_path / "new.kicad_sym"
    old.write_text('(kicad_symbol_lib (symbol "Stamp-P4" (pin "1")))', encoding="utf-8")
    new.write_text('(kicad_symbol_lib (symbol "Stamp-P4" (pin "2")))', encoding="utf-8")
    stale = publish_kicad_resource("S013", "symbol", "Stamp-P4:Stamp-P4", old, {}, table_source="global")
    kept = publish_kicad_resource("S013", "symbol", "Stamp-P4:Stamp-P4", new, {}, table_source="global")
    manifest = tmp_path / "global" / "manifest.json"
    before = manifest.read_bytes()

    preview = retire_kicad_resource("S013", stale["resource_id"], reason="old rec dir", actor="tester")
    assert preview["dry_run"] is True and manifest.read_bytes() == before

    retire_kicad_resource("S013", stale["resource_id"], reason="old rec dir", actor="tester", dry_run=False)
    with pytest.raises(GlobalBindingRetiredError):
        publish_kicad_resource("S013", "symbol", "Stamp-P4:Stamp-P4", old, {}, table_source="global")
    # The same lib_id with the other content is untouched.
    assert publish_kicad_resource("S013", "symbol", "Stamp-P4:Stamp-P4", new, {},
                                  table_source="global")["resource_id"] == kept["resource_id"]
    restored = reinstate_kicad_resource("S013", stale["resource_id"], reason="mistake", actor="tester",
                                        dry_run=False)
    assert restored["restored_resource"]["scope"] == "resource"
