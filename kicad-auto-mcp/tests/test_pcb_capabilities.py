"""The capability manifest: projected by default, sectioned, cached by code fingerprint."""
from __future__ import annotations

import json
from pathlib import Path

import kicad_auto_mcp.tool_registry  # noqa: F401 -- registers every tool the manifest describes
from kicad_auto_mcp.tools.pcb_capabilities import pcb_generation_capabilities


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
