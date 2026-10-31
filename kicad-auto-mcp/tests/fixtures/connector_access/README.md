# connector_access regression fixture

`camera-adapter-connectors.kicad_pcb` is cut from
`a real camera adapter board` at the source repository
a pinned commit (source SHA-256 `<source sha256>`).
Only the board header, the J1/J2/J3 footprint blocks (verbatim) and the Edge.Cuts outline are kept.

In that board both FPC connectors have their contact tails toward the nearest edge and their
opening toward the board interior:

- J1 `Adapter_Local:HDGC_1.0K-GT-15PB_1x15_P1.00mm_Vertical` at (133, 86.5) rotated 180 degrees.
  The nearest edge is the bottom edge.
- J2 `Adapter_Local:Hirose_FH12-24S-0.5SH_..._Horizontal_...` at (130, 61) rotated 0 degrees.
  The nearest edge is the top edge.

The user confirmed that both cables enter from outside the board edge. With outward intent, the
review must fail for both. Both connectors open toward local `+y` (library frame); the tests put
that mating face in each part's component role record. Despite its name, the HDGC part is a
right-angle connector: the face comes from the record, never from the footprint name.
