"""LLM configuration model.

Provides LLMConfig extending TransformDataConfig with LLM-specific fields:
model, prompt_template, system_prompt, temperature, max_tokens, response_field,
and pool configuration (flat fields assembled into PoolConfig).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from typing import Annotated, Any, Final, Literal

from jinja2 import TemplateSyntaxError
from pydantic import Field, ValidationError, field_validator, model_validator

from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.schema_contract import declared_type_name_admits
from elspeth.core.prompt_artifact import approved_prompt_artifact_hash
from elspeth.core.templates import (
    PromptTemplateRefusal,
    template_nesting_refusal,
    template_number_literal_refusal,
    template_size_refusal,
)
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.pooling import PoolConfig
from elspeth.plugins.infrastructure.pooling.config import validate_pool_delay_invariants
from elspeth.plugins.infrastructure.templates import (
    TemplateError,
    TemplateNumberLiteralTooLong,
    TemplateSourceTooLarge,
    TemplateTooDeeplyNested,
    create_sandboxed_environment,
    find_runtime_unbound_variables,
)
from elspeth.plugins.transforms.llm import LLM_GUARANTEED_SUFFIXES, _llm_created_output_fields
from elspeth.plugins.transforms.llm.image_inputs import ImageInputConfig
from elspeth.plugins.transforms.llm.multi_query import (
    OrderedQueryPlan,
    OutputFieldConfig,
    QueryDefinition,
    QueryInputMode,
    QuerySpec,
    ResponseFormat,
    compile_ordered_query_plan,
    resolve_queries,
    unique_query_generated_fields,
)
from elspeth.plugins.transforms.llm.result_checks import ResultCheck
from elspeth.plugins.transforms.llm.templates import PromptTemplate

# The names PromptTemplate.render actually supplies (templates.py builds the
# context as exactly {"row": ..., "lookup": ...} in both single- and
# multi-query mode) plus the Jinja2 environment globals (range, namespace,
# ...) that resolve at render time. Any other top-level template name hits
# StrictUndefined and raises TemplateError live. Mirrors the composer-side
# constants in web/composer/state.py.
_PROMPT_CONTEXT_NAMES: frozenset[str] = frozenset({"row", "lookup"})
_PROMPT_GLOBAL_NAMES: frozenset[str] = frozenset(create_sandboxed_environment().globals)

# The one name build_template_context injects beside the query's own
# input_fields variables (multi_query.py): the full source row, reachable as
# row.source_row.<column> inside a query template.
_MULTI_QUERY_SOURCE_ROW: Final[str] = "source_row"
_MULTI_QUERY_IMPLICIT_ROW_NAMES: frozenset[str] = frozenset({_MULTI_QUERY_SOURCE_ROW})


# Single-owned by the plugin layer and imported by the composer rule, so the
# tool-call surface and the planner's repair turn cannot serve different
# remedies for one error code (elspeth-920bd88299).
#
# Rewrite-the-reference leads DELIBERATELY. Declaring the read name is correct
# only when the producer guarantees that exact spelling, and the template cannot
# tell: ``SchemaContract.find_name`` matches a field's ``normalized_name`` OR
# its ``original_name``, so ``{{ row.Name }}`` may resolve against a header
# ``Name`` while the row key is ``name``. Declaring a name the producer does not
# guarantee is REFUSED when the pipeline is validated: an explicit
# ``required_input_fields`` entry is checked against the producer's guarantees
# (Phase 1, which fails closed against an observed producer), and a header
# spelling of a carried field is refused by the field-name spelling rule. It
# used to be accepted and then fail every row at run time. Leading with it
# would still hand the planner a repair that trades this error for another.
_UNDECLARED_ROW_FIELDS_REMEDY: Final[str] = (
    "Rewrite each reference to a field the node already declares, by its declared name — that always "
    "applies. Add a name to options.required_input_fields ONLY if the upstream producer guarantees "
    "that exact name (declare the parenthesised form where one is shown; the bracket literal itself "
    "is not a legal declaration entry). Declaring a name the producer does not guarantee is refused "
    "when the pipeline is validated. Do not empty required_input_fields to silence this: "
    "[] withdraws the contract for every field the node reads, including the unconditional ones."
)

# A multi-query query reads the row through exactly two paths: its input_fields
# VALUES (``build_template_context`` does ``row[row_column]``) and second-level
# ``row.source_row.<column>`` references. Its ``row.<variable>`` names are the
# query's own bindings, never columns. Single-owned here and imported by the
# composer's Stage-1 twin and the validation catalogue, so the YAML author, the
# tool-call surface and the planner's repair turn read one remedy.
MULTI_QUERY_UNDECLARED_COLUMNS_REMEDY: Final[str] = (
    "Point each input_fields value (template variable → row column) and each 'row.source_row.<column>' "
    "reference at a column the node already declares — those are the only two ways a query reads the row, and "
    "the query's own 'row.<variable>' names need no declaration. Add a column to options.required_input_fields "
    "ONLY if the upstream producer guarantees that exact name (declare the parenthesised form where one is shown; "
    "a bracket literal is not a legal declaration entry), and send the full list: patch_node_options replaces the "
    "option's value, it does not append. Do not empty required_input_fields to silence this: [] withdraws the "
    "contract for every column the node reads."
)

MULTI_QUERY_GENERATED_INPUT_EXPLANATION: Final[str] = (
    "A multi-query LLM node requires fields that it generates itself. Queries consume the upstream row, "
    "not results from this node's queries; generated fields cannot be this node's required inputs."
)
MULTI_QUERY_GENERATED_INPUT_REMEDY: Final[str] = (
    "Remove these generated names from this node's input declarations and input reads; keep them in "
    "query output_fields and downstream consumers, or choose distinct output names when an upstream "
    "field must be consumed. options.schema declares INPUT fields. Preserve downstream requirements "
    "for fields those consumers use; do not invent source fields or weaken downstream contracts."
)


def multi_query_generated_input_conflicts(
    specs: Sequence[QuerySpec], response_field: str, required_fields: Iterable[str]
) -> tuple[str, ...]:
    """Return generated column names also consumed from the upstream row."""
    generated: set[str] = set()
    consumed = set(required_fields)
    for spec in specs:
        prefix = f"{spec.name}_{response_field}"
        generated.add(prefix)
        generated.update(f"{prefix}{suffix}" for suffix in LLM_GUARANTEED_SUFFIXES)
        if spec.output_fields is not None:
            generated.update(spec.structured_field_name(field.suffix) for field in spec.output_fields)
        consumed.update(spec.input_fields.values())
    return tuple(sorted(generated & consumed))


def multi_query_generated_input_message(conflicts: Sequence[str]) -> str:
    """Shared YAML and Composer diagnostic for generated input requirements."""
    names = ", ".join(f"'{name}'" for name in conflicts)
    return f"Fields {names} are generated by this node but also required as input. {MULTI_QUERY_GENERATED_INPUT_REMEDY}"


def multi_query_source_row_columns(template: str) -> frozenset[str]:
    """Row columns a multi-query template reads through ``row.source_row``.

    The single-query field analysis pointed at the nested row
    (``extract_jinja2_field_usage(..., row_attribute="source_row")``), so a
    query's column reads are found exactly as a single-query template's field
    reads are: attribute and item syntax, ``get('<name>')``, the
    attribute-resolving filters (``attr('x')``, ``map(attribute='x')``,
    ``selectattr('x')``, ``sort``/``join``/``sum(attribute='x')``,
    ``groupby('x')``) and names bound to the row. A second, narrower walk here
    once missed the filters, so a query reading an undeclared column through
    ``row.source_row | attr('x')`` validated and then failed every row
    (review-G3-template-api-r2 F2). A computed key names no column and
    contributes nothing here; ``_validate_template_row_access`` refuses it.
    Raises ``TemplateSyntaxError`` for text that does not parse.
    """
    from elspeth.core.templates import extract_jinja2_field_usage

    return extract_jinja2_field_usage(template, row_attribute=_MULTI_QUERY_SOURCE_ROW).fields


def multi_query_context_names(template: str) -> frozenset[str]:
    """The query variables a multi-query template reads as ``row.<variable>``, its ``row.source_row`` reads excluded.

    A query renders with ``row`` bound to its input_fields variables plus
    ``source_row``; a read through ``row.source_row`` is a column read
    (``multi_query_source_row_columns``), so a method on a column's value
    (``row.source_row.get('meta', '').upper()``) names no variable. Shared by
    ``LLMConfig._validate_template_variable_bindings`` and the composer's
    twin so the two surfaces judge one query binding the same way
    (review-G3-template-api-r3 F4). Raises ``TemplateSyntaxError`` for text
    that does not parse.
    """
    from elspeth.core.templates import extract_jinja2_context_fields

    return extract_jinja2_context_fields(template, row_attribute=_MULTI_QUERY_SOURCE_ROW) - _MULTI_QUERY_IMPLICIT_ROW_NAMES


def _memoized_per_template(analysis: Callable[[str], frozenset[str]]) -> Callable[[str], frozenset[str]]:
    """Memoize one template analysis for the lifetime of a single validation pass.

    Every query without a template override renders the one node-level
    ``prompt_template``, so a per-query loop calling ``analysis`` directly
    re-parses that shared template once per query — O(queries x template
    size) on an authored config. The cache lives only as long as the caller's
    local reference, so nothing is retained across configs.
    """
    results: dict[str, frozenset[str]] = {}

    def analysed(template: str) -> frozenset[str]:
        if template not in results:
            results[template] = analysis(template)
        return results[template]

    return analysed


def multi_query_undeclared_columns_message(query_name: str, undeclared: Sequence[str], declared: Iterable[str]) -> str:
    """The one rejection text for a query column outside ``required_input_fields``.

    ``undeclared`` is an ``undeclared_row_fields`` shortfall; ``declared`` is
    the authored ``required_input_fields`` list. Shared verbatim by
    ``LLMConfig._validate_template_variable_bindings`` and the composer's
    ``_validate_multi_query_required_input_columns``.
    """
    from elspeth.plugins.sources.field_normalization import describe_undeclared_row_fields

    noun = "column" if len(undeclared) == 1 else "columns"
    declared_names = ", ".join(f"'{name}'" for name in sorted(declared))
    return (
        f"Query '{query_name}' reads row {noun} {describe_undeclared_row_fields(undeclared)} through its "
        f"input_fields values or 'row.source_row', which options.required_input_fields does not cover — it "
        f"declares {declared_names}. required_input_fields IS this node's input contract: it is what the DAG "
        "checks against the upstream producer's guarantees and what the engine verifies on every row. A column "
        "outside it is excluded from the projected source_row; direct source_row reads of that column fail rendering even if the original row carries it. "
        f"Missing declared input bindings fail during context construction. {MULTI_QUERY_UNDECLARED_COLUMNS_REMEDY}"
    )


class LLMConfig(TransformDataConfig):
    """Configuration for LLM transforms.

    Extends TransformDataConfig to get:
    - schema: Input/output schema configuration (REQUIRED)
    - required_input_fields: Fields this transform requires (optional but recommended)

    IMPORTANT: Template Field Requirements
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    `required_input_fields` is what the template can see (ADR-051): at render
    the template's `row` (a query's `row.source_row`) holds exactly the
    declared fields, `[]` opts out to the whole row, and an omitted
    declaration holds none. Declare every field the template reads
    (e.g., {{ row.customer_id }}); DAG validation then also checks that the
    upstream producer guarantees them.

    Use the helper utility to discover fields:

        from elspeth.core.templates import extract_jinja2_fields

        fields = extract_jinja2_fields(your_template)
        # Returns: frozenset({'customer_id', 'amount'})
        # Then add to config: required_input_fields: [customer_id, amount]

    For templates with conditional logic ({% if row.x %}...{% endif %}),
    only declare the fields that are TRULY required (always accessed).

    LLM-specific fields:
    - provider: LLM provider ("azure", "openrouter", "bedrock", or "gateway")
    - model: Model identifier (optional — Azure uses deployment_name instead)
    - prompt_template: Jinja2 fallback (required unless every query overrides it)
    - system_prompt: Optional system message
    - temperature: Sampling temperature (omitted or null = provider default)
    - max_tokens: Maximum response tokens
    - response_field: Field name for LLM response in output
    - queries: Multi-query specs (None = single-query mode)

    Pool configuration (flat fields assembled into PoolConfig when pool_size > 1):
    - pool_size: Number of concurrent requests (1 = sequential, no pooling)
    - min_dispatch_delay_ms: Floor for delay between dispatches
    - max_dispatch_delay_ms: Ceiling for delay
    - backoff_multiplier: Multiply delay on capacity error (must be > 1)
    - recovery_step_ms: Subtract from delay on success
    - max_capacity_retry_seconds: Max time to retry capacity errors per row
    """

    provider: Literal["azure", "openrouter", "bedrock", "gateway"] = Field(..., description="LLM provider")
    model: str | None = Field(None, description="Model identifier (optional — Azure uses deployment_name)")
    pricing_model: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        pattern=r"\S",
        strict=True,
        description="LiteLLM catalog identity for audit costing; never changes endpoint routing",
    )
    queries: list[QueryDefinition] | dict[str, QueryDefinition] | None = Field(
        None,
        description="Multi-query specs (None = single-query mode). row.source_row exposes only columns declared in the node's required_input_fields; query input_fields bind named template variables to those columns.",
    )
    query_input_mode: QueryInputMode = Field(
        QueryInputMode.UPSTREAM,
        description="upstream reads the original row; ordered requires list-form queries and pool_size=1, and allows explicit bindings to earlier validated outputs. source_row and images always read the original row.",
    )
    prompt_template: str | None = Field(None, description="Jinja2 fallback prompt template; required unless every query has a template")
    system_prompt: str | None = Field(None, description="Optional system prompt")
    temperature: float | None = Field(
        None,
        ge=0.0,
        le=2.0,
        description=(
            "Sampling temperature. Omitted or null leaves the provider default. Explicit numbers are sent unchanged. Support and valid values depend on "
            "the provider, model and reasoning mode; check the provider's documentation before setting an explicit value."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )
    max_tokens: int | None = Field(
        None,
        gt=0,
        description="Maximum tokens in response",
        json_schema_extra={"composer_tier": "advanced"},
    )
    response_field: str = Field("llm_response", description="Field name for LLM response in output")
    allow_blank_input_fields: list[str] = Field(
        default_factory=list,
        description=(
            "Declared required_input_fields whose present string value may be empty or whitespace. "
            "Use only when the prompt explicitly handles unavailable text. Does not permit missing fields, "
            "non-nullable nulls, other types, or additional template visibility; omitted/empty keeps blank rejection."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )

    # Single-prompt structured output. These are the top-level lift of the
    # per-query structured-output surface (QueryDefinition.response_format /
    # QueryDefinition.output_fields): single-prompt mode has no query entry to
    # carry them, so they live on the config itself and are rejected when
    # ``queries`` is set (each query owns its own pair there). Semantics are
    # identical to the multi-query surface — structured mode lowers
    # output_fields into an API-native json_schema response_format; standard
    # mode appends the field contract to the prompt and requests json_object —
    # except the extracted fields land UNPREFIXED (no query name exists).
    response_format: ResponseFormat = Field(
        ResponseFormat.STANDARD,
        description=(
            "Single-prompt response format mode (standard JSON object vs. enforced json_schema). "
            "Multi-query mode declares response_format per query instead."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )
    output_fields: list[OutputFieldConfig] | None = Field(
        None,
        min_length=1,
        description=(
            "Typed structured-output field definitions for single-prompt mode (None = unstructured "
            "response). Multi-query mode declares output_fields per query instead."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )

    input_checks: list[ResultCheck] | None = Field(
        None,
        min_length=1,
        max_length=64,
        strict=True,
        description=(
            "Named Boolean admission checks on the actual entry row, before any per-row model request. "
            "All must return true; false, non-Boolean or row-data evaluation errors route a nonretryable failure via on_error. "
            "Checks do not widen prompt visibility. Operation startup preflight remains separate. Omit to preserve existing behavior."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )

    result_checks: list[ResultCheck] | None = Field(
        None,
        min_length=1,
        max_length=64,
        strict=True,
        description=(
            "Named Boolean expression postconditions on the completed output row, including extracted fields. "
            "All must return the Boolean true before downstream release; false, a non-Boolean result or a row-data "
            "evaluation error produces a nonretryable transform error via on_error. Does not add fields to the prompt "
            "or prove semantic correctness. Omit to preserve existing behavior."
        ),
        json_schema_extra={"composer_tier": "advanced"},
    )

    @field_validator("result_checks", "input_checks")
    @classmethod
    def _distinct_result_check_names(cls, checks: list[ResultCheck] | None) -> list[ResultCheck] | None:
        if checks is not None and len({check.name for check in checks}) != len(checks):
            raise ValueError("Check names must be distinct within each input_checks or result_checks list")
        return checks

    # Image inputs (docs/specs/2026-08-25-llm-image-input-design.md §4):
    # absent (None) is exactly today's text-only behavior. Each entry names a
    # row column holding a payload-store blob ref (str or list[str]); its image
    # format comes from a literal or a per-row mime column, resolved at message
    # assembly time (image_inputs.resolve_image_parts), never here.
    # min_length=1: spec §4 requires entries "non-empty and distinct" — an
    # authored `image_inputs: []` is a mistake to catch at config-build time,
    # not a silent no-op alias for omitting the key entirely (fail-fast, per
    # AWSTextractInlineAnalysisConfig's "at least one output target" precedent).
    image_inputs: list[ImageInputConfig] | None = Field(
        None,
        min_length=1,
        max_length=20,
        description="Row columns to resolve as image message parts (absent = text-only)",
        json_schema_extra={"composer_tier": "advanced"},
    )
    max_image_bytes: int = Field(
        5_242_880,
        gt=0,
        le=20_971_520,
        description="Per-image byte cap (hard upper bound 20 MiB)",
        json_schema_extra={"composer_tier": "advanced"},
    )
    max_images_per_call: int = Field(
        20,
        gt=0,
        le=20,
        description="Maximum resolved images per LLM call (hard upper bound 20)",
        json_schema_extra={"composer_tier": "advanced"},
    )

    # File-based content with source paths for audit trail
    lookup: Annotated[
        dict[str, Any] | None,
        EmittedToOutput(
            "llm renders lookup values into every prompt it sends to the provider, which is recorded with the response",
            reject_at_validation=False,
        ),
    ] = Field(
        None,
        description="Lookup data loaded from YAML file",
        json_schema_extra={"composer_tier": "advanced"},
    )
    prompt_template_source: str | None = Field(None, description="Prompt template file path for audit (None if inline)")
    lookup_source: str | None = Field(None, description="Lookup file path for audit (None if no lookup)")
    system_prompt_source: str | None = Field(None, description="System prompt file path for audit (None if inline)")

    # Content identity shared by the resolved review event and every audited
    # call from this node. It binds system text and named effective queries;
    # individual rendered-template hashes remain query audit provenance.
    # None means this node has no Composer approval artifact.
    approved_prompt_artifact_hash: str | None = Field(
        None,
        description="Versioned approved effective prompt artifact hash",
        json_schema_extra={"composer_hidden": True},
    )

    # Pool configuration fields (flat - assembled into PoolConfig by pool_config property)
    pool_size: int = Field(
        1,
        ge=1,
        description="Number of concurrent requests (1 = sequential)",
        json_schema_extra={"composer_tier": "advanced"},
    )
    min_dispatch_delay_ms: int = Field(
        0,
        ge=0,
        description="Minimum dispatch delay in milliseconds",
        json_schema_extra={"composer_tier": "advanced"},
    )
    max_dispatch_delay_ms: int = Field(
        5000,
        ge=0,
        description="Maximum dispatch delay in milliseconds",
        json_schema_extra={"composer_tier": "advanced"},
    )
    backoff_multiplier: float = Field(
        2.0,
        gt=1.0,
        description="Backoff multiplier on capacity error",
        json_schema_extra={"composer_tier": "advanced"},
    )
    recovery_step_ms: int = Field(
        50,
        ge=0,
        description="Recovery step in milliseconds",
        json_schema_extra={"composer_tier": "advanced"},
    )
    max_capacity_retry_seconds: int = Field(
        3600,
        gt=0,
        description="Max seconds to retry capacity errors",
        json_schema_extra={"composer_tier": "advanced"},
    )

    @property
    def pool_config(self) -> PoolConfig | None:
        """Get pool configuration if pooling is enabled.

        Returns None if pool_size <= 1 (sequential mode).
        Otherwise returns a PoolConfig built from flat fields.

        Returns:
            PoolConfig instance or None if sequential mode.
        """
        if self.pool_size <= 1:
            return None
        return PoolConfig(
            pool_size=self.pool_size,
            min_dispatch_delay_ms=self.min_dispatch_delay_ms,
            max_dispatch_delay_ms=self.max_dispatch_delay_ms,
            backoff_multiplier=self.backoff_multiplier,
            recovery_step_ms=self.recovery_step_ms,
            max_capacity_retry_seconds=self.max_capacity_retry_seconds,
        )

    @model_validator(mode="after")
    def _validate_pool_knobs(self) -> LLMConfig:
        """Enforce PoolConfig's cross-field invariants inside ``model_validate``.

        The flat pool fields are range-checked individually, but PoolConfig's
        cross-field rules used to run only when ``pool_config`` was first read
        (``LLMTransform.__init__``), so a contradiction escaped ``from_dict`` and
        later surfaced as a raw PoolConfig ValidationError echoing the input.
        A minimum delay above the maximum is contradictory whatever the pool
        size, so it is refused in sequential mode too; the AIMD viability rules
        apply only when a pool will be built (``pool_size > 1``).
        """
        validate_pool_delay_invariants(
            min_dispatch_delay_ms=self.min_dispatch_delay_ms,
            max_dispatch_delay_ms=self.max_dispatch_delay_ms,
            recovery_step_ms=self.recovery_step_ms,
            pooled=self.pool_size > 1,
        )
        return self

    @field_validator("max_tokens", mode="before")
    @classmethod
    def reject_boolean_max_tokens(cls, value: object) -> object:
        """Reject booleans before Pydantic converts them into integer budgets."""
        if isinstance(value, bool):
            raise ValueError("max_tokens must be an integer, not a boolean")
        return value

    @field_validator("response_field")
    @classmethod
    def validate_response_field(cls, v: str) -> str:
        """Validate response_field is a valid Python identifier."""
        if not v or not v.strip():
            raise ValueError("response_field must be non-empty")
        if not v.isidentifier():
            raise ValueError(f"response_field must be a valid Python identifier, got {v!r}")
        return v

    @field_validator("queries", mode="before")
    @classmethod
    def _inject_mapping_query_names(cls, value: Any) -> Any:
        """Inject the mapping key as each query's ``name`` for the mapping form.

        The two accepted authoring forms are asymmetric under ``extra=forbid``:
        a mapping value legitimately omits ``name`` (the key supplies it) while a
        list entry must carry its own. This before-validator injects the key into
        each raw mapping value so the resulting :class:`QueryDefinition` carries a
        populated ``name`` (mapping key wins over any name in the value, matching
        the historical mapping-form semantics). List input and already-typed
        values pass through untouched; the list-form ``name`` requirement is
        enforced in ``resolve_queries`` as a safe configuration error.
        """
        if isinstance(value, dict):
            injected: dict[Any, Any] = {}
            for key, definition in value.items():
                if isinstance(definition, dict):
                    injected[key] = {**definition, "name": key}
                else:
                    injected[key] = definition
            return injected
        return value

    @field_validator("prompt_template")
    @classmethod
    def validate_prompt_template(cls, v: str | None) -> str | None:
        """Validate prompt_template is non-empty and syntactically valid."""
        if v is None:
            return None
        if not v or not v.strip():
            raise ValueError("prompt_template cannot be empty")
        # Validate template syntax at config time
        try:
            PromptTemplate(v)
        except TemplateSourceTooLarge as e:
            raise PromptTemplateRefusal(template_size_refusal("prompt_template", e.size_bytes, e.limit_bytes)) from e
        except TemplateTooDeeplyNested as e:
            raise PromptTemplateRefusal(template_nesting_refusal("prompt_template")) from e
        except TemplateNumberLiteralTooLong as e:
            raise PromptTemplateRefusal(template_number_literal_refusal("prompt_template")) from e
        except TemplateError as e:
            raise ValueError(f"Invalid Jinja2 template: {e}") from e
        return v

    @field_validator("allow_blank_input_fields", mode="before")
    @classmethod
    def _validate_blank_input_field_names(cls, value: object) -> list[str]:
        from elspeth.contracts.identifiers import validate_field_names

        if type(value) is list:
            names = value
        elif type(value) is tuple:
            names = list(value)
        else:
            raise ValueError("allow_blank_input_fields must be a list or tuple of exact field-name strings")
        if any(type(name) is not str for name in names):
            raise ValueError("allow_blank_input_fields must contain exact field-name strings")
        return list(validate_field_names(names, "allow_blank_input_fields", strip=False))

    @model_validator(mode="after")
    def _validate_blank_input_permissions(self) -> LLMConfig:
        undeclared = set(self.allow_blank_input_fields) - set(self.required_input_fields or ())
        if undeclared:
            raise ValueError(f"allow_blank_input_fields must be a subset of required_input_fields; undeclared: {sorted(undeclared)}")
        return self

    @model_validator(mode="after")
    def _validate_approved_prompt_artifact(self) -> LLMConfig:
        """Refuse runtime configs whose interpretation hash anchor drifted."""
        queries = tuple((spec.name, spec.template) for spec in self.resolved_queries()) if self.queries is not None else None
        if self.prompt_template is None and (queries is None or any(template is None for _, template in queries)):
            # Attribute this prerequisite to the absent field. Composer may
            # have withheld a provisioned inline blob at authoring time; its
            # partial validator must distinguish that from unrelated model
            # errors without inventing replacement prompt content.
            raise ValidationError.from_exception_data(
                type(self).__name__,
                [{"type": "missing", "loc": ("prompt_template",), "input": self.prompt_template}],
            )
        expected_hash = approved_prompt_artifact_hash(
            prompt_template=self.prompt_template, system_prompt=self.system_prompt, queries=queries
        )
        if self.approved_prompt_artifact_hash is not None and self.approved_prompt_artifact_hash != expected_hash:
            raise ValueError(
                "approved_prompt_artifact_hash must match the effective prompt artifact; "
                f"expected {expected_hash!r}, got {self.approved_prompt_artifact_hash!r}"
            )
        return self

    def effective_template(self, override: str | None = None) -> str:
        """Return a validated query template, or the required node fallback."""
        template = override if override is not None else self.prompt_template
        if template is None:
            raise ValueError("Query requires prompt_template or its own template override")
        return template

    @model_validator(mode="after")
    def _validate_cross_query_rules(self) -> LLMConfig:
        """Run cross-query validation at config-parse time (safe-failure placement).

        The per-query shape is already enforced by ``QueryDefinition`` /
        ``OutputFieldConfig``. The *cross-query* rules — list-form name presence,
        duplicate names, reserved-suffix collisions, cross-query output-key
        collisions, and legacy positional variables — live in
        ``resolve_queries``. Running that normalizer here (rather than only later
        in ``LLMTransform.__init__``) means a malformed structured-query draft
        raises ``ValueError`` *inside* ``model_validate``, which ``from_dict``
        wraps into the redacted-safe ``PluginConfigError`` category (§5.3) instead
        of escaping as a bare ``ValueError`` / 500.

        Only *validation* moves earlier; the frozen ``QuerySpec`` runtime
        resolution still happens in ``LLMTransform.__init__`` (the second call is
        idempotent). This validator is deliberately scoped to config-shape errors:
        it resolves typed queries and checks the complete generated-name
        inventory (structured, raw-response and operational names) under every
        query mode and structured stem. It does not catch or reshape any
        exception, so a genuine framework failure would still propagate.
        """
        if self.queries is None:
            return self
        unique_query_generated_fields(tuple(self.resolved_queries()), self.response_field)
        return self

    @model_validator(mode="after")
    def _validate_generated_input_requirements(self) -> LLMConfig:
        """Reject self-consumption before suggesting upstream declarations."""
        if self.query_input_mode == QueryInputMode.ORDERED:
            if not isinstance(self.queries, list):
                raise ValueError("ordered query_input_mode requires list-form queries")
            self.ordered_query_plan()
            return self
        if self.queries is None:
            return self
        specs = self.resolved_queries()
        required = set(self.declared_input_fields)
        required.update(self.schema_config.required_fields or ())
        source_row_columns = _memoized_per_template(multi_query_source_row_columns)
        for spec in specs:
            required.update(source_row_columns(self.effective_template(spec.template)))
        conflicts = multi_query_generated_input_conflicts(specs, self.response_field, required)
        if conflicts:
            raise ValueError(multi_query_generated_input_message(conflicts))
        return self

    def resolved_queries(self) -> list[QuerySpec]:
        """Resolve the configured query representation under its explicit mode."""
        if self.queries is None:
            raise ValueError("No multi-query configuration")
        return resolve_queries(self.queries, allow_empty_inputs=self.query_input_mode == QueryInputMode.ORDERED)

    def ordered_query_plan(self) -> OrderedQueryPlan:
        """One dependency definition shared by authoring validation and runtime."""
        specs = tuple(self.resolved_queries())
        original_only = set(self.declared_input_fields) | set(self.schema_config.required_fields or ()) | set(self.image_input_fields)
        source_row_columns = _memoized_per_template(multi_query_source_row_columns)
        for spec in specs:
            original_only.update(source_row_columns(self.effective_template(spec.template)))
        return compile_ordered_query_plan(
            specs, self.response_field, frozenset(original_only), list_form=isinstance(self.queries, list), pool_size=self.pool_size
        )

    def external_query_inputs(self, spec: QuerySpec) -> frozenset[str]:
        """Bindings supplied at node entry, excluding ordered internal edges.

        For one query; a loop over queries uses ``external_inputs_by_query``.
        """
        if self.query_input_mode == QueryInputMode.UPSTREAM:
            return frozenset(spec.input_fields.values())
        return self.external_inputs_by_query()[spec.name]

    def external_inputs_by_query(self) -> dict[str, frozenset[str]]:
        """``external_query_inputs`` for every query, compiling the ordered plan once.

        The per-query validators loop over every query; calling
        ``external_query_inputs`` inside that loop recompiled the whole
        ordered plan per query (O(queries^2) template parses).
        """
        if self.query_input_mode == QueryInputMode.UPSTREAM:
            return {spec.name: frozenset(spec.input_fields.values()) for spec in self.resolved_queries()}
        plan = self.ordered_query_plan()
        return {spec.name: external for spec, external in zip(plan.specs, plan.external_by_query, strict=True)}

    @model_validator(mode="after")
    def _validate_single_mode_structured_output(self) -> LLMConfig:
        """Enforce the top-level structured-output rules (single-prompt mode only).

        Multi-query mode declares ``response_format``/``output_fields`` per
        query (``QueryDefinition``); the top-level pair is single-prompt-only,
        so combining either with ``queries`` is rejected rather than silently
        ignored. In single mode: structured with nothing to enforce is an
        authoring mistake (the json_schema is built FROM output_fields), and a
        suffix that collides with the response/operational fields the
        transform itself writes would be destroyed on emission.
        """
        if self.queries is not None:
            if self.output_fields is not None:
                raise ValueError(
                    "output_fields at the config top level is a single-prompt option; "
                    "multi-query mode declares output_fields on each queries entry"
                )
            if self.response_format is not ResponseFormat.STANDARD:
                raise ValueError(
                    "response_format at the config top level is a single-prompt option; "
                    "multi-query mode declares response_format on each queries entry"
                )
            return self
        if self.response_format is ResponseFormat.STRUCTURED and self.output_fields is None:
            raise ValueError("response_format='structured' requires output_fields: the enforced json_schema is built from them")
        if self.output_fields is not None:
            reserved = {f"{self.response_field}{suffix}" for suffix in LLM_GUARANTEED_SUFFIXES}
            seen: set[str] = set()
            for field in self.output_fields:
                if field.suffix in seen:
                    raise ValueError(f"Duplicate output field suffix '{field.suffix}'. Each output field must be unique")
                seen.add(field.suffix)
                if field.suffix in reserved:
                    raise ValueError(
                        f"Output field suffix '{field.suffix}' collides with the transform's own "
                        f"response/operational fields {sorted(reserved)}; choose another suffix "
                        "or rename response_field"
                    )
        return self

    @model_validator(mode="after")
    def _validate_authored_types_admit_the_written_types(self) -> LLMConfig:
        """An authored ``schema.fields`` type on a field this transform writes must admit the type it writes.

        The operator's type is the field's recorded declaration (ADR-050:
        operator > plugin), and every value the transform writes is checked
        against it. The transform writes each such field as one fixed type:
        the response and model as ``str``, and each nonnull ``output_fields``
        entry as the type its ``type`` binds at parse (``number`` is always a
        ``float``, ``integer`` an ``int``). An explicitly nullable output also
        needs an authored declaration that admits None. A declaration that type can never satisfy
        (``confidence: int`` over ``type: number``) would fail every row at
        run time with a message blaming a schema bug, so it is refused here,
        as the LLM source refuses the same contradiction. The rule is the one
        declared-type rule (``declared_type_name_admits``): an ``int`` output
        under a ``float`` declaration is admitted. An authored ``any`` admits
        everything. The one field written as ``any`` is ``<response>_usage``,
        the provider's token-usage mapping (or null): no scalar declaration
        admits a mapping, so anything but ``any`` over it is refused too.
        """
        authored = self.schema_config.fields if self.schema_config is not None else None
        if not authored:
            return self
        if self.queries is None:
            written = _llm_created_output_fields(self.response_field, "", self.output_fields or ())
        else:
            written = tuple(
                definition
                for spec in self.resolved_queries()
                for definition in _llm_created_output_fields(
                    f"{spec.name}_{self.response_field}", spec.structured_field_prefix, spec.output_fields or ()
                )
            )
        written_by_name = {definition.name: definition for definition in written}
        for field in authored:
            if field.name not in written_by_name or field.field_type == "any":
                continue
            definition = written_by_name[field.name]
            if definition.nullable and field.required and not field.nullable:
                raise ValueError(
                    f"LLM schema field {field.name!r} must admit null because its output_fields declaration is nullable; "
                    "declare it nullable or leave it out"
                )
            written_type = definition.field_type
            if written_type == "any":
                raise ValueError(
                    f"LLM schema field {field.name!r} is declared {field.field_type!r}, but this transform writes it as the "
                    f"provider's token-usage mapping (or null), which no {field.field_type!r} declaration admits; declare it "
                    f"'any' or leave it out"
                )
            if not declared_type_name_admits(field.field_type, written_type):
                raise ValueError(
                    f"LLM schema field {field.name!r} is declared {field.field_type!r}, but this transform always writes it "
                    f"as {written_type!r}, which that declaration never admits; declare it {written_type!r} or leave it out"
                )
        return self

    @model_validator(mode="after")
    def _validate_image_inputs_field_names_unique(self) -> LLMConfig:
        """Reject image_inputs entries that name the same row column twice.

        Each entry's ``field`` selects a distinct blob-ref column; a duplicate
        would resolve the same column twice into the assembled message with no
        defined ordering between the two resolutions.
        """
        if self.image_inputs is None:
            return self
        names: set[str] = set()
        duplicates: set[str] = set()
        for spec in self.image_inputs:
            if spec.field in names:
                duplicates.add(spec.field)
            names.add(spec.field)
        if duplicates:
            raise ValueError(f"Duplicate image_inputs field names: {sorted(duplicates)}. Each entry's field must be unique")
        return self

    def _field_extraction_templates(self) -> tuple[tuple[str, str], ...]:
        """Return (label, template) for every LLM Jinja2 template that can interpolate row data."""
        templates = [("prompt_template", self.prompt_template)] if self.prompt_template is not None else []
        if self.queries is not None:
            for spec in self.resolved_queries():
                if spec.template:
                    templates.append((f"query {spec.name!r} template", spec.template))
        return tuple(templates)

    @model_validator(mode="after")
    def _validate_template_row_access(self) -> LLMConfig:
        """Refuse row reads configuration can prove fail, under every declaration first.

        Two refusals, in this order (after-validators run in definition order,
        so both keep primacy over the declaration checks below and the planner
        never receives "declare `keys`" for ``row.keys()``):

        - the row used as an object (``describe_row_api_misuse``): a retired
          name (``row.contract``, ``row.to_dict``), a call on a row field
          (``row.keys()``, ``row['keys']()``) or an uncalled ``row.get``. A
          template row holds fields and one method, ``get``, under every
          declaration, so these fail or garble every row whatever the row
          holds, and ``[]`` does not admit them;
        - a computed key (``row[k]``, ``row.get(k)``, ``row | attr(k)``) names
          no field a declaration could cover. ``[]`` opts out of this one:
          the template then sees the whole row, where any key can resolve.

        A multi-query template is checked through both its ``row`` (the query
        context) and ``row.source_row`` (the row).
        """
        from elspeth.core.templates import describe_dynamic_row_access, describe_row_api_misuse, extract_jinja2_field_usage

        # Keyed by template label so each refusal names the slot at fault
        # (prompt_template or query '<name>' template), the field an author
        # or the planner repairs.
        misuses: dict[str, list[str]] = {}
        computed_keys: dict[str, list[str]] = {}
        for label, template in self._field_extraction_templates():
            try:
                extractions = [extract_jinja2_field_usage(template)]
            except TemplateSyntaxError as e:
                # An unparseable template cannot be proven free of dynamic row
                # access, so it must fail here — as the structured TemplateError
                # the constructor advertises, not a raw jinja2 exception.
                raise TemplateError(f"Invalid template syntax in {label}: {e}") from e
            if self.queries is not None:
                # A query renders with the row at row.source_row; the same reads
                # through it are refused the same way as through row.
                extractions.append(extract_jinja2_field_usage(template, row_attribute=_MULTI_QUERY_SOURCE_ROW))
            for extraction in extractions:
                if extraction.row_api_misuses:
                    misuses.setdefault(label, []).extend(extraction.row_api_misuses)
                if extraction.computed_key_accesses:
                    computed_keys.setdefault(label, []).extend(extraction.computed_key_accesses)

        if misuses:
            raise ValueError(f"LLM {', '.join(misuses)} {describe_row_api_misuse(kind for kinds in misuses.values() for kind in kinds)}")
        if not computed_keys or self.required_input_fields == []:
            return self
        raise ValueError(
            f"LLM {', '.join(computed_keys)} uses dynamic row field access "
            f"({describe_dynamic_row_access([key for keys in computed_keys.values() for key in keys])}). "
            "Dynamic row keys cannot be audited against options.required_input_fields. "
            "Use static row.field or row['field'] references, or set "
            "options.required_input_fields: [] only for an intentional computed key or whole-row read; a field-scoped prompt shield cannot credit it."
        )

    @model_validator(mode="after")
    def _validate_required_input_fields_declared(self) -> LLMConfig:
        """Require explicit field declaration when template references row fields.

        This enforces the "explicit contracts" pattern from ELSPETH's audit philosophy.
        If a template accesses row.field, the user MUST declare what fields are required.

        In multi-query mode, required fields are the row COLUMNS the queries
        read: the union of every query's input_fields values plus the literal
        ``row.source_row.<column>`` reads in each query's effective template
        (its override, else the node-level prompt_template). A query renders
        with ``row`` bound to its synthetic context, so its ``row.<variable>``
        names are bindings, not columns — suggesting them (or ``source_row``)
        handed the planner a declaration the DAG then rejected as missing
        upstream fields.

        Opt-out mechanism:
        - required_input_fields: [field_a, field_b]  # Declare specific requirements
        - required_input_fields: []                   # Explicit opt-out (accept runtime risk)

        Omitting required_input_fields entirely when template has row references is an error.
        This prevents "Drifting Goals" pattern where teams deploy without thinking about contracts.
        """
        # None means "not specified" - this triggers the check
        # Empty list [] means "explicit opt-out" - this is allowed
        fields_not_declared = self.required_input_fields is None

        if fields_not_declared:
            from elspeth.core.templates import extract_jinja2_fields, template_loads_name

            if self.queries is not None:
                # Multi-query mode: the row columns each query reads — its
                # input_fields values plus literal row.source_row.<column>
                # reads in its effective template. Never its row.<variable>
                # names: those are the query's own bindings.
                extracted: set[str] = set()
                source_row_columns = _memoized_per_template(multi_query_source_row_columns)
                external_inputs = self.external_inputs_by_query()
                for spec in self.resolved_queries():
                    extracted.update(external_inputs[spec.name])
                    effective_template = self.effective_template(spec.template)
                    extracted.update(source_row_columns(effective_template))
            else:
                # Single-query mode: detect row references in the template
                extracted = set(extract_jinja2_fields(self.effective_template()))
                if not extracted and template_loads_name(self.effective_template(), "row"):
                    # A whole-row form (``row | dictsort``, ``dict(row)``,
                    # ``{{ row }}``) names no field. Omitted declares none,
                    # so the row it shows is empty on every row (ADR-051).
                    raise ValueError(
                        "LLM prompt_template uses 'row' as a whole, but options.required_input_fields is not "
                        "declared, so the template's row holds no field and it renders empty on every row. "
                        "Declare the fields the template shows in options.required_input_fields, or set "
                        "options.required_input_fields: [] for the whole row."
                    )

            if extracted:
                required_fields = sorted(extracted)
                # The suggested value must be one ``validate_field_names`` will
                # accept. A bracket read returns its literal verbatim, so
                # ``{{ row["Original Header"] }}`` extracts a name no
                # declaration can carry; suggesting it hands the planner a
                # repair that is rejected on application. Offer the canonical
                # row key such a literal resolves to at render
                # (``SchemaContract.resolve_name`` accepts either spelling),
                # and drop a name with no declarable form at all
                # (elspeth-a9ba80cb0b).
                from elspeth.plugins.sources.field_normalization import declarable_field_name

                suggested_fields = sorted(
                    {entry for entry in (declarable_field_name(name) for name in required_fields) if entry is not None}
                )
                required_fields_json = json.dumps(suggested_fields)
                raise ValueError(
                    f"LLM prompt_template references row fields {required_fields} but "
                    f"options.required_input_fields is not declared.\n\n"
                    "You must explicitly declare field requirements inside the LLM node options:\n"
                    f"  options.required_input_fields: {required_fields_json}  # Require these fields\n"
                    "  options.required_input_fields: []                    # Intentional whole-row or computed-key access; field-scoped shields cannot credit it\n\n"
                    "Composer repair examples:\n"
                    f'  patch_node_options({{"node_id": "<node_id>", "patch": {{"required_input_fields": {required_fields_json}}}}})\n'
                    f"  set_pipeline/upsert_node: include options.required_input_fields={required_fields_json} on the llm node.\n\n"
                    "List the static row fields the template reads by their carried names. "
                    "This explicit declaration enables DAG validation to catch missing fields at config time."
                )
        return self

    @model_validator(mode="after")
    def _validate_required_input_fields_appear_in_template(self) -> LLMConfig:
        """Reject single-query configs that declare row fields the template never reads.

        Dual of `_validate_required_input_fields_declared`. That check catches the
        "template uses row.X but contract is undeclared" footgun. This check catches
        the inverse: fields declared for a template that never reads ``row`` at
        all, so no declared field can reach the prompt and every row receives the
        same static prompt.

        A template reads ``row`` when any read of it resolves from the context
        (``template_loads_name``): a named field (``row.x``) or the row as a whole
        (``row | dictsort``, ``{% for k, v in row | items %}``). Under ADR-051 the
        whole row a template sees is exactly the declared fields, so a whole-row
        form with a declared list interpolates those fields and passes. A ``row``
        the template binds itself (``{% set row = ... %}``, a loop variable, a
        macro parameter) is not the context row.

        Scope:
        - Single-query mode only (``queries is None``). Multi-query mode flows row
          data via per-query ``input_fields`` mappings, so the top-level template
          not reading ``row`` is not by itself diagnostic.
        - Empty ``required_input_fields: []`` (the whole-row opt-out) passes.
        - ``required_input_fields is None`` is handled by the sibling validator;
          this check only fires when fields are declared.
        """
        if self.queries is not None:
            return self
        if self.required_input_fields is None or len(self.required_input_fields) == 0:
            return self

        from elspeth.core.templates import template_loads_name

        if template_loads_name(self.effective_template(), "row"):
            return self

        declared = sorted(self.required_input_fields)
        declared_json = json.dumps(declared)
        example_interpolations = " ".join(f"{{{{ row.{f} }}}}" for f in declared)
        raise ValueError(
            f"LLM options.required_input_fields declares {declared} but the "
            "prompt_template never reads 'row', so no declared field reaches the prompt. "
            "Every row would receive the same static prompt and the model would "
            "have no row-specific context to reason about.\n\n"
            "Fix one of the following:\n"
            f"  (a) Reference the declared fields inside prompt_template using "
            f"Jinja2 row-namespace syntax, e.g. {example_interpolations}\n"
            "  (b) If every row is meant to receive the same prompt, remove "
            "options.required_input_fields: a template that reads no row field "
            "needs no declaration.\n\n"
            "Composer repair example:\n"
            f'  patch_node_options({{"node_id": "<node_id>", "patch": '
            f'{{"prompt_template": "<...includes {example_interpolations}...>"}}}})\n\n'
            f"Declared fields: {declared_json}."
        )

    @model_validator(mode="after")
    def _validate_template_variable_bindings(self) -> LLMConfig:
        """Reject templates whose names may be unbound on a render path.

        ``PromptTemplate.render`` supplies exactly ``{row, lookup}`` under
        StrictUndefined in BOTH modes — multi-query rendering wraps the
        query's synthetic context (its ``input_fields`` variables plus
        ``source_row``) under ``row`` (``_execute_one_query`` →
        ``render_with_metadata``). Two config-time-provable defects:

        * a top-level name outside ``{row, lookup}`` + environment globals that
          is not definitely assigned locally before every load (covers the
          legacy positional ``{{ input_N }}`` idiom, which is a bare name);
        * in multi-query mode, a ``row.<name>`` reference outside that
          query's ``input_fields`` keys + ``{source_row}`` raises
          ``Undefined variable`` when that query renders;
        * in multi-query mode with a non-empty ``required_input_fields``, a
          row COLUMN a query reads — an ``input_fields`` value or a literal
          ``row.source_row.<column>`` — outside ``declared_input_fields``
          (elspeth-a10d15055b; message shared with the composer twin through
          ``multi_query_undeclared_columns_message``);
        * in single-prompt mode, a ``row.<name>`` reference outside
          ``required_input_fields`` (elspeth-a9ba80cb0b). This limb is a
          CONTRACT check, not a proof of failure, and its wording must not
          borrow the multi-query branch's. A query renders a synthetic context,
          so an unbound name provably raises; single-prompt binds ``row`` to
          the declared fields only (ADR-051), so an undeclared reference fails
          every row at render as an undeclared read. ``required_input_fields``
          is the audited set the DAG checks against upstream guarantees and
          ``verify_declared_required_fields`` re-checks per row; this limb is
          the early, attributable form of that render failure. Skipped when the declaration is ``None``
          (the sibling validator above already rejects that with row
          references present) and when it is ``[]``, the documented opt-out.
          ``undeclared_row_fields`` owns the comparison; it drops undeclarable
          bracket literals and matches case variants, so the only remedy this
          limb ever names — declare the name, or rewrite the reference — always
          clears it. A genuinely OPTIONAL read guarded by ``is defined`` /
          ``| default()`` is the one shape with no honest repair here; none
          exists in the tree, and guard analysis is deliberately not attempted
          (``{% if row.x %}`` raises where ``{% if row.x is defined %}`` does
          not, one token apart).

        Each query's effective template is its ``template`` override when
        present, else the node-level ``prompt_template``; a node-level
        template no query falls back to never renders and is not checked
        (the shipped multi-query examples carry exactly that dead slot).
        YAML-authoring twin of the composer guards emitting
        ``prompt_template_unbound_variables`` /
        ``query_template_unbound_row_fields`` — the wording here mirrors
        those messages so the planner's repair patterns match both layers.

        Defined LAST deliberately: the dynamic-access and required-fields
        validators above carry their own opt-out guidance and must keep
        primacy over a plain binding error (after-validators run in
        definition order).
        """
        from elspeth.core.templates import extract_jinja2_field_usage
        from elspeth.plugins.sources.field_normalization import describe_undeclared_row_fields, undeclared_row_fields

        env = create_sandboxed_environment()

        def unbound_top_level(template: str) -> list[str]:
            # Field validators already compile-checked both template slots,
            # so parse cannot fail here; no TemplateSyntaxError handling.
            names = find_runtime_unbound_variables(env.parse(template))
            return sorted(names - _PROMPT_CONTEXT_NAMES - _PROMPT_GLOBAL_NAMES)

        if self.queries is None:
            unbound = unbound_top_level(self.effective_template())
            if unbound:
                names = ", ".join(f"'{name}'" for name in unbound)
                raise ValueError(
                    f"LLM prompt_template references {names}, which the prompt render context does not "
                    "define — row data is only available as 'row.<field>' and lookup data as "
                    "'lookup.<key>', so rendering fails with 'Undefined variable' at runtime and none of "
                    "the row's data reaches the model. Rewrite each row name as '{{ row.<field> }}' and declare that field in required_input_fields, or "
                    "'{{ lookup.<key> }}', or remove the reference."
                )
            if self.required_input_fields:
                undeclared = undeclared_row_fields(
                    extract_jinja2_field_usage(self.effective_template()).fields,
                    self.required_input_fields,
                )
                if undeclared:
                    fields = describe_undeclared_row_fields(undeclared)
                    declared_names = ", ".join(f"'{name}'" for name in sorted(self.required_input_fields))
                    raise ValueError(
                        f"LLM prompt_template reads {fields} under 'row', which "
                        f"options.required_input_fields does not declare — it declares {declared_names}. "
                        "required_input_fields IS this node's input contract: it is what the DAG checks "
                        "against the upstream producer's guarantees and what the engine verifies on every "
                        "row, and at render the template sees only the declared fields. A reference outside it "
                        "is required by nothing, so no producer is obliged to supply it, and every row fails the "
                        "whole node at render with 'Undeclared field'. "
                        f"{_UNDECLARED_ROW_FIELDS_REMEDY}"
                    )
            return self

        node_template_specs: list[str] = []
        context_names = _memoized_per_template(multi_query_context_names)
        for spec in self.resolved_queries():
            if spec.template is not None:
                template = spec.template
                source_desc = f"query '{spec.name}' template"
                unbound = unbound_top_level(template)
                if unbound:
                    names = ", ".join(f"'{name}'" for name in unbound)
                    raise ValueError(
                        f"Query '{spec.name}' template references {names}, which the multi-query render "
                        "context does not define — a query template sees only 'row' (this query's "
                        "input_fields variables plus 'row.source_row') and 'lookup', so rendering fails "
                        "with 'Undefined variable' at runtime. Rewrite each name as '{{ row.<variable> }}' "
                        "where <variable> is one of this query's input_fields keys, or bind it in "
                        "input_fields first."
                    )
            else:
                template = self.effective_template()
                source_desc = "the node-level prompt_template"
                node_template_specs.append(spec.name)

            bound = frozenset(spec.input_fields)
            unbound_fields = sorted(context_names(template) - bound)
            if unbound_fields:
                fields = ", ".join(f"'{name}'" for name in unbound_fields)
                bound_names = ", ".join(f"'{name}'" for name in sorted(bound))
                raise ValueError(
                    f"Query '{spec.name}' renders {source_desc}, which references {fields} under 'row', "
                    f"but this query's input_fields binds only {bound_names} (plus 'source_row'). At "
                    "render the query context contains exactly its input_fields variables, so each "
                    "unbound reference fails with 'Undefined variable' and the query errors for every "
                    "row. Add the missing variables to input_fields (template variable → row column), "
                    "rename the reference to a bound variable, or use 'row.source_row.<column>' for "
                    "direct row access only when the node also declares that column in required_input_fields."
                )

        if node_template_specs:
            unbound = unbound_top_level(self.effective_template())
            if unbound:
                names = ", ".join(f"'{name}'" for name in unbound)
                users = ", ".join(f"'{name}'" for name in node_template_specs)
                raise ValueError(
                    f"prompt_template references {names}, which the multi-query render context does not "
                    f"define — queries without a template override ({users}) render it with 'row' bound "
                    "to their input_fields variables (plus 'row.source_row') and 'lookup', so rendering "
                    "fails with 'Undefined variable' at runtime. Rewrite each name as "
                    "'{{ row.<variable> }}' with <variable> an input_fields key of every query that uses "
                    "this template, or give those queries template overrides."
                )

        # The binding checks above prove each query's template renders against
        # its synthetic context; this one proves the context itself can be BUILT
        # from a contracted row. ``build_template_context`` does
        # ``row[row_column]`` for every input_fields value, so with a non-empty
        # declaration each must be covered by the node's declared input fields
        # (``image_inputs`` columns included: the value is read in the parent,
        # from the full row) — otherwise edge validation checks only the
        # declaration, validates green, and every row fails the query with
        # template_context_failed (elspeth-a10d15055b). A template reading
        # ``row.source_row.<column>`` sees only ``required_input_fields``
        # (ADR-051), so those columns must be covered by it alone. Skipped for
        # None (the sibling validator above rejects that) and for [], the
        # documented opt-out.
        if self.required_input_fields:
            source_row_columns = _memoized_per_template(multi_query_source_row_columns)
            external_inputs = self.external_inputs_by_query()
            for spec in self.resolved_queries():
                effective_template = self.effective_template(spec.template)
                undeclared_columns = tuple(
                    sorted(
                        {
                            *undeclared_row_fields(external_inputs[spec.name], self.declared_input_fields),
                            *undeclared_row_fields(source_row_columns(effective_template), self.required_input_fields),
                        }
                    )
                )
                if undeclared_columns:
                    raise ValueError(multi_query_undeclared_columns_message(spec.name, undeclared_columns, self.required_input_fields))
        return self

    @property
    def declared_input_fields(self) -> frozenset[str]:
        """``required_input_fields`` plus every REQUIRED ``image_inputs`` field/format_field.

        Mirrors ``AWSTextractInlineAnalysisConfig.declared_input_fields``: a
        required image input column is consumed the same as any other authored
        input column, so the DAG must see it in the requiredness contract even
        though nothing in ``prompt_template`` interpolates it.

        An image the author marked ``required: false`` is NOT declared: the
        plugin treats its absence as a valid row and sends the call without it
        (``image_inputs.resolve_image_parts``), and its ``format_field`` is read
        only when the image is present. Declaring it made the engine refuse
        that valid row before ``process()`` (a run abort, and after R2 a routed
        ``missing_field``). The column is still READ when present, so
        ``LLMTransform.consumed_input_fields`` keeps it (``image_input_fields``).
        """
        if self.image_inputs is None:
            return super().declared_input_fields
        required_image_fields = {
            name for spec in self.image_inputs if spec.required for name in (spec.field, spec.format_field) if name is not None
        }
        return super().declared_input_fields | frozenset(required_image_fields)

    def header_spelled_row_lookups(self) -> dict[str, str]:
        """Every row lookup the node makes by a spelling other than the field it declares: literal -> declared field.

        The reads ``_validate_template_variable_bindings`` admits as a header
        spelling of a declared field (``header_spelled_row_lookups``): a
        single-query prompt's row reads against ``required_input_fields``,
        and per query its ``input_fields`` columns against the declared input
        fields and its ``row.source_row`` columns against
        ``required_input_fields``. None under the ``[]`` opt-out or an absent
        declaration, where nothing is checked against a declaration. The
        transform publishes them (``TransformProtocol.header_spelled_lookups``)
        for the build to prove each can resolve on an arriving row.
        """
        from elspeth.core.templates import extract_jinja2_field_usage
        from elspeth.plugins.sources.field_normalization import header_spelled_row_lookups

        if not self.required_input_fields:
            return {}
        if self.queries is None:
            return header_spelled_row_lookups(extract_jinja2_field_usage(self.effective_template()).fields, self.required_input_fields)
        lookups: dict[str, str] = {}
        source_row_columns = _memoized_per_template(multi_query_source_row_columns)
        external_inputs = self.external_inputs_by_query()
        for spec in self.resolved_queries():
            lookups.update(header_spelled_row_lookups(external_inputs[spec.name], self.declared_input_fields))
            lookups.update(
                header_spelled_row_lookups(source_row_columns(self.effective_template(spec.template)), self.required_input_fields)
            )
        return lookups

    @property
    def image_input_fields(self) -> frozenset[str]:
        """Every column an ``image_inputs`` entry reads — ``field`` and ``format_field``, required or not."""
        if self.image_inputs is None:
            return frozenset()
        return frozenset(name for spec in self.image_inputs for name in (spec.field, spec.format_field) if name is not None)
