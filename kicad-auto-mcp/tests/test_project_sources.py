import json
from pathlib import Path

from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.core.project_sources import EXPORT_MANIFEST, export_project_sources


def _source(project: Path, blobs: Path, source_id: str, filename: str, payload: bytes,
            url: str | None = "https://vendor.example/doc.pdf", **extra) -> Path:
    """Materialize one source the way the global library does: a symlink to a blob."""
    blobs.mkdir(parents=True, exist_ok=True)
    blob = blobs / f"{source_id}.bin"
    blob.write_bytes(payload)
    directory = project / ".kicad-auto" / "sources" / source_id
    directory.mkdir(parents=True)
    (directory / filename).symlink_to(blob)
    record = {"schema_version": "source_ref.v1", "source_id": source_id, "kind": "datasheet",
              "mpn": source_id.upper(), "original_url": url,
              "local_path": f".kicad-auto/sources/{source_id}/{filename}",
              "sha256": file_sha256(blob), **extra}
    (directory / "source.json").write_text(json.dumps(record), encoding="utf-8")
    return directory / filename


def test_export_copies_only_public_sources_as_flat_real_files(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.datasheet.a", "part-a.pdf", b"%PDF-1.4 a")
    _source(project, blobs, "source.datasheet.b", "document", b"%PDF-1.7 b")
    _source(project, blobs, "source.datasheet.local", "mine.pdf", b"%PDF-1.4 mine", url=None,
            acquisition_mode="local_ingest")

    preview = export_project_sources(project)
    assert preview["changed"] is True
    assert not (project / "sources").exists()

    applied = export_project_sources(project, dry_run=False)
    repeated = export_project_sources(project, dry_run=False)

    exported = sorted((project / "sources").iterdir())
    assert [path.name for path in exported] == ["document.pdf", "part-a.pdf"]
    assert all(path.is_file() and not path.is_symlink() for path in exported)
    assert (project / "sources" / "document.pdf").read_bytes() == b"%PDF-1.7 b"
    assert applied["success"] is True
    assert applied["skipped"] == [{"source_id": "source.datasheet.local", "reason": "no_public_url"}]
    assert {item["action"] for item in repeated["items"]} == {"unchanged"}
    assert repeated["changed"] is False
    manifest = json.loads((project / EXPORT_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["items"]["source.datasheet.b"]["path"] == "sources/document.pdf"


def test_name_collisions_and_hand_added_files_get_content_qualified_names(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    (project / "sources").mkdir(parents=True)
    (project / "sources" / "spec.pdf").write_bytes(b"%PDF hand added")
    _source(project, blobs, "source.datasheet.one", "spec.pdf", b"%PDF one")
    _source(project, blobs, "source.datasheet.two", "spec.pdf", b"%PDF two")

    result = export_project_sources(project, dry_run=False)

    paths = sorted(item["path"] for item in result["items"])
    assert len(set(paths)) == 2 and all(path.startswith("sources/spec-") for path in paths)
    assert (project / "sources" / "spec.pdf").read_bytes() == b"%PDF hand added"
    assert result["unmanaged"] == ["sources/spec.pdf"]
    again = export_project_sources(project)
    assert sorted(item["path"] for item in again["items"]) == paths


def test_edited_export_is_a_conflict_and_nothing_is_written(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.datasheet.a", "a.pdf", b"%PDF a")
    export_project_sources(project, dry_run=False)
    (project / "sources" / "a.pdf").write_bytes(b"%PDF edited by hand")
    _source(project, blobs, "source.datasheet.b", "b.pdf", b"%PDF b")

    result = export_project_sources(project, dry_run=False)

    assert result["success"] is False
    assert result["conflicts"] == [{"source_id": "source.datasheet.a", "path": "sources/a.pdf",
                                    "reason": "modified_in_project"}]
    assert (project / "sources" / "a.pdf").read_bytes() == b"%PDF edited by hand"
    assert not (project / "sources" / "b.pdf").exists()


def test_symlink_in_sources_is_replaced_by_a_real_file(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    payload = _source(project, blobs, "source.datasheet.a", "a.pdf", b"%PDF a")
    (project / "sources").mkdir()
    (project / "sources" / "a.pdf").symlink_to(payload)

    result = export_project_sources(project, dry_run=False)

    assert result["items"][0]["action"] == "replace_symlink"
    assert not (project / "sources" / "a.pdf").is_symlink()
    assert (project / "sources" / "a.pdf").read_bytes() == b"%PDF a"


def test_removed_source_is_reported_stale_not_deleted(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    payload = _source(project, blobs, "source.datasheet.a", "a.pdf", b"%PDF a")
    export_project_sources(project, dry_run=False)
    payload.unlink()
    (payload.parent / "source.json").unlink()
    payload.parent.rmdir()

    result = export_project_sources(project, dry_run=False)

    assert result["stale"] == [{"source_id": "source.datasheet.a", "path": "sources/a.pdf",
                                "present": True}]
    assert result["unmanaged"] == []
    assert (project / "sources" / "a.pdf").is_file()


def test_private_ingest_is_never_exported(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.datasheet.a", "a.pdf", b"%PDF a",
            visibility="project_private")

    result = export_project_sources(project, dry_run=False)

    assert result["items"] == []
    assert not (project / "sources").exists()


def test_identical_content_is_exported_once_even_when_names_differ_in_case(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.datasheet.e98", "SN65HVD230.pdf", b"%PDF same bytes")
    _source(project, blobs, "source.ds.sn65hvd230dr", "sn65hvd230.pdf", b"%PDF same bytes")

    result = export_project_sources(project, dry_run=False)

    assert [path.name for path in (project / "sources").iterdir()] == ["SN65HVD230.pdf"]
    assert {item["path"] for item in result["items"]} == {"sources/SN65HVD230.pdf"}
    assert sorted(item["action"] for item in result["items"]) == ["create", "shared"]
    assert export_project_sources(project)["changed"] is False


def test_single_source_export_reuses_the_file_of_identical_content(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.a", "Part.pdf", b"%PDF same bytes")
    export_project_sources(project, dry_run=False, source_ids={"source.a"})
    _source(project, blobs, "source.b", "part.pdf", b"%PDF same bytes")

    result = export_project_sources(project, dry_run=False, source_ids={"source.b"})

    assert result["items"][0]["path"] == "sources/Part.pdf"
    assert [path.name for path in (project / "sources").iterdir()] == ["Part.pdf"]


def test_different_content_whose_names_differ_only_in_case_gets_distinct_names(
        tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.a", "Part.pdf", b"%PDF revision A")
    _source(project, blobs, "source.b", "part.pdf", b"%PDF revision B")

    result = export_project_sources(project, dry_run=False)

    names = sorted(Path(item["path"]).name.casefold() for item in result["items"])
    assert len(set(names)) == 2
    assert len(list((project / "sources").iterdir())) == 2


def test_saved_web_page_without_extension_is_exported_as_html(tmp_path: Path) -> None:
    project, blobs = tmp_path / "project", tmp_path / "blobs"
    _source(project, blobs, "source.wiki", "getting_started", b"<!doctype html><html></html>")

    result = export_project_sources(project, dry_run=False)

    assert result["items"][0]["path"] == "sources/getting_started.html"
