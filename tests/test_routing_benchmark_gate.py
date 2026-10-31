import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "benchmarks/routing/bench.py"
SPEC = importlib.util.spec_from_file_location("routing_bench", SCRIPT)
BENCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


def _case(case_id, status, **metrics):
    return {"id": case_id, "category": "synthetic_close", "status": status,
            "plan": {"success": status != "failed", "failure_reason": None},
            "metrics": {"elapsed_s": 1.0, **metrics}}


def _results(*cases):
    # Both sides measured with the pinned ruler, which the gate requires before comparing.
    ruler = {"trees": BENCH._locked_trees(), "binary_sha256": "b", "kicad_cli": "10.0.5"}
    return {"label": "x", "ruler": ruler, "cases": {c["id"]: c for c in cases}}


def test_gate_flags_status_drops_and_metrics_beyond_tolerance(tmp_path):
    baseline = _results(_case("a", "legal", skew_mm=1.0, via_count=0),
                        _case("b", "legal", skew_mm=1.0, via_count=0),
                        _case("c", "failed"), _case("d", "legal", skew_mm=0.2))
    candidate = _results(_case("a", "failed"),                       # legal -> failed
                         _case("b", "legal", skew_mm=1.2, via_count=0),  # +0.2 > max(0.05, 10%)
                         _case("c", "illegal"),                       # fail-closed -> unsafe copper
                         _case("d", "legal", skew_mm=0.24))           # +0.04 within tolerance
    found = {(r["id"], r["kind"]) for r in BENCH.compare(baseline, candidate)}
    assert found == {("a", "status"), ("b", "metric"), ("c", "status")}

    base, cand = tmp_path / "base.json", tmp_path / "cand.json"
    base.write_text(json.dumps(baseline))
    cand.write_text(json.dumps(candidate))
    assert BENCH.main(["gate", "--baseline", str(base), "--candidate", str(cand)]) == 1
    assert BENCH.main(["gate", "--baseline", str(base), "--candidate", str(base)]) == 0
