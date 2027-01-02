"""A schema speaks the same column names at every boundary."""

from __future__ import annotations

import json
from typing import Literal

import pytest
from pydantic import Field, ValidationError

from elspeth.contracts.data import PluginSchema, check_compatibility
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.transform_contract import create_output_contract_from_schema
from elspeth.core.dag.schema_factory import build_coalesce_schema
from elspeth.core.dag.schema_validation import row_union_schema_configs_compatible
from elspeth.engine.executors.sink_refusal import schema_refusal
from elspeth.engine.orchestrator.schema_reconstruction import reconstruct_schema_from_json
from elspeth.plugins.infrastructure.base import _demote_required_model_fields
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config


def _config(*fields: str, mode: str = "fixed") -> SchemaConfig:
    return SchemaConfig.from_dict({"mode": mode, "fields": list(fields)})


@pytest.mark.parametrize("declared", [False, True])
def test_row_operations_keep_method_and_storage_names_as_data(declared: bool) -> None:
    names = (
        "keys",
        "items",
        "get",
        "copy",
        "values",
        "model_extra",
        "row_fields",
        "row_name",
        "model_dump",
        "to_row",
        "__dict__",
        "__iter__",
        "__pydantic_extra__",
        "__pydantic_serializer__",
    )
    values = {name: str(index) for index, name in enumerate(names)}
    fields = [f"{name}: str" for name in names] if declared else []
    schema = create_schema_from_config(_config("_id: int", *fields, mode="flexible"), "Read")
    data = {"_id": 7, "column_0": "extra", **values}
    row = schema.model_validate(data)
    assert dict(iter(row)) == row.to_row() == json.loads(row.model_dump_json()) == data
    assert row == schema.model_validate(data)
    for name in data:
        assert row != schema.model_validate(data | {name: 8 if name == "_id" else "changed"})


@pytest.mark.parametrize("mode", ["observed", "flexible", "fixed"])
@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_keys_column_still_checks_non_finite_numbers(mode: str, bad: float) -> None:
    if mode == "observed":
        config = SchemaConfig.from_dict({"mode": mode})
    elif mode == "flexible":
        config = _config("id: int", mode=mode)
    else:
        config = _config("id: int", "keys: any")
    schema = create_schema_from_config(config, "Read")
    with pytest.raises(ValidationError) as refused:
        schema.model_validate({"id": 7, "keys": [bad]})
    (error,) = refused.value.errors()
    assert error["type"] == "non_canonical_number"
    assert error["ctx"]["path"] == "$.keys[0]"


@pytest.mark.parametrize(
    "key",
    [
        "id",
        "_id",
        "__id",
        "_",
        "__base__",
        "model_score",
        "model_config",
        "model_validate",
        "model_dump",
        "schema",
        "copy",
        "json",
        "to_row",
    ],
)
def test_declared_name_in_rows_schemas_and_errors(key: str) -> None:
    schema = create_schema_from_config(_config(f"{key}: int"), "Read")
    typed = schema.model_validate({key: "7"})
    assert typed.to_row() == typed.model_dump() == json.loads(typed.model_dump_json()) == {key: 7}
    modes: tuple[Literal["validation", "serialization"], ...] = ("validation", "serialization")
    for mode in modes:
        public = schema.model_json_schema(mode=mode)
        assert list(public["properties"]) == public["required"] == [key]
        assert public["properties"][key]["type"] == "integer"
    (field,) = create_output_contract_from_schema(schema).fields
    assert field.normalized_name == field.original_name == key
    assert field.required and field.python_type is int
    with pytest.raises(ValidationError) as wrong:
        schema.model_validate({key: "7"}, strict=True)
    assert wrong.value.errors()[0]["loc"] == (key,)
    assert safe_validation_error_text(wrong.value, schema) == f"1 validation error: {key}: [int_type]"
    assert schema_refusal(wrong.value, schema)[1] == (key,)


def test_an_extra_column_with_the_attribute_name_is_independent() -> None:
    schema = create_schema_from_config(_config("_id: int", mode="flexible"), "Read")
    (internal,) = schema.model_fields
    assert internal != "_id"
    assert internal not in json.dumps(schema.model_json_schema())
    with pytest.raises(ValidationError) as missing:
        schema.model_validate({internal: 1})
    assert safe_validation_error_text(missing.value, schema) == "1 validation error: _id: [missing]"
    values = {"_id": 7, internal: "extra"}
    for model in (schema, reconstruct_schema_from_json(schema.model_json_schema())):
        row = model.model_validate(values)
        assert dict(row) == row.to_row() == row.model_dump() == values
    fixed = create_schema_from_config(_config("_id: int"), "Fixed")
    with pytest.raises(ValidationError) as extra:
        fixed.model_validate(values)
    assert safe_validation_error_text(extra.value, fixed) == "1 validation error: [undeclared]: [extra_forbidden]"
    declared = create_schema_from_config(_config("_id: int", f"{internal}: str"), "Both")
    assert declared.model_validate(values).to_row() == values
    for name in values:
        with pytest.raises(ValidationError) as refused:
            schema.model_validate(values | {name: 2**60})
        assert refused.value.errors()[0]["ctx"]["path"] == f"$.{name}"


def test_an_optional_column_keeps_its_default_and_its_type() -> None:
    schema = create_schema_from_config(_config("_score: int?"), "OptionalScore")
    restored = reconstruct_schema_from_json(schema.model_json_schema())
    for model in (schema, restored):
        assert model.model_validate({}).to_row() == {"_score": None}
        assert model.model_validate({"_score": "7"}).to_row() == {"_score": 7}
        with pytest.raises(ValidationError) as refused:
            model.model_validate({"_score": "bad"})
        assert refused.value.errors()[0]["loc"] == ("_score",)


def test_coalesce_and_demotion_keep_public_types_and_constraints() -> None:
    config = _config("_score: float")
    wrong = _config("_score: str")
    producer = build_coalesce_schema(config)
    consumer = create_schema_from_config(config, "Read", allow_coercion=False)
    assert check_compatibility(producer, consumer).compatible
    mismatch = check_compatibility(producer, create_schema_from_config(wrong, "Wrong"))
    assert mismatch.type_mismatches == (("_score", "str", "float"),)
    assert row_union_schema_configs_compatible(config, config)[0]
    assert not row_union_schema_configs_compatible(config, wrong)[0]
    demoted = _demote_required_model_fields(consumer, frozenset({"_score"}))
    assert demoted.model_validate({}).to_row() == {"_score": None}
    assert demoted.model_validate({"_score": 1.5}).to_row() == {"_score": 1.5}
    for bad in ("1.5", None, float("inf")):
        with pytest.raises(ValidationError) as refused:
            demoted.model_validate({"_score": bad})
        assert refused.value.errors()[0]["loc"] == ("_score",)


def test_reconstruction_preserves_nested_names() -> None:
    class Item(PluginSchema):
        score: int = Field(alias="_score")

    class Envelope(PluginSchema):
        items: list[Item] = Field(alias="_items")

    restored = reconstruct_schema_from_json(Envelope.model_json_schema())
    row = {"_items": [{"_score": 42}]}
    assert restored.model_validate(row).to_row() == row
    with pytest.raises(ValidationError) as wrong:
        restored.model_validate({"_items": [{"_score": "invalid"}]})
    assert wrong.value.errors()[0]["loc"] == ("_items", 0, "_score")
