"""Runtime control of which registered tools a client can see and call.

The controller decides which registered tools ``tools/list`` publishes (``mcp.listed_tools``);
the registry itself never changes.  Two inputs decide the visible subset:

* the startup ``profile`` (see :mod:`toolsets`), fixed for the process lifetime;
* the phase of the one schematic generation workflow this process tracks.

One process gates one workflow.  It starts tracking a workflow when this process
begins, resumes, completes or reopens a phase of it (announced by the workflow's
state writer), or when the ``kicad-auto-mcp call`` CLI seeds it from the call's
schematic.  Reading or inspecting any workflow never changes which one is tracked.
Other processes advance the tracked workflow too (the CLI, ``bundle.py``'s terminal
publish), so the phase is re-read from its state file on every gated call and every
``tools/list``: the list and the gate always agree with disk.

Visibility is a context-window optimization, not the security boundary.  A client
that ignores ``notifications/tools/list_changed`` keeps calling a hidden tool
happily, so :meth:`ToolVisibility.rejection` re-checks every call server-side and
is the authoritative gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from . import toolsets
from .generation_workflow import ALLOWED_API_IDS, workflow_state_path


# A workflow in these states governs tool visibility.  ``complete`` and any
# terminal state release the gate: the schematic is published and the session may
# move on to unrelated work.
GATING_STATUSES = frozenset({"active", "diagnosis_required"})


class ToolVisibility:
    """Mediate between the full tool registry and what the client currently sees."""

    def __init__(self, mcp: Any) -> None:
        self._mcp = mcp
        self._active = False
        self._profile = toolsets.DEFAULT_PROFILE
        self._phase: str | None = None
        self._allowed_api_ids: frozenset[str] | None = None
        self._state_path: Path | None = None
        self._visible: frozenset[str] = frozenset()
        self._published: frozenset[str] | None = None

    # -- registry ----------------------------------------------------------
    @property
    def active(self) -> bool:
        """Whether profile/phase filtering is on.

        The controller is constructed by ``install_tool_dispatch`` when ``mcp_responses`` is
        imported, before every tool module has registered, so filtering starts only when
        :meth:`activate` runs from ``main``.  Direct in-process callers and the tests never
        activate and keep seeing the full, ungated surface.
        """
        return self._active

    def activate(self, profile: str | None = None) -> frozenset[str]:
        """Start profile/phase filtering of the published tool list."""
        if not self._active:
            self._active = True
            self._mcp.listed_tools = self.refresh
        visible = self.apply_profile(profile)
        self._mcp.set_instructions(toolsets.server_instructions(self._profile))
        return visible

    def all_tool_names(self) -> frozenset[str]:
        """Every tool this process registered, including profile-pruned ones."""
        return frozenset(self._mcp.tools)

    def get_any_tool(self, name: str) -> Any:
        """Look a tool up regardless of visibility.

        Schema discovery must keep working for a tool the current phase hides;
        otherwise a model cannot prepare the next phase's call.
        """
        return self._mcp.tools.get(name)

    @property
    def profile(self) -> str:
        return self._profile

    @property
    def phase(self) -> str | None:
        return self._phase

    def visible(self) -> frozenset[str]:
        return self._visible

    def deactivate(self) -> None:
        """Return to the ungated, unfiltered surface an in-process caller starts with."""
        self._active = False
        self._mcp.listed_tools = lambda: self._mcp.tools
        self._profile = toolsets.DEFAULT_PROFILE
        self._phase = self._allowed_api_ids = self._state_path = None
        self._visible, self._published = frozenset(), None

    # -- inputs ------------------------------------------------------------
    def apply_profile(self, profile: str | None) -> frozenset[str]:
        """Restrict the process to one startup profile and rebuild the registry."""
        self._profile = toolsets.normalize_profile(profile)
        return self._rebuild()

    def sync_workflow(self, state: dict[str, Any] | None) -> frozenset[str]:
        """Apply the tracked workflow's persisted ``state``; None means it has none."""
        phase = str(state.get("phase")) if state else None
        status = str(state.get("status")) if state else None
        if not state or status not in GATING_STATUSES or phase not in ALLOWED_API_IDS:
            self._phase, self._allowed_api_ids = None, None
        else:
            self._phase = phase
            self._allowed_api_ids = frozenset(ALLOWED_API_IDS[phase])
        return self._rebuild()

    def observe_write(self, state: dict[str, Any], adopt: bool) -> None:
        """A workflow state this process persisted; ``adopt`` makes its workflow the tracked one."""
        path = workflow_state_path(Path(state["schematic_path"]))
        if adopt:
            self._state_path = path
        if path == self._state_path:
            self.sync_workflow(state)

    def refresh(self) -> frozenset[str]:
        """Re-derive the gating phase from the tracked workflow's state file on disk.

        Disk is the authority here, as it is for every other gate in this workflow:
        another process may have advanced, completed or reopened the workflow since
        this one last wrote it.  An unreadable or deleted state file releases the
        gate: visibility is a context-window optimization, and the phase-token check
        inside ``generation_workflow.authorize`` remains the real boundary for
        anything that can damage a schematic.
        """
        if self._state_path is None:
            return self._visible
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        return self.sync_workflow(state if isinstance(state, dict) else None)

    def load_workflow(self, schematic: Path) -> frozenset[str]:
        """Track the workflow persisted for ``schematic`` and adopt its phase.

        A fresh process has seen no transition, so a short-lived caller (the
        ``kicad-auto-mcp call`` CLI) seeds the tracked workflow from the call's schematic.
        """
        self._state_path = workflow_state_path(schematic)
        return self.refresh()

    def _rebuild(self) -> frozenset[str]:
        if not self.active:
            return frozenset(self._mcp.tools)
        registered = frozenset(self._mcp.tools) & toolsets.profile_tools(self._profile)
        self._visible = toolsets.visible_tools(
            registered, self._phase, self._allowed_api_ids,
        )
        return self._visible

    # -- gate --------------------------------------------------------------
    def rejection(self, name: str) -> dict[str, Any] | None:
        """Return a structured refusal when ``name`` is not callable right now.

        ``None`` means the call may proceed.  An unknown tool is left alone so
        FastMCP still raises its own "unknown tool" error.
        """
        if not self.active or name not in self._mcp.tools:
            return None
        if name in self.refresh():
            return None
        in_profile = name in toolsets.profile_tools(self._profile)
        if not in_profile:
            return {
                "error_code": "tool_not_in_profile",
                "failure_type": "toolset",
                "api_id": name,
                "profile": self._profile,
                "message": (
                    f"{name!r} is not part of the {self._profile!r} server profile"
                ),
                "recovery_action": (
                    "Restart the MCP server with a profile that includes this tool "
                    f"(one of {', '.join(sorted(toolsets.PROFILES))}), or call it "
                    "through the server registered for that area."
                ),
            }
        return {
            "error_code": "tool_not_allowed_in_phase",
            "failure_type": "toolset",
            "api_id": name,
            "phase": self._phase,
            "allowed_api_ids": sorted(self._allowed_api_ids or ()),
            "message": (
                f"{name!r} is not in the allowed API set for generation phase "
                f"{self._phase!r}"
            ),
            "stop_required": True,
            "probing_allowed": False,
            "recovery_action": (
                "Call get_generation_phase_contract to read the current phase's "
                "allowed_api_ids and required artifacts, then either complete the "
                "phase or reopen the phase that owns this operation."
            ),
        }

    def rejection_message(self, name: str) -> str | None:
        detail = self.rejection(name)
        return None if detail is None else json.dumps(
            detail, ensure_ascii=False, sort_keys=True,
        )

    # -- client notification ----------------------------------------------
    def pending_notification(self) -> bool:
        """Whether the visible set changed since the client was last told."""
        return self.active and self._published != self._visible

    async def notify(self, session: Any) -> bool:
        """Send ``notifications/tools/list_changed`` when the tool list moved.

        A client that does not implement the notification simply ignores it; the
        server-side gate keeps the contract either way, so a failure here is
        logged into the return value rather than raised.
        """
        if not self.pending_notification():
            return False
        published = self._visible
        try:
            await session.send_tool_list_changed()
        except Exception:
            return False
        self._published = published
        return True

    def describe(self) -> dict[str, Any]:
        """Summarize the active toolset for ``server_info``."""
        # An inactive controller has never filtered anything, so the effective
        # surface is the live registry rather than the empty visible set.
        effective = self._visible if self.active else frozenset(self._mcp.tools)
        summary = toolsets.describe(effective, self._profile)
        summary.update({
            "total_registered_tool_count": len(self._mcp.tools),
            "profile_filtering": self.active,
            "phase_gated": self._phase is not None,
            "phase": self._phase,
        })
        return summary


def profile_savings(controller: ToolVisibility) -> dict[str, Any]:
    """Report per-profile tool counts; used by tests and the CLI ``--list-profiles``."""
    registered: Iterable[str] = controller.all_tool_names()
    registered = frozenset(registered)
    return {
        profile: sorted(toolsets.profile_tools(profile) & registered)
        for profile in toolsets.PROFILES
    }
