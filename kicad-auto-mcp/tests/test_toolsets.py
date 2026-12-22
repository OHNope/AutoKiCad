"""Contract tests for startup profiles and phase-driven tool visibility."""

import asyncio
import json

import pytest

from kicad_auto_mcp.runtime.projection import error_envelope
from kicad_auto_mcp.runtime import toolsets
from kicad_auto_mcp.app.sch_workflow import ALLOWED_API_IDS, PHASES
from kicad_auto_mcp.server import mcp
from kicad_auto_mcp.runtime.tool_visibility import ToolVisibility


@pytest.fixture
def registered() -> frozenset[str]:
    return frozenset(mcp.tools)


@pytest.fixture
def controller():
    """Activate a controller and always restore the full tool list afterwards."""
    instructions = mcp.instructions
    instance = ToolVisibility(mcp)
    try:
        yield instance
    finally:
        instance.deactivate()
        mcp.set_instructions(instructions)


# --- classification ---------------------------------------------------------

def test_every_registered_tool_is_classified(registered):
    """A new tool must be assigned a group rather than silently defaulting."""
    assert toolsets.unclassified(registered) == frozenset()


def test_no_classified_tool_is_missing_from_the_registry(registered):
    """Renaming or deleting a tool must not leave a stale group entry behind."""
    assert toolsets.ALL_TOOLS - registered == frozenset()


def test_groups_partition_without_overlap():
    assert toolsets.duplicated() == {}


def test_profile_names_normalize():
    assert toolsets.normalize_profile("SCH_Review") == "sch-review"
    assert toolsets.normalize_profile(None) == toolsets.DEFAULT_PROFILE
    with pytest.raises(toolsets.ProfileError):
        toolsets.normalize_profile("schematic")


def test_sch_review_can_apply_its_documented_bounded_fixes():
    """The review skill's stable route may apply these once the user authorizes them."""
    review = toolsets.profile_tools("sch-review")
    # Everything it needs to re-verify a fix it just applied.
    assert {"roundtrip_schematic", "run_erc", "run_schematic_static_checks",
            "run_schematic_presentation_lint"} <= review


# --- capability expansion ---------------------------------------------------

def test_every_published_capability_expands_to_registered_tools(registered):
    """``allowed_api_ids`` mixes tool names with capability IDs; both must resolve."""
    for phase in PHASES:
        expanded = toolsets.expand_capabilities(ALLOWED_API_IDS[phase])
        assert expanded <= registered, (phase, sorted(expanded - registered))


def test_presentation_grants_the_tools_stage_6_exits_on():
    """Stage 6 exits on lint plus coverage, and neither has an alternative route.

    ``compile_semantic_presentation_transaction`` emits group operations only, and its
    ``plan_id`` binds the exact operation list, so field auto-placement cannot ride
    along inside the compiled transaction either.
    """
    granted = toolsets.phase_tools("presentation", ALLOWED_API_IDS["presentation"])
    assert {"run_schematic_presentation_lint", "autoplace_schematic_fields",
            "validate_semantic_presentation_coverage"} <= granted


def test_topology_write_withholds_library_resolution():
    """Documented invariant: topology_write may read but may not re-resolve the library."""
    granted = toolsets.phase_tools("topology_write", ALLOWED_API_IDS["topology_write"])
    assert not (granted & (toolsets.LIBRARY - toolsets.COMPONENT_PREFERENCES))
    assert toolsets.LIBRARY <= toolsets.phase_tools(
        "library_contract", ALLOWED_API_IDS["library_contract"],
    )


def test_requirements_phase_grants_the_component_preference_tools():
    """Prompt preferences are recorded in requirements, before any library resolution."""
    granted = toolsets.phase_tools("requirements", ALLOWED_API_IDS["requirements"])
    assert toolsets.COMPONENT_PREFERENCES <= granted
    assert not granted & (toolsets.LIBRARY - toolsets.COMPONENT_PREFERENCES)


def test_phase_visibility_never_hides_ungoverned_tools(registered):
    """An active schematic workflow must not blank out the PCB surface."""
    for phase in PHASES:
        visible = toolsets.visible_tools(registered, phase, ALLOWED_API_IDS[phase])
        assert toolsets.PCB_READ | toolsets.PCB_WRITE <= visible, phase
        assert toolsets.CORE <= visible, phase


def test_phase_visibility_is_a_real_reduction(registered):
    for phase in PHASES:
        visible = toolsets.visible_tools(registered, phase, ALLOWED_API_IDS[phase])
        assert len(visible) < len(registered), phase


def test_no_active_workflow_leaves_the_profile_untouched(registered):
    assert toolsets.visible_tools(registered, None, None) == registered


# --- controller -------------------------------------------------------------

def test_inactive_controller_does_not_touch_the_registry(controller, registered):
    """Direct in-process callers keep the full, ungated surface."""
    assert controller.active is False
    assert controller.rejection("stitch_pcb_workspace_vias") is None
    assert frozenset(mcp.listed_tool_names()) == registered


def test_activation_prunes_the_tool_list_to_the_profile(controller):
    visible = controller.activate("sch")
    assert visible == toolsets.profile_tools("sch")
    assert frozenset(mcp.listed_tool_names()) == visible
    assert "stitch_pcb_workspace_vias" not in mcp.listed_tool_names()


def test_every_instruction_stem_names_a_registered_tool(registered):
    """A renamed or deleted tool must not leave the instructions pointing at nothing."""
    from fnmatch import fnmatchcase
    for _, patterns in toolsets.TOOL_FAMILIES:
        for pattern in patterns:
            assert any(fnmatchcase(name, pattern) for name in registered), pattern


def test_activation_publishes_profile_instructions(controller):
    controller.activate("sch-review")
    instructions = mcp.instructions
    assert instructions == toolsets.server_instructions("sch-review")
    assert "'sch-review'" in instructions and "get_tool_input_schema" in instructions
    assert "plan_pcb_*" not in instructions


def test_out_of_profile_call_is_rejected_with_a_recovery_action(controller):
    controller.activate("sch")
    detail = error_envelope(controller.rejection("stitch_pcb_workspace_vias"))
    assert detail["error_code"] == "tool_not_in_profile"
    assert detail["reason"]["profile"] == "sch"
    assert "recovery_action" in detail


def test_hidden_tool_schemas_stay_readable(controller):
    """Preparing the next phase requires reading a schema the current phase hides."""
    controller.activate("sch")
    controller.sync_workflow({"phase": "requirements", "status": "active"})
    assert "add_schematic_symbol" not in mcp.listed_tool_names()
    assert controller.get_any_tool("add_schematic_symbol") is not None
    assert controller.get_any_tool("stitch_pcb_workspace_vias") is not None


def test_phase_sync_hides_and_restores_governed_tools(controller):
    controller.activate("sch")

    controller.sync_workflow({"phase": "requirements", "status": "active"})
    assert "add_schematic_symbol" not in controller.visible()

    controller.sync_workflow({"phase": "topology_write", "status": "active"})
    assert "add_schematic_symbol" in controller.visible()

    detail = error_envelope(controller.rejection("run_erc"))
    assert detail["error_code"] == "tool_not_allowed_in_phase"
    assert detail["reason"]["phase"] == "topology_write"


def test_completed_workflow_exposes_field_edits_and_refuses_authoring(controller):
    controller.activate("sch")
    controller.sync_workflow({"phase": "immutable_publish", "status": "active"})
    assert "add_schematic_symbol" not in controller.visible()

    controller.sync_workflow({"phase": "immutable_publish", "status": "complete"})
    assert "edit_schematic_symbol_properties" in controller.visible()
    assert controller.rejection("add_schematic_symbol").code == "tool_not_allowed_in_phase"


def test_unknown_workflow_state_does_not_gate(controller):
    controller.activate("all")
    controller.sync_workflow({"phase": "not_a_phase", "status": "active"})
    assert controller.phase is None
    assert controller.rejection("add_schematic_symbol") is None


def test_unknown_tool_is_left_to_fastmcp(controller):
    controller.activate("sch")
    assert controller.rejection("no_such_tool") is None


def _gating_state(tmp_path, phase="immutable_publish", status="active"):
    """Write a workflow state file the controller will gate on, and return the schematic."""
    from kicad_auto_mcp.app.sch_workflow import SCHEMA_VERSION, workflow_state_path

    tmp_path.mkdir(parents=True, exist_ok=True)
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("schematic", encoding="utf-8")
    state = {"schema_version": SCHEMA_VERSION, "phase": phase, "status": status,
             "schematic_path": str(schematic.resolve())}
    path = workflow_state_path(schematic)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return schematic, path, state


def test_out_of_process_publish_releases_the_gate_for_review(controller, tmp_path):
    """``bundle.py`` completes the workflow from another process; the gate must notice.

    Stage 7 publishes through that script and then immediately invokes ``$sch-review``.
    A phase cached in this process would refuse every required review check for the
    rest of the session.
    """
    schematic, state_path, state = _gating_state(tmp_path)
    controller.activate("sch")
    controller.load_workflow(schematic)
    assert controller.rejection("run_erc").code == "tool_not_allowed_in_phase"

    # What bundle.py publish does: rewrite the state file in place, out of process.
    state_path.write_text(json.dumps({**state, "status": "complete"}), encoding="utf-8")

    assert controller.rejection("run_erc") is None
    assert controller.rejection("reroute_schematic_net") is not None
    assert "validate_existing_semantic_handoff" in controller.visible()


def test_gate_survives_a_deleted_or_unreadable_state_file(controller, tmp_path):
    """Visibility fails open; the phase-token check in authorize() is the real gate."""
    schematic, state_path, _ = _gating_state(tmp_path)
    controller.activate("sch")
    controller.load_workflow(schematic)
    assert controller.rejection("run_erc") is not None

    state_path.unlink()
    assert controller.rejection("run_erc") is None
    assert controller.phase is None


def test_external_phase_advance_rejects_a_now_forbidden_tool(controller, tmp_path):
    """A tool the cached phase allowed is refused, and unlisted, once disk says otherwise."""
    schematic, state_path, state = _gating_state(tmp_path, phase="topology_write")
    controller.activate("sch")
    controller.load_workflow(schematic)
    assert controller.rejection("add_schematic_symbol") is None

    # Another process (the CLI) advances the workflow on disk.
    state_path.write_text(json.dumps({**state, "phase": "immutable_publish"}), encoding="utf-8")

    assert controller.rejection("add_schematic_symbol").reason["phase"] == "immutable_publish"
    assert "add_schematic_symbol" not in mcp.listed_tool_names()


def test_reading_another_workflow_does_not_move_the_gate(tmp_path):
    from kicad_auto_mcp.app import sch_workflow as generation_workflow
    from kicad_auto_mcp.runtime.mcp_responses import TOOL_VISIBILITY as visibility

    tracked, _, _ = _gating_state(tmp_path / "a", phase="topology_write")
    other, _, _ = _gating_state(tmp_path / "b", phase="requirements")
    instructions = mcp.instructions
    try:
        visibility.activate("sch")
        visibility.load_workflow(tracked)
        generation_workflow.inspect_workflow(other)
        with pytest.raises(generation_workflow.WorkflowGateError):
            generation_workflow.inspect_workflow(tmp_path / "c.kicad_sch")
        assert visibility.phase == "topology_write"
        assert visibility.rejection("add_schematic_symbol") is None
    finally:
        visibility.deactivate()
        mcp.set_instructions(instructions)


# --- notification -----------------------------------------------------------

class _Session:
    def __init__(self):
        self.sent = 0

    async def send_tool_list_changed(self):
        self.sent += 1


def test_notification_fires_once_per_visibility_change(controller):
    session = _Session()
    controller.activate("sch")
    assert asyncio.run(controller.notify(session)) is True
    assert session.sent == 1

    # Nothing changed, so nothing is announced.
    assert asyncio.run(controller.notify(session)) is False
    assert session.sent == 1

    controller.sync_workflow({"phase": "topology_write", "status": "active"})
    assert asyncio.run(controller.notify(session)) is True
    assert session.sent == 2


def test_notification_failure_does_not_propagate(controller):
    class _Broken:
        async def send_tool_list_changed(self):
            raise RuntimeError("client does not implement the notification")

    controller.activate("sch")
    assert asyncio.run(controller.notify(_Broken())) is False
    # The change stays pending so a later, working session still learns about it.
    assert controller.pending_notification() is True


def test_inactive_controller_never_notifies(controller):
    session = _Session()
    assert asyncio.run(controller.notify(session)) is False
    assert session.sent == 0


# --- call gate --------------------------------------------------------------

def test_call_tool_gate_rejects_an_out_of_phase_call():
    """The gate is authoritative even for a client that ignores list_changed."""
    from kicad_auto_mcp.runtime.mcp_responses import TOOL_VISIBILITY as visibility

    instructions = mcp.instructions
    try:
        visibility.activate("sch")
        visibility.sync_workflow({"phase": "requirements", "status": "active"})
        result = asyncio.run(mcp.dispatch("add_schematic_symbol", {}))
        assert result.isError is True
        detail = result.structuredContent
        assert detail["error_code"] == "tool_not_allowed_in_phase"
        assert detail["reason"]["tool"] == "add_schematic_symbol"
        assert detail["recovery_action"]["operation"] == "get_generation_phase_contract"
    finally:
        visibility.deactivate()
        mcp.set_instructions(instructions)


def test_workflow_state_writes_drive_visibility(tmp_path):
    """Phase changes reach the controller without enumerating transition tools."""
    from kicad_auto_mcp.app import sch_workflow as generation_workflow

    seen = []

    def observe(state, adopt):
        seen.append((state, adopt))

    generation_workflow.register_state_observer(observe)
    try:
        generation_workflow._write_state(
            tmp_path / "state.json", {"phase": "power_flags", "status": "active"}, adopt=True,
        )
    finally:
        generation_workflow._STATE_OBSERVERS.remove(observe)
    assert seen == [({"phase": "power_flags", "status": "active"}, True)]


def test_state_observer_exceptions_never_break_a_write(tmp_path):
    from kicad_auto_mcp.app import sch_workflow as generation_workflow

    def explode(_state, _adopt):
        raise RuntimeError("observer is broken")

    generation_workflow.register_state_observer(explode)
    try:
        state_path = tmp_path / "state.json"
        generation_workflow._write_state(state_path, {"phase": "requirements",
                                                      "status": "active"})
        assert json.loads(state_path.read_text())["phase"] == "requirements"
    finally:
        generation_workflow._STATE_OBSERVERS.remove(explode)
