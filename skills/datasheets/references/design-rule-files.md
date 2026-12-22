# Design Rule Files

A rule file (`rules.v1`) says once what a part family or an interface needs, each condition with page
and quote. kicad-auto ships the files; sch-generation reads them before drawing, and sch-generation,
sch-review and PCB entry judge every schematic by them. A file names no project, net or reference.

`scripts/design_rules.py` (each command prints one JSON object):

```bash
python3 scripts/design_rules.py brief --part <MPN>... [--interface usb-c]...
python3 scripts/design_rules.py check --schematic <root .kicad_sch>
python3 scripts/design_rules.py validate --file <rules.json> [--pdf <cited.pdf>]...
```

- `brief` lists the conditions on parts not drawn yet: `rules` (judged later), `notes` (never judged,
  so meet them while drawing), `asks` (what only the designer knows). `without_rules` names parts no
  file covers: their conditions come from the datasheet alone.
- `check` judges a drawing and exits 1 while a violation or question blocks it. Its sections and the
  answers file are described in `../../sch-review/references/design-rules.md`.
- `validate` checks the form and looks up every quote in the page text of the global library. Give a
  cited PDF the library has no pages of with `--pdf`; its pages are cached there.

## Writing a File

Write one only when the user asks to add a part or interface to the shared rules. A rule judges every
later board with nobody looking at that board first, so it must hold for **every** correct design with
the part. Leave out, narrow, or condition a rule that is right only for most.

Save the draft as `design-rule-drafts/<id>.json` in the project and validate it. A draft judges
nothing. It takes effect when the kicad-auto repository accepts it into its rule files, after a replay on
finished boards and an independent check of its claims; tell the user it waits for that.

```json
{"id": "<family>",
 "match": {"regex": "...", "exclude": "...", "needs": ["VCC"]},
 "sources": [{"id": "ds", "sha256": "sha256:<hex>", "title": "..."}],
 "pins": {"VCC": ["VCC", "VDD", "V\\+"], "RESET": ["RESET", "R"]},
 "modes": {"<snake_case>": "a yes/no question to the designer"},
 "packages": [{"footprint": "SOT-23-6", "pins": {"1": "IO1"}, "basis": []}],
 "rules": [{"id": "reset-defined", "strength": "must", "applies": "regex", "when": [], "check": {},
            "says": "what is wrong and what happens",
            "basis": [{"source": "ds", "page": 9, "quote": "..."}]}],
 "notes": [{"applies": "regex", "says": "...", "basis": []}]}
```

- `match`: searched, ignoring case, in the part-number field, then the value, then the symbol name.
  Exclude parts whose names contain this one. `needs` are roles without which it is another part;
  `without` are pin names only a board that carries the part has (`5V`, `VBUS`). An
  interface has no `regex`: the pins in `needs` recognise it, with `"class": "connector"` when only a
  bare connector is meant.
- `pins`: role name to regexes that match a whole symbol pin name, ignoring case, with `~`, `{` and
  `}` removed. No name may match two roles.
- `optional`: roles some variants or packages have no pin for (a VBAT, a PDR_ON). Without such a pin a
  check about it does not apply: it is no alternative inside `any`, and an `all` that holds otherwise
  does not apply either, so give a role every part has its own rule. The report lists what was dropped
  under `no_such_pin`: a spelling you missed ends there.
- `packages`: only pin tables the documents print, one role per pin, NC pins included. `footprint`
  must not match another pinout of the family. Leave out packages of 30 pins or more.
- `applies`: regex on the same text as `match`, for variants.
- `when`: conditions that must all hold: a check, or `{"mode": "..."}` for what only the designer
  knows. The question is asked only when the check fails.
- `strength`: `must` for shall, must, required, an absolute maximum, or what the part cannot work
  without. Typical and reference-circuit values are `recommended`.
- `notes`: what a netlist cannot show (current capability, usual values, placement, assembly).
- `page` is the PDF page counted from 1, not the printed number; `quote` is consecutive text of it.

| Check | Holds when |
| --- | --- |
| `{"pin": P, "is": "ground"}` or `"supply"` | the pin is on such a net |
| `{"pin": P, "same_net": Q}`, `{"pin": P, "apart": Q}` | on one net with role Q, never on one net with it. Use these, not `is`, to forbid a tie |
| `{"pin": P, "volts": ["3", "3.6"]}` | the net name states a voltage in the range; unknown when it states none, so on a signal pin only `recommended` |
| `{"pin": P, "reaches": true}` | something other than capacitors and test points is on the net |
| `{"pin": P, "defined": true}` | a rail, a resistor or another part's pin sets the level; unknown when only a connector, a diode or a part marked not fitted is there |
| `{"pin": P, "pulled": "up"}` or `"down"`, optional `"ohms": [lo, hi]` | a resistor joins it to a supply or ground |
| `{"pin": P, "part_to": "capacitor", "to": "ground", "range": ["1e-7", null]}` | such a part joins it to `ground`, `supply` or a role; ohms or farads |
| `{"pin": P, "offboard": true}` | a connector pin is on the net |
| `{"all": []}`, `{"any": []}`, `{"not": {}}` | |

A role with several pins must hold at every pin; `"some": true` when one is enough. Ferrites,
inductors, fuses, zero-ohm resistors and closed jumpers count as wire. The program sees connections and
nominal values only.

Go through every supply, ground, enable, reset, boot, strapping, mode, address and reference pin of the
document: each gets a rule or a reason why none holds. For each rule think of three correct designs that
differ (pin unused, internal pull, driven by another chip, another supply, a cheaper variant) and make
sure none is reported.
