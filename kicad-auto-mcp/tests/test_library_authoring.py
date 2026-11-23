import asyncio
import json
import subprocess
from pathlib import Path

from kicad_auto_mcp.core.hash_utils import file_sha256
from kicad_auto_mcp.core.kicad_install import find_kicad_cli
from kicad_auto_mcp.sch.generation_artifact_schemas import load_public_schema, schema_errors
from kicad_auto_mcp.sch.library import symbol_definition, symbol_info
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.tools.library_authoring import (create_project_symbol_from_pin_table,
                                              derive_library_symbol)

LIBRARY = """(kicad_symbol_lib
	(version 20251024)
	(generator "kicad_symbol_editor")
	(symbol "LDO"
		(in_bom yes)
		(property "Reference" "U"
			(at 0 1.27 0)
			(effects
				(font
					(size 1.27 1.27)
				)
			)
		)
		(property "Value" "LDO"
			(at 10.16 1.27 0)
			(effects
				(font
					(size 1.27 1.27)
				)
			)
		)
		(property "Datasheet" ""
			(at 0 0 0)
			(hide yes)
			(effects
				(font
					(size 1.27 1.27)
				)
			)
		)
		(symbol "LDO_1_0"
			(pin power_out line
				(at 0 0 0)
				(length 2.54)
				(name "OUT")
				(number "5")
			)
		)
		(embedded_fonts no)
	)
)
"""


def _project(tmp_path: Path) -> Path:
    (tmp_path / "parts.kicad_sym").write_text(LIBRARY, encoding="utf-8")
    (tmp_path / "sym-lib-table").write_text(
        '(sym_lib_table (version 7) (lib (name "Parts") (type "KiCad") '
        '(uri "${KIPRJMOD}/parts.kicad_sym") (options "") (descr "")))', encoding="utf-8")
    return tmp_path / "parts.kicad_sym"


def test_derived_symbol_resolves_and_embeds_with_base_pins(tmp_path: Path) -> None:
    library = _project(tmp_path)
    args = {"library_path": str(library), "base_symbol": "LDO", "symbol_name": "LDO-1V5",
            "properties": {"Part Number": "P1"}}

    async def exchange():
        preview = await mcp.call_tool_as_client("derive_library_symbol", args)
        assert not preview.isError
        assert library.read_text(encoding="utf-8") == LIBRARY
        token = preview.structuredContent["library_sha256"]
        written = await mcp.call_tool_as_client("derive_library_symbol", {
            **args, "expected_sha256": token, "dry_run": False,
        })
        assert not written.isError, written
        assert written.structuredContent["inheritance_chain"] == ["LDO", "LDO-1V5"]
        assert written.structuredContent["properties"]["Part Number"] == "P1"
        refused = await mcp.call_tool_as_client("derive_library_symbol", {
            **args, "symbol_name": "LDO-1V2", "expected_sha256": token, "dry_run": False,
        })
        assert refused.isError and refused.structuredContent["error_code"] == "stale_snapshot"
        assert refused.structuredContent["reason"]["library_sha256"] == file_sha256(library)

    asyncio.run(exchange())

    info = symbol_info("Parts:LDO-1V5", tmp_path)
    assert info["extends"] == "LDO"
    assert [pin["number"] for pin in info["pins"]] == ["5"]
    definition = symbol_definition("Parts:LDO-1V5", tmp_path)
    assert str(definition[1]) == "Parts:LDO-1V5"


def test_derive_refuses_duplicates_and_missing_base(tmp_path: Path) -> None:
    library = _project(tmp_path)
    assert derive_library_symbol(str(library), "LDO", "LDO", dry_run=False)["success"] is False
    assert derive_library_symbol(str(library), "Missing", "X", dry_run=False)["success"] is False
    assert library.read_text(encoding="utf-8") == LIBRARY


def _pin_table_project(tmp_path: Path, pads: tuple[str, ...]) -> tuple[Path, dict]:
    project = tmp_path / "board"
    (project / "libraries" / "Stamp.pretty").mkdir(parents=True)
    (project / "board.kicad_pro").write_text("{}", encoding="utf-8")
    pad_text = "".join(f'\t(pad "{number}" smd rect (at {index} 0) (size 0.8 0.8) (layers "F.Cu"))\n'
                       for index, number in enumerate(pads))
    (project / "libraries" / "Stamp.pretty" / "StampP4.kicad_mod").write_text(
        f'(footprint "StampP4"\n\t(version 20241229)\n\t(layer "F.Cu")\n{pad_text})\n',
        encoding="utf-8")
    source = project / ".kicad-auto" / "sources" / "private" / "stamp-pins.md"
    source.parent.mkdir(parents=True)
    source.write_text("| 1 | 3V3 |\n| 2 | GND |\n| 3 | G0 |\n", encoding="utf-8")
    return project, {"source_id": "source.private.test", "sha256": file_sha256(source),
                     "local_path": source.relative_to(project).as_posix(),
                     "locator": "vendor schematic p.2"}


PIN_TABLE = [
    {"number": "1", "name": "3V3", "electrical_type": "power_in", "side": "top"},
    {"number": "2", "name": "GND", "electrical_type": "power_in", "side": "bottom"},
    {"number": "3", "name": "G0", "electrical_type": "bidirectional"},
]


def test_pin_table_symbol_is_written_registered_and_contract_checked(tmp_path: Path) -> None:
    project, source = _pin_table_project(tmp_path, ("1", "2", "3", "MP"))
    arguments = dict(
        project_dir=str(project), library_nickname="StampLib", symbol_name="StampP4",
        pins=PIN_TABLE, footprint_lib_id="Stamp:StampP4", vendor_source=source,
        user_lock_id="lock.stamp_symbol", properties={"MPN": "Stamp-P4"},
        footprint_library={"nickname": "Stamp", "path": "libraries/Stamp.pretty"},
        footprint_metadata={"vendor_drawing": "Stamp-P4 outline rev B"},
    )
    # The mechanical pad is not in the vendor pin table: refused, nothing written.
    refused = create_project_symbol_from_pin_table(**arguments, dry_run=False)
    assert refused["error_code"] == "validation_rejected" and refused["reason"]["issues"]
    assert not (project / "sym-lib-table").exists()
    assert not (project / "libraries" / "StampLib.kicad_sym").exists()

    written = create_project_symbol_from_pin_table(
        **arguments, allowed_unconnected_pad_numbers=["MP"], dry_run=False)
    assert written["success"] and written["table_resolved"]["contract_valid"]
    assert written["tables_to_write"] == ["fp-lib-table", "sym-lib-table"]
    assert '${KIPRJMOD}/libraries/StampLib.kicad_sym' in (project / "sym-lib-table").read_text()
    assert '${KIPRJMOD}/libraries/Stamp.pretty' in (project / "fp-lib-table").read_text()
    info = symbol_info("StampLib:StampP4", project)
    assert {pin["number"] for pin in info["pins"]} == {"1", "2", "3"}
    assert info["properties"]["Footprint"] == "Stamp:StampP4"
    manifest = json.loads((project / "libraries" / "manifest.json").read_text())
    assert not schema_errors(manifest, load_public_schema("project_library_manifest.v1"))
    [symbol] = manifest["symbols"]
    assert (symbol["user_lock_id"], symbol["source"]["sha256"], symbol["mpn"]) == (
        "lock.stamp_symbol", source["sha256"], "Stamp-P4")
    [footprint] = manifest["footprints"]
    assert footprint["lib_id"] == "Stamp:StampP4" and footprint["vendor_drawing"] == "Stamp-P4 outline rev B"

    # The symbol must load in KiCad itself, not only in our reader.
    if cli := find_kicad_cli():
        subprocess.run([cli, "sym", "export", "svg", "--output", str(tmp_path / "svg"),
                        str(project / "libraries" / "StampLib.kicad_sym")],
                       check=True, capture_output=True)
        assert list((tmp_path / "svg").glob("*.svg"))

    again = create_project_symbol_from_pin_table(
        **arguments, allowed_unconnected_pad_numbers=["MP"], dry_run=True)
    assert again["success"] is False and "already exists" in again["message"]


def test_pin_table_symbol_accepts_a_source_materialized_from_the_global_library(
        tmp_path: Path) -> None:
    # 2026-10-20: materialized sources are symlinks to global blobs and were refused as
    # "not a file in the project".
    project, source = _pin_table_project(tmp_path, ("1", "2", "3"))
    local = project / source["local_path"]
    blob = tmp_path / "global-blob.md"
    blob.write_bytes(local.read_bytes())
    local.unlink()
    local.symlink_to(blob)
    result = create_project_symbol_from_pin_table(
        project_dir=str(project), library_nickname="StampLib", symbol_name="StampP4",
        pins=PIN_TABLE, footprint_lib_id="Stamp:StampP4", vendor_source=source,
        user_lock_id="lock.stamp",
        footprint_library={"nickname": "Stamp", "path": "libraries/Stamp.pretty"})
    assert "vendor_source_not_persisted" not in result.get("message", ""), result


def test_pin_table_symbol_needs_a_persisted_matching_source(tmp_path: Path) -> None:
    project, source = _pin_table_project(tmp_path, ("1", "2", "3"))
    result = create_project_symbol_from_pin_table(
        project_dir=str(project), library_nickname="StampLib", symbol_name="StampP4",
        pins=PIN_TABLE, footprint_lib_id="Stamp:StampP4",
        vendor_source={**source, "sha256": "sha256:" + "0" * 64}, user_lock_id="lock.stamp",
        footprint_library={"nickname": "Stamp", "path": "libraries/Stamp.pretty"})
    assert result["success"] is False and "vendor_source_hash_mismatch" in result["message"]
