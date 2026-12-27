"""Evidence for one argument rule, including rules inside a failed choice of schemas."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from functools import lru_cache

from jsonschema import Draft202012Validator, FormatChecker, ValidationError, validators
from pydantic import JsonValue

from elspeth.web.composer.tool_dictionary.records import SchemaDocument

type Address = tuple[str, ...]

# Pydantic also emits field bounds under their Python names on nullable numeric branches.
_Validator = validators.create(
    Draft202012Validator.META_SCHEMA,
    {
        **Draft202012Validator.VALIDATORS,
        "gt": Draft202012Validator.VALIDATORS["exclusiveMinimum"],
        "ge": Draft202012Validator.VALIDATORS["minimum"],
    },
)
_FORMATS = FormatChecker()


def _isolated(errors: Iterable[ValidationError]) -> set[Address]:
    """Only descend through an isolated refusal. The validator puts each failed branch in its own context."""
    broken: dict[Address, ValidationError] = {}
    for error in errors:
        path = tuple(map(str, error.absolute_schema_path))
        if error.validator == "required" and isinstance(error.instance, dict) and isinstance(error.validator_value, list):
            for name in error.validator_value:
                if name not in error.instance:
                    broken[(*path, name)] = error
        else:
            if path in broken and broken[path].absolute_path != error.absolute_path:
                return set()  # Two different array items or map values failed at this address.
            broken[path] = error
    found: set[Address] = set()
    for path, error in broken.items():
        # Wrong types also miss a literal or an object choice. An empty identifier also misses its required first letter.
        beside = set(broken) - {path}
        if (
            not beside
            or (error.validator == "type" and beside <= {(*path[:-1], key) for key in ("enum", "const")})
            or (error.parent is None and error.validator == "type" and beside == {(*path[:-1], "anyOf")})
            or (error.parent is None and error.validator == "minLength" and error.instance == "" and beside == {(*path[:-1], "pattern")})
        ):
            found.add(path)
        elif error.parent is not None or error.validator != "anyOf" or beside != {(*path[:-1], "type")}:
            continue
        if error.validator == "not" and isinstance(error.validator_value, dict) and error.validator_value.keys() == {"enum"}:
            found.add((*path, "enum"))
        if error.validator not in ("anyOf", "oneOf"):
            continue
        branches: dict[str, list[ValidationError]] = defaultdict(list)
        for detail in error.context:
            branches[str(detail.relative_schema_path[0])].append(detail)
        tag = error.schema.get("discriminator") if isinstance(error.schema, dict) else None
        for index, details in branches.items():
            isolated = _isolated(details)
            found.update(isolated)
            if tag and isinstance(error.instance, dict):
                key = tag["propertyName"]
                if (*path, index, "properties", key, "const") in isolated and error.instance[key] not in tag["mapping"]:
                    found.add((*path[:-1], "discriminator"))
    return found


def refusals(document: SchemaDocument, value: JsonValue, *, wire: bool = False) -> tuple[bool, set[Address]]:
    """Whether the value is invalid and which constraints its refusal demonstrates."""
    schema = json.loads(document.json_text)
    # Wire conformance is exactly the comparison made by wire_projection.
    validator = Draft202012Validator(schema) if wire else _Validator(schema, format_checker=_FORMATS)
    errors = list(validator.iter_errors(value))
    return bool(errors), _isolated(errors)


@lru_cache(maxsize=128)
def possible_refusals(document: SchemaDocument) -> frozenset[Address]:
    """Require a concrete counterexample before moving a duty. These probes give no credit to a claim.

    Start with valid siblings and vary one position at a time. Unsupported constraints stay ineligible for exemption.
    """
    schema = json.loads(document.json_text)
    validator = _Validator(schema, format_checker=_FORMATS)

    def examples(node: JsonValue) -> Iterator[JsonValue]:
        if not isinstance(node, dict):
            yield None
            return
        if "$ref" in node:
            yield from examples(schema["$defs"][str(node["$ref"]).removeprefix("#/$defs/")])
            return
        for keyword in ("anyOf", "oneOf"):
            choices = node.get(keyword)
            if isinstance(choices, list):
                for branch in choices:
                    yield from examples(branch)
        properties = node.get("properties")
        if isinstance(properties, dict):
            valid = {key: sample(child) for key, child in properties.items()}
            yield valid
            yield {**valid, "extra": True}
            for key, child in properties.items():
                yield {k: v for k, v in valid.items() if k != key}
                for other in examples(child):
                    yield {**valid, key: other}
        if "items" in node:
            child = node["items"]
            for member in examples(child):
                yield [member]
            maximum = node.get("maxItems")
            if isinstance(maximum, int) and maximum <= 1000:
                yield [sample(child)] * (maximum + 1)
        extra = node.get("additionalProperties")
        if isinstance(extra, dict):
            for item in examples(extra):
                yield {"key": item}
        if "const" in node:
            yield node["const"]
        choices = node.get("enum")
        if isinstance(choices, list):
            yield from choices
        excluded = node.get("not")
        if isinstance(excluded, dict):
            yield from examples(excluded)
        yield from ("x", 1, True, {}, [], None, 0, -1, "", "!", "a" * 64, "00000000-0000-4000-8000-000000000001")

    def sample(node: JsonValue) -> JsonValue:
        check = validator.evolve(schema=node)
        for trial in examples(node):
            if check.is_valid(trial):
                return trial
        raise ValueError("no valid value for a retained refusal probe")

    sample(schema)  # The admitted half of a constraint also needs a possible call.
    found: set[Address] = set()
    for value in examples(schema):
        found.update(_isolated(validator.iter_errors(value)))
    return frozenset(found)
