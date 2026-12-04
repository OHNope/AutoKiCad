# Verifying board functions

Run `python3 scripts/verify_function.py --staging <frozen-inputs> --schematic <candidate-root.kicad_sch>`.
The directory contains the frozen `functional_brief.json`, compiled `constraint_set.json` and
`source_refs.json` for the same analysis. The brief uses the existing `constraint_set.v1` envelope,
with one `{"kind":"board_function","constraint_id":"console","requirement":"A bidirectional debug console",
"basis":"inferred","evidence_refs":["source.brief"]}` item per user-facing function. Freeze this
inventory before binding pins. Every function without a compiled check is reported as unknown. Sources
must resolve to their persisted bytes. The report binds their hashes, the root sheet and its children,
the evaluator version, and each checked requirement. Exit 0 means all declared properties passed,
1 means incomplete evidence and 2 means a failed property or an input error (see JSON status).

## From brief to checks

Keep the human-facing brief at the level of roles, interfaces, modes and observable behavior. A
recovered brief may be revised when new evidence arrives. Cite the revision used by the verifier.
The agent binds functional roles to part and pin identities in the verification inputs. Reuse
exact-MPN facts for package pins, legal modes, address tables and pulls. Cite firmware configuration,
mating hardware or a user decision for board-specific assignments when available. With only a
recovered requirement, set `basis: inferred`; its verdict is conditional on that premise. The
program verifies connections under the declared model; the source digest pins the input, not the
correctness of its interpretation.

Use the additional `functional.*` kinds in the [constraint schema](schemas/constraint_set.v1.schema.json).
Each item has a unique `constraint_id`, a `requirement_id` pointing to that inventory, `basis` (documented or
inferred), and `evidence_refs` citing entries in the source registry. Report an unbound function as
`functional.unresolved` with its `missing` evidence. Include it in coverage even if other checks pass.
An empty set yields unknown. Coverage counts the declared scope only.

- **Connection, pinmux and static configuration.** In `functional.connection`, each member of
  `alternatives` is a complete permitted realization. All its observations must hold. A UART path
  can require the bridge TX package pin to reach the selected MCU RX pin; compile pinmux from the
  active firmware configuration and cite that file. For a series resistor or a level translator,
  bind both of its sides using the device model, including direction, mode, power and population
  where relevant. For boot straps, enable or polarity, describe the permitted state at the
  specified operating point. A DC connection alone cannot establish a transient voltage.
- **I²C interfaces.** Mark each identified I²C function in the frozen brief with
  `"interface":"i2c"`. For a directly wired segment, compile one `functional.i2c_bus` check
  with the physical role bindings, for example
  `"endpoints":[{"sda":"U1.1","scl":"U1.2"},{"sda":"J1.1","scl":"J1.2"}]`.
  The verifier checks continuity along each role and separation between the two roles using
  electrical net identity. Bind each direct segment separately across a buffer or mux. A short
  reports the physical pins and their shared net. A missing or ambiguous binding yields unknown.
  Generic connection checks alone leave an identified I²C function uncovered.
- **Simultaneously addressable I²C targets.** In `functional.i2c_addresses`, declare a group for
  each reachable set of devices in each allowed mux/enable state. `bus` binds distinct SDA/SCL
  anchor pins. Each device binds its `sda` and `scl` as e.g. `{"pin":"18","via":[["R1.1","R1.2"]]}`
  in order from the anchor; direct lines omit `via`. Cite each transfer's component and mode model.
  The verifier checks line separation at the anchors and at each target, including beyond a transfer.
  Both paths must reach the target through fitted parts. Each device has a table of `{address, when}`.
  Declare `address_bits` (7 or 10) per target and use unshifted bus addresses. An empty `when` represents a fixed address. Describe
  each legal strap configuration using its physical observations. Ambiguous and uncovered settings
  yield unknown; a definite duplicate among two devices yields fail even if a third is unresolved.
  Separate isolated channels are distinct address domains.
- **Physical observations.** `{"pins":["U1.4","J1.2"]}` checks actual net membership regardless of
  net name. Add `net` only if a specific rail or named net is required. `{"isolated_pin":"U1.4"}`
  requires a resolved pin alone on its net. A pin missing from the netlist yields unknown.
  `{"component":"R1","value":"10k","populated":true}` checks the fitted configuration; `mpn`
  can bind an exact part. Put applicability conditions (package, selected mode, assembly variant)
  in `assumptions`. A mismatch leaves that check unknown. A fitted assembly path must establish
  the population of each component it passes through. Treat unknown drive states, external pulls
  and incomplete alternatives as unresolved.

For example, with an independently bound bridge and MCU on a direct UART link:

```json
{"constraint_id":"console.duplex","kind":"functional.connection",
 "requirement_id":"console",
 "basis":"inferred","evidence_refs":["source.brief","source.bridge#UART pins","source.firmware"],
 "alternatives":[[{"pins":["U2.5","U1.12"]},{"pins":["U1.11","U2.6"]}]]}
```

For a controlled comparison use the same frozen source registry, constraints, component facts
and pin bindings for every candidate. A new brief or corrected component fact creates a new
comparison. With `--compare-to <reference-root>`, the verifier checks both snapshots, returns
their SCH projection diff and runs native ERC on each with the same KiCad installation. Both
reports, the project-setting digests and resolved library hashes are included. Only
`erc_comparable: true` qualifies as a matched baseline; review the affected objects before
attributing a difference.
Attribute a baseline detection to the affected pins or rule; unrelated warnings and netlist
differences alone do not label a defect. This research entry point does not change production
release policy.
