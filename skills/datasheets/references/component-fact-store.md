# Component Fact Store Reference

Canonical schema for `component_fact_store.v1` and `component_fact_query.v1`. Design rationale and
the global-library layout live in `docs/global-library.md`; this file defines the fields.

The store answers "what do we already know about this part *for a usage like this one*, and what is
still missing". It is distinct from the datasheet extraction cache, which answers "what does this
datasheet say" at whole-file granularity.

Entry point: `scripts/component_facts.py`. Run `component_facts.py schema` for the live vocabularies.

---

## Store: `component_fact_store.v1`

One document per exact MPN, owned by the global component library.

| Key | Type | Description |
|-----|------|-------------|
| `schema_version` | string | `"component_fact_store.v1"` |
| `mpn` | string | Exact manufacturer part number |
| `updated_at` | string | ISO 8601 UTC |
| `facts` | array | Active facts, sorted by `fact_id` |
| `page_hints` | object | `source_hash` → array of page hints |
| `history` | array | Superseded and revoked facts, capped at `MAX_HISTORY_ENTRIES` (200) |

---

## `facts[]`

| Field | Type | Nullable | Description |
|-------|------|----------|-------------|
| `fact_id` | string | derived | `fact.<16 hex>` computed from mpn + subject + predicate + conditions (store-owned) |
| `subject` | object | no | `{kind, ref}` — what the fact is about |
| `predicate` | string | no | Relation type; see below |
| `object` | object | yes | Predicate-specific payload; required and non-empty when `status` is `known` |
| `conditions` | array | no | Sorted, deduplicated usage conditions; `[]` means unconditional |
| `guidance_strength` | string | no | `must` / `recommended` / `preferred` |
| `status` | string | no | `known` / `needs_confirmation` / `not_applicable` |
| `confidence` | string | no | `high` / `medium` / `low` / `unknown` |
| `fact_type` | string | no | `datasheet_fact` / `file_fact` / `user_fact` |
| `provenance` | object | no | See below |
| `field_version` | int | no | Schema version of this predicate's payload at write time |
| `recorded_at` | string | no | ISO 8601 UTC |
| `recorded_by` | string | yes | Skill or actor that recorded it |
| `verification` | object | no | `{count, last_verified_at, last_verified_source_hash}`; reset whenever the claim changes |
| `revoked` | bool | no | Always `false` in `facts`; `true` only in `history` |
| `revoked_reason` | string | yes | Required when revoking |
| `superseded_by` | string | yes | Set in `history` when a newer record replaced this one |

### `subject.kind` values

| Value | `ref` example |
|-------|---------------|
| `pin` | `"IO0"`, `"3"` |
| `pin_group` | `"VDD3P3"` |
| `rail` | `"3V3"` |
| `interface` | `"usb_otg"` |
| `device` | `"device"` |

### `predicate` values and payload shape

Each predicate carries an independent schema version in `PREDICATE_VERSIONS`. Bumping one stales only
the facts using it; the rest of the accumulated store stays fresh. Never bump every predicate at once.

| Predicate | `object` shape | Required when `known` |
|-----------|----------------|-----------------------|
| `requires_external` | `{component, value, tolerance, notes}` | `component` |
| `decoupling` | `{value, return_net, quantity, dielectric, per_pin}` | `value`, `return_net` |
| `pull` | `{direction, net, value_ohm, reason}` | `direction`, `net` |
| `strap_state` | `{level, sampled_at, prohibited_states}` | `level` |
| `unused_disposition` | `{disposition, reason}` | `disposition` |
| `peripheral_requirement` | `{peripheral, requirement}` | `peripheral`, `requirement` |
| `rail_requirement` | `{voltage_v, tolerance_pct, current_ma}` | `voltage_v` |
| `thermal_or_mechanical` | `{requirement, notes}` | `requirement` |
| `network` | `{nodes, edges, formula}` | `nodes`, `edges` |

Required keys are enforced at record time. Beyond them, add device-specific keys freely.

### `network` — multi-terminal structures

Use this for anything that is a subgraph rather than a single-pin constraint: feedback dividers,
crystal load capacitors, USB series termination plus ESD. Recording those as flat
`requires_external` prose loses the structure.

```json
{
  "nodes": [
    {"id": "VOUT", "kind": "device_pin", "ref": "VOUT"},
    {"id": "FB",   "kind": "device_pin", "ref": "FB"},
    {"id": "GND",  "kind": "rail",       "ref": "GND"}
  ],
  "edges": [
    {"from": "VOUT", "to": "FB",  "element": "resistor", "role": "divider_top",
     "value_source": "design_calculated"},
    {"from": "FB",   "to": "GND", "element": "resistor", "role": "divider_bottom",
     "value_source": "design_calculated"}
  ],
  "formula": "Vout = 0.595 * (1 + R_top / R_bottom)"
}
```

`node.kind` is one of `device_pin`, `rail`, `passive`, `junction`. Node ids must be unique and every
edge endpoint must name an existing node.

**Record concrete values** (Rd = 5.1 kΩ on a USB-C CC pin, 100 nF per supply pin). Never store an
*unconditional* value that only holds at one operating point (a TPS61023 divider of 1M/845k is
right for 5 V out and wrong for 3.3 V).

| `value_source` | Meaning | `value` |
|----------------|---------|---------|
| `datasheet_fixed` | Fixed by the part or by a spec; depends on nothing | Required |
| `design_calculated` | Depends on the target operating point | Allowed **when the fact declares the `conditions` it was sized for**; otherwise omit it and give `formula` |

So the three normal shapes are:

1. **Universal value** — `datasheet_fixed`, value stored, no conditions needed.
2. **Datasheet's example values for an operating point** — `datasheet_fixed`, value stored,
   `conditions: ["vout_5v0"]`. You are copying the row of the datasheet table that matches your
   target, not calculating anything.
3. **Datasheet gives only a formula** — `design_calculated` with `formula` and no value, or with a
   value once you tag the conditions you sized it for so the next design at that operating point
   can reuse it.

Because conditions are part of a fact's identity, the same divider at 5 V and at 3.3 V coexists as
two facts rather than overwriting each other.

Switches, buttons, and connectors are not chip facts and do not belong here: whether to add a button
to force a strapping pin is a design decision (a `condition` on the query), not a property of the
part.

### `provenance`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `source_hash` | string | for `datasheet_fact` + `known` | `sha256:<64 hex>` of the source document |
| `evidence` | string | for `datasheet_fact` + `known` | Quoted or paraphrased source text |
| `source_document_type` | string | no | `datasheet`, `hardware_design_guide`, `app_note`, … |
| `revision` | string | no | Document revision |
| `pdf_page` | int | no | 1-based page number |
| `page_label` | string | no | Page label as printed |
| `section` | string | no | Section heading |

A `datasheet_fact` with `status: known` and no locatable source is rejected at record time.

`file_fact` and `user_fact` may omit datasheet provenance, and are never subject to the source-hash
downgrade below.

---

## `page_hints`

Keyed by `source_hash`. Acceleration only — hints carry no `guidance_strength` and no provenance,
and never enter an evidence chain.

| Field | Type | Description |
|-------|------|-------------|
| `topic` | string | See `PAGE_HINT_TOPICS` |
| `pages` | array[int] | 1-based page numbers, sorted and deduplicated |
| `conditions` | array | Same subset rule as facts |
| `recorded_at` | string | ISO 8601 UTC |
| `hit_count` | int | Times this topic/condition pair has been recorded |

A revised datasheet has a different hash and therefore no hints; reading falls back to
the page selection in `field-extraction-guide.md`. A wrong hint costs wasted pages, nothing more.

---

## Query: `component_fact_query.v1`

`component_facts.py query` classifies everything the store holds for the MPN.

| Key | Description |
|-----|-------------|
| `reuse_mode` | `hit` (facts, nothing withheld or missing) / `partial` / `miss` |
| `facts` | Applicable, current, source-matched, non-conflicting |
| `needs_confirmation` | Held facts, each with a `hold_reason` |
| `stale` | Predicate schema moved on; each with a `stale_reason`. Must be re-extracted |
| `conflicts` | Equally specific facts that disagree; never auto-resolved |
| `overridden` | Facts beaten by a more specific applicable condition set |
| `gaps` | Requested predicates with no answer — the signal to go read the PDF |
| `unlocked_by_conditions` | Conditions that exist in the store but were not declared |
| `page_hints` | Reading acceleration for `current_source_hash` |
| `unverified` | `fact_id`s never independently re-observed since being recorded |
| `reverification_targets` | Least-audited facts with their `pdf_page`, for free re-checking while the PDF is open |
| `evidence_eligible` | Whether these facts may be consumed as generation evidence |
| `advisory_only_reason` | Set when `evidence_eligible` is false |

### `hold_reason` values

| Value | Meaning |
|-------|---------|
| `recorded_as_needs_confirmation` | The fact declared itself unconfirmed at record time |
| `provenance_incomplete` | A `datasheet_fact` with no recorded `source_hash` |
| `source_hash_mismatch` | Recorded against a different revision of the document |
| `conflicting_facts` | Contested by an equally specific fact |

A source-hash mismatch downgrades rather than drops: the part is the same, the document is not, so
the old fact remains the best available starting point but stops being self-certifying.

### Condition matching

A fact applies when `fact.conditions ⊆ declared_conditions`. Declaring extra conditions never
prevents a match. Among applicable facts on the same subject and predicate, the largest condition
set wins; ties with differing objects become conflicts, not a silent pick.

---

## Re-verification: `component_facts.py verify`

Fold a fresh reading of the datasheet back into the facts already held.

- `confirmed` — bumps `verification.count` and stamps `last_verified_at` /
  `last_verified_source_hash`.
- `contradicted` — revokes the fact immediately with `contradicted_on_reread: <reason>`, keeping
  `contradicting_evidence` and `contradicting_source_hash` in `history`. Record the corrected fact
  afterwards. `reason` is required; an unknown `fact_id` is an error, never a silent no-op.

---

## Trust model

`evidence_eligible` is `true` by default (`component_facts.evidence_eligible` in
`global-library.json`). Trust stops where the store cannot certify the answer:

- `conflicts` present — the store is reporting that it does not know;
- no `current_source_hash` declared — facts come back as reading hints only;
- `source_hash_mismatch` or a stale predicate — those facts never reach `facts[]` at all;
- the config opt-out.

## Precedence over `application_circuit`

A fact wins; `application_circuit` is the fallback when no fact applies. `component_facts.py schema`
prints `APPLICATION_CIRCUIT_OVERLAP`, the map of `application_circuit` fields a fact can stand for.

---

## Store-owned fields

`fact_id`, `conditions`, `verification`, `revoked`, `revoked_reason`, and `superseded_by` belong to
the store. They are recomputed on every record and any caller-supplied value is discarded — omit
them when hand-writing a fact.

---

## CLI

```bash
python3 scripts/component_facts.py schema
python3 scripts/component_facts.py query --mpn <MPN> [--condition C]... [--predicate P]... [--source-hash sha256:...]
python3 scripts/component_facts.py record --mpn <MPN> --facts facts.json --actor <who>
python3 scripts/component_facts.py verify --mpn <MPN> --source-hash sha256:... [--confirmed fact.xxx]... [--contradicted contradictions.json] --actor <who>
python3 scripts/component_facts.py revoke --mpn <MPN> --fact-id fact.xxx --reason "..." --actor <who>
python3 scripts/component_facts.py hints --mpn <MPN> --source-hash sha256:... --hints hints.json
python3 scripts/component_facts.py list --mpn <MPN>
```

`--facts` and `--hints` accept a file path or `-` for stdin. A batch is validated as a whole and
rejected entirely if any record is malformed, so a partial write can never leave the store in a
state nobody intended.

`field_version` may not exceed the predicate's known version.
