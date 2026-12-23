"""Derive reference-tool obligations from the imported owners before loading any cases."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import fields
from typing import Any, get_args, get_origin, get_type_hints, is_typeddict

from scripts.cicd.composer_teaching import teaching_blocks

from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.discovery_response import AdmittedDiscoveryPayload
from elspeth.web.composer.pipeline_planner import _tool_information_keys, planner_tool_definitions
from elspeth.web.composer.prompts import build_system_prompt
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tool_batch import _ProposalPayload
from elspeth.web.composer.tool_dictionary import owners
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import (
    Carrier,
    EntryPath,
    Lifecycle,
    Reach,
    SurfaceCapability,
    SurfaceKey,
    eligibility_for,
)
from elspeth.web.composer.tool_dictionary.floor import ResultLeaf, SurfaceFacts
from elspeth.web.composer.tool_dictionary.records import InventoryRecord, SchemaDocument
from elspeth.web.composer.tools._common import ToolResultPayload
from elspeth.web.composer.tools._dispatch import _ALL_MUTATION_TOOL_NAMES
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.declarations import ToolDeclaration, ToolKind
from elspeth.web.composer.tools.discovery import is_cacheable_discovery_tool
from elspeth.web.composer.tools.generation import EXPRESSION_GRAMMAR_RESPONSE_CONTRACT, ExpressionGrammarResponse, get_expression_grammar
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.prompt_target_responses import PROMPT_TARGETS_RESPONSE_CONTRACT, PromptTargetsResponse
from elspeth.web.composer.tools.wire_projection import _WIRE_TOOL_DEFS, StripNull
from elspeth.web.sessions.schemas import CompositionProposalResponse

type _Path = tuple[str, ...]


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


def _response_paths(tool: ToolDeclaration) -> tuple[_Path, ...]:
    contract = tool.response_contract
    if isinstance(contract, MutationResponseContract):
        # A write without data models states that by an empty contract, so an empty list is an answer here.
        models = (*contract.success, *contract.failure)
        found = (("data", *path) for model in models for path, _ in _properties(model.model_json_schema(mode="serialization")))
        return tuple(dict.fromkeys(found))
    if tool.name == "inspect_prompt_targets" and contract is PROMPT_TARGETS_RESPONSE_CONTRACT:
        paths = tuple(path for path, _ in _properties(PromptTargetsResponse.model_json_schema(mode="serialization")))
    elif tool.name == "get_expression_grammar" and contract is EXPRESSION_GRAMMAR_RESPONSE_CONTRACT:
        paths = tuple((field.name,) for field in fields(ExpressionGrammarResponse))
    else:
        raise ValueError(f"{tool.name}: no qualified response owner")
    if not paths:
        raise ValueError(f"{tool.name}: empty response contract")
    return tuple(dict.fromkeys(("data", *path) for path in paths))


def _result_leaves(surface: SurfaceKey, data: tuple[_Path, ...], *, discovery: bool) -> tuple[ResultLeaf, ...]:
    path = surface.member.path
    if surface.lifecycle is Lifecycle.STAGE:
        # The candidate receipt is not the result returned to the provider while approval is pending.
        data = tuple(_payload_paths(_ProposalPayload, ("data",)))
    result = (*_payload_paths(ToolResultPayload), *data)
    leaves = [ResultLeaf("result", key) for key in result]
    if path in (EntryPath.WEB, EntryPath.PLANNER):
        envelope = AdmittedDiscoveryPayload if discovery else ToolResultPayload
        leaves.extend(ResultLeaf(path.value, key) for key in (*_payload_paths(envelope), *data))
    elif path is EntryPath.MCP:
        # _dispatch_tool adds state. The SDK adds a text block and independent operation flag.
        leaves.extend(ResultLeaf("mcp", key) for key in (*result, ("state",), *_payload_paths(CompositionStatePayload, ("state",))))
        leaves.extend(ResultLeaf("mcp", key) for key in (("isError",), ("content", "*", "type"), ("content", "*", "text")))
    elif path is EntryPath.APPROVAL_REPLAY:
        leaves.extend(ResultLeaf("approval", (key,)) for key in CompositionProposalResponse.model_fields)
    return tuple(leaves)


def _all_optional(schema: dict[str, Any], layer: str) -> Iterator[str]:
    for path, child in _properties(schema):
        if "$ref" in child:
            child = schema["$defs"][child["$ref"].removeprefix("#/$defs/")]
        if "properties" in child and child["properties"] and ("required" not in child or not child["required"]):
            yield f"{layer}:/properties/{'/properties/'.join(path)}:all-optional"


def surface_facts(snapshot: RegistrarSnapshot, record: InventoryRecord) -> tuple[SurfaceFacts, ...]:
    """Resolve all executable rows of one qualified tool. Claims cannot supply any facts."""
    name = record.tool.value
    origins = snapshot.origins()
    if name not in _DECLARATIONS_BY_NAME or name not in origins:
        raise ValueError(f"{name}: no qualified declaration")
    tool = _DECLARATIONS_BY_NAME[name]
    eligibility = eligibility_for(snapshot, name)
    if (
        record.registrar is not owners.Registrar.DECLARED
        or origins[name] is not record.registrar
        or record.kind is not tool.kind
        or dict(snapshot.declared_kinds)[name] is not tool.kind
        or record.members != eligibility.members
    ):
        raise ValueError(f"{name}: contradictory inventory record")
    data = _response_paths(tool)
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
        facts.append(
            SurfaceFacts(
                surface=surface,
                arguments=arguments,
                model_schema=model_schema,
                wire_schema=wire,
                result_leaves=_result_leaves(surface, data, discovery=tool.kind is ToolKind.DISCOVERY),
                teaching=tuple(dict.fromkeys(teaching)),
                audited=surface.carrier is not Carrier.DIRECT,
                cacheable=path is EntryPath.WEB and is_cacheable_discovery_tool(name),
                credit_bearing=path is EntryPath.PLANNER and bool(_tool_information_keys(name, {})),
                mutating=name in _ALL_MUTATION_TOOL_NAMES,
                widenings=tuple(addresses),
            )
        )
    return tuple(facts)
