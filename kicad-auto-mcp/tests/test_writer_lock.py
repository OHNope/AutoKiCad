"""One writer per project: a second writer fails at once, a nested one reuses the lock, and a
request bound to one project cannot write another."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from kicad_auto_mcp.app.context import bind_target, new_context
from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.writer_lock import writer_lock

SRC = Path(__file__).resolve().parents[1] / "src"


def test_a_second_writer_fails_and_names_the_owner(tmp_path: Path) -> None:
    holder = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import time
            from kicad_auto_mcp.core.writer_lock import writer_lock
            with writer_lock({str(tmp_path)!r}, "op-holder"):
                print("held", flush=True)
                time.sleep(30)
        """)], env={**os.environ, "PYTHONPATH": str(SRC)}, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(KicadAutoError) as busy, writer_lock(tmp_path, "op-second"):
            pass
    finally:
        holder.kill()
        holder.wait()
    assert busy.value.code == "writer_busy"
    assert busy.value.reason["owner_operation_id"] == "op-holder"
    with writer_lock(tmp_path, "op-after"), writer_lock(tmp_path, "op-after"):
        pass


def test_a_bound_request_refuses_another_project(tmp_path: Path) -> None:
    ctx = new_context(tmp_path / "a")
    assert bind_target(ctx, tmp_path / "a") == (tmp_path / "a").resolve()
    with pytest.raises(KicadAutoError) as outside:
        bind_target(ctx, tmp_path / "b")
    assert outside.value.code == "target_outside_project"
    assert bind_target(new_context(), tmp_path / "b") == (tmp_path / "b").resolve()
