from __future__ import annotations

import importlib.util
import sys
from copy import deepcopy
from pathlib import Path


SCRIPT_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
SPEC = importlib.util.spec_from_file_location("sch_generation_topology_guard", SCRIPT_DIR / "topology_guard.py")
guard = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(guard)


def topology(net_name: str = "+3V3", pins: list[str] | None = None) -> dict:
    return {
        "schema_version": "schematic_topology.v1",
        "components": [{"ref": "U1", "value": "MCU", "footprint": "QFN", "lib": "MCU", "part": "U"}],
        "nets": [
            {"name": net_name, "pins": pins or ["U1:1", "U1:2"]},
            {"name": "unconnected-(U1-Pad3)", "pins": ["U1:3"]},
        ],
    }


def test_topology_guard_reports_rename_open_and_nc_change() -> None:
    after = topology("VDD", ["U1:1"])
    after["nets"][1] = {"name": "SIG", "pins": ["U1:3"]}
    result = guard.compare_topologies(topology(), after, ["+3V3"])
    assert not result["topology_match"]
    assert not result["critical_nets_match"]
    assert result["diff"]["nc_pins_removed"] == ["U1:3"]
    assert result["diff"]["nets_added"] == ["SIG", "VDD"]


def test_analysis_metadata_does_not_change_topology_fingerprint_input() -> None:
    before = topology()
    after = deepcopy(before)
    after["placement_analysis_evidence"] = {
        "exact_mpn": "ESP32-S3-WROOM-1", "selected_footprint": "RF:MODULE"
    }
    result = guard.compare_topologies(before, after, ["+3V3"])
    assert result["topology_match"] is True

    assert result["critical_nets_match"]
    assert result["nc_set_match"]


def test_critical_net_absent_from_both_netlists_is_not_a_match() -> None:
    result = guard.compare_topologies(topology(), topology(), ["+3V3", "/VCC_MISSPELLED"])
    assert not result["critical_nets_match"]


def test_netlist_reader_keeps_non_ascii_net_names(tmp_path: Path) -> None:
    """KiCad writes UTF-8 net names; a mis-decoded name silently disables the critical-net guard."""
    netlist = tmp_path / "board.net"
    netlist.write_text('''(export (version "E")
  (components (comp (ref "U1") (value "MCU") (footprint "QFN")
    (libsource (lib "MCU") (part "U"))))
  (nets (net (code "1") (name "/VCC_\u00b5A \\"q\\"") (node (ref "U1") (pin "1")))))''', encoding="utf-8")
    _, value = guard.topology_hash(netlist)
    assert [net["name"] for net in value["nets"]] == ['/VCC_\u00b5A "q"']
