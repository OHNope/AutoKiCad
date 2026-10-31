from pathlib import Path

from kicad_auto_mcp.core import kicad_install


def test_windows_install_is_found_under_program_files_newest_first(tmp_path, monkeypatch):
    for version in ("8.0", "10.0", "9.0"):
        (tmp_path / "KiCad" / version / "bin").mkdir(parents=True)
        (tmp_path / "KiCad" / version / "bin" / "kicad-cli.exe").touch()
        (tmp_path / "KiCad" / version / "share" / "kicad").mkdir(parents=True)
    monkeypatch.setattr(kicad_install.sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("ProgramW6432", raising=False)
    assert [path.parent.parent.name for path in kicad_install.cli_candidates()][:3] == [
        "10.0", "9.0", "8.0"]
    assert kicad_install.shared_support_dirs()[0] == tmp_path / "KiCad/10.0/share/kicad"
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert kicad_install.config_dirs(9) == [tmp_path / "Roaming/kicad/9.0"]


def test_linux_config_dir_follows_xdg(tmp_path, monkeypatch):
    monkeypatch.setattr(kicad_install.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert kicad_install.config_dirs(10)[0] == tmp_path / "kicad/10.0"
    assert kicad_install.cli_candidates() == []
