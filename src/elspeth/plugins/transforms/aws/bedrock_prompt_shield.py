"""Bedrock Guardrail prompt-attack shield."""

from __future__ import annotations

from typing import Any

from elspeth.contracts import Determinism
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, ControlRole, PluginCapability, WebConfigAuthority
from elspeth.plugins.transforms.aws._guardrail_transform import BedrockGuardrailTransformBase, BedrockGuardrailTransformConfig
from elspeth.plugins.transforms.aws.guardrails_client import PROMPT_ATTACK_FILTERS, GuardrailSource


class AWSBedrockPromptShieldConfig(BedrockGuardrailTransformConfig):
    """Explicit CLI configuration for the prompt shield."""


class AWSBedrockPromptShield(BedrockGuardrailTransformBase):
    """Block prompt attacks identified by an operator-owned Guardrail."""

    name = "aws_bedrock_prompt_shield"
    declares_all_new_fields = True
    determinism = Determinism.EXTERNAL_CALL
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    policy_capabilities = frozenset(
        {
            CapabilityDeclaration(
                PluginCapability.PROMPT_SHIELD,
                ControlRole.INPUT,
                blocks_positive_detection=True,
            )
        }
    )
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:9444637c877d6a73"
    config_model = AWSBedrockPromptShieldConfig
    _required_filters = PROMPT_ATTACK_FILTERS
    _detected_reason = "prompt_injection_detected"
    _probe_field = "bedrock_prompt_shield_probe_text"
    capability_tags: tuple[str, ...] = ("aws", "bedrock", "prompt-shield")

    usage_when_to_use = (
        "Use as a pre-LLM prompt attack control for untrusted prompt fields. Web-authored nodes select "
        "an opaque operator profile; the operator binding uses the default AWS credential chain. Long text is checked in "
        "overlapping parts."
    )
    usage_when_not_to_use = (
        "Not for image bytes or post-LLM harmful content moderation. Extract document text first and shield that text before "
        "a model step; use aws_bedrock_content_safety with source: OUTPUT for the output-control role."
    )
    example_use = (
        "transform:\n"
        "  plugin: aws_bedrock_prompt_shield\n"
        "  options:\n"
        "    profile: approved-input-guardrail\n"
        "    fields: [prompt]\n"
        "    schema: {mode: observed}"
    )

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = AWSBedrockPromptShieldConfig.from_dict(config, plugin_name=self.name)
        super().__init__(config, cfg, "AWSBedrockPromptShield")

    @property
    def _guardrail_source(self) -> GuardrailSource:
        return "INPUT"

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Block prompt attacks using an operator-approved Bedrock Guardrail profile.",
                composer_hints=(
                    ComposerHint("Select only an opaque operator profile in web-authored pipelines.", requires_tools=frozenset()),
                    ComposerHint("List every untrusted prompt field that must be checked before an LLM call.", requires_tools=frozenset()),
                    ComposerHint("Long text is checked in overlapping parts, and every part must pass.", requires_tools=frozenset()),
                    ComposerHint(
                        "This control reads text fields only, not image bytes. Extract document text first and shield that text before the model step.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Name every row field each LLM prompt reads in required_input_fields, and put the same fields into the prompt shield directly before it.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "If one shield cannot name every field at once, use consecutive prompt shield steps directly before the model.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint("Both detect-only positives and Guardrail interventions are blocked.", requires_tools=frozenset()),
                ),
            )
        return None
