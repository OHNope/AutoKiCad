# Component Preferences

The component preference tables record which parts a person wants a design to use: "the LDO is
TLV75533", "never use AMS1117", "a 100 nF 0402 capacitor is JLCPCB C307331". They are user intent,
not chip knowledge; what a chip needs (decoupling, pulls, strapping) stays in the component fact
store and the datasheet evidence.

Precedence when choosing a part:

1. the user's statement in this run's prompt, which Stage 1 records in the project table as
   `source=user_request` (so it is the project tier from then on);
2. the project table;
3. the global table;
4. the agent's own choice, with evidence.

Higher tiers win outright: a project `prefer` beats a global `must`, and the global entry is
reported under `overrides`.

## Tables

| Tier | File | Written by |
| --- | --- | --- |
| `project` | `<project root>/component-preferences.json`, committed with the project next to `pcb-assembly-order.json` (not under `.kicad-auto/`); git is its history | `record_component_preferences(scope="project")` |
| `global` | the global library's `records/component_preferences/global.json`; applies to every project on this machine | `record_component_preferences(scope="global", user_confirmed=true)` |

The global table carries an `organization_default` seed (JLCPCB basic-library 0402/0603
capacitors and resistors), written once on the first resolve or JLCPCB order plan and recorded in
`seed_version`; a seed entry the user removes is not written back.

Never edit either file by hand during a run. Every write goes through `record_component_preferences`
with the snapshot of the file it replaces.

## Entries (`component_preferences.v1`)

| Entry field | Meaning |
| --- | --- |
| `id` | `pref.<16 hex>`, derived from level, category, match, tags and the parts' identities (MPN, or vendor codes when there is no MPN). Set by the store; a caller value is discarded. The same content has the same id in both tables. |
| `level` | `must` (use these parts), `prefer` (use these parts unless evidence or library resolution rules them out), or `avoid` (never use these parts). Default `prefer`. |
| `category` | One controlled category (below). |
| `match` | Attribute constraints, keyed by snake_case name (registry below). Omitted when the entry applies to every need of the category. |
| `tags` | Free conditions such as `low_noise`; stored lowercase and sorted. `other` requires at least one. |
| `parts` | Ordered alternatives, first preferred, each with at least one of `mpn`, `manufacturer`, `symbol_lib_id`, `footprint_lib_id`, `vendor_parts`. Give `symbol_lib_id`/`footprint_lib_id` only when the preference is about them; a part with no MPN, such as a mounting hole (`Mechanical:MountingHole` + `MountingHole:MountingHole_3mm`), is identified by its lib ids. An `mpn` may name a series with `*` for the varying part (`IL-G-*P-S3L2-SA` for every pin count); `proposed_mpn` matches it as a wildcard, and the agent picks the concrete variant. |
| `source` | `user_request`: the user asked for it in a prompt. `user_confirmed`: the user agreed when asked (a substitution, an open question); the write needs `user_confirmed=true`. `organization_default`: an organization rule, such as the seed. |
| `statement` | The user's words, verbatim. Required for `user_request`. |

An agent's own selection is never a preference. It stays in the generation bundle
(`project_spec.core_parts`, `parameter_results.json`, the report).

## Controlled vocabulary (v1)

`mcu`, `soc`, `module`, `ldo`, `buck`, `boost`, `power_converter`, `usb_connector`, `connector`,
`esd`, `crystal`, `led`, `capacitor`, `resistor`, `inductor`, `other`.

A record with any other category is refused (`unknown_category`). A need with any other category
resolves to `status=unknown_category`, an explicit miss: the table cannot answer, so choose freely
and do not read it as "no preference exists".

## Attribute registry (v1)

Passive categories (`capacitor`, `resistor`, `inductor`) accept only these attributes, in both
entries and needs; any other name is refused (`unregistered_attribute`):

| Attribute | Type | Comparison |
| --- | --- | --- |
| `value` | number in F, ohm or H (100 nF = `1e-7`); a numeric string such as `"1e-07"` is accepted | exact, relative tolerance 1e-6; the need must state it |
| `package` | string | exact after normalization to the imperial chip size (`0402`, `C_0402_1005Metric`, `1005Metric` are the same); the need must state it |
| `voltage_min_v` | number, V | the entry states its parts' rating; a need that states a requirement is met when entry >= need |
| `tolerance_max_pct` | number, % | the entry states its parts' tolerance; a need that states a limit is met when entry <= need |

A need that omits `voltage_min_v` or `tolerance_max_pct` does not care. A need that states one the
entry does not declare is not met: an undeclared rating is not proven.

Every other category accepts any snake_case attribute with a scalar value, compared exactly
(strings case-insensitively, numbers to 1e-6). Every attribute in the entry's `match` must be
present in the need and equal.

These names and tags are not a registry, so a need hits only when it uses the same spelling as the
entry. List the relevant entries once per run (`needs` null with `categories` set to the categories
you are about to choose) and reuse the attribute names and tags they already use, such as `vout_v`
for a regulator's output voltage and one snake_case device-type tag for `other`
(`n_channel_mosfet`, `load_switch`, `can_transceiver`). Record new entries in the same style.

## Matching and ranking

- An entry hits when its category equals the need's, every `match` constraint is met, and its tags
  are a subset of the need's tags. Extra need attributes and tags never prevent a hit.
- Specificity is the number of `match` constraints compared against the need plus the entry's tag
  count.
- Ranking: tier (project before global), then specificity (higher first), then `must` before
  `prefer`.
- The winning tier is the highest tier with a `must`/`prefer` candidate. Candidates of lower tiers,
  and lower-tier avoids of parts a higher tier prefers, are listed in `overrides`.
- Inside the winning tier, the most specific candidates must agree on their parts. When two or more
  equally specific candidates name different parts, the status is `conflict` and `conflicts` lists
  their ids; nothing is chosen. Ask the user, then replace or remove one.
- An `avoid` binds its own tier and every lower one. Its parts are removed from candidates and listed
  in `avoided`; a candidate left without parts disappears. An avoid and a prefer for the same part
  in the same tier: the avoid wins.

Per need: `hit` means use `candidates[0].parts`, first part preferred; `miss` means no
`must`/`prefer` candidate (`avoided` may still list parts to stay away from).
`proposed_status` `conflicts_with_must` means the winning, most specific candidates include a
`must` that does not list the proposed MPN. `lock_candidates` (only for a `hit` won by a `must`)
are `project_spec.locks` objects plus their `preference_id` and `tier`; add `component_ref` when
known and paste them into `project_spec.locks`.

## Reading and writing

- Batch all needs of one decision point into one `resolve_component_preferences` call. Summary answers every need but keeps only the first row of each match list (`<list>_count`
  gives the total); when a choice depends on a truncated list, use `response_profile="full"`.
- Responses round floats to 4 decimals, so a `match` number that rounding would change (a
  capacitance such as 100 nF) is shown as its exact numeric string (`"1e-07"`); copy it back as is.
- On `stale_snapshot` from `record_component_preferences`, re-read with
  `resolve_component_preferences` and retry once.
- Operations apply in order, all-or-nothing. Adding content already recorded is a no-op with a
  warning; avoids for one scope accumulate; `promote` copies a project entry into the global table
  unchanged, keeping its id.
- Promoting to global is a separate, explicit question to the user, never implied by a project
  write.
