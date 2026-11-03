"""Direct tests for the official-JLCPCB calculator adapter."""

from kicad_auto_mcp.tools import jlcpcb_impedance_tools as tool


def test_calculator_uses_only_official_samples_and_returns_geometry(monkeypatch):
    monkeypatch.setattr(tool, "_ssl_context", lambda: object())
    monkeypatch.setattr(tool, "_find_template", lambda *args: {
        "appointName": "JLC04161H-7628",
        "receptionDisplayName": "JLC04161H-7628(Standard)",
    })
    monkeypatch.setattr(tool, "_official_parameters", lambda *args: {
        "H1": 8.28, "Er1": 4.4, "S1": 8.0, "T1": 1.6,
        "C1": 1.0, "C2": 0.6, "C3": 1.0, "CEr": 3.8,
        "dCalculateMode": 3.0, "isLinkComputingMode": 0.0,
        "W2LinkW1Incr": 0.5, "ZoTol": 0.5,
    })
    submitted = []

    def official_sample(parameters, _context):
        submitted.append(parameters)
        return 130.0 - 3.0 * parameters["W1"]

    monkeypatch.setattr(tool, "_service_impedance", official_sample)
    result = tool.calculate_jlcpcb_l1_differential_pair("JLC04161H-7628", 0.2032)
    assert result["success"] is True
    assert result["routing"]["signal_layer"] == "L1"
    assert abs(result["routing"]["width_mil"] - 10.0) < 0.02
    assert result["sample_count"] == 11
    assert len(submitted) == 11
    assert all(row["W2"] == round(row["W1"] - 0.5, 4) for row in submitted)


def test_calculator_rejects_invalid_geometry_before_network(monkeypatch):
    monkeypatch.setattr(tool, "_ssl_context", lambda: (_ for _ in ()).throw(AssertionError("network")))
    result = tool.calculate_jlcpcb_l1_differential_pair("JLC04161H-7628", 0)
    assert result["success"] is False
    assert result["error_code"] == "invalid_request"
