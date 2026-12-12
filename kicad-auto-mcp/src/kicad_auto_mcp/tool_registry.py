"""Register every tool on the shared FastMCP instance, after pinning the build identity.

Both entry points import this module: ``server`` (stdio transport) and ``tool_cli``
(``kicad-auto-mcp call``).  Keeping registration here, rather than in ``server``, lets the CLI
reach the full tool surface without importing the server that dispatches to it.
"""

from __future__ import annotations

from .core.build_identity import capture_build

# Pin the build identity before the tool modules below load from the editable checkout, so
# server_info reports the code this process runs rather than wherever HEAD has moved since.
capture_build()

# Imported for their @mcp.tool registrations.
from .tools import (footprint_assignment_tools, jlcpcb_impedance_tools, jlcpcb_order_tools,  # noqa: F401,E402
                    library_authoring, pcb_capabilities, pcb_connectivity_tools,
                    pcb_displacement_tools, pcb_fabrication_tools, pcb_placement_tools,
                    pcb_power_sizing_tools, pcb_read_tools, pcb_route_execution_tools, pcb_slice_tools,
                    pcb_routing_plan_tools, pcb_schematic_update_tools, pcb_silkscreen, pcb_silkscreen_labels,
                    pcb_workspace_tools, presentation_tools,
                    read_tools, schematic_authoring_tools, schematic_block_label_join_tools,
                    schematic_block_planner, schematic_label_tools, schematic_logical_reflow_tools,
                    verification_tools, workflow_tools)
