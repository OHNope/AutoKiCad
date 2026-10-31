"""The canonical examples in references/examples are what agents copy; keep them valid."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

EXAMPLES = Path(__file__).parents[1] / "references" / "examples"
SCRIPT = Path(__file__).parents[1] / "scripts" / "bundle.py"
MCP_SRC = Path(__file__).parents[3] / "kicad-auto-mcp" / "src"
if str(MCP_SRC) not in sys.path:
    sys.path.insert(0, str(MCP_SRC))
from kicad_auto_mcp.api import validate_contract, validate_power_tree  # noqa: E402


def _nodes(*pins: str) -> list[dict]:
    return [{"reference": pin.split(".")[0], "pin": pin.split(".")[1]} for pin in pins]


TOPOLOGY = {"nets": [
    {"name": "+5V", "nodes": _nodes("J1.1", "U1.1", "U1.3", "C1.1")},
    {"name": "+3V3", "nodes": _nodes("U1.5", "C2.1", "J2.1")},
    {"name": "GND", "nodes": _nodes("J1.2", "U1.2", "C1.2", "C2.2", "J2.2")},
]}


def _validate(kind: str, staging: Path) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "validate-artifact", "--staging", str(staging),
         "--artifact", kind, "--path", str(EXAMPLES / f"{kind}.json")],
        check=False, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_every_example_passes_validate_artifact(tmp_path: Path) -> None:
    staging = tmp_path / "gen-example"
    staging.mkdir()
    examples = sorted(path.stem for path in EXAMPLES.glob("*.json"))
    assert examples == ["connectivity_contract", "project_spec"]
    for kind in examples:
        assert _validate(kind, staging)["ok"] is True


def test_example_connectivity_contract_passes_the_connectivity_validator() -> None:
    contract = json.loads((EXAMPLES / "connectivity_contract.json").read_text(encoding="utf-8"))
    pin_types = {("U1", "5"): "power_out", ("U1", "1"): "power_in", ("J1", "1"): "passive"}
    assert validate_power_tree(contract["power_tree"], topology=TOPOLOGY, pin_types=pin_types) == []
    result = validate_contract(
        TOPOLOGY, contract, explicit_no_connects={("U1", "4")}, pin_types=pin_types,
        actual_power_flags={"#FLG01": "+5V", "#FLG02": "GND"},
    )
    assert result["success"] is True, json.dumps(result["findings"], indent=1)[:3000]
