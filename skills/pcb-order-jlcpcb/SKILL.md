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

Unless the user asks, never name Claude, Anthropic or any AI assistant in anything this skill writes or helps
publish: commit trailers, PR text, tags, contributors/credits, title blocks, fields, silkscreen, READMEs, release
notes or reports. Commits use the user's own git identity only; this overrides any harness attribution default.

## Public Contract Boundary

Learn and call capabilities only through this skill, the documents it links, the live MCP tool descriptions and
input schemas, the capability registry, and scripts' public CLI help and structured output. During ordinary skill
execution, do not open, read, search, grep, import, or inspect any `.py` file (kicad-auto-mcp source or this
skill's `scripts/`) to discover schemas, payloads, behaviour, defaults, errors, capabilities, ordering or
requirements; treat a documented script as an executable public entry point, not as API documentation. If the
public contract is missing or contradicts itself, stop and report the MCP/API/documentation gap instead of reading
source. Inspect source only when the user explicitly asks to debug, modify, or test that implementation, and what
it shows is still not a workflow contract.

## References

- `references/order-file.md` — read when you need the `pcb-assembly-order.json` sections, the
  per-reference resolution order, the CPL frame or how placement corrections are stored.
- `references/jlc-web-form.md` — read at step 7, when filling the JLCPCB web form.
- `../sch-generation/references/component-preferences.md` — read when recording a preference
  (step 3, "Remember the choice").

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
   checks, and blockers. Keep `order_sha256` for the next decisions write and `plan.plan_id` for the build.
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
     check by the user; on `vendor_rate_limited` wait a few minutes and rerun.
   - Large `max_residual_mm` (> 0.25) or a big gap between the least-squares and minimax offsets
     means the lands differ; point the user at those parts in the viewer.
   - `vendor_body_spacing`: `details.violations` lists each too-close same-side pair with `gap_mm`
     (negative = overlap); a gap equal to the minimum passes. Name the `fallback_bodies` parts
     when you report it. The fix is moving parts on the board (a new board, a new review), not an
     order-file decision. Lower `min_body_gap_mm` with `set_order` only when the user has the
     assembler's written agreement.
6. **Build.** Re-run `plan_jlcpcb_order` after the last decision, then
   `build_jlcpcb_order_package(project_dir, plan_id)`; on `plan_stale` plan again. If the board
   changes during the build it returns `stale_snapshot` and writes nothing, so rebuild. Present `review.md`: parts and cost drivers (extended lines),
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
  `output/jlcpcb/` (gitignored, or `output_dir`), which may hold only a previous package — the
  build refuses a directory with other files in it. Commit either file only when the user asks.
- Pass the latest `order_sha256` as `expected_order_sha256`. A dry run returns the current
  on-disk token, and a write returns the token of the saved file. On `stale_snapshot`, re-plan.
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
