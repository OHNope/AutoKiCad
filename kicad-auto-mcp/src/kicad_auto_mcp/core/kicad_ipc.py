"""Isolated headless KiCad IPC provider.

Each operation owns its server and document. Callers must stage any project files before
invoking a mutating operation; the provider never decides where an output is published.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
import re
import subprocess
import sys
import tempfile

from kipy import KiCad
from kipy.proto.board.board_commands_pb2 import CustomRulesStatus, NetlistMatchMode
from kipy.proto.board.board_types_pb2 import ZT_TEARDROP
from kipy.proto.common.types.library_types_pb2 import LibraryType
from kipy.proto.common.types import KIID
from kipy.server import KiCadServer

from .errors import ProviderUnavailable
from .fileio import write_bytes_atomic
from .kicad_install import executable


def kicad_runtime_identity() -> dict[str, str]:
    """Return the executable and exact configuration version used by this KiCad."""
    cli = executable()
    try:
        result = subprocess.run([cli, "--version"], capture_output=True, text=True,
                                timeout=30, check=True)
        match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", result.stdout)
        if not match:
            raise ValueError("unrecognized KiCad version")
        major, minor = int(match[1]), int(match[2])
        if not (major == 11 or (major == 10 and minor == 99)):
            raise ValueError(f"unsupported KiCad version: {match[0]}")
        return {"cli": cli, "version": match[0],
                "config_version": f"{major}.{99 if minor == 99 else 0}"}
    except Exception as exc:
        raise ProviderUnavailable("kicad-ipc", str(exc) or type(exc).__name__) from exc


@contextmanager
def board_session(path: Path) -> Iterator[tuple[KiCad, object, str]]:
    """Open one board in a private server and stop it on every exit."""
    identity = kicad_runtime_identity()
    socket_root = "/tmp" if sys.platform != "win32" and Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="ka-", dir=socket_root) as directory:
        server = KiCadServer(identity["cli"], file_path=str(path.resolve()),
                             socket_path=str(Path(directory) / "ipc.sock"))
        client = None
        try:
            server.start()
            server.wait_for_ready(timeout_s=120)
            client = KiCad(socket_path=server.socket_url, timeout_ms=120000)
            version = client.get_version()
            if not (version.major == 11 or (version.major == 10 and version.minor == 99)):
                raise ProviderUnavailable("kicad-ipc", f"unsupported KiCad version: {version.full_version}")
            document = client.get_board()
            spec = document.document
            actual = Path(spec.project.path) / spec.board_filename
            if actual.resolve() != path.resolve():
                raise ProviderUnavailable("kicad-ipc", f"wrong board loaded: {actual}")
            yield client, document, version.full_version
        except ProviderUnavailable:
            raise
        except Exception as exc:
            raise ProviderUnavailable("kicad-ipc", str(exc) or type(exc).__name__) from exc
        finally:
            # Stop even if closing the socket fails; preserve the active operation error.
            active_error = sys.exc_info()[0] is not None
            cleanup_error = None
            try:
                if client is not None:
                    client.close()
            except Exception as exc:
                cleanup_error = exc
            try:
                server.stop()
            except Exception as exc:
                cleanup_error = cleanup_error or exc
            if cleanup_error and not active_error:
                raise ProviderUnavailable("kicad-ipc", f"cleanup failed: {cleanup_error}") from cleanup_error


def custom_rules_status(board_path: Path) -> dict:
    """Return KiCad's parsed custom-rule status, refusing an unknown response."""
    with board_session(board_path) as (_, board, version):
        response = board.get_custom_design_rules()
        status = {CustomRulesStatus.CRS_NONE: "none", CustomRulesStatus.CRS_VALID: "valid",
                  CustomRulesStatus.CRS_INVALID: "invalid"}.get(response.status)
        if status is None:
            raise ProviderUnavailable("kicad-ipc", f"unknown custom-rule status: {response.status}")
        return {"status": status, "error": response.error_text, "version": version}


def import_netlist(board: Path, netlist: Path, *, dry_run: bool = False,
                   match_mode: str = "uuid", delete_extra_footprints: bool = True,
                   update_footprints: bool = True, transfer_groups: bool = True,
                   override_locks: bool = False) -> dict[str, Any]:
    """Import a netlist into a caller-owned staged board; never publish project files."""
    modes = {"uuid": NetlistMatchMode.NMM_UUID, "reference": NetlistMatchMode.NMM_REFERENCE}
    if match_mode not in modes:
        raise ValueError("match_mode must be uuid or reference")
    if not board.is_absolute() or not netlist.is_absolute():
        raise ValueError("board and netlist paths must be absolute")
    with board_session(board) as (client, document, version):
        client.load_all_libraries(types=LibraryType.LT_FOOTPRINT)
        # Individual failed rows are handled by the import report: unrelated global
        # library rows need not load for a project whose footprints are resolvable.
        client.wait_for_libraries(types=LibraryType.LT_FOOTPRINT, timeout_s=120)
        result = document.import_netlist(str(netlist), dry_run=dry_run,
                                        match_mode=modes[match_mode],
                                        delete_extra_footprints=delete_extra_footprints,
                                        update_footprints=update_footprints,
                                        transfer_groups=transfer_groups, override_locks=override_locks)
        payload = {"report": result.report, "error_count": result.error_count,
                   "warning_count": result.warning_count,
                   "new_footprint_count": result.new_footprint_count,
                   "provider": "kicad-ipc", "kicad_version": version}
        if result.error_count:
            raise ProviderUnavailable("kicad-ipc", f"netlist import reported errors: {result.report}")
        if not dry_run:
            document.save()
        return payload


@contextmanager
def _preserve_fill_project(board: Path) -> Iterator[None]:
    # Saving filled copper can migrate an older .kicad_pro or create a new one.
    # A refill owns only the staged board. Preserve its caller's exact project rules.
    project = board.with_suffix(".kicad_pro")
    original = project.read_bytes() if project.is_file() else None
    try:
        yield
    finally:
        if original is None:
            project.unlink(missing_ok=True)
        elif not project.is_file() or project.read_bytes() != original:
            write_bytes_atomic(project, original)


def refill_zones(board: Path, zone_ids: list[str], *, regenerate_teardrops: bool = False,
                 existing_teardrops: int = 0) -> dict[str, Any]:
    """Rebuild requested teardrops, then fill the complete live set by explicit ID.

    The all-zones command runs KiCad's teardrop manager; the explicit-ID command propagates
    filler failures. A pad's preference for same-net zone connections needs current plane copper
    before the manager runs. Both commands use the same board and project rules.
    """
    if (not (zone_ids or regenerate_teardrops or existing_teardrops)
            or any(not value for value in zone_ids) or len(set(zone_ids)) != len(zone_ids)):
        raise ValueError("zone IDs must be nonempty and unique")
    with _preserve_fill_project(board), board_session(board) as (_, document, version):
        ids = [KIID(value=value) for value in zone_ids]
        if regenerate_teardrops:
            if ids:
                document.refill_zones(ids, block=True, max_poll_seconds=120)
            document.refill_zones(block=True, max_poll_seconds=120)
        drops = []
        if regenerate_teardrops or existing_teardrops:
            drops = [z.id for z in document.get_zones() if z.type == ZT_TEARDROP]
            if not regenerate_teardrops and len(drops) != existing_teardrops:
                raise ValueError("could not bind saved teardrops in KiCad")
        if ids or drops:
            document.refill_zones(ids + drops, block=True, max_poll_seconds=120)
        document.save()
        return {"provider": "kicad-ipc", "kicad_version": version, "live_teardrop_count": len(drops)}
