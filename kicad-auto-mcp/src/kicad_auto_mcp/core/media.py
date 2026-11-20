"""Image and video provider adapter: inkscape, ImageMagick and ffmpeg.

Each call returns the program's stdout or raises ``ProviderUnavailable`` (missing, failed, timed
out); a missing program is never an empty result.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .errors import ProviderUnavailable


def _executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ProviderUnavailable(name, f"{name} was not found on PATH; install it or provide it",
                                  reason_code="provider_missing")
    return path


def _run(name: str, args: list[str | Path], timeout_s: float) -> bytes:
    command = [_executable(name), *(str(arg) for arg in args)]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise ProviderUnavailable(name, f"{name} timed out",
                                  reason_code="provider_timeout") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()[-600:]
        raise ProviderUnavailable(name, f"{name} failed: {detail}", reason_code="provider_failed")
    return result.stdout


def rasterize_svg(svg_path: Path, png_path: Path, width_px: int, *extra: str) -> None:
    """Rasterize an SVG to a PNG of ``width_px`` with inkscape."""
    _run("inkscape", [svg_path, "--export-type=png", f"--export-filename={png_path}",
                      f"--export-width={width_px}", *extra], 300)


def magick(args: list[str | Path], *, timeout_s: float = 300) -> str:
    """Run ImageMagick ``magick`` and return its stdout as text."""
    return _run("magick", args, timeout_s).decode(errors="replace")


def ffmpeg(args: list[str | Path], *, timeout_s: float = 1800) -> None:
    """Run ``ffmpeg -y -loglevel error`` with ``args``."""
    _run("ffmpeg", ["-y", "-loglevel", "error", *args], timeout_s)


__all__ = ["rasterize_svg", "magick", "ffmpeg"]
