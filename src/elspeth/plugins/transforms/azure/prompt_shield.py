"""Azure Prompt Shield transform for jailbreak and prompt injection detection.

Uses Azure's Prompt Shield API to detect:
- User prompt attacks (jailbreak attempts in the user's message)
- Document attacks (prompt injection in documents/context)

Unlike Content Safety, Prompt Shield is binary detection — no thresholds.
Either an attack is detected or it isn't.

Uses BaseAzureSafetyTransform for shared batch infrastructure.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypedDict

import httpx
from pydantic import Field, field_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.malformed_response import MalformedResponseReason
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_capabilities import (
    CapabilityDeclaration,
    ControlRole,
    PluginCapability,
    WebConfigAuthority,
)
from elspeth.plugins.infrastructure.clients.http import ResponseClassifier, ResponseParse
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.sample_connection_options import require_deployment_connection_value
from elspeth.plugins.transforms.azure.base import (
    BaseAzureSafetyConfig,
    BaseAzureSafetyTransform,
)
from elspeth.plugins.transforms.azure.errors import MalformedResponseError

_EXAMPLE_ENDPOINT = "https://catalogue-safety.cognitiveservices.azure.com"
SAMPLE_CONNECTION_VALUES = frozenset({_EXAMPLE_ENDPOINT})


class AzurePromptShieldConfig(BaseAzureSafetyConfig):
    """Configuration for Azure Prompt Shield transform.

    Requires:
        endpoint: Azure Content Safety endpoint URL
        api_key: Azure Content Safety API key
        fields: Field name(s) to analyze, or 'all' for all text in the row,
            including keys and text inside objects and lists. Longer text is
            checked in overlapping parts, and every part must pass.
        schema: Schema configuration

    Optional:
        analysis_type: Which analysis to run (default "both")
            - "both": Analyze as both user prompt and document (double cost)
            - "user_prompt": Only check for user prompt attacks (jailbreak)
            - "document": Only check for document attacks (prompt injection)
        max_capacity_retry_seconds: Timeout for capacity error retries (default 3600)
        batch_wait_timeout_seconds: Timeout for receiving a completed row result (default 3600)

    Use the endpoint the user supplied for this deployment or ask for it.
    """

    # Analysis type control — avoids double API cost when only one analysis is needed
    analysis_type: str = Field(
        "both",
        pattern=r"^(both|user_prompt|document)$",
        description="Which analysis to run: 'both', 'user_prompt', or 'document'",
    )

    @field_validator("endpoint")
    @classmethod
    def require_deployment_endpoint(cls, value: str) -> str:
        return require_deployment_connection_value(value, field_name="endpoint", samples=SAMPLE_CONNECTION_VALUES)


class _PromptShieldProbeRequestBody(TypedDict):
    userPrompt: str
    documents: list[str]


class _PromptShieldProbeUserAnalysis(TypedDict):
    attackDetected: bool


class _PromptShieldProbeDocumentAnalysis(TypedDict):
    attackDetected: bool


class _PromptShieldProbeResponseBody(TypedDict):
    userPromptAnalysis: _PromptShieldProbeUserAnalysis
    documentsAnalysis: list[_PromptShieldProbeDocumentAnalysis]


class AzurePromptShield(BaseAzureSafetyTransform):
    """Detect jailbreak attempts and prompt injection using Azure Prompt Shield.

    Analyzes text against Azure's Prompt Shield API which detects:
    - User prompt attacks: Direct jailbreak attempts in the user's message
    - Document attacks: Prompt injection hidden in documents or context

    Returns error result if any attack is detected (binary, no thresholds).

    Uses BaseAzureSafetyTransform for row-level pipelining: multiple rows
    can be in flight concurrently with FIFO output ordering.
    """

    name = "azure_prompt_shield"
    declares_all_new_fields = True
    web_config_authority = WebConfigAuthority.USER_CONFIGURABLE_WITH_POLICY
    policy_capabilities = frozenset(
        {
            CapabilityDeclaration(
                PluginCapability.PROMPT_SHIELD,
                ControlRole.INPUT,
                blocks_positive_detection=True,
            )
        }
    )

    @classmethod
    def is_effective_blocking_control(
        cls,
        *,
        capability: PluginCapability,
        role: ControlRole,
        options: Mapping[str, object],
    ) -> bool:
        if not super().is_effective_blocking_control(capability=capability, role=role, options=options):
            return False
        # A required PROMPT_SHIELD input control covers both attack classes, so
        # only a shield running both analyses earns credit: user_prompt alone never
        # runs indirect-injection detection and document alone never runs the
        # direct-jailbreak classifier. An omitted key takes the config default.
        if "analysis_type" not in options:
            default_analysis_type: object = AzurePromptShieldConfig.model_fields["analysis_type"].default
            return default_analysis_type == "both"
        return options["analysis_type"] == "both"

    determinism = Determinism.EXTERNAL_CALL
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:33da24ca30fb4049"
    config_model = AzurePromptShieldConfig
    passes_through_input = True
    capability_tags: tuple[str, ...] = ("azure", "prompt-shield", "security")

    usage_when_to_use = (
        "Use as a pre-LLM jailbreak and prompt injection control. Select user_prompt for direct user "
        "text, document for retrieved context, or both when the same fields need both analyses. Long text is checked "
        "in overlapping parts."
    )
    usage_when_not_to_use = (
        "Not for image bytes or harmful-content moderation after generation. Extract document text first and shield that text "
        "before a model step; use azure_content_safety for category threshold enforcement. Avoid both when one analysis type is "
        "sufficient: each request part sends one audited HTTP call carrying two analyses and may incur both analysis costs."
    )
    example_use = (
        "transform:\n"
        "  plugin: azure_prompt_shield\n"
        "  options:\n"
        f"    endpoint: {_EXAMPLE_ENDPOINT}\n"
        "    api_key: {secret_ref: AZURE_CONTENT_SAFETY_KEY}\n"
        "    fields: [retrieved_context]\n"
        "    analysis_type: document\n"
        "    schema: {mode: observed}"
    )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Uses Azure Prompt Shield to detect jailbreak and prompt-injection attacks.",
                composer_hints=(
                    ComposerHint(
                        "Choose analysis_type deliberately: both sends one audited HTTP call carrying two analyses for each "
                        "request part and may incur both analysis costs.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use user_prompt for direct user text; use document for retrieved context or untrusted documents.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Set fields to the string fields to inspect, or 'all' to inspect all text in the row, including "
                        "keys and text inside objects and lists. Longer text is checked in overlapping parts, and every part must pass.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "This control reads text fields only, not image bytes. Extract document text first and shield that text before the model step.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Name every row field each LLM prompt reads in required_input_fields, and put the same fields into the prompt shield directly before it. "
                        "This shield accepts fields: 'all' and can use that instead.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Detected attacks return errors; route on_error to quarantine or security review.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "Malformed Azure responses fail closed instead of passing suspicious content through.", requires_tools=frozenset()
                    ),
                ),
            )
        return None

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 forward invariant."""
        return {
            "endpoint": "https://test.cognitiveservices.azure.com",
            "api_key": "test-key",
            "fields": ["prompt_shield_probe_text"],
            "schema": {"mode": "observed"},
        }

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = AzurePromptShieldConfig.from_dict(config, plugin_name=self.name)
        super().__init__(config, cfg, "AzurePromptShieldSchema")
        self._analysis_type = cfg.analysis_type

    def forward_invariant_probe_rows(self, probe: Any) -> list[Any]:
        """Inject a deterministic safe prompt field for invariant probing."""
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name="prompt_shield_probe_text",
                value="safe prompt",
            )
        ]

    def execute_forward_invariant_probe(
        self,
        probe_rows: list[Any],
        ctx: Any,
    ) -> TransformResult:
        """Exercise the real single-row validation path with a local fake client."""

        class _ProbeClient:
            def post(
                self,
                url: str,
                *,
                response_classifier: ResponseClassifier,
                json: _PromptShieldProbeRequestBody,
            ) -> httpx.Response:
                del json, response_classifier
                body: _PromptShieldProbeResponseBody = {
                    "userPromptAnalysis": {"attackDetected": False},
                    "documentsAnalysis": [{"attackDetected": False}],
                }
                return httpx.Response(200, json=body, request=httpx.Request("POST", url))

            def close(self) -> None:
                return None

        return self._execute_forward_invariant_probe_with_client(
            probe_rows,
            ctx,
            client=_ProbeClient(),
        )

    def _analyze_field(
        self,
        value: str,
        field_name: str,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
    ) -> TransformResult | None:
        """Analyze field via Prompt Shield API for attack detection."""
        analysis = self._analyze_prompt(value, state_id, token_id=token_id, ctx=ctx)

        if analysis["user_prompt_attack"] or analysis["document_attack"]:
            return TransformResult.error(
                {
                    "reason": "prompt_injection_detected",
                    "field": field_name,
                    "attacks": analysis,
                },
                retryable=False,
            )
        return None

    def _analyze_prompt(
        self,
        text: str,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
    ) -> dict[str, bool]:
        """Call Azure Prompt Shield API.

        Returns dict with:
            user_prompt_attack: True if jailbreak detected in user prompt
            document_attack: True if prompt injection detected in any document

        Uses AuditedHTTPClient for automatic audit recording and telemetry emission.
        Respects self._analysis_type to avoid double API cost when only one
        analysis path is needed.
        """
        http_client = self._get_http_client(state_id, token_id=token_id, ctx=ctx)

        url = f"{self._endpoint}/contentsafety/text:shieldPrompt?api-version={self.API_VERSION}"

        # Build request body based on analysis_type to avoid double cost.
        # "both" (default): text analyzed as both user prompt and document
        # "user_prompt": only user prompt analysis (empty documents list)
        # "document": only document analysis (empty user prompt)
        if self._analysis_type == "user_prompt":
            request_body = {"userPrompt": text, "documents": []}
        elif self._analysis_type == "document":
            request_body = {"userPrompt": "", "documents": [text]}
        else:
            request_body = {"userPrompt": text, "documents": [text]}

        parse = ResponseParse(self._parse_analysis)
        response = http_client.post(url, json=request_body, response_classifier=parse.classify)
        response.raise_for_status()
        return parse(response)

    def _parse_analysis(self, response: httpx.Response) -> dict[str, bool]:
        data = self._parse_external_json_response(response, label="Prompt Shield response")

        # Tier 3 boundary: validate top-level response structure first
        if not isinstance(data, dict):
            raise MalformedResponseError(
                f"Response must be dict, got {type(data).__name__}", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
            )

        user_attack = False
        doc_attack = False

        # Validate and extract user prompt analysis (skip if analysis_type="document")
        if self._analysis_type != "document":
            try:
                user_prompt_analysis = data["userPromptAnalysis"]
            except KeyError as exc:
                raise MalformedResponseError(
                    "Response missing required key 'userPromptAnalysis'", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
                ) from exc
            if not isinstance(user_prompt_analysis, dict):
                raise MalformedResponseError(
                    f"userPromptAnalysis must be dict, got {type(user_prompt_analysis).__name__}",
                    reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE,
                )

            try:
                detected = user_prompt_analysis["attackDetected"]
            except KeyError as exc:
                raise MalformedResponseError(
                    "userPromptAnalysis missing required key 'attackDetected'", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
                ) from exc
            if not isinstance(detected, bool):
                raise MalformedResponseError(
                    f"userPromptAnalysis.attackDetected must be bool, got {type(detected).__name__}",
                    reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE,
                )
            user_attack = detected

        # Validate and extract document analysis (skip if analysis_type="user_prompt")
        if self._analysis_type != "user_prompt":
            try:
                documents_analysis = data["documentsAnalysis"]
            except KeyError as exc:
                raise MalformedResponseError(
                    "Response missing required key 'documentsAnalysis'", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
                ) from exc
            if not isinstance(documents_analysis, list):
                raise MalformedResponseError(
                    f"documentsAnalysis must be list, got {type(documents_analysis).__name__}",
                    reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE,
                )

            # We submitted exactly 1 document — Azure must return exactly 1 analysis.
            # Empty list = fail OPEN (no document was analyzed → no attack flagged).
            if len(documents_analysis) != 1:
                raise MalformedResponseError(
                    f"documentsAnalysis must have exactly 1 entry (matching submitted document count), got {len(documents_analysis)}",
                    reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE,
                )

            doc = documents_analysis[0]
            if not isinstance(doc, dict):
                raise MalformedResponseError(
                    f"documentsAnalysis[0] must be dict, got {type(doc).__name__}", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
                )
            try:
                attack_detected = doc["attackDetected"]
            except KeyError as exc:
                raise MalformedResponseError(
                    "documentsAnalysis[0] missing required key 'attackDetected'", reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE
                ) from exc
            if not isinstance(attack_detected, bool):
                raise MalformedResponseError(
                    f"documentsAnalysis[0].attackDetected must be bool, got {type(attack_detected).__name__}",
                    reason=MalformedResponseReason.PROMPT_SHIELD_SHAPE,
                )
            doc_attack = attack_detected

        return {
            "user_prompt_attack": user_attack,
            "document_attack": doc_attack,
        }
