"""Small contract/transaction tests for importing and exporting fabrication settings."""

import json

from kicad_auto_mcp.tools import pcb_fabrication_tools
from kicad_auto_mcp.core.hash_utils import file_sha256


BOARD_TEXT = '''(kicad_pcb
  (version 20260101)
  (generator "pcbnew")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (4 "In1.Cu" power)
    (6 "In2.Cu" power)
    (2 "B.Cu" signal)
    (5 "F.SilkS" user)
    (3 "B.Mask" user)
  )
  (setup
    (stackup
      (layer "F.SilkS" (type "Top Silk Screen"))
      (layer "F.Paste" (type "Top Solder Paste"))
      (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "prepreg") (thickness 0.2) (material "FR4") (loss_tangent 0.02))
      (layer "In1.Cu" (type "copper") (thickness 0.0175))
      (layer "dielectric 2" (type "core") (thickness 1.1) (material "FR4"))
      (layer "In2.Cu" (type "copper") (thickness 0.0175))
      (layer "dielectric 3" (type "prepreg") (thickness 0.2) (material "FR4"))
      (layer "B.Cu" (type "copper") (thickness 0.035))
      (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
      (layer "B.Paste" (type "Bottom Solder Paste"))
      (layer "B.SilkS" (type "Bottom Silk Screen"))
      (copper_finish "HASL")
      (dielectric_constraints no)
    )
  )
  (footprint "test:preserved" (layer "F.Cu") (at 10 10))
)
'''


def _profile() -> dict:
    layers = [
        {"name": "F.SilkS", "kind": "silkscreen", "thickness_mm": None, "material": "white ink"},
        {"name": "F.Mask", "kind": "soldermask", "thickness_mm": 0.01, "material": "green LPI"},
        {"name": "F.Cu", "kind": "copper", "thickness_mm": 0.035, "material": "copper"},
        {"name": "dielectric 1", "kind": "prepreg", "thickness_mm": 0.2, "material": "FR4", "epsilon_r": 4.4},
        {"name": "In1.Cu", "kind": "copper", "thickness_mm": 0.0175, "material": "copper"},
        {"name": "dielectric 2", "kind": "core", "thickness_mm": 1.1, "material": "FR4", "epsilon_r": 4.5},
        {"name": "In2.Cu", "kind": "copper", "thickness_mm": 0.0175, "material": "copper"},
        {"name": "dielectric 3", "kind": "prepreg", "thickness_mm": 0.2, "material": "FR4", "epsilon_r": 4.4},
        {"name": "B.Cu", "kind": "copper", "thickness_mm": 0.035, "material": "copper"},
        {"name": "B.Mask", "kind": "soldermask", "thickness_mm": 0.01, "material": "green LPI"},
        {"name": "B.SilkS", "kind": "silkscreen", "thickness_mm": None, "material": "white ink"},
    ]
    floor = {
        "min_track_width_mm": 0.09,
        "min_clearance_mm": 0.09,
        "min_copper_edge_clearance_mm": 0.5,
        "min_via_diameter_mm": 0.25,
        "min_via_annular_width_mm": 0.15,
        "min_hole_clearance_mm": 0.25,
        "min_hole_to_hole_mm": 0.25,
        "min_through_hole_diameter_mm": 0.3,
        "min_text_height_mm": 1.0,
        "min_text_thickness_mm": 0.15,
    }
    return {
        "format": "pcb-fabrication-profile",
        "format_version": 1,
        "schema_id": "urn:kicad-auto:pcb-fabrication-profile:v1",
        "order_form": {
            "layer_count": 4,
            "finished_thickness_mm": 1.6,
            "surface_finish": "ENIG",
            "impedance_control": {"enabled": True},
        },
        "stackup": {"code": "TEST-4L", "nominal_thickness_mm": 1.6, "layers": layers},
        "kicad_project_settings": {"drc_manufacturing_floor": floor},
    }


def _project(path) -> None:
    project = {
        "meta": {"filename": "board.kicad_pro", "version": 1, "unknown": "keep-me"},
        "board": {"design_settings": {"rules": {
            "min_track_width": 0.2,
            "min_clearance": 0.2,
            "other_drc_setting": "preserve",
        }}},
        "net_settings": {"classes": [{"name": "Default", "track_width": 0.2,
                                        "clearance": 0.2, "via_diameter": 0.6,
                                        "via_drill": 0.3, "diff_pair_width": 0.2,
                                        "diff_pair_gap": 0.25}]},
    }
    path.write_text(json.dumps(project, indent=2), encoding="utf-8")


def _files(tmp_path):
    board = tmp_path / "board.kicad_pcb"
    project = tmp_path / "board.kicad_pro"
    board.write_text(BOARD_TEXT, encoding="utf-8")
    _project(project)
    return board, project


def test_export_and_import_roundtrip_preserve_unrelated_state(tmp_path):
    board, project = _files(tmp_path)
    before = (board.read_bytes(), project.read_bytes())
    result = pcb_fabrication_tools.export_pcb_fabrication_profile(str(board))
    assert result["success"] is True
    assert result["schema_version"] == "pcb_fabrication_profile_export.v1"
    assert result["board_sha256"] == file_sha256(board)
    assert result["project_sha256"] == file_sha256(project)
    patch = result["profile_patch"]
    assert patch["stackup"]["nominal_thickness_mm"] == 1.6
    assert patch["order_form"]["surface_finish"] == "HASL"
    assert patch["order_form"]["impedance_control"]["enabled"] is False
    assert patch["kicad_project_settings"]["drc_manufacturing_floor"]["min_track_width_mm"] == 0.2
    assert patch["kicad_project_settings"]["existing_default_netclass"]["mipi_dimensions_verified"] is False
    preview = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), _profile())
    assert preview["success"] is True and preview["status"] == "previewed" and preview["effects"]["written"]
    assert (board.read_bytes(), project.read_bytes()) == before
    result = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), _profile(), result["board_sha256"], result["project_sha256"], dry_run=False,
    )
    assert result["success"] is True
    assert result["status"] == "committed"
    updated_board = board.read_text(encoding="utf-8")
    assert '(copper_finish "ENIG")' in updated_board
    assert "(dielectric_constraints yes)" in updated_board
    assert "(loss_tangent 0.02)" in updated_board
    assert '(footprint "test:preserved"' in updated_board
    assert '(layer "F.Paste"' in updated_board and '(layer "B.Paste"' in updated_board
    updated_project = json.loads(project.read_text(encoding="utf-8"))
    rules = updated_project["board"]["design_settings"]["rules"]
    assert rules["min_track_width"] == 0.09
    assert rules["min_copper_edge_clearance"] == 0.5
    assert rules["other_drc_setting"] == "preserve"
    assert updated_project["net_settings"]["classes"][0]["track_width"] == 0.2
    assert updated_project["meta"]["unknown"] == "keep-me"
    reread = pcb_fabrication_tools.export_pcb_fabrication_profile(str(board))
    reread_patch = reread["profile_patch"]
    assert reread_patch["order_form"]["surface_finish"] == "ENIG"
    assert reread_patch["kicad_project_settings"]["drc_manufacturing_floor"]["min_track_width_mm"] == 0.09


def test_import_requires_fresh_hashes_and_rejects_layer_count_mismatch(tmp_path):
    board, project = _files(tmp_path)
    no_hash = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), _profile(), dry_run=False,
    )
    assert no_hash["success"] is False
    stale = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), _profile(), "sha256:" + "0" * 64, file_sha256(project), dry_run=False,
    )
    assert stale["error_code"] == "stale_snapshot"
    profile = _profile()
    profile["order_form"]["layer_count"] = 2
    mismatch = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert mismatch["success"] is False


NO_STACKUP_BOARD = '''(kicad_pcb
  (version 20260206)
  (generator "pcbnew")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal "TOP")
    (4 "In1.Cu" signal "GND")
    (6 "In2.Cu" signal "POWER")
    (2 "B.Cu" signal "BOTTOM")
    (13 "F.Paste" user)
    (15 "B.Paste" user)
    (5 "F.SilkS" user)
    (7 "B.SilkS" user)
    (1 "F.Mask" user)
    (3 "B.Mask" user)
  )
  (setup
    (pad_to_mask_clearance 0)
  )
  (footprint "test:preserved" (layer "F.Cu") (at 10 10))
)
'''


def _layer(profile, name):
    return next(layer for layer in profile["stackup"]["layers"] if layer["name"] == name)


def test_import_seeds_a_missing_stackup_on_a_matching_four_layer_board(tmp_path):
    board, _ = _files(tmp_path)
    board.write_text(NO_STACKUP_BOARD, encoding="utf-8")
    migrate = pcb_fabrication_tools.migrate_pcb_to_default_four_layer(str(board))
    assert (migrate["detail"]["reason"], migrate["detail"]["stackup_declared"]) == ("already_four_layer", False)
    profile = _profile()
    _layer(profile, "In1.Cu")["plane_role"] = "ground_plane"

    preview = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert preview["status"] == "previewed" and preview["effects"]["written"]
    assert preview["detail"]["stackup_seeded"] is True
    assert board.read_text(encoding="utf-8") == NO_STACKUP_BOARD
    written = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), profile, preview["effects"]["written"]["board"]["before"],
        preview["effects"]["written"]["project_rules"]["before"], dry_run=False,
    )
    assert written["status"] == "committed" and written["effects"] == preview["effects"]
    text = board.read_text(encoding="utf-8")
    assert '(4 "In1.Cu" power "GND")' in text and '(6 "In2.Cu" signal "POWER")' in text
    assert '(footprint "test:preserved"' in text and "(pad_to_mask_clearance 0)" in text
    layers, finish, impedance, thickness = pcb_fabrication_tools._read_stackup(board)
    assert [row["name"] for row in layers] == [
        "F.SilkS", "F.Paste", "F.Mask", "F.Cu", "dielectric 1", "In1.Cu", "dielectric 2",
        "In2.Cu", "dielectric 3", "B.Cu", "B.Mask", "B.Paste", "B.SilkS"]
    assert (finish, impedance, thickness) == ("ENIG", True, 1.6)

    again = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert again["status"] == "no_change" and again["detail"]["stackup_seeded"] is False
    assert pcb_fabrication_tools.migrate_pcb_to_default_four_layer(str(board))["detail"]["stackup_declared"] is True


def test_seeding_fails_closed_on_disabled_process_layers_and_copper_order(tmp_path):
    board, _ = _files(tmp_path)
    no_back_silk = NO_STACKUP_BOARD.replace('    (7 "B.SilkS" user)\n', "")
    board.write_text(no_back_silk, encoding="utf-8")
    refused = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), _profile())
    assert refused["success"] is False and "B.SilkS" in refused["message"]

    board.write_text(NO_STACKUP_BOARD, encoding="utf-8")
    profile = _profile()
    layers = profile["stackup"]["layers"]
    layers[4], layers[6] = layers[6], layers[4]
    reordered = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert reordered["success"] is False and "stack order" in reordered["message"]
    assert board.read_text(encoding="utf-8") == NO_STACKUP_BOARD


def test_published_input_schema_names_the_version_one_profile_shape():
    from kicad_auto_mcp.tools.workflow_tools import get_tool_input_schema

    lookup = get_tool_input_schema("apply_pcb_fabrication_profile")
    assert lookup["success"] is True
    schema = lookup["input_schema"]
    defs = schema["$defs"]
    profile = defs[schema["properties"]["profile"]["$ref"].split("/")[-1]]
    assert {"format", "format_version", "schema_id", "order_form", "stackup",
            "kicad_project_settings"} <= set(profile["required"])
    assert profile["properties"]["format"]["const"] == "pcb-fabrication-profile"
    assert profile["properties"]["format_version"]["const"] == 1
    assert profile["properties"]["schema_id"]["const"] == pcb_fabrication_tools.PROFILE_SCHEMA_ID
    order = defs["FabricationOrderForm"]
    assert {"layer_count", "finished_thickness_mm", "surface_finish",
            "impedance_control"} <= set(order["required"])
    assert len(defs["FabricationDrcFloor"]["required"]) == 10


def test_profile_without_the_version_header_names_the_missing_fields(tmp_path):
    board, _ = _files(tmp_path)
    profile = _profile()
    for key in ("format", "format_version", "schema_id"):
        profile.pop(key)
    result = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert result["success"] is False
    text = json.dumps(result)
    assert "format" in text and "schema_id" in text


def test_exported_profile_patch_applies_once_the_materials_are_real(tmp_path):
    board, project = _files(tmp_path)
    exported = pcb_fabrication_tools.export_pcb_fabrication_profile(str(board))
    patch = exported["profile_patch"]
    # The fixture project states only two floors; supply all ten.
    patch["kicad_project_settings"]["drc_manufacturing_floor"] = \
        _profile()["kicad_project_settings"]["drc_manufacturing_floor"]
    assert (patch["format"], patch["format_version"]) == ("pcb-fabrication-profile", 1)
    assert patch["order_form"]["layer_count"] == 4
    assert patch["order_form"]["finished_thickness_mm"] == 1.6
    refused = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), patch)
    assert refused["success"] is False
    assert "placeholder" in json.dumps(refused)
    for layer in patch["stackup"]["layers"]:
        if layer["material"] == pcb_fabrication_tools.MATERIAL_PLACEHOLDER:
            layer["material"] = ""
    # Manufacturer/order keys KiCad cannot store ride along untouched.
    patch["manufacturer"] = "TEST"
    patch["order_form"]["quantity"] = 5
    preview = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), patch)
    assert preview["success"] is True and preview["status"] == "previewed"
    applied = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), patch, exported["board_sha256"], exported["project_sha256"], dry_run=False)
    assert applied["success"] is True
    assert "Not stored in KiCad" not in board.read_text(encoding="utf-8")


def test_via_tiers_set_the_default_via_and_reach_the_placement_gate(tmp_path):
    from kicad_auto_mcp.pcb.pcb_placement_corridors import project_access_rules

    board, project = _files(tmp_path)
    profile = _profile()
    profile["kicad_project_settings"]["via_tiers"] = {
        "standard": {"diameter_mm": 0.6, "drill_mm": 0.3},
        "fine": {"diameter_mm": 0.45, "drill_mm": 0.3}}  # ring 0.075 < floor 0.15: allowed
    result = pcb_fabrication_tools.apply_pcb_fabrication_profile(
        str(board), profile, file_sha256(board), file_sha256(project), dry_run=False)
    assert result["success"] is True, result
    document = json.loads(project.read_text(encoding="utf-8"))
    default = document["net_settings"]["classes"][0]
    assert (default["via_diameter"], default["via_drill"]) == (0.6, 0.3)
    assert {"diameter": 0.45, "drill": 0.3} in document["board"]["design_settings"]["via_dimensions"]
    assert project_access_rules(board).fine_via == (0.45, 0.3)

    profile["kicad_project_settings"]["via_tiers"]["standard"] = {"diameter_mm": 0.5,
                                                                  "drill_mm": 0.3}
    refused = pcb_fabrication_tools.apply_pcb_fabrication_profile(str(board), profile)
    assert refused["success"] is False and "below the profile's" in str(refused)
