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


def svg_drawing_box(svg_path: Path) -> tuple[float, float, float, float] | None:
    """Bounding box ``(x0, y0, x1, y1)`` of everything drawn in an SVG, in document px, ignoring
    its viewBox; ``None`` for an SVG that draws nothing."""
    lines = [line for line in _run("inkscape", ["--query-all", svg_path], 120)
             .decode(errors="replace").splitlines() if line.strip()]
    if not lines:
        return None
    x, y, w, h = map(float, lines[0].split(",")[1:5])
    return x, y, x + w, y + h


def magick(args: list[str | Path], *, timeout_s: float = 300) -> str:
    """Run ImageMagick ``magick`` and return its stdout as text."""
    return _run("magick", args, timeout_s).decode(errors="replace")


def ffmpeg(args: list[str | Path], *, timeout_s: float = 1800) -> None:
    """Run ``ffmpeg -y -loglevel error`` with ``args``."""
    _run("ffmpeg", ["-y", "-loglevel", "error", *args], timeout_s)


class FfmpegPipe:
    """A running ``ffmpeg`` reading raw frames from stdin; ``close`` raises if it failed."""

    def __init__(self, args: list[str | Path]) -> None:
        command = [_executable("ffmpeg"), "-y", "-loglevel", "error", *(str(arg) for arg in args)]
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    def write(self, data: bytes) -> None:
        try:
            self._process.stdin.write(data)  # type: ignore[union-attr]
        except BrokenPipeError:
            self.close()
            raise ProviderUnavailable("ffmpeg", "ffmpeg stopped reading frames",
                                      reason_code="provider_failed") from None

    def close(self) -> None:
        if self._process.stdin and not self._process.stdin.closed:
            self._process.stdin.close()
        detail = self._process.stderr.read().decode(errors="replace").strip()[-600:]  # type: ignore[union-attr]
        if self._process.wait(timeout=1800) != 0:
            raise ProviderUnavailable("ffmpeg", f"ffmpeg failed: {detail}", reason_code="provider_failed")


__all__ = ["rasterize_svg", "svg_drawing_box", "magick", "ffmpeg", "FfmpegPipe"]
