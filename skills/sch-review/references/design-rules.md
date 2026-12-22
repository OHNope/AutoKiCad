# Design Rules

`collect` judges the schematic by the rule files shipped with kicad-auto: per component, conditions
its datasheet states, each with page and quote. The report is `design_rules` in the core evidence;
`design_rules.coverage.without_rules` names the parts no rule file covers. They are unjudged, not
passed. An open item whose id has `*` for a rule stands for a whole rule file: its `says` lists every
condition, and `why` says what kept the part from being read.

| Section | Meaning | What to do |
| --- | --- | --- |
| `violations` | a `must` rule does not hold; blocks | fix the drawing, or record the user's exception |
| `questions` | a `must` rule fails unless the design intends otherwise; blocks | answer the mode |
| `open_items` | a `must` rule the program could not judge | the semantic review settles each one |
| `recommendations` | a recommended condition does not hold | report it; it never blocks |
| `no_such_pin` | `must` rules dropped because the part has no such pin, with the pin | nothing, unless the part does have it under another name |
| `excepted` | a violation or open item the user accepted | nothing |

An ERC violation on the same pin is named in the review item, but each is closed on its own: an ERC
waiver does not except the rule.

## Recording Answers

Answers live in `schematic-rule-answers.json` in the project root and are committed with the design:

```json
{
  "schema_version": "schematic_rule_answers.v1",
  "modes": [{"file": "", "mode": "", "answer": true, "source": "user", "statement": "",
             "components": {"<component key>": "<binding>"}}],
  "exceptions": [{"file": "", "rule": "", "source": "user", "statement": "",
                  "components": {"<component key>": "<binding>"}}],
  "parts": [{"lib_id": "", "class": "resistor", "basis": ""}]
}
```

- Copy `file`, `mode`/`rule`, the component key and `binding` from the report. A question's
  `components` lists them; a violation or open item carries `component` and `binding`.
- `modes`: answer the question the report prints. `source` is `user` with the user's words in
  `statement`, or the project-relative path of a text file (requirements, README) that contains
  `statement` verbatim. Without either, ask the user; never answer from inference.
- `exceptions`: only the user excepts a `must` rule. Quote their words; never propose the exception
  as the default. An open item takes one too, when the user rejects the reviewer's verdict.
- `parts`: what a non-standard symbol is. The classes are `active`, `battery`, `capacitor`,
  `connector`, `crystal`, `diode`, `ferrite`, `fuse`, `inductor`, `jumper_closed`, `jumper_open`,
  `net_tie`, `passive_network`, `resistor`, `sounder`, `switch` and `thermistor`; `active` is any
  part that drives or senses its pins, and any module with parts of its own (a USB-C breakout is
  not a `connector`). Decide from the symbol's pins, footprint, value and datasheet, and say in
  `basis` what shows it. Classify every symbol of `unclassified_symbols` before the semantic
  review: each keeps a rule open.

Run `collect` again after writing the file. A binding covers the part, what the rule checks, the
nets at its pins and the values of the parts there: when one changes, the answer is listed under
`answers.stale`, no longer counts, and the question is open again.

PCB generation judges the schematic again by the rules and answers current at that time. A rule
file added since the review can therefore block a schematic that passed, by a violation or a
question; review it again. A new open item does not block there: the gate lists it under
`schematic_design_rules.unreviewed_items`, and you report it.
