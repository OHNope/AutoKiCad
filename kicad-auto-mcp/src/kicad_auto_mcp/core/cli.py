from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from copy import deepcopy

from .sexpr_lite import child as _child, children as _children, loads, tag as _tag, text as _value
from .profiling import stage as profile_stage
from .kicad_install import KiCadCliError, executable
from .zone_fill import clear_zone_fill, zone_fill_receipt
from .kicad_ipc import refill_zones
from .hash_utils import (cached_file_sha256, canonical_json_bytes, canonical_json_sha256,
                         file_revision, sha256_ref)
from .fileio import project_rules_document
from .operation_control import OperationCanceled
from .drc_normalization import (footprint_item_owners, is_blocking_violation, normalize_unconnected_items,
                                zone_fragment_count)
from .library_tables import (PROJECT_LIBRARY_TABLES, exact_library_item, rebased_library_table_text,
                             rebase_project_library_tables, resolve_effective_library_tables)
from . import drc_custom_rules


# A netlist export and an ERC run are pure functions of the schematic plus the project settings that
# KiCad reads alongside it, and every write in this server lands through an atomic replace.  Keying
# on those contents lets independent tools inspect one unchanged snapshot without each paying for
# its own ~1.2 s netlist or ~4.6 s ERC subprocess.
_NETLIST_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_ERC_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
# The same reasoning applies to a board DRC, which is the most expensive of the three (~6 s of
# process start plus board load).  A routing session reads the report several times over one
# unchanged board -- once for the count, again per violation type -- and paid for a full rerun
# each time.
_PCB_DRC_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_CLI_SNAPSHOT_CACHE_LIMIT = 8


@lru_cache(maxsize=1)
def kicad_version() -> str:
    """Return the installed KiCad CLI semantic version without invoking a shell."""
    command = [executable(), "--version"]
    with profile_stage("kicad_cli"):
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        raise KiCadCliError("version", command, result.returncode, result.stdout, result.stderr)
    match = re.search(r"\b(\d+\.\d+(?:\.\d+)?)\b", result.stdout)
    if not match:
        raise KiCadCliError("version", command, result.returncode, result.stdout,
                            "could not parse kicad-cli version")
    return match.group(1)


def schematic_format_version() -> int:
    """Select the native schematic file revision for the installed KiCad major."""
    major = int(kicad_version().split(".", 1)[0])
    formats = {8: 20231120, 9: 20250114, 10: 20260306, 11: 20260306}
    if major not in formats:
        raise KiCadCliError("version", [executable(), "--version"], 2, "",
                            f"unsupported KiCad major for schematic authoring: {major}")
    return formats[major]


def run_kicad_cli(stage: str, args: list[str], *, timeout_s: float = 120,
         should_cancel: Callable[[], None] | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    command = [executable(), *args]
    with profile_stage("kicad_cli"):
        if should_cancel is None:
            result = subprocess.run(command, capture_output=True, text=True, env=env,
                                    timeout=timeout_s, check=False)
        else:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, env=env)
            started = time.monotonic()
            try:
                while process.poll() is None:
                    should_cancel()
                    if time.monotonic() - started >= timeout_s:
                        raise OperationCanceled("pcb-cli", "timeout")
                    time.sleep(0.05)
                stdout, stderr = process.communicate()
                result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=2)
                raise
    if result.returncode != 0:
        raise KiCadCliError(stage, command, result.returncode, result.stdout, result.stderr)
    return result


def _canonical_topology(raw: str) -> dict[str, Any]:
    """Remove export dates and geometry; retain component identity and net pin membership."""
    root = loads(raw)
    components_node = _child(root, "components") or []
    nets_node = _child(root, "nets") or []
    components = sorted(
        (
            {"reference": _value(item, "ref"), "value": _value(item, "value"), "footprint": _value(item, "footprint")}
            for item in components_node[1:] if isinstance(item, list) and item and _tag(item[0]) == "comp"
        ),
        key=lambda item: item["reference"],
    )
    nets = []
    for net in nets_node[1:]:
        if not isinstance(net, list) or not net or _tag(net[0]) != "net":
            continue
        nodes = sorted(
            ({"reference": _value(node, "ref"), "pin": _value(node, "pin")} for node in net[1:] if isinstance(node, list) and node and _tag(node[0]) == "node"),
            key=lambda item: (item["reference"], item["pin"]),
        )
        nets.append({"name": _value(net, "name"), "nodes": nodes})
    nets.sort(key=lambda item: (item["name"], json.dumps(item["nodes"], sort_keys=True)))
    return {"components": components, "nets": nets}


SHEETFILE_PATTERN = re.compile(rb'\(property\s+"Sheet ?file"\s+"((?:[^"\\]|\\.)*)"')


def _schematic_hierarchy(root: Path, root_bytes: bytes | None = None) -> list[tuple[Path, bytes]]:
    """The schematic and every sub-sheet it reaches, each file once."""
    seen: set[Path] = set()
    pending, out = [root], []
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        if path == root and root_bytes is not None:
            data = root_bytes
        else:
            data = path.read_bytes() if path.is_file() else b""
        out.append((path, data))
        pending.extend((path.parent / match.decode("utf-8")).resolve()
                       for match in SHEETFILE_PATTERN.findall(data))
    return out


def _snapshot_key(board: Path, *, siblings: tuple[str, ...] = (".kicad_pro",),
                  directory_files: tuple[str, ...] = (),
                  ) -> tuple[str, str] | None:
    """Identify the board and its DRC sidecars, or None when they cannot be read."""
    resolved = board.resolve()
    digest = hashlib.sha256()
    try:
        digest.update(resolved.read_bytes())
        # Severity classes and custom rules live in sibling files, so a report is only reusable
        # while those are unchanged too.  KiCad rewrites the .kicad_pro whenever the project is
        # opened; its parsed content is what a run reads.
        for suffix in siblings:
            sibling = resolved.with_suffix(suffix)
            if suffix == ".kicad_pro" and sibling.is_file():
                document = project_rules_document(sibling)
                digest.update(canonical_json_bytes(document) if document is not None
                              else sibling.read_bytes())
            else:
                digest.update(sibling.read_bytes() if sibling.is_file() else b"")
        # Project library tables sit in the directory, not beside the stem.
        for name in directory_files:
            item = resolved.parent / name
            digest.update(item.read_bytes() if item.is_file() else b"")
    except OSError:
        return None
    return str(resolved), digest.hexdigest()


def _remember_snapshot_result(cache: dict[tuple[str, str], dict[str, Any]],
                              key: tuple[str, str] | None, result: dict[str, Any]) -> dict[str, Any]:
    if key is None:
        return result
    stale = [item for item in cache if item[0] == key[0] and item != key]
    for item in stale:
        cache.pop(item, None)
    while len(cache) >= _CLI_SNAPSHOT_CACHE_LIMIT:
        cache.pop(next(iter(cache)))
    cache[key] = deepcopy(result)
    return result


def generate_netlist(schematic: Path) -> dict[str, Any]:
    key = _native_schematic_cache_key(schematic)
    cached = _NETLIST_CACHE.get(key) if key is not None else None
    if cached is not None:
        return deepcopy(cached)
    with tempfile.TemporaryDirectory(prefix="kicad-auto-netlist-") as directory:
        output = Path(directory) / "schematic.net"
        env = {**os.environ, "KIPRJMOD": str(schematic.resolve().parent)}
        result = run_kicad_cli("netlist", ["sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(output), str(schematic)], env=env)
        raw = output.read_text(encoding="utf-8")
    topology = _canonical_topology(raw)
    normalized = json.dumps(topology, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return _remember_snapshot_result(_NETLIST_CACHE, key, {
        "success": True,
        "sha256": sha256_ref(raw),
        "topology_fingerprint": sha256_ref(normalized),
        "topology": topology,
        "raw": raw,
        "stdout": result.stdout,
    })


def _owning_project(schematic: Path) -> Path | None:
    """The project a same-directory scratch copy (``.<stem>.<tag>.kicad_sch``) was taken from.

    KiCad binds a schematic to the ``.kicad_pro`` of the same stem and only then loads that
    project's sym/fp-lib-tables.  A scratch copy has no such file, so every project library
    reads as missing (``lib_symbol_issues``/``footprint_link_issues``) and the project's ERC
    severities are ignored.  None when the schematic has its own project or none can be named.
    """
    if not schematic.name.startswith(".") or schematic.with_suffix(".kicad_pro").exists():
        return None
    projects = sorted(item for item in schematic.parent.glob("*.kicad_pro")
                      if not item.name.startswith("."))
    named = [item for item in projects if schematic.name.startswith(f".{item.stem}.")]
    return named[0] if named else projects[0] if len(projects) == 1 else None


@lru_cache(maxsize=128)
def _schematic_library_ids(path: Path, revision: tuple[int, ...]) -> tuple[tuple[str, str], ...]:
    return _library_ids_in_schematic(path.read_text(encoding="utf-8"))


def _library_ids_in_schematic(text: str) -> tuple[tuple[str, str], ...]:
    root = loads(text)
    ids = []
    for symbol in _children(root, "symbol"):
        lib_id = _value(symbol, "lib_id")
        if lib_id:
            ids.append(("symbol", lib_id))
        for prop in _children(symbol, "property"):
            if len(prop) >= 3 and prop[1] == "Footprint" and prop[2]:
                ids.append(("footprint", str(prop[2])))
    return tuple(ids)


def schematic_provider_cache_key(
    schematic: Path, *, extra_footprints: tuple[str, ...] = (), relocating: bool = False,
    root_bytes: bytes | None = None,
) -> tuple[str, str]:
    """Bind native checks to their inputs. Relocation keys compare write findings only."""
    resolved = schematic.resolve()
    hierarchy = _schematic_hierarchy(resolved, root_bytes)
    library_ids = {("footprint", lib_id) for lib_id in extra_footprints}
    for path, data in hierarchy:
        if path == resolved and root_bytes is not None:
            library_ids.update(_library_ids_in_schematic(data.decode("utf-8")))
        elif data:
            library_ids.update(_schematic_library_ids(path, file_revision(path)))
    tables = resolve_effective_library_tables(resolved)
    resources = []
    for kind, lib_id in sorted(library_ids):
        item = exact_library_item(kind, lib_id, tables["tables"][kind])
        if item:
            resource = Path(item["path"])
            resources.append((kind, lib_id, str(resource), cached_file_sha256(resource)))
    project = _owning_project(resolved) or resolved.with_suffix(".kicad_pro")
    rules = project_rules_document(project) if project.is_file() else None
    if rules is None and project.is_file():
        rules = cached_file_sha256(project)
    table_paths = [resolved.parent / name for name in PROJECT_LIBRARY_TABLES
                   if (resolved.parent / name).is_file()]
    if relocating:
        dependencies = {
            "sheets": [(os.path.relpath(path, resolved.parent), sha256_ref(data), path.is_file())
                       for path, data in hierarchy],
            "project": rules,
            "project_tables": {table.name: sha256_ref(rebased_library_table_text(
                table.read_text(encoding="utf-8"), table.parent)) for table in table_paths},
            "table_resolution": {
                kind: [(entry["nickname"], entry["type"], entry["resolved_uri"],
                        entry["table_resolvable"], entry.get("error"))
                       for entry in entries]
                for kind, entries in tables["tables"].items()
            },
            "config_version": tables["config_version"],
            "library_resources": resources,
        }
    else:
        dependencies = {
            "sheets": [(str(path), sha256_ref(data), path.is_file()) for path, data in hierarchy],
            "project": (str(project), rules),
            "project_tables": {table.name: cached_file_sha256(table) for table in table_paths},
            "table_resolution": tables["table_hash"],
            "library_resources": resources,
        }
    return str(resolved), canonical_json_sha256(dependencies)


def _native_schematic_cache_key(schematic: Path) -> tuple[str, str] | None:
    # KiCad owns native input diagnostics, even when the Python reader cannot bind a cache key.
    try:
        return schematic_provider_cache_key(schematic)
    except (OSError, ValueError):
        return None


def run_erc(schematic: Path) -> dict[str, Any]:
    key = _native_schematic_cache_key(schematic)
    project = _owning_project(schematic)
    cached = _ERC_CACHE.get(key) if key is not None else None
    if cached is not None:
        return deepcopy(cached)
    borrowed = schematic.with_suffix(".kicad_pro") if project is not None else None
    local_settings = schematic.with_suffix(".kicad_prl")
    settings_existed = local_settings.exists()
    try:
        if borrowed is not None:
            # A temporary project of the copy's own stem, removed below with the .kicad_prl
            # KiCad writes beside it.
            shutil.copy2(project, borrowed)
        with tempfile.TemporaryDirectory(prefix="kicad-auto-erc-") as directory:
            output = Path(directory) / "erc.json"
            env = {**os.environ, "KIPRJMOD": str(schematic.resolve().parent)}
            result = run_kicad_cli("erc", ["sch", "erc", "--format", "json", "--severity-all", "-o", str(output), str(schematic)], env=env)
            report = json.loads(output.read_text(encoding="utf-8"))
    finally:
        if borrowed is not None:
            borrowed.unlink(missing_ok=True)
            if not settings_existed:
                local_settings.unlink(missing_ok=True)
    return _remember_snapshot_result(
        _ERC_CACHE, key, {"success": True, "report": report, "stdout": result.stdout},
    )


def run_pcb_drc(board: Path, *, timeout_s: float = 120,
                should_cancel: Callable[[], None] | None = None,
                refill_zones: bool = False) -> dict[str, Any]:
    """Run ``kicad-cli pcb drc``; ``refill_zones`` refills a throwaway copy, never ``board``.

    kicad-cli silently drops every custom rule of a ``.kicad_dru`` KiCad cannot load, so the
    rules are proven to load first (``drc_custom_rules``): the result carries that evidence as
    ``custom_rules``, and a file KiCad rejects raises ``DrcCustomRulesError`` instead of a
    report computed without it.
    """
    key = _snapshot_key(board, siblings=(".kicad_pro", ".kicad_dru"),
                        directory_files=("fp-lib-table", "sym-lib-table"))
    if key is not None and refill_zones:
        key = (key[0] + "#refill_zones", key[1])
    cached = _PCB_DRC_CACHE.get(key) if key is not None else None
    if cached is not None:
        return deepcopy(cached)
    custom_rules = drc_custom_rules.verify_drc_custom_rules(board)
    with tempfile.TemporaryDirectory(prefix="kicad-auto-drc-") as directory:
        output = Path(directory) / "drc.json"
        target = board
        if refill_zones:
            # The copy keeps the board's stem so KiCad binds the copied project/rule sidecars.
            target = Path(directory) / board.name
            shutil.copy2(board, target)
            for suffix in (".kicad_pro", ".kicad_dru"):
                sibling = board.with_suffix(suffix)
                if sibling.is_file():
                    shutil.copy2(sibling, target.with_suffix(suffix))
            # Without the project's library tables the scratch copy reports every project
            # footprint library as missing.
            rebase_project_library_tables(board.parent, target.parent)
        result = run_kicad_cli("pcb_drc", ["pcb", "drc", "--format", "json", "--severity-all",
                                  *(["--refill-zones"] if refill_zones else []),
                                  "-o", str(output), str(target)],
                      timeout_s=timeout_s, should_cancel=should_cancel)
        report = json.loads(output.read_text(encoding="utf-8"))
    violations = report.get("violations", [])
    unconnected = normalize_unconnected_items(report.get("unconnected_items"))
    return _remember_snapshot_result(_PCB_DRC_CACHE, key, {
        "success": True,
        "clean": not any(is_blocking_violation(item) for item in violations) and not unconnected,
        "footprint_owners": footprint_item_owners(board.read_text(encoding="utf-8")),
        "violation_count": len(violations),
        "unconnected_count": len(unconnected),
        "zone_fragment_unconnected_count": zone_fragment_count(unconnected),
        "custom_rules": custom_rules,
        "report": report,
        "stdout": result.stdout,
    })


def pcb_drc_report(board: Path, output: Path, *, schematic_parity: bool = False,
                   timeout_s: float = 120) -> dict[str, Any]:
    """Run ``kicad-cli pcb drc`` writing its JSON report to ``output``; the provider call record.

    For reviewers that keep the raw provider evidence; ``run_pcb_drc`` is the cached, judged
    form used by applies.
    """
    arguments = ["pcb", "drc", "--format", "json", "--severity-all",
                 *(["--schematic-parity"] if schematic_parity else []),
                 "--output", str(output), str(board)]
    result = run_kicad_cli("pcb_drc", arguments, timeout_s=timeout_s)
    return {"command": [executable(), *arguments], "exit_code": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr}


def resave_pcb_native(board: Path, *, timeout_s: float = 120) -> bytes:
    """``board`` as KiCad itself writes it (``kicad-cli pcb upgrade --force``).

    Runs on an isolated copy, so ``board`` is untouched and KiCad drops no ``.kicad_prl``
    beside it.
    """
    with tempfile.TemporaryDirectory(prefix="kicad-auto-native-") as directory:
        target = Path(directory) / board.name
        shutil.copyfile(board, target)
        for suffix in (".kicad_pro", ".kicad_dru"):
            sibling = board.with_suffix(suffix)
            if sibling.is_file():
                shutil.copyfile(sibling, target.with_suffix(suffix))
        rebase_project_library_tables(board.parent, target.parent)
        run_kicad_cli("pcb_upgrade", ["pcb", "upgrade", "--force", str(target)], timeout_s=timeout_s)
        return target.read_bytes()


def fill_pcb_zones(board: Path) -> dict[str, Any]:
    """Fill every copper zone using KiCad's native ZONE_FILLER and save the board.

    KiCad's zone filler is all-or-nothing (a subset fill would clear the untouched
    zones), so this always re-fills every zone. The response carries a per-zone
    ``filled_polygon_sha256`` (``detail.zone_fill.zones[]`` on the apply outcome),
    which is the audit mechanism for "refill touched layers; prove the untouched
    layer unchanged": compare the untouched layer's hashes against the previous
    fill.
    """
    try:
        clear_zone_fill(board)
        before = zone_fill_receipt(board)
        ids = [zone["uuid"] for zone in before["zones"]]
        result = refill_zones(board.resolve(), ids)
        payload = zone_fill_receipt(board)
        if {zone["uuid"] for zone in payload["zones"]} != set(ids):
            raise ValueError("zone identities changed during refill")
    except (ValueError, OSError) as exc:
        raise KiCadCliError("zone_fill", [executable()], 1, "", str(exc)) from exc
    return {"success": True, **result, **payload}
