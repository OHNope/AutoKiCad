from pathlib import Path

from kicad_auto_mcp.sch import global_library


def test_project_links_fall_back_to_copies_where_symlinks_are_refused(tmp_path, monkeypatch):
    """Windows without Developer Mode refuses symlinks; the project still gets the bytes."""
    def refuse(self, *args, **kwargs):
        raise OSError("symbolic link privilege not held")

    monkeypatch.setattr(Path, "symlink_to", refuse)
    blob = tmp_path / "blob.json"
    blob.write_text("{}", encoding="utf-8")
    tree = tmp_path / "assets"
    (tree / "page").mkdir(parents=True)
    (tree / "page" / "1.png").write_bytes(b"png")
    target = tmp_path / "project" / "resources" / "extraction-000.json"
    target.parent.mkdir(parents=True)

    global_library._replace_with_link(target, blob)
    global_library._replace_with_link(target.with_name("pdf-assets"), tree, directory=True)
    global_library._replace_with_link(target.with_name("pdf-assets"), tree, directory=True)

    assert not target.is_symlink() and target.read_text(encoding="utf-8") == "{}"
    assert (target.with_name("pdf-assets") / "page" / "1.png").read_bytes() == b"png"
