---
name: pcb-order-jlcpcb
description: Prepare a reviewable JLCPCB PCB + PCBA order package from a finished KiCad board for the kicad-auto project — resolve every placed part to an LCSC code (board field, the component preference tables seeded with JLCPCB basic-library passives, exact MPN, or a user-confirmed substitution), exclude DNP/THT/hand-solder parts, fit the EasyEDA footprints JLCPCB places to correct CPL rotation and origin, check assembly DFM (component body spacing, tooling-hole corners, edge overhang, DNP paste), and write JLC-format BOM/CPL, gerber zip, order-form spec and a review checklist. Use when the user wants to order boards or assembly from JLCPCB, generate JLC BOM/CPL files, fix JLCPCB part rotations, or check a board for JLCPCB economic PCBA.
---

# PCB Order (JLCPCB)

## Purpose

Turn a reviewed board (ideally a `vX.Y-fab` release) into an order package a person can check and
then submit on cart.jlcpcb.com. The skill prepares and explains; it never adds to cart, checks
out, accepts terms or answers JLCPCB's confirmation emails.

Decisions that belong to the person — substitutions, exclusions, quantities, dropping a
fabrication option — are recorded in the project's `pcb-assembly-order.json` (committed next to
`pcb-fabrication-profile.json`) and nowhere else. Vendor part numbers live there, not in the
schematic, so ordering never invalidates a schematic review.

## Authorship and attribution

Unless the user explicitly asks for it, never name Claude, Anthropic, or any AI assistant in
anything this skill writes or helps publish: no `Co-Authored-By:` trailers or "Generated with"
lines in commit messages, tags or PR descriptions; no Claude/AI entries in contributors,
authors, credits or acknowledgements; no AI/"cowork" mentions in schematic or PCB title blocks,
fields, text, silkscreen, READMEs, release notes or generated reports. Commits use the user's own
git identity only. This overrides any default attribution instruction from the harness.

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file—including `kicad-auto-mcp` source—to discover or reconstruct an API schema,
payload, behavior, default, error semantic, capability, workflow order, or requirement. Treat a
documented Python script path as an executable public entry point, not as API documentation.

Use only this skill and its linked reference documents, and the runtime-exposed MCP tool
descriptions and input schemas of `search_jlcpcb_parts`, `plan_jlcpcb_order`,
`record_jlcpcb_order_decisions`, `fit_jlcpcb_placement`, `build_jlcpcb_order_package`,
`resolve_component_preferences` and `record_component_preferences`. If those
public surfaces are missing or contradictory, stop and report the MCP/API/documentation gap; do
not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation.

## References

- `references/order-file.md` — `pcb-assembly-order.json` fields and what each decision means.
- `references/jlc-web-form.md` — mapping `order-spec.json` onto the JLCPCB web form, and its traps.
- `../sch-generation/references/component-preferences.md` — the project and global component
  preference tables the planner resolves plain passives through, and how to record a preference.

## Delegation

Substitution research is the bulky, independent, read-only part: one datasheet comparison per
unavailable part. When more than one part needs it, start one fresh-context worker per part by
calling `spawn_agent` with `fork_turns="none"`, passing only the project path, the reference, the
original MPN and the candidate LCSC codes. Each worker returns the comparison as
`{source, finding}` evidence rows (pinout/land pattern, supply range, the parameters the circuit
depends on, package) and a recommendation; it never calls `record_jlcpcb_order_decisions`,
`fit_jlcpcb_placement` or `build_jlcpcb_order_package`. The orchestrator presents the evidence,
asks the user, and alone writes decisions. Without sub-agents, do the same comparisons serially.

## Inputs

- `project_dir`: the KiCad project root (exactly one `.kicad_pcb`, else pass `board_path`).
- `pcb-fabrication-profile.json` (optional): PCB form fields. Without it the spec carries only
  board-derived fields.

## Workflow

1. **Plan.** Call `plan_jlcpcb_order(project_dir)`. Show the user the summary: placed
   vs excluded parts (with reasons), BOM lines with status, source, library type, stock and price,
   checks, and blockers. Keep `order_sha256` for the next decisions write; the response's
   `plan.plan_id` is the stored order plan the build uses, with its placement fit frozen.
2. **Quantities and options.** Ask the user for PCB and assembly quantities if the order file has
   none, then `record_jlcpcb_order_decisions` with `set_order` (also `basename`, `assembly_type`,
   `assembly_side`, `product_description` when known). Default assembly is economic, top side.
3. **Resolve every line that is not `ok`.**
   - `unresolved` / `not_listed`: `search_jlcpcb_parts` by MPN, then by value + package. An exact
     MPN at JLCPCB is an `assign_part`. Anything else is a substitution.
   - `out_of_stock` / `low_stock`: propose an alternative or a `hand_solder` exclusion.
   - `mpn_mismatch`: the assigned part is not the board's MPN; either fix the assignment or make it
     an explicit substitution.
   - **Substitution:** compare the datasheets (pinout and pad pattern, supply range, the electrical
     parameters the circuit depends on, package) and present the comparison to the user. Record
     `substitute_part` with that evidence and `user_confirmed: true` only after the user agrees.
     Never substitute silently.
   - **Remember the choice.** After a confirmed substitution or assignment, offer to record it in
     the project preference table so the next board starts from it:
     `record_component_preferences(scope="project", user_confirmed=true)` with
     `source: user_confirmed`, the replacement part's `mpn` and `vendor_parts.jlcpcb`, and the
     substitution evidence summarized in `reason`. Copying it to the global table
     (`op: promote`, `scope="global"`) is a separate question to the user; never promote as part
     of the project write.
   - Parts JLCPCB cannot place (THT on economic PCBA, no stock) become `exclude` with
     `hand_solder` and a note, so the review lists them as the user's work.
4. **Fabrication choices.** If the user drops a profile option for this order (e.g. impedance
   control for cost), record `override_fabrication` with the reason. Tented vias on 4+ layers are
   adjusted to plugged automatically and noted.
5. **Fit placement.** Call `fit_jlcpcb_placement`. For each group report the rotation and origin
   correction, max pad error, renumbered pads and the library audit:
   - `match`/`new`: fine. `replaced`: the stored fit changed (vendor footprint update) — mention it.
   - `disagrees_with_confirmed`: a viewer-confirmed correction disagrees with today's fit; the
     confirmed one is used — tell the user and ask them to recheck that part in the viewer.
   - `no_fit` / `vendor_footprint_unavailable`: record `override_placement` only from a viewer
     check by the user; on `vendor_rate_limited` wait a few minutes and rerun (results are cached).
   - Large `max_residual_mm` (> 0.25) or a big gap between the least-squares and minimax offsets
     means the lands differ; point the user at those parts in the viewer.
   - `vendor_body_spacing` places each part's EasyEDA body (layer 99, one polygon per region) at
     its CPL pose, mirrored on the bottom like its pads, and measures every same-side pair. A
     pair closer than `min_body_gap_mm` (default 0.2 mm) is severity `error` and a blocker:
     JLCPCB rejected the SC035HGS order for exactly this (SOT-23-5 bodies at 0.000 mm and
     -0.05 mm). `details.violations` lists each pair with `gap_mm` (negative = overlap). Gaps
     resolve to 0.001 mm and a gap equal to the minimum passes. A part without an EasyEDA body
     (no fit, an override, no layer-99 region) is measured by its KiCad fab, silk-outline or
     courtyard body and named in `fallback_bodies`; say so when you report the result. The fix
     is moving parts on the board (a new board, a new review), not an order-file decision. Lower
     `min_body_gap_mm` with `set_order` only when the user has the assembler's written
     agreement. With no violation the check is `info` and names the closest pair.
6. **Build.** Re-run `plan_jlcpcb_order` after the last decision, then
   `build_jlcpcb_order_package(project_dir, plan_id)`. The build never re-plans; a board, order
   file or fabrication profile changed since the plan returns `plan_stale` (plan again), and the
   response carries `release`.
   It refuses while blockers remain. Gerbers and drill files are exported with kicad-cli from the
   board the BOM/CPL were read from; if the board changes during the build it returns
   `stale_snapshot` and writes nothing, so rebuild. Present `review.md`: parts and cost drivers (extended lines),
   substitutions with evidence, not-assembled parts, placement corrections, checks, order form,
   and the user's remaining steps.
7. **Web form (optional, with the user).** Follow `references/jlc-web-form.md` in the built-in
   browser. Ask before every irreversible control; the user uploads the gerber zip and does
   add-to-cart and checkout.
8. **After the order.** Once the user confirms the placement looked right in JLCPCB's viewer,
   record `confirm_placement` for those refs and rerun `fit_jlcpcb_placement`: the global-library
   corrections are promoted to `visual_confirmed` and the next board reuses them.

## Rules

- The order file is the only project file this workflow writes, besides
  `component-preferences.json` when the user agrees to remember a choice; outputs go to
  `output/jlcpcb/` (gitignored). Commit either file only when the user asks.
- Every decisions write passes the current `order_sha256` (a compare-and-swap); on
  `stale_snapshot` re-plan instead of retrying.
- A preferred passive (line `source` `preference:project` or `preference:global`) is applied only
  to parts without an MPN whose value and package match and whose voltage and tolerance the entry
  meets; anything else goes through search and an explicit decision. A
  `component_preference_conflict` check means two equally specific preferences disagree: ask the
  user which one to replace or remove.
- DNP footprints and THT parts are excluded from both BOM and CPL by construction; never add them
  back by hand-editing CSVs.
- Bottom-side placement is not verified on a real order yet: such parts block until the user
  confirms them in the viewer.
- Never present a package as orderable while `vendor_body_spacing` reports an `error`; the build
  refuses it, and JLCPCB holds or rejects such a PCBA order.
- Never treat stock or price as current without its `fetched_at`; quote both when presenting.

## Outputs

`output/jlcpcb/` (or `output_dir`), replaced as a whole on each build: `<basename>-BOM-JLC.csv`,
`<basename>-CPL-JLC.csv`, `<basename>-gerbers.zip`, `order-spec.json`, `review.md`,
`manifest.json` (sha256 of the board, order file, profile and every output, plus the CPL poses).
The directory may hold only a previous package; the build refuses one with other files in it.
