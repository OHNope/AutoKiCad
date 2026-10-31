"""Thin adapter for JLCPCB's live impedance-calculator service.

This module deliberately contains no field-solver or empirical impedance model.
Every impedance sample comes from the same JLCPCB web service used by its public
calculator; the local bisection only chooses which width to submit next.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import select
import socket
import ssl
import time
import uuid
from typing import Annotated, Any

from pydantic import Field

from ..runtime.server_core import error_response, mcp

PositiveFloat = Annotated[float, Field(gt=0)]


_API_HOST = "jlcpcb.com"
_API_PREFIX = "/api/jlcTools/impedance"
_WS_HOST = "tools.jlc.com"
_ORIGIN = "https://jlcpcb.com"
_REFERENCE = "https://jlcpcb.com/pcb-impedance-calculator/"


def _ssl_context() -> ssl.SSLContext:
    # macOS' framework Python does not always load Keychain roots.  The system
    # bundle is present on the supported desktop hosts; otherwise use Python's
    # configured trust store and fail closed on certificate errors.
    bundle = "/etc/ssl/cert.pem"
    return ssl.create_default_context(cafile=bundle) if os.path.isfile(bundle) else ssl.create_default_context()


def _post(path: str, payload: dict[str, Any], context: ssl.SSLContext) -> dict[str, Any]:
    connection = http.client.HTTPSConnection(_API_HOST, context=context, timeout=20)
    try:
        connection.request(
            "POST", f"{_API_PREFIX}{path}", json.dumps(payload),
            {"Content-Type": "application/json", "Origin": _ORIGIN,
             "Referer": _REFERENCE, "langType": "en"},
        )
        response = connection.getresponse()
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    if response.status != 200:
        raise RuntimeError(f"JLCPCB calculator returned HTTP {response.status}")
    result = json.loads(raw)
    if result.get("result") not in {None, "success"} and not result.get("success"):
        raise RuntimeError(str(result.get("message") or "JLCPCB calculator request failed"))
    return result


def _open_websocket(job_id: str, context: ssl.SSLContext) -> socket.socket:
    raw = socket.create_connection((_WS_HOST, 443), timeout=15)
    stream = context.wrap_socket(raw, server_hostname=_WS_HOST)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET /jlcTools/webSocket/{job_id} HTTP/1.1\r\nHost: {_WS_HOST}\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
        f"Origin: {_ORIGIN}\r\n\r\n"
    )
    stream.sendall(request.encode("ascii"))
    response = stream.recv(4096)
    if not response.startswith(b"HTTP/1.1 101"):
        stream.close()
        raise RuntimeError("JLCPCB calculator WebSocket upgrade was rejected")
    return stream


def _recv_text(stream: socket.socket, timeout_s: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    pending = b""
    while time.monotonic() < deadline:
        readable, _, _ = select.select([stream], [], [], max(0.1, deadline - time.monotonic()))
        if not readable:
            continue
        chunk = stream.recv(8192)
        if not chunk:
            raise RuntimeError("JLCPCB calculator WebSocket closed before returning a result")
        pending += chunk
        if len(pending) < 2:
            continue
        opcode, size = pending[0] & 0x0F, pending[1] & 0x7F
        offset = 2
        if size == 126:
            if len(pending) < 4:
                continue
            size, offset = int.from_bytes(pending[2:4], "big"), 4
        elif size == 127:
            if len(pending) < 10:
                continue
            size, offset = int.from_bytes(pending[2:10], "big"), 10
        if len(pending) < offset + size:
            continue
        payload, pending = pending[offset:offset + size], pending[offset + size:]
        if opcode == 1:
            return json.loads(payload.decode("utf-8"))
        if opcode == 8:
            raise RuntimeError("JLCPCB calculator WebSocket closed before returning a result")
    raise TimeoutError("JLCPCB calculator did not return a result within the timeout")


def _service_impedance(parameters: dict[str, float], context: ssl.SSLContext) -> float:
    job_id, access_id = str(uuid.uuid4()), str(uuid.uuid4())
    stream = _open_websocket(job_id, context)
    try:
        # The public calculator posts this historical MD5 marker.  It is part of
        # its transport contract, not a calculation performed locally.
        request = {
            "accessId": access_id,
            "impedance_calc_mark": "DiffEdgeCoupledCoatedMicrostrip1B",
            "paramMd5": hashlib.md5(b"[object Object]").hexdigest(),
            "impedance_calc_arg": parameters,
            "uuid": job_id,
        }
        acknowledgement = _post("/calc", request, context)
        if acknowledgement.get("result") != "success" and not acknowledgement.get("success"):
            raise RuntimeError(str(acknowledgement.get("message") or "JLCPCB calculation was not accepted"))
        result = _recv_text(stream, 20)
    finally:
        stream.close()
    if result.get("accessId") != access_id or result.get("impedance_calc_status") != 0:
        raise RuntimeError(str(result.get("impedance_calc_error_msg") or "JLCPCB calculation failed"))
    value = (result.get("impedance_calc_result") or {}).get("dImpedance")
    if not isinstance(value, (int, float)):
        raise RuntimeError("JLCPCB calculation returned no impedance value")
    return float(value)


def _find_template(
    layers: int, thickness_mm: float, outer_copper_oz: float,
    inner_copper_oz: float, stackup_code: str, context: ssl.SSLContext,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "pageNum": 1, "pageSize": 99999, "plateLayerNumber": layers,
        "plateThickness": thickness_mm, "cuprumThickness": outer_copper_oz,
        "boardType": 1, "usePurpose": 1,
    }
    if layers != 2:
        request["innerCopperThickness"] = inner_copper_oz
    response = _post("/selectPageImpedanceDefaultTemplate", request, context)
    choices = ((response.get("body") or {}).get("list") or [])
    matches = [row for row in choices if row.get("appointName") == stackup_code
               and row.get("receptionDisplayName") != "No requirement"]
    if not matches:
        raise ValueError(f"JLCPCB has no current standard stackup {stackup_code!r} for these inputs")
    return matches[0]


def _official_parameters(template: dict[str, Any], pair_gap_mil: float, context: ssl.SSLContext) -> dict[str, float]:
    material = template.get("basicDataList") or []
    prepreg = next((row for row in material if row.get("material") == "Prepreg"), None)
    if not prepreg:
        raise RuntimeError("selected JLCPCB stackup has no L1-to-L2 prepreg")
    copper = _post("/impedance-config/copper-trace-width/list", {}, context).get("data") or []
    coverlay = _post("/impedance-config/coverlay/list", {}, context).get("data") or []
    trace = next((row for row in copper if row.get("systemCopperThickness") == 1
                  and row.get("layerType") == 1 and row.get("baseCopperThickness") == 0.5), None)
    mask = next((row for row in coverlay if row.get("systemCopperThickness") == 1
                 and row.get("layerType") == 1 and row.get("baseCopperThickness") == 0.5), None)
    if not trace or not mask:
        raise RuntimeError("JLCPCB omitted its current outer-layer copper/mask configuration")
    return {
        "H1": float(prepreg["dielectricThick"]) / 0.0254,
        "Er1": float(prepreg["dielectricConstant"]), "S1": pair_gap_mil,
        "T1": float(trace["traceCopperThickness"]),
        "C1": float(mask["coatingAboveSubstrate"]), "C2": float(mask["coatingAboveTrace"]),
        "C3": float(mask["coatingBetweenTraces"]), "CEr": 3.8,
        "dCalculateMode": 3.0, "isLinkComputingMode": 0.0,
        "W2LinkW1Incr": float(trace["traceWidthDelta"]), "ZoTol": 0.5,
    }


@mcp.tool()
def calculate_jlcpcb_l1_differential_pair(
    stackup_code: str,
    pair_gap_mm: PositiveFloat,
    target_impedance_ohm: PositiveFloat = 100.0,
    layer_count: Annotated[int, Field(ge=2)] = 4,
    finished_thickness_mm: PositiveFloat = 1.6,
    outer_copper_oz: PositiveFloat = 1.0,
    inner_copper_oz: PositiveFloat = 0.5,
) -> dict[str, Any]:
    """Get L1 non-coplanar differential-pair geometry from JLCPCB's live calculator.

    The tool queries JLCPCB's current standard stackup data and runs every sampled
    width through its official calculator service.  It supports rigid L1/L2 pairs
    with solder mask; it never substitutes a local impedance formula.
    """
    try:
        if not isinstance(layer_count, int) or layer_count < 2:
            raise ValueError("layer_count must be an integer of at least 2")
        for name, value in (("pair_gap_mm", pair_gap_mm), ("target_impedance_ohm", target_impedance_ohm),
                            ("finished_thickness_mm", finished_thickness_mm),
                            ("outer_copper_oz", outer_copper_oz), ("inner_copper_oz", inner_copper_oz)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                raise ValueError(f"{name} must be positive")
        context = _ssl_context()
        template = _find_template(layer_count, float(finished_thickness_mm), float(outer_copper_oz),
                                  float(inner_copper_oz), stackup_code, context)
        base = _official_parameters(template, float(pair_gap_mm) / 0.0254, context)
        low, high = 2.0, 30.0
        samples: list[tuple[float, float]] = []
        for _ in range(11):
            width = round((low + high) / 2, 4)
            args = dict(base, W1=width, W2=round(width - base["W2LinkW1Incr"], 4))
            impedance = _service_impedance(args, context)
            samples.append((width, impedance))
            if impedance > float(target_impedance_ohm):
                low = width
            else:
                high = width
        width_mil, actual = min(samples, key=lambda row: abs(row[1] - float(target_impedance_ohm)))
        return {
            "success": True, "schema_version": "jlcpcb_official_impedance.v1",
            "provider": "JLCPCB public impedance calculator web service",
            "source_url": _REFERENCE, "transport": "official_web_service",
            "stackup": {"code": template.get("appointName"), "display_name": template.get("receptionDisplayName"),
                         "layers": layer_count, "finished_thickness_mm": finished_thickness_mm,
                         "outer_copper_oz": outer_copper_oz, "inner_copper_oz": inner_copper_oz},
            "routing": {"mode": "Differential Pair (Non coplanar)", "signal_layer": "L1",
                        "reference_layer": "L2", "pair_gap_mm": round(float(pair_gap_mm), 6),
                        "width_mm": round(width_mil * 0.0254, 6), "width_mil": width_mil},
            "target_impedance_ohm": target_impedance_ohm,
            "calculated_impedance_ohm": actual,
            "target_error_ohm": round(actual - float(target_impedance_ohm), 6),
            "sample_count": len(samples),
            "limitations": ["JLCPCB's public calculator backend is an undocumented web-service contract; rerun before ordering if its stackup or service changes."],
        }
    except Exception as exc:
        return error_response(exc)
