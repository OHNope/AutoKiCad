"""A cancel submitted from another process stops the owning worker at its next checkpoint."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kicad_auto_mcp.core.operation_control import OperationCanceled, start_operation


def test_a_cancel_from_another_process_survives_the_owners_receipt_writes(tmp_path: Path) -> None:
    handle = start_operation(tmp_path, "test", "cross-process", max_runtime_ms=60_000)
    handle.checkpoint("working", 0.2, force_persist=True)
    code = ("import sys; from pathlib import Path; "
            "from kicad_auto_mcp.core.operation_control import cancel_operation; "
            "print(cancel_operation('cross-process', Path(sys.argv[1]))['cancel_requested'])")
    reply = subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True,
                           capture_output=True, text=True).stdout.strip()
    assert reply == "True"

    with pytest.raises(OperationCanceled):
        handle.checkpoint("next_stage", 0.5, force_persist=True)
    record = json.loads(handle.receipt_path.read_text(encoding="utf-8"))
    assert (record["status"], record["cancel_requested"]) == ("canceled", True)
