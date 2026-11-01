"""The HTTP provider: the system curl with its own CA configuration (TLS is never disabled)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .errors import ProviderUnavailable


def http_request(url: str, *, body: dict[str, Any] | None = None, timeout_s: float = 30,
                 user_agent: str | None = None, follow_redirects: bool = False) -> tuple[int, bytes]:
    """``(status, body bytes)`` of one request; a transport failure is ``ProviderUnavailable``."""
    curl = shutil.which("curl")
    if not curl:
        raise ProviderUnavailable("http", "system curl is required for HTTPS requests",
                                  reason_code="provider_missing")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "body"
        command = [curl, "-sS", "--compressed", "-m", str(int(timeout_s)),
                   "-o", str(target), "-w", "%{http_code}"]
        if user_agent:
            command += ["-A", user_agent]
        if follow_redirects:
            command.append("--location")
        payload = None
        if body is not None:
            command += ["-X", "POST", "-H", "Content-Type: application/json", "--data-binary", "@-"]
            payload = json.dumps(body)
        command.append(url)
        try:
            result = subprocess.run(command, input=payload, capture_output=True, text=True,
                                    timeout=timeout_s + 5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderUnavailable("http", f"{url}: {exc}", reason_code="provider_failed") from exc
        if result.returncode != 0:
            raise ProviderUnavailable("http", f"{url}: curl exit {result.returncode}: "
                                      f"{result.stderr.strip()[:200]}", reason_code="provider_failed")
        status = int(result.stdout.strip() or 0)
        return status, target.read_bytes() if target.exists() else b""


def http_download(url: str, target: Path, *, timeout_s: float = 120) -> None:
    """Download ``url`` to ``target``; a non-2xx answer is ``ProviderUnavailable`` too."""
    status, data = http_request(url, timeout_s=timeout_s, follow_redirects=True)
    if not 200 <= status < 300:
        raise ProviderUnavailable("http", f"{url}: HTTP {status}", reason_code="provider_failed",
                                  status=status)
    Path(target).write_bytes(data)
