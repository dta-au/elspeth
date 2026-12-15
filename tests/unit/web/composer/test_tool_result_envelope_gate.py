"""Whole-tree gate: every key ``ToolResult.to_dict`` ships to the planner is registered, admitted, and taught or fenced.

The freeform tool loop hands the model ``json.dumps(result.to_dict())`` verbatim
(``discovery_cache.serialize_tool_result``); redaction runs only when the audit
row is persisted. So an untaught key misleads the planner, and an unadmitted key
breaks (type-driven tools raise at persist) or blinds (declarative tools
sentinel) the audit row. Three sides, all DERIVED at test time, never
hand-listed:

  shipped  — the AST of ``ToolResult.to_dict`` and the helpers it calls, the
             owned TypedDicts / pydantic models behind each sub-envelope, and
             the ``data=`` payload at every tool's result-constructor site
  admitted — ``tool_result_envelope`` (the registry) versus the live redaction
             manifest objects and the planner's closed discovery twin
  taught   — owned passages of the rendered system prompt (both skills) plus own
             ``ToolDeclaration.description``, in house-style quoted form

The curated inputs are precise source teaching scopes (validated against the
live surface/tool/path census), the attribution maps (which owned payload type a
``data=`` helper or local carries — an unattributed one is a walker REFUSAL,
never a silent skip) and the fence fixture (``tool_result_envelope_fence.json``):
keys deliberately left untaught, each with a reason a reviewer can check. A
fence that has since become taught, or whose key no longer ships, is itself a
failure.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import typing
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping, MutableSequence, Sequence
from pathlib import Path
from types import ModuleType
from typing import NamedTuple, NotRequired, Required, TypedDict

import pytest
from pydantic import BaseModel, JsonValue
from scripts.cicd.composer_teaching import (
    REPO_ROOT,
    WEB_SRC,
    TeachingBlock,
    _call_name,
    _display,
    _enclosing_function,
    _is_cast,
    _literal_str,
    _typed_keys,
    is_quoted_leaf,
    leaf_of,
    owned_teaching_text,
    teaching_blocks,
    validate_teaching_scopes,
)

from elspeth.contracts.composer_state import CompositionJsonObject
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.web.catalog.schemas import PluginSchemaInfo
from elspeth.web.composer import discovery_response, pipeline_commit, provider_discovery_response, redaction, state, tool_batch
from elspeth.web.composer import tool_result_envelope as env
from elspeth.web.composer.prompts import build_system_prompt
from elspeth.web.composer.tools import _common as common
from elspeth.web.composer.tools import (
    _dispatch,
    _generation_responses,
    _registry,
    blobs,
    generation,
    reports,
    secrets,
    state_responses,
    transforms,
)
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools.prompt_target_responses import PromptTargetMetadata
from elspeth.web.composer.tools.schema_contract import canonical_set_pipeline_schema
from elspeth.web.execution.schemas import ValidationResult
from tests.helpers.tree_gate import ParsedPythonFile, iter_gate_sources

FENCE_PATH = Path(__file__).with_name("tool_result_envelope_fence.json")
COMPOSER = WEB_SRC / "composer"
COMMON = COMPOSER / "tools" / "_common.py"
TOOL_BATCH = COMPOSER / "tool_batch.py"
SESSION_TOOL = COMPOSER / "session_tool.py"
TOOLS_DIR = COMPOSER / "tools"
SHARED = "*"  # the ``tool`` column for surfaces every tool ships

# Files whose result-constructor calls define a TOOL's ``data`` payload. The
# shared helpers (_common.py, tool_batch.py) and the planner's own rejection
# builders are walked by the shared-surface generators instead.
_TOOL_DATA_FILES: tuple[str, ...] = (
    "blobs.py",
    "generation.py",
    "outputs.py",
    "reports.py",
    "secrets.py",
    "sessions.py",
    "sources.py",
    "state_inspection.py",
    "transforms.py",
)
_RESULT_CONSTRUCTORS = frozenset({"_discovery_result", "_mutation_result", "ToolResult", "replace"})

# Every ``data=`` result-constructor site in web/composer that ``_TOOL_DATA_FILES`` does NOT walk,
# with the reason. ``test_every_result_constructor_site_is_attributed`` derives the site set from
# the package and refuses one that is neither walked nor named here — the file list alone could
# not notice a new site, and three real ones were reachable by nothing (systems seat SYS-R3-2).
# Keyed on (file, enclosing function) so the row survives a line move but not a new producer.
_DATA_SITES_COUNTED_AT_THEIR_PRODUCER: dict[tuple[str, str], str] = {
    ("_common.py", "_discovery_result"): "generic constructor: ships the payload its caller passed, counted at that call",
    ("_common.py", "_mutation_result"): "generic constructor: ships the payload its caller passed, counted at that call",
    ("_common.py", "_build_credential_wiring_contract_failure"): "_FAILURE_DATA_HELPERS row: inline replace(result, data={...})",
    ("_common.py", "_merged_component_rejection_result"): (
        "merges two already-censused payloads; the one key the merge adds is yielded explicitly by _failure_data_sites"
    ),
    ("tool_batch.py", "run_tool_batch"): "two _FAILURE_DATA_HELPERS rows: the proposal payload and the rejection payload",
    ("session_tool.py", "_dispatch_session_aware_tool"): (
        "review-blocked payload walked by _tool_data_sites over session_tool.py in shipped_keys; attributed to request_interpretation_review"
    ),
    ("discovery_cache.py", "result_from_cached_discovery_payload"): (
        "re-envelopes a cached discovery result's own data under the current state; adds no key, and every key it "
        "carries was censused at the tool that produced it"
    ),
    ("discovery_response.py", "to_tool_result"): (
        "re-envelopes the declaration-selected producer encoding for legacy consumers; adds no data key, "
        "and the original tool producer remains the census authority"
    ),
}
# Sites on a surface this gate's taught side does not cover. The taught text is the COMPOSER skill
# plus the composer tool descriptions (``_teaching_blocks``); the planner reads pipeline_capabilities.md
# and its own briefs, so admitting planner payloads here would ask the composer skill to teach a
# wire no composer model ever sees. Their shapes are closed by owned types and pinned in
# test_pipeline_planner.py instead.
_DATA_SITES_OFF_THE_COMPOSER_TOOL_SURFACE: dict[tuple[str, str], str] = {
    ("pipeline_planner.py", "_serialize_provider_discovery_result"): "planner disclosure surface",
}


class ShippedKey(NamedTuple):
    surface: str  # envelope | validation | delta | guidance | echo | preflight | plugin-schema | failure-data | tool-data
    tool: str  # SHARED or the tool name
    key: str  # dotted path from the envelope root, e.g. "validation.errors[].error_code"
    site: str


def _is_root_key(key: str) -> bool:
    """Whether a census key names a top-level envelope key rather than a key nested under one.

    ``ShippedKey`` carries no depth field, so this reads the census's own key grammar: every
    nested key, whether in a mapping (``applied_component.source``) or in a container's
    elements (``post_call_hints[].text``), is joined to its parent by a ``.``, and a root key has
    none. Defined once so the tests that split root keys from nested ones read the same rule.
    """
    return "." not in key


class FenceEntry(NamedTuple):
    surface: str
    tool: str
    key: str
    reason: str


# --- attribution maps (the census fills these; an unattributed site is a refusal) -----------------


class _ListPayload(NamedTuple):
    """A helper returning a list whose elements have one owned closed type."""

    element: type


class _Literal(NamedTuple):
    """Attribute a helper by READING the dict literal(s) it returns, for helpers that build plain dicts."""

    path: Path
    function: str


# helper called as ``data=<helper>(...)`` -> the owned TypedDict / pydantic model it returns, a
# ``_ListPayload`` of an owned element type, a ``_Literal`` pointing at the return literal, or ``None`` for a helper
# that returns scalars only (nothing to teach). Every helper reached from a ``data=`` site MUST
# appear here; the walker refuses an unattributed one.
_DATA_HELPER_PAYLOADS: dict[str, type | _ListPayload | _Literal | None] = {
    "_blob_create_payload": blobs.BlobCreatePayload,
    "_report_payload": reports.ComposerBugReportPayload,
    "_serialize_full_pipeline_state": common._FullPipelineStatePayload,
    "_serialize_set_pipeline_arguments": _Literal(COMMON, "_serialize_set_pipeline_arguments"),
    "_inventory_item_payload": secrets._SecretInventoryItemPayload,
    "get_schema": PluginSchemaInfo,  # context.catalog.get_schema returns the pydantic model instance
    "get_expression_grammar": None,  # a str
    "_blob_inventory_entries": _Literal(TOOLS_DIR / "blobs.py", "_blob_inventory_entries"),
    "_blob_inline_descriptors": _ListPayload(blobs.BlobInlineDescriptor),
    "facts_to_dict": _Literal(COMPOSER / "source_inspection.py", "facts_to_dict"),
    "diff_states": common._StateDiffPayload,
    "_explanation_with_code_payload": _Literal(TOOLS_DIR / "generation.py", "_explanation_with_code_payload"),
    "_explanation_without_code_payload": _Literal(TOOLS_DIR / "generation.py", "_explanation_without_code_payload"),
    "pipeline_state_changes": state_responses.StateChangesPayload,
    "state_inspection_page_payload": state_responses.StateInspectionPagePayload,
    "_transform_index_payload": transforms._TransformIndexPayload,
    "_routing_update_payload": transforms._RoutingUpdatePayload,
    # Element builders of a shipped container. Unreachable from a ``data=`` site directly —
    # each is called once per item inside a comprehension or splatted into one — and
    # unattributed until ``_nested_value_keys`` stopped declining containers (RED2-2 residue).
    "_serialize_source": _Literal(COMMON, "_serialize_source"),
    "_serialize_edge": _Literal(COMPOSER / "state.py", "_serialize_composition_edge"),
    "_serialize_composition_metadata": _Literal(COMPOSER / "state.py", "_serialize_composition_metadata"),
    "_serialize_output": _Literal(COMMON, "_serialize_output"),
    "_serialize_set_pipeline_node": common._SetPipelineNodePayload,
    "_serialize_node": common._SetPipelineNodePayload,
    "_serialize_plugin_assistance_example": generation._PluginAssistanceExamplePayload,
    "_serialize_plugin_assistance_hint": generation.ComposerHintWire,
}

# A type attribution whose helper is not defined under ``web/composer``, and where its payload IS
# held instead. Named rather than skipped: ``test_a_type_attribution_is_derived_from_its_helper``
# reads the derivation off a definition in this tree, so a helper it cannot find must be an
# adjudicated entry here and not a silent pass.
_ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER: dict[str, str] = {
    "get_schema": (
        "the catalog's method, reached as context.catalog.get_schema; four definitions under web/ "
        "answer to the bare name, and every one is annotated -> PluginSchemaInfo (catalog/protocol.py "
        "is the contract the other three satisfy), so the payload is held there rather than here"
    ),
}


class _Elsewhere(NamedTuple):
    """A container whose elements ANOTHER derivation censuses, named here so a reader can check it.

    Not a fence and not silence: the keys are enumerated, by the derivation this
    names, and ``test_every_deferred_container_element_is_censused_by_its_named_derivation``
    runs that derivation and fails unless it really yields rows under the path.
    A deferral written for a derivation that stopped covering the path is a red.
    """

    derivation: str


# container path -> the payload its ELEMENTS carry, for a container whose element expression is
# a method call. ``_DATA_HELPER_PAYLOADS`` keys on the bare callee name, which cannot tell one
# ``to_dict`` from another (``test_every_attributed_helper_name_answers_to_one_module``), so the
# element of ``[e.to_dict() for e in ...]`` is attributed on the container's dotted path instead.
_CONTAINER_ELEMENT_PAYLOADS: dict[str, type | _Elsewhere] = {
    "validation.errors": _Elsewhere("_validation_typed_sites"),
    "validation.warnings": _Elsewhere("_validation_typed_sites"),
    "validation.suggestions": _Elsewhere("_validation_typed_sites"),
    "data.edge_contracts": state.EdgeContractDict,
    "data.targets": PromptTargetMetadata,
    "post_call_hints": generation.ComposerHintWire,
}
# A nested value the walker can see is a REFERENCE and not a container: its shape lives at the
# other end of a name, an attribute, a subscript or a call, and this position has no enclosing
# function to resolve it through (``_expr_keys`` does, which is why it can refuse one). Named
# rather than fallen through, so a shape that is NEITHER readable nor one of these — a walrus,
# an ``await``, a starred element — refuses instead of shipping unseen. Its TIGHTNESS is pinned
# exactly as far as the refusal probes reach, and no further. MEASURED, one mutant at a time:
# widening with a shape that HAS a probe reds it, because the probes assert a raise
# (``ast.BinOp`` -> ``…refuses_a_value_it_can_neither_read_nor_name[binop]`` fails, 1 failed);
# widening with one that has none survives the whole file (``ast.Await``, ``ast.Starred``,
# ``ast.Lambda`` -> exit 0). This comment said the opposite of the first of those until red-team
# RED5-3 measured it. Adding a probe per shape cannot close the gap — the set of shapes outside
# the tuple is unbounded — so read the four as pinned-as-a-minimum, never as proved to be right.
_OPAQUE_REFERENCES = (ast.Name, ast.Attribute, ast.Subscript, ast.Call)
# Wrappers that return their first argument's shape unchanged.
_PASSTHROUGH_HELPERS = frozenset({"redact_source_storage_path"})
# Callees a shipped payload may be handed to. ``_subscript_assign_keys`` accounts for every LOAD of
# the payload name, and a call ARGUMENT is the one position where the object leaves the statements
# this file reads: from there the callee decides what happens to it, and a callee that stores into
# what it is given re-shapes the payload where no walker looks (red-team RED5B-1). The key shape is
# the bare callee name, the same one ``_DATA_HELPER_PAYLOADS`` uses, so this dict JOINS that key
# set's uniqueness check (``test_every_attributed_helper_name_answers_to_one_module``) rather than
# repeating its exposure; and ``_consumer_refusal`` matches a bare-Name callee only, so
# ``holder.replace(payload)`` is not one of these however it is spelled. The guarantee itself is
# DERIVED, not trusted: ``test_every_payload_consumer_leaves_the_payload_it_is_handed_unreshaped``
# re-reads each definition under ``web/composer`` and refuses one that re-shapes a parameter.
_PAYLOAD_CONSUMERS = frozenset(
    {
        "ToolResult",
        "_credential_safe_blob_discovery_result",
        "_discovery_result",
        "_mutation_result",
        "redact_source_storage_path",
        "require_no_credential_material",
        "canonical_json",
        "replace",
    }
)
# A consumer whose no-re-shape guarantee is not readable as a function body under ``web/composer``,
# named with where the guarantee IS held — the same treatment, and for the same reason, as
# ``_ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER``: a derivation that cannot find its subject must be
# an adjudicated entry here, never a silent pass.
_CONSUMER_GUARANTEES_HELD_ELSEWHERE: dict[str, str] = {
    "ToolResult": (
        "the envelope's own dataclass, not a function: __post_init__ deep-freezes ``data`` into a "
        "FRESH MappingProxyType (contracts/freeze.py), so what it keeps is a copy — measured, and "
        "recorded where the census relies on it (``_results_carrying``, verify-gate VG-F2)"
    ),
    "replace": (
        "dataclasses.replace: it builds a NEW ToolResult and hands the mapping to the constructor "
        "above, which is where the freeze happens; it never touches the mapping itself"
    ),
    "canonical_json": (
        "the deterministic encoder (core/canonical.py, contracts/hashing.py): it reads the mapping "
        "to produce a str and returns no reference to it"
    ),
    "require_no_credential_material": (
        "the read-only credential admission boundary in web/credential_guard.py: it traverses the supplied value "
        "through contracts/credential_material.py and either returns None or raises a value-free refusal; it never "
        "stores or mutates the supplied mapping"
    ),
}
# (file name, enclosing function, local name) -> payload type, ONLY for a local the resolver
# cannot follow (it follows assignments, subscript stores, .update, if/else, ``or``, and tuple
# unpacking from a _Literal helper on its own).
_LOCAL_DATA_PAYLOADS: dict[tuple[str, str, str], type | None] = {}
# ``{**<name>, ...}`` inside a ``data=`` literal: the keys the splatted local carries when the
# splat is not a result's own ``.data``.
_SPLAT_KEYS: dict[str, tuple[str, ...]] = {}
# enclosing function -> tool name, where the ``_handle_`` / ``_execute_`` prefix rule does not apply.
_FUNCTION_TOOL_OVERRIDES: dict[str, str] = {
    "_state_inspection_page_result": "get_pipeline_state",
    "_get_plugin_assistance_admitted": "get_plugin_assistance",
    "_apply_guarded_node_option_patch": "patch_node_options",
    "_inspect_prompt_targets": "inspect_prompt_targets",
    "_build_set_pipeline_candidate": "set_pipeline",
    "_execute_upsert_queue_node": "upsert_node",
    "_execute_routing_only_upsert": "upsert_node",
    "_execute_delete_blob_locked": "delete_blob",
    "_finalize_journaled_blob_deletion": "delete_blob",
    "_check_duplicate_interpretation": "request_interpretation_review",
    "_dispatch_session_aware_tool": "request_interpretation_review",
}


# --- walker primitives ----------------------------------------------------------------------------


def _module_str_constants(tree: ast.Module, path: Path | None = None) -> dict[str, str]:
    """Module-level ``NAME = "literal"`` / ``NAME: Final[str] = "literal"`` bindings, plus — when
    ``path`` is given — every ``from m import NAME`` whose live value in that module is a str.

    A census file may key a shipped dict on a constant it imports; the import branch reads
    such a key as the constant's value instead of refusing it. No census file does so today, so
    the branch is pinned by ``test_walker_resolves_import_bound_str_constants``, not by the
    census.
    """
    out: dict[str, str] = {}
    if path is not None:
        module = _module_of(path)
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    bound = alias.asname or alias.name
                    # The module namespace is a dict; the name comes from the import
                    # statement just parsed, so this is a lookup, not a presence probe.
                    value = vars(module).get(bound)
                    if type(value) is str:
                        out[bound] = value
    for stmt in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        literal = _literal_str(value)
        if literal is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                out[target.id] = literal
    return out


def _key_of(node: ast.AST, constants: dict[str, str], site: str) -> str:
    key = _literal_str(node)
    if key is None and isinstance(node, ast.Name) and node.id in constants:
        key = constants[node.id]
    assert key is not None, f"{site}: non-literal key in a shipped dict literal ({ast.dump(node)[:60]})"
    return key


def _function(tree: ast.Module, name: str, *, in_class: str | None = None) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in ast.walk(tree):
        if in_class is not None:
            if isinstance(node, ast.ClassDef) and node.name == in_class:
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                        return item
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found{' in ' + in_class if in_class else ''}")


_NameResolver = Callable[[ast.Name], Iterator[str]]


def _is_own_data(node: ast.AST) -> bool:
    """``result.data`` or ``cast(T, result.data)``: a result's own payload, counted at its producer."""
    if isinstance(node, ast.Attribute) and node.attr == "data":
        return True
    return isinstance(node, ast.Call) and _is_cast(node) and len(node.args) == 2 and _is_own_data(node.args[1])


def _is_list_of(node: ast.AST | None, type_name: str) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "list"
        and isinstance(node.slice, ast.Name)
        and node.slice.id == type_name
    )


def _casts_to(fn: ast.AST, type_name: str, *, include_list: bool = False) -> list[int]:
    """Linenos inside ``fn`` of every ``cast(<type_name>, ...)``: the shape asserted rather than derived."""
    return sorted(
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and _is_cast(node)
        and node.args
        and (
            (isinstance(node.args[0], ast.Name) and node.args[0].id == type_name) or (include_list and _is_list_of(node.args[0], type_name))
        )
    )


def _attributed_call_keys(call: ast.Call, *, prefix: str, site: str, depth: int, where: str) -> Iterator[str]:
    """Keys a CALL contributes, read from its attribution — one authority, because three walkers ask.

    A ``data=`` expression (``_expr_keys``), a ``{**helper(), ...}`` splat
    (``_splat_keys``) and a container whose elements a helper builds
    (``_nested_value_keys``) all face the same question, and an unattributed
    callee is a REFUSAL in all three: a helper the walker cannot name is a
    payload it cannot enumerate. ``where`` names the syntactic position, because
    the same missing attribution reads very differently at each one.
    """
    helper = _call_name(call)
    assert helper in _DATA_HELPER_PAYLOADS, f"{site}: {where} built by unattributed helper {helper!r} — add it to _DATA_HELPER_PAYLOADS"
    attribution = _DATA_HELPER_PAYLOADS[helper]
    if isinstance(attribution, _ListPayload):
        yield from _payload_keys(attribution.element, prefix.rstrip(".") + "[].")
        return
    if isinstance(attribution, _Literal):
        yield from _helper_return_keys(attribution, prefix=prefix, site=site, depth=depth + 1)
        return
    yield from _payload_keys(attribution, prefix)


def _splat_keys(
    node: ast.AST,
    site: str,
    constants: dict[str, str],
    resolve_name: _NameResolver | None,
    *,
    dict_forwarded: bool = False,
) -> Iterator[str]:
    """Keys a ``**`` splat re-carries: nothing for a result's own ``.data`` (already counted at its
    producer), inline dicts and both conditional arms, attributed names/helpers, or — inside a
    handler — whatever the local resolves to. Every unreadable alternative is a refusal."""
    if _is_own_data(node):
        return
    if isinstance(node, ast.Dict):
        yield from _dict_literal_keys(node, "", site, constants, resolve_name, dict_forwarded=dict_forwarded)
        return
    if isinstance(node, ast.IfExp):
        yield from _splat_keys(node.body, site, constants, resolve_name, dict_forwarded=dict_forwarded)
        yield from _splat_keys(node.orelse, site, constants, resolve_name, dict_forwarded=dict_forwarded)
        return
    if isinstance(node, ast.Name) and node.id in _SPLAT_KEYS:
        yield from _SPLAT_KEYS[node.id]
        return
    if isinstance(node, ast.Name) and resolve_name is not None:
        yield from resolve_name(node)
        return
    if isinstance(node, ast.Call):
        yield from _attributed_call_keys(node, prefix="", site=site, depth=0, where="** splat")
        return
    raise AssertionError(f"{site}: ** splat of {ast.dump(node)[:60]} inside a shipped dict literal — attribute it in _SPLAT_KEYS")


def _container_element(value: ast.AST) -> ast.expr | None:
    """The per-item expression of a comprehension — what a ``[...]``/``{...}`` comprehension ships."""
    if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return value.elt
    if isinstance(value, ast.DictComp):
        return value.value
    return None


def _nested_value_keys(
    value: ast.AST,
    path: str,
    site: str,
    constants: dict[str, str],
    resolve_name: _NameResolver | None = None,
    *,
    element_of: str | None = None,
    dict_forwarded: bool = False,
) -> Iterator[str]:
    """Keys nested INSIDE a value already reported at ``path``. Every shape is ENUMERATED; silence is not an arm.

    One authority for "what is inside a shipped value", because two walkers ask
    it: a value in a dict literal, and a value stored through a subscript
    (``changes["sources"] = {...}``). The subscript arm reported only the
    outer key until seat-fix-r4, so three ``diff_pipeline`` keys shipped to the
    model while the census had never enumerated them.

    Until this, the two readable shapes were an ``if``/``elif`` and EVERY other
    shape fell off the end and returned nothing. A comprehension therefore
    contributed its outer key and nothing under it: ``"version": 1`` added to
    the per-source dict of ``preview_pipeline``'s ``data.sources`` — a homonym
    of the envelope's own ``version``, the exact class ``d0c40b143`` added a
    rule to refuse — left the whole gate green with the census unmoved at 344
    rows, because the key never entered it (mutation ledger 4, the one
    survivor). The rule was sound; this walk was blind.

    Three verdicts, each named:

    * **Readable.** A dict literal, a list/tuple (every element, not just the
      first), a comprehension's element expression, and both branches of an
      ``x if c else y`` — recursed into, so what they ship is enumerated.
    * **Keyless.** A scalar constant or an f-string ships no keys at all.
    * **Opaque.** A name, attribute, subscript or call: the walker can see this
      is a REFERENCE, not that it is a container, and this position carries no
      enclosing function to resolve it through. It contributes nothing, and
      that is the honest limit of the position rather than a verdict — a
      payload built by an unattributed helper and stored under a plain key is
      still unseen here (recorded on elspeth-e405ad7cd2, not closed).

    Anything else REFUSES, naming the site. And inside a container the source
    proves IS one, ``element_of`` is set and the opaque arm no longer applies:
    the walker knows keys are shipped per item, so an element it cannot read is
    a refusal, resolved by attributing the element or restructuring the
    producer — never by letting it pass.
    """
    if dict_forwarded:
        assert not _is_cast(value), f"{site}: cast inside dict wrapper hides the value's shape"
    if isinstance(value, ast.Dict):
        yield from _dict_literal_keys(value, path + ".", site, constants, resolve_name, dict_forwarded=dict_forwarded)
        return
    element = _container_element(value)
    if element is not None:
        yield from _nested_value_keys(element, path + "[]", site, constants, resolve_name, element_of=path, dict_forwarded=dict_forwarded)
        return
    if isinstance(value, (ast.List, ast.Tuple)):
        for item in value.elts:
            yield from _nested_value_keys(item, path + "[]", site, constants, resolve_name, element_of=path, dict_forwarded=dict_forwarded)
        return
    if isinstance(value, ast.IfExp):
        yield from _nested_value_keys(value.body, path, site, constants, resolve_name, element_of=element_of, dict_forwarded=dict_forwarded)
        yield from _nested_value_keys(
            value.orelse, path, site, constants, resolve_name, element_of=element_of, dict_forwarded=dict_forwarded
        )
        return
    if isinstance(value, (ast.Constant, ast.JoinedStr)):
        return
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "dict":
        assert len(value.args) == 1 and not value.keywords, f"{site}: dict wrapper must have exactly one argument and no keywords"
        yield from _nested_value_keys(value.args[0], path, site, constants, resolve_name, element_of=element_of, dict_forwarded=True)
        return
    if isinstance(value, ast.Call) and _call_name(value) in _DATA_HELPER_PAYLOADS:
        yield from _attributed_call_keys(value, prefix=path + ".", site=site, depth=0, where="nested value")
        return
    if element_of is None:
        assert isinstance(value, _OPAQUE_REFERENCES), (
            f"{site}: {path} is a {type(value).__name__}, which is neither a shape the walker reads "
            f"nor a reference it names ({ast.dump(value)[:60]})"
        )
        return
    attribution = _CONTAINER_ELEMENT_PAYLOADS.get(element_of)
    if isinstance(attribution, _Elsewhere):
        return
    if attribution is not None:
        yield from _payload_keys(attribution, path + ".")
        return
    assert isinstance(value, ast.Call), (
        f"{site}: {element_of} ships one {type(value).__name__} per item, whose keys the walker cannot "
        f"read ({ast.dump(value)[:60]}) — attribute it in _CONTAINER_ELEMENT_PAYLOADS or restructure the producer"
    )
    yield from _attributed_call_keys(value, prefix=path + ".", site=site, depth=0, where=f"the element of {element_of}")


def _dict_literal_keys(
    node: ast.AST,
    prefix: str,
    site: str,
    constants: dict[str, str],
    resolve_name: _NameResolver | None = None,
    *,
    dict_forwarded: bool = False,
) -> Iterator[str]:
    """Dotted keys of a dict literal, recursing through nested dict literals and list/tuple-of-dict literals.

    Refuses (AssertionError) a key that is neither a string literal nor a module
    string constant, an unattributed ``**`` splat, and a ``cast(...)`` value:
    each would let a producer ship a key the walker cannot read.
    """
    assert isinstance(node, ast.Dict), f"{site}: expected a dict literal, got {type(node).__name__}"
    for key_node, value in zip(node.keys, node.values, strict=True):
        if key_node is None:
            for key in _splat_keys(value, site, constants, resolve_name, dict_forwarded=dict_forwarded):
                yield f"{prefix}{key}"
            continue
        key = _key_of(key_node, constants, site)
        assert not _is_cast(value), f"{site}: cast(...) hides the shape of {prefix}{key}"
        path = f"{prefix}{key}"
        yield path
        yield from _nested_value_keys(value, path, site, constants, resolve_name, dict_forwarded=dict_forwarded)


def _merged_mapping_keys(
    argument: ast.AST,
    *,
    form: str,
    where: str,
    constants: dict[str, str],
    path: Path | None,
) -> Iterator[str]:
    """Keys a mapping merged into a payload contributes: a dict literal, or a call to an owned TypedDict.

    ``target.update(x)`` and ``target |= x`` are ONE operation (``dict.update``
    and ``dict.__ior__`` both merge in place), so they read the same shapes and
    refuse the same ones through this one helper. ``form`` names the syntax in
    the refusal, because a merge the walker cannot read is a key shipped past
    the census whichever syntax wrote it.
    """
    if isinstance(argument, ast.Dict):
        yield from _dict_literal_keys(argument, "", where, constants)
        return
    if isinstance(argument, ast.Call):
        assert path is not None, f"{where}: {form} needs the walked file to resolve the payload type"
        yield from _typed_call_keys(argument, path, "", where)
        return
    raise AssertionError(f"{where}: {form} of {type(argument).__name__} is not a shape the walker reads")


def _subscript_assign_keys(
    fn: ast.AST,
    target: str,
    site: str,
    constants: dict[str, str],
    *,
    path: Path | None = None,
) -> Iterator[tuple[str, int]]:
    """``target["key"] = ...``, ``target.update(...)`` and ``target |= ...`` inside ``fn``: (key, lineno), in source order.

    ``ast.walk`` is breadth-first, so nested assignments would otherwise come
    out after their later siblings and the emission-order pins would lie.

    A subscript store reports what is INSIDE its value too
    (``_nested_value_keys``, the same policy a dict literal's values get). It
    reported only the outer key until seat-fix-r4, so
    ``changes["sources"] = {"added": ..., "removed": ..., "modified": ...}``
    shipped three ``diff_pipeline`` keys the census had never enumerated —
    taught ones, as it happens, which is why nothing else noticed.

    The merged argument — ``.update``'s or ``|=``'s — is read as a dict literal
    or as a call to an owned TypedDict (``path`` resolves the class nominally,
    ADR-032). Every other shape REFUSES: an update the walker cannot read used
    to be skipped silently whenever it had no positional argument, which is a
    key shipped past the census (red-team RED-R3-3, the sibling of the
    ``dict(...)`` arm below).

    ``|=`` is read HERE, in the walker every payload path already funnels
    through, rather than in each of them: this one arm covers ``to_dict``'s
    envelope (``_envelope_sites``), the applied-component echo, the failure
    helpers' owner branch and every per-tool ``data=`` local (``_expr_keys``).
    All four were blind to it — measured, four surviving mutants, one of them
    an ENVELOPE key added by ``result |= {...}`` that left the census at 341
    rows (red-team RED2-1, mutants A2d / A1 / C1 and E1). Only ``|=`` merges: a
    ``+=`` or ``&=`` on a payload name is refused by op, since neither ships
    keys a reader could act on and ``dict`` has no ``__iadd__`` at all.

    Finally the walk closes, in TWO assertions that ask opposite questions.

    ``_dict_mutations`` over ``_aliases_of`` asks "does anything other than
    what I read re-shape this payload?", and it is what makes the three
    exact-key pins trustworthy: alias stores, alias ``|=``, alias ``del``, a
    mutator call and ``result.data[...] = ...`` in one place instead of one arm
    per syntax. A second local bound to the same dict is not this name, so the
    loop above cannot see it — ``alias["zzz"] = ...`` in ``_failure_result``
    left the census at 401 rows, mypy clean, and survived a 10,126-test
    selection byte-identical to its baseline (red-team RED5-1).

    That question alone is still a set of RECOGNISED forms, and recognising
    forms is what made this walker wrong five rounds running — a ``dict(...)``
    re-wrap, a ``.update`` with no positional, a ``|=``, a nested value under a
    subscript, ``alias = data; alias["k"] = v``, and then three more the alias
    walk could not see because the payload LEAVES the name: ``_stamp(data)``
    where the callee stores into its argument, ``dict.update(data, {...})``
    where the alias is the argument rather than the receiver, and ``holder =
    {"payload": data}`` where the handle is another container. All three left
    the census at 401 rows with mypy clean, all three survived the whole
    10,128-test selection, and the first was measured putting its key on the
    real wire (red-team RED5B-1). So ``_unaccounted_loads`` asks the converse
    and unbounded question — "is every USE of this object one I have
    classified?" — and REFUSES anything else, the posture ``_OPAQUE_REFERENCES``
    and ``cast(...) hides the shape of ...`` already take elsewhere in this
    file. A call argument is the position where the object leaves what this
    file can read, so the callee must be named in ``_PAYLOAD_CONSUMERS``, whose
    guarantee is re-derived from each definition rather than trusted. Measured
    before landing: 33 walker call sites, 94 loads over 15 distinct positions,
    ZERO statements newly refused.

    SCOPE, since the check is only worth where it runs: ``_expr_keys``' Name
    branch returns before reaching this walker for a local attributed in
    ``_LOCAL_DATA_PAYLOADS`` (``{}`` in the live tree, so no live site) and for
    one already being resolved one level up, which is checked at that level.
    """
    found: list[tuple[str, int]] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name) and tgt.value.id == target:
                where = f"{site}:{node.lineno}"
                key = _key_of(tgt.slice, constants, where)
                assert not _is_cast(node.value), f"{where}: cast(...) hides the shape of {key}"
                found.append((key, node.lineno))
                found.extend((nested, node.lineno) for nested in _nested_value_keys(node.value, key, where, constants))
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == target:
            where = f"{site}:{node.lineno}"
            assert isinstance(node.op, ast.BitOr), (
                f"{where}: {target} is augmented by {type(node.op).__name__}, which is not a mapping merge — only |= merges keys into a dict"
            )
            form = f"{target} |= ..."
            found.extend(
                (key, node.lineno) for key in _merged_mapping_keys(node.value, form=form, where=where, constants=constants, path=path)
            )
        is_update = isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update"
        if is_update and isinstance(node.func.value, ast.Name) and node.func.value.id == target:
            where = f"{site}:{node.lineno}"
            assert len(node.args) == 1 and not node.keywords, f"{where}: {target}.update(...) takes exactly one positional mapping"
            form = f"{target}.update(...)"
            found.extend(
                (key, node.lineno) for key in _merged_mapping_keys(node.args[0], form=form, where=where, constants=constants, path=path)
            )
    read = {lineno for _key, lineno in found}
    aliases = _aliases_of(fn, target)
    mutations = _dict_mutations(fn, aliases, _results_carrying_names(fn, aliases))
    assert read == {lineno for lineno, _form in mutations}, (
        f"{site}: {target} is re-shaped by statements the census did not read — read lines {sorted(read)}, "
        f"mutations {mutations}. A store, merge, ``del`` or mutator call through an ALIAS of {target} "
        f"(or through the result carrying it) ships a key past the census: enumerate it here, or build the "
        f"payload so it has no second handle (red-team RED5-1)."
    )
    escapes = _unaccounted_loads(fn, aliases)
    assert not escapes, (
        f"{site}: {target} is used where the census cannot account for it — {escapes}. Whatever holds "
        f"the payload next can store into it where no walker looks, which ships a key past the census "
        f"with the row count unmoved and mypy clean (red-team RED5B-1). Build the payload so it has no "
        f"second handle; or, if the callee genuinely cannot re-shape what it is given, name it in "
        f"_PAYLOAD_CONSUMERS, where that claim is re-derived from its own definition."
    )
    yield from sorted(found, key=lambda item: item[1])


def _name_bindings(fn: ast.AST) -> Iterator[tuple[list[ast.expr], ast.AST]]:
    """Every ``a = <rhs>`` / ``a: T = <rhs>`` inside ``fn`` as (targets, rhs)."""
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            yield node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            yield [node.target], node.value


def _same_object_names(expr: ast.AST) -> Iterator[str]:
    """Names an expression can evaluate to WITHOUT copying: the bare name, and either branch of a
    conditional or of an ``or`` chain, to any depth.

    ``x = payload`` is not the only binding that yields a second handle on the
    same dict: ``data = source_blob_payload if data is None else {**data, ...}``
    (``sessions.py``) binds ``data`` to the payload object itself down one
    branch. Reading only the bare-Name form left ``alias = payload if cond else
    {}; alias["zzz"] = ...`` outside the alias set, which is the RED5-1 route
    again with two extra tokens. A dict display, a ``dict(...)`` call and a
    ``{**payload}`` splat all build a NEW mapping and are deliberately NOT here.
    """
    if isinstance(expr, ast.Name):
        yield expr.id
    elif isinstance(expr, ast.IfExp):
        yield from _same_object_names(expr.body)
        yield from _same_object_names(expr.orelse)
    elif isinstance(expr, ast.BoolOp):
        for value in expr.values:
            yield from _same_object_names(value)


def _aliases_of(fn: ast.AST, name: str) -> frozenset[str]:
    """``name`` plus every local bound to the same object, to a fixpoint: an alias of an alias is
    still the same dict object, so a store through any of them re-shapes the payload."""
    names = {name}
    while True:
        grown = set(names)
        for targets, rhs in _name_bindings(fn):
            if any(bound in names for bound in _same_object_names(rhs)):
                grown.update(target.id for target in targets if isinstance(target, ast.Name))
        if grown == names:
            return frozenset(names)
        names = grown


def _results_carrying(fn: ast.AST, payload: ast.AST) -> frozenset[str]:
    """Locals bound to the ``ToolResult(..., data=<payload>)`` call carrying ``payload``, and their aliases.

    Defence in depth, and say so honestly: ``ToolResult.__post_init__``
    deep-freezes ``data`` into a FRESH ``MappingProxyType``
    (``contracts/freeze.py``), so today ``result.data[k] = v`` is a runtime
    ``TypeError`` and a store on the caller's own dict after construction never
    reaches the wire — measured, not reasoned (verify-gate VG-F2). This arm
    exists for a future ``ToolResult`` variant that stops freezing; the pin
    docstring must not claim ``.data`` is the payload dict itself.
    """
    bound: set[str] = set()
    for targets, rhs in _name_bindings(fn):
        if not (isinstance(rhs, ast.Call) and _call_name(rhs) == "ToolResult"):
            continue
        if any(kw.arg == "data" and kw.value is payload for kw in rhs.keywords):
            bound.update(target.id for target in targets if isinstance(target, ast.Name))
    out: set[str] = set()
    for name in bound:
        out.update(_aliases_of(fn, name))
    return frozenset(out)


def _results_carrying_names(fn: ast.AST, aliases: frozenset[str]) -> frozenset[str]:
    """The same as ``_results_carrying``, addressed by the payload's NAMES rather than by its node.

    The three exact-key pins hold the payload EXPRESSION, so they can ask
    ``_results_carrying`` directly. ``_subscript_assign_keys`` is handed a name
    instead, so it finds the ``ToolResult(data=<that name>)`` calls first and
    then asks the same helper — one derivation of "which locals carry this
    payload", never a second copy of it.
    """
    out: set[str] = set()
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call) and _call_name(node) == "ToolResult"):
            continue
        for kw in node.keywords:
            if kw.arg == "data" and isinstance(kw.value, ast.Name) and kw.value.id in aliases:
                out.update(_results_carrying(fn, kw.value))
    return frozenset(out)


_DICT_MUTATORS = frozenset({"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"})


def _dict_mutations(fn: ast.AST, aliases: frozenset[str], results: frozenset[str]) -> list[tuple[int, str]]:
    """(lineno, form) of every statement that can re-shape the dict behind ``aliases``: a subscript
    store, augmented store, or ``del`` on an alias or on a result's ``.data``, an augmented store on
    the alias ITSELF (``payload |= {...}`` is ``dict.__ior__``, an in-place merge, not a rebinding),
    and any mutator method call (``update``, ``setdefault``, ``pop``, ...) on either. Source order.

    The bare-name augmented store is what made the exactness pins reachable
    past: the census now enumerates such a merge (``_subscript_assign_keys``),
    but a pin that asserts "this ``.update`` is the ONLY mutation" reads THIS
    walker, and without the arm ``feedback_data |= {...}`` was not a mutation
    to it (red-team RED2-1, mutant A1)."""

    def referenced(node: ast.AST) -> ast.AST | None:
        """The alias or result ``.data`` a store target names, seeing THROUGH a ``cast(...)``.

        ``cast`` is a no-op at runtime, so ``cast(dict[str, str], x)[k] = v`` stores
        into ``x`` while silencing mypy. The file's other walkers refuse a cast
        outright; a mutation walker has to look inside one instead, or the widening
        is a free pass (verify-gate VG-F1, mutant P5).
        """
        if isinstance(node, ast.Call) and _is_cast(node) and len(node.args) == 2:
            node = node.args[1]
        if isinstance(node, ast.Name):
            return node if node.id in aliases else None
        if isinstance(node, ast.Attribute) and node.attr == "data" and isinstance(node.value, ast.Name) and node.value.id in results:
            return node
        return None

    found: list[tuple[int, str]] = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript):
                    store = referenced(target.value)
                elif isinstance(node, ast.AugAssign):
                    # ``payload |= {...}`` mutates the SAME object; a plain
                    # ``payload = {...}`` rebinds the name and is a new payload
                    # the assignment walkers read instead.
                    store = referenced(target)
                else:
                    store = None
                if store is not None:
                    found.append((node.lineno, f"{type(node).__name__} through {ast.unparse(store)}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _DICT_MUTATORS:
            mutated = referenced(node.func.value)
            if mutated is not None:
                found.append((node.lineno, f".{node.func.attr} on {ast.unparse(mutated)}"))
    return sorted(found)


def _child_parents(fn: ast.AST) -> dict[ast.AST, ast.AST]:
    """Every node inside ``fn`` mapped to the node that holds it — ``ast`` records no parent link."""
    return {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}


def _consumer_refusal(call: ast.AST | None, label: str) -> str | None:
    """``None`` when the call is a named payload consumer, otherwise how the payload escapes into it.

    The callee must be a BARE NAME. ``_call_name`` reports ``holder.replace(x)``
    as ``replace``, so matching it alone would let ANY object's method that
    happens to share a consumer's name take the payload — and the uniqueness
    check that makes bare-name keying safe
    (``test_every_attributed_helper_name_answers_to_one_module``) reads
    definitions under ``web/composer``, so it cannot see an arbitrary receiver's
    attribute at all. Measured: all six live sites are bare names.
    """
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
        rendered = ast.unparse(call.func) if isinstance(call, ast.Call) else "?"
        return f"handed to {rendered}({label}...), whose callee is not a bare name this file can hold to a promise"
    if call.func.id in _PAYLOAD_CONSUMERS:
        return None
    return f"handed to {call.func.id}({label}...), which is not a named payload consumer"


def _unaccounted_load(node: ast.expr, parents: dict[ast.AST, ast.AST]) -> str | None:
    """``None`` when this LOAD of the payload cannot re-shape it, otherwise how it escapes the walk.

    The question is deliberately the opposite of ``_dict_mutations``': not
    "which mutations do I recognise" — a set that has been wrong at every round
    — but "is every USE of this object one I have classified". A load in an
    unclassified position REFUSES, the same posture ``_OPAQUE_REFERENCES`` and
    ``cast(...) hides the shape of ...`` already take a few helpers away.
    """
    child: ast.AST = node
    while True:
        parent = parents.get(child)
        if parent is None:
            return "read at a position with no enclosing expression"
        if isinstance(parent, ast.Subscript) and parent.value is child:
            # ``payload["k"]`` — a store, a read or a ``del``. The walker reads the stores and
            # merges, ``_dict_mutations`` reports the rest, and the assertion above holds the two
            # equal.
            return None
        if isinstance(parent, ast.Attribute) and parent.value is child:
            # ``payload.update(...)`` / ``payload.pop(...)`` — but only where the attribute IS the
            # call's callee. ``_dict_mutations`` matches a mutator on ``node.func.attr``, so
            # ``stamp = payload.update`` then ``stamp({...})`` is a mutator call it never sees:
            # the method is bound here and invoked through a name that is not an alias of anything.
            grandparent = parents.get(parent)
            if isinstance(grandparent, ast.Call) and grandparent.func is parent:
                return None
            return f"bound as {ast.unparse(parent)} rather than called there, so no mutator walker sees the call"
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is child:
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            if all(isinstance(target, ast.Name) for target in targets):
                return None  # a second handle, which ``_aliases_of`` follows and this walk then covers
            # ``holder["p"] = payload`` / ``box.p = payload``: ``_aliases_of`` grows its set from
            # bare-Name targets only, and ``_dict_mutations``' ``referenced()`` has the same
            # restriction, so a store through THIS handle is invisible to both assertions.
            return f"bound to {', '.join(ast.unparse(target) for target in targets)}, a handle ``_aliases_of`` does not follow"
        if isinstance(parent, (ast.Compare, ast.UnaryOp)):
            return None  # ``"k" in payload``, ``payload is None``, ``not payload``: reads only
        if isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)) and parent.iter is child:
            return None  # iterating a mapping yields its keys and cannot re-shape it
        if isinstance(parent, ast.Dict):
            splatted = [value for value, key in zip(parent.values, parent.keys, strict=True) if key is None]
            if any(value is child for value in splatted):
                return None  # ``{**payload, ...}`` COPIES into a new dict the walkers read on its own
            return "bound into a dict display, which keeps a handle on it"
        if isinstance(parent, ast.Return):
            return None  # leaves this function; the site that receives it is walked in its own right
        if isinstance(parent, (ast.Tuple, ast.List)) and isinstance(parents.get(parent), ast.Return):
            return None  # ``return payload, None`` — the same boundary, one container out
        if isinstance(parent, ast.keyword):
            return _consumer_refusal(parents.get(parent), f"{parent.arg}=")
        if isinstance(parent, ast.Call):
            if any(arg is child for arg in parent.args):
                return _consumer_refusal(parent, "")
            return f"read inside a {_call_name(parent)}(...) call in a position this walker does not classify"
        if isinstance(parent, (ast.IfExp, ast.BoolOp)):
            child = parent  # yields the SAME object; whatever consumes the conditional consumes this
            continue
        return f"read under {type(parent).__name__}, a position this walker does not classify"


def _unaccounted_loads(fn: ast.AST, aliases: frozenset[str]) -> list[str]:
    """Every LOAD of ``aliases`` inside ``fn`` that sits somewhere this file has not classified."""
    parents = _child_parents(fn)
    found: set[str] = set()
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Name) and node.id in aliases and isinstance(node.ctx, ast.Load)):
            continue
        escape = _unaccounted_load(node, parents)
        if escape is not None:
            found.add(f"line {node.lineno}: {node.id} {escape}")
    return sorted(found)


def _initial_dict_assign(fn: ast.AST, target: str, site: str) -> ast.Dict:
    for node in ast.walk(fn):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            tgt = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(tgt, ast.Name) and tgt.id == target and isinstance(node.value, ast.Dict):
                return node.value
    raise AssertionError(f"{site}: {target} is not initialised from a dict literal")


def _payload_keys(payload: type | None, prefix: str) -> list[str]:
    if payload is None:
        return []
    if typing.is_typeddict(payload):
        return _typed_keys(payload, prefix)
    assert issubclass(payload, BaseModel), f"{payload!r} is neither a TypedDict nor a pydantic model"
    return [f"{prefix}{name}" for name in payload.model_fields]


def _owned_payload_type(value: object) -> type | None:
    """``value`` when it is one of the two owned payload shapes ``_payload_keys`` reads — a
    TypedDict class or a pydantic model class — else None. Nominal (ADR-032): a class is a
    payload type by what it IS, never by whether it happens to carry ``model_fields``."""
    if isinstance(value, type) and (typing.is_typeddict(value) or issubclass(value, BaseModel)):
        return value
    return None


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _composer_sources() -> list[ParsedPythonFile]:
    """Every gate-visible module under ``web/composer``, enumerated and parsed once.

    Never a private recursive glob of this package: such a walk sees worktrees,
    virtualenvs and a sibling session's scratch file, and it reads a tree that may
    have moved under it. ``tests/helpers/tree_gate`` derives the file set from the
    exclusion authority (``elspeth_lints.core.ast_walker``), subtracts what git
    ignores so a local run measures the tree CI measures, and raises rather than
    silently skipping a file that vanishes mid-walk — a silent skip would narrow
    this census without telling anyone. ``test_python_file_walker_authority``
    forbids a second walker anywhere under ``tests/`` for exactly that reason.
    """
    return list(iter_gate_sources(COMPOSER))


# --- probes (module level: postponed annotations break function-local TypedDicts) ----------------


class _ProbeEntry(TypedDict):
    code: str
    detail: NotRequired[str]


class _ProbeEnvelope(TypedDict):
    items: list[_ProbeEntry]
    nested: _ProbeEntry


_PROBE_TO_DICT = """
_K: Final[str] = "const_key"
class ToolResult:
    def to_dict(self):
        result: dict[str, Any] = {"success": True, "validation": {"is_valid": True, "errors": []}, "version": 1}
        if self.data is not None:
            result["data"] = self.data
        result[_K] = 1
        result["nested"] = {"inner": 1, "deep": {"leaf": 2}}
        result.update({"late": 2})
        return result
"""

_PROBE_SPLAT = """
class ToolResult:
    def to_dict(self):
        result = {"success": True, **self.extra}
        return result
"""

_PROBE_CAST = """
class ToolResult:
    def to_dict(self):
        result = {"success": True}
        result["data"] = cast(JsonValue, self.data)
        return result
"""

_PROBE_DYNAMIC_KEY = """
class ToolResult:
    def to_dict(self):
        result = {"success": True}
        result[self.key_name] = 1
        return result
"""

_PROBE_NESTED_TUPLE = """
def f():
    return {"components": ({"component_id": "x", "fields": ("a",)},), "repair": {"inline_form": {"instruction": "i"}}}
"""

# The laundering form ``_casts_to`` exists to find, and the two shapes it must call clean: a cast to
# some OTHER type (the ordinary widening this file is full of) and a body with no cast at all. The
# live tree has none of the first since _serialize_node was annotated, so this probe is its consumer.
_PROBE_CAST_BODIED_ATTRIBUTION = """
def launders(node):
    payload = cast(_ProbePayload, _untyped_serializer(node))
    return payload


def casts_something_else(node):
    payload = cast(dict[str, str], _untyped_serializer(node))
    return _ProbePayload(id=payload["id"])


def derives(node):
    return _typed_serializer(node)
"""

# One nested value per arm of ``_nested_value_keys``: the four comprehensions, a multi-element
# list, both branches of a conditional, the two keyless scalars, an opaque reference, and an
# empty container. The keys are deliberately distinct per arm, so which arm ran is legible from
# the result alone rather than inferred.
_PROBE_NESTED_SHAPES = """
def f(rows, flag, other):
    return {
        "from_list_comp": [{"a": 1} for r in rows],
        "from_dict_comp": {r: {"b": 2} for r in rows},
        "from_generator": ({"c": 3} for r in rows),
        "from_set_comp": {f"{r}" for r in rows},
        "from_list": [{"d": 4}, {"e": 5}],
        "from_ifexp": {"g": 6} if flag else {"h": 7},
        "keyless_constant": 1,
        "keyless_fstring": f"{flag}",
        "opaque_reference": other.payload,
        "empty": [],
    }
"""

# Shapes no arm reads. The first two sit in a plain value position, where the walker names
# references it cannot resolve but refuses anything it cannot even classify; the last two are
# ELEMENTS of a container the source proves ships keys per item, where a reference is refused
# too because the walker knows there is something under it to enumerate.
_PROBE_NESTED_BINOP = """
def f(head, tail):
    return {"note": head + tail}
"""

_PROBE_NESTED_WALRUS = """
def f(other):
    return {"payload": (bound := other.payload)}
"""

_PROBE_NESTED_BARE_ELEMENT = """
def f(rows):
    return {"items": [row for row in rows]}
"""

_PROBE_NESTED_UNATTRIBUTED_ELEMENT = """
def f(rows):
    return {"items": [_serialize_nothing(row) for row in rows]}
"""

_PROBE_IMPORTED_KEY = """
def f():
    return {_SOURCE_BLOB_REF_OPTION_KEY: "boom", "other": 1}
"""

# Annotated ``data=`` locals, one per arm of ``_owned_payload_type``. The RHS keys are
# deliberately DISJOINT from every annotation's fields, so which branch ran is legible from
# the key set alone. The names must be live module-level bindings of ``_common.py``: that is
# the namespace ``_expr_keys`` resolves an annotation through.
_PROBE_ANNOTATED_LOCALS = """
def typed_dict_annotated():
    payload: _FullPipelineStatePayload = {"rhs_only": 1}
    return ToolResult(success=True, data=payload)


def pydantic_annotated():
    payload: PluginSchemaInfo = {"rhs_only": 1}
    return ToolResult(success=True, data=payload)


def plain_class_annotated():
    payload: ToolResult = {"rhs_only": 1}
    return ToolResult(success=True, data=payload)


def non_type_annotated():
    payload: _SOURCE_BLOB_REF_OPTION_KEY = {"rhs_only": 1}
    return ToolResult(success=True, data=payload)
"""

# Two functions in ONE file binding the SAME local name: the fixture for whether local-payload
# attribution is keyed on the enclosing function or merely on (file, local).
_PROBE_SHARED_LOCAL_NAME = """
def build_alpha():
    payload = {"alpha": 1}
    return ToolResult(success=True, data=payload)


def build_beta():
    payload = {"beta": 2}
    return ToolResult(success=True, data=payload)
"""

_PROBE_ALIAS_STORES = """
def f():
    payload = {"status": "x"}
    _p = payload
    _q: dict[str, str] = _p
    _q["late"] = "y"
    result = ToolResult(success=True, data=payload)
    other = result
    other.data["later"] = 1
    result.data.update({"z": 1})
    del _p["status"]
    cast(dict[str, str], _p)["cast_store"] = "z"
    cast(dict[str, int], result.data)["cast_data"] = 2
    unrelated = {"k": 1}
    unrelated["k"] = 2
    cast(dict[str, int], unrelated)["k"] = 3
    _q |= {"merged": "y"}
    result.data |= {"merged_data": 1}
    unrelated |= {"k": 4}
    return result
"""

# The twelve routes by which the payload leaves the statements the walker reads, and one function
# whose every use of it is accounted. The first three are red-team RED5B-1's measured survivors (each
# SHIPPED its key with the census at 401 rows and mypy clean); the fourth is the conditional alias
# ``_same_object_names`` exists for; the next two are the ways a bare CALLEE NAME is not enough —
# an impostor receiver whose method shares a consumer's name, and a mutator bound before it is
# called. The last four are red-team RED-F-1's measured survivors and the two dimensions of the
# guard that closed them (RED-CONF-1): an assignment whose TARGET is not a bare name binds a handle
# ``_aliases_of`` cannot grow its set from, so the store through it is invisible to the mutation
# assertion as well — and the target can be plain or ANNOTATED, alone or in a target LIST that mixes
# a bare name with one of these. Without a probe on each dimension, reverting the AnnAssign half or
# relaxing ``all`` to ``any`` leaves this file green while the key reaches the wire.
#
# The final two come from the systems seat's survey of the same shape (SYS-C1/SYS-C2) and carry the
# RULE it measured: a guard owes a probe per cell where its own predicate enumerates a FINITE space
# AND the unwitnessed direction is fail-OPEN. Relaxing ``grandparent.func is parent`` (a mutator
# handed to a callee that may store and call it later) and dropping the ``Return`` condition on the
# tuple/list arm each left this file green; narrowing the equally unprobed ``(Compare, UnaryOp)``
# arm did NOT, because a fail-CLOSED cell is witnessed by live code whether or not anyone wrote a
# probe, while a fail-open cell cannot be witnessed by a tree that lacks the shape. That asymmetry
# is why RED-F-1 shipped a key past a green gate, and it is the reason to write probes here rather
# than to trust the corpus. Where the predicate instead tests membership in an OPEN universe of node
# types (``_OPAQUE_REFERENCES``), a per-shape probe cannot close the gap and the disclosed-minimum
# treatment stands.
# ``stays_accounted`` is the other direction, without which a mutant that refused everything would
# pass.
_PROBE_ESCAPING_PAYLOADS = """
def escapes_into_a_call():
    payload = {"status": "x"}
    _stamp(payload)
    return ToolResult(success=True, data=payload)


def escapes_through_an_unbound_mutator():
    payload = {"status": "x"}
    dict.update(payload, {"zzz": "y"})
    return ToolResult(success=True, data=payload)


def escapes_into_a_container():
    payload = {"status": "x"}
    holder = {"payload": payload}
    holder["payload"]["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_through_a_conditional_alias(flag):
    payload = {"status": "x"}
    alias = payload if flag else {}
    alias["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_through_an_impostor_consumer(holder):
    payload = {"status": "x"}
    holder.replace(payload)
    return ToolResult(success=True, data=payload)


def escapes_through_a_bound_method():
    payload = {"status": "x"}
    stamp = payload.update
    stamp({"zzz": "y"})
    return ToolResult(success=True, data=payload)


def escapes_into_a_subscript_handle(holder):
    payload = {"status": "x"}
    holder["p"] = payload
    holder["p"]["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_into_an_attribute_handle(box):
    payload = {"status": "x"}
    box.p = payload
    box.p["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_into_an_annotated_attribute_handle(box):
    payload = {"status": "x"}
    box.p: dict = payload
    box.p["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_into_a_mixed_target(box):
    payload = {"status": "x"}
    keep = box.p = payload
    box.p["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def escapes_as_a_handed_out_mutator(other):
    payload = {"status": "x"}
    other(payload.update)
    return ToolResult(success=True, data=payload)


def escapes_into_a_tuple_handle():
    payload = {"status": "x"}
    holder = (payload,)
    holder[0]["zzz"] = "y"
    return ToolResult(success=True, data=payload)


def stays_accounted(other):
    payload = {"status": "x"}
    payload["also"] = "y"
    if "also" in payload and payload is not other:
        payload["also"] = "z"
    encoded = canonical_json(payload)
    for key in payload:
        other[key] = encoded
    return _discovery_result(None, payload)
"""


# One ``.update`` per readable and unreadable shape. ``_FullPipelineStatePayload`` must be a
# live module-level binding of ``_common.py``: that is the namespace ``_typed_call_keys``
# resolves the class through, exactly as it does for a real site.
_PROBE_UPDATE_SHAPES = """
def typed_call():
    payload = {}
    payload.update(_FullPipelineStatePayload(sources={}, nodes=[], outputs=[], edges=[], metadata={}, inspection={}))
    return payload


def unreadable_name():
    payload = {}
    other = {"success": True}
    payload.update(other)
    return payload


def unreadable_kwargs():
    payload = {}
    payload.update(success=True)
    return payload


def unreadable_empty():
    payload = {}
    payload.update()
    return payload


def merged_literal():
    payload = {}
    payload |= {"merged": 1}
    return payload


def merged_typed_call():
    payload = {}
    payload |= _FullPipelineStatePayload(sources={}, nodes=[], outputs=[], edges=[], metadata={}, inspection={})
    return payload


def merged_unreadable():
    payload = {}
    other = {"success": True}
    payload |= other
    return payload


def merged_by_the_wrong_operator():
    payload = {}
    payload += {"success": True}
    return payload
"""


def test_walker_reads_an_update_of_an_owned_typed_dict_and_refuses_every_other_shape() -> None:
    """A merge into a payload — ``target.update(...)`` or ``target |= ...`` — is readable as a dict literal or an owned TypedDict call, and REFUSES otherwise.

    Before this, the arm required ``node.args`` and yielded nothing when the
    argument list was empty, so ``payload.update(other)`` was read as zero keys
    and ``payload.update(success=True)`` was skipped outright — a key on the
    wire that the census never enumerates and the teaching gate therefore never
    adjudicates (red-team RED-R3-3, the ``dict(...)`` sibling of the same
    shape). The TypedDict arm is what lets a payload be closed by its type at
    the merge site instead of by a walker chasing a dict literal.

    ``|=`` is the same operation written differently (``dict.__ior__``) and was
    read by nothing: four mutants merging a key into a payload that way left
    the census at 341 rows and the gate green (red-team RED2-1). It reads the
    identical shapes through ``_merged_mapping_keys``, so the two syntaxes
    cannot drift apart, and every OTHER augmented operator on a payload name is
    refused by op rather than read — ``payload += {...}`` is a runtime
    ``TypeError`` on a dict, so reading keys from it would report a wire that
    cannot exist.
    """
    tree = ast.parse(_PROBE_UPDATE_SHAPES)
    keys = [k for k, _ in _subscript_assign_keys(_function(tree, "typed_call"), "payload", "probe", {}, path=COMMON)]
    assert keys == ["sources", "nodes", "outputs", "edges", "metadata", "inspection"]
    assert keys == list(typing.get_type_hints(common._FullPipelineStatePayload)), (
        "the CALL orders the wire; the pin holds it equal to the class's declaration order"
    )
    assert [k for k, _ in _subscript_assign_keys(_function(tree, "merged_literal"), "payload", "probe", {}, path=COMMON)] == ["merged"]
    assert [k for k, _ in _subscript_assign_keys(_function(tree, "merged_typed_call"), "payload", "probe", {}, path=COMMON)] == keys

    for fn_name, expected in (
        ("unreadable_name", "is not a shape the walker reads"),
        ("unreadable_kwargs", "takes exactly one positional mapping"),
        ("unreadable_empty", "takes exactly one positional mapping"),
        ("merged_unreadable", "is not a shape the walker reads"),
        ("merged_by_the_wrong_operator", "only |= merges keys into a dict"),
    ):
        with pytest.raises(AssertionError, match=re.escape(expected)):
            list(_subscript_assign_keys(_function(tree, fn_name), "payload", "probe", {}, path=COMMON))


# One owner assignment per unreadable RHS, against the two shapes the walker does read
# (a dict literal, and a bare ``dict(<seed>)`` re-wrap).
_PROBE_OWNER_SHAPES = """
def readable_literal():
    data = {"status": "x"}
    return ToolResult(success=False, data=data)


def readable_rewrap():
    data = dict(seed)
    return ToolResult(success=False, data=data)


def dict_with_kwargs():
    data = dict(seed, success=True)
    return ToolResult(success=False, data=data)


def dict_with_two_args():
    data = dict(seed, other)
    return ToolResult(success=False, data=data)


def owner_from_a_call():
    data = build_payload()
    return ToolResult(success=False, data=data)
"""


def _probe_owner_keys(fn_name: str) -> list[str]:
    """Run ``_failure_data_sites``' owner branch — the SAME function, not a copy — over one probe function.

    The branch is reached through ``_owner_assignment_keys`` rather than through
    ``_FAILURE_DATA_HELPERS`` because that tuple names LIVE helpers; a parked
    probe row would be a curated input a reviewer cannot check (the reason
    c1f1d4622 gave for monkeypatching instead of parking).

    It used to re-implement the branch here instead, which is a pin passing on
    its own copy: deleting either ``dict(...)`` refusal from the walker left the
    whole gate file green, 34 passed exit 0 (seat-fix-r4, mutants P1/P2).
    """
    fn = _function(ast.parse(_PROBE_OWNER_SHAPES), fn_name)
    return [key for key, _ in _owner_assignment_keys(fn, "data", "probe", {}, prefix="data.").keys]


def test_failure_owner_assignment_refuses_every_rhs_it_cannot_read() -> None:
    """The owner branch reads a dict literal or a BARE ``dict(<seed>)``; everything else refuses.

    ``dict(<seed>, success=True)`` adds a key at the re-wrap that the walker
    never reported, and no other test in the tree killed it (red-team RED-R3-3,
    mutant G3: gate green, and green again with a key that is not a homonym of
    anything, so it never even reached the census). A call the walker does not
    recognise is now a named refusal rather than a silent skip, matching what
    ``_typed_call_keys`` already does on the inline ``data=`` branch.
    """
    assert _probe_owner_keys("readable_literal") == ["data.status"]
    assert _probe_owner_keys("readable_rewrap") == []
    for fn_name, expected in (
        ("dict_with_kwargs", "adds keys the census cannot see"),
        ("dict_with_two_args", "re-wraps exactly one seed"),
        ("owner_from_a_call", "is not a shape the walker reads"),
    ):
        with pytest.raises(AssertionError, match=expected):
            _probe_owner_keys(fn_name)


def test_walker_reads_literal_constant_subscript_and_update_keys_in_emission_order() -> None:
    """Both walkers report what is nested inside a value, and in the order the wire is built.

    The ``nested`` store is the arm seat-fix-r4 added: a subscript store used to
    report its outer key only, so a dict literal stored that way shipped its
    members past the census (three live ``diff_pipeline`` keys did).
    """
    tree = ast.parse(_PROBE_TO_DICT)
    fn = _function(tree, "to_dict", in_class="ToolResult")
    constants = _module_str_constants(tree)
    initial = list(_dict_literal_keys(_initial_dict_assign(fn, "result", "probe"), "", "probe", constants))
    later = [k for k, _ in _subscript_assign_keys(fn, "result", "probe", constants)]
    assert initial == ["success", "validation", "validation.is_valid", "validation.errors", "version"]
    assert later == ["data", "const_key", "nested", "nested.inner", "nested.deep", "nested.deep.leaf", "late"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (_PROBE_SPLAT, "** splat"),
        (_PROBE_CAST, "cast(...) hides"),
        (_PROBE_DYNAMIC_KEY, "non-literal key"),
    ],
    ids=["splat", "cast", "dynamic-key"],
)
def test_walker_refuses_shapes_it_cannot_read(source: str, message: str) -> None:
    tree = ast.parse(source)
    fn = _function(tree, "to_dict", in_class="ToolResult")
    constants = _module_str_constants(tree)
    with pytest.raises(AssertionError, match=re.escape(message)):
        list(_dict_literal_keys(_initial_dict_assign(fn, "result", "probe"), "", "probe", constants))
        list(_subscript_assign_keys(fn, "result", "probe", constants))


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("{**{'inline': {'leaf': 1}}}", ["data.inline", "data.inline.leaf"]),
        ("{**({'yes': 1} if flag else {})}", ["data.yes"]),
        ("{**({} if flag else {'no': 1})}", ["data.no"]),
        (
            "{'first': 1, **({'yes': {'leaf': 1}} if flag else {'no': 1}), 'last': 1}",
            ["data.first", "data.yes", "data.yes.leaf", "data.no", "data.last"],
        ),
        (
            "{**({'yes': 1} if flag else {**({'nested': 1} if other else {'tail': 1})})}",
            ["data.yes", "data.nested", "data.tail"],
        ),
    ],
)
def test_splat_walker_reads_inline_and_both_conditional_mappings(expression: str, expected: list[str]) -> None:
    """Skipping either arm, nested mappings, or applying the outer prefix twice loses these paths."""
    value = ast.parse(expression, mode="eval").body
    assert list(_dict_literal_keys(value, "data.", "splat-probe", {})) == expected


def test_conditional_splat_keeps_constant_local_and_helper_context() -> None:
    """The conditional must not drop the dictionary reader's constants or handler-local resolver."""
    source = """
from elspeth.web.composer.tools._common import _SOURCE_BLOB_REF_OPTION_KEY
MODULE_KEY = "module_key"

def splat_context():
    payload = {"local_key": {"inner": 1}}
    return ToolResult(data={**({_SOURCE_BLOB_REF_OPTION_KEY: {MODULE_KEY: 1}, **payload} if flag else _blob_create_payload())})
"""
    assert _probe_data_keys(source, "splat_context") == [
        "data.blob_ref",
        "data.blob_ref.module_key",
        "data.local_key",
        "data.local_key.inner",
        "data.blob_id",
        "data.filename",
        "data.mime_type",
        "data.size_bytes",
        "data.content_hash",
        "data.originated_in",
    ]


@pytest.mark.parametrize("arm", ["body", "orelse"])
@pytest.mark.parametrize(
    ("unreadable", "reason"),
    [
        ("{dynamic_key: 1}", "non-literal key"),
        ("missing", "** splat of Name("),
        ("unregistered_helper()", "** splat built by unattributed helper 'unregistered_helper'"),
        ("left | right", "** splat of BinOp("),
        ("cast(Payload, raw)", "** splat built by unattributed helper 'cast'"),
        ("{'value': cast(Payload, raw)}", "cast(...) hides the shape of value"),
    ],
)
def test_conditional_splat_refuses_each_unreadable_arm(arm: str, unreadable: str, reason: str) -> None:
    """A readable sibling cannot hide an unreadable mapping, key, helper, or cast."""
    body, orelse = (unreadable, "{'readable': 1}") if arm == "body" else ("{'readable': 1}", unreadable)
    value = ast.parse(f"{{**({body} if flag else {orelse})}}", mode="eval").body
    with pytest.raises(AssertionError, match=re.escape(f"splat-probe: {reason}")):
        list(_dict_literal_keys(value, "data.", "splat-probe", {}))


@pytest.mark.parametrize("arm", ["body", "orelse"])
@pytest.mark.parametrize("cast_arm", ["body", "orelse"])
def test_conditional_splat_forwards_dict_wrapper_cast_refusal(arm: str, cast_arm: str) -> None:
    """Losing dict_forwarded at either splat recursion permits a cast hidden in a nested value."""
    body, orelse = ("cast(Payload, raw)", "{}") if cast_arm == "body" else ("{}", "cast(Payload, raw)")
    unreadable = f"{{'nested': {body} if inner_flag else {orelse}}}"
    body, orelse = (unreadable, "{}") if arm == "body" else ("{}", unreadable)
    value = ast.parse(f"dict({{**({body} if flag else {orelse})}})", mode="eval").body
    with pytest.raises(AssertionError, match="splat-probe: cast inside dict wrapper hides the value's shape"):
        list(_nested_value_keys(value, "data.payload", "splat-probe", {}))


def test_conditional_splat_does_not_treat_predicate_or_helper_inputs_as_payload_casts() -> None:
    value = ast.parse("dict({**({'yes': 1} if cast(bool, flag) else _blob_create_payload(cast(Input, raw)))})", mode="eval").body
    assert list(_nested_value_keys(value, "data.payload", "splat-probe", {})) == [
        "data.payload.yes",
        "data.payload.blob_id",
        "data.payload.filename",
        "data.payload.mime_type",
        "data.payload.size_bytes",
        "data.payload.content_hash",
        "data.payload.originated_in",
    ]


def test_walker_recurses_through_tuple_of_dicts_and_nested_dicts() -> None:
    tree = ast.parse(_PROBE_NESTED_TUPLE)
    fn = _function(tree, "f")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    assert ret.value is not None
    assert list(_dict_literal_keys(ret.value, "data.", "probe", {})) == [
        "data.components",
        "data.components[].component_id",
        "data.components[].fields",
        "data.repair",
        "data.repair.inline_form",
        "data.repair.inline_form.instruction",
    ]


def _nested_probe_keys(source: str) -> list[str]:
    tree = ast.parse(source)
    fn = _function(tree, "f")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    assert ret.value is not None
    return list(_dict_literal_keys(ret.value, "data.", "probe", {}))


def test_nested_walker_reads_every_container_shape_and_names_what_it_cannot() -> None:
    """Each arm of ``_nested_value_keys``, so the ENUMERATION is pinned rather than assumed.

    The arms that matter here are the comprehensions. Before them the helper
    was an ``if``/``elif`` over two literal shapes and everything else fell off
    the end reporting nothing, so a key added inside a comprehension-valued
    payload never entered the census at all — measured by a mutant that put
    ``version`` inside ``preview_pipeline``'s ``data.sources`` and left the
    whole gate green (mutation ledger 4). The list arm walks EVERY element, not
    just the first: a heterogeneous list ships each element's keys.
    """
    assert _nested_probe_keys(_PROBE_NESTED_SHAPES) == [
        "data.from_list_comp",
        "data.from_list_comp[].a",
        "data.from_dict_comp",
        "data.from_dict_comp[].b",
        "data.from_generator",
        "data.from_generator[].c",
        "data.from_set_comp",
        "data.from_list",
        "data.from_list[].d",
        "data.from_list[].e",
        "data.from_ifexp",
        "data.from_ifexp.g",
        "data.from_ifexp.h",
        "data.keyless_constant",
        "data.keyless_fstring",
        "data.opaque_reference",
        "data.empty",
    ]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (_PROBE_NESTED_BINOP, "data.note is a BinOp, which is neither a shape the walker reads"),
        (_PROBE_NESTED_WALRUS, "data.payload is a NamedExpr, which is neither a shape the walker reads"),
        (_PROBE_NESTED_BARE_ELEMENT, "data.items ships one Name per item, whose keys the walker cannot read"),
        (_PROBE_NESTED_UNATTRIBUTED_ELEMENT, "the element of data.items built by unattributed helper"),
    ],
    ids=["binop", "walrus", "bare-element", "unattributed-element"],
)
def test_nested_walker_refuses_a_value_it_can_neither_read_nor_name(source: str, message: str) -> None:
    """Silence is not an arm: a nested value outside the enumeration REFUSES, naming the site.

    Two registers, and the difference is what the SOURCE proves. In a plain
    value position the walker can see a name, attribute, subscript or call is a
    REFERENCE — it cannot resolve one here (no enclosing function) and says so
    by reporting nothing — but a shape it cannot even classify is a refusal.
    Inside a comprehension or a list the source proves keys ship per item, so
    an element it cannot read is a refusal too: a reference is no longer an
    honest limit when the walker knows there is a payload underneath it.

    Without these, deleting the refusals is invisible — the census had no site
    that exercised the unreadable branch, which is exactly why the surviving
    mutant survived.
    """
    with pytest.raises(AssertionError, match=re.escape(message)):
        _nested_probe_keys(source)


def test_typed_keys_recurse_through_nested_and_list_of_typed_dicts() -> None:
    assert _typed_keys(_ProbeEnvelope, "x.") == [
        "x.items",
        "x.items[].code",
        "x.items[].detail",
        "x.nested",
        "x.nested.code",
        "x.nested.detail",
    ]


class _MappedProbeLeaf(TypedDict):
    label: str


class _MappedProbeEntry(TypedDict):
    name: str
    nested: NotRequired[dict[str, _MappedProbeLeaf] | None]


class _MappedProbePayload(TypedDict, total=False):
    entries: Required[dict[str, _MappedProbeEntry]]
    nullable_map: dict[str, _MappedProbeLeaf] | None
    direct: _MappedProbeLeaf | None
    sequence: list[_MappedProbeLeaf] | None
    readonly_map: Mapping[str, _MappedProbeLeaf]
    mutable_map: MutableMapping[str, _MappedProbeLeaf]
    readonly_sequence: Sequence[_MappedProbeLeaf] | None
    mutable_sequence: MutableSequence[_MappedProbeLeaf]


class _NonTextMapProbeEntry(TypedDict):
    entries: dict[int, _MappedProbeLeaf] | None


class _NonTextMapProbePayload(TypedDict):
    group: _NonTextMapProbeEntry


class _NonTextMappingProbeEntry(TypedDict):
    entries: Mapping[int, _MappedProbeLeaf]


class _NonTextMappingProbePayload(TypedDict):
    group: _NonTextMappingProbeEntry


class _OpenContainerProbePayload(TypedDict):
    scalars: dict[str, int]
    scalar_mapping: Mapping[str, int]
    json: JsonValue
    options: CompositionJsonObject
    unsupported_tuple: tuple[_MappedProbeLeaf, str]


@pytest.mark.parametrize("walk", [_typed_keys, _payload_keys])
def test_mapped_record_paths_include_dynamic_entries(walk: Callable[[type, str], list[str]]) -> None:
    assert walk(_MappedProbePayload, "data.") == [
        "data.entries",
        "data.entries[].name",
        "data.entries[].nested",
        "data.entries[].nested[].label",
        "data.nullable_map",
        "data.nullable_map[].label",
        "data.direct",
        "data.direct.label",
        "data.sequence",
        "data.sequence[].label",
        "data.readonly_map",
        "data.readonly_map[].label",
        "data.mutable_map",
        "data.mutable_map[].label",
        "data.readonly_sequence",
        "data.readonly_sequence[].label",
        "data.mutable_sequence",
        "data.mutable_sequence[].label",
    ]


def test_mapped_payload_attribution_tracks_a_new_entry_child(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "data.entries[].added" not in _payload_keys(_MappedProbePayload, "data.")
    monkeypatch.setitem(_MappedProbeEntry.__annotations__, "added", str)
    assert "data.entries[].added" in _payload_keys(_MappedProbePayload, "data.")


@pytest.mark.parametrize("walk", [_typed_keys, _payload_keys])
@pytest.mark.parametrize("payload", [_NonTextMapProbePayload, _NonTextMappingProbePayload])
def test_record_maps_refuse_non_text_keys_with_the_field_path(walk: Callable[[type, str], list[str]], payload: type) -> None:
    with pytest.raises(ValueError, match=r"data\.group\.entries.*\bstr\b.*\bint\b"):
        walk(payload, "data.")


@pytest.mark.parametrize("walk", [_typed_keys, _payload_keys])
def test_open_containers_stay_leaves(walk: Callable[[type, str], list[str]]) -> None:
    assert walk(_OpenContainerProbePayload, "data.") == [
        "data.scalars",
        "data.scalar_mapping",
        "data.json",
        "data.options",
        "data.unsupported_tuple",
    ]


def test_walker_resolves_import_bound_str_constants() -> None:
    """The ``from m import NAME`` branch of ``_module_str_constants`` is load-bearing.

    No census file keys a shipped dict on an imported constant today (``generation.py``
    stopped at d20f58783), so the census cannot notice the branch resolving nothing
    (GATE-refute1 F1: ``value = None`` survived the whole gate). This probe is its
    consumer: ``tools/sources.py`` imports ``_SOURCE_BLOB_REF_OPTION_KEY`` from ``_common``; the
    lookup must resolve it to the literal ``_common`` binds so a dict keyed on it reads
    as that key, must NOT admit an import whose live value is not a str, and without
    the branch the same key must be a refusal rather than a silent drop.
    """
    path = TOOLS_DIR / "sources.py"
    tree = _parse(path)
    imported = {alias.asname or alias.name for stmt in tree.body if isinstance(stmt, ast.ImportFrom) for alias in stmt.names}
    assert {"_SOURCE_BLOB_REF_OPTION_KEY", "ToolResult"} <= imported, "probe premise: tools/sources.py imports both names"
    constants = _module_str_constants(tree, path)
    assert constants["_SOURCE_BLOB_REF_OPTION_KEY"] == common._SOURCE_BLOB_REF_OPTION_KEY
    assert "ToolResult" not in constants
    fn = _function(ast.parse(_PROBE_IMPORTED_KEY), "f")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    assert ret.value is not None
    assert list(_dict_literal_keys(ret.value, "data.", "probe", constants)) == [f"data.{common._SOURCE_BLOB_REF_OPTION_KEY}", "data.other"]
    with pytest.raises(AssertionError, match="non-literal key"):
        list(_dict_literal_keys(ret.value, "data.", "probe", _module_str_constants(tree)))


def test_walker_finds_stores_through_local_and_result_aliases() -> None:
    """Alias stores re-shape the same dict object (GATE-refute1-2 F-1: ``_p = payload;
    _p["success"] = "true"`` survived the R5 pin). The alias walk follows ``a = payload``
    chains and the locals bound to the ``ToolResult(data=payload)`` call, and reports every
    store, ``del``, mutator call and augmented merge through any of them — including one
    hidden behind a ``cast(...)`` widening (verify-gate VG-F1, mutant P5) — and nothing
    through an unrelated dict, cast or merge.

    ``_q |= {...}`` and ``result.data |= {...}`` are the arm red-team RED2-1
    (mutant A1) measured missing: ``dict.__ior__`` re-shapes the payload in
    place, but the walker only looked at SUBSCRIPT targets, so the exactness
    pins that read it — "this ``.update`` is the only mutation of the rejection
    payload" — held while a fifth key was merged in one line below.

    The last two assertions are the census's OWN reading of this probe, and
    they are the witness for red-team RED5-1. The direct-name walker still sees
    none of the eight statements — that is the fact the alias walk exists for —
    but it no longer REPORTS that blindness as an empty key list: it refuses,
    naming the site. Until it did, ``alias = data; alias["zzz"] = ...`` at the
    shared failure builder left the census at 401 rows with mypy clean and
    survived the whole 10,126-test selection."""
    fn = _function(ast.parse(_PROBE_ALIAS_STORES), "f")
    call = next(node for node in ast.walk(fn) if isinstance(node, ast.Call) and _call_name(node) == "ToolResult")
    payload = next(kw.value for kw in call.keywords if kw.arg == "data")
    aliases = _aliases_of(fn, "payload")
    results = _results_carrying(fn, payload)
    assert aliases == {"payload", "_p", "_q"}
    assert results == {"result", "other"}
    assert _dict_mutations(fn, aliases, results) == [
        (6, "Assign through _q"),
        (9, "Assign through other.data"),
        (10, ".update on result.data"),
        (11, "Delete through _p"),
        (12, "Assign through _p"),
        (13, "Assign through result.data"),
        (17, "AugAssign through _q"),
        (18, "AugAssign through result.data"),
    ]
    # The name-addressed derivation of the same set, which is what the census walker can ask.
    assert _results_carrying_names(fn, aliases) == results
    # The direct-name walker is blind to every one of them — the reason the alias walk exists —
    # so it REFUSES rather than reporting the empty key list a caller would read as "nothing here".
    with pytest.raises(AssertionError, match="is re-shaped by statements the census did not read"):
        list(_subscript_assign_keys(fn, "payload", "probe", {}))


def test_the_walk_accounts_for_every_use_of_the_payload_and_refuses_an_escape() -> None:
    """A payload that LEAVES its own name is re-shaped where no walker looks, so an unclassified use refuses.

    The alias walk above closes every route that stays inside the payload's
    names. Three that do not were measured surviving the whole 10,128-test
    selection with the census at 401 rows and mypy exit 0, and the first was
    read off the real wire — ``data keys on the wire: ['error', 'error_code',
    'zzz_untaught_key']`` from ``_common._failure_result`` (red-team RED5B-1).
    Recognising three more forms would have been the fifth round of that; the
    walk asks the converse question instead, and what a mutant must now defeat
    is the classification of every USE, not a list of mutations.

    The last two assertions are the direction a refuse-everything mutant would
    pass: the conditional alias is ACCOUNTED as a use (it binds a name, which
    ``_same_object_names`` follows) and refused one assertion earlier as a
    mutation, and a function whose every use is classified still yields its
    keys.
    """
    tree = ast.parse(_PROBE_ESCAPING_PAYLOADS)
    escapes = {
        "escapes_into_a_call": "handed to _stamp(...), which is not a named payload consumer",
        "escapes_through_an_unbound_mutator": "handed to dict.update(...), whose callee is not a bare name this file can hold to a promise",
        "escapes_into_a_container": "bound into a dict display, which keeps a handle on it",
        "escapes_through_an_impostor_consumer": (
            "handed to holder.replace(...), whose callee is not a bare name this file can hold to a promise"
        ),
        "escapes_through_a_bound_method": "bound as payload.update rather than called there, so no mutator walker sees the call",
        "escapes_into_a_subscript_handle": "bound to holder['p'], a handle ``_aliases_of`` does not follow",
        "escapes_into_an_attribute_handle": "bound to box.p, a handle ``_aliases_of`` does not follow",
        "escapes_into_an_annotated_attribute_handle": "bound to box.p, a handle ``_aliases_of`` does not follow",
        "escapes_into_a_mixed_target": "bound to keep, box.p, a handle ``_aliases_of`` does not follow",
        "escapes_as_a_handed_out_mutator": "bound as payload.update rather than called there, so no mutator walker sees the call",
        "escapes_into_a_tuple_handle": "read under Tuple, a position this walker does not classify",
    }
    for fn_name, escape in escapes.items():
        fn = _function(tree, fn_name)
        reported = _unaccounted_loads(fn, _aliases_of(fn, "payload"))
        assert len(reported) == 1 and reported[0].endswith(escape), f"{fn_name}: {reported}"
        with pytest.raises(AssertionError, match="is used where the census cannot account for it"):
            list(_subscript_assign_keys(fn, "payload", f"probe:{fn_name}", {}))
    conditional = _function(tree, "escapes_through_a_conditional_alias")
    assert _aliases_of(conditional, "payload") == {"payload", "alias"}
    assert _unaccounted_loads(conditional, _aliases_of(conditional, "payload")) == []
    with pytest.raises(AssertionError, match="is re-shaped by statements the census did not read"):
        list(_subscript_assign_keys(conditional, "payload", "probe:conditional", {}))
    accounted = _function(tree, "stays_accounted")
    assert _unaccounted_loads(accounted, _aliases_of(accounted, "payload")) == []
    assert [key for key, _ in _subscript_assign_keys(accounted, "payload", "probe:accounted", {})] == ["also", "also"]


def test_every_payload_consumer_leaves_the_payload_it_is_handed_unreshaped() -> None:
    """A named consumer's promise is re-read from its own body, never taken from this file's list.

    ``_unaccounted_loads`` lets the payload leave the walk in exactly one
    position — as an argument to one of these — so the census's whole account
    of that payload rests on each consumer keeping its hands off what it is
    given. A hand-list makes that a claim; reading the definition makes it a
    derivation. A consumer whose promise is not readable as a function body
    under ``web/composer`` is an adjudicated entry instead of a silent pass,
    the same treatment ``_ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER`` gives an
    attribution whose helper it cannot find.
    """
    elsewhere = set(_CONSUMER_GUARANTEES_HELD_ELSEWHERE)
    assert elsewhere <= _PAYLOAD_CONSUMERS, f"adjudicated name(s) that are not consumers: {sorted(elsewhere - _PAYLOAD_CONSUMERS)}"
    unresolved = set(_PAYLOAD_CONSUMERS) - elsewhere
    findings: list[str] = []
    for parsed in _composer_sources():
        for node in ast.walk(parsed.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in _PAYLOAD_CONSUMERS:
                continue
            unresolved.discard(node.name)
            where = f"{_display(parsed.path)}:{node.lineno} {node.name}"
            parameters = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            findings.extend(
                f"{where}: re-shapes its own {parameter.arg} — {form} at line {lineno}"
                for parameter in parameters
                for lineno, form in _dict_mutations(node, _aliases_of(node, parameter.arg), frozenset())
            )
    assert not findings, "payload consumer(s) that re-shape what they are handed:\n" + "\n".join(findings)
    assert not unresolved, (
        f"payload consumer(s) with no definition under web/composer: {sorted(unresolved)} — name each in "
        "_CONSUMER_GUARANTEES_HELD_ELSEWHERE with where its no-re-shape guarantee IS held"
    )


def _probe_data_keys(source: str, fn_name: str) -> list[str]:
    """Keys ``_expr_keys`` reads from the ``data=`` argument of ``fn_name``'s result call.

    ``path`` is ``_common.py`` because the resolver looks an annotation up in the module the
    walked file belongs to; the probe supplies the AST, ``_common`` supplies the namespace.
    """
    tree = ast.parse(source)
    fn = _function(tree, fn_name)
    call = next(node for node in ast.walk(fn) if isinstance(node, ast.Call) and _call_name(node) == "ToolResult")
    expr = _data_expr(call)
    assert expr is not None, f"probe premise: {fn_name} passes data="
    return list(_expr_keys(expr, fn=fn, tree=tree, path=COMMON, prefix="data.", site=f"probe:{fn_name}"))


def test_an_annotated_data_local_resolves_only_through_an_owned_payload_type() -> None:
    """``_owned_payload_type`` admits a TypedDict or a pydantic model CLASS and nothing else.

    No census file annotates a ``data=`` local today, so the census cannot notice this branch
    resolving nothing (R4-refute2-2 G1: ``return None`` survived the whole gate file). This
    probe is its consumer, and it exercises both arms in both directions, since each annotation
    below is a live module-level binding of ``_common.py`` — the namespace the resolver reads:

    * ``_FullPipelineStatePayload`` (TypedDict) and ``PluginSchemaInfo`` (pydantic model) are
      admitted, so the payload's OWN fields ship and the RHS literal is never read;
    * ``ToolResult`` is a class that is neither, and ``_SOURCE_BLOB_REF_OPTION_KEY`` is a ``str`` and so
      not a class at all — both fall through to the RHS, one per conjunct of the nominal
      test. That is ADR-032 in this walker: a payload type by what it IS, never by carrying
      something that looks like ``model_fields``.

    The RHS is a literal whose key (``rhs_only``) appears in no annotation, so a mutant that
    collapses the admit arms is a key-set mismatch here rather than a silent agreement.
    """
    assert _probe_data_keys(_PROBE_ANNOTATED_LOCALS, "typed_dict_annotated") == _typed_keys(common._FullPipelineStatePayload, "data.")
    assert _probe_data_keys(_PROBE_ANNOTATED_LOCALS, "pydantic_annotated") == [f"data.{name}" for name in PluginSchemaInfo.model_fields]
    assert _probe_data_keys(_PROBE_ANNOTATED_LOCALS, "plain_class_annotated") == ["data.rhs_only"]
    assert _probe_data_keys(_PROBE_ANNOTATED_LOCALS, "non_type_annotated") == ["data.rhs_only"]


def test_local_payload_attribution_is_keyed_on_the_enclosing_function(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_LOCAL_DATA_PAYLOADS`` is read per (file, FUNCTION, local), so one file's two ``data``
    locals stay distinct.

    Unlike ``test_walker_resolves_import_bound_str_constants``, whose branch has a live input
    (``tools/sources.py`` really does import ``_SOURCE_BLOB_REF_OPTION_KEY``), this map is ``{}`` in the
    live tree: the resolver follows every ``data=`` local unaided today, so the enclosing
    function's name is genuinely inert and the probe supplies its ONLY consumer. That is why
    the entry is injected for the duration of this test rather than parked in the map — an
    attribution the walker does not need is a curated input a reviewer cannot check.

    Without the function in the key, an attribution written for one producer would silently
    claim every same-named local in its file (R4-refute2-2 G4: replacing ``fn.name`` with a
    constant survived the whole gate file). Both directions are asserted because either alone
    passes under a mutant that drops the map lookup entirely.
    """
    assert _probe_data_keys(_PROBE_SHARED_LOCAL_NAME, "build_alpha") == ["data.alpha"]
    monkeypatch.setitem(_LOCAL_DATA_PAYLOADS, (COMMON.name, "build_alpha", "payload"), _ProbeEntry)
    assert _probe_data_keys(_PROBE_SHARED_LOCAL_NAME, "build_alpha") == ["data.code", "data.detail"]
    assert _probe_data_keys(_PROBE_SHARED_LOCAL_NAME, "build_beta") == ["data.beta"]


# --- shipped side: shared surfaces -----------------------------------------------------------------


def _envelope_sites() -> Iterator[ShippedKey]:
    path = COMMON
    tree = _parse(path)
    constants = _module_str_constants(tree, path)
    fn = _function(tree, "to_dict", in_class="ToolResult")
    site = f"{_display(COMMON)}:{fn.lineno}"
    for key in _dict_literal_keys(_initial_dict_assign(fn, "result", site), "", site, constants):
        surface = "validation" if key.startswith("validation.") else "envelope"
        yield ShippedKey(surface, SHARED, key, site)
    for key, lineno in _subscript_assign_keys(fn, "result", site, constants, path=path):
        yield ShippedKey("envelope", SHARED, key, f"{_display(COMMON)}:{lineno}")


def _entry_keys(prefix: str) -> list[str]:
    """The entry-level vocabulary of a ValidationEntryDict, one level deep.

    The sub-keys of the three detail payloads (``contract.*``, ``row_union_schema.*``,
    ``coalesce_union_type.*``) are pinned per ``error_code`` by the sibling gate
    ``test_planner_teaching_gate.py`` against the catalogue text that accompanies
    that code, which is where a model reads them; this gate owns the envelope
    vocabulary around them.
    """
    return [key for key in _typed_keys(state.ValidationEntryDict, prefix) if "." not in key.removeprefix(prefix)]


def _validation_typed_sites() -> Iterator[ShippedKey]:
    entry_site = f"{_display(COMPOSER / 'state.py')}:ValidationEntryDict"
    for list_key in ("errors", "warnings", "suggestions"):
        for key in _entry_keys(f"validation.{list_key}[]."):
            yield ShippedKey("validation", SHARED, key, entry_site)
    for key in _typed_keys(common._SemanticEdgeContractPayload, "validation.semantic_contracts[]."):
        yield ShippedKey("validation", SHARED, key, f"{_display(COMMON)}:_SemanticEdgeContractPayload")
    for key in _typed_keys(common._GraphRepairSuggestion, "validation.graph_repair_suggestions[]."):
        yield ShippedKey("validation", SHARED, key, f"{_display(COMMON)}:_GraphRepairSuggestion")


# The derivations an ``_Elsewhere`` deferral may name, resolved to the function itself so the
# check runs the real thing. Bound here rather than looked up by name at call time: a deferral
# that names a derivation this file no longer has is a refusal, not a miss.
_CENSUS_DERIVATIONS: dict[str, Callable[[], Iterator[ShippedKey]]] = {
    "_validation_typed_sites": _validation_typed_sites,
}


def _delta_sites() -> Iterator[ShippedKey]:
    tree = _parse(COMMON)
    fn = _function(tree, "_compute_validation_delta")
    site = f"{_display(COMMON)}:{fn.lineno}"
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
    assert len(returns) == 1, f"{site}: expected exactly one return"
    for key in _dict_literal_keys(returns[0].value, "validation_delta.", site, _module_str_constants(tree, COMMON)):
        yield ShippedKey("delta", SHARED, key, site)
        for entry_key in _entry_keys(key + "[]."):
            yield ShippedKey("delta", SHARED, entry_key, site)


def _guidance_sites() -> Iterator[ShippedKey]:
    site = f"{_display(COMPOSER / 'tool_result_envelope.py')}:ValidationGuidance"
    code_entries = "validation_guidance.codes[]."
    for key in _typed_keys(env.ValidationGuidance, "validation_guidance."):
        if key.startswith(code_entries):
            key = "validation_guidance.codes.<code>." + key.removeprefix(code_entries)
        yield ShippedKey("guidance", SHARED, key, site)


def test_guidance_sites_use_only_the_semantic_dynamic_code_paths() -> None:
    assert [row.key for row in _guidance_sites()] == [
        "validation_guidance.codes",
        "validation_guidance.codes.<code>.explanation",
        "validation_guidance.codes.<code>.suggested_fix",
        "validation_guidance.explain_tool",
    ]


def test_transform_prohibition_teaching_enumerates_the_array_entry() -> None:
    assert [
        row.key
        for row in _tool_data_sites(files=[TOOLS_DIR / "transforms.py"])
        if row.tool == "list_transforms" and row.key.startswith("data.prohibited")
    ] == [
        "data.prohibited",
        "data.prohibited[].name",
        "data.prohibited[].reason",
        "data.prohibited[].explanation",
    ]


def _echo_sites() -> Iterator[ShippedKey]:
    tree = _parse(COMMON)
    fn = _function(tree, "_applied_component_echo")
    for key, lineno in _subscript_assign_keys(
        fn, "echo", f"{_display(COMMON)}:{fn.lineno}", _module_str_constants(tree, COMMON), path=COMMON
    ):
        yield ShippedKey("echo", SHARED, f"applied_component.{key}", f"{_display(COMMON)}:{lineno}")


def _preflight_sites() -> Iterator[ShippedKey]:
    site = f"{_display(WEB_SRC / 'execution' / 'schemas.py')}:ValidationResult"
    for key in _payload_keys(ValidationResult, "runtime_preflight."):
        yield ShippedKey("preflight", SHARED, key, site)


def _plugin_schema_sites() -> Iterator[ShippedKey]:
    site = f"{_display(WEB_SRC / 'catalog' / 'schemas.py')}:PluginSchemaInfo"
    for key in _payload_keys(PluginSchemaInfo, "plugin_schemas.<kind/plugin>."):
        yield ShippedKey("plugin-schema", SHARED, key, site)


# (file, function, local payload dict, inline constructor) for the shared failure helpers.
# A ``None`` local means the payload is passed inline at ``data=`` — as a dict literal, or as a call to
# an owned TypedDict, which is the form that leaves no local for a later store to travel through.
_FAILURE_DATA_HELPERS: tuple[tuple[Path, str, str | None, str | None], ...] = (
    (COMMON, "_build_credential_wiring_contract_failure", None, "replace"),
    (TOOL_BATCH, "run_tool_batch", None, "ToolResult"),  # inline data=_ProposalPayload(...)
    (TOOL_BATCH, "run_tool_batch", "feedback_data", None),
)


def _typed_call_keys(call: ast.Call, path: Path, prefix: str, site: str) -> Iterator[str]:
    """Keys a ``<OwnedTypedDict>(key=value, ...)`` constructor ships: its keyword names, in call order.

    A TypedDict constructor is ``dict`` at runtime, so the wire order is the
    order of the CALL's keywords, never the class's declaration order — the two
    are held equal by the pin, not assumed here. The class is resolved nominally
    (ADR-032) through the module the walked file belongs to. Refuses a
    positional argument and a ``**`` splat: either hides keys from the walker.
    """
    name = _call_name(call)
    owned = _owned_payload_type(vars(_module_of(path)).get(name))
    assert owned is not None and typing.is_typeddict(owned), f"{site}: data={name}(...) is not a call to an owned TypedDict"
    assert not call.args, f"{site}: {name}(...) takes keyword arguments only"
    for kw in call.keywords:
        assert kw.arg is not None, f"{site}: ** splat hides the shape of {name}(...)"
        yield f"{prefix}{kw.arg}"


class _OwnerAssignments(NamedTuple):
    """What the statements BINDING a payload local ship: their (key, lineno) pairs, and how many bindings were read.

    A bare ``dict(<seed>)`` re-wrap ships no key of its own, so ``bindings`` —
    never the key list — is what says the walker found the payload rather than
    walking a name that has moved.
    """

    keys: list[tuple[str, int]]
    bindings: int


def _owner_assignment_keys(fn: ast.AST, owner: str, site: str, constants: dict[str, str], *, prefix: str) -> _OwnerAssignments:
    """Keys the assignments binding ``owner`` inside ``fn`` ship, in source order.

    Two readable shapes: a dict literal, and a bare ``dict(<seed>)`` re-wrap
    whose seed is a result's own data (counted at ITS producer, so the re-wrap
    adds nothing). Every other RHS refuses by name — ``dict(<seed>, key=value)``
    and ``dict(**kwargs)`` each add a key at the re-wrap that the walker never
    reported (red-team RED-R3-3, mutant G3). A later MERGE into ``owner``
    (``owner["k"] = ...``, ``.update(...)``, ``|=``) is read by
    ``_subscript_assign_keys``, which the same caller runs.

    One function, called by ``_failure_data_sites`` AND by the probe that
    witnesses it. The probe used to inline a copy of this branch, so deleting
    either ``dict(...)`` refusal from the walker left the whole gate file green
    — the pin passed on its own copy (measured, mutants P1/P2 of seat-fix-r4).
    """
    keys: list[tuple[str, int]] = []
    bindings = 0
    for node in ast.walk(fn):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == owner for t in targets):
            continue
        where = f"{site}:{node.lineno}"
        if isinstance(node.value, ast.Dict):
            bindings += 1
            keys.extend((key, node.lineno) for key in _dict_literal_keys(node.value, prefix, where, constants))
        elif isinstance(node.value, ast.Call) and _call_name(node.value) == "dict":
            assert not node.value.keywords, f"{where}: dict(..., **kwargs) adds keys the census cannot see"
            assert len(node.value.args) == 1, f"{where}: dict(...) re-wraps exactly one seed"
            bindings += 1
        else:
            raise AssertionError(f"{where}: {owner} = {type(node.value).__name__} is not a shape the walker reads")
    return _OwnerAssignments(sorted(keys, key=lambda item: item[1]), bindings)


def _failure_data_sites() -> Iterator[ShippedKey]:
    for path, fn_name, owner, constructor in _FAILURE_DATA_HELPERS:
        tree = _parse(path)
        constants = _module_str_constants(tree, path)
        fn = _function(tree, fn_name)
        site = f"{_display(path)}:{fn.lineno}"
        found = False
        if owner is not None:
            assert constructor is None, f"{site}: a named payload cannot also claim an inline constructor"
            owned = _owner_assignment_keys(fn, owner, site, constants, prefix="data.")
            found = bool(owned.bindings)
            for key, lineno in owned.keys:
                yield ShippedKey("failure-data", SHARED, key, f"{_display(path)}:{lineno}")
            for key, lineno in _subscript_assign_keys(fn, owner, site, constants, path=path):
                found = True
                yield ShippedKey("failure-data", SHARED, f"data.{key}", f"{_display(path)}:{lineno}")
        else:
            assert constructor in {"ToolResult", "replace"}, f"{site}: inline constructor ownership is missing"
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and _call_name(node) == constructor:
                    for kw in node.keywords:
                        if kw.arg != "data":
                            continue
                        found = True
                        if isinstance(kw.value, ast.Dict):
                            for key in _dict_literal_keys(kw.value, "data.", f"{site}:{node.lineno}", constants):
                                yield ShippedKey("failure-data", SHARED, key, f"{_display(path)}:{node.lineno}")
                        elif isinstance(kw.value, ast.Call):
                            for key in _typed_call_keys(kw.value, path, "data.", f"{site}:{kw.value.lineno}"):
                                yield ShippedKey("failure-data", SHARED, key, f"{_display(path)}:{kw.value.lineno}")
                        else:
                            raise AssertionError(
                                f"{site}:{node.lineno}: inline data={type(kw.value).__name__} is not a shape the walker reads"
                            )
        assert found, f"{site}: no readable data payload for {fn_name} — walker out of date"
    yield ShippedKey(
        "failure-data", SHARED, f"data.{common.COMPONENTS_WITHHELD_KEY}", f"{_display(COMMON)}:_merged_component_rejection_result"
    )


# --- shipped side: per-tool data --------------------------------------------------------------------


def _registered_tool_names() -> frozenset[str]:
    return frozenset(d["name"] for d in get_tool_definitions()) | frozenset(redaction.MANIFEST)


def _tool_name_for(fn_name: str | None, site: str) -> str:
    assert fn_name is not None, f"{site}: result constructed outside any function"
    if fn_name == "page" and site.startswith("src/elspeth/web/composer/tools/blobs.py:"):
        return "get_blob_content"
    if fn_name in _FUNCTION_TOOL_OVERRIDES:
        return _FUNCTION_TOOL_OVERRIDES[fn_name]
    name = fn_name
    for prefix in ("_handle_", "_execute_"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    assert name in _registered_tool_names(), f"{site}: cannot attribute function {fn_name!r} to a tool — add it to _FUNCTION_TOOL_OVERRIDES"
    return name


def test_blob_page_producer_attribution_refuses_unowned_sites() -> None:
    assert _tool_name_for("page", "src/elspeth/web/composer/tools/blobs.py:2084") == "get_blob_content"
    with pytest.raises(AssertionError, match="cannot attribute function"):
        _tool_name_for("page", "src/elspeth/web/composer/tools/sources.py:2084")
    with pytest.raises(AssertionError, match="cannot attribute function"):
        _tool_name_for("unowned_page", "src/elspeth/web/composer/tools/blobs.py:2084")


def _data_expr(node: ast.Call) -> ast.AST | None:
    for kw in node.keywords:
        if kw.arg == "data":
            return kw.value
    if _call_name(node) == "_discovery_result" and len(node.args) >= 2:
        return node.args[1]
    return None


def _module_of(path: Path) -> ModuleType:
    return importlib.import_module(".".join(path.relative_to(REPO_ROOT / "src").with_suffix("").parts))


def _function_node(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _assignments_to(fn: ast.AST, name: str) -> Iterator[tuple[ast.AST, int | None, ast.AST | None]]:
    """Every ``name = <rhs>`` / ``name: T = <rhs>`` / ``(.., name, ..) = <rhs>`` inside ``fn``:
    (rhs, tuple index or None, annotation or None)."""
    for node in ast.walk(fn):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name and node.value is not None:
            yield node.value, None, node.annotation
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    yield node.value, None, None
                elif isinstance(target, ast.Tuple):
                    for index, elt in enumerate(target.elts):
                        if isinstance(elt, ast.Name) and elt.id == name:
                            yield node.value, index, None


def _expr_keys(
    expr: ast.AST,
    *,
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    tree: ast.Module,
    path: Path,
    prefix: str,
    site: str,
    depth: int = 0,
    visiting: frozenset[tuple[str, str]] = frozenset(),
) -> Iterator[str]:
    """Dotted keys the expression ships, following the code rather than a hand-list.

    Dict literals, attributed helper calls, passthrough wrappers, locals (all
    of their assignments, subscript stores, and ``.update`` calls), ``x if c
    else y``, ``x or {}``, list comprehensions of dicts, and a helper's return
    tuple are readable. Anything else is a REFUSAL naming the site.
    """
    assert depth < 12, f"{site}: resolution too deep ({prefix})"
    constants = _module_str_constants(tree, path)
    if isinstance(expr, ast.Constant) and expr.value is None:
        return
    if isinstance(expr, ast.Dict):

        def resolve_local(name: ast.Name) -> Iterator[str]:
            return _expr_keys(name, fn=fn, tree=tree, path=path, prefix="", site=site, depth=depth + 1, visiting=visiting)

        yield from _dict_literal_keys(expr, prefix, site, constants, resolve_local)
        return
    if isinstance(expr, ast.IfExp):
        yield from _expr_keys(expr.body, fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
        yield from _expr_keys(expr.orelse, fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
        return
    if isinstance(expr, ast.BoolOp):
        for value in expr.values:
            yield from _expr_keys(value, fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
        return
    if isinstance(expr, ast.ListComp) and isinstance(expr.elt, (ast.Dict, ast.Call, ast.Name)):
        yield from _expr_keys(expr.elt, fn=fn, tree=tree, path=path, prefix=prefix + "[].", site=site, depth=depth + 1, visiting=visiting)
        return
    if isinstance(expr, (ast.List, ast.Tuple)) and expr.elts and isinstance(expr.elts[0], ast.Dict):
        yield from _expr_keys(
            expr.elts[0], fn=fn, tree=tree, path=path, prefix=prefix + "[].", site=site, depth=depth + 1, visiting=visiting
        )
        return
    if isinstance(expr, ast.Call):
        helper = _call_name(expr)
        if helper in _PASSTHROUGH_HELPERS and expr.args:
            yield from _expr_keys(expr.args[0], fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
            return
        if helper == "dict" and expr.args:
            yield from _expr_keys(expr.args[0], fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
            return
        yield from _attributed_call_keys(expr, prefix=prefix, site=site, depth=depth, where="data")
        return
    if isinstance(expr, ast.Name):
        fn_name = fn.name
        ident = (path.name, fn_name, expr.id)
        if ident in _LOCAL_DATA_PAYLOADS:
            yield from _payload_keys(_LOCAL_DATA_PAYLOADS[ident], prefix)
            return
        if (fn_name, expr.id) in visiting:
            # ``data = wrapper(data)``: the local is already being resolved one level up.
            return
        visiting = visiting | {(fn_name, expr.id)}
        seen = False
        for rhs, index, annotation in _assignments_to(fn, expr.id):
            seen = True
            if isinstance(annotation, ast.Name):
                typed = _owned_payload_type(vars(_module_of(path)).get(annotation.id))
                if typed is not None:
                    yield from _payload_keys(typed, prefix)
                    continue
            if index is not None:
                assert isinstance(rhs, ast.Call), f"{site}: tuple-unpacked local {expr.id!r} from a non-call"
                helper = _call_name(rhs)
                attribution = _DATA_HELPER_PAYLOADS.get(helper)
                assert isinstance(attribution, _Literal), f"{site}: tuple-returning helper {helper!r} needs a _Literal attribution"
                yield from _helper_return_keys(attribution, prefix=prefix, site=site, depth=depth + 1, index=index, visiting=visiting)
                continue
            yield from _expr_keys(rhs, fn=fn, tree=tree, path=path, prefix=prefix, site=site, depth=depth + 1, visiting=visiting)
        for key, _ in _subscript_assign_keys(fn, expr.id, site, constants, path=path):
            seen = True
            yield f"{prefix}{key}"
        assert seen, f"{site}: local {expr.id!r} is never assigned in its function — attribute it in _LOCAL_DATA_PAYLOADS"
        return
    raise AssertionError(f"{site}: data expression {type(expr).__name__} is not readable ({ast.dump(expr)[:80]})")


def _helper_return_keys(
    lit: _Literal,
    *,
    prefix: str,
    site: str,
    depth: int,
    index: int | None = None,
    visiting: frozenset[tuple[str, str]] = frozenset(),
) -> Iterator[str]:
    del visiting  # a helper's locals are its own namespace; the guard restarts inside it
    tree = _parse(lit.path)
    fn = _function_node(tree, lit.function)
    assert fn is not None, f"{site}: helper {lit.function!r} not found in {_display(lit.path)}"
    returns = [n.value for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
    assert returns, f"{site}: helper {lit.function!r} has no return value"
    for value in returns:
        target = value
        if index is not None:
            assert isinstance(value, ast.Tuple), f"{site}: {lit.function!r} return is not a tuple"
            target = value.elts[index]
        yield from _expr_keys(target, fn=fn, tree=tree, path=lit.path, prefix=prefix, site=f"{site} via {lit.function}", depth=depth)


class _DataSite(NamedTuple):
    """One ``<result constructor>(..., data=<expr>)`` call in web/composer."""

    file: str  # file name, as the classification registries key it
    module: str  # path relative to web/composer, posix — what the file name alone cannot disambiguate
    function: str  # enclosing function name
    lineno: int


def _names_two_modules_answer_to(pairs: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """Every ``name`` in ``(name, module)`` pairs that more than one module answers to.

    Both of this file's attribution keys are bare names — a file's base name for
    the classification registries, a function's name for ``_attribute_tool`` —
    while ``_all_data_sites`` walks ``web/composer`` recursively. A bare name
    therefore identifies its subject only while the mapping is injective, and
    nothing in the package makes it so. Each caller asserts its own injectivity
    with this, by name, rather than assuming it.
    """
    modules_by_name: dict[str, set[str]] = {}
    for name, module in pairs:
        modules_by_name.setdefault(name, set()).add(module)
    return {name: sorted(modules) for name, modules in modules_by_name.items() if len(modules) > 1}


def _all_data_sites() -> list[_DataSite]:
    """Every non-``None`` ``data=`` result-constructor call under ``src/elspeth/web/composer``.

    Derived from the package, not from a file list: the census can only claim to
    see every payload if the SITE SET it walks is the tree's, so that a producer
    added in a file nobody thought of refuses instead of shipping unseen
    (systems seat SYS-R3-2, which found three such sites).
    """
    sites: list[_DataSite] = []
    for parsed in _composer_sources():
        path, tree = parsed.path, parsed.tree
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) not in _RESULT_CONSTRUCTORS:
                continue
            data = _data_expr(node)
            if data is None or (isinstance(data, ast.Constant) and data.value is None):
                continue
            fn_name = _enclosing_function(tree, node.lineno)
            assert fn_name is not None, f"{_display(path)}:{node.lineno}: result constructed outside any function"
            sites.append(_DataSite(path.name, path.relative_to(COMPOSER).as_posix(), fn_name, node.lineno))
    return sites


def _tool_data_sites(files: Iterable[Path] | None = None) -> Iterator[ShippedKey]:
    paths = [TOOLS_DIR / name for name in _TOOL_DATA_FILES] if files is None else list(files)
    for path in paths:
        tree = _parse(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) not in _RESULT_CONSTRUCTORS:
                continue
            data = _data_expr(node)
            if data is None or (isinstance(data, ast.Constant) and data.value is None):
                continue
            site = f"{_display(path)}:{node.lineno}"
            fn_name = _enclosing_function(tree, node.lineno)
            fn = _function_node(tree, fn_name) if fn_name is not None else None
            assert fn is not None, f"{site}: result constructed outside any function"
            tool = _tool_name_for(fn_name, site)
            seen: dict[str, None] = {}
            for key in _expr_keys(data, fn=fn, tree=tree, path=path, prefix="data.", site=site):
                seen.setdefault(key, None)
            for key in seen:
                yield ShippedKey("tool-data", tool, key, site)


def _tools_calling(helper: str) -> frozenset[str]:
    """Tools whose handler file calls ``helper`` (e.g. ``_attach_post_call_hints``), by enclosing function."""
    tools: set[str] = set()
    for name in _TOOL_DATA_FILES:
        path = TOOLS_DIR / name
        tree = _parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == helper:
                fn_name = _enclosing_function(tree, node.lineno)
                if fn_name is not None:
                    tools.add(_tool_name_for(fn_name, f"{_display(path)}:{node.lineno}"))
    return frozenset(tools)


def _tools_setting(field: str) -> frozenset[str]:
    """Tools whose handler constructs a ToolResult with ``field=`` set explicitly."""
    tools: set[str] = set()
    for path in [*(TOOLS_DIR / name for name in _TOOL_DATA_FILES), SESSION_TOOL]:
        tree = _parse(path)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _call_name(node) in {"ToolResult", "replace"}
                and any(kw.arg == field for kw in node.keywords)
            ):
                fn_name = _enclosing_function(tree, node.lineno)
                if path == SESSION_TOOL and fn_name != "_dispatch_session_aware_tool":
                    continue  # Other session-tool helpers do not construct this tool's result.
                if fn_name is not None:
                    tools.add(_tool_name_for(fn_name, f"{_display(path)}:{node.lineno}"))
    return frozenset(tools)


def can_ship(tool: str) -> frozenset[str]:
    """Top-level keys ``tool``'s results can carry, derived from the dispatcher's own registries."""
    keys = set(env.TOOL_RESULT_REQUIRED_KEYS) | {"data"}
    if tool in _dispatch._ALL_MUTATION_TOOL_NAMES:
        keys |= {"validation_delta", "validation_guidance", "applied_component"}
    if tool in _tools_calling("_attach_post_call_hints"):
        keys |= {"post_call_hints"}
    if _registry.should_augment_with_plugin_schemas(tool):
        keys |= {"plugin_schemas"}
    if tool in _tools_setting("runtime_preflight"):
        keys |= {"runtime_preflight"}
    return frozenset(keys)


def shipped_keys() -> list[ShippedKey]:
    return [
        *_envelope_sites(),
        *_validation_typed_sites(),
        *_delta_sites(),
        *_guidance_sites(),
        *_echo_sites(),
        *_preflight_sites(),
        *_plugin_schema_sites(),
        *_failure_data_sites(),
        *_tool_data_sites(),
        *_tool_data_sites(files=[SESSION_TOOL]),
    ]


# --- admitted side ---------------------------------------------------------------------------------


def admitted_keys() -> dict[str, frozenset[str]]:
    """tool -> top-level keys the persisted audit row keeps (neither sentinelled nor raised on)."""
    out: dict[str, frozenset[str]] = {}
    for name, entry in redaction.MANIFEST.items():
        if entry.response_model is not None:
            out[name] = frozenset(entry.response_model.model_fields)
        else:
            assert entry.policy is not None
            out[name] = frozenset(entry.policy.known_response_keys) | redaction._TOOL_RESULT_ENVELOPE_KEYS
    return out


# --- taught side -----------------------------------------------------------------------------------


def _all_descriptions() -> dict[str, str]:
    return {d["name"]: d["description"] for d in get_tool_definitions()}


def _authoring_vocabulary() -> frozenset[str]:
    """Property names anywhere in the set_pipeline argument schema: keys the model itself authors."""
    names: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                names.update(props)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(canonical_set_pipeline_schema())
    return frozenset(names)


def _teaching_blocks() -> list[TeachingBlock]:
    descriptions = _all_descriptions()
    tools = frozenset(descriptions)
    blocks = teaching_blocks(build_system_prompt(None), tools, site="system-prompt")
    for tool, description in descriptions.items():
        blocks.extend(teaching_blocks(description, tools, site=f"description:{tool}", description_owner=tool))
    validate_teaching_scopes(blocks, frozenset((row.surface, row.tool, row.key) for row in shipped_keys()))
    return blocks


def is_taught(shipped: ShippedKey, blocks: list[TeachingBlock] | None = None) -> bool:
    if blocks is None:
        blocks = _teaching_blocks()
    if is_quoted_leaf(shipped.key, owned_teaching_text(blocks, shipped.surface, shipped.tool, shipped.key)):
        return True
    # The echo and the state read restate the authoring payload the model itself wrote via
    # set_pipeline, so its property names are taught by the argument schema. No other surface
    # gets this: ``id`` on a blob list is not the node ``id`` the model authored.
    restates_authoring = shipped.surface == "echo" or (shipped.surface == "tool-data" and shipped.tool == "get_pipeline_state")
    if restates_authoring and "[]" in shipped.key:
        return leaf_of(shipped.key) in _authoring_vocabulary()
    return False


def untaught_keys() -> dict[tuple[str, str, str], list[str]]:
    out: dict[tuple[str, str, str], list[str]] = {}
    blocks = _teaching_blocks()
    for shipped in shipped_keys():
        if is_taught(shipped, blocks):
            continue
        out.setdefault((shipped.surface, shipped.tool, shipped.key), []).append(shipped.site)
    return out


def load_fence(path: Path = FENCE_PATH) -> list[FenceEntry]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [FenceEntry(e["surface"], e["tool"], e["key"], e["reason"]) for e in raw["fenced"]]


def matrix_rows() -> list[dict[str, object]]:
    """One row per shipped key: the census artefact for the ticket."""
    admitted = admitted_keys()
    blocks = _teaching_blocks()
    rows: list[dict[str, object]] = []
    for shipped in shipped_keys():
        top = shipped.key.split(".")[0]
        admitted_on: object
        if shipped.tool == SHARED:
            admitted_on = sorted(tool for tool, keys in admitted.items() if top in keys)
        else:
            admitted_on = top in admitted.get(shipped.tool, frozenset())
        rows.append(
            {
                "surface": shipped.surface,
                "tool": shipped.tool,
                "key": shipped.key,
                "site": shipped.site,
                "taught": is_taught(shipped, blocks),
                "admitted_on": admitted_on,
            }
        )
    return rows


# --- the gate --------------------------------------------------------------------------------------


def test_every_shipped_envelope_key_is_taught_or_fenced() -> None:
    fenced = {(e.surface, e.tool, e.key) for e in load_fence()}
    unexplained = {k: v for k, v in untaught_keys().items() if k not in fenced}
    lines = [f"{s} {t} {k}  <- {', '.join(sites)}" for (s, t, k), sites in sorted(unexplained.items())]
    assert not unexplained, (
        f"{len(unexplained)} tool-result key(s) reach the planner with no prose that names them. "
        "Teach each in skills/pipeline_composer.md ('Reading a tool result') or the tool's declaration "
        "description, or fence it with a checkable reason in tool_result_envelope_fence.json:\n" + "\n".join(lines)
    )


def _assert_full_source_entry_keys() -> None:
    payload = _DATA_HELPER_PAYLOADS["_serialize_full_pipeline_state"]
    assert payload is common._FullPipelineStatePayload
    entry_prefix = "data.sources[]."
    paths = _payload_keys(payload, "data.")
    assert "data.sources" in paths
    descendants = {path for path in paths if path.startswith((entry_prefix, "data.sources."))}
    # Read the actual source producer independently so the scoped-source branch
    # cannot hide a missing full-state row at the same result-construction site.
    produced = set(_helper_return_keys(_Literal(COMMON, "_serialize_source"), prefix=entry_prefix, site="full-state source", depth=0))
    assert produced and descendants == produced, (
        f"full-state mapped source keys: missing {sorted(produced - descendants)}, extra {sorted(descendants - produced)}"
    )


def test_full_state_attribution_covers_every_mapped_source_child() -> None:
    _assert_full_source_entry_keys()


def test_full_state_attribution_rejects_an_untracked_mapped_source_child(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(common._DiagnosticSourceStatePayload.__annotations__, "plugin")
    with pytest.raises(AssertionError, match=r"missing \['data\.sources\[\]\.plugin'\]"):
        _assert_full_source_entry_keys()


def test_full_state_census_rejects_an_unhandled_mapped_source_child(monkeypatch: pytest.MonkeyPatch) -> None:
    # The other source attributions read their literals, so this canary only
    # enters the live census via the full-state TypedDict's map value.
    monkeypatch.setitem(common._DiagnosticSourceStatePayload.__annotations__, "unhandled_nested_probe", object)
    with pytest.raises(AssertionError, match=r"tool-data get_pipeline_state data\.sources\[\]\.unhandled_nested_probe"):
        test_every_shipped_envelope_key_is_taught_or_fenced()


def _diagnostic_conditional_payload(tree: ast.Module) -> tuple[ast.Call, ast.IfExp]:
    """Locate the real regex diagnostic's branch, not a synthetic conditional."""
    fn = _function(tree, "_execute_explain_validation_error")
    found: list[tuple[ast.Call, ast.IfExp]] = []
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call) or _call_name(call) != "ToolResult":
            continue
        payload = _data_expr(call)
        if isinstance(payload, ast.IfExp):
            found.append((call, payload))
    assert len(found) == 1, "probe premise: one conditional payload in the real diagnostic result"
    return found[0]


def test_real_diagnostic_conditional_payload_is_censused_at_its_constructor() -> None:
    path = TOOLS_DIR / "generation.py"
    call, payload = _diagnostic_conditional_payload(_parse(path))
    assert isinstance(payload.body, ast.Call) and _call_name(payload.body) == "_explanation_with_code_payload"
    assert isinstance(payload.orelse, ast.Call) and _call_name(payload.orelse) == "_explanation_without_code_payload"
    rows = [row for row in _tool_data_sites([path]) if row.site == f"{_display(path)}:{call.lineno}"]
    assert [(row.tool, row.key) for row in rows] == [
        ("explain_validation_error", "data.error_text"),
        ("explain_validation_error", "data.error_code"),
        ("explain_validation_error", "data.explanation"),
        ("explain_validation_error", "data.suggested_fix"),
    ]


@pytest.mark.parametrize("arm", ["body", "orelse"])
@pytest.mark.parametrize("key", ["unexplained_diagnostic_payload_probe", "success"])
def test_real_diagnostic_conditional_payload_rejects_planted_keys(monkeypatch: pytest.MonkeyPatch, arm: str, key: str) -> None:
    """Skipping either actual branch must not hide an untaught key or nested envelope homonym."""
    test_real_diagnostic_conditional_payload_is_censused_at_its_constructor()
    gate = test_no_nested_key_is_a_homonym_of_an_envelope_key if key == "success" else test_every_shipped_envelope_key_is_taught_or_fenced
    gate()
    path = TOOLS_DIR / "generation.py"
    original = _parse

    def with_extra_key(parsed_path: Path) -> ast.Module:
        tree = original(parsed_path)
        if parsed_path == path:
            _call, conditional = _diagnostic_conditional_payload(tree)
            branch = conditional.body if arm == "body" else conditional.orelse
            assert isinstance(branch, ast.Call), "probe premise: both arms call actual payload producers"
            helper = _function(tree, _call_name(branch))
            returns = [node for node in ast.walk(helper) if isinstance(node, ast.Return)]
            assert len(returns) == 1 and isinstance(returns[0].value, ast.Dict)
            payload = returns[0].value
            payload.keys.append(ast.Constant(value=key))
            payload.values.append(ast.Constant(value=True))
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", with_extra_key)
    call, _conditional = _diagnostic_conditional_payload(original(path))
    assert any(row.key == f"data.{key}" and row.site == f"{_display(path)}:{call.lineno}" for row in _tool_data_sites([path]))
    with pytest.raises(AssertionError, match=rf"data\.{key}"):
        gate()


def test_no_nested_key_is_a_homonym_of_an_envelope_key() -> None:
    """No key nested under an envelope field may have one of the ENVELOPE's own key names as its leaf.

    Before the ownership reader, ``is_taught`` matched a quoted leaf ANYWHERE
    in the taught corpus, which quotes every envelope key, so a payload key named
    after one is "taught" by the sentence describing a different field. Not
    hypothetical: ``data["success"] = "false"`` added to
    ``_common._failure_result`` — the shared recoverable-rejection builder, 261
    producers behind it — was ENUMERATED by the census (342 rows, the new row
    named at its site) and then admitted, with the whole gate file green
    (red-team RED2-2, mutant A3). The two payloads that already carry exact-key
    pins refuse ``success`` by hand (F1); this refuses the class, on every
    payload, for every envelope key, and takes the forbidden names from the
    registry rather than from a list of the four that happen to be quoted today.

    This structural backstop remains depth-blind, not scoped to ``data.``:
    the historical mechanism cared neither how deep the key sat
    nor which surface carries it. The dotted test is what separates a nested
    key from the envelope's own eleven rows, which are the only dotless ones
    (measured). Measured before landing, so the rule costs no churn — zero of
    the shipped rows collide (341 when the rule landed, 344 once the subscript
    walker started reporting nested values). A future collision is an
    adjudication (rename
    the nested key, or split the envelope's), not something to route around
    here: the reader cannot tell the two apart, whatever the gate does. A
    depth-blind rule is worth only the walk beneath it: this stayed green
    against a ``version`` planted inside ``data.sources`` until
    ``_nested_value_keys`` stopped declining comprehension-valued payloads.
    RE-MEASURED at that new size rather than assumed to still be free: 401
    rows, 390 of them dotted, against the registry's 11 envelope keys — zero
    collide. The set is derived live from every dotted row below, so no count
    of the newly-walked rows is carried here: one more figure to keep true
    across every census move, and the derivation already covers them all.

    NOT closed by this: a leaf admitted because some OTHER tool's description
    quotes it. That is the same ``is_taught`` mechanism one step out, it needs
    either a data-payload-scoped corpus match or a per-tool ruling, and it is
    recorded on elspeth-e405ad7cd2 rather than fenced here.

    The DERIVATION is asserted, not only its consequence. Coming from the
    registry rather than from the four names that happen to be quoted today is
    one of the three ways this rule was generalised, and it was free to lose:
    narrowing ``envelope`` back to ``{success, validation, version,
    affected_nodes}`` left the whole gate file green, because no shipped row
    collides with any of the other seven either (measured, red-team RED5-4).
    So the set is re-derived here from the two registry constants
    ``tool_result_keys`` is built out of — a different expression from the one
    under test, which is the point: a hand-list substituted for either reds.
    """
    envelope = set(env.tool_result_keys(data=True))
    assert envelope == set(env.TOOL_RESULT_REQUIRED_KEYS) | set(env.TOOL_RESULT_OPTIONAL_KEYS), (
        "the forbidden names must be the registry's whole envelope, not a hand-list of the ones a shipped row happens to collide with today"
    )
    collisions = sorted(
        {(shipped.key, shipped.site) for shipped in shipped_keys() if not _is_root_key(shipped.key) and leaf_of(shipped.key) in envelope}
    )
    assert not collisions, (
        f"nested key(s) whose leaf is an envelope key: {collisions} — the taught corpus quotes every "
        "envelope key, so is_taught would admit these on the ENVELOPE's own sentence. Rename the nested "
        "key, or split the envelope's."
    )


def test_fence_entries_are_live_untaught_keys() -> None:
    """A fence must not outlive what it fences: a taught or no-longer-shipped key leaves the fixture."""
    untaught = untaught_keys()
    shipped = {(s.surface, s.tool, s.key) for s in shipped_keys()}
    stale = []
    for entry in load_fence():
        ident = (entry.surface, entry.tool, entry.key)
        if ident not in shipped:
            stale.append(f"{ident}: no producer ships this key any more")
        elif ident not in untaught:
            stale.append(f"{ident}: now taught — remove the fence")
    assert not stale, "stale fence entries:\n" + "\n".join(stale)


def test_fence_entries_carry_a_checkable_reason() -> None:
    """A fence is an adjudicated decision, not a parking spot (elspeth-e405ad7cd2)."""
    placeholder = re.compile(r"^\s*(pending|todo|tbd|fixme|wip)\b", re.IGNORECASE)
    pending = [e for e in load_fence() if len(e.reason.split()) < 12 or placeholder.match(e.reason)]
    assert not pending, "fence entries await adjudication:\n" + "\n".join(f"{e.surface} {e.tool} {e.key}: {e.reason!r}" for e in pending)


def test_fence_fixture_has_no_duplicates() -> None:
    entries = load_fence()
    assert len({(e.surface, e.tool, e.key) for e in entries}) == len(entries)


# --- admitted-side pins ----------------------------------------------------------------------------


def test_envelope_sites_equal_the_registry_in_emission_order() -> None:
    """to_dict's literal keys ARE the registry: a key added on one side turns this red."""
    top = [k.key for k in _envelope_sites() if k.surface == "envelope" and _is_root_key(k.key)]
    assert tuple(top) == (*env.TOOL_RESULT_REQUIRED_KEYS, *env.TOOL_RESULT_OPTIONAL_KEYS)


def test_validation_literal_keys_equal_the_registry() -> None:
    nested = [k.key.removeprefix("validation.") for k in _envelope_sites() if k.surface == "validation"]
    assert tuple(nested) == env.VALIDATION_KEYS


def test_producer_and_selected_payload_types_have_the_registered_keys_and_presence() -> None:
    def keys_and_optional_fields(record: type) -> tuple[tuple[str, ...], tuple[str, ...]]:
        hints = typing.get_type_hints(record)
        required, optional = resolve_payload_schema_key_sets(record)
        assert set(hints) == required | optional
        return tuple(hints), tuple(key for key in hints if key in optional)

    keys = env.tool_result_keys(data=True)
    assert keys_and_optional_fields(common.ToolResultPayload) == (keys, env.TOOL_RESULT_OPTIONAL_KEYS)
    assert keys_and_optional_fields(discovery_response.AdmittedDiscoveryPayload) == (keys, ("validation", *env.TOOL_RESULT_OPTIONAL_KEYS))
    assert keys_and_optional_fields(common.ToolValidationPayload) == (env.VALIDATION_KEYS, ())
    assert keys_and_optional_fields(common._ValidationDeltaPayload) == (env.VALIDATION_DELTA_KEYS, ())
    assert keys_and_optional_fields(pipeline_commit._PipelineContentHashExtension) == (env.TOOL_RESULT_POST_DISPATCH_KEYS, ())


def test_plugin_assistance_producer_types_and_literals_keep_the_same_wire_keys() -> None:
    path = TOOLS_DIR / "generation.py"
    tree = _parse(path)
    constants = _module_str_constants(tree, path)
    site = _display(path)
    root = generation._PluginAssistancePayload
    example = generation._PluginAssistanceExamplePayload
    root_required, root_optional = resolve_payload_schema_key_sets(root)
    example_required, example_optional = resolve_payload_schema_key_sets(example)
    selected_fields = _generation_responses.AssistanceResponse.model_fields
    assert all(field.is_required() for field in selected_fields.values())
    assert tuple(typing.get_type_hints(root)) == tuple(selected_fields)
    assert root_required == set(selected_fields) and not root_optional
    assert tuple(typing.get_type_hints(example)) == ("title", "before", "after")
    assert example_required == {"title", "before", "after"} and not example_optional

    example_producer = _function(tree, "_serialize_plugin_assistance_example")
    example_literal = [node.value for node in ast.walk(example_producer) if isinstance(node, ast.Return)]
    assert len(example_literal) == 1
    assert tuple(_dict_literal_keys(example_literal[0], "", site, constants)) == tuple(typing.get_type_hints(example))

    producer = _function(tree, "_get_plugin_assistance_admitted")
    payloads = list(_assignments_to(producer, "payload"))
    assert len(payloads) == 2
    root_keys = tuple(f"data.{key}" for key in selected_fields)
    flattened = tuple(_typed_keys(root, "data."))
    assert {tuple(_dict_literal_keys(literal, "data.", site, constants)) for literal, _, _ in payloads} == {root_keys, flattened}
    assert {row.key for row in _tool_data_sites(files=[path]) if row.tool == "get_plugin_assistance"} == set(flattened)


def test_delta_and_echo_literal_keys_equal_the_registry() -> None:
    delta = [k.key.removeprefix("validation_delta.") for k in _delta_sites() if "[]" not in k.key]
    echo = [k.key.removeprefix("applied_component.") for k in _echo_sites()]
    assert tuple(delta) == env.VALIDATION_DELTA_KEYS
    assert tuple(echo) == env.APPLIED_COMPONENT_KEYS


def test_type_driven_response_model_fields_equal_the_registry() -> None:
    fields = tuple(redaction._ToolResultResponseModel.model_fields)
    assert fields == (*env.tool_result_keys(data=True), *env.TOOL_RESULT_POST_DISPATCH_KEYS)


def test_declarative_key_tables_equal_the_registry() -> None:
    assert redaction._tool_result_response_keys(data=True) == env.tool_result_keys(data=True)
    assert redaction._tool_result_response_keys(data=False) == env.tool_result_keys(data=False)


def test_implicit_declarative_envelope_covers_every_required_key() -> None:
    """D1 (ratified 2026-09-02): a required producer key that is not implicitly known fires the drift
    counter on every call of every declarative tool, which is what made the counter useless."""
    assert set(env.TOOL_RESULT_REQUIRED_KEYS) <= redaction._TOOL_RESULT_ENVELOPE_KEYS


@pytest.mark.parametrize(
    "carrier",
    [
        common.ToolResultPayload,
        discovery_response.AdmittedDiscoveryPayload,
        provider_discovery_response.ClosedProviderDiscoveryEnvelope,
        provider_discovery_response._ClosedProviderDiscoveryPayload,
    ],
)
def test_state_version_stays_integer_across_tool_result_framing(carrier: type) -> None:
    assert typing.get_type_hints(carrier)["version"] is int


@pytest.mark.parametrize("include_data", [False, True])
def test_closed_provider_discovery_payload_is_a_subset_of_the_registry(include_data: bool) -> None:
    validation = provider_discovery_response.ClosedProviderValidation(True, (), (), ())
    envelope = provider_discovery_response.ClosedProviderDiscoveryEnvelope(
        True,
        validation,
        (),
        1,
        provider_discovery_response.schema_projection_failure() if include_data else None,
    )
    keys = set(envelope.to_wire())
    assert set(env.TOOL_RESULT_REQUIRED_KEYS) <= keys <= set(env.tool_result_keys(data=include_data)), "unregistered provider envelope keys"
    assert ("data" in keys) is include_data
    assert tuple(validation.to_wire()) == env.VALIDATION_KEYS, "unregistered provider validation keys"


@pytest.mark.parametrize("validation", [False, True])
def test_closed_provider_registry_gate_rejects_an_extra_encoded_key(monkeypatch: pytest.MonkeyPatch, validation: bool) -> None:
    test_closed_provider_discovery_payload_is_a_subset_of_the_registry(True)
    target = (
        provider_discovery_response.ClosedProviderValidation if validation else provider_discovery_response.ClosedProviderDiscoveryEnvelope
    )
    original = target.to_wire

    def with_extra_key(self):
        return {**original(self), "unexpected_provider_key": True}

    monkeypatch.setattr(target, "to_wire", with_extra_key)
    with pytest.raises(AssertionError, match="unregistered provider"):
        test_closed_provider_discovery_payload_is_a_subset_of_the_registry(True)


def test_no_shared_envelope_key_is_unadmitted_on_a_mutation_tool() -> None:
    """A key a tool CAN ship that its audit row would raise on (type-driven) or sentinel (declarative with
    declared keys) is a producer/manifest split. ``can_ship`` is derived from the dispatcher's registries.
    The 26 declarative entries with no known keys are D4 (ratified: no change); ``request_advisor_hint``
    never returns a ToolResult (its envelope is built outside execute_tool)."""
    for tool, keys in admitted_keys().items():
        if tool == "request_advisor_hint":
            continue
        entry = redaction.MANIFEST[tool]
        declares = entry.response_model is not None or (entry.policy is not None and bool(entry.policy.known_response_keys))
        if not declares:
            continue
        missing = can_ship(tool) - keys - {"data"}  # data admission is per tool by design
        assert not missing, f"{tool}: can ship {sorted(missing)} but the audit row does not admit them"


def test_review_blocked_payload_and_preflight_are_censused() -> None:
    rows = [row for row in shipped_keys() if row.site.startswith(f"{_display(SESSION_TOOL)}:")]
    assert {(row.tool, row.key) for row in rows} == {
        ("request_interpretation_review", "data._kind"),
        ("request_interpretation_review", "data.message"),
    }
    assert "runtime_preflight" in can_ship("request_interpretation_review")
    assert "runtime_preflight" in admitted_keys()["request_interpretation_review"]


def test_review_blocked_census_rejects_an_untaught_payload_key(monkeypatch: pytest.MonkeyPatch) -> None:
    test_review_blocked_payload_and_preflight_are_censused()
    original_parse = _parse

    def with_extra_key(path: Path) -> ast.Module:
        tree = original_parse(path)
        if path == SESSION_TOOL:
            fn = _function(tree, "_dispatch_session_aware_tool", in_class="SessionToolOwner")
            payloads = [
                _data_expr(node)
                for node in ast.walk(fn)
                if isinstance(node, ast.Call) and _call_name(node) in {"ToolResult", "replace"} and isinstance(_data_expr(node), ast.Dict)
            ]
            assert len(payloads) == 1
            payload = payloads[0]
            assert isinstance(payload, ast.Dict)
            payload.keys.append(ast.Constant(value="unexplained_review_probe"))
            payload.values.append(ast.Constant(value=True))
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", with_extra_key)
    with pytest.raises(AssertionError, match="unexplained_review_probe"):
        test_every_shipped_envelope_key_is_taught_or_fenced()


def test_review_blocked_census_rejects_unadmitted_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    test_review_blocked_payload_and_preflight_are_censused()
    original = admitted_keys()
    original["request_interpretation_review"] -= {"runtime_preflight"}
    monkeypatch.setattr(importlib.import_module(__name__), "admitted_keys", lambda: original)
    with pytest.raises(AssertionError, match=r"request_interpretation_review.*runtime_preflight"):
        test_no_shared_envelope_key_is_unadmitted_on_a_mutation_tool()


def _credential_builder_payload(tree: ast.Module) -> ast.Dict:
    fn = _function(tree, "_build_credential_wiring_contract_failure")
    payloads = [
        _data_expr(node)
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and _call_name(node) == "replace" and isinstance(_data_expr(node), ast.Dict)
    ]
    assert len(payloads) == 1, "the actual credential builder must own exactly one inline replacement payload"
    payload = payloads[0]
    assert isinstance(payload, ast.Dict)
    return payload


def test_credential_builder_payload_is_censused_at_its_actual_owner() -> None:
    tree = _parse(COMMON)
    fn = _function(tree, "_build_credential_wiring_contract_failure")
    payload = _credential_builder_payload(tree)
    assert [key.value for key in payload.keys if isinstance(key, ast.Constant)] == ["credential_fields", "components", "repair"]
    call = next(node for node in ast.walk(fn) if isinstance(node, ast.Call) and _data_expr(node) is payload)
    rows = [row for row in _failure_data_sites() if row.site == f"{_display(COMMON)}:{call.lineno}"]
    assert {"data.credential_fields", "data.components", "data.repair", "data.repair.inline_form", "data.repair.post_hoc_form"} <= {
        row.key for row in rows
    }
    assert rows and all(row.surface == "failure-data" and row.tool == SHARED for row in rows)


def test_failure_data_helpers_keep_constructor_ownership_distinct() -> None:
    assert _FAILURE_DATA_HELPERS == (
        (COMMON, "_build_credential_wiring_contract_failure", None, "replace"),
        (TOOL_BATCH, "run_tool_batch", None, "ToolResult"),
        (TOOL_BATCH, "run_tool_batch", "feedback_data", None),
    )
    # The real batch already contains replace(data=feedback_data). Reading it
    # as an inline proposal would hit the strict unreadable-Name refusal;
    # constructor ownership keeps it with its named assignment row instead.
    assert list(_failure_data_sites())


def test_credential_builder_census_rejects_an_untaught_payload_key(monkeypatch: pytest.MonkeyPatch) -> None:
    test_credential_builder_payload_is_censused_at_its_actual_owner()
    original = _parse

    def with_extra_key(path: Path) -> ast.Module:
        tree = original(path)
        if path == COMMON:
            payload = _credential_builder_payload(tree)
            payload.keys.append(ast.Constant(value="unexplained_credential_probe"))
            payload.values.append(ast.Constant(value=True))
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", with_extra_key)
    assert any(row.key == "data.unexplained_credential_probe" for row in _failure_data_sites())
    with pytest.raises(AssertionError, match="unexplained_credential_probe"):
        test_every_shipped_envelope_key_is_taught_or_fenced()


@pytest.mark.parametrize("shape", ["missing-data", "unreadable-data"])
def test_credential_builder_census_refuses_missing_or_unreadable_payload(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    test_credential_builder_payload_is_censused_at_its_actual_owner()
    original = _parse

    def with_bad_payload(path: Path) -> ast.Module:
        tree = original(path)
        if path == COMMON:
            fn = _function(tree, "_build_credential_wiring_contract_failure")
            payload = _credential_builder_payload(tree)
            call = next(node for node in ast.walk(fn) if isinstance(node, ast.Call) and _data_expr(node) is payload)
            if shape == "missing-data":
                call.keywords = [kw for kw in call.keywords if kw.arg != "data"]
            else:
                next(kw for kw in call.keywords if kw.arg == "data").value = ast.Name(id="unreadable_payload", ctx=ast.Load())
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", with_bad_payload)
    message = "no readable data payload for _build_credential_wiring_contract_failure" if shape == "missing-data" else "inline data=Name"
    with pytest.raises(AssertionError, match=re.escape(message)):
        list(_failure_data_sites())


def test_credential_builder_owner_classification_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    test_every_result_constructor_site_is_attributed()
    owner = ("_common.py", "_build_credential_wiring_contract_failure")
    assert owner in _DATA_SITES_COUNTED_AT_THEIR_PRODUCER
    monkeypatch.setattr(
        importlib.import_module(__name__),
        "_DATA_SITES_COUNTED_AT_THEIR_PRODUCER",
        {key: reason for key, reason in _DATA_SITES_COUNTED_AT_THEIR_PRODUCER.items() if key != owner},
    )
    with pytest.raises(AssertionError, match="_build_credential_wiring_contract_failure ships a data="):
        test_every_result_constructor_site_is_attributed()


def _assert_unique_container_producers() -> None:
    """Witness registry ownership through the actual census walker, including deferred elements."""
    observed: dict[str, set[tuple[str, int, int]]] = {}
    walk = _nested_value_keys

    def witnessing_walk(
        value: ast.AST,
        path: str,
        site: str,
        constants: dict[str, str],
        resolve_name: _NameResolver | None = None,
        *,
        element_of: str | None = None,
        dict_forwarded: bool = False,
    ) -> Iterator[str]:
        if element_of in _CONTAINER_ELEMENT_PAYLOADS:
            assert isinstance(value, ast.expr)
            observed.setdefault(element_of, set()).add((site, value.lineno, value.col_offset))
        yield from walk(value, path, site, constants, resolve_name, element_of=element_of, dict_forwarded=dict_forwarded)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(importlib.import_module(__name__), "_nested_value_keys", witnessing_walk)
        shipped_keys()
    assert set(observed) == set(_CONTAINER_ELEMENT_PAYLOADS), "container registry has absent or stale producer witnesses"
    assert all(len(producers) == 1 for producers in observed.values()), f"container registry has multiple producers: {observed}"


def test_every_registered_container_path_has_one_witnessed_producer() -> None:
    _assert_unique_container_producers()


def test_every_deferred_container_element_is_censused_by_its_named_derivation() -> None:
    """An ``_Elsewhere`` deferral is CHECKED against the derivation it names, never taken on trust.

    ``_nested_value_keys`` reports nothing for a container whose elements
    another derivation already enumerates — the three ``validation`` entry
    lists, which reach the census from ``ValidationEntryDict`` at a depth
    ``_entry_keys`` owns. That is a claim about the census, so this runs the
    named derivation and fails unless it really yields rows UNDER the deferred
    path. Without it a deferral is indistinguishable from the silent return
    this walker was rewritten to remove: the coverage could go away — the
    derivation renamed, its prefix changed — and the container would quietly
    stop being censused by anyone.
    """
    uncovered = []
    for path, attribution in sorted(_CONTAINER_ELEMENT_PAYLOADS.items()):
        if not isinstance(attribution, _Elsewhere):
            continue
        derivation = _CENSUS_DERIVATIONS.get(attribution.derivation)
        assert derivation is not None, f"{path}: deferred to {attribution.derivation!r}, which is not a census derivation"
        if not [shipped for shipped in derivation() if shipped.key.startswith(f"{path}[].")]:
            uncovered.append(f"{path} -> {attribution.derivation}")
    assert not uncovered, (
        "container element(s) deferred to a derivation that reports nothing under them: "
        f"{uncovered} — the walker declines these because something else censuses them, so "
        "either restore that coverage or attribute the element here"
    )


def test_every_attributed_helper_name_answers_to_one_module() -> None:
    """A helper attribution is keyed on the CALLEE's bare name, so two definitions of it swap payloads.

    ``_expr_keys`` reads ``_DATA_HELPER_PAYLOADS[_call_name(expr)]`` and
    ``_PASSTHROUGH_HELPERS`` is the same key shape — the THIRD bare name this
    file attributes by, left open when the file name and the function name were
    closed and named as the honest close by the seat that closed them (systems
    seat SYS-R3-7). An attribution written for one module's helper would
    silently claim another module's helper of the same name, and the payload
    type it names is what the census then reports for it.

    Method definitions count: ``_call_name`` returns the bare attribute for
    ``x.helper()``, which is how ``get_schema`` is attributed at all, so a
    method of the same name is the same collision.

    ``_PAYLOAD_CONSUMERS`` is the FOURTH map on this key, and it joined here
    rather than growing its own check (red-team RED5B-1): a second
    ``_discovery_result`` under ``web/composer`` would let the escape rule
    approve a call to the wrong one. It is only half the exposure, though — the
    other half is that ``_call_name`` reports ``holder.replace(x)`` as
    ``replace``, which no walk over definitions can see, so ``_consumer_refusal``
    requires a bare-Name callee outright.

    Measured at HEAD: 22 distinct names — 16 attributions, 1 passthrough (also a
    consumer), 6 consumers — each defined in at most one module under
    ``web/composer``. ``get_schema`` is the catalog's method and ``ToolResult``
    is a class, so neither is a function definition this walk finds at all;
    hence "at most one". Whether an attribution is still LIVE is a different
    question, asked by ``_expr_keys`` refusing an unattributed helper.
    """
    attributed = set(_DATA_HELPER_PAYLOADS) | set(_PASSTHROUGH_HELPERS) | set(_PAYLOAD_CONSUMERS)
    definitions = [
        (node.name, parsed.path.relative_to(COMPOSER).as_posix())
        for parsed in _composer_sources()
        for node in ast.walk(parsed.tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in attributed
    ]
    ambiguous = _names_two_modules_answer_to(definitions)
    assert not ambiguous, (
        f"two modules under web/composer define an attributed helper name: {ambiguous} — "
        "_DATA_HELPER_PAYLOADS, _PASSTHROUGH_HELPERS and _PAYLOAD_CONSUMERS key on the bare "
        "callee name, so one of them would have its payload read as the other's, or one "
        "definition's no-re-shape promise would clear a call to the other"
    )


def test_names_two_modules_answer_to_reports_a_shadowed_name_for_both_attribution_keys() -> None:
    """Witness for ``_names_two_modules_answer_to``, both arms and both callers' key shapes.

    The live tree is injective on both keys today, so the guard's positive arm
    has no consumer among the real sites and a mutant that returned ``{}``
    outright would survive the whole gate file. Feed it the two shapes it exists
    to refuse — a base name two modules answer to, and a FUNCTION name two
    modules answer to — and the shape it must pass.
    """
    shadowed = (
        _DataSite("sources.py", "tools/sources.py", "_execute_add_source", 1),
        _DataSite("sources.py", "alternate/sources.py", "_execute_shadow", 2),
        _DataSite("blobs.py", "tools/blobs.py", "_execute_delete_blob_locked", 3),
        _DataSite("sources.py", "tools/sources.py", "_execute_delete_blob_locked", 4),
    )
    by_file = ((site.file, site.module) for site in shadowed)
    assert _names_two_modules_answer_to(by_file) == {"sources.py": ["alternate/sources.py", "tools/sources.py"]}
    by_function = ((site.function, site.module) for site in shadowed)
    assert _names_two_modules_answer_to(by_function) == {"_execute_delete_blob_locked": ["tools/blobs.py", "tools/sources.py"]}
    clean = shadowed[:1] + shadowed[2:3]
    assert _names_two_modules_answer_to((site.file, site.module) for site in clean) == {}
    assert _names_two_modules_answer_to((site.function, site.module) for site in clean) == {}


def test_a_type_attribution_is_derived_from_its_helper_and_never_asserted_over_it() -> None:
    """A helper attributed to a payload TYPE must be annotated with it, and must not ``cast`` its way there.

    The census reports the attributed type's keys as that helper's wire. mypy
    holds the helper to its RETURN ANNOTATION, so the attribution is only worth
    what the annotation is: a helper annotated ``-> dict[str, Any]`` is held to
    nothing, and a body that says ``cast(<the type>, <an untyped call>)``
    asserts the shape rather than deriving it — which is the same widening the
    value walkers already refuse two helpers away (``cast(...) hides the shape
    of ...``), one level further out.

    Measured, because this was live: ``_serialize_set_pipeline_node`` was
    annotated ``-> _SetPipelineNodePayload`` and its body was
    ``cast(_SetPipelineNodePayload, _serialize_node(node))`` over a
    ``-> dict[str, Any]`` producer. A 22nd key added to that producer's literal
    shipped on the wire while the census went on reporting the TypedDict's 21 —
    envelope gate exit 0, mypy exit 0 (red-team RED5-2). With the producer
    annotated instead, the same key is ``Extra key "zzz_untaught_key" for
    TypedDict "_SetPipelineNodePayload"``, mypy exit 1, at the literal itself.

    SCOPE: the derivation is read from a definition under ``web/composer``, so
    an attribution whose helper lives elsewhere is named in
    ``_ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER`` with its reason rather than
    passing silently. ``_Literal`` and ``None`` attributions are out of scope
    by construction: the first is read FROM the helper's own return literal,
    the second names a helper that ships no keys at all.
    """
    typed = {name: payload for name, payload in _DATA_HELPER_PAYLOADS.items() if isinstance(payload, (type, _ListPayload))}
    unresolved = set(typed) - set(_ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER)
    findings: list[str] = []
    for parsed in _composer_sources():
        for node in ast.walk(parsed.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in typed:
                continue
            where = f"{_display(parsed.path)}:{node.lineno} {node.name}"
            unresolved.discard(node.name)
            payload = typed[node.name]
            element_type = payload.element if isinstance(payload, _ListPayload) else payload
            expected = element_type.__name__
            if isinstance(payload, _ListPayload):
                assert typing.is_typeddict(element_type) or issubclass(element_type, BaseModel), (
                    f"{where}: list attribution needs an owned closed element type"
                )
            annotation = node.returns
            matches = (
                _is_list_of(annotation, expected)
                if isinstance(payload, _ListPayload)
                else isinstance(annotation, ast.Name) and annotation.id == expected
            )
            if not matches:
                rendered = "none" if annotation is None else ast.unparse(annotation)
                attributed = f"list[{expected}]" if isinstance(payload, _ListPayload) else expected
                findings.append(f"{where}: returns {rendered}, but the census attributes it {attributed}")
            findings.extend(
                f"{where}:{lineno}: casts to its own attributed type {expected} instead of deriving it"
                for lineno in _casts_to(node, expected, include_list=isinstance(payload, _ListPayload))
            )
    assert not findings, "type attributions that are asserted rather than derived:\n" + "\n".join(findings)
    assert not unresolved, (
        f"type-attributed helper(s) with no definition under web/composer: {sorted(unresolved)} — "
        "name each in _ATTRIBUTIONS_DEFINED_OUTSIDE_THE_COMPOSER with where its payload IS held"
    )


def test_casts_to_reports_only_a_cast_asserting_the_named_type() -> None:
    """Witness for ``_casts_to``: the live tree has no such cast any more, so nothing else exercises it.

    Both directions, since either alone passes under a mutant that returns
    ``[]`` outright or one that reports every call: the laundering form is
    found at its own lineno, and a cast to a DIFFERENT type, a call that is not
    a cast, and a helper with neither are all reported as clean.
    """
    tree = ast.parse(_PROBE_CAST_BODIED_ATTRIBUTION)
    assert _casts_to(_function(tree, "launders"), "_ProbePayload") == [3]
    assert _casts_to(_function(tree, "casts_something_else"), "_ProbePayload") == []
    assert _casts_to(_function(tree, "derives"), "_ProbePayload") == []


@pytest.mark.parametrize(
    ("expression", "prefix", "expected"),
    [
        (
            "_blob_create_payload(input_only=1)",
            "data.inline_blob",
            {"blob_id", "content_hash", "filename", "mime_type", "originated_in", "size_bytes"},
        ),
        ("_serialize_output(input_only=1)", "data.output", {"description", "on_write_failure", "options", "plugin", "sink_name"}),
        ("get_expression_grammar()", "data.grammar", set()),
        ("unregistered()", "data.opaque", set()),
        (
            "dict(_blob_create_payload())",
            "data.inline_blob",
            {"blob_id", "content_hash", "filename", "mime_type", "originated_in", "size_bytes"},
        ),
    ],
)
def test_plain_registered_helper_descendants(expression: str, prefix: str, expected: set[str]) -> None:
    value = ast.parse(expression, mode="eval").body
    assert set(_nested_value_keys(value, prefix, "probe", {})) == {f"{prefix}.{key}" for key in expected}


@pytest.mark.parametrize("wrapped", [False, True])
def test_plain_list_helper_keeps_element_paths(wrapped: bool) -> None:
    expression = "_blob_inline_descriptors()"
    if wrapped:
        expression = f"dict({expression})"
    value = ast.parse(expression, mode="eval").body
    assert set(_nested_value_keys(value, "data.blobs", "probe", {})) == {
        f"data.blobs[].{key}" for key in typing.get_type_hints(blobs.BlobInlineDescriptor)
    }


def test_nested_dict_wrapper_does_not_treat_helper_input_cast_as_payload_cast() -> None:
    value = ast.parse("dict(_blob_create_payload(cast(Input, raw), input_only=cast(Input, raw)))", mode="eval").body
    assert set(_nested_value_keys(value, "data.blob", "probe", {})) == {
        f"data.blob.{key}" for key in typing.get_type_hints(blobs.BlobCreatePayload)
    }


@pytest.mark.parametrize(
    "expression",
    [
        "dict(cast(BlobCreatePayload, raw) if flag else _blob_create_payload())",
        "dict(_blob_create_payload() if flag else cast(BlobCreatePayload, raw))",
        "dict(dict(cast(BlobCreatePayload, raw)) if flag else _blob_create_payload())",
        "dict({'blob': cast(BlobCreatePayload, raw) if flag else _blob_create_payload()})",
        "dict([cast(BlobCreatePayload, raw) if flag else _blob_create_payload()])",
        "dict((cast(BlobCreatePayload, raw) if flag else _blob_create_payload(),))",
        "dict({i: cast(BlobCreatePayload, raw) if flag else _blob_create_payload() for i in rows})",
    ],
)
def test_dict_forwarding_refuses_casts_in_readable_values(expression: str) -> None:
    with pytest.raises(AssertionError, match="cast"):
        list(_nested_value_keys(ast.parse(expression, mode="eval").body, "data.blob", "probe", {}))


def test_dict_forwarding_condition_and_helper_inputs_are_not_payload_values() -> None:
    value = ast.parse(
        "dict(_blob_create_payload(cast(Input, raw)) if cast(bool, flag) else _blob_create_payload(input_only=cast(Input, raw)))",
        mode="eval",
    ).body
    assert set(_nested_value_keys(value, "data.blob", "probe", {})) == {
        f"data.blob.{key}" for key in typing.get_type_hints(blobs.BlobCreatePayload)
    }


def test_receiver_dict_call_is_not_the_bare_dict_wrapper() -> None:
    value = ast.parse("receiver.dict(_blob_create_payload())", mode="eval").body
    assert list(_nested_value_keys(value, "data.blob", "probe", {})) == []


@pytest.mark.parametrize(
    "expression",
    [
        "dict(_blob_create_payload(), other())",
        "dict(_blob_create_payload(), extra=1)",
        "dict(**_blob_create_payload())",
        "dict()",
        "dict(cast(BlobCreatePayload, _blob_create_payload()))",
        "dict(dict(cast(BlobCreatePayload, _blob_create_payload())))",
    ],
)
def test_nested_dict_wrapper_refuses_shape_changes(expression: str) -> None:
    with pytest.raises(AssertionError, match="dict wrapper"):
        list(_nested_value_keys(ast.parse(expression, mode="eval").body, "data.blob", "probe", {}))


@pytest.mark.parametrize(
    ("annotation", "body", "element", "refusal"),
    [
        ("list[BlobInlineDescriptor]", "return []", blobs.BlobInlineDescriptor, None),
        ("list[dict[str, Any]]", "return []", blobs.BlobInlineDescriptor, "returns"),
        ("list[BlobCreatePayload]", "return []", blobs.BlobInlineDescriptor, "returns"),
        (None, "return []", blobs.BlobInlineDescriptor, "returns"),
        ("BlobInlineDescriptor", "return {}", blobs.BlobInlineDescriptor, "returns"),
        ("list[str]", "return []", str, "owned closed element"),
        ("list[BlobInlineDescriptor]", "return cast(list[BlobInlineDescriptor], untyped())", blobs.BlobInlineDescriptor, "casts"),
        ("list[BlobInlineDescriptor]", "return [cast(BlobInlineDescriptor, untyped())]", blobs.BlobInlineDescriptor, "casts"),
        ("list[BlobInlineDescriptor]", "other = cast(list[BlobCreatePayload], untyped())\n    return []", blobs.BlobInlineDescriptor, None),
    ],
)
def test_list_attribution_proves_annotation_and_rejects_casts(
    monkeypatch: pytest.MonkeyPatch, annotation: str | None, body: str, element: type, refusal: str | None
) -> None:
    suffix = "" if annotation is None else f" -> {annotation}"
    source = f"def structural_probe(){suffix}:\n    {body}\n"
    parsed = ParsedPythonFile(COMPOSER / "structural_probe.py", source, ast.parse(source))
    monkeypatch.setattr(importlib.import_module(__name__), "_composer_sources", lambda: [parsed])
    monkeypatch.setattr(importlib.import_module(__name__), "_DATA_HELPER_PAYLOADS", {"structural_probe": _ListPayload(element)})
    if refusal is None:
        test_a_type_attribution_is_derived_from_its_helper_and_never_asserted_over_it()
    else:
        with pytest.raises(AssertionError, match=refusal):
            test_a_type_attribution_is_derived_from_its_helper_and_never_asserted_over_it()


def test_unresolved_list_attribution_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.import_module(__name__), "_composer_sources", lambda: [])
    monkeypatch.setattr(
        importlib.import_module(__name__), "_DATA_HELPER_PAYLOADS", {"structural_probe": _ListPayload(blobs.BlobInlineDescriptor)}
    )
    with pytest.raises(AssertionError, match="no definition"):
        test_a_type_attribution_is_derived_from_its_helper_and_never_asserted_over_it()


@pytest.mark.parametrize("path", sorted(_CONTAINER_ELEMENT_PAYLOADS))
def test_second_container_producer_refuses_even_with_existing_coverage(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    census = shipped_keys

    def with_second_producer() -> list[ShippedKey]:
        rows = census()
        list(_nested_value_keys(ast.parse("item.to_dict()", mode="eval").body, path + "[]", "second-producer", {}, element_of=path))
        return rows

    monkeypatch.setattr(importlib.import_module(__name__), "shipped_keys", with_second_producer)
    test_every_deferred_container_element_is_censused_by_its_named_derivation()
    with pytest.raises(AssertionError, match="multiple producers"):
        _assert_unique_container_producers()


@pytest.mark.parametrize("missing", [None, *sorted(_CONTAINER_ELEMENT_PAYLOADS)])
def test_container_ownership_requires_every_live_witness(monkeypatch: pytest.MonkeyPatch, missing: str | None) -> None:
    def incomplete_census() -> list[ShippedKey]:
        if missing is not None:
            for path in _CONTAINER_ELEMENT_PAYLOADS:
                if path != missing:
                    list(_nested_value_keys(ast.parse("item.to_dict()", mode="eval").body, path + "[]", "probe", {}, element_of=path))
        return []

    monkeypatch.setattr(importlib.import_module(__name__), "shipped_keys", incomplete_census)
    with pytest.raises(AssertionError, match="absent or stale"):
        _assert_unique_container_producers()


@pytest.mark.parametrize("different_line", [False, True])
def test_container_owner_identity_is_site_and_element_line(monkeypatch: pytest.MonkeyPatch, different_line: bool) -> None:
    def repeated_census() -> list[ShippedKey]:
        for path in _CONTAINER_ELEMENT_PAYLOADS:
            for source in ("item.to_dict()", "\nitem.to_dict()" if different_line else "item.to_dict()"):
                list(_nested_value_keys(ast.parse(source, mode="eval").body, path + "[]", "same-carrier", {}, element_of=path))
        return []

    monkeypatch.setattr(importlib.import_module(__name__), "shipped_keys", repeated_census)
    if different_line:
        with pytest.raises(AssertionError, match="multiple producers"):
            _assert_unique_container_producers()
    else:
        _assert_unique_container_producers()


def test_container_owners_on_the_same_line_remain_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    expressions = ast.parse("[first.to_dict(), second.to_dict()]", mode="eval").body
    assert isinstance(expressions, ast.List)
    first, second = expressions.elts
    assert first.lineno == second.lineno and first.col_offset != second.col_offset

    def same_line_census() -> list[ShippedKey]:
        for path in _CONTAINER_ELEMENT_PAYLOADS:
            for value in expressions.elts:
                list(_nested_value_keys(value, path + "[]", "same-carrier", {}, element_of=path))
        return []

    monkeypatch.setattr(importlib.import_module(__name__), "shipped_keys", same_line_census)
    with pytest.raises(AssertionError, match="multiple producers"):
        _assert_unique_container_producers()


def test_every_result_constructor_site_is_attributed() -> None:
    """Every ``data=`` result-constructor site in web/composer is walked or classified, and nothing is skipped.

    Two claims, and before this the test made only half of the first: it ran
    the tool-data walker, which raises on an unattributed site — but only over
    a HAND-LIST of seven files, so a producer outside them was invisible rather
    than refused, and three real ones were (systems seat SYS-R3-2). The site set
    is now derived from the package, and a site that is neither walked as tool
    data nor named in one of the two classification registries fails here.

    The registries are checked in both directions: a stale row (its site gone or
    renamed) fails too, so a classification cannot outlive what it classifies.

    ``_all_data_sites`` walks the package recursively while ``_TOOL_DATA_FILES``
    names files under ``tools/``, so a base name does NOT identify a module. Two
    distinct escapes can come from keying on one:

    * another ``sources.py`` shipping a ``data=`` payload can count itself as
      walked while ``_tool_data_sites`` parses only ``tools/sources.py``;
    * another ``outputs.py`` can do the same with no collision to notice if
      ``tools/outputs.py`` ships no ``data=`` site.

    Hence ``walked`` is keyed on the MODULE,
    which is what the tool-data walker actually parses, plus an injectivity
    refusal for each bare name this file still attributes by, each with its own
    killing mutant:

    * the FILE name, because the two classification registries key on it and a
      row cannot say which of two modules it classifies;
    * the FUNCTION name, because ``_attribute_tool`` keys on it alone — a second
      ``_execute_delete_blob_locked`` in another walked file had its keys
      censused, taught and manifest-checked against ``delete_blob``, silently,
      34 passed exit 0, whenever the keys it ships are ones that tool already
      teaches.
    """
    list(_tool_data_sites())

    sites = _all_data_sites()
    ambiguous_files = _names_two_modules_answer_to((site.file, site.module) for site in sites)
    assert not ambiguous_files, (
        f"two modules under web/composer ship data= payloads under the same file name: {ambiguous_files} — "
        "a registry row keyed on the name alone cannot say which of them it classifies"
    )
    ambiguous_functions = _names_two_modules_answer_to((site.function, site.module) for site in sites)
    assert not ambiguous_functions, (
        f"two modules under web/composer ship data= payloads from a function of the same name: "
        f"{ambiguous_functions} — _attribute_tool keys on the function name alone, so one of them "
        "would have its keys censused, taught and manifest-checked against the OTHER's tool"
    )

    tool_data_modules = {f"tools/{name}" for name in _TOOL_DATA_FILES}
    walked = {(site.file, site.function) for site in sites if site.module in tool_data_modules}
    classified = set(_DATA_SITES_COUNTED_AT_THEIR_PRODUCER) | set(_DATA_SITES_OFF_THE_COMPOSER_TOOL_SURFACE)
    seen: set[tuple[str, str]] = set()
    for site in sites:
        key = (site.file, site.function)
        seen.add(key)
        if key in walked:
            continue
        assert key in classified, (
            f"{site.module}:{site.lineno}: {site.function} ships a data= payload that no census walks — "
            "walk it in _TOOL_DATA_FILES or classify it in one of the two registries"
        )
    stale = classified - seen
    assert not stale, f"classification rows whose site no longer exists: {sorted(stale)}"
    assert not (classified & walked), f"rows classified as unwalked that the tool-data walker DOES walk: {sorted(classified & walked)}"


# The ``request_advisor_hint`` envelopes: the one composer tool whose wire is a plain Mapping built
# outside execute_tool, so it has no ToolResult and no census row at all. Keys recorded per payload
# local so a new one refuses here; bringing them under the taught-or-fenced census needs 8 teach-or-
# fence adjudications (measured: only budget_remaining / guidance / status / error / model / note of
# its keys are quoted anywhere the model reads), which is an operator decision, not a lane one —
# elspeth-12e113ff83.
_ADVISOR_ENVELOPE_PAYLOADS: dict[str, tuple[str, ...]] = {
    "budget_payload": ("status", "budget_used", "budget_remaining", "guidance"),
    "deadline_payload": ("status", "outbound_call_made", "budget_used", "budget_remaining"),
    # S0: the pre-call deadline check raises nothing, so its payload names no
    # exception class; the in-flight timeout names the TimeoutError it caught.
    "pre_call_timeout_payload": ("status", "error", "budget_used", "budget_remaining"),
    "timeout_payload": ("status", "error", "error_class", "budget_used", "budget_remaining"),
    "advisor_error_payload": ("status", "error", "error_class", "budget_used", "budget_remaining"),
    "request_rejection_payload": ("status", "error", "error_class", "budget_used", "budget_remaining", "request_rejection"),
    "refusal_payload": ("success", "outbound_call_made", "error_type", "detail", "audit_id"),
    "success_payload": (
        "status",
        "guidance",
        "model",
        "prompt_tokens",
        "completion_tokens",
        "cached_prompt_tokens",
        "advisor_latency_ms",
        "budget_used",
        "budget_remaining",
        "note",
        "abandonment_decision",
        "review_binding",
    ),
}


def _advisor_bindings(tree: ast.AST, name: str) -> list[ast.AST]:
    """Fail closed on every supported lexical binding, including nested scopes.

    This deliberately does not try to prove that an unrelated nested binding is
    harmless. A star import or namespace declaration also requires review.
    """
    bindings: list[ast.AST] = []
    for node in ast.walk(tree):
        if (
            (isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)))
            or (isinstance(node, ast.arg) and node.arg == name)
            or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name)
        ):
            bindings.append(node)
        elif isinstance(node, ast.Import):
            bindings.extend(node for alias in node.names if (alias.asname or alias.name.split(".")[0]) == name)
        elif isinstance(node, ast.ImportFrom):
            bindings.extend(node for alias in node.names if alias.name == "*" or (alias.asname or alias.name) == name)
        elif (
            (isinstance(node, ast.ExceptHandler) and node.name == name)
            or (isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name)
            or (isinstance(node, ast.MatchMapping) and node.rest == name)
            or (isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names)
            or (isinstance(node, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple)) and node.name == name)
        ):
            bindings.append(node)
    return bindings


def _advisor_no_dynamic_payload_replacement(tree: ast.AST) -> None:
    """Bound this source reader to ordinary nominal method dispatch.

    It is not a proof against arbitrary external monkeypatching. These source
    inputs must not replace the method/namespace by an unowned dynamic route.
    Attribute writes are refused even through an alias or an unrelated receiver.
    Already-forbidden primitives remain forbidden when imported under an alias.
    """
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "to_payload" and isinstance(node.ctx, (ast.Store, ast.Del))
        for node in ast.walk(tree)
    ), "guard refusal payload method was replaced through an attribute"
    dynamic_names = frozenset({"setattr", "delattr", "exec", "eval", "globals", "locals", "vars"})
    namespace_attributes = frozenset({"__dict__", "__class__", "__bases__", "__getattribute__", "__setattr__", "__delattr__"})
    forbidden_members = dynamic_names | namespace_attributes
    assert not any(
        (isinstance(node, ast.Name) and node.id in dynamic_names)
        or (isinstance(node, ast.Attribute) and node.attr in forbidden_members)
        or (isinstance(node, ast.ImportFrom) and any(alias.name in forbidden_members for alias in node.names))
        for node in ast.walk(tree)
    ), "guard refusal payload uses an unsupported dynamic namespace route"


def _advisor_guard_refusal_keys(expression: ast.AST, *, literal: ast.Dict, fn: ast.AST, tree: ast.Module) -> tuple[str, ...]:
    """Follow only the absolute owned class and its unreplaced closed producer.

    Closed lexical bindings and ordinary method dispatch are source premises,
    not runtime authority or a claim that foreign payloads are interchangeable.
    """
    expected = ast.parse("first_party_exc.to_payload()", mode="eval").body
    assert ast.dump(expression) == ast.dump(expected), "advisor unpack is not the owned guard refusal call"
    imports = _advisor_bindings(tree, "PromptGuardRefused")
    assert len(imports) == 1 and isinstance(imports[0], ast.ImportFrom), "guard refusal binding was replaced"
    imported = imports[0]
    assert imported in tree.body and imported.level == 0 and imported.module == "elspeth.web.composer.prompt_guard", (
        "guard refusal import changed"
    )
    assert any(alias.name == "PromptGuardRefused" and alias.asname is None for alias in imported.names), "guard refusal alias changed"
    assert not _advisor_bindings(tree, "isinstance"), "nominal guard builtin was replaced"
    receiver_bindings = list(_assignments_to(fn, "first_party_exc"))
    origin = ast.parse("advisor_outcome.original_exc", mode="eval").body
    assert len(receiver_bindings) == 1 and ast.dump(receiver_bindings[0][0]) == ast.dump(origin), "guard refusal receiver origin changed"
    bindings = _advisor_bindings(tree, "first_party_exc")
    assert len(bindings) == 1 and isinstance(bindings[0], ast.Name) and isinstance(bindings[0].ctx, ast.Store), (
        "guard refusal receiver was rebound"
    )
    guard = ast.dump(ast.parse("isinstance(first_party_exc, PromptGuardRefused)", mode="eval").body)
    assert any(
        isinstance(node, ast.If)
        and ast.dump(node.test) == guard
        and any(child is literal for statement in node.body for child in ast.walk(statement))
        for node in ast.walk(fn)
    ), "advisor unpack lacks the actual nominal guard refusal branch"
    _advisor_no_dynamic_payload_replacement(tree)
    owner_tree = _parse(COMPOSER / "prompt_guard.py")
    owners = _advisor_bindings(owner_tree, "PromptGuardRefused")
    assert len(owners) == 1 and isinstance(owners[0], ast.ClassDef) and owners[0] in owner_tree.body, (
        "guard refusal producer class binding changed"
    )
    owner = owners[0]
    assert not owner.decorator_list and not owner.keywords and not owner.type_params, "guard refusal producer class dispatch changed"
    assert len(owner.bases) == 1 and ast.dump(owner.bases[0]) == ast.dump(ast.Name(id="Exception", ctx=ast.Load())), (
        "guard refusal producer base changed"
    )
    assert not _advisor_bindings(owner_tree, "Exception"), "guard refusal producer base builtin was replaced"
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {"__getattribute__", "__getattr__"}
        for node in ast.walk(owner)
    ), "guard refusal producer customizes payload attribute dispatch"
    producers = _advisor_bindings(owner_tree, "to_payload")
    assert len(producers) == 1 and isinstance(producers[0], ast.FunctionDef) and producers[0] in owner.body, (
        "guard refusal producer method binding changed"
    )
    producer = producers[0]
    expected_args = ast.parse("def to_payload(self): pass").body[0]
    assert isinstance(expected_args, ast.FunctionDef)
    assert not producer.decorator_list and not producer.type_params and ast.dump(producer.args) == ast.dump(expected_args.args), (
        "guard refusal producer method dispatch changed"
    )
    _advisor_no_dynamic_payload_replacement(owner_tree)
    returns = [node for node in ast.walk(producer) if isinstance(node, ast.Return)]
    assert returns, "guard refusal producer has no return"
    shapes: list[tuple[str, ...]] = []
    for returned in returns:
        assert isinstance(returned.value, ast.Dict), "guard refusal producer return is not a closed literal"
        shape: list[str] = []
        for key in returned.value.keys:
            assert key is not None, "guard refusal producer return contains an unknown unpack"
            shape.append(_key_of(key, {}, "guard refusal producer"))
        shapes.append(tuple(shape))
    assert all(shape == shapes[0] for shape in shapes), "guard refusal producer return shapes differ"
    return shapes[0]


def _advisor_mapping_literal_keys(literal: ast.Dict, *, fn: ast.AST, tree: ast.Module, name: str) -> tuple[str, ...]:
    keys: list[str] = []
    for key, value in zip(literal.keys, literal.values, strict=True):
        if key is None:
            keys.extend(_advisor_guard_refusal_keys(value, literal=literal, fn=fn, tree=tree))
        else:
            keys.append(_key_of(key, {}, f"{_display(TOOL_BATCH)}:{name}"))
    return tuple(keys)


def test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused() -> None:
    """``request_advisor_hint`` ships a Mapping, not a ToolResult, so no census surface reaches it.

    That is a scope hole this gate cannot close by itself — the keys would need
    a teach-or-fence ruling each — but silence about it is what let it sit at
    zero rows. The payloads are derived from ``run_tool_batch`` (every
    ``_append_tool_outcome(response=<local>)`` whose local is bound to a dict
    literal, which is exactly the Mapping arm ``service.py`` dispatches on) and
    compared to the recorded shapes, so a new advisor payload or a new key on
    one refuses here until it is adjudicated.
    """
    tree = _parse(TOOL_BATCH)
    fn = _function(tree, "run_tool_batch")
    responses = {
        kw.value.id
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and _call_name(node) == "_append_tool_outcome"
        for kw in node.keywords
        if kw.arg == "response" and isinstance(kw.value, ast.Name)
    }
    mappings: dict[str, tuple[str, ...]] = {}
    for name in sorted(responses):
        for rhs, _index, _annotation in _assignments_to(fn, name):
            if not isinstance(rhs, ast.Dict):
                continue  # a ToolResult-carrying local; its envelope is censused
            keys = _advisor_mapping_literal_keys(rhs, fn=fn, tree=tree, name=name)
            assert mappings.setdefault(name, keys) == keys, f"{name}: two dict literals with different keys"
    assert mappings == _ADVISOR_ENVELOPE_PAYLOADS
    # The recorded keys are the literal's, so they are the whole payload only
    # while nothing re-shapes it afterwards. Enumerating from the ASSIGNMENTS
    # alone is what let `|=` past four other walkers (red-team RED2-1); here the
    # same escape would silently widen an envelope no census reaches at all.
    reshaped = {name: _dict_mutations(fn, _aliases_of(fn, name), frozenset()) for name in sorted(mappings)}
    assert not any(reshaped.values()), f"an advisor payload is re-shaped after its literal: {reshaped}"


@pytest.mark.parametrize(
    "mutation_source",
    [
        pytest.param("request_rejection_payload['unexpected'] = True", id="extra-key"),
        pytest.param("request_rejection_payload['request_rejection'] = {}", id="replace-rejection"),
        pytest.param(
            "rejection_alias = request_rejection_payload\nrejection_alias['error'] = 'foreign'",
            id="alias-mutation",
        ),
    ],
)
def test_advisor_request_rejection_mapping_rejects_post_literal_mutation(monkeypatch: pytest.MonkeyPatch, mutation_source: str) -> None:
    test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()
    original = _parse

    def changed_source(path: Path) -> ast.Module:
        tree = original(path)
        if path != TOOL_BATCH:
            return tree
        fn = _function(tree, "run_tool_batch")
        for node in ast.walk(fn):
            if not isinstance(node, ast.If):
                continue
            for index, statement in enumerate(node.orelse):
                if isinstance(statement, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "request_rejection_payload" for target in statement.targets
                ):
                    node.orelse[index + 1 : index + 1] = ast.parse(mutation_source).body
                    return tree
        raise AssertionError("Request-rejection payload literal was not found")

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", changed_source)
    with pytest.raises(AssertionError, match="an advisor payload is re-shaped after its literal"):
        test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()


@pytest.mark.parametrize(
    "defect",
    [
        "foreign-receiver",
        "foreign-method",
        "foreign-import",
        "rebound-class",
        "rebound-receiver",
        "missing-nominal-branch",
        "unknown-unpack",
        "nonliteral-return",
        "extra-return-key",
        "all-returns-extra-key",
        "producer-unpack",
        "alias-mutation",
    ],
)
def test_advisor_mapping_guard_unpack_rejects_changed_producer_and_authority(monkeypatch: pytest.MonkeyPatch, defect: str) -> None:
    test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()
    original = _parse

    def changed_source(path: Path) -> ast.Module:
        tree = original(path)
        if path == TOOL_BATCH:
            fn = _function(tree, "run_tool_batch")
            payload = _initial_dict_assign(fn, "refusal_payload", "guard refusal probe")
            expansion = next(value for key, value in zip(payload.keys, payload.values, strict=True) if key is None)
            assert isinstance(expansion, ast.Call) and isinstance(expansion.func, ast.Attribute)
            if defect == "foreign-receiver":
                expansion.func.value = ast.Name(id="foreign", ctx=ast.Load())
            elif defect == "foreign-method":
                expansion.func.attr = "other_payload"
            elif defect == "foreign-import":
                imported = next(
                    node for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "elspeth.web.composer.prompt_guard"
                )
                imported.module = "elspeth.web.composer.protocol"
            elif defect == "rebound-class":
                tree.body.extend(ast.parse("PromptGuardRefused = ForeignRefusal").body)
            elif defect == "rebound-receiver":
                fn.body.extend(ast.parse("first_party_exc = foreign").body)
            elif defect == "missing-nominal-branch":
                guarded = next(
                    node
                    for node in ast.walk(fn)
                    if isinstance(node, ast.If) and ast.unparse(node.test) == "isinstance(first_party_exc, PromptGuardRefused)"
                )
                guarded.test = ast.Constant(value=True)
            elif defect == "unknown-unpack":
                payload.values[payload.keys.index(None)] = ast.Name(id="unowned_payload", ctx=ast.Load())
            elif defect == "alias-mutation":
                fn.body.extend(ast.parse("alias = refusal_payload\nalias['unexpected_refusal_key'] = True").body)
        elif path == COMPOSER / "prompt_guard.py":
            producer = _function(tree, "to_payload", in_class="PromptGuardRefused")
            returns = [node for node in ast.walk(producer) if isinstance(node, ast.Return)]
            assert returns and all(isinstance(node.value, ast.Dict) for node in returns)
            if defect == "nonliteral-return":
                returns[0].value = ast.Name(id="unowned_payload", ctx=ast.Load())
            elif defect in ("extra-return-key", "all-returns-extra-key", "producer-unpack"):
                selected = returns if defect == "all-returns-extra-key" else returns[:1]
                for returned in selected:
                    assert isinstance(returned.value, ast.Dict)
                    returned.value.keys.append(None if defect == "producer-unpack" else ast.Constant(value="unexpected_refusal_key"))
                    returned.value.values.append(
                        ast.Name(id="unowned_payload", ctx=ast.Load()) if defect == "producer-unpack" else ast.Constant(value=True)
                    )
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", changed_source)
    with pytest.raises(AssertionError):
        test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()


@pytest.mark.parametrize(
    ("location", "replacement"),
    [
        ("tool-module", "import json as PromptGuardRefused"),
        ("relative-import", ""),
        ("tool-module", "from foreign_refusals import *"),
        ("tool-module", "match Exception:\n    case PromptGuardRefused: pass"),
        ("tool-module", "match []:\n    case [*PromptGuardRefused]: pass"),
        ("tool-module", "match {}:\n    case {**PromptGuardRefused}: pass"),
        ("tool-module", "try: pass\nexcept Exception as PromptGuardRefused: pass"),
        ("tool-module", "def closure(PromptGuardRefused): pass"),
        ("tool-module", "isinstance = foreign"),
        ("branch", "import json as first_party_exc"),
        ("branch", "from foreign_refusals import refusal as first_party_exc"),
        ("branch", "match Exception:\n    case first_party_exc: pass"),
        ("branch", "match []:\n    case [*first_party_exc]: pass"),
        ("branch", "match {}:\n    case {**first_party_exc}: pass"),
        ("branch", "try: pass\nexcept Exception as first_party_exc: pass"),
        ("branch", "def closure(first_party_exc): pass"),
        ("branch", "def first_party_exc(): pass"),
        ("branch", "del first_party_exc"),
        ("branch", "(first_party_exc := foreign)"),
        ("branch", "first_party_exc.to_payload = foreign"),
        ("branch", "first_party_exc.__class__ = ForeignRefusal"),
        ("branch", "setattr(first_party_exc, 'to_payload', foreign)"),
        ("caller-global", "global first_party_exc"),
        ("caller-type-parameter", ""),
        ("producer-module", "PromptGuardRefused = ForeignRefusal"),
        ("producer-module", "import json as PromptGuardRefused"),
        ("producer-module", "match Exception:\n    case PromptGuardRefused: pass"),
        ("producer-module", "try: pass\nexcept Exception as PromptGuardRefused: pass"),
        ("producer-class", "to_payload = foreign"),
        ("producer-class", "import json as to_payload"),
        ("producer-class", "match Exception:\n    case to_payload: pass"),
        ("producer-class", "try: pass\nexcept Exception as to_payload: pass"),
        ("producer-module", "PromptGuardRefused.to_payload = foreign"),
        ("producer-module", "PromptGuardRefused.__bases__ = (ForeignBase,)"),
        ("producer-module", "alias = PromptGuardRefused\nalias.to_payload = foreign"),
        ("producer-module", "setattr(PromptGuardRefused, 'to_payload', foreign)"),
        ("producer-module", "setter = setattr\nsetter(PromptGuardRefused, 'to_payload', foreign)"),
        ("producer-module", "import builtins\nsetter = builtins.setattr\nsetter(PromptGuardRefused, 'to_payload', foreign)"),
        ("producer-module", "PromptGuardRefused.__dict__['to_payload'] = foreign"),
        ("producer-module", "Exception = ForeignBase"),
        ("producer-class", "def __getattribute__(self, name): return foreign"),
        ("producer-decorator", ""),
        ("producer-metaclass", ""),
        ("producer-method-arguments", ""),
        ("producer-type-parameter", ""),
    ],
)
def test_advisor_mapping_guard_unpack_rejects_shadow_bindings(monkeypatch: pytest.MonkeyPatch, location: str, replacement: str) -> None:
    """The real positive must pass before a source binding mutation refuses."""
    test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()
    original = _parse

    def changed_source(path: Path) -> ast.Module:
        tree = original(path)
        if path == TOOL_BATCH:
            fn = _function(tree, "run_tool_batch")
            if location == "tool-module":
                tree.body.extend(ast.parse(replacement).body)
            elif location == "relative-import":
                imported = next(
                    node for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "elspeth.web.composer.prompt_guard"
                )
                imported.level = 1
            elif location == "branch":
                guarded = next(
                    node
                    for node in ast.walk(fn)
                    if isinstance(node, ast.If) and ast.unparse(node.test) == "isinstance(first_party_exc, PromptGuardRefused)"
                )
                guarded.body[0:0] = ast.parse(replacement).body
            elif location == "caller-global":
                fn.body[0:0] = ast.parse(replacement).body
            elif location == "caller-type-parameter":
                fn.type_params.append(ast.TypeVar(name="first_party_exc", bound=None))
        elif path == COMPOSER / "prompt_guard.py":
            owner = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PromptGuardRefused")
            producer = _function(tree, "to_payload", in_class="PromptGuardRefused")
            if location == "producer-module":
                tree.body.extend(ast.parse(replacement).body)
            elif location == "producer-class":
                owner.body.extend(ast.parse(replacement).body)
            elif location == "producer-decorator":
                producer.decorator_list.append(ast.Name(id="property", ctx=ast.Load()))
            elif location == "producer-metaclass":
                owner.keywords.append(ast.keyword(arg="metaclass", value=ast.Name(id="type", ctx=ast.Load())))
            elif location == "producer-method-arguments":
                producer.args.args.append(ast.arg(arg="foreign"))
            elif location == "producer-type-parameter":
                producer.type_params.append(ast.TypeVar(name="Foreign", bound=None))
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", changed_source)
    with pytest.raises(AssertionError):
        test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()


@pytest.mark.parametrize(
    "replacement",
    [
        "from builtins import setattr as setter\nsetter(PromptGuardRefused, 'to_payload', foreign)",
        "from builtins import setattr as setter\nmutate = setter\nmutate(PromptGuardRefused, 'to_payload', foreign)",
        "setter = setattr\nsetter(PromptGuardRefused, 'to_payload', foreign)",
        "import builtins\nsetter = builtins.setattr\nsetter(PromptGuardRefused, 'to_payload', foreign)",
        "from builtins import vars as namespace\nnamespace()['PromptGuardRefused'] = ForeignRefusal",
        "from builtins import vars as namespace\nlookup = namespace\nlookup()['PromptGuardRefused'] = ForeignRefusal",
        "namespace = vars\nnamespace()['PromptGuardRefused'] = ForeignRefusal",
        "import builtins\nnamespace = builtins.vars\nnamespace()['PromptGuardRefused'] = ForeignRefusal",
        "from builtins import __dict__ as namespace\nnamespace['setattr'](PromptGuardRefused, 'to_payload', foreign)",
        "from builtins import globals as namespace\nnamespace()['PromptGuardRefused'] = ForeignRefusal",
        "from builtins import locals as namespace\nnamespace()['PromptGuardRefused'] = ForeignRefusal",
        "from builtins import delattr as erase\nerase(PromptGuardRefused, 'to_payload')",
        'from builtins import exec as execute\nexecute("PromptGuardRefused.to_payload = foreign")',
        "from builtins import eval as evaluate\nevaluate(\"setattr(PromptGuardRefused, 'to_payload', foreign)\")",
    ],
)
def test_advisor_mapping_guard_unpack_rejects_aliased_namespace_primitives(monkeypatch: pytest.MonkeyPatch, replacement: str) -> None:
    """Imported and assignment aliases cannot conceal a forbidden primitive."""
    test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()
    original = _parse

    def changed_source(path: Path) -> ast.Module:
        tree = original(path)
        if path == COMPOSER / "prompt_guard.py":
            tree.body.extend(ast.parse(replacement).body)
        return tree

    monkeypatch.setattr(importlib.import_module(__name__), "_parse", changed_source)
    with pytest.raises(AssertionError):
        test_advisor_mapping_envelopes_are_enumerated_even_though_they_are_not_censused()


# The APPROVAL_REQUIRED proposal payload, in the order run_tool_batch authors it. ``success`` is
# deliberately absent: the envelope's own ``success`` already says it and ``status`` is the
# discriminator a reader keys on (F1 on elspeth-e405ad7cd2).
_PROPOSAL_PAYLOAD_KEYS: tuple[str, ...] = ("status", "proposal_id", "tool_name", "summary", "message")


def test_approval_required_proposal_payload_ships_exactly_its_keys() -> None:
    """Exact-key pin on the proposal payload (red-team R5, mutation RM5; GATE-refute1-2 F-1; verify-gate VG-F1).

    The old teaching reader could not catch ``"success": True`` creeping back into this
    payload: the leaf ``success`` is quoted everywhere the envelope is taught,
    so ``data.success`` counted as taught. This exact structural pin remains
    independent of the ownership reader's refusal.

    The shape is closed STRUCTURALLY rather than by a walker chasing syntax. The
    payload is built inline as the ``data=`` argument of one result constructor,
    by calling the owned ``_ProposalPayload`` TypedDict, and is never bound to a
    name — so there is no local, alias, ``cast`` widening or callee for a store
    to travel through, and ``__post_init__`` freezes the dict before any other
    statement runs. That matters because the previous, name-based pin was
    measurably not closed: an ``Any``-typed callee, an ``Any``-returning helper
    and ``cast(dict[str, str], proposal_payload)["success"] = ...`` each shipped
    a sixth key past mypy (``strict = true`` does not imply
    ``disallow_any_explicit``) AND past every commit-path gate (verify-gate
    VG-F1). None of the three can be written against an expression that has no
    name.

    What the type does: mypy refuses an extra, missing or mistyped key at the
    constructor call (measured — ``Extra key "success" for TypedDict
    "_ProposalPayload"``). What this pin does: holds the CALL's keyword order
    equal to the wire order and to the class's own keys (a TypedDict call is a
    ``dict`` at runtime, so the call site is what orders the wire), and refuses
    any form that would re-open a handle — a re-introduced local, a ``cast``
    around the constructor, a ``{**_ProposalPayload(...)}`` splat, a wrapper
    call — because each of those makes ``data=`` something other than the one
    construction. The ``_dict_mutations`` arm over the RESULT is defence in
    depth and nothing more: ``__post_init__`` deep-freezes ``data`` into a fresh
    ``MappingProxyType``, so ``proposal_result.data[k] = v`` is a runtime
    ``TypeError`` and could not ship even unpinned (verify-gate VG-F2); it is
    kept for a future ``ToolResult`` that stops freezing. Finally the census
    rows for the construction's line must equal the pin, so pin, type, site and
    matrix cannot drift apart.
    """
    tree = _parse(TOOL_BATCH)
    fn = _function(tree, "run_tool_batch")
    site = f"{_display(TOOL_BATCH)}:{fn.lineno}"
    payload_type = tool_batch._ProposalPayload
    assert typing.is_typeddict(payload_type)
    type_name = payload_type.__name__
    mentions = [node for node in ast.walk(fn) if isinstance(node, ast.Name) and node.id == type_name]
    assert len(mentions) == 1, f"{site}: {type_name} is named {len(mentions)} times in run_tool_batch; the payload is built once, inline"
    constructions = [node for node in ast.walk(fn) if isinstance(node, ast.Call) and _call_name(node) == type_name]
    assert len(constructions) == 1, f"{site}: expected exactly one {type_name}(...), got {len(constructions)}"
    construction = constructions[0]
    carried = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and _call_name(node) == "ToolResult" and _data_expr(node) is construction
    ]
    assert len(carried) == 1, f"{site}: the {type_name}(...) call is not itself the data= argument of exactly one ToolResult(...)"
    results = _results_carrying(fn, construction)
    assert results, f"{site}: no local is bound to the ToolResult(...) that carries the payload"
    assert _dict_mutations(fn, frozenset(), results) == [], f"{site}: the proposal payload is re-shaped through the result"
    assert _typed_keys(payload_type, "") == list(_PROPOSAL_PAYLOAD_KEYS)
    keys = list(_typed_call_keys(construction, TOOL_BATCH, "", f"{site}:{construction.lineno}"))
    assert tuple(keys) == _PROPOSAL_PAYLOAD_KEYS
    assert "success" not in keys
    census = [row.key for row in _failure_data_sites() if row.site == f"{_display(TOOL_BATCH)}:{construction.lineno}"]
    assert census == [f"data.{key}" for key in _PROPOSAL_PAYLOAD_KEYS]


# The status fields merged onto the PREVALIDATION_REJECTED payload, in the order run_tool_batch
# authors them. ``success`` is absent for the same reason it is absent from the proposal payload,
# and ``applied_version`` is gone because the result now carries the unapplied state on its
# envelope (SYS-R3-3), leaving ``candidate_version`` as the only fact the envelope lacks.
_PREVALIDATION_REJECTED_KEYS: tuple[str, ...] = ("status", "applied", "candidate_version", "message")


def test_prevalidation_rejected_payload_ships_exactly_its_status_keys() -> None:
    """Exact-key pin on the OTHER payload in ``run_tool_batch`` (red-team RED-R3-2, mutant G6).

    The proposal payload eleven lines below was pinned; this one was not, and
    ``"success": True`` added to its merge SURVIVED the envelope gate and a wide
    kill search of 8665 tests. The census does enumerate the key — but
    the old ``is_taught`` matched a quoted leaf anywhere in the skill, and the
    skill quotes the ENVELOPE's ``success``, so it read the homonym as taught.
    This exact pin remains independent of the ownership reader's refusal.

    Closed the same way as the proposal payload: the merge argument is a call to
    an owned TypedDict, so mypy refuses an extra, missing or mistyped key at the
    constructor — measured, not assumed: ``success=True`` added to that call is
    ``error: Extra key "success" for TypedDict "_PrevalidationRejectedStatus"
    [typeddict-unknown-key]``, mypy exit 1. This pin holds the CALL's keyword
    order equal to the wire order and to the class's own keys. Unlike the
    proposal payload the merge result IS bound to a name (it is seeded from the
    candidate's own ``data``), so the pin also asserts the seed is a bare re-wrap
    and that no store re-shapes the local afterwards — the walker refusals that
    make those readable are ``_failure_data_sites``' owner branch and
    ``_subscript_assign_keys``.

    SCOPE: these are the keys the MERGE adds, not everything ``data`` carries.
    The seed contributes the rejected candidate's own payload (its ``error`` /
    ``error_code``), which is censused at ITS producer, so a reader must not
    take this pin as "``data`` has exactly four keys" — it is "the merge adds
    exactly these four, and never a fifth".
    """
    tree = _parse(TOOL_BATCH)
    fn = _function(tree, "run_tool_batch")
    site = f"{_display(TOOL_BATCH)}:{fn.lineno}"
    payload_type = tool_batch._PrevalidationRejectedStatus
    assert typing.is_typeddict(payload_type)
    type_name = payload_type.__name__
    constructions = [node for node in ast.walk(fn) if isinstance(node, ast.Call) and _call_name(node) == type_name]
    assert len(constructions) == 1, f"{site}: expected exactly one {type_name}(...), got {len(constructions)}"
    construction = constructions[0]
    updates = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "update"
        and node.args
        and node.args[0] is construction
    ]
    assert len(updates) == 1, f"{site}: the {type_name}(...) call is not itself the argument of exactly one .update(...)"
    assert _typed_keys(payload_type, "") == list(_PREVALIDATION_REJECTED_KEYS)
    keys = list(_typed_call_keys(construction, TOOL_BATCH, "", f"{site}:{construction.lineno}"))
    assert tuple(keys) == _PREVALIDATION_REJECTED_KEYS
    assert "success" not in keys, "the envelope's own success already says the call failed"
    assert "applied_version" not in keys, "the envelope's version IS the applied version once nothing is applied"
    census = [row.key for row in _failure_data_sites() if row.site == f"{_display(TOOL_BATCH)}:{updates[0].lineno}"]
    assert census == [f"data.{key}" for key in _PREVALIDATION_REJECTED_KEYS]
    assert _dict_mutations(fn, _aliases_of(fn, "feedback_data"), frozenset()) == [(updates[0].lineno, ".update on feedback_data")], (
        f"{site}: the pinned merge must be the ONLY mutation of the rejection payload or of any alias of it"
    )


def test_prevalidation_rejected_result_states_the_unapplied_envelope_on_every_field() -> None:
    """The rejected result re-states EVERY envelope field that describes a change, not just the state.

    The skill teaches ``version`` as "the state version after the call"; nothing
    was applied, so it must be the pre-call state. Three sibling paths in the
    same function already corrected for the candidate's state
    (``_version_after``, the loop's post-dispatch state update, and
    ``_append_tool_outcome``) — only the wire was left uncorrected, which is
    what made the audit and the tool result disagree in one test (systems seat
    SYS-R3-3).

    ``updated_state`` alone was not enough, and fixing one of four fields is how
    the second defect became legible: ``affected_nodes`` and
    ``prior_validation`` still came from the discarded candidate, so the
    envelope shipped a ``validation_delta`` whose ``resolved_errors`` named the
    two errors the unapplied state still had — measured on a real compose loop,
    next to a ``version`` saying nothing was applied, while the skill tells the
    model to act on the delta and never re-read state to check it (LLM seat
    LLM-R3B-1). Both are now restated: no delta (``to_dict`` emits it only when
    ``prior_validation`` is set) and no touched components. ``validation`` is
    the one field that stays the candidate's — it is the rejection the model
    repairs from, and the skill says so.

    Read from the AST because what is pinned is that the real unapplied
    admission helper restates each field, and that the rejected candidate
    actually goes through it with the refused disposition. The WIRE is pinned by
    ``tests/integration/web/composer/test_freeform_proposal_prevalidation.py::
    test_final_profile_rejection_is_unapplied_audited_and_repairable``, which
    needs a candidate whose version differs and only the harness builds one.
    """
    tree = _parse(TOOL_BATCH)
    fn = _function(tree, "run_tool_batch")
    replaces = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and _call_name(node) == "replace" and any(kw.arg == "data" for kw in node.keywords)
    ]
    assert len(replaces) == 1, "premise: run_tool_batch re-datas exactly one result"
    assert {kw.arg for kw in replaces[0].keywords} == {"data"}
    admissions = [
        node
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and _call_name(node) == "_unapplied_admission" and node.args[0] is replaces[0]
    ]
    assert len(admissions) == 1, "the rejection data must pass through unapplied admission"
    assert isinstance(admissions[0].args[1], ast.Constant) and admissions[0].args[1].value == "refused"
    state_argument = next(kw.value for kw in admissions[0].keywords if kw.arg == "state")
    assert isinstance(state_argument, ast.Name) and state_argument.id == "state"

    helper = _function(tree, "_unapplied_admission")
    normalizations = [node for node in ast.walk(helper) if isinstance(node, ast.Call) and _call_name(node) == "replace"]
    assert len(normalizations) == 1, "unapplied admission must normalize the actual result once"
    restated = {kw.arg: kw.value for kw in normalizations[0].keywords}
    assert set(restated) == {
        "updated_state",
        "validation",
        "runtime_preflight",
        "prior_validation",
        "affected_nodes",
        "applied_component",
        "post_call_hints",
    }, "unapplied admission must restate every change field and preserve standing observations"
    updated = restated["updated_state"]
    assert isinstance(updated, ast.Name) and updated.id == "state", "the envelope's version must be the unapplied state's"
    prior = restated["prior_validation"]
    assert isinstance(prior, ast.Constant) and prior.value is None, (
        "a delta against a state nothing was applied to is a false report of change"
    )
    affected = restated["affected_nodes"]
    assert isinstance(affected, ast.Tuple) and not affected.elts, "nothing was applied, so no component was touched"
    echo = restated["applied_component"]
    assert isinstance(echo, ast.Constant) and echo.value is None, "nothing was applied, so no applied component may be echoed"


@pytest.mark.parametrize("field", ("updated_state", "prior_validation", "affected_nodes", "applied_component"))
def test_unapplied_admission_gate_rejects_a_missing_change_field(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    test_prevalidation_rejected_result_states_the_unapplied_envelope_on_every_field()
    original = _parse

    def omit_change_field(path: Path) -> ast.Module:
        tree = original(path)
        if path == TOOL_BATCH:
            helper = _function(tree, "_unapplied_admission")
            normalization = next(node for node in ast.walk(helper) if isinstance(node, ast.Call) and _call_name(node) == "replace")
            normalization.keywords = [kw for kw in normalization.keywords if kw.arg != field]
        return tree

    monkeypatch.setitem(
        test_prevalidation_rejected_result_states_the_unapplied_envelope_on_every_field.__globals__, "_parse", omit_change_field
    )
    with pytest.raises(AssertionError, match="unapplied admission must restate every change field"):
        test_prevalidation_rejected_result_states_the_unapplied_envelope_on_every_field()


def test_is_taught_requires_the_quoted_form() -> None:
    assert not is_quoted_leaf("affected_nodes", "the affected nodes are listed")
    assert is_quoted_leaf("affected_nodes", "read `affected_nodes` first")
    assert is_quoted_leaf("data.error", "carries 'error' text")


# --- self-tests: the derivation reacts to the tree ------------------------------------------------


def test_gate_derives_a_new_envelope_key_from_the_ast(tmp_path: Path) -> None:
    """A key appended to to_dict must appear in the envelope surface without any list being edited."""
    source = COMMON.read_text(encoding="utf-8")
    marker = "        if self.post_call_hints:\n"
    assert marker in source
    patched = source.replace(marker, '        result["probe_key"] = 1\n' + marker, 1)
    probe = tmp_path / "_common.py"
    probe.write_text(patched, encoding="utf-8")
    tree = ast.parse(patched)
    fn = _function(tree, "to_dict", in_class="ToolResult")
    keys = [k for k, _ in _subscript_assign_keys(fn, "result", "probe", _module_str_constants(tree, COMMON))]
    assert "probe_key" in keys


# --- operator reference ----------------------------------------------------------------------------


def test_operator_reference_names_every_registry_key() -> None:
    """docs/reference/composer-tools.md 'Tool Result Format' is regenerated from the registry, not remembered."""
    text = (REPO_ROOT / "docs" / "reference" / "composer-tools.md").read_text(encoding="utf-8")
    start = text.index("## Tool Result Format")
    end = text.index("\n## ", start + 1)
    section = text[start:end]
    missing = [
        key
        for key in (
            *env.tool_result_keys(data=True),
            *env.TOOL_RESULT_POST_DISPATCH_KEYS,
            *env.VALIDATION_KEYS,
            *env.VALIDATION_DELTA_KEYS,
            *env.APPLIED_COMPONENT_KEYS,
        )
        if f"`{key}`" not in section
    ]
    assert missing == [], f"operator reference does not name: {missing}"


def test_applied_component_echo_typed_dict_keys_equal_the_registry() -> None:
    """The echo's TypedDict, the registry, and the ``echo[...] =`` sites are one vocabulary (mutation M8)."""
    assert tuple(typing.get_type_hints(common.AppliedComponentEcho)) == env.APPLIED_COMPONENT_KEYS
