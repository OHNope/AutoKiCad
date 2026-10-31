# `pcb-assembly-order.json`

Project-root file, schema `pcb_assembly_order.v1`, written only through
`record_jlcpcb_order_decisions`. It is vendor-tagged (`"vendor": "jlcpcb"`); the decisions in it
(what is assembled, what is substituted, quantities) are the board's, the part numbers are
JLCPCB/LCSC codes.

| Section | Holds | Written by op |
|---|---|---|
| `order` | `pcb_quantity`, `assembly_quantity`, `assembly_type` (economic/standard), `assembly_side` (top/bottom/both), `product_description` (HS/export text), `cpl_origin`, `basename`, `notes`, `min_body_gap_mm` (minimum same-side body gap for `vendor_body_spacing`; `null` = 0.2 mm, JLCPCB's figure) | `set_order` |
| `assignments` | `refs` → `vendor_part`, optional `comment` (BOM Comment column) and `reason`; `kind` is `assignment` or `substitution` | `assign_part`, `substitute_part`, `clear_assignment` |
| `assignments[].substitution` | `original_mpn`, `replacement_mpn`, `evidence[{source, finding}]`, `user_confirmed: true` | `substitute_part` |
| `exclusions` | `refs`, `reason` (hand_solder/no_stock/not_assembled/customer_supplied/other), `note` | `exclude`, `include` |
| `fabrication_overrides` | dotted `order_form` field of the fabrication profile, new `value`, `reason` | `override_fabrication` |
| `placement_overrides` | `refs`, `rotation_offset_deg`, `offset_mm{x,y}` in the footprint frame (y up), `reason` | `override_placement`, `clear_placement_override` |
| `placement_confirmations` | `refs` the user checked in the vendor viewer, `method`, `note` | `confirm_placement` |
| `history` | one event per applied op | automatic |

## Resolution order per placed reference

1. `assignments` (an assignment or a confirmed substitution);
2. a vendor-part field on the board footprint (`LCSC`, `LCSC Part #`, `JLCPCB Part #`, ...);
3. a component preference, only for plain passives without an MPN: the value, package, voltage and
   tolerance parsed from the footprint form a need resolved through the project table, then the
   global table (`source` `preference:project` / `preference:global`), taking the winning entry's
   first `vendor_parts.jlcpcb` code, or an exact MPN lookup of its first MPN. The global table is
   seeded with JLCPCB basic-library parts (100nF/1nF/1uF 0402, 10uF 0603, 10k/2.2k/100k 0402);
   see `../../sch-generation/references/component-preferences.md`;
4. an exact MPN match in JLCPCB's library (basic before preferred before extended, then stock).

Anything else is `unresolved` and blocks the build.

## Excluded from BOM and CPL

DNP, `exclude_from_bom`, `exclude_from_pos_files`, board-only and THT footprints, virtual
references, footprints without copper pads, and every reference in `exclusions`.

## CPL frame

`cpl_origin: absolute` (default) writes KiCad coordinates with Y negated, matching KiBot's
position file. JLCPCB normalises the gerber origin, so its viewer offers to auto-align the parts —
accept it (pure translation) and redo it after any PCB spec change. `board_lower_left` writes
coordinates relative to the outline's lower-left corner; it is experimental until verified on an
order.

## Placement corrections

A correction is `(rotation_offset_deg, offset_mm)` of the EasyEDA footprint JLCPCB places relative
to the KiCad footprint, in the footprint's local frame, so it is independent of how the footprint
sits on the board. CPL rotation = KiCad rotation + offset; CPL position = KiCad origin + offset
rotated by the KiCad rotation. Corrections are stored in the global library
(`records/assembly_placement/`) keyed by vendor, LCSC code and a fingerprint of the land pattern,
with `verification` `fit` or `visual_confirmed`.
