"""JLCPCB/LCSC part lookup and EasyEDA footprint download, with an on-disk cache.

Every network call of the order tools goes through this module.  Requests use the system
``curl`` with a curl user agent: the EasyEDA CloudFront edge rejects python and easyeda2kicad
agents, and rate-limits bursts with 403 for minutes, so footprint downloads are throttled and
cached permanently.  Stock and price change daily, so part lookups are cached for a day and
every returned record carries ``fetched_at``.

The cache lives under the global library root (``vendors/``).  It is a cache, not evidence:
nothing in the manifest points at it, and deleting it only costs re-downloads.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.fileio import write_bytes_atomic, write_json_atomic
from ..core.hash_utils import sha256_hex, sha256_ref
from ..sch import global_library


JLC_SEARCH_URL = ("https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/"
                  "selectSmtComponentList")
EASYEDA_COMPONENT_URL = "https://easyeda.com/api/products/{code}/components?version=6.4.19.5"
USER_AGENT = "curl/8.4.0"
PART_CACHE_TTL_S = 24 * 3600
_MIN_INTERVAL_S = {"jlcpcb.com": 0.4, "easyeda.com": 1.5}
_EASYEDA_UNIT_MM = 0.254
_LIBRARY_TYPES = {"base": "basic", "expand": "extended"}
LCSC_CODE = re.compile(r"^C\d+$")

_THROTTLE_LOCK = threading.Lock()
_LAST_REQUEST: dict[str, float] = {}


class VendorError(KicadAutoError):
    """A vendor request failed in a way the caller should see by code."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(error_code, message)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def cache_root() -> Path:
    """Return ``<global library root>/vendors``."""
    return global_library.library_root() / "vendors"


def _throttle(host: str) -> None:
    interval = _MIN_INTERVAL_S.get(host, 0.5)
    with _THROTTLE_LOCK:
        wait = _LAST_REQUEST.get(host, 0.0) + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST[host] = time.monotonic()


def _http(url: str, *, body: dict[str, Any] | None = None, timeout_s: float = 30) -> tuple[int, bytes]:
    host = re.sub(r"^https?://([^/]+).*$", r"\1", url).removeprefix("www.")
    _throttle(host)
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "body"
        command = ["curl", "-sS", "--compressed", "-m", str(int(timeout_s)), "-A", USER_AGENT,
                   "-o", str(target), "-w", "%{http_code}"]
        payload = None
        if body is not None:
            command += ["-X", "POST", "-H", "Content-Type: application/json", "--data-binary", "@-"]
            payload = json.dumps(body)
        command.append(url)
        try:
            result = subprocess.run(command, input=payload, capture_output=True, text=True,
                                    timeout=timeout_s + 5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VendorError("vendor_unreachable", f"{host}: {exc}") from exc
        if result.returncode != 0:
            raise VendorError("vendor_unreachable", f"{host}: curl exit {result.returncode}: "
                              f"{result.stderr.strip()[:200]}")
        status = int(result.stdout.strip() or 0)
        return status, target.read_bytes() if target.exists() else b""


def _read_cache(path: Path, ttl_s: float | None) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if ttl_s is not None:
        fetched = dt.datetime.fromisoformat(record.get("fetched_at", "1970-01-01T00:00:00+00:00"))
        if (_now() - fetched).total_seconds() > ttl_s:
            return None
    return record


def _normalize_part(item: dict[str, Any], fetched_at: str) -> dict[str, Any]:
    prices = sorted(({"min_qty": int(price.get("startNumber") or 0),
                      "max_qty": int(price.get("endNumber") or -1),
                      "unit_price_usd": float(price.get("productPrice") or 0.0)}
                     for price in item.get("componentPrices") or []), key=lambda p: p["min_qty"])
    return {
        "code": item.get("componentCode"),
        "mpn": item.get("componentModelEn"),
        "manufacturer": item.get("componentBrandEn"),
        "package": item.get("componentSpecificationEn"),
        "category": item.get("componentTypeEn"),
        "description": item.get("describe"),
        "library_type": _LIBRARY_TYPES.get(item.get("componentLibraryType"),
                                           item.get("componentLibraryType")),
        "preferred": bool(item.get("preferredComponentFlag")),
        "stock": int(item.get("stockCount") or 0),
        "prices": prices,
        "datasheet_url": item.get("dataManualUrl") or None,
        "url": item.get("lcscGoodsUrl") or None,
        "fetched_at": fetched_at,
    }


def unit_price(part: dict[str, Any], quantity: int) -> float | None:
    """Return the tier price for ``quantity`` pieces, or None when no tier is published."""
    tiers = [tier for tier in part.get("prices") or [] if tier["min_qty"] <= max(quantity, 1)]
    return tiers[-1]["unit_price_usd"] if tiers else None


def search_parts(keyword: str, *, page_size: int = 10, offline: bool = False) -> dict[str, Any]:
    """Search the JLCPCB assembly parts library; return normalized rows and the fetch time."""
    keyword = keyword.strip()
    if not keyword:
        raise ValueError("keyword must be non-empty")
    cache = cache_root() / "jlcpcb" / "search" / f"{sha256_hex(f'{keyword}|{page_size}')}.json"
    cached = _read_cache(cache, None if offline else PART_CACHE_TTL_S)
    if cached is not None:
        return {**cached, "cache": "hit"}
    if offline:
        raise VendorError("vendor_cache_miss", f"no cached JLCPCB search for {keyword!r}")
    status, data = _http(JLC_SEARCH_URL, body={"keyword": keyword, "currentPage": 1,
                                               "pageSize": page_size, "searchSource": "search"})
    if status != 200:
        raise VendorError("vendor_http_error", f"JLCPCB parts search returned HTTP {status}")
    try:
        page = json.loads(data)["data"]["componentPageInfo"]
    except (ValueError, KeyError, TypeError) as exc:
        raise VendorError("vendor_bad_response", f"unexpected JLCPCB search response: {exc}") from exc
    fetched_at = _now().isoformat()
    rows = [_normalize_part(item, fetched_at) for item in (page or {}).get("list") or []]
    record = {"keyword": keyword, "fetched_at": fetched_at, "total": (page or {}).get("total"),
              "parts": rows}
    write_json_atomic(cache, record)
    for row in rows:
        if row.get("code"):
            write_json_atomic(cache_root() / "jlcpcb" / "parts" / f"{row['code']}.json", row)
    return {**record, "cache": "miss"}


def lookup_part(code: str, *, offline: bool = False) -> dict[str, Any] | None:
    """Return the normalized record for one LCSC code, or None when JLCPCB does not list it."""
    code = code.strip().upper()
    if not LCSC_CODE.match(code):
        raise ValueError(f"not an LCSC part code: {code!r}")
    cached = _read_cache(cache_root() / "jlcpcb" / "parts" / f"{code}.json",
                         None if offline else PART_CACHE_TTL_S)
    if cached is not None:
        return cached
    result = search_parts(code, page_size=5, offline=offline)
    return next((row for row in result["parts"] if row.get("code") == code), None)


def _easyeda_pads(data_str: dict[str, Any]) -> list[dict[str, Any]]:
    head = data_str.get("head") or {}
    origin_x, origin_y = float(head.get("x", 0)), float(head.get("y", 0))
    pads = []
    for shape in data_str.get("shape") or []:
        if not isinstance(shape, str) or not shape.startswith("PAD~"):
            continue
        fields = shape.split("~")
        layer = {"1": "top", "2": "bottom", "11": "multi"}.get(fields[6], fields[6])
        pads.append({
            "number": fields[8],
            # 10 mil units, y down -> mm, y up, relative to the footprint origin.
            "x_mm": (float(fields[2]) - origin_x) * _EASYEDA_UNIT_MM,
            "y_mm": -(float(fields[3]) - origin_y) * _EASYEDA_UNIT_MM,
            "width_mm": float(fields[4]) * _EASYEDA_UNIT_MM,
            "height_mm": float(fields[5]) * _EASYEDA_UNIT_MM,
            "rotation_deg": float(fields[11] or 0) if len(fields) > 11 else 0.0,
            "layer": layer,
            "plated_hole": bool(fields[9] and float(fields[9]) > 0),
        })
    return pads


#: Arcs in a body outline are sampled at this step; a two-arc circle keeps its round shape.
_ARC_STEP_DEG = 10.0
_BODY_LAYER = "99"


def _arc_points(start: tuple[float, float], rx: float, ry: float, phi_deg: float, large: bool,
                sweep: bool, end: tuple[float, float]) -> list[tuple[float, float]]:
    """Points after ``start`` along an SVG elliptical arc to ``end`` (SVG 1.1 F.6.5)."""
    rx, ry = abs(rx), abs(ry)
    if rx < 1e-12 or ry < 1e-12 or start == end:
        return [end]
    phi = math.radians(phi_deg)
    cos, sin = math.cos(phi), math.sin(phi)
    dx, dy = (start[0] - end[0]) / 2, (start[1] - end[1]) / 2
    x1, y1 = cos * dx + sin * dy, -sin * dx + cos * dy
    scale = (x1 / rx) ** 2 + (y1 / ry) ** 2
    if scale > 1:
        rx, ry = rx * math.sqrt(scale), ry * math.sqrt(scale)
    numerator = rx * rx * ry * ry - rx * rx * y1 * y1 - ry * ry * x1 * x1
    denominator = rx * rx * y1 * y1 + ry * ry * x1 * x1
    factor = math.sqrt(max(0.0, numerator / denominator)) * (-1 if large == sweep else 1)
    cx1, cy1 = factor * rx * y1 / ry, -factor * ry * x1 / rx
    cx = cos * cx1 - sin * cy1 + (start[0] + end[0]) / 2
    cy = sin * cx1 + cos * cy1 + (start[1] + end[1]) / 2
    first = math.atan2((y1 - cy1) / ry, (x1 - cx1) / rx)
    span = math.atan2((-y1 - cy1) / ry, (-x1 - cx1) / rx) - first
    if sweep and span < 0:
        span += 2 * math.pi
    elif not sweep and span > 0:
        span -= 2 * math.pi
    count = max(2, math.ceil(abs(span) / math.radians(_ARC_STEP_DEG)))
    points = []
    for index in range(1, count):
        angle = first + span * index / count
        points.append((cx + rx * math.cos(angle) * cos - ry * math.sin(angle) * sin,
                       cy + rx * math.cos(angle) * sin + ry * math.sin(angle) * cos))
    return [*points, end]


def _path_polygons(path: str) -> list[list[tuple[float, float]]]:
    """Closed outlines of an EasyEDA (absolute SVG) path: one polygon per ``M`` subpath.

    ``L``/``H``/``V`` add vertices and ``A`` is sampled; a curve (``C``/``Q``/``S``/``T``)
    keeps its end point, which bounds a body outline closely enough.
    """
    polygons: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    tokens = re.findall(r"[A-Za-z]|-?\d*\.?\d+(?:e-?\d+)?", path)

    def close() -> None:
        unique = list(dict.fromkeys(current))
        if len(unique) >= 3:
            polygons.append(unique)
        current.clear()

    index, command = 0, ""
    arity = {"M": 2, "L": 2, "H": 1, "V": 1, "A": 7, "C": 6, "Q": 4, "S": 4, "T": 2}
    while index < len(tokens):
        token = tokens[index]
        if token.isalpha():
            command, index = token.upper(), index + 1
            if command == "Z":
                close()
            continue
        count = arity.get(command)
        if count is None or index + count > len(tokens):
            break
        values = [float(value) for value in tokens[index:index + count]]
        index += count
        last = current[-1] if current else (0.0, 0.0)
        if command == "M":
            close()
            current.append((values[0], values[1]))
            command = "L"  # further pairs after a moveto are line-tos
        elif command == "L" or command in {"C", "Q", "S", "T"}:
            current.append((values[-2], values[-1]))
        elif command == "H":
            current.append((values[0], last[1]))
        elif command == "V":
            current.append((last[0], values[0]))
        elif command == "A":
            current.extend(_arc_points(last, values[0], values[1], values[2], bool(values[3]),
                                       bool(values[4]), (values[5], values[6])))
    close()
    return polygons


def _easyeda_body(data_str: dict[str, Any]) -> tuple[list[list[dict[str, float]]], int]:
    """Component body outlines (EasyEDA layer 99), mm, y up, origin-relative: ``(polygons, ignored)``.

    Every layer-99 ``SOLIDREGION`` subpath and ``CIRCLE`` is its own polygon -- merging them into
    one point list turned two separate bodies into the hull around both.  ``ignored`` counts the
    other layer-99 shapes (tracks, arcs), which do not describe a closed body.
    """
    head = data_str.get("head") or {}
    origin_x, origin_y = float(head.get("x", 0)), float(head.get("y", 0))

    def to_mm(x: float, y: float) -> dict[str, float]:
        return {"x_mm": (x - origin_x) * _EASYEDA_UNIT_MM, "y_mm": -(y - origin_y) * _EASYEDA_UNIT_MM}

    polygons: list[list[dict[str, float]]] = []
    ignored = 0
    for shape in data_str.get("shape") or []:
        if not isinstance(shape, str):
            continue
        fields = shape.split("~")
        if fields[0] == "SOLIDREGION" and len(fields) > 3 and fields[1] == _BODY_LAYER:
            polygons += [[to_mm(x, y) for x, y in outline] for outline in _path_polygons(fields[3])]
        elif fields[0] == "CIRCLE" and len(fields) > 5 and fields[5] == _BODY_LAYER:
            cx, cy, radius = float(fields[1]), float(fields[2]), float(fields[3])
            polygons.append([to_mm(cx + radius * math.cos(2 * math.pi * step / 36),
                                   cy + radius * math.sin(2 * math.pi * step / 36))
                             for step in range(36)])
        elif _BODY_LAYER in fields[1:7]:
            ignored += 1
    return polygons, ignored


def easyeda_footprint(code: str, *, offline: bool = False) -> dict[str, Any]:
    """Return the EasyEDA footprint JLCPCB places for ``code``: pads in mm, y up, origin-relative.

    ``body_polygons`` are the layer-99 component body outlines in the same frame, one per region.
    """
    code = code.strip().upper()
    if not LCSC_CODE.match(code):
        raise ValueError(f"not an LCSC part code: {code!r}")
    path = cache_root() / "easyeda" / "footprints" / f"{code}.json"
    if not path.is_file():
        if offline:
            raise VendorError("vendor_cache_miss", f"no cached EasyEDA footprint for {code}")
        status, data = _http(EASYEDA_COMPONENT_URL.format(code=code))
        if status == 403:
            raise VendorError("vendor_rate_limited",
                              "EasyEDA returned 403 (rate limit); retry in a few minutes")
        if status != 200:
            raise VendorError("vendor_http_error", f"EasyEDA returned HTTP {status} for {code}")
        try:
            json.loads(data)
        except ValueError as exc:
            raise VendorError("vendor_bad_response", f"EasyEDA response for {code} is not JSON") from exc
        write_bytes_atomic(path, data)
    data = path.read_bytes()
    try:
        result = json.loads(data).get("result") or {}
        package = result["packageDetail"]
        data_str = package["dataStr"]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise VendorError("vendor_footprint_missing", f"EasyEDA has no footprint for {code}") from exc
    pads = _easyeda_pads(data_str)
    if not pads:
        raise VendorError("vendor_footprint_missing", f"EasyEDA footprint for {code} has no pads")
    body, ignored = _easyeda_body(data_str)
    return {
        "code": code,
        "source": "easyeda",
        "package": ((data_str.get("head") or {}).get("c_para") or {}).get("package") or package.get("title"),
        "sha256": sha256_ref(data),
        "pads": pads,
        "body_polygons": body,
        "body_ignored_shapes": ignored,
    }
