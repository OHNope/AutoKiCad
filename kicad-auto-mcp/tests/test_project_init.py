import json
import subprocess
from pathlib import Path

import pytest

from kicad_auto_mcp.pcb.project_init import (create_git_checkpoint, ensure_local_state_excluded,
                                         initialize_kicad_project,
                                         initialize_project_git_repository, validate_kicad_project)
from kicad_auto_mcp.pcb.pcb_board import read_pcb_graph


def _template(path: Path) -> Path:
    path.write_text(json.dumps({
        "board": {}, "boards": [], "libraries": {}, "meta": {"filename": "kicad.kicad_pro", "version": 1},
        "net_settings": {}, "pcbnew": {}, "sheets": [], "text_variables": {},
    }), encoding="utf-8")
    return path


def test_initialize_kicad_project_copies_valid_template_and_binds_filename(tmp_path: Path) -> None:
    project = tmp_path / "sensor.kicad_pro"
    result = initialize_kicad_project(project, template_paths=[_template(tmp_path / "kicad.kicad_pro")])

    assert result["success"] is True
    assert result["changed"] is True
    assert result["validation"]["valid"] is True
    assert json.loads(project.read_text(encoding="utf-8"))["meta"]["filename"] == "sensor.kicad_pro"
    board = tmp_path / "sensor.kicad_pcb"
    assert result["board_path"] == str(board)
    graph = read_pcb_graph(board)
    assert graph["board"]["copper_layers"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert graph["board"]["copper_layer_types"]["In1.Cu"] == "power"
    # Every stackup process layer must be an enabled board layer, or KiCad
    # renames it into a dielectric on load.
    text = board.read_text(encoding="utf-8")
    for layer in ("F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.CrtYd", "F.Fab"):
        assert f'"{layer}" user' in text
    assert result["stackup"]["roles"] == {
        "F.Cu": "signal", "In1.Cu": "power_plane",
        "In2.Cu": "ground_plane", "B.Cu": "signal",
    }
    assert result["git"]["initialized"] is True
    assert result["git"]["checkpoint"]["committed"] is True
    assert (tmp_path / ".git").is_dir()


def test_git_checkpoint_commits_only_when_project_changes(tmp_path: Path) -> None:
    project = tmp_path / "sensor.kicad_pro"
    initialize_kicad_project(project, template_paths=[_template(tmp_path / "kicad.kicad_pro")])

    unchanged = create_git_checkpoint(tmp_path, "sch: confirm requirements")
    project.write_text(project.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    changed = create_git_checkpoint(tmp_path, "sch: confirm requirements")

    assert {key: unchanged[key] for key in ("success", "committed", "reason")} == {
        "success": True, "committed": False, "reason": "no_changes"}
    assert changed["committed"] is True
    assert len(changed["commit"]) == 40


def test_git_checkpoint_uses_the_repository_identity(tmp_path: Path, monkeypatch) -> None:
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Board Owner\n\temail = owner@example.invalid\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    project = tmp_path / "board" / "sensor.kicad_pro"
    project.parent.mkdir()
    initialize_kicad_project(project, template_paths=[_template(tmp_path / "kicad.kicad_pro")])

    authors = subprocess.run(["git", "log", "--format=%an <%ae>|%cn <%ce>"], cwd=project.parent,
                             text=True, capture_output=True, check=True).stdout.strip()
    assert authors == "Board Owner <owner@example.invalid>|Board Owner <owner@example.invalid>"


def test_git_checkpoint_never_commits_machine_local_state(tmp_path: Path) -> None:
    project = tmp_path / "sensor.kicad_pro"
    initialize_kicad_project(project, template_paths=[_template(tmp_path / "kicad.kicad_pro")])
    (tmp_path / ".kicad-auto" / "sources").mkdir(parents=True)
    (tmp_path / ".kicad-auto" / "sources" / "note.json").write_text("{}", encoding="utf-8")
    project.write_text(project.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    checkpoint = create_git_checkpoint(tmp_path, "sch: confirm requirements")
    again = create_git_checkpoint(tmp_path, "sch: confirm requirements")

    tracked = subprocess.run(["git", "ls-files"], cwd=tmp_path, text=True,
                             capture_output=True, check=True).stdout.splitlines()
    exclude = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert checkpoint["committed"] is True
    assert not any(path.startswith(".kicad-auto/") for path in tracked)
    assert exclude.splitlines().count(".kicad-auto/") == 1
    assert not (tmp_path / ".gitignore").exists()
    assert again["local_state"]["status"] == "present"
    assert again["local_state"]["tracked_local_state_files"] == 0


def test_already_tracked_local_state_is_reported_not_untracked(tmp_path: Path) -> None:
    child = tmp_path / "boards" / "camera"
    (child / ".kicad-auto").mkdir(parents=True)
    (child / ".kicad-auto" / "state.json").write_text("{}", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "commit", "--quiet", "-m", "legacy"], cwd=tmp_path, check=True)

    result = ensure_local_state_excluded(child)

    assert result["status"] == "added"
    assert result["tracked_local_state_files"] == 1
    assert "git rm -r --cached -- boards/camera/.kicad-auto" in result["remediation"]
    assert (child / ".kicad-auto" / "state.json").is_file()


def test_git_checkpoint_is_scoped_to_one_child_project_in_a_monorepo(tmp_path: Path) -> None:
    child = tmp_path / "subprojects" / "camera_adapter"
    child.mkdir(parents=True)
    (tmp_path / "README.md").write_text("parent\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "commit", "--quiet", "-m", "chore: initialize monorepo"],
        cwd=tmp_path, check=True,
    )
    project_file = child / "camera_adapter.kicad_pro"
    project_file.write_text("{}", encoding="utf-8")
    sibling_change = tmp_path / "subprojects" / "other" / "notes.md"
    sibling_change.parent.mkdir()
    sibling_change.write_text("do not commit me\n", encoding="utf-8")

    initialized = initialize_project_git_repository(child)
    checkpoint = create_git_checkpoint(child, "sch: confirm requirements")

    assert initialized["initialized"] is False
    assert initialized["repository_root"] == str(tmp_path)
    assert checkpoint["committed"] is True
    assert checkpoint["scope"] == "subprojects/camera_adapter"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout
    assert "?? subprojects/other/" in status
    assert "camera_adapter.kicad_pro" not in status


def test_git_checkpoint_rejects_already_staged_sibling_changes(tmp_path: Path) -> None:
    child = tmp_path / "subprojects" / "camera_adapter"
    sibling = tmp_path / "subprojects" / "other"
    child.mkdir(parents=True)
    sibling.mkdir()
    (tmp_path / "README.md").write_text("parent\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "commit", "--quiet", "-m", "chore: initialize monorepo"],
        cwd=tmp_path, check=True,
    )
    (child / "camera_adapter.kicad_pro").write_text("{}", encoding="utf-8")
    sibling_file = sibling / "notes.md"
    sibling_file.write_text("already staged\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "subprojects/other/notes.md"], cwd=tmp_path, check=True)

    with pytest.raises(RuntimeError, match="unrelated staged changes"):
        create_git_checkpoint(child, "sch: confirm requirements")

    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout
    assert "A  subprojects/other/notes.md" in status
    assert "?? subprojects/camera_adapter/" in status


def test_initialize_kicad_project_refuses_to_overwrite(tmp_path: Path) -> None:
    project = tmp_path / "existing.kicad_pro"
    project.write_text("existing", encoding="utf-8")

    with pytest.raises(FileExistsError):
        initialize_kicad_project(project, template_paths=[_template(tmp_path / "kicad.kicad_pro")])
    assert project.read_text(encoding="utf-8") == "existing"


def test_validate_kicad_project_rejects_minimal_placeholder(tmp_path: Path) -> None:
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"meta": {"filename": project.name, "version": 1}}), encoding="utf-8")

    result = validate_kicad_project(project)

    assert result["valid"] is False
    assert result["reason"] == "kicad_project_required_sections_missing"


