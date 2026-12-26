from __future__ import annotations

from typing import Any, cast

import pytest
from pydantic import BaseModel

from elspeth.web.catalog.knob_schema import (
    KnobSchema,
    KnobSchemaLoweringError,
    VisibilityPredicate,
    lower_discriminated_to_knob_schema,
    validate_knob_schema,
)


def _ks_with_predicate(predicate: dict[str, Any]) -> KnobSchema:
    return {
        "fields": [
            {
                "name": "x",
                "label": "x",
                "kind": "enum",
                "enum": ["a", "b"],
                "required": True,
                "nullable": False,
            },
            {
                "name": "y",
                "label": "y",
                "kind": "text",
                "required": False,
                "nullable": False,
                "visible_when": cast(VisibilityPredicate, predicate),
            },
        ]
    }


def test_well_formed_predicate_validates() -> None:
    ks = _ks_with_predicate({"field": "x", "equals": "a"})
    validate_knob_schema(ks, plugin_kind="t", plugin_name="p")


def test_extra_keys_rejected() -> None:
    ks = _ks_with_predicate({"field": "x", "equals": "a", "operator": "and"})
    with pytest.raises(KnobSchemaLoweringError) as exc:
        validate_knob_schema(ks, plugin_kind="t", plugin_name="p")
    assert "keys" in exc.value.constraint.lower()


def test_missing_keys_rejected() -> None:
    ks = _ks_with_predicate({"field": "x"})
    with pytest.raises(KnobSchemaLoweringError):
        validate_knob_schema(ks, plugin_kind="t", plugin_name="p")


@pytest.mark.parametrize("key", ["visible_when", "required_when"])
@pytest.mark.parametrize(
    "predicate", [{"field": "x", "equals": 1}, {"field": "x", "equals": True}, {"field": "x", "equals": None}, {"field": 1, "equals": "a"}]
)
def test_a_predicate_that_is_not_text_is_rejected(key: str, predicate: dict[str, Any]) -> None:
    schema: Any = _ks_with_predicate({"field": "x", "equals": "a"})
    gated = schema["fields"][1]
    del gated["visible_when"]
    gated[key] = predicate
    with pytest.raises(KnobSchemaLoweringError) as exc:
        validate_knob_schema(schema, plugin_kind="t", plugin_name="p")
    assert exc.value.constraint == f"{key} has a 'field' or 'equals' that is not text"


@pytest.mark.parametrize(("variant", "sound"), [("one", True), (1, False), (None, False)])
def test_a_variant_is_named_with_text(variant: Any, sound: bool) -> None:
    class Options(BaseModel):
        size: int = 1

    class Plugin:
        @classmethod
        def discriminated_variants(cls) -> tuple[str, dict[Any, type[BaseModel]]]:
            return "mode", {variant: Options}

    if sound:
        schema = lower_discriminated_to_knob_schema(Plugin, plugin_kind="t", plugin_name="p")
        assert schema["fields"][1]["visible_when"] == {"field": "mode", "equals": "one"}
        return
    with pytest.raises(KnobSchemaLoweringError) as exc:
        lower_discriminated_to_knob_schema(Plugin, plugin_kind="t", plugin_name="p")
    assert "variant key" in exc.value.constraint


def test_forward_reference_rejected() -> None:
    ks: KnobSchema = {
        "fields": [
            {
                "name": "y",
                "label": "y",
                "kind": "text",
                "required": False,
                "nullable": False,
                "visible_when": {"field": "x", "equals": "a"},
            },
            {
                "name": "x",
                "label": "x",
                "kind": "enum",
                "enum": ["a"],
                "required": True,
                "nullable": False,
            },
        ]
    }
    with pytest.raises(KnobSchemaLoweringError) as exc:
        validate_knob_schema(ks, plugin_kind="t", plugin_name="p")
    assert "forward" in exc.value.constraint.lower()


def test_unknown_field_reference_rejected() -> None:
    ks = _ks_with_predicate({"field": "nonexistent", "equals": "a"})
    with pytest.raises(KnobSchemaLoweringError):
        validate_knob_schema(ks, plugin_kind="t", plugin_name="p")


def test_nested_visibility_rejected() -> None:
    ks: KnobSchema = {
        "fields": [
            {
                "name": "x",
                "label": "x",
                "kind": "enum",
                "enum": ["a"],
                "required": True,
                "nullable": False,
            },
            {
                "name": "y",
                "label": "y",
                "kind": "text",
                "required": False,
                "nullable": False,
                "visible_when": {"field": "x", "equals": "a"},
            },
            {
                "name": "z",
                "label": "z",
                "kind": "text",
                "required": False,
                "nullable": False,
                "visible_when": {"field": "y", "equals": "anything"},
            },
        ]
    }
    with pytest.raises(KnobSchemaLoweringError) as exc:
        validate_knob_schema(ks, plugin_kind="t", plugin_name="p")
    assert "nest" in exc.value.constraint.lower()
