"""Derive reference-tool obligations from the imported owners before loading any cases."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import fields, is_dataclass
from functools import lru_cache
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
from scripts.cicd.composer_teaching import teaching_blocks

from elspeth.composer_mcp.server import SESSION_TOOL_RESPONSES
from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS, SESSION_TOOL_EFFECTS, SESSION_TOOL_MODELS
from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.discovery_response import BOUNDED_READS_WITHOUT_VALIDATION, AdmittedDiscoveryPayload
from elspeth.web.composer.pipeline_planner import _tool_information_keys, planner_tool_definitions
from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
from elspeth.web.composer.prompts import build_system_prompt
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.response_contracts import ResponseContract, SelectedResponseContract
from elspeth.web.composer.tool_batch import _ProposalPayload
from elspeth.web.composer.tool_dictionary import owners
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EntryPath,
    Lifecycle,
    Reach,
    SurfaceCapability,
    SurfaceKey,
    eligibility_for,
)
from elspeth.web.composer.tool_dictionary.floor import CarriedEnvelope, Presence, ResultLeaf, StoredCall, SurfaceFacts
from elspeth.web.composer.tool_dictionary.records import InventoryRecord, SchemaDocument
from elspeth.web.composer.tools._common import ToolResultPayload
from elspeth.web.composer.tools._dispatch import _ALL_MUTATION_TOOL_NAMES
from elspeth.web.composer.tools._generation_schema_response import (
    PLUGIN_SCHEMA_RESPONSE_CONTRACT,
    SchemaSecretRequirementWire,
)
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME, should_augment_with_plugin_schemas
from elspeth.web.composer.tools.declarations import ToolDeclaration, ToolKind
from elspeth.web.composer.tools.discovery import is_blob_store_only_mutation_tool, is_cacheable_discovery_tool
from elspeth.web.composer.tools.generation import EXPRESSION_GRAMMAR_RESPONSE_CONTRACT, get_expression_grammar
from elspeth.web.composer.tools.mutation_responses import FrozenItems, MutationResponseContract
from elspeth.web.composer.tools.wire_projection import _WIRE_TOOL_DEFS, StripNull
from elspeth.web.sessions.routes.composer import proposals
from elspeth.web.sessions.schemas import AcceptProposalRequest, CompositionProposalResponse

type _Path = tuple[str, ...]
_MCP_TRANSPORT = (("isError",), ("content", "*", "type"), ("content", "*", "text"))
PLANNER_SCHEMA_KEYS = frozenset(field.name for field in fields(PlannerPluginContract))

# The planner names the information of a call by its arguments. Only the reads of one file need an argument for that, and
# the others do not look at it.
_ANY_READ = ReceivedToolArguments({"blob_id": "00000000-0000-4000-8000-000000000001"})


def _payload_paths(schema: type, prefix: _Path = ()) -> Iterator[_Path]:
    """Follow owned nested records, including records inside lists and keyed maps."""
    required, optional = resolve_payload_schema_key_sets(schema)
    hints = get_type_hints(schema)
    for key in sorted(required | optional):
        path = (*prefix, key)
        yield path
        child = hints[key]
        while get_origin(child) in (list, dict):
            child = get_args(child)[-1]
            path = (*path, "*")
        if is_typeddict(child):
            yield from _payload_paths(child, path)


def _properties(schema: dict[str, Any]) -> Iterator[tuple[_Path, dict[str, Any]]]:
    """Resolve local model definitions at each use, keeping both discriminated arms."""

    def walk(node: dict[str, Any], path: _Path, active: frozenset[str]) -> Iterator[tuple[_Path, dict[str, Any]]]:
        if "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/$defs/") or ref in active:
                raise ValueError(f"unsupported reference-tool schema: {ref}")
            yield from walk(schema["$defs"][ref.removeprefix("#/$defs/")], path, active | {ref})
        if "properties" in node:
            for key, child in node["properties"].items():
                yield (*path, key), child
                yield from walk(child, (*path, key), active)
        if "items" in node:
            yield from walk(node["items"], (*path, "*"), active)
        for keyword in ("anyOf", "oneOf", "allOf"):
            if keyword in node:
                for branch in node[keyword]:
                    yield from walk(branch, path, active)

    yield from walk(schema, (), frozenset())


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


def _shape(
    kind: Any, active: AbstractSet[Any] = frozenset(), *, scalars: set[_Path] | None = None, path: _Path = ()
) -> dict[_Path, Presence]:
    """The positions below a value of one owned type. Nobody promises what plain JSON contains, so it has none."""

    def child(hint: Any, *way: str) -> dict[_Path, Presence]:
        return _shape(hint, active, scalars=scalars, path=(*path, *way))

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
        if scalars is not None:
            scalars.add(path)
        return {}
    if origin in (list, dict, frozenset, Mapping, Sequence, FrozenItems):
        return _below(child(inner[-1], "*"), "*")
    if origin is tuple:
        return _below(_either([child(member, "*") for member in inner if member is not Ellipsis]), "*")
    if not isinstance(kind, type) or kind in active:
        raise ValueError(f"unsupported response type: {kind}")
    found: dict[_Path, Presence] = {}
    for key, hint, always in _members(kind):
        found[(key,)] = Presence.ALWAYS if always and not _can_be_null(hint) else Presence.OPTIONAL
        found.update(_below(_shape(hint, {*active, kind}, scalars=scalars, path=(*path, key)), key))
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


@lru_cache(maxsize=256)
def scalar_paths(name: str, projection: str, staged: bool) -> frozenset[_Path]:
    """Positions whose owner promises a scalar, including items of typed lists and maps."""
    scalars: set[_Path] = set()
    if name in SESSION_TOOL_RESPONSES:
        for response in SESSION_TOOL_RESPONSES[name]:
            _shape(response, scalars=scalars)
    else:
        contract = _DECLARATIONS_BY_NAME[name].response_contract
        assert contract is not None
        if isinstance(contract, MutationResponseContract):
            for model in contract.success:
                _shape(model, scalars=scalars, path=("data",))
        elif projection == "planner" and contract is PLUGIN_SCHEMA_RESPONSE_CONTRACT:
            _shape(PlannerPluginContract, scalars=scalars, path=("data",))
        else:
            _shape(_answer_type(contract), scalars=scalars, path=("data",))
        if staged:
            _shape(_ProposalPayload, scalars=scalars, path=("data",))
    if projection == "mcp":
        _shape(CompositionStatePayload, scalars=scalars, path=("state",))
    return frozenset(scalars)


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


def _record_leaves(schema: type) -> dict[_Path, Presence]:
    required, optional = resolve_payload_schema_key_sets(schema)
    return {(key,): Presence.ALWAYS if key in required else Presence.OPTIONAL for key in sorted(required | optional)}


def _envelope_leaves(tool: ToolDeclaration, schema: type, lifecycle: Lifecycle, *, wire: bool) -> dict[_Path, Presence]:
    """The top-level envelope keys. NEVER comes only from the code that decides the key by the tool's name.

    A key that no handler of a tool sets or fills, but that nothing forbids, keeps its PRESENT cell. Only a reviewed
    claim that says why can then meet that cell.
    """
    leaves = {path: presence for path, presence in _record_leaves(schema).items() if path != ("data",)}
    if tool.name not in _ALL_MUTATION_TOOL_NAMES:
        leaves[("validation_guidance",)] = Presence.NEVER
    else:
        # The dispatcher gives every successful write the validation from before it, and a refused one none. A staged
        # write changed nothing yet, and both of its successful answers leave the earlier validation out.
        leaves[("validation_delta",)] = Presence.NEVER if lifecycle is Lifecycle.STAGE else Presence.ALWAYS
    if not should_augment_with_plugin_schemas(tool.name):
        leaves[("plugin_schemas",)] = Presence.NEVER
    if wire and schema is AdmittedDiscoveryPayload:
        omitted = tool.name in BOUNDED_READS_WITHOUT_VALIDATION
        leaves[("validation",)] = Presence.OPTIONAL if omitted else Presence.ALWAYS
    return leaves


def _nested(schema: type, prefix: _Path = ()) -> tuple[_Path, ...]:
    return tuple(path for path in _payload_paths(schema, prefix) if len(path) > 1 and path[0] != "data")


def _nested_on_wire(schema: type) -> tuple[_Path, ...]:
    """A caller receives each hint as one sentence. The tools that the hint requires stay on the server."""
    return (*(path for path in _nested(schema) if path[0] != "post_call_hints"), ("post_call_hints", "*"))


def _result_leaves(
    surface: SurfaceKey, tool: ToolDeclaration, data: dict[_Path, Presence]
) -> tuple[tuple[ResultLeaf, ...], tuple[CarriedEnvelope, ...]]:
    path = surface.member.path
    if surface.lifecycle is Lifecycle.STAGE:
        # A change is answered with its proposal. A write that changes nothing makes no proposal and keeps its own answer.
        proposal = {("data", *key): presence for key, presence in _record_leaves(_ProposalPayload).items()}
        own: dict[_Path, Presence] = {key: presence for key, presence in data.items() if presence is not Presence.NEVER}
        data = _either([{("data",): Presence.ALWAYS, **proposal}, own])
    elif surface.admission is AdmissionMode.SCHEMA_RETURNING and data[("data",)] is Presence.NEVER:
        # This mode answers refused arguments with a result whose data names the error.
        data = {**data, ("data",): Presence.OPTIONAL}
    result = {**_envelope_leaves(tool, ToolResultPayload, surface.lifecycle, wire=False), **data}
    projections: dict[str, dict[_Path, Presence]] = {"result": result}
    carried = [CarriedEnvelope("result", _nested(ToolResultPayload))]
    if path in (EntryPath.WEB, EntryPath.PLANNER):
        envelope = AdmittedDiscoveryPayload if tool.kind is ToolKind.DISCOVERY else ToolResultPayload
        if path is EntryPath.PLANNER and tool.response_contract is PLUGIN_SCHEMA_RESPONSE_CONTRACT:
            data = {("data",): Presence.ALWAYS, **_below(_shape(PlannerPluginContract), "data")}
        projections[path.value] = {**_envelope_leaves(tool, envelope, surface.lifecycle, wire=True), **data}
        carried.append(CarriedEnvelope(path.value, _nested_on_wire(envelope)))
    elif path is EntryPath.MCP:
        # _dispatch_tool adds state. The SDK adds a text block and independent operation flag.
        projections["mcp"] = {**result, **dict.fromkeys((("state",), *_MCP_TRANSPORT), Presence.ALWAYS)}
        carried.append(CarriedEnvelope("mcp", (*_nested_on_wire(ToolResultPayload), *_payload_paths(CompositionStatePayload, ("state",)))))
    elif path is EntryPath.APPROVAL_REPLAY:
        response = _presence(CompositionProposalResponse.model_json_schema())
        projections["approval"] = {key: presence for key, presence in response.items() if len(key) == 1}
    leaves = tuple(ResultLeaf(name, key, presence) for name, found in projections.items() for key, presence in found.items())
    return leaves, tuple(carried)


def _all_optional(schema: dict[str, Any], layer: str) -> Iterator[str]:
    for path, child in _properties(schema):
        if "$ref" in child:
            child = schema["$defs"][child["$ref"].removeprefix("#/$defs/")]
        if "properties" in child and child["properties"] and ("required" not in child or not child["required"]):
            yield f"{layer}:/properties/{'/properties/'.join(path)}:all-optional"


def _session_facts(record: InventoryRecord, surface: SurfaceKey) -> SurfaceFacts:
    name = record.tool.value
    (definition,) = (item for item in SESSION_TOOL_DEFS if item["name"] == name)
    owner = owners.mcp_session_parser_ref(name)
    semantic = deep_thaw(definition["parameters"])
    model = SESSION_TOOL_MODELS[name].model_json_schema()
    effect = SESSION_TOOL_EFFECTS[name]
    answer = _either([_shape(response) for response in SESSION_TOOL_RESPONSES[name]])
    nested = tuple(path for path in answer if len(path) > 1 and path[0] != "data")
    leaves = tuple(
        ResultLeaf(projection, path, presence)
        for projection in ("result", "mcp")
        for path, presence in answer.items()
        if path not in nested
    )
    return SurfaceFacts(
        tool=record.tool,
        surface=surface,
        arguments=SchemaDocument(owner, json.dumps(semantic)),
        model_schema=SchemaDocument(owner, json.dumps(model)),
        result_leaves=(*leaves, *(ResultLeaf("mcp", path, Presence.ALWAYS) for path in _MCP_TRANSPORT)),
        carried=tuple(CarriedEnvelope(projection, nested) for projection in ("result", "mcp")),
        teaching=(definition["description"], *(child["description"] for _, child in _properties(semantic) if "description" in child)),
        audited=True,
        cacheable=False,
        credit_bearing=False,
        mutating=effect.saved_sessions or effect.draft,
        widenings=(*_all_optional(semantic, "semantic"), *_all_optional(model, "model")),
    )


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


def _stored_call(surface: SurfaceKey, name: str, eligible: AbstractSet[EntryPath]) -> StoredCall | None:
    """Whether the surface runs a call that a proposal stores, and nothing that its caller brings.

    A tool with a commit of its own stores a prepared pipeline instead of the call, and another function runs it. If the
    request to accept a proposal ever brings more than the hash of a draft, no surface has a stored call, and each tool
    owes there what it owes wherever a model sends the call.
    """
    if surface.member.path is not EntryPath.APPROVAL_REPLAY or EntryPath.CANONICAL_COMMIT in eligible:
        return None
    if accept_request_fields() != (("body", "draft_hash"), ("path", "proposal_id"), ("path", "session_id")):
        return None
    return StoredCall(draft_bound=not is_blob_store_only_mutation_tool(name))


def surface_facts(snapshot: RegistrarSnapshot, record: InventoryRecord) -> tuple[SurfaceFacts, ...]:
    """Resolve all executable rows of one qualified tool. Claims cannot supply any facts."""
    name = record.tool.value
    origins = snapshot.origins()
    if name not in origins:
        raise ValueError(f"{name}: no qualified declaration")
    eligibility = eligibility_for(snapshot, name)
    if origins[name] is not record.registrar or record.members != eligibility.members:
        raise ValueError(f"{name}: contradictory inventory record")
    if record.registrar is owners.Registrar.MCP_MANAGEMENT and record.kind is None:
        (surface,) = (
            row.surface for row in eligibility.rows if row.reach is Reach.ELIGIBLE and row.capability is SurfaceCapability.CALLABLE
        )
        return (_session_facts(record, surface),)
    if name not in _DECLARATIONS_BY_NAME:
        raise ValueError(f"{name}: no qualified declaration")
    tool = _DECLARATIONS_BY_NAME[name]
    if (
        record.registrar is not owners.Registrar.DECLARED
        or record.kind is not tool.kind
        or dict(snapshot.declared_kinds)[name] is not tool.kind
    ):
        raise ValueError(f"{name}: contradictory inventory record")
    data = _data_leaves(tool)
    semantic = deep_thaw(tool.json_schema)
    model = tool.binding.model.model_json_schema()
    owner = snapshot.owner_refs[0]
    arguments = SchemaDocument(owner, json.dumps(semantic))
    model_schema = SchemaDocument(owner, json.dumps(model))
    widenings = (*_all_optional(semantic, "semantic"), *_all_optional(model, "model"))
    blocks = teaching_blocks(build_system_prompt(None), frozenset(snapshot.flat), site="system-prompt")
    passages = tuple(
        block.text
        for block in blocks
        # The blank line after a scope marker is a block of its own. It teaches nothing.
        if block.text.strip() and (any(scope.tool == name for scope in block.scopes) if block.scopes else block.implicit_tool == name)
    )
    eligible = {row.surface.member.path for row in eligibility.rows if row.reach is Reach.ELIGIBLE}
    facts: list[SurfaceFacts] = []
    for row in eligibility.rows:
        if row.reach is not Reach.ELIGIBLE or row.capability not in (
            SurfaceCapability.CALLABLE,
            SurfaceCapability.STAGEABLE,
            SurfaceCapability.REPLAYABLE,
        ):
            continue
        surface = row.surface
        path, dialect = surface.member.path, surface.member.dialect
        wire = None
        description, schema = tool.description, semantic
        addresses = list(widenings)
        if dialect is not None:
            if path is EntryPath.PLANNER:
                definitions, builder = planner_tool_definitions(dialect=dialect), owners.PLANNER_LIST
            else:
                definitions, builder = composer_loop_tool_definitions(dialect), owners.WEB_LIST
            (function,) = (item["function"] for item in definitions if item["function"]["name"] == name)
            description, schema = function["description"], function["parameters"]
            wire = SchemaDocument(builder, json.dumps(schema))
            for operation in _WIRE_TOOL_DEFS[dialect][name].decode_plan:
                if isinstance(operation, StripNull):
                    addresses.append(f"wire:/{'/'.join(operation.path)}:strip-null")
        teaching = [description, *(child["description"] for _, child in _properties(schema) if "description" in child)]
        if path is EntryPath.WEB:
            teaching.extend(passages)
        if tool.response_contract is EXPRESSION_GRAMMAR_RESPONSE_CONTRACT:
            teaching.append(get_expression_grammar())
        leaves, carried = _result_leaves(surface, tool, data)
        facts.append(
            SurfaceFacts(
                tool=record.tool,
                surface=surface,
                arguments=arguments,
                model_schema=model_schema,
                wire_schema=wire,
                result_leaves=leaves,
                carried=carried,
                teaching=tuple(dict.fromkeys(teaching)),
                audited=surface.carrier is not Carrier.DIRECT,
                cacheable=path is EntryPath.WEB and is_cacheable_discovery_tool(name),
                credit_bearing=path is EntryPath.PLANNER and bool(_tool_information_keys(name, _ANY_READ)),
                mutating=name in _ALL_MUTATION_TOOL_NAMES,
                widenings=tuple(addresses),
                stored=_stored_call(surface, name, eligible),
            )
        )
    return tuple(facts)
