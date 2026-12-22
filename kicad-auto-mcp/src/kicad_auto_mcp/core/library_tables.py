"""Effective KiCad library tables: global and project sym/fp-lib-table parsing, KiCad path
variable expansion, and the library entries every index and lookup starts from."""

from __future__ import annotations

import os
import re
import hashlib
import json
from pathlib import Path
from typing import Any
from .sexpr_lite import children as _children, loads, text as _text
from .hash_utils import canonical_json_sha256, file_revision
from .symbol_directory import unpacked_symbol_resource
from .kicad_install import config_dirs, shared_support_dirs, installed_version


def symbol_roots() -> list[Path]:
    candidates = [
        Path(os.environ.get("KICAD_SYMBOL_DIR", "")),
        *(support / "symbols" for support in shared_support_dirs()),
        Path.home() / "Documents/KiCad" / "symbols",
    ]
    return [path for path in candidates if str(path) != "." and path.is_dir()]


def footprint_roots() -> list[Path]:
    candidates = [
        Path(os.environ.get("KICAD_FOOTPRINT_DIR", "")),
        *(support / "footprints" for support in shared_support_dirs()),
        Path.home() / "Documents/KiCad" / "footprints",
    ]
    return [path for path in candidates if str(path) != "." and path.is_dir()]


def kicad_config_version(value: int | str | None) -> str:
    """Select the exact global-table configuration directory, including nightlies."""
    raw = str(value) if value is not None else (os.environ.get("KICAD_VERSION") or os.environ.get("KICAD_MAJOR") or installed_version())
    parts = raw.split(".")
    major = int(parts[0])
    minor = int(parts[1]) if len(parts) > 1 else 0
    return f"{major}.{99 if minor == 99 else 0}"


def kicad_major_version(value: int | str | None) -> int:
    return int(kicad_config_version(value).split(".")[0])


def _builtin_variables(major: int) -> dict[str, str]:
    major = int(str(major).split(".")[0])
    symbols = os.environ.get(f"KICAD{major}_SYMBOL_DIR") or os.environ.get("KICAD_SYMBOL_DIR")
    footprints = os.environ.get(f"KICAD{major}_FOOTPRINT_DIR") or os.environ.get("KICAD_FOOTPRINT_DIR")
    supports = shared_support_dirs()
    symbols = symbols or (str(supports[0] / "symbols") if supports else None)
    footprints = footprints or (str(supports[0] / "footprints") if supports else None)
    variables = {f"KICAD{major}_SYMBOL_DIR": symbols, f"KICAD{major}_FOOTPRINT_DIR": footprints}
    # An unknown stock-library root stays unset, so only a table entry that uses it fails.
    return {**{name: value for name, value in variables.items() if value}, "KIPRJMOD": ""}


def _expand_uri(uri: str, project_root: Path | None, major: int) -> Path:
    variables = {**os.environ, **_builtin_variables(major)}
    variables["KIPRJMOD"] = str(project_root or "")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            # KiCad reads another version's stock variable as its own: the 11.0 nightly ships
            # tables that still say KICAD10_SYMBOL_DIR.
            name = re.sub(r"^KICAD\d+_(SYMBOL|FOOTPRINT)_DIR$", rf"KICAD{major}_\1_DIR", name)
        if name not in variables:
            raise ValueError(f"unresolved library variable: {name}")
        return str(variables[name])

    expanded = re.sub(r"\$\{([^}]+)\}", replace, uri)
    path = Path(expanded).expanduser()
    if not path.is_absolute() and project_root:
        path = project_root / path
    return path.resolve()


def _global_table_candidates(kind: str, major: int | str) -> list[Path]:
    """The user's global table, or KiCad's stock template table when the user has none.

    KiCad copies the template table into the config directory on its first launch, so a machine
    where KiCad never ran (a CI runner, a fresh account) resolves the stock libraries the same way.
    """
    filename = "sym-lib-table" if kind == "symbol" else "fp-lib-table"
    roots = [Path(os.environ.get("KICAD_CONFIG_HOME", "")), *config_dirs(major)]
    user = [root / filename for root in roots if str(root) != "."]
    if any(path.is_file() for path in user):
        return user
    return [support / "template" / filename for support in shared_support_dirs()][:1]


def _parse_table(path: Path, kind: str, project_root: Path | None, major: int,
                 source: str, stack: tuple[Path, ...] = ()) -> list[dict[str, Any]]:
    resolved_table = path.resolve()
    if resolved_table in stack:
        raise ValueError("cyclic nested library table: " + " -> ".join(map(str, (*stack, resolved_table))))
    if not resolved_table.is_file():
        return []
    parsed = loads(resolved_table.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = []
    for node in _children(parsed, "lib"):
        nickname, library_type, uri = (_text(node, "name", None), _text(node, "type", None),
                                       _text(node, "uri", None))
        if not nickname or not uri:
            continue
        try:
            resolved_uri = _expand_uri(uri, project_root, major)
            resolvable = resolved_uri.exists()
            error = None
        except ValueError as exc:
            resolved_uri, resolvable, error = None, False, str(exc)
        if (library_type or "").casefold() == "table":
            if resolved_uri and resolved_uri.is_file():
                entries.extend(_parse_table(resolved_uri, kind, project_root, major, "nested", (*stack, resolved_table)))
            else:
                entries.append({"nickname": nickname, "kind": kind, "type": "Table", "uri": uri,
                                "resolved_uri": str(resolved_uri) if resolved_uri else None,
                                "found_on_disk": bool(resolved_uri and resolved_uri.exists()),
                                "table_resolvable": False, "table_source": "nested",
                                "table_path": str(resolved_table), "error": error or "nested table not found"})
            continue
        entries.append({"nickname": nickname, "kind": kind, "type": library_type or "KiCad", "uri": uri,
                        "resolved_uri": str(resolved_uri) if resolved_uri else None,
                        "found_on_disk": bool(resolved_uri and resolved_uri.exists()),
                        "table_resolvable": resolvable, "table_source": source,
                        "table_path": str(resolved_table), "error": error})
    return entries


def resolve_effective_library_tables(project_path: str | Path | None = None,
                                     kicad_major: int | str | None = None) -> dict[str, Any]:
    """Resolve KiCad's effective global/project/nested library tables.

    Global entries are loaded first and project entries override nickname collisions, matching
    KiCad's effective-table behavior. Bare on-disk libraries are deliberately not promoted to
    table-resolvable entries.
    """
    config_version = kicad_config_version(kicad_major)
    major = kicad_major_version(config_version)
    project = Path(project_path).expanduser().resolve() if project_path else None
    project_root = project.parent if project and project.suffix else project
    effective: dict[str, dict[str, dict[str, Any]]] = {"symbol": {}, "footprint": {}}
    origins: dict[str, dict[str, str]] = {"symbol": {}, "footprint": {}}
    collisions: list[dict[str, Any]] = []
    table_paths: list[Path] = []
    for kind, filename in (("symbol", "sym-lib-table"), ("footprint", "fp-lib-table")):
        candidates = [(path, "global") for path in _global_table_candidates(kind, config_version)]
        if project_root:
            candidates.append((project_root / filename, "project"))
        for table, source in candidates:
            if not table.is_file():
                continue
            table_paths.append(table.resolve())
            for entry in _parse_table(table, kind, project_root, major, source):
                previous = effective[kind].get(entry["nickname"])
                if previous:
                    collisions.append({"kind": kind, "nickname": entry["nickname"],
                                       "overridden": previous, "effective": entry})
                effective[kind][entry["nickname"]] = entry
                # Nested tables inherit the scope of the root table that reached them.
                origins[kind][entry["nickname"]] = source
    payload = {
        "kicad_major": major, "config_version": config_version,
        "project_root": str(project_root) if project_root else None,
        "tables": {kind: list(items.values()) for kind, items in effective.items()},
        "nickname_collisions": collisions,
        "table_files": [str(path) for path in table_paths],
    }
    payload["table_hash"] = canonical_json_sha256(payload)
    # Added after hashing: the scope is derived from table_files, and keeping it out of the hash
    # keeps every receipt bound to an existing library_table_hash valid.
    payload["entry_scopes"] = origins
    return payload


LIBRARY_TABLE_SCOPES = ("all", "project", "global")
LIBRARY_TABLE_KINDS = ("symbol", "footprint")


def filter_library_tables(resolved: dict[str, Any], *, table_kinds: list[str] | None = None,
                          scope: str = "all", names: list[str] | None = None,
                          name_prefix: str | None = None) -> dict[str, Any]:
    """Select a targeted view of an effective-table resolution.

    ``table_kinds`` keeps symbol and/or footprint tables.  ``scope`` keeps entries reached from
    the project's own sym-lib-table/fp-lib-table (``project``, nested tables included) or from the
    global tables (``global``); a project entry that overrides a global nickname is a project
    entry.  ``names`` (exact nicknames) and ``name_prefix`` select nicknames case-insensitively;
    when both are given an entry matching either is kept.  Returned entries carry their
    ``table_scope``; nickname collisions are filtered by their effective entry.
    """
    if scope not in LIBRARY_TABLE_SCOPES:
        raise ValueError("scope must be all, project or global")
    kinds = list(dict.fromkeys(table_kinds or LIBRARY_TABLE_KINDS))
    unknown = [kind for kind in kinds if kind not in LIBRARY_TABLE_KINDS]
    if unknown:
        raise ValueError(f"table_kinds must be symbol and/or footprint, not {unknown}")
    wanted = {str(name).casefold() for name in names or []}
    prefix = str(name_prefix).casefold() if name_prefix else None
    scopes = resolved.get("entry_scopes") or {}
    tables = resolved.get("tables") or {}

    def entry_scope(kind: str, nickname: str, entry: dict[str, Any]) -> str:
        found = (scopes.get(kind) or {}).get(nickname)
        if found:
            return found
        return "project" if entry.get("table_source") == "project" else "global"

    def selected(kind: str, entry: dict[str, Any]) -> bool:
        nickname = str(entry.get("nickname"))
        if scope != "all" and entry_scope(kind, nickname, entry) != scope:
            return False
        if not (wanted or prefix):
            return True
        folded = nickname.casefold()
        return folded in wanted or bool(prefix and folded.startswith(prefix))

    filtered = {kind: [{**entry, "table_scope": entry_scope(kind, str(entry.get("nickname")), entry)}
                       for entry in tables.get(kind, []) if selected(kind, entry)]
                for kind in kinds}
    collisions = [item for item in resolved.get("nickname_collisions", [])
                  if item.get("kind") in kinds and selected(item["kind"], item.get("effective") or {})]
    return {
        "tables": filtered,
        "nickname_collisions": collisions,
        "counts": {kind: len(items) for kind, items in tables.items()},
        "matched_counts": {kind: len(items) for kind, items in filtered.items()},
        "filters": {"table_kinds": kinds, "scope": scope, "names": list(names) if names else None,
                    "name_prefix": name_prefix or None},
        "filtered": (set(kinds) != set(LIBRARY_TABLE_KINDS) or scope != "all" or bool(wanted)
                     or bool(prefix)),
    }


def fallback_entries(kind: str) -> list[dict[str, Any]]:
    roots = symbol_roots() if kind == "symbol" else footprint_roots()
    result = []
    for root in roots:
        paths = ([*root.glob("*.kicad_sym"), *root.glob("*.kicad_symdir")]
                 if kind == "symbol" else root.glob("*.pretty"))
        for path in paths:
            result.append({"nickname": path.stem, "kind": kind, "type": "KiCad",
                           "uri": str(path), "resolved_uri": str(path.resolve()),
                           "found_on_disk": True, "table_resolvable": False,
                           "table_source": "unconfigured_disk_fallback", "table_path": None,
                           "error": "not present in an effective KiCad library table"})
    return result


def library_entries(kind: str, project_path: str | Path | None, major: int | str) -> tuple[list[dict[str, Any]], str]:
    resolution = resolve_effective_library_tables(project_path, major)
    entries = resolution["tables"][kind]
    if not entries and project_path is None:
        entries = fallback_entries(kind)
    signature_parts = [resolution["table_hash"]]
    for entry in entries:
        path = Path(entry["resolved_uri"]) if entry.get("resolved_uri") else None
        signature_parts.append(json.dumps({"entry": entry, "mtime_ns": path.stat().st_mtime_ns if path and path.exists() else None}, sort_keys=True))
        # A directory mtime detects additions/removals cheaply.  Individual library file
        # mtimes are incorporated into library_index_hash when the index is rebuilt; doing
        # 15k+ stats here made even a cache hit as expensive as a full refresh.
        if kind == "symbol" and path and path.is_dir():
            signature_parts.extend(f"{member.name}:{file_revision(member)}"
                                   for member in sorted(path.glob("*.kicad_sym")))
    return entries, hashlib.sha256("\n".join(signature_parts).encode()).hexdigest()


def exact_library_item(kind: str, lib_id: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve an exact ID against the effective entries, without building a search index."""
    if ":" not in lib_id:
        return None
    nickname, name = lib_id.split(":", 1)
    entry = next((candidate for candidate in entries
                  if candidate["nickname"] == nickname and
                  (candidate.get("table_resolvable") or
                   candidate.get("table_source") == "unconfigured_disk_fallback")), None)
    if not entry or not entry.get("resolved_uri"):
        return None
    root = Path(entry["resolved_uri"])
    path = root if kind == "symbol" else root / f"{name}.kicad_mod"
    if kind == "symbol" and root.is_dir():
        path = unpacked_symbol_resource(root, name)
    if path is None or not path.is_file():
        return None
    return {"lib_id": lib_id, "library": nickname, "name": name, "path": str(path), **entry}


#: The project-local library tables KiCad reads from the directory of the board's project.
PROJECT_LIBRARY_TABLES = ("fp-lib-table", "sym-lib-table")
_URI_PATTERN = re.compile(r'(\(uri\s+")((?:[^"\\]|\\.)*)(")')


def _rebased_uri(uri: str, source_dir: Path) -> str:
    """``uri`` with ``${KIPRJMOD}`` (and a bare relative path) pinned to ``source_dir``."""
    rebased = uri.replace("${KIPRJMOD}", str(source_dir)).replace("$(KIPRJMOD)", str(source_dir))
    if "${" not in rebased and "$(" not in rebased and not Path(rebased).expanduser().is_absolute():
        rebased = str(source_dir / rebased)
    return rebased


def rebased_library_table_text(text: str, directory: Path) -> str:
    """Pin a project table's relative URIs to the given directory."""
    return _URI_PATTERN.sub(lambda match: match[1] + _rebased_uri(match[2], directory)
                           + match[3], text)


def rebase_project_library_tables(source_dir: Path, target_dir: Path, *,
                                  overwrite: bool = False) -> list[dict[str, Any]]:
    """Copy the project's ``fp-lib-table``/``sym-lib-table`` next to a relocated board.

    KiCad resolves project libraries from the tables beside the project file and expands
    ``${KIPRJMOD}`` to *that* directory.  A board copied into another directory (a generation
    workspace candidate, a DRC refill scratch copy) therefore loses every project library: DRC
    reports each footprint's library as missing (``lib_footprint_issues``) and nothing can be
    checked against it.  The copy pins ``${KIPRJMOD}`` -- and any bare relative URI -- to the
    source project directory so the same libraries resolve from the new location.  Other path
    variables are left for KiCad to expand.  An existing target table is kept unless
    ``overwrite``; the receipt says which tables were written, kept or absent.
    """
    source_dir, target_dir = Path(source_dir).resolve(), Path(target_dir).resolve()
    receipts: list[dict[str, Any]] = []
    for name in PROJECT_LIBRARY_TABLES:
        source, target = source_dir / name, target_dir / name
        if not source.is_file():
            receipts.append({"table": name, "status": "absent_in_source"})
            continue
        if source_dir == target_dir:
            receipts.append({"table": name, "status": "same_directory"})
            continue
        if target.is_file() and not overwrite:
            receipts.append({"table": name, "status": "kept_existing", "path": str(target)})
            continue
        text = source.read_text(encoding="utf-8")
        rebased = rebased_library_table_text(text, source_dir)
        target.write_text(rebased, encoding="utf-8")
        receipts.append({"table": name, "status": "written", "path": str(target),
                         "source_path": str(source),
                         "source_sha256": "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest(),
                         "rebased_uri_count": len(_URI_PATTERN.findall(text))})
    return receipts


LIB_TABLE_VERSION = 7


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def table_with_library(existing: str | None, kind: str, nickname: str, uri: str) -> str | None:
    """The table text with ``nickname`` registered, or None when it already points at ``uri``."""
    head = "sym_lib_table" if kind == "symbol" else "fp_lib_table"
    entry = (f'\t(lib (name {_quoted(nickname)})(type "KiCad")(uri {_quoted(uri)})'
             '(options "")(descr ""))')
    if existing is None:
        return f"({head}\n\t(version {LIB_TABLE_VERSION})\n{entry}\n)\n"
    for node in _children(loads(existing), "lib"):
        if _text(node, "name") == nickname:
            if _text(node, "uri") == uri:
                return None
            raise ValueError(f"project {head} already maps {nickname} to "
                             f"{_text(node, 'uri')}, not {uri}")
    end = existing.rstrip().rfind(")")
    return existing[:end].rstrip() + "\n" + entry + "\n)\n"
