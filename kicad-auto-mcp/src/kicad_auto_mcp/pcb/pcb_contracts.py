"""Closed public input contracts for allowlisted PCB patch operations."""

from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

from pydantic import ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from ..core.models import ContractModel


BoardOutlineSource = Literal[
    "existing_saved_edge_cuts",
    "project_mechanical_spec",
    "imported_enclosure_constraint",
    "user_confirmed_dimensions",
]


class PcbUuidTarget(ContractModel):
    """An exact footprint target: the KiCad UUID, or the human ``reference``.

    ``reference`` (e.g. ``U1``) is the model-facing alias emitted by the diagnostic
    tools; the backend resolves it to the footprint's KiCad UUID against the board
    before the native apply.  Exactly one of ``kicad_uuid`` / ``reference`` is
    required.
    """

    kicad_uuid: str | None = Field(default=None, min_length=1,
                                   description="Exact KiCad UUID returned by the PCB graph.")
    reference: str | None = Field(default=None, min_length=1,
                                  description="Footprint reference alias (e.g. U1); resolved against "
                                              "the board instead of kicad_uuid.")

    @model_validator(mode="after")
    def _one_identifier(self) -> "PcbUuidTarget":
        if not self.kicad_uuid and not self.reference:
            raise ValueError("target requires kicad_uuid or reference")
        return self


class PcbRemovalTarget(ContractModel):
    kicad_uuid: str | None = Field(default=None, min_length=1)
    object_id: str | None = Field(default=None, min_length=1,
                                  description="Canonical object id, a pad alias, a footprint "
                                              "reference, or a compact track/via/zone/keepout "
                                              "id (remove_zone also removes a keepout:<layer>:<i>).")
    object_ref_id: str | None = Field(default=None, min_length=1)
    reference: str | None = Field(default=None, min_length=1,
                                  description="Footprint reference alias; resolved against the board.")


class PcbPointArguments(ContractModel):
    position: list[float] = Field(min_length=2, max_length=2,
                                  description="Absolute board position [x_mm, y_mm].")


class PcbRotationArguments(ContractModel):
    rotation_deg: float


class SetFootprintLockedArguments(ContractModel):
    locked: bool = True


class SetFootprintLockedOperation(ContractModel):
    """Lock or unlock one footprint (KiCad ``(locked yes)``); placement tools freeze locked ones."""

    op: Literal["set_footprint_locked"]
    target: PcbUuidTarget
    arguments: SetFootprintLockedArguments = Field(default_factory=SetFootprintLockedArguments)


class MoveFootprintFieldArguments(ContractModel):
    field: Literal["Reference", "Value"] = "Reference"
    position: list[float] | None = Field(default=None, min_length=2, max_length=2,
                                         description="Absolute board [x_mm, y_mm] of the text centre.")
    rotation_deg: float | None = Field(default=None, description="Absolute text angle.")
    visible: bool | None = None
    layer: Literal["F.SilkS", "F.Fab", "B.SilkS", "B.Fab"] | None = None
    text_height_mm: float | None = Field(
        default=None, gt=0, le=10,
        description="Font height; width scales with it. On silk, >= Board Setup min_text_height.")
    text_thickness_mm: float | None = Field(
        default=None, gt=0, le=2,
        description="Stroke width. On silk, >= Board Setup min_text_thickness.")

    @model_validator(mode="after")
    def _at_least_one(self) -> "MoveFootprintFieldArguments":
        if (self.position is None and self.rotation_deg is None and self.visible is None
                and self.layer is None and self.text_height_mm is None
                and self.text_thickness_mm is None):
            raise PydanticCustomError(
                "empty_field_move",
                "move_footprint_field needs position, rotation_deg, visible, layer, text_height_mm "
                "or text_thickness_mm")
        return self


class AddBoardTextArguments(ContractModel):
    text: str = Field(min_length=1)
    position: list[float] = Field(min_length=2, max_length=2,
                                  description="Absolute board [x_mm, y_mm] of the text centre.")
    layer: Literal["F.SilkS", "B.SilkS", "F.Fab", "B.Fab", "Cmts.User", "Dwgs.User"]
    rotation_deg: float | None = None
    text_height_mm: float = Field(gt=0, le=10, description="On silk, >= Board Setup min_text_height.")
    text_width_mm: float | None = Field(default=None, gt=0, le=10, description="Default: the height.")
    text_thickness_mm: float = Field(gt=0, le=2, description="On silk, >= Board Setup min_text_thickness.")


class AddBoardTextOperation(ContractModel):
    """Add one board-level ``gr_text``."""

    op: Literal["add_board_text"]
    arguments: AddBoardTextArguments


class UpdateBoardTextArguments(ContractModel):
    text: str | None = Field(default=None, min_length=1, description="New text content.")
    position: list[float] | None = Field(default=None, min_length=2, max_length=2,
                                         description="Absolute board [x_mm, y_mm] of the text anchor.")
    rotation_deg: float | None = Field(default=None, description="Absolute text angle.")
    layer: Literal["F.SilkS", "B.SilkS", "F.Fab", "B.Fab", "Cmts.User", "Dwgs.User"] | None = None
    text_height_mm: float | None = Field(
        default=None, gt=0, le=10,
        description="Font height; width scales with it. On silk, >= Board Setup min_text_height.")
    text_thickness_mm: float | None = Field(
        default=None, gt=0, le=2,
        description="Stroke width. On silk, >= Board Setup min_text_thickness.")

    @model_validator(mode="after")
    def _at_least_one(self) -> "UpdateBoardTextArguments":
        if all(getattr(self, name) is None for name in
               ("text", "position", "rotation_deg", "layer", "text_height_mm", "text_thickness_mm")):
            raise PydanticCustomError("empty_board_text_update",
                                      "update_board_text needs at least one field to change")
        return self


class UpdateBoardTextOperation(ContractModel):
    """Edit one board-level ``gr_text`` (silkscreen title, label) by exact KiCad UUID."""

    op: Literal["update_board_text"]
    target: PcbRemovalTarget
    arguments: UpdateBoardTextArguments


class RemoveBoardTextOperation(ContractModel):
    """Remove one board-level ``gr_text`` by exact KiCad UUID (``board_text:<uuid>``)."""

    op: Literal["remove_board_text"]
    target: PcbRemovalTarget


class SetFootprintAttributesArguments(ContractModel):
    dnp: bool | None = Field(default=None,
                             description="Do not populate: stays on the board, skipped at assembly.")
    exclude_from_bom: bool | None = None
    exclude_from_pos_files: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "SetFootprintAttributesArguments":
        if self.dnp is None and self.exclude_from_bom is None and self.exclude_from_pos_files is None:
            raise PydanticCustomError("empty_footprint_attributes",
                                      "set_footprint_attributes needs dnp, exclude_from_bom or "
                                      "exclude_from_pos_files")
        return self


class SetFootprintAttributesOperation(ContractModel):
    """Set one footprint's assembly flags (KiCad ``attr``).  They mirror the schematic symbol's
    DNP / BOM / position-file attributes, and DRC schematic parity checks that they match."""

    op: Literal["set_footprint_attributes"]
    target: PcbUuidTarget
    arguments: SetFootprintAttributesArguments


class SetFootprintSideArguments(ContractModel):
    side: Literal["front", "back"] = Field(description=(
        "Board side: front = F.Cu, back = B.Cu.  A footprint already on that side is not flipped; "
        "only the optional pose applies."))
    position: list[float] | None = Field(default=None, min_length=2, max_length=2,
                                         description="Absolute board position [x_mm, y_mm] after "
                                                     "the flip; omit to keep the current one.")
    rotation_deg: float | None = Field(default=None, description=(
        "Absolute angle after the flip, as KiCad shows it for that side; omit to keep KiCad's "
        "top/bottom flip result (the angle negated).  KiCad's left/right flip is that plus 180."))


class SetFootprintSideOperation(ContractModel):
    """Move one footprint to the front or back of the board, as KiCad's top/bottom flip stores
    it: layers trade sides, footprint-local y is mirrored, texts are mirrored.  Refused for a
    locked footprint and for content it cannot mirror (custom-shape or chamfered pads, embedded
    zones, text boxes, inner-layer pads)."""

    op: Literal["set_footprint_side"]
    target: PcbUuidTarget
    arguments: SetFootprintSideArguments


class SetPadZoneConnectionArguments(ContractModel):
    pad: str = Field(min_length=1, description="Pad number on the target footprint (e.g. \"1\").")
    zone_connection: Literal["solid", "thermal", "none", "thru_hole_only", "inherit"] = Field(
        description="The pad's own zone connection; inherit drops it, so the zone's applies.")
    thermal_bridge_width_mm: float | None = Field(default=None, gt=0)
    thermal_gap_mm: float | None = Field(default=None, ge=0)


class SetPadZoneConnectionOperation(ContractModel):
    """Override one pad's zone connection, e.g. ``solid`` for a power connector pin whose thermal
    spokes cannot carry the rail (``pcb.power.entry_current``).  Allowed on a locked footprint.
    It drops the fills of the pad net's zones: put ``fill_zones`` after it in the same patch."""

    op: Literal["set_pad_zone_connection"]
    target: PcbUuidTarget
    arguments: SetPadZoneConnectionArguments


class RemoveFootprintOperation(ContractModel):
    """Remove one board-only footprint (``attr board_only``, no schematic symbol) such as an
    imported dimension holder.  A footprint with a schematic symbol is refused: delete the symbol
    and update the PCB from the schematic instead."""

    op: Literal["remove_footprint"]
    target: PcbUuidTarget


#: Layers that never reach copper, mask, paste, silkscreen or the outline: drawings, comments,
#: ECO notes, assembly (Fab) and the user layers.
DOCUMENTATION_LAYERS = frozenset({"Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User",
                                  "F.Fab", "B.Fab"} | {f"User.{index}" for index in range(1, 46)})
#: Silkscreen reaches fabrication, so board graphics there are only removed by exact UUID.
SILKSCREEN_LAYERS = frozenset({"F.SilkS", "B.SilkS"})


class RemoveBoardGraphicsArguments(ContractModel):
    layers: list[str] = Field(min_length=1, description=(
        "Documentation layers to clear: User.N, Dwgs.User, Cmts.User, Eco1.User, Eco2.User, "
        "F.Fab, B.Fab.  With kicad_uuids, F.SilkS/B.SilkS are allowed too."))
    within_mm: list[float] | None = Field(default=None, min_length=4, max_length=4, description=(
        "Optional [x0, y0, x1, y1]: only graphics wholly inside are removed."))
    kicad_uuids: list[str] | None = Field(default=None, min_length=1, description=(
        "Optional exact board-graphic UUIDs: only these are removed, and each must be found on "
        "the given layers.  Required to touch silkscreen, which is never cleared wholesale."))

    @model_validator(mode="after")
    def _documentation_only(self) -> "RemoveBoardGraphicsArguments":
        allowed = DOCUMENTATION_LAYERS | (SILKSCREEN_LAYERS if self.kicad_uuids else frozenset())
        refused = sorted(set(self.layers) - allowed)
        if refused:
            raise PydanticCustomError(
                "fabrication_layer_graphics",
                "remove_board_graphics clears documentation layers only (silkscreen by exact "
                "kicad_uuids); refused: {layers}",
                {"layers": ", ".join(refused)})
        return self


class RemoveBoardGraphicsOperation(ContractModel):
    """Remove board-level drawings (lines, shapes, texts, text boxes, dimensions, tables, images)
    on documentation layers, such as an imported drill chart.  Silkscreen graphics are removed
    only by exact ``kicad_uuids``; copper, mask, paste and Edge.Cuts are always refused."""

    op: Literal["remove_board_graphics"]
    arguments: RemoveBoardGraphicsArguments


class MoveFootprintFieldOperation(ContractModel):
    """Move, turn, hide/show or re-layer one footprint text field (silkscreen cleanup)."""

    op: Literal["move_footprint_field"]
    target: PcbUuidTarget
    arguments: MoveFootprintFieldArguments


class MoveFootprintOperation(ContractModel):
    op: Literal["move_footprint"]
    target: PcbUuidTarget
    arguments: PcbPointArguments


class RotateFootprintOperation(ContractModel):
    op: Literal["rotate_footprint"]
    target: PcbUuidTarget
    arguments: PcbRotationArguments


class PcbPoseArguments(ContractModel):
    position: list[float] | None = Field(default=None, min_length=2, max_length=2,
                                         description="Absolute board position [x_mm, y_mm]; "
                                                     "omit to keep the current position.")
    rotation_deg: float | None = Field(default=None,
                                       description="Absolute angle, not a delta; omit to keep "
                                                   "the current rotation.")

    @model_validator(mode="after")
    def _at_least_one(self) -> "PcbPoseArguments":
        if self.position is None and self.rotation_deg is None:
            raise ValueError("place_footprint requires position, rotation_deg, or both")
        return self


class PlaceFootprintOperation(ContractModel):
    """One footprint's pose in one operation.

    A placement round is overwhelmingly made of move/rotate pairs on the same footprint, and each
    half repeats the same 36-character UUID target.  Expressing the pair as one operation halves
    both the operation count and the UUID cost of a round.
    """

    op: Literal["place_footprint"]
    target: PcbUuidTarget
    arguments: PcbPoseArguments


class NetArguments(ContractModel):
    net: int | None = Field(default=None, ge=0, description="Board net code from the PCB graph.")
    net_name: str | None = Field(default=None, min_length=1,
                                 description="Board net name; use instead of net when preferred.")


class AddTrackArguments(NetArguments):
    start: list[float] = Field(min_length=2, max_length=2)
    end: list[float] = Field(min_length=2, max_length=2)
    width_mm: float = Field(gt=0)
    layer: str = Field(min_length=1)
    uuid: str | None = Field(default=None, min_length=1)


class AddTrackOperation(ContractModel):
    op: Literal["add_track"]
    arguments: AddTrackArguments


class UpdateTrackWidthArguments(ContractModel):
    """One existing copper track's new target width."""

    width_mm: float = Field(gt=0)


class SetCopperLockedArguments(ContractModel):
    locked: bool = True


class SetCopperLockedOperation(ContractModel):
    """Lock or unlock one existing track, arc or via (KiCad ``(locked yes)``).

    Routers replace every unlocked track and via of a net they re-route; locking a finished
    segment is how a net is completed in increments without the next call ripping the last.
    """

    op: Literal["set_copper_locked"]
    target: PcbRemovalTarget
    arguments: SetCopperLockedArguments = Field(default_factory=SetCopperLockedArguments)


class UpdateTrackWidthOperation(ContractModel):
    """Resize exactly one existing straight copper segment.

    Power sizing must be able to repair already-routed copper.  Removing and
    recreating a segment changes its identity and can disturb a filled zone, so
    this deliberately updates the exact UUID-backed segment in place.
    """

    op: Literal["update_track_width"]
    target: PcbRemovalTarget
    arguments: UpdateTrackWidthArguments


class AddArcTrackArguments(AddTrackArguments):
    mid: list[float] = Field(min_length=2, max_length=2)


class AddArcTrackOperation(ContractModel):
    op: Literal["add_arc_track"]
    arguments: AddArcTrackArguments


class AddViaArguments(NetArguments):
    at: list[float] = Field(min_length=2, max_length=2)
    size_mm: float = Field(gt=0)
    drill_mm: float = Field(gt=0)
    layers: list[str] = Field(default_factory=lambda: ["F.Cu", "B.Cu"],
                              min_length=2, max_length=2)
    via_type: Literal["through", "blind_buried", "microvia"] = "through"
    uuid: str | None = Field(default=None, min_length=1)


class AddViaOperation(ContractModel):
    op: Literal["add_via"]
    arguments: AddViaArguments


class BoardOutlineArguments(ContractModel):
    outline: list[list[float]] = Field(min_length=3,
                                       description="Closed polygon vertices; do not repeat the first point.")
    width_mm: float = Field(default=0.05, gt=0)
    uuids: list[str] | None = None


class AddBoardOutlineOperation(ContractModel):
    op: Literal["add_board_outline"]
    arguments: BoardOutlineArguments


class BoardOutlineArcArguments(ContractModel):
    start: list[float] = Field(min_length=2, max_length=2)
    mid: list[float] = Field(min_length=2, max_length=2)
    end: list[float] = Field(min_length=2, max_length=2)
    width_mm: float = Field(default=0.05, gt=0)
    uuid: str | None = Field(default=None, min_length=1)


class AddBoardOutlineArcOperation(ContractModel):
    op: Literal["add_board_outline_arc"]
    arguments: BoardOutlineArcArguments


class AddZoneArguments(NetArguments):
    outline: list[list[float]] = Field(min_length=3)
    layer: str = "B.Cu"
    clearance_mm: float = Field(default=0.25, ge=0)
    min_thickness_mm: float = Field(default=0.25, gt=0)
    thermal_gap_mm: float = Field(default=0.3, ge=0)
    thermal_bridge_width_mm: float = Field(default=0.3, gt=0)
    pad_connection: Literal["thermal", "solid", "none", "thru_hole_only"] = "thermal"
    uuid: str | None = Field(default=None, min_length=1)


class AddZoneOperation(ContractModel):
    op: Literal["add_zone"]
    arguments: AddZoneArguments


class KeepoutRestrictions(ContractModel):
    """What a rule area forbids inside its outline; at least one must be true."""

    tracks: bool = False
    vias: bool = False
    pads: bool = False
    copperpour: bool = False
    footprints: bool = False

    @model_validator(mode="after")
    def _forbids_something(self) -> "KeepoutRestrictions":
        if not any((self.tracks, self.vias, self.pads, self.copperpour, self.footprints)):
            raise ValueError("a keepout area must forbid at least one of tracks, vias, pads, "
                             "copperpour, footprints")
        return self


class AddKeepoutAreaArguments(ContractModel):
    outline: list[list[float]] = Field(min_length=3, description=(
        "Closed polygon vertices in board mm; do not repeat the first point."))
    layers: list[str] = Field(min_length=1, description="Copper layers the area restricts.")
    forbid: KeepoutRestrictions
    name: str | None = Field(default=None, min_length=1)
    uuid: str | None = Field(default=None, min_length=1)


class AddKeepoutAreaOperation(ContractModel):
    """A board-level rule area (KiCad keepout zone). Remove it with ``remove_zone``."""

    op: Literal["add_keepout_area"]
    arguments: AddKeepoutAreaArguments


class UpdateZoneArguments(ContractModel):
    outline: list[list[float]] | None = Field(default=None, min_length=3)
    layer: str | None = Field(default=None, min_length=1)
    min_thickness_mm: float | None = Field(default=None, gt=0)
    pad_connection: Literal["thermal", "solid", "none", "thru_hole_only"] | None = None
    thermal_gap_mm: float | None = Field(default=None, ge=0)
    thermal_bridge_width_mm: float | None = Field(default=None, gt=0)


class UpdateZoneOperation(ContractModel):
    op: Literal["update_zone"]
    target: PcbRemovalTarget
    arguments: UpdateZoneArguments


class FillZonesArguments(ContractModel):
    teardrops: bool = Field(description="Enable or disable native pad/via teardrops board-wide. "
                                        "Omit arguments to keep existing settings.")


class FillZonesOperation(ContractModel):
    op: Literal["fill_zones"]
    arguments: FillZonesArguments | None = None


def zone_fill_arguments(operations: list[dict]) -> dict:
    """A batch fills once after all edits; the last explicit setting applies."""
    return next((op["arguments"] for op in reversed(operations)
                 if op.get("op") == "fill_zones" and op.get("arguments")), {})


class RemoveTrackOperation(ContractModel):
    op: Literal["remove_track"]
    target: PcbRemovalTarget


class RemoveArcTrackOperation(ContractModel):
    op: Literal["remove_arc_track"]
    target: PcbRemovalTarget


class RemoveViaOperation(ContractModel):
    op: Literal["remove_via"]
    target: PcbRemovalTarget


class RemoveBoardEdgeOperation(ContractModel):
    op: Literal["remove_board_edge"]
    target: PcbRemovalTarget


class RemoveZoneOperation(ContractModel):
    op: Literal["remove_zone"]
    target: PcbRemovalTarget


class LocalClearanceZoneScope(ContractModel):
    """The net's zone fill against every item in the courtyard (a pour reaching a fine pin)."""

    net: str = Field(min_length=1, description="Zone net, e.g. GND.")
    items: Literal["zone"]


class LocalClearanceNetsScope(ContractModel):
    """Pads, tracks and vias in the courtyard, one of them on a listed net (a rail escape)."""

    nets: list[str] = Field(min_length=1, description="Net names, e.g. [\"+5V\"].")


class AddLocalClearanceRuleArguments(ContractModel):
    footprint: str = Field(min_length=1, description="Footprint reference, e.g. J2.")
    clearance_mm: float = Field(gt=0, description="Clearance inside its courtyard; >= the "
                                                  "project min_clearance (fab floor).")
    scope: LocalClearanceZoneScope | LocalClearanceNetsScope = Field(
        description="Which item pairs it replaces the netclass clearance for; all others in "
                    "the courtyard keep theirs.")
    layers: list[str] | None = Field(default=None, min_length=1,
                                     description="Copper layers; omit for all.")


class AddLocalClearanceRuleOperation(ContractModel):
    """Write a ``.kicad_dru`` clearance rule for one footprint courtyard, scoped to one net's
    zone fill or to listed nets (no board edit); it replaces the footprint's earlier rule."""

    op: Literal["add_local_clearance_rule"]
    arguments: AddLocalClearanceRuleArguments


class AssignFineViasArguments(ContractModel):
    clearance_mm: float = Field(ge=0, description="The placement gate's clearance_mm.")
    track_width_mm: float | None = Field(default=None, gt=0,
                                         description="As for the gate; default Default netclass.")


class AssignFineViasOperation(ContractModel):
    """Re-run the placement gate's via-tier check on the candidate and write its fine-via nets
    as one ``.kicad_dru`` rule (no board edit); no fine-via nets removes the rule."""

    op: Literal["assign_fine_vias"]
    arguments: AssignFineViasArguments


class RemoveNetCopperArguments(ContractModel):
    net: str | int = Field(description="Net name or code.")
    include_locked: bool = False
    region_mm: list[float] | None = Field(default=None, min_length=4, max_length=4,
                                          description="[x0, y0, x1, y1]; copper touching it.")
    dangling_only: bool = Field(default=False,
                                description="Only copper KiCad calls track/via_dangling, pruned to a "
                                            "fixpoint; a track dangling past a T is trimmed.")


class RemoveNetCopperOperation(ContractModel):
    """Remove one net's tracks, arcs and vias; expanded server-side into exact removals."""

    op: Literal["remove_net_copper"]
    arguments: RemoveNetCopperArguments


class NetclassFieldValues(ContractModel):
    """KiCad ``net_settings.classes`` fields in mm; each is checked against its Board Setup floor."""

    track_width: float | None = Field(default=None, gt=0, description=">= min_track_width.")
    clearance: float | None = Field(default=None, gt=0, description=">= min_clearance.")
    via_diameter: float | None = Field(
        default=None, gt=0, description=">= min_via_diameter; (diameter-drill)/2 >= "
                                        "min_via_annular_width.")
    via_drill: float | None = Field(default=None, gt=0,
                                    description=">= min_through_hole_diameter.")
    diff_pair_width: float | None = Field(default=None, gt=0, description=">= min_track_width.")
    diff_pair_gap: float | None = Field(default=None, gt=0, description=">= min_clearance.")
    diff_pair_via_gap: float | None = Field(default=None, gt=0, description=">= min_clearance.")


class SetNetclassFieldsArguments(ContractModel):
    netclass: str = Field(min_length=1, description="Class name, e.g. Default or DP_CSI_A_CLK.")
    fields: NetclassFieldValues | None = None
    create: bool = Field(default=False, description="Add a new class (copied from copy_from); "
                                                    "false requires an existing class.")
    copy_from: str | None = Field(default=None, min_length=1,
                                  description="Template class for create; default Default.")
    patterns: list[str] | None = Field(
        default=None, min_length=1,
        description="netclass_patterns to assign to this class (a pattern held by another "
                    "class moves here).")


class SetNetclassFieldsOperation(ContractModel):
    """Edit one netclass of the candidate ``.kicad_pro`` (no board edit)."""

    op: Literal["set_netclass_fields"]
    arguments: SetNetclassFieldsArguments


#: The operations a placement round uses.  Kept as its own union so the placement entry point
#: does not have to publish the track/via/zone/outline argument models in its input schema: those
#: are roughly fifteen times the size of what a move needs, they are re-sent on every MCP
#: reconnect, and a placement caller can never legally use any of them.  ``place_footprint`` is the
#: one to reach for; ``move_footprint`` and ``rotate_footprint`` remain for callers that only ever
#: change one half of a pose.
PcbPlacementOperation = Annotated[
    PlaceFootprintOperation | MoveFootprintOperation | RotateFootprintOperation,
    Field(discriminator="op"),
]

#: ``apply_pcb_placement_patch`` also pins footprints (a mating connector must stay put);
#: ``preview_pcb_placement`` keeps the pose-only union above.
PcbPlacementPatchOperation = Annotated[
    PlaceFootprintOperation | MoveFootprintOperation | RotateFootprintOperation |
    SetFootprintLockedOperation,
    Field(discriminator="op"),
]


#: The workspace patch: board operations plus the server-expanded macros (``pcb_patch_macros``),
#: which need the workspace manifest and the candidate's ``.kicad_dru``/``.kicad_pro``.
PcbWorkspacePatchOperation = Annotated[
    PlaceFootprintOperation | MoveFootprintOperation | RotateFootprintOperation |
    SetFootprintLockedOperation | MoveFootprintFieldOperation |
    AddTrackOperation | UpdateTrackWidthOperation | AddArcTrackOperation | AddViaOperation |
    SetCopperLockedOperation |
    RemoveTrackOperation | RemoveArcTrackOperation | RemoveViaOperation |
    AddBoardOutlineOperation | AddBoardOutlineArcOperation | RemoveBoardEdgeOperation |
    AddZoneOperation | UpdateZoneOperation | RemoveZoneOperation | FillZonesOperation |
    AddKeepoutAreaOperation | AddBoardTextOperation | UpdateBoardTextOperation |
    RemoveBoardTextOperation |
    SetFootprintAttributesOperation | SetFootprintSideOperation | RemoveFootprintOperation |
    SetPadZoneConnectionOperation |
    RemoveBoardGraphicsOperation |
    AddLocalClearanceRuleOperation | RemoveNetCopperOperation | SetNetclassFieldsOperation |
    AssignFineViasOperation,
    Field(discriminator="op"),
]


def patch_operation_names(operation_union: Any) -> frozenset[str]:
    """The ``op`` literals of a discriminated patch-operation union (e.g. ``PcbWorkspacePatchOperation``)."""
    union = get_args(operation_union)[0]
    return frozenset(name for model in get_args(union)
                     for name in get_args(model.model_fields["op"].annotation))


def dump_pcb_operations(operations: list[PcbWorkspacePatchOperation]) -> list[dict]:
    return [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
            for item in operations]


class SilkscreenConnectorLabels(ContractModel):
    """One connector whose pins get their net name printed beside them."""

    reference: str = Field(min_length=1)
    net_labels: dict[str, str] = Field(
        default_factory=dict,
        description="Printed text per net, e.g. {\"/CAN_H\": \"C_H\"}. Default: the net's last path segment.")
    title: str | None = Field(default=None, min_length=1,
                              description="Text beside the connector, e.g. \"CAN (XH)\".")


class SilkscreenTextBlock(ContractModel):
    """Free text (owner, task id, revision) placed in an empty area of the front side."""

    text: str = Field(min_length=1, description="\\n starts a new line.")
    text_height_mm: float = Field(default=1.5, gt=0, le=10)


PowerCurrentBasis = Literal["validated_load", "source_limit", "estimated", "user_confirmed"]


class PowerRailBudget(ContractModel):
    """One rail's explicit electrical budget for ``plan_pcb_power_distribution``."""

    net_name: str = Field(min_length=1, description="Exact KiCad net name, e.g. +3V3.")
    continuous_current_a: float = Field(gt=0, description="Continuous current in A.")
    worst_case_length_mm: float = Field(gt=0, description="Longest source-to-load path, mm.")
    max_voltage_drop_mv: float = Field(gt=0, description="Allowed DC drop over that path, mV.")
    current_basis: PowerCurrentBasis = Field(
        description="validated_load (datasheet/measured), source_limit (regulator/fuse "
                    "capability), estimated (a derived load, derivation in evidence_refs) or "
                    "user_confirmed.")
    evidence_refs: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1, description="Non-empty citations for the current, e.g. datasheet page.")
    layers: list[str] | None = Field(default=None, min_length=1,
                                     description="Copper layers carrying it; default the outer "
                                                 "layers.")
    temperature_rise_c: float | None = Field(default=None, gt=0,
                                             description="Override the call's temperature rise.")
    minimum_width_mm: float | None = Field(default=None, gt=0,
                                           description="Floor; never below project min_track_width.")
    implementation: Literal["track", "plane", "mixed"] = "track"

    @model_validator(mode="before")
    @classmethod
    def _known_fields(cls, value: Any) -> Any:
        if isinstance(value, dict):
            unknown = sorted(set(value) - set(cls.model_fields))
            if unknown:
                # A custom error keeps the MCP validation detail JSON-serializable.
                raise PydanticCustomError(
                    "unknown_rail_field", "unknown rail field(s) {unknown}; allowed: {allowed}",
                    {"unknown": ", ".join(unknown), "allowed": ", ".join(cls.model_fields)})
        return value


class _OpenProfileModel(ContractModel):
    """A fabrication-profile object: the named keys are checked, any other key is kept.

    The portable profile also carries manufacturer and order data KiCad cannot store
    (quantity, colours, source URLs, design-intent roles); ``apply_pcb_fabrication_profile``
    ignores those, and the JLCPCB order tools read them from ``pcb-fabrication-profile.json``.
    """

    model_config = ConfigDict(extra="allow")


FabricationLayerKind = Literal["copper", "prepreg", "core", "soldermask", "silkscreen"]
FabricationPlaneRole = Literal["ground_plane", "power_plane", "plane", "signal"]


class FabricationStackupLayer(_OpenProfileModel):
    """One physical layer, listed top to bottom; copper rows name the board's copper layers."""

    name: str = Field(min_length=1, description="KiCad layer name (F.Cu, In1.Cu, F.Mask, F.SilkS) "
                                                 "or a dielectric label such as 'dielectric 1'.")
    kind: FabricationLayerKind
    material: str = Field(description="Material text written into the KiCad stackup.")
    thickness_mm: float | None = Field(default=None, gt=0, description=(
        "Required for copper, prepreg and core; null keeps the board's current value."))
    epsilon_r: float | None = Field(default=None, gt=0)
    loss_tangent: float | None = Field(default=None, ge=0)
    plane_role: FabricationPlaneRole | None = Field(default=None, description=(
        "Inner copper only. Any plane role types the layer 'power' (reserved from signal "
        "routing); 'signal' types it 'signal'."))


class FabricationStackup(_OpenProfileModel):
    nominal_thickness_mm: float = Field(gt=0, description="Finished board thickness.")
    layers: list[FabricationStackupLayer] = Field(min_length=1)


class FabricationImpedanceControl(_OpenProfileModel):
    enabled: bool


class FabricationOrderForm(_OpenProfileModel):
    layer_count: int = Field(ge=1, description="Must equal the copper rows of stackup.layers.")
    finished_thickness_mm: float = Field(gt=0, description="Must equal stackup.nominal_thickness_mm.")
    surface_finish: str = Field(min_length=1, description="KiCad copper_finish text, e.g. ENIG, "
                                                           "'HAL lead-free'.")
    impedance_control: FabricationImpedanceControl


class FabricationDrcFloor(_OpenProfileModel):
    """The ten Board Setup manufacturing floors, in mm; all are required."""

    min_track_width_mm: float = Field(ge=0)
    min_clearance_mm: float = Field(ge=0)
    min_copper_edge_clearance_mm: float = Field(ge=0)
    min_via_diameter_mm: float = Field(ge=0)
    min_via_annular_width_mm: float = Field(ge=0)
    min_hole_clearance_mm: float = Field(ge=0)
    min_hole_to_hole_mm: float = Field(ge=0)
    min_through_hole_diameter_mm: float = Field(ge=0)
    min_text_height_mm: float = Field(ge=0)
    min_text_thickness_mm: float = Field(ge=0)


class FabricationVia(_OpenProfileModel):
    diameter_mm: float = Field(gt=0)
    drill_mm: float = Field(gt=0, description="Smaller than diameter_mm.")


class FabricationViaTiers(_OpenProfileModel):
    """The vias routing may drop: the standard one everywhere, the fine one only where needed."""

    standard: FabricationVia = Field(description=(
        "Every net's via; written as the Default netclass via. Must meet the DRC floors."))
    fine: FabricationVia | None = Field(default=None, description=(
        "Pre-approved smaller via (diameter below, drill not above standard; diameter and "
        "drill at or above the floors, the annular ring may be below its floor). The placement "
        "gate gives it to exactly the nets the standard via cannot escape; anything smaller "
        "needs the user. Null: no fine tier."))


class FabricationProjectSettings(_OpenProfileModel):
    drc_manufacturing_floor: FabricationDrcFloor
    via_tiers: FabricationViaTiers | None = Field(default=None, description=(
        "Omitted: the project's netclass vias stay as they are and no fine tier exists."))


class FabricationPairRequirement(_OpenProfileModel):
    width_mm: float | None = Field(default=None, gt=0)
    gap_mm: float | None = Field(default=None, gt=0)


class FabricationElectricalRequirements(_OpenProfileModel):
    pairs: list[FabricationPairRequirement] = Field(default_factory=list, description=(
        "Calculated pair geometry; each width/gap becomes a selectable track and diff-pair preset."))


class FabricationProfileV1(_OpenProfileModel):
    """Version-1 portable fabrication profile (``pcb-fabrication-profile.json``).

    ``export_pcb_fabrication_profile`` returns this shape as ``profile_patch``; fill in what
    KiCad cannot store and pass it back.
    """

    format: Literal["pcb-fabrication-profile"]
    format_version: Literal[1]
    schema_id: Literal["urn:kicad-auto:pcb-fabrication-profile:v1"]
    order_form: FabricationOrderForm
    stackup: FabricationStackup
    kicad_project_settings: FabricationProjectSettings
    electrical_requirements: FabricationElectricalRequirements | None = None


def dump_fabrication_profile(profile: "FabricationProfileV1 | dict") -> dict[str, Any]:
    """Validate a profile (model or raw dict) and return it as a plain dict, extra keys kept."""
    model = profile if isinstance(profile, FabricationProfileV1) \
        else FabricationProfileV1.model_validate(profile)
    return model.model_dump(mode="json", exclude_unset=True)
