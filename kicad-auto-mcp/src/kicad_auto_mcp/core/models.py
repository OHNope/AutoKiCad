from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema


SHA256_REF_PATTERN = r"^sha256:[0-9a-f]{64}$"


# Bounds shared by tool signatures, published in their input schemas rather than checked only
# at call time.
ReadProfile = Literal["summary", "scoped", "full"]
SliceMaxItems = Annotated[int, Field(ge=1, le=500)]
MaxFailureItems = Annotated[int, Field(ge=0, le=20)]
MaxReturned = Annotated[int, Field(ge=0, le=100)]
# Sections of a bounded schematic slice.
SliceSection = Literal["symbols", "power_symbols", "wires", "labels", "junctions", "no_connects",
                       "texts", "rectangles", "groups", "pins", "nets", "violations"]


class ContractModel(BaseModel):
    """Strict public input model used to generate closed MCP JSON Schemas."""

    model_config = ConfigDict(extra="forbid")


class PinLocator(ContractModel):
    reference: str = Field(min_length=1, description="Schematic symbol reference, for example U1.")
    pin_number: str = Field(min_length=1, description="Canonical KiCad pin number.")
    unit: int | None = Field(default=None, ge=1, description="Optional multi-unit symbol unit.")


class WireLocator(ContractModel):
    start: list[float] = Field(
        min_length=2, max_length=2, description="Wire start coordinate [x_mm, y_mm].",
    )
    end: list[float] = Field(
        min_length=2, max_length=2, description="Wire end coordinate [x_mm, y_mm].",
    )


class PinAnchor(ContractModel):
    kind: Literal["pin"]
    schematic_path: str = Field(
        min_length=1, description="Absolute path of the schematic that owns the pin.",
    )
    locator: PinLocator
    uuid: str | None = Field(default=None, description="Stable pin UUID when KiCad exposes one.")
    alias: str | None = Field(
        default=None, description="Compact model alias such as U1.3; resolved against the snapshot."
    )
    fingerprint: str | None = Field(
        default=None, pattern=SHA256_REF_PATTERN,
        description="Optional immutable locator fingerprint in canonical sha256:<64 hex> form.",
    )
    sheet_path: str = "/"


class WireAnchor(ContractModel):
    kind: Literal["wire"]
    schematic_path: str = Field(
        min_length=1, description="Absolute path of the schematic that owns the wire.",
    )
    locator: WireLocator
    uuid: str | None = Field(
        default=None, description="Optional legacy UUID; locator/alias is resolved uniquely by the backend."
    )
    alias: str | None = Field(
        default=None, description="Compact model alias such as wire:1; resolved against the snapshot."
    )
    fingerprint: str | None = Field(
        default=None, pattern=SHA256_REF_PATTERN,
        description="Optional immutable locator fingerprint in canonical sha256:<64 hex> form.",
    )
    sheet_path: str = "/"


LabelAnchor = Annotated[PinAnchor | WireAnchor, Field(discriminator="kind")]


class BaseNetLabelRequest(ContractModel):
    text: str = Field(min_length=1, description="Net label text.")
    label_type: Literal["label", "global_label", "hierarchical_label"] = "label"
    stub_grid_steps: int = Field(
        default=2, ge=1, le=16,
        description="Preferred 1.27 mm grid-step length for a new pin stub.",
    )


class PinNetLabelRequest(BaseNetLabelRequest):
    anchor: PinAnchor
    endpoint: None = Field(default=None, description="Pin anchors do not accept an endpoint.")


class WireNetLabelRequest(BaseNetLabelRequest):
    anchor: WireAnchor
    endpoint: Literal["start", "end"] = Field(
        description="Exact wire endpoint that receives the label.",
    )


NetLabelRequest = PinNetLabelRequest | WireNetLabelRequest


class SchematicSliceQuery(ContractModel):
    """One bounded selector used by the batch schematic evidence read."""

    references: list[str] = Field(
        default_factory=list,
        description="Symbol references whose connected objects should be returned.",
    )
    nets: list[str] = Field(
        default_factory=list,
        description="Net names whose connected objects should be returned.",
    )
    kinds: list[str] = Field(
        default_factory=list,
        description="Object kinds to include, for example symbols, wires or labels.",
    )
    violations: list[str] = Field(
        default_factory=list,
        description="ERC rule IDs or codes to include.",
    )
    object_kinds: list[SliceSection] = Field(
        default_factory=list,
        description="Return only these sections; empty returns every section.",
    )
    max_items: int = Field(
        default=100, ge=1, le=500,
        description="Maximum number of returned objects for this slice.",
    )


class PowerFlagSourcePin(ContractModel):
    reference: str = Field(min_length=1, description="External source symbol reference.")
    pin: str = Field(min_length=1, description="External source pin number.")


class PowerFlagSourceMcpRef(ContractModel):
    mcp_ref: PinAnchor


PowerFlagSource = PowerFlagSourcePin | PowerFlagSourceMcpRef


class PowerFlagIntent(ContractModel):
    rail: str = Field(min_length=1, description="Rail name that the PWR_FLAG will drive.")
    reason: str = Field(
        min_length=1, description="Design-specific justification for adding the PWR_FLAG.",
    )
    source_kind: Literal["external_supply", "passive_conversion_output"] = Field(
        description="external_supply: the rail enters from off-board. "
                    "passive_conversion_output: a converter or switch drives the rail only "
                    "through a passive part (inductor, MOSFET channel) whose other pin sits on "
                    "a net with a real power_out pin; KiCad ERC cannot see through it.",
    )
    source_objects: list[PowerFlagSource] = Field(
        min_length=1,
        description="Pins on the declared rail that introduce the supply: the connector pin "
                    "for external_supply, the bridging part's rail-side pin for "
                    "passive_conversion_output.",
    )


class FootprintIntent(ContractModel):
    """Every selector the footprint resolver reads, with its exact matching rule.

    Name selectors (`exact_mpn`, `package_family`, `manufacturer_package_code`,
    `approximate_name`) are matched as ordered token subsequences of the footprint library ID:
    `USB_C_Receptacle_16P` matches
    `Connector_USB:USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal`, and `0603` matches
    `Resistor_SMD:R_0603_1608Metric`. They select which footprints are opened at all, so an intent
    that carries none of them (and whose symbol has no default Footprint property) resolves nothing
    and reports `intent_has_no_package_selector`.
    """

    exact_mpn: str | None = Field(
        default=None,
        description="Manufacturer part number. Also keys the reusable global symbol/footprint "
                    "binding. Absent or unmatched, package selectors are used instead.",
    )
    package_family: str | None = Field(
        default=None,
        description="Package name fragment, matched as ordered tokens against the footprint "
                    "library ID: '0603', 'SOT-23', 'QFN-32_5x5mm', 'USB_C_Receptacle_16P'. "
                    "Not an enum, and not required to be the full footprint name.",
    )
    manufacturer_package_code: str | None = Field(
        default=None, description="Vendor package code, matched like package_family.",
    )
    approximate_name: str | None = Field(
        default=None, description="Approximate footprint name, matched like package_family.",
    )
    candidate_lib_ids: list[str] | None = Field(
        default=None,
        description="Restrict resolution to these exact footprint library IDs. Use when the "
                    "package is already known; it replaces name selectors rather than adding "
                    "to them.",
    )
    component_category: str | None = Field(
        default=None,
        description="Component class used to reject cross-class libraries and to prefer the "
                    "matching library: resistor, capacitor, inductor, fuse, diode, led. "
                    "Single-letter aliases r/c/l/f/d are accepted. Inferred from a Device: "
                    "symbol when omitted.",
    )
    category: str | None = Field(default=None, description="Alias of component_category.")
    library: str | list[str] | None = Field(
        default=None,
        description="Restrict candidates to these footprint library nicknames, "
                    "for example 'Resistor_SMD'.",
    )
    allowed_libraries: list[str] | None = Field(default=None, description="Alias of library.")
    footprint_libraries: list[str] | None = Field(default=None, description="Alias of library.")
    footprint_library: str | None = Field(default=None, description="Alias of library.")
    pad_count: int | None = Field(
        default=None, ge=1, description="Exact number of footprint pads required.",
    )
    pin_count: int | None = Field(default=None, ge=1, description="Alias of pad_count.")
    pitch_mm: float | None = Field(
        default=None, gt=0, description="Pad pitch in millimetres; matched within 0.02 mm.",
    )
    body_size_mm: list[float] | dict[str, float] | None = Field(
        default=None,
        description="Body size in millimetres as [x, y] or {'x': .., 'y': ..}; matched within "
                    "0.25 mm in either orientation.",
    )
    body_size: list[float] | dict[str, float] | None = Field(
        default=None, description="Alias of body_size_mm.",
    )
    exposed_pad: bool | None = Field(
        default=None,
        description="Require (true) or forbid (false) a thermal/exposed pad. Omit to accept both.",
    )
    allowed_unconnected_pad_numbers: list[str] | None = Field(
        default=None,
        description="Footprint pads permitted to have no matching symbol pin; part of the "
                    "pin-pad contract and of the resolution receipt identity.",
    )
    datasheet_evidence_hash: str | None = Field(
        default=None,
        pattern=SHA256_REF_PATTERN,
        description="Evidence hash bound into the resolution receipt. Without it a resolved "
                    "exact-MPN candidate reports receipt_error=datasheet_evidence_hash_required; "
                    "a generic part (no exact_mpn) gets the generic-part evidence marker.",
    )
    exclude_global_origin_prefixes: list[str] | None = Field(
        default=None,
        description="Directories whose published global symbol/footprint resources this "
                    "lookup ignores (e.g. an abandoned project), matched by whole path "
                    "components. Skips the global_hit only; nothing is retired.",
    )


class FootprintResolutionRequest(ContractModel):
    """One component in a `resolve_footprints_batch` call.

    If the symbol's Footprint property is empty, put a recognized package selector in ``intent``;
    otherwise use ``resolve_footprint_candidates`` with explicit candidate library IDs instead of
    repeatedly submitting an unqualified batch row.
    """

    symbol_lib_id: str = Field(
        min_length=1, description="Table-resolvable symbol library ID, for example 'Device:R'.",
    )
    intent: FootprintIntent = Field(
        default_factory=lambda: FootprintIntent(),
        description="Selectors and hard filters for this component.",
    )
    component_id: str | None = Field(
        default=None,
        description="Identifier echoed back on the result row; defaults to reference, "
                    "then to the list index.",
    )
    reference: str | None = Field(
        default=None, description="Schematic reference used as component_id when it is absent.",
    )
    datasheet_evidence_hash: str | None = Field(
        default=None, pattern=SHA256_REF_PATTERN,
        description="Overrides intent.datasheet_evidence_hash for this component.",
    )


class SchematicSymbolPlacementIntent(ContractModel):
    """Coordinate-free semantic placement for one initial schematic symbol."""

    block_id: str = Field(
        min_length=1,
        description="Stable functional-block identifier shared by symbols placed together.",
    )
    row: int = Field(
        ge=0,
        description="Zero-based semantic sheet row for the functional block.",
    )
    order: int = Field(
        ge=0,
        description="Zero-based functional-block order within the semantic row.",
    )
    member_order: int = Field(
        ge=0,
        description="Zero-based symbol order within the functional block.",
    )
    flow: Literal["left_to_right", "top_to_bottom"] = Field(
        default="left_to_right",
        description="Direction used to arrange members of the functional block.",
    )


class BatchSchematicSymbol(ContractModel):
    """One physical symbol request for deterministic, coordinate-free batch placement."""

    lib_id: str = Field(
        min_length=1,
        description="Exact table-resolvable KiCad symbol library ID, for example Device:R.",
    )
    reference: str = Field(
        min_length=1,
        description="Unique schematic reference, for example R1 or U1.",
    )
    placement_intent: SchematicSymbolPlacementIntent
    value: str | None = Field(
        default=None,
        description="Optional Value field override; the library default is used when omitted.",
    )
    exact_mpn: str | None = Field(
        default=None,
        min_length=1,
        description=("Exact MPN of footprint_resolution_id; must equal the receipt's exact_mpn. "
                     "Omit for generic parts (test pads, solder jumpers). Value is never read as an MPN."),
    )
    footprint: str = Field(
        default="",
        description="Exact table-resolvable footprint library ID; required for physical symbols.",
    )
    properties: dict[str, str] = Field(
        default_factory=dict,
        description="Additional hidden symbol property values keyed by property name.",
    )
    unit: int = Field(default=1, ge=1, description="KiCad symbol unit number.")
    angle: Literal[0, 90, 180, 270] = Field(
        default=0,
        description="Orthogonal symbol rotation chosen before deterministic layout.",
    )
    footprint_resolution_id: str | None = Field(
        default=None,
        description="Opaque project-scoped receipt returned by footprint resolution.",
    )
    datasheet_evidence_hash: str | None = Field(
        default=None,
        pattern=SHA256_REF_PATTERN,
        min_length=1,
        description="Datasheet evidence hash required with footprint_resolution_id.",
    )
    locked_exact_footprint: bool = Field(
        default=False,
        description="Use an explicitly locked exact footprint instead of a resolution receipt.",
    )


class SchematicReadScope(ContractModel):
    """One explicit selector for a bounded schematic read."""

    kind: Literal["reference", "net", "block", "violation"] = Field(
        description="Scope selector kind. Reference, net, block and violation are supported.",
    )
    value: str = Field(
        min_length=1,
        description="Exact reference/net/block identifier or ERC rule/violation identifier.",
    )


class AddSymbolEdit(ContractModel):
    kind: Literal["add_symbol"]
    lib_id: str = Field(min_length=1, description="Exact KiCad symbol library ID.")
    reference: str = Field(min_length=1, description="Unique schematic reference.")
    position: list[float] | None = Field(
        default=None, min_length=2, max_length=2, description="Symbol origin [x_mm, y_mm].",
    )
    value: str | None = None
    exact_mpn: str | None = Field(
        default=None,
        min_length=1,
        description=("Exact MPN of footprint_resolution_id; must equal the receipt's exact_mpn. "
                     "Omit for generic parts (test pads, solder jumpers). Value is never read as an MPN."),
    )
    footprint: str = ""
    properties: dict[str, str] = Field(default_factory=dict)
    unit: int = Field(default=1, ge=1)
    angle: float = 0
    footprint_resolution_id: str | None = None
    datasheet_evidence_hash: str | None = Field(default=None, pattern=SHA256_REF_PATTERN)
    locked_exact_footprint: bool = False
    power_flag_intent: dict[str, Any] | None = None


class AddLabelEdit(ContractModel):
    kind: Literal["add_label"]
    text: str = Field(min_length=1)
    position: list[float] | None = Field(default=None, min_length=2, max_length=2)
    angle: float = 0
    label_type: Literal["label", "global_label", "hierarchical_label"] = "label"
    pin_mcp_ref: dict[str, Any] | None = None


class AddPowerSymbolEdit(ContractModel):
    kind: Literal["add_power_symbol"]
    rail: str = Field(min_length=1, description="Standard power rail, for example GND or +3V3.")
    reference: str | None = None
    position: list[float] | None = Field(default=None, min_length=2, max_length=2)
    anchor: dict[str, Any] | None = None


class AddNoConnectEdit(ContractModel):
    kind: Literal["add_no_connect"]
    position: list[float] | None = Field(default=None, min_length=2, max_length=2)
    pin_mcp_ref: dict[str, Any] | None = None


SchematicEditOperation = Annotated[
    AddSymbolEdit | AddLabelEdit | AddPowerSymbolEdit | AddNoConnectEdit,
    Field(discriminator="kind"),
]


def _inline_local_json_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline local model refs for MCP clients that do not expand ``$defs`` in array items."""
    definitions = schema.get("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            reference = node.get("$ref")
            if len(node) == 1 and isinstance(reference, str) and reference.startswith("#/$defs/"):
                name = reference.rsplit("/", 1)[-1]
                return inline(definitions[name])
            return {key: inline(value) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


BatchSchematicSymbols = Annotated[
    list[BatchSchematicSymbol],
    WithJsonSchema({
        "type": "array",
        "items": _inline_local_json_schema_refs(BatchSchematicSymbol.model_json_schema()),
    }),
]


PreferenceScalar = str | float | bool


class ComponentPreferenceNeed(ContractModel):
    """One component the design needs, stated before a part is chosen."""

    category: str = Field(min_length=1, description="Controlled category, e.g. ldo, capacitor.")
    attributes: dict[str, PreferenceScalar] = Field(
        default_factory=dict,
        description="Passives: value (F/ohm/H), package, voltage_min_v, tolerance_max_pct.",
    )
    tags: list[str] = Field(default_factory=list, description="Conditions such as low_noise.")
    proposed_mpn: str | None = Field(default=None, description="MPN to check against the tables.")
    need_id: str | None = Field(default=None, description="Echoed on the result.")


class ComponentPreferencePart(ContractModel):
    mpn: str | None = None
    manufacturer: str | None = None
    symbol_lib_id: str | None = None
    footprint_lib_id: str | None = None
    vendor_parts: dict[str, str] | None = Field(default=None, description='e.g. {"jlcpcb": "C6186"}')


class ComponentPreferenceEntry(ContractModel):
    level: Literal["must", "prefer", "avoid"] = "prefer"
    category: str = Field(min_length=1)
    match: dict[str, PreferenceScalar] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    parts: list[ComponentPreferencePart] = Field(min_length=1, description="Ordered alternatives.")
    source: Literal["user_request", "user_confirmed", "organization_default"]
    statement: str | None = Field(default=None, description="User's words; required for user_request.")
    reason: str | None = None


class ComponentPreferenceOperation(ContractModel):
    op: Literal["add", "replace", "remove", "promote"]
    id: str | None = Field(default=None, description="Entry to replace, remove or promote.")
    entry: ComponentPreferenceEntry | None = Field(default=None, description="add, replace.")


class GenerationArtifactBinding(ContractModel):
    kind: str = Field(min_length=1, description="Artifact kind required by the active phase.")
    path: str = Field(min_length=1, description="Path to the immutable artifact file.")
    sha256: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        description=(
            "Optional caller-known SHA-256 binding. The server computes and binds the current "
            "file hash when omitted."
        ),
    )


class FootprintAssignmentRow(ContractModel):
    """One placed symbol's library contract for build_footprint_assignment."""

    reference: str = Field(min_length=1, description="Annotated reference, e.g. U1.")
    symbol_lib_id: str = Field(min_length=1)
    footprint_lib_id: str = Field(min_length=1)
    exact_mpn: str | None = Field(default=None, description="null for a generic part.")
    resolution_id: str | None = Field(
        default=None, description="From resolve_footprints_batch or create_footprint_resolution_receipt.",
    )
    locked_exact_footprint: bool = Field(
        default=False, description="Instead of resolution_id: validate and receipt this exact footprint.",
    )
    datasheet_evidence_hash: str | None = Field(
        default=None, pattern=SHA256_REF_PATTERN,
        description="Required with exact_mpn. Omit for a generic row: the generic-part evidence "
                    "marker is used, as resolve_footprints_batch does.",
    )
    variant_status: Literal["exact", "generic", "ambiguous", "conflict", "mismatch", "unknown"] = Field(
        description="exact needs exact_mpn; generic is for rows without one.",
    )
    core_device: bool = False
    selection_reason: str | None = None
    allowed_unconnected_pad_numbers: list[str] | None = Field(
        default=None, description="locked_exact_footprint rows only.",
    )


class RequiredPinLocator(ContractModel):
    reference: str = Field(min_length=1, description="Schematic symbol reference.")
    pin_number: str = Field(min_length=1, description="Canonical KiCad pin number.")


class CanonicalRequiredPinRef(ContractModel):
    """Pin protected from bulk NC insertion and required to have positive connection evidence."""

    kind: Literal["pin"]
    schematic_path: str = Field(
        min_length=1, description="Absolute path of the schematic that owns the required pin.",
    )
    locator: RequiredPinLocator
    uuid: str | None = None
    fingerprint: str | None = Field(default=None, pattern=SHA256_REF_PATTERN)
    sheet_path: str = "/"


class FlatRequiredPinRef(ContractModel):
    reference: str = Field(min_length=1, description="Schematic symbol reference.")
    pin: str = Field(min_length=1, description="Required KiCad pin number or unique pin name.")


class FlatRequiredPinNumberRef(ContractModel):
    reference: str = Field(min_length=1, description="Schematic symbol reference.")
    pin_number: str = Field(min_length=1, description="Canonical required KiCad pin number.")


RequiredPinRef = CanonicalRequiredPinRef | FlatRequiredPinRef | FlatRequiredPinNumberRef


class NoConnectsErcFix(ContractModel):
    kind: Literal["no_connects"]
    required_pins: list[RequiredPinRef] = Field(
        default_factory=list,
        description="Pins that must remain connected and must never receive NC markers.",
    )
    references: list[str] | None = Field(
        default=None,
        description="Optional symbol-reference scope for unused-pin analysis.",
    )


class SymbolReferenceLocator(ContractModel):
    reference: str = Field(min_length=1, description="Schematic symbol reference.")


class IsolatedPowerSymbolTarget(ContractModel):
    kind: Literal["symbol"]
    uuid: str = Field(min_length=1, description="Stable UUID of the isolated power symbol.")
    schematic_path: str | None = Field(
        default=None, description="Optional owning schematic path from the source mcp_ref.",
    )
    sheet_path: str = "/"
    locator: SymbolReferenceLocator | None = Field(
        default=None, description="Optional locator copied from the source mcp_ref.",
    )
    fingerprint: str | None = Field(
        default=None, pattern=SHA256_REF_PATTERN,
        description="Optional fingerprint copied from the source mcp_ref.",
    )


class DeleteIsolatedPowerSymbolsErcFix(ContractModel):
    kind: Literal["delete_isolated_power_symbols"]
    targets: list[IsolatedPowerSymbolTarget] = Field(
        min_length=1,
        description="UUID-backed standard power-symbol references proven to be isolated.",
    )


class AnchoredPowerFlagRepair(ContractModel):
    intent: PowerFlagIntent
    anchor: PinAnchor
    reference: str | None = Field(
        default=None, description="Optional explicit #FLG reference; generated when omitted.",
    )


class PowerFlagsErcFix(ContractModel):
    kind: Literal["pwr_flags"]
    flags: list[AnchoredPowerFlagRepair] = Field(
        min_length=1,
        description="Terminal-bound PWR_FLAG repairs with explicit external-supply intent.",
    )


SafeErcFix = Annotated[
    NoConnectsErcFix | DeleteIsolatedPowerSymbolsErcFix | PowerFlagsErcFix,
    Field(discriminator="kind"),
]


class ObjectRef(BaseModel):
    kind: Literal["symbol", "pin", "wire", "label", "junction", "no_connect", "field", "text", "rectangle"]
    schematic_path: str
    sheet_path: str = "/"
    uuid: str | None = None
    locator: dict[str, Any]
    fingerprint: str = Field(pattern=SHA256_REF_PATTERN)


class PatchOperation(BaseModel):
    op: str
    target: ObjectRef | dict[str, Any] | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


class PatchPlan(BaseModel):
    operations: list[PatchOperation]
    preserve_topology: bool = False
    required_checks: list[str] = Field(default_factory=lambda: ["parse", "netlist", "erc"])


class PresentationTransactionBody(BaseModel):
    model_config = ConfigDict(extra="allow")

    operations: list[dict[str, Any]]


class CompiledPresentationTransaction(BaseModel):
    """``compile_semantic_presentation_transaction`` result; ``transaction`` is always present.

    An empty ``transaction.operations`` means the sheet already matches the semantic groups.
    """

    model_config = ConfigDict(extra="allow")

    success: bool
    transaction: PresentationTransactionBody
    plan_id: str | None = None


class WriteResult(BaseModel):
    success: bool
    dry_run: bool
    changed: bool = False
    plan: PatchPlan | None = None
    changed_refs: list[ObjectRef] = Field(default_factory=list)
    expected_snapshot_sha256: str | None = None
    before_snapshot_sha256: str | None = None
    after_snapshot_sha256: str | None = None
    request_id: str | None = None
    operation_id: str | None = None
    before_topology_fingerprint: str | None = None
    after_topology_fingerprint: str | None = None
    topology_match: bool | None = None
    rolled_back: bool = False
    checks: dict[str, Any] = Field(default_factory=dict)
    layout_receipt: dict[str, Any] | None = None
    blocked_items: list[dict[str, Any]] = Field(default_factory=list)
    batch_layout_report: dict[str, Any] | None = None
    error: str | None = None
    # Stable machine-readable diagnostics.  ``error`` remains the historical
    # compatibility spelling used by existing callers.
    error_code: str | None = None
    field_path: str | None = None
    expected: Any | None = None
    received: Any | None = None
    item_index: int | None = None
    valid_items: int | None = None
    invalid_items: list[int] = Field(default_factory=list)
    expected_snapshot: str | None = None
    current_snapshot: str | None = None
    rebase_possible: bool | None = None
    next_action: str | None = None
    message: str | None = None
    response_profile: Literal["compact", "summary", "full"] | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    plan_id: str | None = None
    artifact_id: str | None = None
    response_hash: str | None = None
