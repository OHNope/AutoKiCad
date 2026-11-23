# Rigid schematic block scope

`rigid_block_scope.v2` is the sole ownership contract for a KiCad schematic functional block;
`v1` scopes are refused, and the blocks are derived again.
It starts at declared member-symbol pins and owns only local wire components with no non-power
pin outside the block. Attached labels, junctions, no-connect markers, local text, and optional
power symbols follow that owned geometry. Every owned object is UUID/`mcp_ref` bound.

Global and hierarchical labels at a local pin/stub are owned annotations and also create a
`boundary_port`/`boundary_net`; matching labels elsewhere never extend the scope. A direct wire
that reaches a non-member symbol is an explicit unowned interface. It may be represented in the
handoff, but the block cannot be moved until the presentation path materializes a safe boundary.

The exception is a shared rail: a wire that carries the power symbol of exactly one rail and also
reaches other blocks' pins, as imported sheets draw several blocks' decoupling parts under one
power symbol. It is unowned, listed in `shared_rail_wires` (`net_name`, `wire_uuids`,
`power_symbol_uuids`, `member_pins`), and each member pin on it is a `boundary_port` with role
`rail`. A power symbol on such a wire stays with the rail even when it sits on a member pin.
`reflow_schematic_blocks` and `move_schematic_block` split the rail in their own transaction
before translating: each member pin gets a 2.54 mm outward stub ending in its own copy of the
rail's power symbol, the rail wire is pruned back from the pin to the first point that still
serves something left in place, a junction left with fewer than three connections is removed, and
an original rail power symbol left touching nothing is deleted. The rail is a global net, so the
KiCad netlist (and therefore the schematic projection) is unchanged; the move is checked against
the netlist. A wire under a PWR_FLAG alone names no net and stays a conflict.

The native KiCad group is materialized from every UUID in the scope plus its title/frame graphics.
The semantic-presentation receipt compares the group and handoff sets, reporting missing owned
UUIDs and unowned non-graphic UUIDs. Frame geometry is fit to the resolved closure, so labels and
NC markers stay inside the frame. Presentation-only translation moves the frozen UUID selectors as
one transaction and checks that the normalized topology fingerprint is unchanged.
