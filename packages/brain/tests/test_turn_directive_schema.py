"""Offline tests for TurnDirective Pydantic v2 schema."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from lingpaw.schemas import BoardPlacement, ItemAssignment, TurnDirective


def test_turn_directive_valid_roundtrip() -> None:
    payload = {
        "target_units": ["  盖伦 ", "艾希"],
        "gold_floor": 50,
        "target_level": 7,
        "board_plan": [
            {"unit": "盖伦", "row": 0, "col": 3},
            {"unit": "艾希", "row": 3, "col": 0},
        ],
        "item_plan": [
            {"item": "鬼索的狂暴之刃", "unit": "艾希", "priority": 1},
        ],
        "pet_comment": "存满 50 吃利息，慢慢 D 主 C！",
    }

    directive = TurnDirective.model_validate_json(json.dumps(payload, ensure_ascii=False))
    assert directive.target_units == ["盖伦", "艾希"]
    assert directive.gold_floor == 50
    assert directive.target_level == 7
    assert directive.board_plan[0] == BoardPlacement(unit="盖伦", row=0, col=3)
    assert directive.item_plan[0] == ItemAssignment(
        item="鬼索的狂暴之刃", unit="艾希", priority=1
    )
    assert directive.pet_comment == "存满 50 吃利息，慢慢 D 主 C！"


def test_turn_directive_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        TurnDirective.model_validate(
            {
                "target_units": [],
                "gold_floor": 30,
                "target_level": 6,
                "board_plan": [],
                "item_plan": [],
                "pet_comment": "稳住血量。",
                "unexpected_key": "nope",
            }
        )

    with pytest.raises(ValidationError):
        BoardPlacement.model_validate({"unit": "盖伦", "row": 0, "col": 0, "extra": 1})

    with pytest.raises(ValidationError):
        ItemAssignment.model_validate({"item": "大剑", "unit": "盖伦", "extra": 1})


def test_turn_directive_validates_bounds_and_duplicates() -> None:
    base = {
        "target_units": ["盖伦"],
        "gold_floor": 20,
        "target_level": 5,
        "board_plan": [],
        "item_plan": [],
        "pet_comment": "冲！",
    }

    with pytest.raises(ValidationError):
        TurnDirective.model_validate({**base, "gold_floor": -1})

    with pytest.raises(ValidationError):
        TurnDirective.model_validate({**base, "target_level": 11})

    with pytest.raises(ValidationError):
        TurnDirective.model_validate({**base, "pet_comment": "   "})

    with pytest.raises(ValidationError):
        TurnDirective.model_validate({**base, "target_units": ["  "]})

    with pytest.raises(ValidationError):
        TurnDirective.model_validate(
            {
                **base,
                "board_plan": [
                    {"unit": "盖伦", "row": 0, "col": 2},
                    {"unit": "艾希", "row": 0, "col": 2},
                ],
            }
        )

    with pytest.raises(ValidationError):
        BoardPlacement.model_validate({"unit": "盖伦", "row": 4, "col": 0})

    with pytest.raises(ValidationError):
        BoardPlacement.model_validate({"unit": "盖伦", "row": 0, "col": 7})


def test_schema_and_openai_tool_definition() -> None:
    schema = TurnDirective.json_schema()
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    for field_name in (
        "target_units",
        "gold_floor",
        "target_level",
        "board_plan",
        "item_plan",
        "pet_comment",
    ):
        assert field_name in schema["properties"]

    tool = TurnDirective.openai_tool_definition()
    assert tool["type"] == "function"
    assert tool["function"]["name"] == "emit_turn_directive"
    assert tool["function"]["parameters"] == schema
