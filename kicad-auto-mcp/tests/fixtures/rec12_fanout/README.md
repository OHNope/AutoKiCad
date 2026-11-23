# rec12 +5V fan-out around the CAN transceiver

`u3-c4.kicad_pcb` is the 16 x 15 mm window (104,83)-(120,98) of the rec12 Stamp-P4 workspace
candidate just after its GND fan-out, cropped to the footprints, tracks and vias inside it with
the zones re-outlined to the window; `u3-c4.kicad_pro` is that candidate's project (netclasses).

Planning the +5V fan-out over every pad left U3.3 (MCP2562 VDD) unserved: the decoupling cap
C4.1 has as many options but a dearer best one, so it went first and its via took the drill
spacing of all three U3.3 sites, although C4.1 had a site below. Planned alone, U3.3 was served.
