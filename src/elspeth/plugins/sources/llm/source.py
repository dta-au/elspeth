"""Source-native single-prompt LLM plugin."""

from __future__ import annotations

import threading
from collections.abc import Generator, Iterator, Mapping
from dataclasses import replace
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Annotated, Any, cast

import structlog
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic import Field as PydanticField

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import CallType, Determinism, PluginSchema, RunMode, SourceRow
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.contexts import LifecycleContext, SourceContext
from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.errors import FrameworkBugError, LimiterWaitExceeded
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, PluginCapability, WebConfigAuthority
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.contracts.token_usage import TokenUsage
from elspeth.contracts.value_source import register_value_source_plugin
from elspeth.core.landscape.plugin_audit_writer import PluginAuditWriterAdapter
from elspeth.core.llm_profiles import require_lowered_llm_profile_alias
from elspeth.engine.retry import RetryManager, is_transient_error
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.infrastructure.clients.base import CallTiming, TelemetryEmitCallback
from elspeth.plugins.infrastructure.clients.llm import LLMClientError, build_llm_call_request
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.telemetry import emit_resource_cleanup_failed, make_warn_telemetry_before_start
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.llm.config import (
    SOURCE_PROVIDER_CONFIGS,
    AzureOpenAILLMSourceConfig,
    BedrockLLMSourceConfig,
    GatewayLLMSourceConfig,
    LLMSourceConfig,
    OpenRouterLLMSourceConfig,
)
from elspeth.plugins.transforms.llm import _llm_created_output_fields, populate_llm_operational_fields
from elspeth.plugins.transforms.llm.langfuse import LangfuseTracer, create_langfuse_tracer
from elspeth.plugins.transforms.llm.provider import LLMAuditParent, LLMProvider, LLMQueryResult, classify_finish_reason_failure
from elspeth.plugins.transforms.llm.providers.azure import AzureLLMProvider, _configure_azure_monitor
from elspeth.plugins.transforms.llm.providers.bedrock import BedrockCredentials, BedrockLLMProvider
from elspeth.plugins.transforms.llm.providers.gateway import GatewayLLMProvider
from elspeth.plugins.transforms.llm.providers.openrouter import OpenRouterLLMProvider
from elspeth.plugins.transforms.llm.templates import PromptTemplate
from elspeth.plugins.transforms.llm.tracing import AzureAITracingConfig, TracingConfig, parse_tracing_config
from elspeth.plugins.transforms.llm.validation import (
    build_structured_response_directive,
    extract_structured_fields,
    strip_markdown_fences,
)

if TYPE_CHECKING:
    from elspeth.contracts.call_mode import CallModeSession
    from elspeth.contracts.plugin_semantics import OutputSemanticDeclaration

logger = structlog.get_logger(__name__)


class _LLMSourceLoadSession(Iterator[SourceRow]):
    """Own the load iterator and its exactly-once resource teardown."""

    def __init__(
        self,
        source: LLMSource,
        rows: Generator[SourceRow, None, None],
        shutdown_event: threading.Event | None,
    ) -> None:
        self._source = source
        self._rows = rows
        self._shutdown_event = shutdown_event
        self._closed = False

    def __next__(self) -> SourceRow:
        if self._closed:
            raise StopIteration
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            self._closed = True
            # The generator is first-party code: a failure escaping its
            # teardown is a bug and propagates over the shutdown outcome.
            try:
                self._rows.close()
            finally:
                self._source._release_load_resources(suppress_errors=True)
            raise StopIteration
        try:
            return next(self._rows)
        except StopIteration:
            self._closed = True
            self._source._release_load_resources(
                suppress_errors=(
                    self._source._validation_failure_handled or (self._shutdown_event is not None and self._shutdown_event.is_set())
                ),
            )
            raise
        except BaseException:
            self._closed = True
            self._source._release_load_resources(suppress_errors=True)
            raise

    def close(self) -> None:
        """Cancel iteration without allowing cleanup to replace cancellation."""
        if self._closed:
            return
        self._closed = True
        try:
            self._rows.close()
        except BaseException:
            self._source._release_load_resources(suppress_errors=True)
            raise
        self._source._release_load_resources(suppress_errors=True)


class LLMSource(BaseSource):
    """Issue one authored prompt and emit at most one validated source row."""

    name = "llm"
    determinism = Determinism.NON_DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:7d3b2bae9f1fb936"
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED
    policy_capabilities = frozenset({CapabilityDeclaration(PluginCapability.LLM)})
    capability_tags: tuple[str, ...] = ("llm", "generation", "single-row")
    config_model = LLMSourceConfig
    secret_config_paths = frozenset(
        {
            ("api_key",),
            ("aws_access_key_id",),
            ("aws_secret_access_key",),
            ("aws_session_token",),
            ("tracing", "connection_string"),
            ("tracing", "public_key"),
            ("tracing", "secret_key"),
        }
    )

    usage_when_to_use: str | None = (
        "Use an operator-approved LLM profile when a pipeline should begin with one authored prompt and one generated row, "
        "with the served model and reported token usage available to downstream nodes."
    )
    usage_when_not_to_use: str | None = (
        "Do not use this source for row-by-row enrichment, streaming generation, or deterministic replay. Use the LLM transform "
        "when prompts depend on incoming rows."
    )
    example_use: str | None = (
        "sources:\n"
        "  generated_brief:\n"
        "    plugin: llm\n"
        "    on_success: output\n"
        "    options:\n"
        "      profile: approved-generation\n"
        "      prompt_template: 'Write a concise audit briefing.'\n"
        "      response_field: briefing\n"
        "      schema: {mode: observed}\n"
        "      on_validation_failure: discard"
    )
    _provider: LLMProvider | None

    @classmethod
    def get_config_model(cls, config: dict[str, Any] | None = None) -> type[LLMSourceConfig]:
        provider = config["provider"] if config is not None and "provider" in config else None
        if provider is None:
            return LLMSourceConfig
        if type(provider) is not str or provider not in SOURCE_PROVIDER_CONFIGS:
            raise ValueError(f"Unknown LLM provider {provider!r}. Valid providers: {sorted(SOURCE_PROVIDER_CONFIGS)}")
        return SOURCE_PROVIDER_CONFIGS[provider]

    @classmethod
    def get_config_schema(cls) -> dict[str, Any]:
        variants = tuple(SOURCE_PROVIDER_CONFIGS.values())
        union_type = reduce(or_, variants[1:], variants[0])
        adapter: TypeAdapter[Any] = TypeAdapter(Annotated[union_type, PydanticField(discriminator="provider")])
        schema: dict[str, Any] = adapter.json_schema(ref_template="#/$defs/{model}")
        for config_cls in variants:
            variant_schema = schema["$defs"][config_cls.__name__]
            required = variant_schema["required"]
            if "provider" not in required:
                required.append("provider")
        return schema

    @classmethod
    def discriminated_variants(cls) -> tuple[str, dict[str, type[BaseModel]]]:
        return ("provider", dict(SOURCE_PROVIDER_CONFIGS))

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal no-network config for the ADR-009 forward invariant.

        Same canary criteria as ``LLMTransform.probe_config`` (see its
        docstring): the model must be a stable BASE id in litellm's
        OpenRouter catalog slice, which the web service also primes live
        at boot — the two probes share the identifier deliberately so a
        catalog change breaks both together, loudly.
        """
        return {
            "provider": "openrouter",
            "model": "openai/gpt-5",
            "api_key": "probe-key",
            "prompt_template": "Return one probe response.",
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        profile_alias = require_lowered_llm_profile_alias(config)
        if profile_alias is None:
            base_config = config
        else:
            # Consume the nominal admission proof at the plugin boundary and
            # retain only the opaque plain-string alias in audit config.
            base_config = dict(config)
            base_config["profile_alias"] = profile_alias
        super().__init__(base_config)
        provider_config = {key: value for key, value in base_config.items() if key != "profile_alias"}
        config_cls = self.get_config_model(provider_config)
        self._config = cast(
            "AzureOpenAILLMSourceConfig | OpenRouterLLMSourceConfig | BedrockLLMSourceConfig | GatewayLLMSourceConfig",
            config_cls.from_dict(provider_config, plugin_name=self.name),
        )

        self._model = self._config.model
        self._template = PromptTemplate(
            self._config.prompt_template,
            template_source=self._config.prompt_template_source,
            lookup_data=self._config.lookup,
            lookup_source=self._config.lookup_source,
        )
        self._system_prompt = self._config.system_prompt
        self._temperature = self._config.temperature
        self._max_tokens = self._config.max_tokens
        self._response_field = self._config.response_field
        self._output_fields = tuple(self._config.output_fields or ())
        self._response_format = self._config.response_format
        self._on_validation_failure = self._config.on_validation_failure

        self._schema_config = self._config.schema_config
        self._initialize_declared_guaranteed_fields(self._schema_config)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "LLMSourceRowSchema",
            allow_coercion=True,
        )
        self.output_schema = self._schema_class
        initial_contract = create_contract_from_config(self._schema_config)
        # Every field of the row. An answer without a structured field is
        # rejected when it is parsed, so past that point the row is the
        # source's own work.
        created_fields = _llm_created_output_fields(self._response_field, "", self._output_fields)
        self._written_fields = frozenset(field.name for field in created_fields)
        nullable_output_fields = tuple(field for field in created_fields if field.nullable)
        if self._schema_config.is_observed and nullable_output_fields:
            # The output descriptor already fixes the scalar type. A null
            # first value must not replace that required nullable declaration
            # with a NoneType inference; every other observed field is unchanged.
            nullable_contract = create_contract_from_config(SchemaConfig(mode="flexible", fields=nullable_output_fields))
            initial_contract = replace(initial_contract, fields=nullable_contract.fields)
        if initial_contract.locked:
            self.set_schema_contract(initial_contract)
            self._contract_builder: ContractBuilder | None = None
        else:
            self._contract_builder = ContractBuilder(initial_contract)

        tracing_config = parse_tracing_config(self._config.tracing) if self._config.tracing else None
        if isinstance(tracing_config, AzureAITracingConfig) and not isinstance(self._config, AzureOpenAILLMSourceConfig):
            raise ValueError(f"azure_ai tracing requires provider='azure', got {self._config.provider!r}")
        self._tracing_config: TracingConfig | None = tracing_config
        self._tracer: LangfuseTracer | None = None
        self._provider = None
        self._recorder: PluginAuditWriterAdapter | None = None
        self._llm_call_governance: LLMCallGovernance | None = None
        self._call_mode_session: CallModeSession | None = None
        self._run_id: str | None = None
        self._load_operation_id: str | None = None
        self._telemetry_emit: TelemetryEmitCallback = make_warn_telemetry_before_start(logger)
        self._limiter: Any = None
        self._load_started = False
        self._validation_failure_handled = False

    @property
    def provider_config(
        self,
    ) -> AzureOpenAILLMSourceConfig | OpenRouterLLMSourceConfig | BedrockLLMSourceConfig | GatewayLLMSourceConfig:
        """Return the strict typed provider config used by cross-cutting preflight checks."""
        return self._config

    def on_start(self, ctx: LifecycleContext) -> None:
        if ctx.call_mode_session is None:
            if ctx.run_mode is not RunMode.LIVE:
                raise FrameworkBugError("LLM source replay/verify requires a matching call-mode session")
        elif ctx.call_mode_session.mode is not ctx.run_mode:
            raise FrameworkBugError("LLM source run mode and call-mode session disagree")
        if (
            ctx.run_mode in (RunMode.REPLAY, RunMode.VERIFY)
            and self._tracing_config is not None
            and self._tracing_config.provider != "none"
        ):
            raise FrameworkBugError("LLM source tracing is not supported in replay or verify mode")
        super().on_start(ctx)
        recorder = ctx.landscape
        if not isinstance(recorder, PluginAuditWriterAdapter):
            raise FrameworkBugError("LLMSource requires a concrete Landscape PluginAuditWriterAdapter")

        # The engine calls on_start once, but keeping direct lifecycle use
        # leak-free makes the BaseSource contract's no-raise hook probe safe.
        self.close()

        self._run_id = ctx.run_id
        self._telemetry_emit = ctx.telemetry_emit
        self._recorder = recorder
        self._llm_call_governance = ctx.llm_call_governance
        self._call_mode_session = ctx.call_mode_session
        if ctx.run_mode is RunMode.REPLAY:
            return
        limiter_name = (
            "azure_openai"
            if isinstance(self._config, AzureOpenAILLMSourceConfig)
            else "bedrock"
            if isinstance(self._config, BedrockLLMSourceConfig)
            else "gateway"
            if isinstance(self._config, GatewayLLMSourceConfig)
            else "openrouter"
        )
        self._limiter = ctx.rate_limit_registry.get_limiter(limiter_name) if ctx.rate_limit_registry is not None else None
        # In verify, the source-load operation and exact request do not exist
        # yet; delay provider construction until that request is admitted.
        if ctx.run_mode is RunMode.VERIFY:
            return
        self._provider = self._create_provider(recorder, llm_call_governance=ctx.llm_call_governance)
        try:
            self._tracer = create_langfuse_tracer(transform_name=self.name, tracing_config=self._tracing_config)
            if isinstance(self._tracing_config, AzureAITracingConfig):
                _configure_azure_monitor(self._tracing_config)
        except BaseException:
            self._release_load_resources(suppress_errors=True)
            raise

    @staticmethod
    def _require_load_operation_id(operation_id: object) -> str:
        if type(operation_id) is not str or not operation_id.strip():
            raise FrameworkBugError("LLMSource.load requires a non-empty source-load operation_id")
        return operation_id

    def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
        if self._load_started:
            raise FrameworkBugError("LLMSource can only be loaded once per lifecycle")
        if not self._on_start_called:
            raise FrameworkBugError("LLMSource.on_start() must initialize the provider before load()")
        if self._call_mode_session is not ctx.call_mode_session or ctx.run_mode is not (
            RunMode.LIVE if self._call_mode_session is None else self._call_mode_session.mode
        ):
            raise FrameworkBugError("LLM source load context disagrees with lifecycle run mode")
        if ctx.run_mode is RunMode.REPLAY:
            raise FrameworkBugError("LLM source replay must use archived source rows")
        if self._provider is None and ctx.run_mode is not RunMode.VERIFY:
            raise FrameworkBugError("LLMSource.on_start() must initialize the provider before load()")
        operation_id = self._require_load_operation_id(ctx.operation_id)
        self._load_operation_id = operation_id
        self._load_started = True
        return _LLMSourceLoadSession(self, self._load_once(operation_id, ctx), ctx.shutdown_event)

    def _load_once(self, operation_id: str, ctx: SourceContext) -> Generator[SourceRow, None, None]:
        if ctx.shutdown_event is not None and ctx.shutdown_event.is_set():
            return
        rendered = self._template.render_static_with_metadata()
        if not rendered.prompt.strip():
            raise LLMClientError("LLM source rendered an empty prompt", retryable=False)

        # Build the provider response constraint and exact prompt sent
        # (shared with the LLM transform). No output_fields → (None,
        # unchanged prompt), exactly the pre-structured behavior.
        response_format, provider_prompt = build_structured_response_directive(
            schema_name="source_output",
            output_fields=self._output_fields,
            response_format=self._response_format,
            prompt=rendered.prompt,
        )

        messages: list[ChatMessage] = []
        if self._system_prompt:
            messages.append(ChatMessage(role="system", content=self._system_prompt))
        messages.append(ChatMessage(role="user", content=provider_prompt))
        if ctx.run_mode is RunMode.VERIFY:
            session = self._call_mode_session
            recorder = self._recorder
            if session is None or recorder is None:
                raise FrameworkBugError("LLM source verify requires session and recorder before provider construction")
            extra_kwargs = (
                {"response_format": response_format}
                if isinstance(self._config, (AzureOpenAILLMSourceConfig, BedrockLLMSourceConfig)) or response_format is not None
                else {}
            )
            request = build_llm_call_request(
                model=self._model,
                messages=messages,
                temperature=self._temperature,
                provider=self._config.provider,
                max_tokens=self._max_tokens,
                max_tokens_param="max_completion_tokens" if isinstance(self._config, AzureOpenAILLMSourceConfig) else "max_tokens",
                **extra_kwargs,
            )
            session.preflight_verify_request(
                call_type=CallType.LLM,
                request_data=request.to_dict(),
                current_state_id=None,
                current_operation_id=operation_id,
            )
            self._provider = self._create_provider(recorder, llm_call_governance=self._llm_call_governance)
        provider = self._provider
        if provider is None:
            raise FrameworkBugError("LLMSource provider disappeared after load admission")
        trace_parent = LLMAuditParent.for_operation(operation_id=operation_id, coordination_token=ctx.require_coordination_token())

        def execute_attempt() -> tuple[LLMQueryResult, CallTiming]:
            timing = CallTiming()
            try:
                result = provider.execute_query(
                    messages,
                    model=self._model,
                    temperature=self._temperature,
                    max_tokens=self._max_tokens,
                    audit_parent=trace_parent,
                    response_format=response_format,
                    timing=timing,
                )
            except (LLMClientError, LimiterWaitExceeded) as exc:
                self._trace_error(
                    parent=trace_parent,
                    prompt=provider_prompt,
                    error_message=str(exc),
                    model=self._model,
                    timing=timing,
                )
                raise
            return result, timing

        # A run cannot resume past an unfinished source, so one passing error
        # here would discard the work already done for the other sources. Each
        # attempt waits on the rate limiter and records its own calls.
        result, timing = RetryManager(ctx.retry_config).execute_with_retry(
            execute_attempt,
            is_retryable=is_transient_error,
            shutdown_event=ctx.shutdown_event,
            # A stop here only ends this advance of the source. The run asks
            # its caller before the stop decides anything about the run.
            check_coordination_latch=None,
        )
        yield from self._validated_result_rows(
            result,
            ctx,
            trace_parent=trace_parent,
            prompt=provider_prompt,
            timing=timing,
        )

    def _validated_result_rows(
        self,
        result: LLMQueryResult,
        ctx: SourceContext,
        *,
        trace_parent: LLMAuditParent,
        prompt: str,
        timing: CallTiming,
    ) -> Iterator[SourceRow]:
        failure = classify_finish_reason_failure(result.finish_reason)
        if failure is not None:
            self._trace_error(
                parent=trace_parent,
                prompt=prompt,
                error_message=failure.error_message,
                model=result.model,
                timing=timing,
            )
            raise LLMClientError(failure.error_message, retryable=False)

        content = strip_markdown_fences(result.content)
        if not content.strip():
            self._trace_error(
                parent=trace_parent,
                prompt=prompt,
                error_message="LLM source returned empty content after markdown fence cleanup",
                model=result.model,
                timing=timing,
            )
            raise LLMClientError("LLM source returned empty content after markdown fence cleanup", retryable=False)

        output: dict[str, Any] = {}
        if self._output_fields:
            # LLM response content is Tier 3 — parse and validate immediately
            # (shared with the LLM transform). An extraction failure is a
            # content defect and follows on_validation_failure, exactly like
            # a schema validation failure below.
            extracted, extraction_error = extract_structured_fields(content, self._output_fields)
            if extraction_error is not None:
                failed_output = {self._response_field: content}
                error_text = ", ".join(f"{key}={value!r}" for key, value in extraction_error.items())
                yield from self._validation_failure(failed_output, error_text, ctx)
                return
            output.update(extracted)
        output[self._response_field] = content
        populate_llm_operational_fields(
            output,
            self._response_field,
            usage=result.usage,
            model=result.model,
        )
        self._trace_success(
            parent=trace_parent,
            prompt=prompt,
            response_content=content,
            model=result.model,
            usage=result.usage,
            timing=timing,
        )

        try:
            validated = self._schema_class.model_validate(output)
        except ValidationError as exc:
            yield from self._validation_failure(output, safe_validation_error_text(exc, self._schema_class), ctx)
            return

        try:
            admitted = admit_source_row(
                validated,
                schema_config=self._schema_config,
                guaranteed_fields=self.declared_guaranteed_fields,
                source_written_fields=self._written_fields,
                builder=self._contract_builder,
                contract=self.get_schema_contract(),
                resolution=None,
                infer_sparse=False,
                source_row_index=0,
            )
        except ContractRowRejected as exc:
            yield from self._validation_failure(validated.to_row(), str(exc), ctx)
            return
        self._contract_builder = admitted.builder
        self.set_schema_contract(admitted.contract)
        yield admitted.source_row

    def _validation_failure(self, row: Mapping[str, Any], error: str, ctx: SourceContext) -> Iterator[SourceRow]:
        self._validation_failure_handled = True
        ctx.record_validation_error(
            row=row,
            error=error,
            schema_mode=self._schema_config.mode,
            destination=self._on_validation_failure,
        )
        if self._on_validation_failure != "discard":
            yield SourceRow.quarantined(
                row=row,
                error=error,
                destination=self._on_validation_failure,
                source_row_index=0,
            )
        # This was the only answer. Resume needs a contract even when no row was accepted.
        if self._contract_builder is not None:
            self.set_schema_contract(self._contract_builder.contract.with_locked())

    def _trace_success(
        self,
        *,
        parent: LLMAuditParent,
        prompt: str,
        response_content: str,
        model: str,
        usage: TokenUsage,
        timing: CallTiming,
    ) -> None:
        tracer = self._tracer
        if tracer is None:
            return
        # The tracer owns its SDK boundary: ActiveLangfuseTracer catches and
        # logs transport failures itself, exactly as the LLM transform relies on.
        tracer.record_success(
            parent=parent,
            query_name="source",
            prompt=prompt,
            response_content=response_content,
            model=model,
            usage=usage,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            extra_metadata=None,
            system_prompt=self._system_prompt,
        )

    def _trace_error(
        self,
        *,
        parent: LLMAuditParent,
        prompt: str,
        error_message: str,
        model: str,
        timing: CallTiming,
    ) -> None:
        tracer = self._tracer
        if tracer is None:
            return
        tracer.record_error(
            parent=parent,
            query_name="source",
            prompt=prompt,
            error_message=error_message,
            model=model,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            extra_metadata=None,
            system_prompt=self._system_prompt,
        )

    def _create_provider(self, recorder: PluginAuditWriterAdapter, *, llm_call_governance: LLMCallGovernance | None = None) -> LLMProvider:
        if self._run_id is None:
            raise FrameworkBugError("LLMSource run identity is unavailable during provider construction")
        common = {
            "recorder": recorder,
            "run_id": self._run_id,
            "telemetry_emit": self._telemetry_emit,
            "limiter": self._limiter,
            "llm_call_governance": llm_call_governance,
            "pricing_model": self._config.pricing_model,
            "call_mode_session": self._call_mode_session,
        }
        if isinstance(self._config, AzureOpenAILLMSourceConfig):
            return AzureLLMProvider(
                endpoint=self._config.endpoint,
                api_key=self._config.api_key,
                api_version=self._config.api_version,
                deployment_name=self._config.deployment_name,
                **common,
            )
        if isinstance(self._config, OpenRouterLLMSourceConfig):
            return OpenRouterLLMProvider(
                api_key=self._config.api_key,
                base_url=self._config.base_url,
                timeout_seconds=self._config.timeout_seconds,
                **common,
            )
        if isinstance(self._config, BedrockLLMSourceConfig):
            return BedrockLLMProvider(
                region_name=self._config.region_name,
                credentials=BedrockCredentials(
                    api_key=self._config.api_key,
                    aws_access_key_id=self._config.aws_access_key_id,
                    aws_secret_access_key=self._config.aws_secret_access_key,
                    aws_session_token=self._config.aws_session_token,
                ),
                **common,
            )
        if isinstance(self._config, GatewayLLMSourceConfig):
            return GatewayLLMProvider(
                endpoint=self._config.endpoint,
                api_key=self._config.api_key,
                contract_major=self._config.contract_major,
                required_capabilities=self._config.required_capabilities,
                timeout_seconds=self._config.timeout_seconds,
                **common,
            )
        raise FrameworkBugError(f"Unsupported LLM source config type: {type(self._config).__name__}")

    def close(self) -> None:
        self._release_load_resources(suppress_errors=False)

    def _report_cleanup_failure(self, *, resource: str, error: Exception, suppressed: bool) -> None:
        """Emit cleanup health or acknowledge why correlation is unavailable."""
        if self._run_id is not None and self._load_operation_id is not None:
            emit_resource_cleanup_failed(
                self._telemetry_emit,
                run_id=self._run_id,
                component="llm_source",
                resource=resource,
                error=error,
                suppressed=suppressed,
                state_id=None,
                operation_id=self._load_operation_id,
                token_id=None,
                logger=logger,
            )
            return
        logger.warning(
            "resource_cleanup_telemetry_failed",
            component="llm_source",
            resource=resource,
            cleanup_error_type=type(error).__name__,
            failure_reason="missing_operation_parent",
            run_id=self._run_id,
        )

    def _release_load_resources(self, *, suppress_errors: bool) -> None:
        """Detach and close every resource, preserving any primary load outcome."""
        provider, self._provider = self._provider, None
        tracer, self._tracer = self._tracer, None
        self._limiter = None
        failures: list[Exception] = []
        # Both resources are already detached. Defer Tier-1 propagation until
        # the tracer has been attempted, then raise the first invariant failure
        # regardless of the caller's ordinary-error suppression policy.
        tier_one_failures: list[tuple[str, Exception]] = []
        for resource, close_resource in (
            ("provider", provider.close if provider is not None else None),
            ("tracer", tracer.flush if tracer else None),
        ):
            if close_resource is None:
                continue
            try:
                close_resource()
            except BaseException as exc:
                if isinstance(exc, contract_errors.TIER_1_ERRORS):
                    tier_one_failures.append((resource, exc))
                elif isinstance(exc, Exception):
                    failures.append(exc)
                    try:
                        self._report_cleanup_failure(resource=resource, error=exc, suppressed=suppress_errors)
                    except BaseException as report_error:
                        if not isinstance(report_error, contract_errors.TIER_1_ERRORS):
                            raise
                        # elspeth-f5a9515d58: a Tier-1 raised while reporting a
                        # cleanup failure is deferred exactly like a Tier-1 from
                        # close_resource, so the tracer flush attempt and the
                        # telemetry reset below stay unconditional.
                        tier_one_failures.append((f"{resource}:cleanup_report", report_error))
                else:
                    raise
        self._telemetry_emit = make_warn_telemetry_before_start(logger)
        if tier_one_failures:
            primary_resource, primary_failure = tier_one_failures[0]
            # Raising the first invariant failure must not silently discard the
            # later ones: log each masked Tier-1 through the last-resort process
            # logger (type names only — cleanup errors may wrap payloads).
            for masked_resource, masked_failure in tier_one_failures[1:]:
                logger.error(
                    "resource_cleanup_tier_one_failure_masked",
                    component="llm_source",
                    resource=masked_resource,
                    error_type=type(masked_failure).__name__,
                    primary_resource=primary_resource,
                    primary_error_type=type(primary_failure).__name__,
                )
            raise primary_failure
        if failures and not suppress_errors:
            raise failures[0]

    def output_semantics(self) -> OutputSemanticDeclaration:
        """Declare that the generated response field is an unconstrained string.

        ``text_framing=UNCONSTRAINED`` is a positive claim, not an abstention:
        the value is free text and whether the model emits a newline is not
        decidable before the run. ``content_kind`` stays UNKNOWN because prose
        versus markdown is a genuine per-response unknown (ADR-039).

        Read by the composer's semantic validator through
        ``_semantic_validator._instantiate_source_producer``, which builds the
        source with ``create_source`` and the ``BaseSource.output_semantics()``
        hook. Both landed with the sink-consumer plumbing; before that this
        declaration was unreachable dead code and every source-fed edge was
        UNKNOWN whatever the source claimed.
        """
        from elspeth.contracts.plugin_semantics import (
            ContentKind,
            FieldSemanticFacts,
            OutputSemanticDeclaration,
            SemanticValueType,
            TextFraming,
        )

        return OutputSemanticDeclaration(
            fields=(
                FieldSemanticFacts(
                    field_name=self._response_field,
                    content_kind=ContentKind.UNKNOWN,
                    text_framing=TextFraming.UNCONSTRAINED,
                    value_type=SemanticValueType.STR,
                    fact_code="llm.source_response_field.string",
                    configured_by=("response_field",),
                ),
            )
        )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is not None:
            return None
        return PluginAssistance(
            plugin_name=cls.name,
            issue_code=None,
            summary="Call one operator-profiled LLM with a static prompt and emit at most one validated source row.",
            composer_hints=(
                ComposerHint(
                    "Use this source only when the prompt needs no incoming row data; use the LLM transform for row-dependent prompts.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "The response field and its usage/model diagnostic fields are emitted automatically.", requires_tools=frozenset()
                ),
                ComposerHint(
                    "Choose quarantine when an invalid generated row must remain inspectable; choose discard only for intentional dropping.",
                    requires_tools=frozenset(),
                ),
            ),
        )


register_value_source_plugin(LLMSource, config_attr="provider_config")


__all__ = ["LLMSource"]
