# Functional-Block Contracts

Contracts prevent omissions; they are not chip-specific circuit templates. Resolve every concrete
pin, value, and part from persisted evidence.

Once a block's passive values are decided, choose each passive's part through the component
preference tables before picking one freely: one `resolve_component_preferences` call per block
batch, with needs such as `{category: "capacitor", attributes: {value: 1e-7, package: "0402",
voltage_min_v: 16}}` (registry in [component-preferences.md](component-preferences.md)). The
evidence still decides the value; the table decides which part supplies it.

## Common fields

Each block records `block_id`, `kind`, member `object_ref_id`s, required roles/relations,
source refs, value provenance, generated nets, review hints, confidence, and deferred PCB checks.
For presentation, also record a human-readable title, preferred flow direction, local nets,
boundary-port nets, and optional preferred sheet region. Semantic membership is AI-selected;
coordinates and collision handling are deterministic layout concerns.

Persist frame/title object refs separately from member refs. A block remains valid when its frame
is deleted or refitted; the graphic rectangle never establishes membership. Within a block prefer
explicit local wires. Boundary ports enumerate only the nets intentionally exposed to other blocks.
Record the required-pin allowlist used before unused-pin closure and the resulting no-connect refs
and skips so review can detect stale closure after a contract or interface change.

## First-version contracts

### Power input and regulator

Require input source/connector, protection required by the selected reference design, regulator
input/output/ground/enable or feedback roles, required input/output capacitors, named rails, exact
part/package evidence, and value sources. Leave thermal/current-budget calculations to review
providers or user confirmation when unavailable.

### MCU or module minimum system

Require all documented power/ground domains, mandatory decoupling groups, reset/enable default
state, boot/strapping state, enabled clock/interface dependencies, unused-pin disposition, exact
symbol/MPN/footprint contract, and source/profile binding.

For modules and other core devices with datasheet PCB placement semantics, retain the exact-MPN
placement evidence and mechanical intent as semantic-analysis input. Do not infer physical PCB
placement from the symbol's sheet location and do not publish a parallel constraint from this
functional-block contract.

### Decoupling

Bind each capacitor group to a device, rail, and power-pin group. Record value, quantity, type/ESR
conditions, and source. Defer distance, loop area, layer, via, and return-path checks to PCB.
Create one `decoupling_service` relation per physical capacitor so later symbol-pin to footprint-pad
mapping remains unambiguous. A relation records the capacitor power/GND pins, served device power-pin
group, rail, provenance, evidence, confidence, constraint-profile ID, and all deferred PCB checks.
Multiple capacitors may share a `group_id`; do not collapse them into one anonymous capacitor group.

### Reset and boot

Require default state, pull direction/value source, manual control if requested, programming-mode
relation, and prohibited/conditional strap states from the device evidence.

### USB-C sink and native USB

Require declared role, VBUS path, CC1/CC2 sink configuration, D+/D- polarity and endpoint roles,
shield policy, native USB pins, ESD coverage when required, and explicit exclusions such as no PD
or Host. Defer routing/impedance/placement to PCB.

### ESD

Bind protected connector pins/nets to the protection device and ground path intent. Validate MPN,
channel count, working-voltage evidence, package/pad mapping, and coverage. Physical placement and
return geometry are PCB checks.

### Clock source

Bind the oscillator or crystal to the device it clocks. Record frequency and tolerance against the
endpoint's clock requirement, an active oscillator's supply, output level and enable default, and
for a crystal the load-capacitor values derived from its load capacitance. Placement next to the
clocked pins is a PCB check.

### Level translator

Bind each channel to its endpoints in both voltage domains and its direction. Record which supply
feeds each side, open-drain or push-pull behaviour, the rail and value of every pull-up, and the
default state while either side is unpowered. An enable or reset line that crosses domains through
a buffer belongs here, not in the reset/boot contract.

Generation may omit a contract only when the normalized requirements and selected parts make it
not applicable, with a recorded reason. Missing evidence is not `not_applicable`.
