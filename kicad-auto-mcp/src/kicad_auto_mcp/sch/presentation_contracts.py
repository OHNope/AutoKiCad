"""Closed public contracts for topology-preserving presentation operations."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal, get_args

from pydantic import Field

from ..core.models import ContractModel


KICAD_UUID_PATTERN = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
SHA256_REF_PATTERN = r"^sha256:[0-9a-f]{64}$"

# A graphic created and grouped in one transaction does not exist in the guarded snapshot, so its
# native UUID has no model alias and the compact MCP projection drops it.  A transaction-local
# handle (e.g. ``frame:block.usb``) survives that projection and is bound to one UUID on apply.
TRANSACTION_GRAPHIC_OPS = frozenset({"add_text", "add_rectangle"})
_TRANSACTION_GRAPHIC_NAMESPACE = uuid.UUID("4f59677c-1f2e-4a8b-8daf-5503a4e9101d")


def transaction_graphic_uuid(snapshot_sha256: str, handle: str) -> str:
    """Reproducible UUID for a graphic created under ``handle`` from one guarded snapshot."""
    return str(uuid.uuid5(_TRANSACTION_GRAPHIC_NAMESPACE, f"{snapshot_sha256}:{handle}"))


TransactionGraphicAlias = Annotated[
    str | None,
    Field(
        default=None, min_length=1,
        description="Transaction-local handle that later group members in this transaction may cite.",
    ),
]


class PresentationMcpRef(ContractModel):
    kind: Literal[
        "symbol", "wire", "label", "junction", "no_connect", "text", "rectangle"
    ]
    schematic_path: str = Field(min_length=1)
    sheet_path: str = "/"
    uuid: str | None = Field(
        default=None,
        pattern=KICAD_UUID_PATTERN,
        description="Optional legacy native UUID; normal model input uses alias/locator.",
    )
    alias: str | None = Field(default=None, min_length=1)
    reference: str | None = Field(default=None, min_length=1)
    locator: dict[str, Any] = Field(default_factory=dict)
    fingerprint: str | None = Field(default=None, pattern=SHA256_REF_PATTERN)


GroupMemberUuid = Annotated[
    str,
    Field(pattern=KICAD_UUID_PATTERN),
]


GroupMemberAlias = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "Canonical schematic alias such as R1, C1, U1, R1.1 or wire:1. "
            "The backend resolves it against the guarded schematic snapshot."
        ),
    ),
]


GroupMember = Annotated[
    GroupMemberUuid | GroupMemberAlias | PresentationMcpRef,
    Field(description="Canonical schematic alias, legacy UUID string, or UUID-bearing mcp_ref."),
]


class AddTextArguments(ContractModel):
    text: str
    position: list[float] = Field(min_length=2, max_length=2)
    size: float = Field(default=1.27, gt=0)
    uuid: str | None = Field(default=None, pattern=KICAD_UUID_PATTERN)
    alias: TransactionGraphicAlias = None


class AddTextOperation(ContractModel):
    op: Literal["add_text"]
    arguments: AddTextArguments


class AddRectangleArguments(ContractModel):
    start: list[float] = Field(min_length=2, max_length=2)
    end: list[float] = Field(min_length=2, max_length=2)
    width: float = Field(default=0, ge=0)
    fill: Literal["none", "outline", "background"] = "none"
    uuid: str | None = Field(default=None, pattern=KICAD_UUID_PATTERN)
    alias: TransactionGraphicAlias = None


class AddRectangleOperation(ContractModel):
    op: Literal["add_rectangle"]
    arguments: AddRectangleArguments


class GraphicTarget(ContractModel):
    uuid: str | None = Field(default=None, pattern=KICAD_UUID_PATTERN)
    alias: str | None = Field(
        default=None, min_length=1,
        description="Model-facing alias of an existing sheet rectangle or text.",
    )


class SetGraphicGeometryArguments(ContractModel):
    start: list[float] | None = Field(default=None, min_length=2, max_length=2)
    end: list[float] | None = Field(default=None, min_length=2, max_length=2)
    position: list[float] | None = Field(default=None, min_length=2, max_length=2)
    snap_to_grid: bool | None = Field(
        default=None,
        description="Snap to the 1.27 mm grid: the given coordinates, or the current ones if none.",
    )


class SetGraphicGeometryOperation(ContractModel):
    """Move/resize a sheet rectangle or frame (``start``/``end``) or a text (``position``)."""

    op: Literal["set_graphic_geometry"]
    target: GraphicTarget
    arguments: SetGraphicGeometryArguments


class FieldTarget(ContractModel):
    kind: Literal["field"]
    schematic_path: str = Field(min_length=1)
    sheet_path: str = "/"
    uuid: str | None = None
    reference: str | None = Field(
        default=None,
        min_length=1,
        description="Canonical component reference such as R1 or U1; resolved by the backend.",
    )
    locator: dict[str, Any]
    fingerprint: str | None = Field(default=None, pattern=SHA256_REF_PATTERN)


class SetFieldPositionArguments(ContractModel):
    field: str = Field(min_length=1)
    position: list[float] = Field(min_length=2, max_length=2)
    angle: float = 0
    reference: str | None = Field(default=None, min_length=1)


class SetFieldPositionOperation(ContractModel):
    op: Literal["set_field_position"]
    target: FieldTarget | None = None
    arguments: SetFieldPositionArguments


class SetFieldVisibilityArguments(ContractModel):
    field: str = Field(min_length=1)
    visible: bool
    reference: str | None = Field(default=None, min_length=1)


class SetFieldVisibilityOperation(ContractModel):
    op: Literal["set_field_visibility"]
    target: FieldTarget | None = None
    arguments: SetFieldVisibilityArguments


class AutoplaceFieldsArguments(ContractModel):
    references: list[str] | None = Field(
        default=None, description="Limit autoplacement to these component references.",
    )
    block_id: str | None = Field(
        default=None, min_length=1,
        description="Limit autoplacement to the symbols of this native group (semantic block).",
    )


class AutoplaceFieldsOperation(ContractModel):
    op: Literal["autoplace_fields"]
    arguments: AutoplaceFieldsArguments = Field(default_factory=AutoplaceFieldsArguments)


class AddGroupArguments(ContractModel):
    name: str = Field(min_length=1)
    members: list[GroupMember] = Field(
        min_length=1,
        examples=[["123e4567-e89b-12d3-a456-426614174000"]],
    )
    uuid: str | None = Field(default=None, pattern=KICAD_UUID_PATTERN)


class AddGroupOperation(ContractModel):
    op: Literal["add_group"]
    arguments: AddGroupArguments


class GroupUuidTarget(ContractModel):
    uuid: str = Field(
        pattern=KICAD_UUID_PATTERN,
        description="Exact native KiCad group UUID from the current schematic graph.",
    )


class GroupAliasTarget(ContractModel):
    alias: str = Field(
        min_length=1,
        description="Model-facing group alias, normally the semantic block name such as block.usb.",
    )


GroupTarget = GroupUuidTarget | GroupAliasTarget


class ReplaceGroupMembersArguments(ContractModel):
    expected_members: list[GroupMember] = Field(
        min_length=1,
        description="CAS precondition: the group's complete current member set.",
    )
    members: list[GroupMember] = Field(
        min_length=1,
        description="Complete replacement member set.",
    )


class ReplaceGroupMembersOperation(ContractModel):
    op: Literal["replace_group_members"]
    target: GroupTarget
    arguments: ReplaceGroupMembersArguments


class RemoveGroupArguments(ContractModel):
    expected_members: list[GroupMember] = Field(
        min_length=1,
        description="CAS precondition: the group's complete current member set.",
    )


class RemoveGroupOperation(ContractModel):
    op: Literal["remove_group"]
    target: GroupTarget
    arguments: RemoveGroupArguments


class SetPaperArguments(ContractModel):
    size: Literal["A4", "A3", "A2", "A1", "A0"] = Field(
        description="Landscape ISO page that must contain every placed object and frame.",
    )


class SetPaperOperation(ContractModel):
    op: Literal["set_paper"]
    arguments: SetPaperArguments


class ReflowBlock(ContractModel):
    """One rigid block for ``reflow_schematic_blocks``."""

    block_id: str = Field(min_length=1, description="Semantic block id, e.g. block.u1.")
    members: list[str] = Field(
        min_length=1,
        description=("Core component references (U1, C3).  The rigid scope -- attached wires, "
                     "labels, junctions, NCs and power symbols -- is resolved from them."),
    )
    row: int | None = Field(
        default=None, ge=0,
        description=("Row index, top to bottom.  Give it on every block or on none: when no "
                     "block has a row, blocks wrap left-to-right within sheet_bounds (else the "
                     "page width).  A block without a row among blocks with rows goes to row 0."),
    )
    order: float | None = Field(
        default=None, description="Left-to-right position inside the row; defaults to list order.",
    )
    title: str | None = Field(default=None, description="Frame title used to find the block's frame.")
    padding: float = Field(default=2.54, ge=0, description="Clearance around the rigid scope, mm.")
    block_level: Literal["top_level", "subfunction"] = Field(
        default="top_level", description="Subfunction blocks move with their parent and are skipped.",
    )
    parent_block_id: str | None = Field(default=None, description="Required for a subfunction.")


PresentationOperation = Annotated[
    AddTextOperation | AddRectangleOperation | SetGraphicGeometryOperation |
    SetFieldPositionOperation | SetFieldVisibilityOperation |
    AutoplaceFieldsOperation | AddGroupOperation |
    ReplaceGroupMembersOperation | RemoveGroupOperation | SetPaperOperation,
    Field(discriminator="op"),
]


class SchematicPatchPrimitive(ContractModel):
    """A primitive edit; ``target``/``arguments`` are op-specific (see the tool description)."""

    op: Literal[
        "add_wire", "add_label", "add_no_connect", "add_junction", "add_text", "add_rectangle",
        "set_paper", "add_group", "replace_group_members", "remove_group",
        "delete_wire", "delete_label", "delete_no_connect", "delete_junction", "delete_text",
        "delete_rectangle", "set_label_orientation", "set_text_orientation",
        "edit_symbol_properties", "set_field_position", "set_field_visibility",
        "set_symbol_attributes", "transform_symbol", "translate_schematic_objects",
        "add_symbol", "delete_symbol", "annotate_symbols", "autoplace_fields",
    ]
    target: dict[str, Any] | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


#: The public op union of ``apply_atomic_schematic_patch`` / ``apply_schematic_patch``.
SchematicPatchOperation = Annotated[
    SchematicPatchPrimitive | SetGraphicGeometryOperation, Field(discriminator="op"),
]
#: Every op ``edits.apply_operations`` implements.  ``copy_power_symbol`` is internal: only the
#: shared-rail split of a rigid block move plans it.
SCHEMATIC_PATCH_OPS = frozenset(
    (*get_args(SchematicPatchPrimitive.model_fields["op"].annotation), "set_graphic_geometry",
     "copy_power_symbol"))


def dump_presentation_operations(operations: list[PresentationOperation]) -> list[dict[str, Any]]:
    return [
        item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
        for item in operations
    ]
