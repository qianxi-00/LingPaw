"""Strict Pydantic v2 schema for LLM turn-level tactical directives."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BoardPlacement(BaseModel):
    """Desired hero placement on the 4x7 hex board."""

    model_config = ConfigDict(extra="forbid")

    unit: str = Field(..., min_length=1, max_length=64, description="Hero name or unit ID.")
    row: int = Field(..., ge=0, le=3, description="Board row index (0=frontline .. 3=backline).")
    col: int = Field(..., ge=0, le=6, description="Board column index (0..6).")

    @field_validator("unit")
    @classmethod
    def _strip_unit(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("unit must not be blank")
        return stripped


class ItemAssignment(BaseModel):
    """Desired item-to-hero assignment."""

    model_config = ConfigDict(extra="forbid")

    item: str = Field(..., min_length=1, max_length=64, description="Item or component name/ID.")
    unit: str = Field(..., min_length=1, max_length=64, description="Target hero name or unit ID.")
    priority: int = Field(default=1, ge=1, le=5, description="Assignment priority (1=highest).")

    @field_validator("item", "unit")
    @classmethod
    def _strip_non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("field must not be blank")
        return stripped


class TurnDirective(BaseModel):
    """Turn-level strategic/tactical directive emitted by the LLM planner (plan §3.2)."""

    model_config = ConfigDict(extra="forbid")

    target_units: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Priority hero names or unit IDs to buy/hold during shop rolls.",
    )
    gold_floor: int = Field(
        ...,
        ge=0,
        le=100,
        description="Minimum gold reserve to maintain for interest/economy.",
    )
    target_level: int = Field(
        ...,
        ge=1,
        le=10,
        description="Target player level for this preparation turn.",
    )
    board_plan: list[BoardPlacement] = Field(
        default_factory=list,
        max_length=12,
        description="Desired hero positions on the 4x7 board.",
    )
    item_plan: list[ItemAssignment] = Field(
        default_factory=list,
        max_length=12,
        description="Planned item assignments to heroes.",
    )
    pet_comment: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="Short in-character commentary for the desktop pet.",
    )

    @field_validator("target_units")
    @classmethod
    def _clean_target_units(cls, units: list[str]) -> list[str]:
        cleaned: list[str] = []
        for unit in units:
            stripped = unit.strip()
            if not stripped:
                raise ValueError("target_units entries must not be blank")
            cleaned.append(stripped)
        return cleaned

    @field_validator("board_plan")
    @classmethod
    def _unique_board_coords(cls, placements: list[BoardPlacement]) -> list[BoardPlacement]:
        seen: set[tuple[int, int]] = set()
        for placement in placements:
            coord = (placement.row, placement.col)
            if coord in seen:
                msg = f"duplicate board coordinate: row={placement.row}, col={placement.col}"
                raise ValueError(msg)
            seen.add(coord)
        return placements

    @field_validator("pet_comment")
    @classmethod
    def _strip_comment(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("pet_comment must not be blank")
        return stripped

    @classmethod
    def json_schema(cls) -> dict[str, Any]:
        """Return the JSON Schema dictionary for this directive."""
        return cls.model_json_schema()

    @classmethod
    def openai_tool_definition(
        cls,
        *,
        name: str = "emit_turn_directive",
        description: str = (
            "Emit the structured TurnDirective for the current preparation turn."
        ),
    ) -> dict[str, Any]:
        """Return an OpenAI-compatible function tool definition for `TurnDirective`."""
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": cls.json_schema(),
            },
        }
