"""Structured refusal at Web and Composer credential-material boundaries."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict

from pydantic import JsonValue

from elspeth.contracts.composer_llm_audit import AdmittedThinkingArtifact, ReasoningWithhold
from elspeth.contracts.credential_material import (
    DEFAULT_CREDENTIAL_TRAVERSAL_POLICY,
    CredentialMaterialFinding,
    CredentialTraversalPolicy,
    credential_refusal_copy,
    exact_env_ref_names,
    find_credential_material,
)
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.bounded_json import (
    JSON_MAX_TOTAL_UTF8_BYTES,
    PROVIDER_ARTIFACT_UNAVAILABLE,
    require_bounded_depth,
)
from elspeth.web.composer.protocol import ComposerAdmissionRefused
from elspeth.web.composer.recorded_call import secret_option_literals
from elspeth.web.credential_scan import CredentialScanSurface, scan_best_effort
from elspeth.web.secrets.ref_policy import plugin_secret_config_paths

if TYPE_CHECKING:
    from elspeth.contracts.composer_state import CompositionJsonObject
    from elspeth.web.composer._compose_loop_carriers import _AdmittedLLMProviderMetadata
    from elspeth.web.composer.state import CompositionState

_OUT_OF_SCOPE_DATA_PLANE_CONTENT = "<data-plane-content>"
_MALFORMED_TOOL_WIRE = object()
_MODEL_OUTPUT_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "composer_provider_response",
        "composer_planner_response",
        "composer_advisor_response",
        "composer_provider_thinking",
        "composer_tool_arguments",
        "composer_tool_batch",
        "composer_recovery_reply",
    }
)
_STOPPED_BEFORE_MODEL_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "composer_prompt_guard_request",
        "web_fork_message_ingress",
        "web_message_ingress",
    }
)
_FILE_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "blob_filename",
        "composer_blob_content",
        "composer_read_attachment",
        "composer_source_inspection",
        "composer_yaml_import",
        "prompt_file_text",
    }
)
_STORED_HISTORY_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "advisor_historical_read_recovery",
        "composer_library_fork_state",
        "composer_provider_request",
    }
)
_TOOL_CALL_SURFACES: Final[frozenset[str]] = frozenset({"composer_mcp_tool_arguments"})
_MESSAGE_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "composer_prompt_guard_request",
        "web_fork_message_ingress",
        "web_message_ingress",
    }
)


def _credential_text_place(surface: str) -> Literal["message", "file", "tool_call", "stored_history", "content"]:
    if surface in _MESSAGE_SURFACES:
        return "message"
    if surface in _FILE_SURFACES:
        return "file"
    if surface in _TOOL_CALL_SURFACES:
        return "tool_call"
    if surface in _STORED_HISTORY_SURFACES:
        return "stored_history"
    return "content"


class CredentialMaterialRefusalPayload(TypedDict):
    """Stable, candidate-free response and audit evidence."""

    error_type: str
    failure_code: str
    detail: str
    category: str
    surface: str
    detector_version: str
    cause: NotRequired[Literal["current_tool_loop_thinking_credential"]]


class CredentialMaterialRefused(ComposerAdmissionRefused):
    """In-scope control content contained recognized credential material."""

    def __init__(self, *, surface: str, finding: CredentialMaterialFinding) -> None:
        self.surface = surface
        self.finding = finding
        # Who wrote the refused content: the model, or the user and their
        # pipeline. The detail and every per-cause message follow this one flag.
        self.from_model_output = surface in _MODEL_OUTPUT_SURFACES
        self.copy = credential_refusal_copy(
            finding,
            author="model" if self.from_model_output else "user",
            stopped_before_model=surface in _STOPPED_BEFORE_MODEL_SURFACES,
            place=_credential_text_place(surface),
        )
        self.detail = self.copy.detail
        self.provider_metadata: _AdmittedLLMProviderMetadata | None = None
        super().__init__(self.detail)

    @property
    def progress_headline(self) -> str:
        return self.copy.headline

    @property
    def progress_next_step(self) -> str:
        return self.copy.next_step

    def to_payload(self) -> CredentialMaterialRefusalPayload:
        return {
            "error_type": "credential_material_rejected",
            "failure_code": "credential_material_rejected",
            "detail": self.detail,
            "category": self.finding.category,
            "surface": self.surface,
            "detector_version": self.finding.detector_version,
        }


class CurrentToolLoopThinkingRefused(CredentialMaterialRefused):
    """Native replay cannot omit or modify thinking within a provider turn."""

    def __init__(self, *, finding: CredentialMaterialFinding) -> None:
        super().__init__(surface="composer_provider_thinking", finding=finding)

    def to_payload(self) -> CredentialMaterialRefusalPayload:
        payload = super().to_payload()
        payload["cause"] = "current_tool_loop_thinking_credential"
        return payload


def require_no_credential_material_in_native_thinking(blocks: Sequence[Mapping[str, str]]) -> None:
    """Scan readable native thinking only; opaque replay bytes are not text."""
    for block in blocks:
        if block["type"] == "redacted_thinking":
            continue
        text = block["thinking"]
        # The same finding either withholds the block or, when replay needs it
        # whole, refuses the turn.
        policy = CredentialTraversalPolicy(declared_credential_paths=(), max_string_bytes=len(text.encode("utf-8")))
        finding = find_credential_material(text, policy)
        if finding is not None:
            raise CurrentToolLoopThinkingRefused(finding=finding)


def require_no_credential_material(
    value: Any,
    declared_credential_paths: Collection[tuple[str, ...]],
    *,
    surface: CredentialScanSurface,
    env_ref_names: Collection[str] = frozenset(),
    max_string_bytes: int = 262_144,
) -> None:
    """Refuse one control-plane value that matches a known credential pattern, before side effects."""
    finding = scan_best_effort(
        value,
        surface=surface,
        policy=CredentialTraversalPolicy(
            env_ref_names=env_ref_names,
            declared_credential_paths=declared_credential_paths,
            max_string_bytes=max_string_bytes,
        ),
    )
    if finding is not None:
        raise CredentialMaterialRefused(surface=surface, finding=finding)


@dataclass(frozen=True, slots=True)
class ReasoningScrubOutcome:
    """Retained reasoning and value-free evidence, applied before release."""

    reasoning_content: str | None
    reasoning_details: Any | None
    thinking_blocks: AdmittedThinkingArtifact
    withholds: tuple[ReasoningWithhold, ...]

    def apply(self, metadata: _AdmittedLLMProviderMetadata) -> _AdmittedLLMProviderMetadata:
        return replace(
            metadata,
            reasoning_content=self.reasoning_content,
            reasoning_details=self.reasoning_details,
            thinking_blocks=self.thinking_blocks,
            reasoning_withholds=metadata.reasoning_withholds + self.withholds,
        )


def _readable_reasoning_details(value: Any) -> Any:
    """Omit only opaque encrypted data from the bounded detector projection."""
    if isinstance(value, (list, tuple)):
        return [
            {key: item_value for key, item_value in item.items() if key != "data"}
            if isinstance(item, Mapping) and item.get("type") == "reasoning.encrypted"
            else item
            for item in value
        ]
    return value


def require_no_credential_material_in_llm_metadata(
    *,
    content: str | None,
    tool_calls: Sequence[tuple[str, str]],
    reasoning_content: str | None,
    reasoning_details: Any | None,
    thinking_blocks: AdmittedThinkingArtifact,
    model_returned: str | None,
    provider_request_id: str | None,
    finish_reason: str | None,
    provider_served: str | None,
    surface: CredentialScanSurface,
    thinking_replay_required: bool | None = None,
) -> ReasoningScrubOutcome:
    """Refuse control output; withhold credential-shaped diagnostic reasoning."""
    withholds: list[ReasoningWithhold] = []
    unavailable_native = type(thinking_blocks) is str and thinking_blocks == PROVIDER_ARTIFACT_UNAVAILABLE
    if thinking_blocks is not None and not unavailable_native:
        from elspeth.web.composer.provider_thinking import native_thinking_blocks

        # Readable native thinking is scanned whole under its closed grammar.
        # Opaque replay fields are excluded from credential-text inspection.
        # The value-free unavailable diagnostic can be audited, but the native
        # replay parser still refuses it as an incomplete block list.
        try:
            native_thinking_blocks(thinking_blocks)
        except CurrentToolLoopThinkingRefused as exc:
            if thinking_replay_required if thinking_replay_required is not None else bool(tool_calls):
                raise
            thinking_blocks = None
            withholds.append(ReasoningWithhold(surface, exc.finding.category, exc.finding.detector_version, "thinking_blocks"))
    require_no_credential_material(
        {
            "content": content,
            "tool_calls": [{"id": call_id, "name": name} for call_id, name in tool_calls],
            "model_returned": model_returned,
            "provider_request_id": provider_request_id,
            "finish_reason": finish_reason,
            "provider_served": provider_served,
        },
        (),
        surface=surface,
    )
    content_finding = find_credential_material(reasoning_content, DEFAULT_CREDENTIAL_TRAVERSAL_POLICY)
    if content_finding is not None:
        reasoning_content = None
        withholds.append(ReasoningWithhold(surface, content_finding.category, content_finding.detector_version, "reasoning_content"))
    details_finding = find_credential_material(_readable_reasoning_details(reasoning_details), DEFAULT_CREDENTIAL_TRAVERSAL_POLICY)
    if details_finding is not None:
        reasoning_details = None
        withholds.append(ReasoningWithhold(surface, details_finding.category, details_finding.detector_version, "reasoning_details"))
    return ReasoningScrubOutcome(reasoning_content, reasoning_details, thinking_blocks, tuple(withholds))


def credential_material_tool_arguments_projection(tool_name: str, arguments: Any) -> Any:
    """Project data-plane blob bodies out of a tool admission scan.

    Blob bytes remain governed by the data-plane policy. Their surrounding
    control metadata stays visible to the detector, and the original
    arguments are never mutated.
    """
    if type(arguments) is not dict:
        return arguments
    projected = dict(arguments)
    if tool_name == "change_substring":
        return _change_substring_credential_projection(projected)
    if tool_name == "wire_secret_ref" and "option_key" in projected:
        projected["structural_option_name"] = projected.pop("option_key")
        return projected
    if tool_name in {"create_blob", "update_blob"} and "content" in projected:
        projected["content"] = _OUT_OF_SCOPE_DATA_PLANE_CONTENT
        return projected
    if tool_name not in {"set_pipeline", "emit_pipeline_proposal"}:
        return projected

    def project_source(value: Any) -> Any:
        if type(value) is not dict:
            return value
        source = dict(value)
        inline_blob = source["inline_blob"] if "inline_blob" in source else None
        if type(inline_blob) is dict:
            projected_blob = dict(inline_blob)
            if "content" in projected_blob:
                projected_blob["content"] = _OUT_OF_SCOPE_DATA_PLANE_CONTENT
            source["inline_blob"] = projected_blob
        return source

    def project_pipeline(value: Any) -> Any:
        if type(value) is not dict:
            return value
        pipeline = dict(value)
        if "source" in pipeline:
            pipeline["source"] = project_source(pipeline["source"])
        if "sources" in pipeline and type(pipeline["sources"]) is dict:
            pipeline["sources"] = {name: project_source(source) for name, source in pipeline["sources"].items()}
        return pipeline

    if "pipeline" in projected:
        projected["pipeline"] = project_pipeline(projected["pipeline"])
    else:
        projected = project_pipeline(projected)
    return projected


def _change_substring_credential_projection(arguments: CompositionJsonObject) -> CompositionJsonObject:
    """Hide only a valid edit's old text while every replacement and control remains scanned."""
    expected_keys = {"target", "expected_sha256", "expected_state_id", "edits"}
    if not set(arguments).issubset(expected_keys) or not {"target", "expected_sha256", "edits"}.issubset(arguments):
        return arguments
    target = arguments["target"]
    expected_sha256 = arguments["expected_sha256"]
    expected_state_id = arguments.get("expected_state_id")
    edits = arguments["edits"]
    if type(target) is not dict or type(expected_sha256) is not str or not (expected_state_id is None or type(expected_state_id) is str):
        return arguments
    kind = target.get("kind")
    if kind == "node_option":
        if (
            set(target) != {"kind", "node_id", "option"}
            or type(target.get("node_id")) is not str
            or target.get("option") not in {"prompt_template", "system_prompt"}
        ):
            return arguments
    elif kind == "prompt_part":
        part_index = target.get("part_index")
        if (
            set(target) != {"kind", "node_id", "part_index"}
            or type(target.get("node_id")) is not str
            or type(part_index) is not int
            or part_index < 0
        ):
            return arguments
    else:
        return arguments
    if type(edits) is not list or not 1 <= len(edits) <= 32:
        return arguments
    projected_edits: list[JsonValue] = []
    for edit in edits:
        if (
            type(edit) is not dict
            or not set(edit).issubset({"old", "replacement", "replace_all"})
            or not {"old", "replacement"}.issubset(edit)
        ):
            return arguments
        if type(edit["old"]) is not str or type(edit["replacement"]) is not str or type(edit.get("replace_all", False)) is not bool:
            return arguments
        projected_edits.append(edit | {"old": "<text-to-replace>"})
    return arguments | {"edits": projected_edits}


def require_no_credential_material_for_tool(
    tool_name: str,
    arguments: Any,
    *,
    surface: CredentialScanSurface,
) -> None:
    """Apply the control-plane detector to one semantic tool invocation.

    A secret option of a plugin holds a reference, never a literal. Only exact
    places declared by the tool and selected plugin schemas count.
    """
    arguments = deep_thaw(arguments) if type(arguments) is MappingProxyType else arguments
    require_no_credential_material(
        credential_material_tool_arguments_projection(tool_name, arguments),
        (),
        surface=surface,
    )
    for name, value in secret_option_literals(tool_name, arguments):
        require_no_credential_material(
            {name: value},
            ((name,),),
            surface=surface,
            env_ref_names=exact_env_ref_names(value),
        )


def require_no_credential_material_in_tool_wire(
    tool_name: str,
    raw_arguments: Any,
    *,
    surface: CredentialScanSurface,
) -> None:
    """Scan one provider tool-argument wire value before audit or dispatch.

    Valid JSON is decoded before scanning so JSON escapes cannot hide a
    credential. Malformed bounded text is scanned as text. Oversized wire
    values are left to the established JSON boundary, which rejects them
    without persisting or echoing their bytes.
    """
    if type(raw_arguments) is not str:
        return
    raw_size = len(raw_arguments.encode("utf-8", errors="replace"))
    if raw_size > JSON_MAX_TOTAL_UTF8_BYTES:
        return
    repeated: list[tuple[str, JsonValue]] = []
    decoded = _decode_bounded_tool_wire(raw_arguments, repeated)
    if decoded is _MALFORMED_TOOL_WIRE:
        require_no_credential_material(
            raw_arguments,
            (),
            surface=surface,
            max_string_bytes=JSON_MAX_TOTAL_UTF8_BYTES,
        )
        return
    require_no_credential_material_for_tool(tool_name, decoded, surface=surface)
    for name, earlier in repeated:
        require_no_credential_material({name: earlier}, (), surface=surface)


def _decode_bounded_tool_wire(raw_arguments: str, repeated: list[tuple[str, JsonValue]]) -> Any:
    """Return a decoded value or an explicit malformed-wire sentinel.

    An object that repeats a member name keeps the last of them; each earlier
    one is added to ``repeated`` with its name.
    """

    def last_members(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        members: dict[str, JsonValue] = {}
        for name, value in pairs:
            if name in members:
                repeated.append((name, members[name]))
            members[name] = value
        return members

    try:
        decoded = json.loads(raw_arguments, object_pairs_hook=last_members)
        require_bounded_depth(decoded, label="composer tool arguments")
        return decoded
    except (ValueError, RecursionError, TypeError):
        return _MALFORMED_TOOL_WIRE


def require_no_credential_material_in_state(
    state: CompositionState,
    *,
    surface: CredentialScanSurface,
    env_ref_names: Collection[str] = frozenset(),
) -> None:
    """Reject recognized formats and exact selected-plugin credential paths in one owned state."""
    serialized = state.to_dict()
    require_no_credential_material(
        credential_material_tool_arguments_projection("set_pipeline", serialized),
        (),
        surface=surface,
        env_ref_names=env_ref_names,
    )
    for source in state.sources.values():
        require_no_credential_material(
            source.options,
            plugin_secret_config_paths("source", source.plugin),
            surface=surface,
            env_ref_names=env_ref_names,
        )
    for node in state.nodes:
        if node.plugin is None:
            continue
        require_no_credential_material(
            node.options,
            plugin_secret_config_paths("transform", node.plugin),
            surface=surface,
            env_ref_names=env_ref_names,
        )
    for output in state.outputs:
        require_no_credential_material(
            output.options,
            plugin_secret_config_paths("sink", output.plugin),
            surface=surface,
            env_ref_names=env_ref_names,
        )
