"""Where a KiCad install keeps its files on macOS, Windows and Linux.

Callers put their explicit environment override first; these helpers only supply each platform's
standard install locations, newest version first, and drop the ones that do not exist.
"""

from __future__ import annotations

from .errors import KicadAutoError
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from .profiling import stage as profile_stage

_MAC_APPS = (Path("/Applications/KiCad/KiCad.app"), Path.home() / "Applications/KiCad/KiCad.app")
_LINUX_SHARE = (Path("/usr/share/kicad"), Path("/usr/local/share/kicad"),
                Path("/var/lib/flatpak/app/org.kicad.KiCad/current/active/files/share/kicad"),
                Path.home() / ".local/share/flatpak/app/org.kicad.KiCad/current/active/files/share/kicad")


def _version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", path.name)) or (0,)


def _windows_installs() -> list[Path]:
    """``C:\\Program Files\\KiCad\\<major>.0`` directories, newest first."""
    roots = {os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), r"C:\Program Files"}
    installs = [child for root in roots if root and (Path(root) / "KiCad").is_dir()
                for child in (Path(root) / "KiCad").iterdir() if (child / "bin").is_dir()]
    return sorted(set(installs), key=_version_key, reverse=True)


def _existing(paths: list[Path]) -> list[Path]:
    return [path for path in paths if path.exists()]


def shared_support_dirs() -> list[Path]:
    """Directories holding KiCad's stock ``symbols``, ``footprints`` and ``template``."""
    if sys.platform == "darwin":
        return _existing([app / "Contents/SharedSupport" for app in _MAC_APPS])
    if sys.platform == "win32":
        return _existing([install / "share/kicad" for install in _windows_installs()])
    return _existing(list(_LINUX_SHARE))


def cli_candidates() -> list[Path]:
    """``kicad-cli`` executables outside ``PATH`` (macOS and Windows installers do not add it)."""
    if sys.platform == "darwin":
        return _existing([app / "Contents/MacOS/kicad-cli" for app in _MAC_APPS])
    if sys.platform == "win32":
        return _existing([install / "bin/kicad-cli.exe" for install in _windows_installs()])
    return []


def python_candidates() -> list[Path]:
    """Interpreters shipped with KiCad that can ``import pcbnew``."""
    if sys.platform == "darwin":
        return _existing([app / "Contents/Frameworks/Python.framework/Versions/Current/bin/python3"
                          for app in _MAC_APPS])
    if sys.platform == "win32":
        return _existing([install / "bin/python.exe" for install in _windows_installs()])
    return _existing([Path("/usr/bin/python3")])


def config_dirs(major: int) -> list[Path]:
    """KiCad's per-user configuration directory for ``major`` (holds the global lib tables)."""
    if sys.platform == "darwin":
        return [Path.home() / "Library/Preferences/kicad" / f"{major}.0"]
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        return [Path(appdata) / "kicad" / f"{major}.0"] if appdata else []
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return [config_home / "kicad" / f"{major}.0",
            Path.home() / ".var/app/org.kicad.KiCad/config/kicad" / f"{major}.0"]


def find_kicad_cli() -> str | None:
    """``kicad-cli`` on ``PATH``, else the newest standard install's."""
    return shutil.which("kicad-cli") or next(map(str, cli_candidates()), None)


def kicad_available() -> bool:
    """Whether ``kicad-cli`` and KiCad's stock symbol library are both present."""
    symbols = os.environ.get("KICAD_SYMBOL_DIR")
    has_symbols = bool(symbols and Path(symbols).is_dir()) or any(
        (support / "symbols").is_dir() for support in shared_support_dirs())
    return find_kicad_cli() is not None and has_symbols


class KiCadCliError(KicadAutoError):
    """kicad-cli could not produce its result: the provider is unavailable for this call."""

    def __init__(self, stage: str, command: list[str], returncode: int, stdout: str, stderr: str):
        self.stage = stage
        self.command = command
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        super().__init__("provider_unavailable",
                         stderr.strip() or stdout.strip() or f"{stage} failed with exit code {returncode}",
                         provider="kicad-cli", stage=stage, returncode=returncode,
                         stderr=stderr[-2000:])


def executable() -> str:
    path = find_kicad_cli()
    if not path:
        raise KiCadCliError("discovery", ["kicad-cli"], 127, "",
                            "kicad-cli was not found on PATH or in a standard KiCad install")
    return path


@lru_cache(maxsize=1)
def pcbnew_python() -> tuple[str, str]:
    """Locate a Python interpreter supplied with KiCad's pcbnew bindings."""
    candidates = [
        os.environ.get("KICAD_AUTO_PYTHON", ""),
        sys.executable,
        shutil.which("python3") or "",
        shutil.which("python") or "",
        *map(str, python_candidates()),
    ]
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not Path(candidate).is_file():
            continue
        seen.add(candidate)
        command = [candidate, "-c", "import pcbnew; print(pcbnew.Version())"]
        with profile_stage("kicad_cli"):
            result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        if result.returncode == 0 and result.stdout.strip():
            return candidate, result.stdout.strip()
    raise KiCadCliError("pcbnew_discovery", ["python", "-c", "import pcbnew"], 127, "",
                        "KiCad pcbnew Python bindings were not found; set KICAD_AUTO_PYTHON")
