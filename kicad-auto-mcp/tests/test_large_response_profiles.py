from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.types import TextContent

from kicad_auto_mcp.runtime import mcp_responses
from kicad_auto_mcp import server
from kicad_auto_mcp.sch.authoring import create_schematic_file
from kicad_auto_mcp.pcb.pcb_artifacts import list_artifacts, read_artifact
from kicad_auto_mcp.pcb.pcb_generation import create_workspace
from kicad_auto_mcp.pcb.response_profiles import pcb_mutation_response
from kicad_auto_mcp.runtime.response_rounding import round_floats
from kicad_auto_mcp.core.snapshot_refs import make_snapshot_ref
from kicad_auto_mcp.tools.pcb_capabilities import pcb_generation_capabilities
from kicad_auto_mcp.tools.pcb_read_tools import read_pcb_generation_graph, read_pcb_generation_graph_slice
from kicad_auto_mcp.tools.pcb_routing_plan_tools import evaluate_pcb_differential_pairs
from kicad_auto_mcp.tools.pcb_workspace_tools import apply_pcb_workspace_patch, checkpoint_pcb_generation_workspace, draw_pcb_workspace_board_outline, layout_pcb_workspace, plan_pcb_initial_layout
from kicad_auto_mcp.tools.verification_tools import roundtrip_schematic


def _artifact_file(root: Path, ref: dict[str, Any]) -> Path:
    """Resolve a slim artifact ref (artifact_id only, no path/sha256) to its file."""
    relative = ref["artifact_id"].removeprefix("artifact:")
    return root / relative


def _board() -> str:
    return """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 \"\"))"""


def _placement_board() -> str:
    return """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 \"\")
      (footprint \"Test:P\" (layer \"F.Cu\") (uuid \"fp-a\") (at 5 5)
        (property \"Reference\" \"P1\") (property \"Value\" \"P\")
        (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default))
                 (fill none) (layer \"F.CrtYd\"))
        (pad \"1\" smd rect (at 0 0) (size 1 1) (layers \"F.Cu\")
             (net 0 \"\") (uuid \"pad-a\")))
      (footprint \"Test:Q\" (layer \"F.Cu\") (uuid \"fp-b\") (at 5 5)
        (property \"Reference\" \"Q1\") (property \"Value\" \"Q\")
        (fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type default))
                 (fill none) (layer \"F.CrtYd\"))
        (pad \"1\" smd rect (at 0 0) (size 1 1) (layers \"F.Cu\")
             (net 0 \"\") (uuid \"pad-b\")))
      (gr_line (start 0 0) (end 20 0) (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\") (uuid \"e1\"))
      (gr_line (start 20 0) (end 20 10) (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\") (uuid \"e2\"))
      (gr_line (start 20 10) (end 0 10) (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\") (uuid \"e3\"))
      (gr_line (start 0 10) (end 0 0) (stroke (width 0.05) (type default)) (layer \"Edge.Cuts\") (uuid \"e4\")))"""


def _zone_board() -> str:
    return """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 \"\") (net 1 \"GND\")
      (footprint \"Test:P\" (layer \"F.Cu\") (uuid \"fp-a\") (at 5 5)
        (property \"Reference\" \"P1\") (property \"Value\" \"P\")
        (pad \"1\" smd rect (at 0 0) (size 1 1) (layers \"F.Cu\")
             (net 0 \"\") (uuid \"pad-a\")))
      (zone (net 1) (net_name \"GND\") (layer \"B.Cu\") (uuid \"pour\")
        (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5) (xy 0 5)))
        (filled_polygon (layer \"B.Cu\") (pts (xy 0 0) (xy 5 0) (xy 5 5) (xy 0 5)))))"""


# Known drift: the routing docs say evaluators default to ``compact``, but these two
# still default to ``full``.  Listed here so the drift stays visible instead of silently
# widening the rule; remove an entry once its default is fixed.
_FULL_DEFAULT_EVALUATORS = {"evaluate_pcb_acid_angles", "evaluate_pcb_route_quality"}


def test_every_response_profile_tool_publishes_the_documented_default() -> None:
    """Two response-profile families exist.  Artifact-sized APIs take ``compact`` and
    ``full`` (plus ``summary`` or a tool-specific profile) and default to ``compact``; the
    read surface takes
    ``summary | scoped | full``, defaults to ``summary`` (or ``scoped`` for a selector read)
    and is not artifact-backed.  Wherever ``artifact_backed`` is exposed it defaults to True,
    so no tool silently inlines a large result."""
    tools = asyncio.run(server.mcp.list_tools())
    profiled = [tool for tool in tools if "response_profile" in tool.inputSchema["properties"]]
    assert profiled
    for tool in profiled:
        properties = tool.inputSchema["properties"]
        profile = properties["response_profile"]
        default = profile["default"]
        if "enum" in profile:
            assert "full" in profile["enum"] and default in profile["enum"], tool.name
        if default in {"summary", "scoped"}:
            assert "artifact_backed" not in properties, tool.name
        else:
            assert {"compact", "full"} <= set(profile.get("enum", ())), tool.name
            expected = "full" if tool.name in _FULL_DEFAULT_EVALUATORS else "compact"
            assert default == expected, tool.name
        if "artifact_backed" in properties:
            assert properties["artifact_backed"]["default"] is True, tool.name

    by_name = {tool.name: tool for tool in tools}
    slice_properties = by_name["read_pcb_generation_graph_slice"].inputSchema["properties"]
    assert slice_properties["projection"]["default"] == "object_ref"
    assert "json_pointer" in by_name["read_pcb_generation_artifact"].inputSchema["required"]


def test_capability_manifest_is_projected_by_default() -> None:
    compact = pcb_generation_capabilities()
    full = pcb_generation_capabilities(response_profile="full")

    assert compact["response_profile"] == "compact"
    assert compact["extensions"]["style_profile"] == "pcb_routing_style_registry"
    assert "style_profile" not in compact
    assert "style_profile" in full
    assert full["response_profile"] == "full"
    assert len(json.dumps(compact)) < len(json.dumps(full))


def test_capability_sections_return_only_the_named_subtrees() -> None:
    compact = pcb_generation_capabilities()
    scoped = pcb_generation_capabilities(sections=["pad_distance_displacement"])

    assert scoped["pad_distance_displacement"] == compact["pad_distance_displacement"]
    assert scoped["schema_version"] == compact["schema_version"]
    assert "routing" not in scoped and "layout" not in scoped and "extensions" not in scoped
    # The next call has to be able to name a different section without re-reading the whole tree.
    assert "routing" in scoped["available_sections"]
    assert len(json.dumps(scoped)) < len(json.dumps(compact)) / 3

    scoped_full = pcb_generation_capabilities(response_profile="full",
                                                     sections=["style_profile"])
    assert set(scoped_full) >= {"style_profile", "sections", "available_sections"}
    assert "routing" not in scoped_full

    try:
        pcb_generation_capabilities(sections=["style_profile"])
    except ValueError as exc:
        assert "unknown capability section" in str(exc)
    else:
        raise AssertionError("a section absent from the compact projection was accepted")


def test_pointed_artifact_reads_do_not_re_echo_the_pointer_index(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "artifact-echo")["workspace"])
    (workspace / "sample.json").write_text(
        json.dumps({f"section_{index}": {"items": [index]} for index in range(25)}),
        encoding="utf-8")
    entry = next(item for item in list_artifacts(workspace)["artifacts"]
                 if item["path"] == "sample.json")

    scoped = read_artifact(workspace, entry["artifact_id"], "/section_0")
    assert scoped["value"] == {"items": [0]}
    assert "available_json_pointers" not in scoped["artifact"]
    assert scoped["artifact"]["sha256"] == entry["sha256"]

    # The index still exists where it answers a question: a root read, and the listing.
    root = read_artifact(workspace, entry["artifact_id"], "/", response_profile="full")
    assert len(root["artifact"]["available_json_pointers"]) > 20

    bare = list_artifacts(workspace, include_json_pointers=False)
    assert all("available_json_pointers" not in item for item in bare["artifacts"])
    assert len(json.dumps(bare)) < len(json.dumps(list_artifacts(workspace)))


def test_artifact_reader_accepts_a_bare_board_directory(tmp_path: Path) -> None:
    """A board dir with persisted response-artifacts but no workspace.json is addressable."""
    artifact_dir = tmp_path / ".kicad-auto" / "response-artifacts"
    artifact_dir.mkdir(parents=True)
    payload = {"schema_version": "pcb_open_connections.v1", "items": [{"net": 1}]}
    target = artifact_dir / "pcb-open-connections-bare.json"
    target.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    listing = list_artifacts(tmp_path)
    assert listing["artifact_count"] == 1
    entry = listing["artifacts"][0]
    assert entry["path"] == ".kicad-auto/response-artifacts/pcb-open-connections-bare.json"

    scoped = read_artifact(tmp_path, entry["artifact_id"], "/items")
    assert scoped["success"] and scoped["value"] == [{"net": 1}]
    assert not (tmp_path / "workspace.json").exists()


@pytest.fixture
def probe_registration():
    """Register probe tools on the shared server without leaking them into the registry.

    The rounding wrapper is installed on the singleton's ``add_tool``, so a probe has to be
    registered there rather than on a fresh instance; restoring the tool table afterwards keeps
    the probe out of the registry contract tests in ``test_toolsets.py``.
    """
    original = dict(server.mcp.tools)
    try:
        yield server.mcp
    finally:
        server.mcp.tools.clear()
        server.mcp.tools.update(original)


def test_registered_tools_round_model_facing_float_precision_out_of_responses(
    probe_registration, tmp_path: Path,
) -> None:
    # Binary floating point cannot represent these sums exactly, and the tail is what shows up in
    # a coordinate as 110.22500000000001.  Four decimals are enough for model-facing geometry.
    noisy = 0.1 + 0.2

    assert round_floats({"x": 123.60000000000001, "y": 0.123456,
                        "nested": [{"z": [noisy]}]}) == {
                            "x": 123.6, "y": 0.1235, "nested": [{"z": [0.3]}],
                        }
    # Structure, non-float scalars and non-finite values survive untouched.
    assert round_floats({"n": 3, "flag": True, "id": "sha256:abc"}) == {"n": 3, "flag": True,
                                                                       "id": "sha256:abc"}
    assert round_floats([float("inf")])[0] == float("inf")
    assert round_floats([-0.00001])[0] == 0.0

    # Registration, not each tool body, is what applies the rounding, so the guarantee has to be
    # checked on the callable FastMCP actually serves rather than on the module-level function.
    @probe_registration.tool()
    def _float_noise_probe(board_path: str) -> dict[str, Any]:
        """Registered only to prove the rounding is applied by tool registration itself."""
        return {"success": True, "position": [0.1 + 0.2, 1.0], "note": board_path}

    served = server.mcp.get_tool("_float_noise_probe").fn
    # The call is profiled under the board's project, so keep it out of the working tree.
    board = str(tmp_path / "probe.kicad_pcb")
    assert _float_noise_probe(board_path=board)["position"][0] == noisy
    assert served(board_path=board)["position"] == [0.3, 1.0]


def test_mcp_transport_rounds_structured_and_text_json_payloads() -> None:
    payload = {"response_profile": "full", "position": [123.60000000000001, 0.123456], "count": 3,
               "response_hash": "sha256:" + "a" * 64}
    content, structured = mcp_responses._compact_converted_tool_result(
        ([TextContent(type="text", text=json.dumps(payload))], payload),
    )

    assert structured == {"response_profile": "full", "position": [123.6, 0.1235], "count": 3,
                          "response_hash": "sha256:" + "a" * 64}
    assert json.loads(content[0].text) == structured


def test_outline_apply_does_not_inline_pcb_graph_by_default(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "compact-outline")
    workspace = Path(created["workspace"])

    compact = draw_pcb_workspace_board_outline(
        str(workspace), [[0, 0], [20, 0], [20, 10], [0, 10]],
        dry_run=False, run_drc=False,
    )

    assert compact["success"] is True
    assert compact["changed"] is True
    assert compact["counts"]["board_edges"] == 4
    assert compact["active_board_isolation_audit"]["unchanged"] is True
    assert "result" not in compact and "manifest" not in compact and "graph" not in compact
    assert "artifacts" not in compact
    assert (workspace / "pcb_graph.json").is_file()
    patch_path = max(workspace.glob("patch-*.json"), key=lambda item: item.stat().st_mtime_ns)
    assert list((workspace / ".kicad-auto" / "response-artifacts").glob("pcb-board-outline-*.json"))
    patch = json.loads(patch_path.read_text())
    assert "graph" not in patch["result"]
    assert patch["result"]["graph_artifact"]["path"] == "pcb_graph.json"

    full = apply_pcb_workspace_patch(
        str(workspace), [{"op": "add_board_outline", "arguments": {
            "outline": [[30, 0], [40, 0], [40, 10], [30, 10]], "width_mm": 0.05,
        }}], dry_run=True, run_drc=False, response_profile="full",
    )
    assert full["response_profile"] == "full"
    assert "result" in full


def test_pcb_graph_defaults_to_artifact_and_supports_bounded_object_slice(tmp_path: Path) -> None:
    board = tmp_path / "slice.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    compact = read_pcb_generation_graph(str(board))
    assert compact["response_profile"] == "compact"
    assert "graph" not in compact
    assert _artifact_file(board.parent, compact["graph_artifact"]).is_file()

    full = read_pcb_generation_graph(str(board), response_profile="full")
    net_id = full["graph"]["objects"]["nets"][0]["object_id"]
    sliced = read_pcb_generation_graph_slice(
        str(board), object_ids=[net_id],
        expected_board_sha256=compact["snapshot"]["sha256"], max_items=1,
    )
    assert sliced["success"] is True
    assert sliced["returned_count"] == 1
    assert sliced["objects"]["nets"][0]["code"] == int(net_id.split(":")[1])

    sliced_by_ref = read_pcb_generation_graph_slice(
        str(board), object_ids=[net_id],
        snapshot_ref=make_snapshot_ref(compact["snapshot"]["sha256"]), max_items=1,
    )
    assert sliced_by_ref["success"] is True

    stale = read_pcb_generation_graph_slice(
        str(board), kinds=["nets"], expected_board_sha256="sha256:" + "0" * 64,
    )
    assert stale["error"] == "stale_snapshot"


def test_graph_slice_defaults_to_object_refs_without_nested_geometry(tmp_path: Path) -> None:
    board = tmp_path / "projected.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")
    compact = read_pcb_generation_graph(str(board))
    sliced = read_pcb_generation_graph_slice(
        str(board), kinds=["footprints"], expected_board_sha256=compact["snapshot"]["sha256"],
    )

    assert sliced["scope"]["projection"] == "object_ref"
    assert sliced["objects"]["footprints"]
    # Compact projections name objects by their human alias, never by a raw object_id/UUID.
    assert all(set(item) <= {"kind", "alias", "reference", "name", "net_name", "code"}
               for item in sliced["objects"]["footprints"])
    assert all("pads" not in item and "placement_envelope" not in item
               for item in sliced["objects"]["footprints"])
    assert all(item["alias"] == item["reference"] for item in sliced["objects"]["footprints"])


def test_graph_slice_footprint_pose_projection_is_strict_and_reference_scoped(tmp_path: Path) -> None:
    board = tmp_path / "pose-slice.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")
    sliced = read_pcb_generation_graph_slice(
        str(board), references=["P1"], kinds=["footprint"],
        projection="footprint_pose_compact", exact_refs_only=True, max_items=10,
    )

    assert sliced["matched_count"] == 1
    assert sliced["returned_count"] == 1
    assert set(sliced["objects"]) == {"footprints"}
    assert set(sliced["objects"]["footprints"][0]) == {
        "reference", "x", "y", "rotation", "locked", "bbox", "envelope_offset_mm",
    }
    assert sliced["objects"]["footprints"][0]["reference"] == "P1"


def test_graph_slice_placement_envelope_projection_is_the_cheap_exact_geometry_route(
        tmp_path: Path) -> None:
    board = tmp_path / "envelope-slice.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")

    compact = read_pcb_generation_graph_slice(
        str(board), kinds=["footprint"], projection="placement_envelope_compact", max_items=10,
    )
    full = read_pcb_generation_graph_slice(
        str(board), kinds=["footprint"], projection="full", include_pads=True,
        include_envelopes=True, include_geometry=True, max_items=10,
        debug_full_projection=True,
    )

    first = compact["objects"]["footprints"][0]
    assert set(first) == {"reference", "layer", "position", "rotation_deg", "locked",
                          "bbox", "envelope_offset_mm", "placement_envelope", "footprint_keepouts"}
    # The point of the projection: exact placed geometry without the land pattern's per-pad
    # polygons, which the full projection emits in both local and placed form.
    assert "pads" not in first and "envelopes" not in first
    assert len(json.dumps(compact)) < len(json.dumps(full)) / 4


def test_graph_slice_rejects_an_unknown_projection(tmp_path: Path) -> None:
    board = tmp_path / "bad-projection.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")

    result = read_pcb_generation_graph_slice(
        str(board), kinds=["footprint"], projection="summary",
    )

    assert result["success"] is False


def test_graph_slice_full_requires_explicit_debug_opt_in(tmp_path: Path) -> None:
    board = tmp_path / "debug-full.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")

    result = read_pcb_generation_graph_slice(
        str(board), kinds=["footprint"], projection="full",
    )

    assert result["success"] is False
    assert "debug_full_projection=true" in result["message"]


def test_graph_slice_pad_pose_projection_answers_which_pads_sit_where(tmp_path: Path) -> None:
    board = tmp_path / "pad-pose.kicad_pcb"
    board.write_text(_placement_board(), encoding="utf-8")

    sliced = read_pcb_generation_graph_slice(
        str(board), kinds=["pads"], projection="pad_pose_compact",
    )
    objects = sliced["objects"]["pads"]
    assert sliced["scope"]["projection"] == "pad_pose_compact"
    assert {item["reference"] for item in objects} == {"P1", "Q1"}
    assert all(set(item) == {"number", "reference", "net_name",
                             "position", "drill", "layers", "alias"} for item in objects)
    first = objects[0]
    assert first["number"] == "1"
    assert first["alias"] == "P1.1"
    assert first["position"] == {"x_mm": 5.0, "y_mm": 5.0}
    assert first["drill"] is None
    assert first["layers"] == ["F.Cu"]
    # The pad alias IS the identifier here; no raw object_id/UUID is shipped to the AI.
    assert "object_id" not in first and "kicad_uuid" not in first
    # object_ref never carried these, which is the gap the projection exists to close.
    assert "position" in first and "net_name" in first


def test_graph_slice_zone_ref_compact_reports_fill_without_geometry(tmp_path: Path) -> None:
    board = tmp_path / "zone-fill.kicad_pcb"
    board.write_text(_zone_board(), encoding="utf-8")

    compact = read_pcb_generation_graph_slice(
        str(board), kinds=["zones"], projection="zone_ref_compact",
    )
    full = read_pcb_generation_graph_slice(
        str(board), kinds=["zones"], projection="full", include_geometry=True, max_items=10,
        debug_full_projection=True,
    )

    assert compact["success"] is True
    assert compact["scope"]["projection"] == "zone_ref_compact"
    zone = compact["objects"]["zones"][0]
    assert set(zone) == {"alias", "net_name", "layer", "layers",
                         "filled", "filled_polygon_count"}
    assert zone["filled"] is True
    assert zone["filled_polygon_count"] >= 1
    assert zone["net_name"] == "GND"
    assert zone["layer"] == "B.Cu"
    assert zone["alias"] == "zone:GND:B.Cu:1"
    assert "filled_polygons" not in zone and "outline" not in zone
    # The point of the projection: fill status without the polygon geometry, which full inlines.
    assert "filled_polygons" in full["objects"]["zones"][0]
    assert len(json.dumps(compact)) < len(json.dumps(full))

    # Falls through to object_ref for non-zone kinds.
    footprints = read_pcb_generation_graph_slice(
        str(board), kinds=["footprints"], projection="zone_ref_compact",
    )
    assert footprints["objects"]["footprints"]
    assert all(set(item) <= {"kind", "alias", "reference", "name", "net_name",
                             "code"} for item in footprints["objects"]["footprints"])


def test_layout_compact_response_is_one_placement_receipt(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_placement_board(), encoding="utf-8")
    created = create_workspace(active, tmp_path / "runs", "compact-placement")
    workspace = Path(created["workspace"])

    planned = plan_pcb_initial_layout(
        str(workspace / "candidate.kicad_pcb"), "existing_saved_edge_cuts", clearance_mm=0.25,
        search={"grid_mm": 0.5, "seed": 1, "force_iterations": 0, "anneal_iterations": 0},
    )
    # Plan replay binds by plan_id alone: the server re-verifies the base board and the
    # on-disk constraints artifact, and the apply takes no planning argument at all.
    compact = layout_pcb_workspace(str(workspace), planned["plan_id"], dry_run=False,
                                   run_drc=False)

    assert compact["success"] is True
    assert set(compact["placement_receipt"]) == {
        "schema_version", "counts", "timing_ms", "gate", "warnings",
    }
    assert "plan" not in compact and "apply" not in compact
    assert "placement_acceptance_report" not in compact
    assert "artifacts" not in compact
    assert compact["plan_id"].startswith("plan-")
    assert compact["candidate_id"]
    assert list((workspace / "plans").glob("*.json"))
    assert list((workspace / ".kicad-auto" / "response-artifacts").glob("pcb-layout-*.json"))
    assert len(json.dumps(compact)) < 8_000


def test_checkpoint_compact_response_does_not_inline_graph(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "compact-checkpoint")["workspace"])

    compact = checkpoint_pcb_generation_workspace(
        str(workspace), checkpoint_id="checkpoint-1", dry_run=True,
    )

    assert compact["response_profile"] == "compact"
    assert set(compact["checkpoint_receipt"]) == {
        "schema_version", "snapshot_id", "parent_snapshot_id", "review_vector_status",
    }
    assert "snapshot" not in compact["checkpoint_receipt"]
    assert "graph" not in compact["checkpoint_receipt"]
    assert compact["artifacts"]["graph"]["workspace_relative_path"].endswith("/pcb_graph.json")


def test_artifact_reader_requires_scoped_pointer_for_compact_reads(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "artifact-read")["workspace"])
    sample = workspace / "sample.json"
    sample.write_text(json.dumps({"items": list(range(10)), "debug": {"raw": "x" * 1000}}), encoding="utf-8")

    listed = list_artifacts(workspace)
    entry = next(item for item in listed["artifacts"] if item["path"] == "sample.json")
    scoped = read_artifact(workspace, entry["artifact_id"], "/items", max_items=3)
    assert scoped["value"] == [0, 1, 2]
    assert scoped["truncated"] is True
    try:
        read_artifact(workspace, entry["artifact_id"], "/", response_profile="compact")
    except ValueError as exc:
        assert "non-root JSON Pointer" in str(exc)
    else:
        raise AssertionError("compact root artifact read was accepted")

    # field_names carries no leaf content, so the root read that discovers an artifact's
    # shape is exactly the call it exists for and the budget has nothing to refuse.
    shape = read_artifact(workspace, entry["artifact_id"], "/", response_profile="compact",
                          projection="field_names")
    assert shape["success"] is True
    assert {field["name"] for field in shape["field_names"]["fields"]} == {"items", "debug"}

    # Over an array of objects, field_names reports per-field sizes without leaf content.
    (tmp_path / "blocks").mkdir()
    blocks_workspace, blocks_id = _blocks_workspace(tmp_path / "blocks")
    blocks = read_artifact(blocks_workspace, blocks_id, "/component_blocks",
                           projection="field_names")
    assert "value" not in blocks
    assert blocks["field_names"]["length"] == 3
    sizes = {field["name"]: field["json_bytes"] for field in blocks["field_names"]["fields"]}
    assert set(sizes) == {"reference", "dimensions", "pads"}
    assert sizes["pads"] > sizes["dimensions"] > sizes["reference"]


def _blocks_workspace(tmp_path: Path) -> tuple[Path, str]:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "artifact-fields")["workspace"])
    blocks = [{"reference": f"U{index}", "dimensions": {"width_mm": 10.0, "height_mm": 4.0},
               "pads": [{"name": str(pad), "polygon": [[0.0, 0.0]] * 8} for pad in range(40)]}
              for index in range(3)]
    (workspace / "blocks.json").write_text(
        json.dumps({"component_blocks": blocks}), encoding="utf-8")
    entry = next(item for item in list_artifacts(workspace)["artifacts"]
                 if item["path"] == "blocks.json")
    return workspace, entry["artifact_id"]


def test_artifact_reader_projects_named_fields_out_of_oversized_items(tmp_path: Path) -> None:
    workspace, artifact_id = _blocks_workspace(tmp_path)

    kept = read_artifact(workspace, artifact_id, "/component_blocks", fields=["reference",
                                                                             "dimensions"])
    assert [item["reference"] for item in kept["value"]] == ["U0", "U1", "U2"]
    assert all("pads" not in item for item in kept["value"])
    assert kept["available_fields"] == ["dimensions", "pads", "reference"]

    # A single oversized item is the case max_items cannot bound, so dropping works on the object
    # a pointer lands on, not only on array elements.
    dropped = read_artifact(workspace, artifact_id, "/component_blocks/0", drop_fields=["pads"])
    assert set(dropped["value"]) == {"reference", "dimensions"}


def test_artifact_reader_rejects_unknown_and_conflicting_field_selectors(tmp_path: Path) -> None:
    workspace, artifact_id = _blocks_workspace(tmp_path)

    for kwargs, expected in (
            ({"fields": ["footprint"]}, "unknown field"),
            ({"fields": ["reference"], "drop_fields": ["pads"]}, "not both"),
            ({"fields": ["reference"], "projection": "field_names"}, "field_names"),
            ({"fields": "reference"}, "list of non-empty"),
            ({"projection": "shape"}, "projection must be"),
    ):
        try:
            read_artifact(workspace, artifact_id, "/component_blocks", **kwargs)
        except ValueError as exc:
            assert expected in str(exc), (kwargs, str(exc))
        else:
            raise AssertionError(f"artifact read accepted {kwargs}")


def test_compact_mutation_envelope_is_bounded_when_graph_is_large(tmp_path: Path) -> None:
    graph = {"schema_version": "pcb_graph.v1", "board": {"counts": {"tracks": 20000}},
             "objects": {"tracks": [{"object_id": f"segment:{index}", "payload": "x" * 32}
                                     for index in range(20000)]}}
    payload = {"success": True, "result": {
        "success": True, "changed": True, "dry_run": False,
        "before_hash": "sha256:" + "a" * 64, "after_hash": "sha256:" + "b" * 64,
        "active_board_hash_before": "sha256:" + "c" * 64, "active_board_hash_after": "sha256:" + "c" * 64,
        "checks": {"counts": {"tracks": 20000}}, "graph": graph,
    }}
    compact = pcb_mutation_response(payload, tmp_path, "compact", True)
    assert len(json.dumps(payload)) > 1_000_000
    assert len(json.dumps(compact)) < 2_000
    assert "artifacts" not in compact
    assert list((tmp_path / ".kicad-auto" / "response-artifacts").glob("pcb-mutation-*.json"))


@pytest.mark.kicad
def test_roundtrip_defaults_to_compact_artifact_backed_response(
    tmp_path: Path, monkeypatch,
) -> None:
    schematic = tmp_path / "roundtrip.kicad_sch"
    create_schematic_file(schematic, "Compact roundtrip")
    graph = {"success": True, "schematic_path": str(schematic), "file_sha256": "sha",
             "counts": {"symbols": 1}, "large_graph": ["x"] * 1000}
    netlist = {"success": True, "topology_fingerprint": "topology",
               "topology": {"components": [{"reference": "U1"}], "nets": []}}
    erc = {"success": True, "mapped": {"count": 0, "violations": []},
           "large_report": ["x"] * 1000}
    static = {"success": True, "findings": [], "counts": {}}
    presentation = {"success": True, "findings": [],
                    "presentation_hard_constraints_ok": True, "score": 100}
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.read_graph", lambda path: graph)
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.cli_netlist", lambda path: netlist)
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.cli_erc", lambda path: {"success": True})
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.map_erc_objects", lambda path, result: erc["mapped"])
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.static_schematic_checks", lambda path: static)
    monkeypatch.setattr("kicad_auto_mcp.tools.verification_tools.lint_schematic_presentation", lambda path, graph=None: presentation)

    compact = roundtrip_schematic(str(schematic))
    assert compact["response_profile"] == "compact"
    assert compact["validation"]["verdict"] == "verified"
    assert "stages" not in compact
    assert Path(compact["artifact_path"]).is_file()
    stored = json.loads(Path(compact["artifact_path"]).read_text())
    assert stored["stages"]["parse_and_reread"]["large_graph"]

    full = roundtrip_schematic(str(schematic), response_profile="full")
    assert full["stages"]["parse_and_reread"]["large_graph"]


def test_patch_gate_classifies_drc_violations_by_type(tmp_path: Path) -> None:
    payload = {"success": True, "dry_run": False, "result": {
        "before_hash": "sha256:a", "after_hash": "sha256:b",
        "checks": {"drc": {
            "clean": False,
            "report": {
                "violations": [{"type": "silk_over_copper"}, {"type": "silk_over_copper"},
                               {"type": "drill_out_of_range"}, {}],
                "unconnected_items": [{"type": "unconnected_items"}],
            },
        }},
        "drc_delta": {
            "before_count": 4, "after_count": 4, "newly_introduced_count": 0,
            "newly_introduced_types": [], "worsened_types": [], "resolved_types": [],
        },
    }}

    gate = pcb_mutation_response(payload, tmp_path, "compact", False)["gate"]

    assert gate["drc_clean"] is False
    assert gate["drc_violation_count"] == 4
    assert gate["drc_violation_types"] == {"drill_out_of_range": 1, "silk_over_copper": 2,
                                           "unknown": 1}
    assert gate["unconnected_item_count"] == 1
    # "4 violations, 0 new" reads as a broken board unless the delta is on the same line.
    assert gate["drc_delta"]["newly_introduced_count"] == 0
    assert gate["drc_delta"]["before_count"] == gate["drc_delta"]["after_count"] == 4


def test_per_net_rollup_is_projected_in_the_compact_gate(tmp_path: Path) -> None:
    payload = {"success": True, "dry_run": False, "connected": True,
               "connectivity": {"per_net": [
                   {"root_pad_id": "pad:a", "pad_count": 3, "checked_connections": 2,
                    "connected": True},
                   {"root_pad_id": "pad:b", "pad_count": 2, "checked_connections": 1,
                    "connected": True},
               ]}, "result": {
        "before_hash": "sha256:a", "after_hash": "sha256:b", "checks": {},
    }}

    gate = pcb_mutation_response(payload, tmp_path, "compact", False)["gate"]

    assert gate["connected"] is True
    assert gate["per_net_connections"] == [
        {"pad_count": 3, "checked_connections": 2, "connected": True},
        {"pad_count": 2, "checked_connections": 1, "connected": True},
    ]


def test_special_apply_compact_receipt_keeps_route_and_pair_quality(tmp_path: Path) -> None:
    payload = {
        "success": True, "dry_run": False,
        "connectivity": {"connected": True, "per_net": [
            {"pad_count": 2, "checked_connections": 1, "connected": True},
            {"pad_count": 2, "checked_connections": 1, "connected": True},
        ]},
        "route_metrics": {"lengths_mm": [12.0, 12.1], "skew_mm": 0.1,
                          "via_counts": [2, 3]},
        "differential_quality": {"status": "review", "pair_count": 1,
                                  "blocking_finding_count": 0,
                                  "length_skew": 0.1, "coupled_length": 10.0,
                                  "uncoupled_length": 2.1},
        "result": {"before_hash": "sha256:a", "after_hash": "sha256:b", "checks": {}},
        "drc_delta": {"before_count": 1, "after_count": 1,
                      "newly_introduced_count": 0,
                      "newly_introduced_identity_count": 0,
                      "baseline_identity_drift_count": 1},
    }

    compact = pcb_mutation_response(payload, tmp_path, "compact", False)

    assert compact["route_metrics"]["via_counts"] == [2, 3]
    assert compact["differential_quality"]["pair_count"] == 1


def test_differential_evaluator_defaults_to_compact_artifact_receipt(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = tmp_path / "pair-eval.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    monkeypatch.setattr(
        "kicad_auto_mcp.tools.pcb_routing_plan_tools.evaluate_differential_pairs",
        lambda *args, **kwargs: {
            "success": True, "schema_version": "pcb_differential_pair_review.v1",
            "source": {"sha256": "sha256:board"},
            "metrics": {"pair_count": 1, "blocking_finding_count": 0},
            "pairs": [{
                "pair_id": "USB", "status": "review",
                "identification": {"tier": "declared"},
                "geometry": {
                    "routed": {"positive_length_mm": 12.0, "negative_length_mm": 12.1},
                    "length_mismatch_mm": 0.1,
                    "symmetry": {"positive_via_count": 2, "negative_via_count": 3},
                    "coupled_length_mm": 10.0, "uncoupled_length_mm": 2.1,
                },
                "findings": [{"code": "gap_deviation"}] * 5,
            }],
        },
    )

    result = evaluate_pcb_differential_pairs(str(board))

    assert result["response_profile"] == "compact"
    assert result["pair_count"] == 1
    assert result["pairs"][0]["via_counts"] == {"positive": 2, "negative": 3}
    assert len(result["pairs"][0]["top_findings"]) == 3
    assert set(result["artifact_ref"]) <= {"artifact_id", "schema_version"}


def test_differential_evaluator_preflights_declared_pair_payload(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = tmp_path / "pair-preflight.kicad_pcb"
    board.write_text(_board(), encoding="utf-8")
    called = False

    def should_not_run(*args: object, **kwargs: object) -> dict:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr("kicad_auto_mcp.tools.pcb_routing_plan_tools.evaluate_differential_pairs", should_not_run)
    result = evaluate_pcb_differential_pairs(
        str(board), declared_pairs=[{"nets": ["USB_P"]}],
    )

    assert result["success"] is False
    assert "exactly two" in result["message"]
    assert called is False


def test_route_plan_compact_projects_the_multi_pad_shape(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response

    plan = {
        "success": False, "status": "partially_routed", "failure_kind": "geometry",
        "failure_reason": "one connection is blocked by prior copper",
        "net": 7, "pad_ids": ["pad:a", "pad:b", "pad:c"], "topology_kind": "euclidean_mst",
        "routed_connections": [{"start_pad_id": "pad:a", "end_pad_id": "pad:b"}],
        "unrouted_connections": [
            {"start_pad_id": "pad:a", "end_pad_id": "pad:c", "net": 7,
             "failure_kind": "geometry"},
        ],
        "operations": [{"op": "add_track", "arguments": {}}],
        "metrics": {"length_mm": 3.0, "routed_edge_count": 1},
        "context": {"board_hash": "abc"},
    }
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (layers (0 \"F.Cu\" signal)))", encoding="utf-8")

    compact = pcb_route_plan_response(plan, board, "compact", True,
                                      kind="pcb-multi-pad-route-plan")

    assert compact["success"] is False
    assert compact["failure_kind"] == "geometry"
    assert compact["failure_reason"] == "one connection is blocked by prior copper"
    assert compact["net"] == 7
    assert compact["routed_connections_count"] == 1
    assert "routed_connections" not in compact
    assert compact["pad_count"] == 3
    assert "pad_ids" not in compact
    assert "start_pad_id" not in compact["unrouted_connections"][0]
    assert "end_pad_id" not in compact["unrouted_connections"][0]
    assert compact["unrouted_connections"][0]["failure_kind"] == "geometry"
    assert _artifact_file(board.parent, compact["plan_artifact"]).is_file()


def test_route_plan_compact_keeps_routing_scope_audit(tmp_path: Path) -> None:
    from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response

    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (layers (0 \"F.Cu\" signal)))",
                     encoding="utf-8")
    plan = {
        "success": True,
        "status": "routed",
        "operations": [],
        "routing_scope": {
            "schema_version": "pcb_routing_scope.v1",
            "board_net_count": 4,
            "selected_net_count": 1,
            "deferred_net_count": 3,
            "selected_class_counts": {"plane": 0, "differential_pair": 0, "signal": 1},
            "deferred_class_counts": {"plane": 1, "differential_pair": 1, "signal": 1},
            "completion_note": "ordinary route success covers selected nets only",
            "deferred_nets": [{"net_name": "GND", "classification": "plane",
                               "reason": "requires_plane_or_power_implementation"}],
        },
    }

    compact = pcb_route_plan_response(plan, board, "compact", True, kind="pcb-route-plan")

    assert compact["routing_scope"]["deferred_net_count"] == 3
    assert compact["routing_scope"]["deferred_nets"][0]["net_name"] == "GND"


def test_route_plan_compact_leaves_the_operations_in_the_artifact(tmp_path: Path) -> None:
    """The apply replays the stored plan, so inlining its operations is weight nothing reads."""
    from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response

    plan = {
        "success": True, "status": "routed", "net": 7,
        "operations": [{"op": "add_track", "arguments": {"index": index}} for index in range(97)],
        "context": {"board_hash": "abc"},
    }
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (layers (0 \"F.Cu\" signal)))", encoding="utf-8")

    compact = pcb_route_plan_response(plan, board, "compact", True, kind="pcb-route-plan")
    summary = pcb_route_plan_response(plan, board, "summary", True, kind="pcb-route-plan")
    unbacked = pcb_route_plan_response(plan, board, "compact", False, kind="pcb-route-plan")
    full = pcb_route_plan_response(plan, board, "full", True, kind="pcb-route-plan")

    assert "operations" not in compact
    assert compact["operations_omitted"] is True
    assert compact["counts"]["operations"] == 97
    # The artifact the compact receipt points at is still the complete plan.
    stored = json.loads(_artifact_file(board.parent, compact["plan_artifact"]).read_text(
        encoding="utf-8"))
    assert stored["operations"] == plan["operations"]
    # summary is the inline escape hatch; an unbacked plan has nowhere else to keep them.
    assert summary["operations"] == plan["operations"]
    assert unbacked["operations"] == plan["operations"]
    assert full["operations"] == plan["operations"]

    # A plan that produced nothing is not a plan whose operations moved to disk.
    empty = pcb_route_plan_response(
        {"success": False, "status": "blocked", "operations": [], "context": {"board_hash": "a"}},
        board, "compact", True, kind="pcb-route-plan",
    )
    assert "operations_omitted" not in empty
    assert empty["counts"]["operations"] == 0


def test_route_plan_compact_keeps_corridor_guidance_from_a_congested_global_plan(
    tmp_path: Path,
) -> None:
    from kicad_auto_mcp.pcb.response_profiles import pcb_route_plan_response

    plan = {
        "success": False, "status": "congested", "failure_kind": "none",
        "classification": "none", "iterations": 3, "guidance_usable": True,
        "nets": [
            {"net": 1, "net_name": "SIG", "connections": [{"corridors": [{"points": [0] * 20}]}]},
            {"net": 2, "net_name": "CLK", "connections": []},
        ],
        "detailed_route_order": [{"net": 1, "net_name": "SIG"}, {"net": 2, "net_name": "CLK"}],
        "congestion_hotspots": [{"at": [1.0, 2.0], "overflow": 3}],
        "overflow_resource_feedback": {"edge:F.Cu:0:0:5:0": 4},
        "context": {"board_hash": "abc"},
    }
    board = tmp_path / "g.kicad_pcb"
    board.write_text("(kicad_pcb (version 20240108) (layers (0 \"F.Cu\" signal)))", encoding="utf-8")

    compact = pcb_route_plan_response(plan, board, "compact", True,
                                      kind="pcb-global-route-plan")

    # success:false / congested is normal and still consumable; the compact profile keeps the
    # route order and the feedback counts, and parks the per-net corridor geometry.
    assert compact["guidance_usable"] is True
    assert compact["status"] == "congested"
    assert compact["detailed_route_order"] == plan["detailed_route_order"]
    assert compact["nets_count"] == 2
    assert compact["congestion_hotspots_count"] == 1
    assert compact["overflow_resource_feedback_count"] == 1
    assert "nets" not in compact
    assert _artifact_file(board.parent, compact["plan_artifact"]).is_file()


def test_artifact_reader_suggests_pointers_on_a_missing_pointer(tmp_path: Path) -> None:
    active = tmp_path / "active.kicad_pcb"
    active.write_text(_board(), encoding="utf-8")
    workspace = Path(create_workspace(active, tmp_path / "runs", "artifact-hint")["workspace"])
    (workspace / "sample.json").write_text(
        json.dumps({"gate": {"drc_clean": True}, "layout_feedback": {"failure_kind": "geometry"}}),
        encoding="utf-8")
    entry = next(item for item in list_artifacts(workspace)["artifacts"]
                 if item["path"] == "sample.json")

    hint = read_artifact(workspace, entry["artifact_id"], "/apply/drc_baseline")

    assert hint["success"] is False
    assert hint["error"] == "json_pointer_does_not_exist"
    assert "/gate" in hint["suggested_json_pointers"]
    assert "/layout_feedback" in hint["suggested_json_pointers"]
    assert hint["artifact"]["artifact_id"] == entry["artifact_id"]


def test_capability_operations_cover_the_workspace_patch_union() -> None:
    from kicad_auto_mcp.pcb.pcb_contracts import PcbWorkspacePatchOperation, patch_operation_names

    compact = pcb_generation_capabilities()
    expected = set(patch_operation_names(PcbWorkspacePatchOperation))
    if compact["zones"]["fill"]["supported"] is False:
        expected.discard("fill_zones")
    assert set(compact["operations"]) == expected


def test_capability_cache_is_invalidated_by_a_code_fingerprint_change(
        monkeypatch, tmp_path: Path) -> None:
    from kicad_auto_mcp.tools import pcb_capabilities
    from kicad_auto_mcp.pcb import pcb_workspace_helpers as helpers

    monkeypatch.setenv(helpers._TEMPLATE_MANIFEST_CACHE_ENV, str(tmp_path))

    real = helpers.capability_code_fingerprint()
    assert real.startswith("sha256:")
    helpers._TEMPLATE_MANIFEST_MEMO.clear()
    pcb_generation_capabilities()
    cache_file = helpers._template_manifest_cache_root() / helpers._TEMPLATE_MANIFEST_FILE
    stamp = json.loads(cache_file.read_text(encoding="utf-8"))["stamp"]
    assert stamp["code_fingerprint"] == real

    # A stale manifest written by the same version but older sources must not be served.
    stale = {**stamp, "code_fingerprint": "sha256:stale"}
    helpers._TEMPLATE_MANIFEST_MEMO.clear()
    helpers._write_template_manifest_cache(stale, {"operations": ["add_track"]})
    assert helpers.template_manifest_lookup(stamp) is None
    assert "remove_net_copper" in pcb_generation_capabilities()["operations"]

    # And a changed fingerprint in this process misses the memo and the file.
    monkeypatch.setattr(pcb_capabilities, "capability_code_fingerprint", lambda: "sha256:edited")
    assert helpers.template_manifest_lookup({**stamp, "code_fingerprint": "sha256:edited"}) is None
    pcb_generation_capabilities()
    rewritten = json.loads(cache_file.read_text(encoding="utf-8"))["stamp"]
    assert rewritten["code_fingerprint"] == "sha256:edited"
