"""The ``routing-review`` binary: where it is, that it matches its sources, and one request to it.

The binary holds every copper judgement (connectivity, route quality, differential pairs, and the
legality rules of :mod:`pcb_copper_legality`), served over line-delimited JSON-RPC on
stdin/stdout.

Failure policy: **hard fail, no fallback.**  When the binary is missing, :func:`require_review`
raises :class:`~kicad_auto_mcp.core.errors.ProviderUnavailable` with the build command; when it
was built from other sources than the workspace's it is rebuilt, or refused as
``routing_binary_stale`` (:func:`require_current`).
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError, ProviderUnavailable, provider_error
from ..core.profiling import count as profile_count, stage as profile_stage

REVIEW_ENV = "KICAD_AUTO_ROUTING_REVIEW_BIN"
BUILD_HINT = "cargo build --release   (in the repository root)"
#: Environment override for the per-request response timeout, seconds.
TIMEOUT_ENV = "KICAD_AUTO_ROUTING_TIMEOUT_S"
_CRATE = "routing-review"


def review_timeout_s() -> float:
    """The per-request response timeout: ``$KICAD_AUTO_ROUTING_TIMEOUT_S`` or 120 s."""
    configured = os.environ.get(TIMEOUT_ENV)
    return float(configured) if configured else 120.0


def review_binary_path() -> Path | None:
    """``$KICAD_AUTO_ROUTING_REVIEW_BIN`` (explicit path), else ``target/{release,debug}`` of the
    Cargo workspace that owns this checkout (the package may be installed elsewhere, or the repo
    be a worktree, so no depth is hard-coded)."""
    explicit = os.environ.get(REVIEW_ENV)
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    executable = _CRATE + (".exe" if sys.platform == "win32" else "")
    for ancestor in Path(__file__).resolve().parents:
        for build in ("release", "debug"):
            candidate = ancestor / "target" / build / executable
            if candidate.is_file():
                return candidate
    return None


def cargo_workspace() -> Path | None:
    """The Cargo workspace whose sources this package belongs to (the nearest ancestor holding
    ``build-support/source_digest.rs``), or None for an install without them."""
    for ancestor in Path(__file__).resolve().parents:
        if (ancestor / "build-support" / "source_digest.rs").is_file():
            return ancestor
    return None


def workspace_source_digest(root: Path) -> str:
    """The digest ``build-support/source_digest.rs`` embeds in the binary, over the sources in
    ``root`` now."""
    crate_dir = root / _CRATE
    files = [root / "Cargo.toml", root / "Cargo.lock", root / "build-support" / "source_digest.rs",
             crate_dir / "Cargo.toml", crate_dir / "build.rs", *(crate_dir / "src").rglob("*.rs")]
    digest = hashlib.sha256()
    for key, path in sorted((path.relative_to(root).as_posix(), path) for path in files):
        digest.update(f"{key}\n{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return "sha256:" + digest.hexdigest()


_PINGS: dict[tuple[str, int], dict[str, Any]] = {}


def ping_binary(binary: Path) -> dict[str, Any]:
    """What ``binary``'s ``ping`` reports (one ping per binary file)."""
    key = (str(binary), binary.stat().st_mtime_ns)
    if key not in _PINGS:
        with _Client(binary, 30) as client:
            _PINGS[key] = client.call("ping", {})
    return _PINGS[key]


def binary_freshness(binary: Path) -> dict[str, Any]:
    """Whether ``binary`` was built from the workspace's current sources: ``current``,
    ``stale`` (other sources, or a build from before binaries reported a source digest) or
    ``sources_not_found`` (an install without the Rust sources; nothing to compare)."""
    built = ping_binary(binary).get("source_digest")
    report: dict[str, Any] = {"binary": str(binary), "source_digest": built}
    root = cargo_workspace()
    if root is None:
        return {**report, "state": "sources_not_found"}
    workspace = workspace_source_digest(root)
    return {**report, "state": "current" if built == workspace else "stale",
            "workspace": str(root), "workspace_source_digest": workspace}


#: How long a rebuild of a stale binary may take before the call gives up.
REBUILD_TIMEOUT_S = 900


def require_current(binary: Path, context: str) -> None:
    """Rebuild a binary built from other sources than its workspace's; refuse it when
    it is not that workspace's build or the rebuild does not make it current.

    A stale binary used to be refused at its first call and waited for someone to run cargo;
    the sources it must match are right there, so the adapter builds them (cargo serializes
    concurrent builds of one target directory).
    """
    freshness = binary_freshness(binary)
    if freshness["state"] != "stale":
        return
    root = Path(freshness["workspace"])
    build = None
    if binary.resolve().is_relative_to((root / "target").resolve()):
        try:
            build = subprocess.run(["cargo", "build", "--release", "-p", _CRATE], cwd=root,
                                   capture_output=True, text=True, timeout=REBUILD_TIMEOUT_S,
                                   check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            build = subprocess.CompletedProcess(exc.args, -1, "", str(exc))
        if build.returncode == 0:
            freshness = binary_freshness(binary)
            if freshness["state"] != "stale":
                return
    built = freshness["source_digest"] or "a build that predates source digests"
    raise KicadAutoError(
        "routing_binary_stale",
        f"{context} uses {binary}, which was built from other sources ({built}) than "
        f"{freshness['workspace']}/{_CRATE} has now ({freshness['workspace_source_digest']})"
        + ("; it is not this workspace's build, so it was not rebuilt" if build is None else
           f"; the rebuild did not make it current: {build.stderr.strip()[-600:]}")
        + f". Rebuild it with:  {BUILD_HINT}",
        provider=_CRATE, binary=str(binary), workspace=freshness["workspace"],
        source_digest=freshness["source_digest"],
        workspace_source_digest=freshness["workspace_source_digest"])


def require_review(context: str = "review") -> Path:
    """The ``routing-review`` binary, or ``ProviderUnavailable`` with the build command."""
    binary = review_binary_path()
    if binary is None:
        raise ProviderUnavailable(
            _CRATE,
            f"{context} requires the routing review binary, which is not built. "
            f"Build it with:  {BUILD_HINT}   (or point {REVIEW_ENV} at an existing binary)",
            reason_code="provider_missing")
    require_current(binary, context)
    return binary


class _Client:
    """One line-delimited JSON-RPC session over a long-lived subprocess.

    A reader thread queues stdout lines and each write runs on a short-lived thread, so every
    request is bounded by the response timeout with plain pipes on every platform.
    """

    def __init__(self, binary: Path, response_timeout_s: float | None = None) -> None:
        self._proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._next_id = 0
        self._lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._read_lines, daemon=True).start()
        if response_timeout_s is None:
            response_timeout_s = review_timeout_s()
        if response_timeout_s <= 0:
            raise ValueError("review response timeout must be positive")
        self._response_timeout_s = response_timeout_s

    def _read_lines(self) -> None:
        assert self._proc.stdout is not None
        for line in iter(self._proc.stdout.readline, b""):
            self._lines.put(line)
        self._lines.put(b"")  # end of stream

    def _abort(self) -> None:
        """Stop a review process that cannot complete a bounded request."""
        if self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _write_payload(self, payload: bytes, deadline: float) -> None:
        assert self._proc.stdin is not None
        stdin = self._proc.stdin
        failure: list[BaseException] = []

        def write() -> None:
            try:
                stdin.write(payload)
                stdin.flush()
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                failure.append(exc)

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        writer.join(max(0.0, deadline - time.monotonic()))
        if writer.is_alive():
            self._abort()
            raise ProviderUnavailable(
                "routing-review",
                f"routing-review request write timed out after {self._response_timeout_s:g}s")
        if failure:
            raise failure[0]

    def _read_response_line(self, deadline: float) -> bytes:
        try:
            line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            self._abort()
            raise ProviderUnavailable(
                "routing-review",
                f"routing-review response timed out after {self._response_timeout_s:g}s"
            ) from None
        if not line:
            raise ProviderUnavailable(
                "routing-review", "routing-review closed its stdout")
        return line.rstrip(b"\n")

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        profile_count("review_request")
        with profile_stage("routing_review"):
            return self._call(method, params)

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        deadline = time.monotonic() + self._response_timeout_s
        payload = {"id": request_id, "method": method, "params": params}
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._write_payload(encoded, deadline)
        line = self._read_response_line(deadline)
        if not line:
            raise ProviderUnavailable(
                "routing-review", "routing-review closed its stdout")
        response = json.loads(line.decode("utf-8"))
        if response.get("id") != request_id:
            raise ProviderUnavailable(
                "routing-review", "routing-review response id mismatch")
        if "error" in response:
            error = response["error"]
            raise provider_error("routing-review",
                                 str((error.get("data") or {}).get("error_code") or "invalid_request"),
                                 f"routing-review {method}: {error.get('message', 'unknown error')}")
        return response.get("result") or {}

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._write_payload(
                    (json.dumps({"id": 0, "method": "shutdown"}) + "\n").encode("utf-8"),
                    time.monotonic() + 1.0,
                )
            except (BrokenPipeError, OSError, ProviderUnavailable):
                pass
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def __enter__(self) -> "_Client":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def review_call(method: str, request: dict[str, Any]) -> dict[str, Any]:
    """One request in a fresh process."""
    with _Client(require_review(method)) as client:
        return client.call(method, request)
