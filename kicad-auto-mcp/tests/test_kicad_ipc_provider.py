"""Provider lifecycle and fail-closed IPC boundaries; no live KiCad required."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kicad_auto_mcp.core import kicad_ipc
from kicad_auto_mcp.core.errors import ProviderUnavailable
from kicad_auto_mcp.core.drc_custom_rules import _has_assertion
from kicad_auto_mcp.core.sexpr_lite import parse_sexpr
from kicad_auto_mcp.core.zone_fill import zone_fill_receipt


def test_server_stops_on_start_failure(monkeypatch, tmp_path):
    server = Mock()
    server.start.side_effect = RuntimeError("crash")
    monkeypatch.setattr(kicad_ipc, "KiCadServer", lambda *a, **kw: server)
    monkeypatch.setattr(kicad_ipc, "kicad_runtime_identity", lambda: {"cli": "cli"})
    with pytest.raises(ProviderUnavailable):
        with kicad_ipc.board_session(tmp_path / "board.kicad_pcb"):
            pass
    server.stop.assert_called_once()


def test_server_stops_even_when_client_close_fails(monkeypatch, tmp_path):
    path = tmp_path / "board.kicad_pcb"
    server = Mock(socket_url="ipc://test")
    client = Mock()
    client.get_version.return_value = SimpleNamespace(major=10, minor=99, full_version="10.99.0")
    client.get_board.return_value.document = SimpleNamespace(
        project=SimpleNamespace(path=str(tmp_path)), board_filename=path.name)
    client.close.side_effect = RuntimeError("close")
    monkeypatch.setattr(kicad_ipc, "KiCadServer", lambda *a, **kw: server)
    monkeypatch.setattr(kicad_ipc, "KiCad", lambda **kw: client)
    monkeypatch.setattr(kicad_ipc, "kicad_runtime_identity", lambda: {"cli": "cli"})
    with pytest.raises(ProviderUnavailable, match="cleanup"):
        with kicad_ipc.board_session(path):
            pass
    server.stop.assert_called_once()


def test_assertion_rule_is_not_certified():
    assert _has_assertion(parse_sexpr('(version 1) (rule "r" (constraint assertion "false"))'))


def test_zone_receipt_tracks_named_net_and_all_layers(tmp_path: Path):
    board = tmp_path / "a.kicad_pcb"
    board.write_text('''(kicad_pcb (zone (net "GND") (layers "F.Cu" "B.Cu") (uuid "z")
      (filled_polygon (layer "F.Cu") (pts (xy 1 2) (xy 3 4)))
      (filled_polygon (layer "B.Cu") (pts (xy 5 6) (xy 7 8)))))''')
    zone = zone_fill_receipt(board)["zones"][0]
    assert zone["net_name"] == "GND"
    assert [layer["layer"] for layer in zone["layers"]] == ["B.Cu", "F.Cu"]
    assert all(layer["filled_polygon_sha256"] for layer in zone["layers"])


def test_nightly_uses_distinct_config_version():
    from kicad_auto_mcp.core.library_tables import kicad_config_version, kicad_major_version
    assert kicad_config_version("10.99.0") == "10.99"
    assert kicad_config_version("10.0.8") == "10.0"
    assert kicad_major_version("10.99.0") == 10


def test_refill_saves_requested_zones_and_preserves_project(monkeypatch, tmp_path):
    from contextlib import contextmanager
    document = Mock()
    project = tmp_path / "board.kicad_pro"
    project.write_bytes(b"original project")
    document.save.side_effect = lambda: project.write_bytes(b"migrated by KiCad")

    @contextmanager
    def session(_path):
        yield Mock(), document, "10.99.0"

    monkeypatch.setattr(kicad_ipc, "board_session", session)
    result = kicad_ipc.refill_zones(tmp_path / "board.kicad_pcb", ["zone-a", "zone-b"])
    ids = document.refill_zones.call_args.args[0]
    assert [item.value for item in ids] == ["zone-a", "zone-b"]
    assert result["provider"] == "kicad-ipc"
    document.save.assert_called_once()
    assert project.read_bytes() == b"original project"
