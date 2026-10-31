# JLCPCB web order form

Observed on cart.jlcpcb.com/quote in October 2026. The form changes; when a field below is missing
or named differently, tell the user rather than guessing.

## Order of work

1. **Gerber upload.** The user uploads `<basename>-gerbers.zip` (no file-upload tool reaches the
   built-in browser's file input, and the page cannot fetch from localhost).
2. **PCB fields** from `order-spec.json` → `pcb`:
   - Layers, dimensions (auto-filled from the gerbers; compare with `dimensions_mm`), PCB qty.
   - Thickness, outer/inner copper weight, surface finish, mask and silkscreen colours.
   - 4+ layers: "Specify Stackup: Yes", then pick `stackup_code` (e.g. JLC04161H-7628).
   - Via covering: 4+ layers offer no "Tented"; "Plugged" is the default (`via_covering`).
   - Min via hole/diameter: `min_via.jlc_min_via_option`; smaller tiers cost more.
   - Impedance control: only when `impedance_control` is true; it adds a fixed fee.
   - Mark on PCB / order-number removal: `order_number_marking`.
   Set every PCB field before opening assembly: changing PCB specs from the SMT flow later resets
   the stackup choice, the auto-align and the product description.
3. **PCB Assembly.** Enable it; assembly type, side and quantity from `assembly`. Economic PCBA
   adds two 1.152 mm tooling holes on opposite corners ("Added by JLCPCB"); check the
   `tooling_hole_corners` result against where the viewer shows them.
   "Confirm Parts Placement" (small fee) gives a 72 h window to approve the placement by email.
4. **BOM and CPL.** Upload the two CSVs. Small CSVs can be put into the file inputs from page
   JavaScript with a `DataTransfer` when the user wants that; otherwise the user uploads them.
5. **Part matching.** Check every line matched the intended LCSC code and nothing was dropped;
   lines listed as excluded in `review.md` must not appear.
6. **Placement viewer.** If parts appear globally offset, accept auto-align (CPL `absolute`).
   Then check each part listed under "Placement corrections" and every polarised part. When the
   user confirms, record `confirm_placement`.
7. **Product description / HS code** for export, from `product_description`.
8. **Stop.** Show the quote total and the price drivers. The user adds to cart and checks out.

## Never without the user's explicit OK in chat

Add to cart, checkout, payment, accepting terms or consent banners, submitting the order,
replying to JLCPCB's production-file or placement confirmation emails.
