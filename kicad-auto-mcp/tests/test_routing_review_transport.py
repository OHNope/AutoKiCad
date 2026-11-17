import sys

import pytest

from kicad_auto_mcp.core.errors import ProviderUnavailable
from kicad_auto_mcp.pcb.pcb_routing_review import _Client

FAKE_REVIEW = """
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "hang":
        time.sleep(30)
    print(json.dumps({"id": request["id"], "result": {"method": request["method"]}}), flush=True)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the fake binary is a shebang script")
def test_review_client_answers_in_order_and_bounds_a_hung_request(tmp_path):
    binary = tmp_path / "routing-review"
    binary.write_text(f"#!{sys.executable}\n{FAKE_REVIEW}", encoding="utf-8")
    binary.chmod(0o755)
    with _Client(binary, response_timeout_s=2) as client:
        assert client.call("first", {}) == {"method": "first"}
        assert client.call("second", {}, preencoded={"graph": "{}"}) == {"method": "second"}
        with pytest.raises(ProviderUnavailable, match="timed out"):
            client.call("hang", {})


FAKE_PING = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    result = {{"source_digest": {digest!r}}} if request["method"] == "ping" else {{}}
    print(json.dumps({{"id": request["id"], "result": result}}), flush=True)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the fake binary is a shebang script")
def test_a_review_binary_built_from_other_sources_is_refused_with_the_build_command(
        tmp_path, monkeypatch):
    from kicad_auto_mcp.core.errors import KicadAutoError
    from kicad_auto_mcp.pcb.pcb_routing_engine import cargo_workspace, workspace_source_digest
    from kicad_auto_mcp.pcb.pcb_routing_review import REVIEW_ENV, require_review
    from kicad_auto_mcp.runtime.projection import error_envelope

    current = workspace_source_digest(cargo_workspace(), "routing-review")
    for name, digest in (("stale", "sha256:" + "0" * 64), ("current", current)):
        binary = tmp_path / name / "routing-review"
        binary.parent.mkdir()
        binary.write_text(f"#!{sys.executable}\n{FAKE_PING.format(digest=digest)}", encoding="utf-8")
        binary.chmod(0o755)
        monkeypatch.setenv(REVIEW_ENV, str(binary))
        if name == "current":
            assert require_review() == binary
            continue
        with pytest.raises(KicadAutoError) as refused:
            require_review()
        assert refused.value.code == "routing_binary_stale"
        assert error_envelope(refused.value)["recovery_action"]["operation"] == "cargo build --release"
