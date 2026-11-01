"""The poppler provider: pdfinfo, pdftotext, pdftoppm and pdfimages."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .errors import ProviderUnavailable


def run_pdf_tool(tool: str, *args: str) -> str:
    """Run one poppler tool to completion and return its stdout."""
    executable = shutil.which(tool)
    if not executable:
        raise ProviderUnavailable("poppler", f"required PDF tool not found: {tool}",
                                  reason_code="provider_missing", tool=tool)
    result = subprocess.run([executable, *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise ProviderUnavailable("poppler", f"{tool} failed: {result.stderr.strip()[:300]}",
                                  reason_code="provider_failed", tool=tool)
    return result.stdout


def pdf_page_count(pdf: Path) -> tuple[int, str]:
    """``(page count, pdfinfo text)`` of ``pdf``."""
    info = run_pdf_tool("pdfinfo", str(pdf))
    for line in info.splitlines():
        if line.startswith("Pages:"):
            return int(line.split(":", 1)[1].strip()), info
    return 0, info
