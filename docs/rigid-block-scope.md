# Rigid schematic block scope

`rigid_block_scope.v1` is the sole ownership contract for a KiCad schematic functional block.
It starts at declared member-symbol pins and owns only local wire components with no non-power
pin outside the block. Attached labels, junctions, no-connect markers, local text, and optional
power symbols follow that owned geometry. Every owned object is UUID/`mcp_ref` bound.

Global and hierarchical labels at a local pin/stub are owned annotations and also create a
`boundary_port`/`boundary_net`; matching labels elsewhere never extend the scope. A direct wire
that reaches a non-member symbol is an explicit unowned interface. It may be represented in the
handoff, but the block cannot be moved until the presentation path materializes a safe boundary.

The native KiCad group is materialized from every UUID in the scope plus its title/frame graphics.
The semantic-presentation receipt compares the group and handoff sets, reporting missing owned
UUIDs and unowned non-graphic UUIDs. Frame geometry is fit to the resolved closure, so labels and
NC markers stay inside the frame. Presentation-only translation moves the frozen UUID selectors as
one transaction and checks that the normalized topology fingerprint is unchanged.
