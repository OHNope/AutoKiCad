import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bundle_finalize import _persisted_user_confirmation  # noqa: E402


def _decision(root: Path) -> tuple[Path, str]:
    path = root / ".kicad-auto" / "sources" / "user" / "connector-access.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"J1": "bottom"}\n', encoding="utf-8")
    return path, "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def test_persisted_user_confirmation_is_project_relative_evidence(tmp_path):
    path, digest = _decision(tmp_path)
    item = {"source_id": "source.user.connector_access", "kind": "user_confirmation",
            "local_path": str(path), "sha256": digest}
    accepted = _persisted_user_confirmation(item, tmp_path)
    assert accepted["local_path"] == ".kicad-auto/sources/user/connector-access.json"


@pytest.mark.parametrize("change", ["hash", "kind", "outside", "no_root"])
def test_unproven_user_confirmation_is_rejected(tmp_path, change):
    path, digest = _decision(tmp_path)
    item = {"source_id": "source.user.connector_access", "kind": "user_confirmation",
            "local_path": str(path), "sha256": digest}
    root = tmp_path
    if change == "hash":
        item["sha256"] = "sha256:" + "0" * 64
    elif change == "kind":
        item["kind"] = "datasheet"
    elif change == "outside":
        root = tmp_path / "other"
        root.mkdir()
    else:
        root = None
    assert _persisted_user_confirmation(item, root) is None


def test_absolute_project_source_is_recorded_relative(tmp_path):
    from bundle_finalize import _project_relative_source

    inside = {"local_path": str(tmp_path / ".kicad-auto" / "sources" / "a.pdf")}
    outside = {"local_path": "/elsewhere/a.pdf"}
    assert _project_relative_source(inside, tmp_path)["local_path"] == ".kicad-auto/sources/a.pdf"
    assert _project_relative_source(outside, tmp_path) == outside


