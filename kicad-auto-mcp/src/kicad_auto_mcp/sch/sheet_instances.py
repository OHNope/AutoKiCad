"""Walk placed sheet instances and resolve their symbol annotations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.errors import KicadAutoError
from ..core.hash_utils import sha256_ref
from ..core.schematic_files import hierarchy_digest, parse_schematic, sheet_file, sheet_property
from ..core.sexpr_lite import Symbol, child, children, text


def child_path(parent: str, segment: str) -> str:
    return parent.rstrip("/") + "/" + segment


@dataclass(frozen=True)
class SheetInstance:
    file: Path
    path: str          # Sheet symbol UUIDs relative to the root, "/" for the root.
    name_path: str     # Path as printed in a KiCad ERC report.
    instance_path: str  # Native annotation path, including the root schematic UUID.
    page: str | None
    root: list

    def metadata(self, digest: str) -> dict[str, Any]:
        return {"sheet_path": self.path, "name_path": self.name_path,
                "instance_path": self.instance_path, "page": self.page,
                "schematic_path": str(self.file), "file_sha256": digest}


@dataclass
class SchematicHierarchy:
    sheets: list[SheetInstance]
    hashes: dict[Path, str]

    @property
    def snapshot(self) -> str:
        return hierarchy_digest(self.sheets[0].file, self.hashes)


def _instance_data(item: list, project: str, path: str) -> list | None:
    matches = []
    for group in children(child(item, "instances") or [], "project"):
        for entry in children(group, "path"):
            if str(entry[1]).rstrip("/") != path.rstrip("/"):
                continue
            if str(group[1]) == project:
                return entry
            matches.append(entry)
    # A copied or renamed project can retain its original project name. The native UUID
    # path still identifies it unless several projects supply different annotations.
    if matches and any(entry[2:] != matches[0][2:] for entry in matches[1:]):
        raise ValueError(f"ambiguous KiCad instance annotation at {path} for {project}")
    return matches[0] if matches else None


def _annotated_symbol(symbol: list, entry: list) -> list:
    overrides = {str(item[0]): item[1] for item in entry[2:] if isinstance(item, list) and len(item) >= 2}
    result = symbol.copy()
    for index, field in enumerate(symbol[1:], 1):
        if not isinstance(field, list) or not field:
            continue
        tag = str(field[0])
        if tag == "property" and str(field[1]) in {"Reference", "Value", "Footprint"}:
            key = str(field[1]).lower()
            if key in overrides:
                result[index] = [*field[:2], overrides[key], *field[3:]]
        elif tag == "unit" and "unit" in overrides:
            result[index] = [field[0], overrides["unit"]]
    if "unit" in overrides and child(symbol, "unit") is None:
        result.append([Symbol("unit"), overrides["unit"]])
    return result


def read_hierarchy(path: Path) -> SchematicHierarchy:
    root_file = path.resolve()
    documents: dict[Path, list] = {}
    hashes: dict[Path, str] = {}
    sheets: list[SheetInstance] = []

    def document(file: Path) -> list:
        if file not in documents:
            data = file.read_bytes()
            documents[file] = parse_schematic(data)
            hashes[file] = sha256_ref(data)
        return documents[file]

    root = document(root_file)
    root_uuid = text(root, "uuid")
    legacy = {str(node[1]): node for node in children(child(root, "symbol_instances") or [], "path")}
    legacy_pages = {str(node[1]): text(node, "page", None)
                    for node in children(child(root, "sheet_instances") or [], "path")}

    def visit(file: Path, scope: str, names: str, page: str | None, ancestors: tuple[Path, ...]) -> None:
        if file in ancestors:
            raise KicadAutoError("recursive_sheet", "recursive schematic sheet reference",
                                 sheet_path=scope, files=[str(p) for p in (*ancestors, file)])
        if not file.is_file():
            raise KicadAutoError("sheet_file_missing", "referenced schematic sheet does not exist",
                                 sheet_path=scope, schematic_path=str(file), parent=str(ancestors[-1]))
        tree = document(file)
        native = "/" + root_uuid + (scope if scope != "/" else "")
        view = tree.copy()
        for index, item in enumerate(tree[1:], 1):
            if not isinstance(item, list) or not item or str(item[0]) != "symbol":
                continue
            entry = _instance_data(item, root_file.stem, native)
            if entry is None:
                entry = legacy.get(child_path(scope, text(item, "uuid")))
            # SCH_SYMBOL::GetRef uses the printed field when this instance has no annotation.
            if entry is not None:
                view[index] = _annotated_symbol(item, entry)
        sheets.append(SheetInstance(file, scope, names, native, page, view))
        for sheet in children(tree, "sheet"):
            stamp = text(sheet, "uuid")
            if not root_uuid or not stamp:
                raise ValueError(f"schematic hierarchy requires root and sheet UUIDs: {file}")
            target = sheet_file(file.parent, sheet_property(sheet, "sheetfile"), root_file.parent)
            nested = child_path(scope, stamp)
            instance = _instance_data(sheet, root_file.stem, native)
            visit(target, nested, child_path(names, sheet_property(sheet, "sheetname")),
                  text(instance, "page", legacy_pages.get(nested)), (*ancestors, file))

    visit(root_file, "/", "/", legacy_pages.get("/"), ())
    return SchematicHierarchy(sheets, hashes)
