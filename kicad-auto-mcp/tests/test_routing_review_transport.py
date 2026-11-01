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
