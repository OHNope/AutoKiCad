"""The graph, embedded symbol definitions and pin coordinates of one hierarchy snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .pins import pin_locations_from_root
from .schematic import merge_sheet_graphs, sheet_graphs
from .sheet_instances import SheetInstance, read_hierarchy


@dataclass
class SheetDrawing:
    instance: SheetInstance
    graph: dict
    pins: list[dict]


@dataclass
class SchematicDrawing:
    sheets: list[SheetDrawing]
    graph: dict
    pins: list[dict]

    @classmethod
    def read(cls, path: Path) -> SchematicDrawing:
        hierarchy = read_hierarchy(path)
        graphs = sheet_graphs(hierarchy)
        sheets = [SheetDrawing(sheet, graph, pin_locations_from_root(sheet.root, sheet.file, sheet_path=sheet.path))
                  for sheet, graph in zip(hierarchy.sheets, graphs)]
        return cls(sheets, merge_sheet_graphs(hierarchy, graphs), [pin for sheet in sheets for pin in sheet.pins])
