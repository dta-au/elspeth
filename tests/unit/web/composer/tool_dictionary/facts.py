"""Read the response types and the declared inputs of the approval route for focused tests."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import fields, is_dataclass
from enum import StrEnum
from types import NoneType, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    NotRequired,
    ReadOnly,
    Required,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel, JsonValue

from elspeth.web.composer.response_contracts import ResponseContract, SelectedResponseContract
from elspeth.web.composer.tools._generation_schema_response import (
    SchemaSecretRequirementWire,
)
from elspeth.web.composer.tools.declarations import ToolDeclaration
from elspeth.web.composer.tools.mutation_responses import FrozenItems, MutationResponseContract
from elspeth.web.sessions.routes.composer import proposals
from elspeth.web.sessions.schemas import AcceptProposalRequest

type _Path = tuple[str, ...]


class Presence(StrEnum):
    """Whether a position can be there, judged only where the object that holds it is there."""

    ALWAYS = "always"
    OPTIONAL = "optional"
    NEVER = "never"


def _presence(schema: dict[str, Any]) -> dict[_Path, Presence]:
    """Classify each position of a parsed response. A null counts as absent, and so does a key that one variant omits."""

    def nullable(node: dict[str, Any], active: frozenset[str]) -> bool:
        if "$ref" in node:
            ref = node["$ref"]
            return ref not in active and nullable(schema["$defs"][ref.removeprefix("#/$defs/")], active | {ref})
        branches = [branch for keyword in ("anyOf", "oneOf") if keyword in node for branch in node[keyword]]
        # A schema that names no type at all accepts null as well.
        unconstrained = not branches and not node.keys() & {"type", "enum", "const", "allOf"}
        return unconstrained or node.get("type") == "null" or any(nullable(branch, active) for branch in branches)

    def walk(node: dict[str, Any], active: frozenset[str]) -> dict[_Path, Presence]:
        found: dict[_Path, Presence] = {}
        if "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/$defs/") or ref in active:
                raise ValueError(f"unsupported response schema: {ref}")
            found.update(walk(schema["$defs"][ref.removeprefix("#/$defs/")], active | {ref}))
        for key, child in node.get("properties", {}).items():
            if key not in node.get("required", ()) and ("default" not in child or child["default"] is not None):
                # A default of null reads as absent whether the answer writes it or leaves it out. Any other default
                # would depend on the writer, and the schema alone could not say whether the position can be absent.
                raise ValueError(f"unsupported response default: {key}")
            always = key in node.get("required", ()) and not nullable(child, frozenset())
            found[(key,)] = Presence.ALWAYS if always else Presence.OPTIONAL
            found.update({(key, *path): presence for path, presence in walk(child, active).items()})
        for members in (node.get("items"), node.get("additionalProperties")):
            if isinstance(members, dict):
                found.update({("*", *path): presence for path, presence in walk(members, active).items()})
        for keyword in ("anyOf", "oneOf"):
            if keyword in node:
                found.update(_either([walk(branch, active) for branch in node[keyword] if branch.get("type") != "null"]))
        if "allOf" in node:
            raise ValueError("unsupported response schema: allOf")
        return found

    return walk(schema, frozenset())


def _either(variants: list[dict[_Path, Presence]]) -> dict[_Path, Presence]:
    """Join variants. A position is certain only if every variant that has the object around it is certain of it."""
    joined: dict[_Path, Presence] = {}
    for path in dict.fromkeys(path for variant in variants for path in variant):
        parent = path[:-1]
        while parent and parent[-1] == "*":
            parent = parent[:-1]
        around = [variant for variant in variants if not parent or parent in variant]
        certain = all(variant.get(path) is Presence.ALWAYS for variant in around)
        joined[path] = Presence.ALWAYS if certain else Presence.OPTIONAL
    return joined


# The inventory module imports this type only for the type checker, because its owner imports the inventory module.
_IMPORTED_FOR_CHECKING = {"SchemaSecretRequirementWire": SchemaSecretRequirementWire}


def _below(paths: dict[_Path, Presence], *way: str) -> dict[_Path, Presence]:
    return {(*way, *path): presence for path, presence in paths.items()}


def _is_union(kind: Any) -> bool:
    return get_origin(kind) in (Union, UnionType)


def _can_be_null(kind: Any) -> bool:
    """Whether a value of this type can be null. Plain JSON can, and a caller cannot tell null from a missing key."""
    if isinstance(kind, TypeAliasType):
        return kind is JsonValue or _can_be_null(kind.__value__)
    if get_origin(kind) in (Annotated, Required, NotRequired, ReadOnly):
        return _can_be_null(get_args(kind)[0])
    if get_origin(kind) is Literal:
        return None in get_args(kind)
    return kind in (None, NoneType, Any, object) or (_is_union(kind) and any(_can_be_null(branch) for branch in get_args(kind)))


def _shape(kind: Any, active: AbstractSet[Any] = frozenset()) -> dict[_Path, Presence]:
    """The positions below a value of one owned type. Nobody promises what plain JSON contains, so it has none."""

    def child(hint: Any) -> dict[_Path, Presence]:
        return _shape(hint, active)

    if kind in (JsonValue, Any, object):
        return {}
    if isinstance(kind, TypeAliasType):
        return child(kind.__value__)
    origin, inner = get_origin(kind), get_args(kind)
    if origin in (Annotated, Required, NotRequired, ReadOnly):
        return child(inner[0])
    if _is_union(kind):
        return _either([child(branch) for branch in inner if branch is not NoneType])
    if origin is Literal or (isinstance(kind, type) and issubclass(kind, (str, int, float, NoneType))):
        return {}
    if origin in (list, dict, frozenset, Mapping, Sequence, FrozenItems):
        return _below(child(inner[-1]), "*")
    if origin is tuple:
        return _below(_either([child(member) for member in inner if member is not Ellipsis]), "*")
    if not isinstance(kind, type) or kind in active:
        raise ValueError(f"unsupported response type: {kind}")
    found: dict[_Path, Presence] = {}
    for key, hint, always in _members(kind):
        found[(key,)] = Presence.ALWAYS if always and not _can_be_null(hint) else Presence.OPTIONAL
        found.update(_below(_shape(hint, {*active, kind}), key))
    return found


def _members(kind: Any) -> Iterator[tuple[str, Any, bool]]:
    """The keys of an owned record as a caller reads them, each with its type and whether it is always written."""
    if not (issubclass(kind, BaseModel) or is_typeddict(kind) or is_dataclass(kind)):
        return
    hints = get_type_hints(kind, localns=_IMPORTED_FOR_CHECKING, include_extras=True)
    if issubclass(kind, BaseModel):
        for name, field in kind.model_fields.items():
            if not field.is_required() and field.get_default(call_default_factory=True) is not None:
                raise ValueError(f"unsupported response default: {name}")
            yield field.alias or name, hints[name], field.is_required()
    elif is_typeddict(kind):
        for key, hint in hints.items():
            # The class itself knows only its own totality. What stands around one type is not resolved there.
            stated = get_origin(hint)
            yield key, hint, stated is Required or (stated is not NotRequired and key in kind.__required_keys__)
    else:
        # The writer of an owned record writes all of it.
        for field in fields(kind):
            yield field.name, hints[field.name], True


def _answer_type(contract: ResponseContract) -> Any:
    """The type of what the last step writes for a caller. If that is plain JSON, the owned value that it writes."""
    if isinstance(contract, SelectedResponseContract):
        written = get_type_hints(contract.encode).get("return", JsonValue)
        return get_type_hints(contract.parse)["return"] if written is JsonValue else written
    written = get_type_hints(get_type_hints(contract.admit)["return"].to_wire)["return"]
    if written is JsonValue:
        raise ValueError("no qualified response owner")
    return written


def _data_leaves(tool: ToolDeclaration) -> dict[_Path, Presence]:
    """The tool's own positions below ``data``, and ``data`` itself."""
    contract = tool.response_contract
    if contract is None:
        raise ValueError(f"{tool.name}: no qualified response owner")
    if isinstance(contract, MutationResponseContract):
        success = _either([_presence(model.model_json_schema()) for model in contract.success])
        failure = _either([_presence(model.model_json_schema()) for model in contract.failure])
        # Success decides what a write always sends. A refusal adds its own keys, which a success does not have.
        extra = {path: presence if len(path) > 1 else Presence.OPTIONAL for path, presence in failure.items() if path not in success}
        root = Presence.ALWAYS if contract.success and not contract.optional else Presence.OPTIONAL
        if not contract.success and not contract.failure:
            root = Presence.NEVER
        own = {**success, **extra}
    else:
        # A read always answers with data. The type says what is in it, and no recording may show anything else.
        own, root = _shape(_answer_type(contract)), Presence.ALWAYS
    return {("data",): root, **{("data", *path): presence for path, presence in own.items()}}


def accept_request_fields() -> tuple[tuple[str, str], ...]:
    """Declared inputs of the accept route and its dependencies, preserving duplicates.

    This cannot see direct Request reads or another route. Every acceptance recorder must compare
    the stored arguments with those delivered to the tool.
    """
    (route,) = (
        route
        for route in proposals.router.routes
        if isinstance(route, APIRoute) and route.path.endswith("/proposals/{proposal_id}/accept") and "POST" in route.methods
    )
    asked = get_flat_dependant(route.dependant)
    found = [
        (place, field.alias)
        for place, params in (
            ("path", asked.path_params),
            ("query", asked.query_params),
            ("header", asked.header_params),
            ("cookie", asked.cookie_params),
        )
        for field in params
    ]
    if len(asked.body_params) != 1:
        return ()
    body = asked.body_params[0].field_info
    if (
        body.annotation != AcceptProposalRequest | None
        or body.is_required()
        or body.embed
        or AcceptProposalRequest.model_config["extra"] != "forbid"
    ):
        return ()
    for name, field in AcceptProposalRequest.model_fields.items():
        if field.is_required() or field.annotation != str | None or not isinstance(field.validation_alias, str | None):
            return ()
        found.append(("body", field.validation_alias or name))
    return tuple(sorted(found))
