"""JSONExplode deaggregation transform.

Transforms one row containing an array field into multiple rows, one for each
element in the array. This is the inverse of aggregation (1-to-N expansion).

ROW FAILURES:

A wrong-typed array_field (anything but a list/tuple: str, mapping, None, a
number) and an empty array are facts about one row's data. process() RETURNS a
non-retryable ``TransformResult.error()`` for each (``invalid_input``, with
``error_type: wrong_type`` for the type case), and the node's ``on_error``
routes the row. It returns rather than raises because a TypeError or KeyError
escaping process() matches no conversion clause in the engine and aborts the
run (ADR-008 §"TIER_1 registration is load-bearing", Correction 2026-08-21).
The value is never coerced: iterating a str or a mapping would fabricate rows
the operator never supplied.

``array_field`` is a DECLARED INPUT (``declared_input_fields``): the transform
cannot run on a row without it. The build refuses a pipeline whose upstream
certainly omits it; behind an observed or open upstream the engine settles each
row before ``process()`` — a row that lacks the field is a fact about that row
and is routed via ``on_error`` with reason ``missing_field`` (ADR-013 Amendment
2026-09-27). It used to reach ``row[array_field]`` as a raw KeyError that ended
the run. Being a declaration, it is spelled as rows carry the field (the
field-name spelling rule): a header spelling of a carried field is refused.

JSONExplodeConfig extends DataPluginConfig (not TransformDataConfig), so it
does not accept ``required_input_fields``. ``on_success`` and ``on_error`` are
set at the pipeline settings layer (TransformSettings), as for every transform.

OUTPUT DECLARATION (ADR-050):

The fields this transform creates are declared before the first row, in every
schema mode: ``output_field`` is ``any`` and nullable (an array element can be
anything, including null) and the index field (``index_field``, default
``item_index``) is ``int``. An operator type in
``schema.fields`` takes precedence (``page: int`` pins the element type, and
the engine routes an emission whose element is not an int). The declaration is
stamped on every emitted contract, so a heterogeneous array — or two rows
whose arrays hold different element types — records one contract, and nothing
is inferred from the elements themselves.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.batch_runtime import TimeBoundedCall
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.contract_propagation import narrow_contract_to_output
from elspeth.contracts.errors import PluginContractViolation
from elspeth.contracts.field_collision import detect_field_collisions
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import DataPluginConfig, PluginConfigError
from elspeth.plugins.infrastructure.local_work import local_call_seconds
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.field_normalization import is_normalized_field_name

if TYPE_CHECKING:
    from elspeth.contracts.plugin_assistance import PluginAssistance
    from elspeth.contracts.plugin_semantics import InputSemanticRequirements


def _build_json_explode_input_requirements(
    *,
    array_field: str,
) -> InputSemanticRequirements:
    from elspeth.contracts.plugin_semantics import (
        FieldSemanticRequirement,
        InputSemanticRequirements,
        SemanticValueType,
        UnknownSemanticPolicy,
    )

    return InputSemanticRequirements(
        fields=(
            FieldSemanticRequirement(
                field_name=array_field,
                accepted_content_kinds=frozenset(),
                accepted_text_framings=frozenset(),
                requirement_code="json_explode.array_field.list",
                accepted_value_types=frozenset({SemanticValueType.LIST}),
                severity="high",
                # WARN, not FAIL. No plugin declares SemanticValueType.LIST as
                # a fact — it appears only here, as a requirement — so FAIL made
                # json_explode unwireable from EVERY producer, including the
                # ones that declare nothing about this field at all (a json or
                # csv source), which are precisely the producers that DO put a
                # real list in the row. That was elspeth-7a2c9a24c3: the gate
                # rejected this transform's actual use case.
                #
                # That gap follows from the row model and no declaration can
                # close it. ELSPETH's atomic unit is one row and a row field
                # holds a DISCRETE value. Neither type vocabulary has a list:
                # the schema DSL is str/int/float/bool/any (schema.py:39) and
                # the runtime contract is int/str/float/bool/NoneType/datetime/
                # object (type_normalization.py:25), closed because a field type
                # must be checkpoint-serializable. A list is never a resting
                # field value — it rides in an ``any`` field only for as long as
                # it takes deaggregation to explode it into rows, and an
                # ``any``/``object`` field SKIPS type validation outright
                # (schema_contract.py:270-272).
                #
                # So LIST is coherent as a REQUIREMENT (this transform really
                # does need a real list at the instant it explodes) yet
                # structurally undeclarable as a FACT: nothing in the type
                # system can assert it. Declaring LIST for an ``any`` field to
                # satisfy the requirement would trade a fail-closed
                # false-reject for a false-accept and misstate the row contract.
                #
                # ADR-008 §Alternative 3 and ADR-014 §Tier classification draw
                # the line this sits on: a DECLARATION LIE is Tier 1 and must
                # crash, but a wrong VALUE is not that. A non-list here is one
                # row's value with no plugin having lied — nothing can declare
                # the property in the first place. ADR-003 §Validation Semantics
                # already skips static validation when a schema is dynamic; WARN
                # keeps that posture but discloses the gap rather than staying
                # silent.
                #
                # Note the module docstring: this transform never coerces a
                # wrong type. For a list-shaped field the source cannot
                # validate the type — the DSL types it ``any``, which
                # validates nothing. So the static checkpoints (source schema,
                # this gate) are blind to it by construction, and the only
                # real one is process(), which detects a non-list at the row
                # boundary and returns a non-retryable ``wrong_type`` error
                # that the node's on_error routes. Holding the static gate at
                # FAIL rejected every valid pipeline to pre-empt a case that
                # surfaces per row, with an explicit diagnostic, when it does
                # occur.
                #
                # WARN softens exactly that case and nothing else: it grades
                # UNKNOWN — an ABSTAINING producer — as an advisory, and never
                # touches CONFLICT.
                #
                # A CONFLICT remains a hard error, and that is not a gap in the
                # above — it is the other half of it. Every producer that
                # DECLARES a type for a field it writes declares STR: the llm
                # source and transform (``llm.response_field.string``) and
                # web_scrape (``web_scrape.content.*``, which provably encodes
                # a str). Pointing array_field at one of those fields is a
                # pipeline in which ``process`` below fails every row as
                # ``wrong_type``, so refusing it at authoring time is correct
                # rather than a false reject.
                #
                # This does NOT make json_explode unwireable, and the
                # distinction is load-bearing: ``_find_producer_facts`` matches
                # facts to requirements by EXACT FIELD NAME, so the refusal
                # binds only when array_field IS the declared string field. A
                # list-bearing field alongside it carries no facts, compares
                # UNKNOWN, and stays authorable under the WARN above. The
                # blocked wiring and the supported one are different edges, not
                # different verdicts on the same edge.
                # Pinned by TestWebScrapeValueTypeDeclarationSideEffect and
                # test_llm_response_field_cannot_feed_json_explode_array_field.
                #
                # Restore FAIL if a producer ever declares LIST honestly.
                #
                # SCOPE WARNING: unknown_policy applies to the whole
                # requirement, not per dimension. This one constrains ONLY
                # accepted_value_types (content_kinds and text_framings are
                # empty above), so WARN covers exactly the undeclarable case
                # argued here. If you add a content-kind or text-framing
                # constraint to this requirement it silently inherits WARN and
                # none of the reasoning above applies to it — split it into a
                # second FieldSemanticRequirement with its own policy instead.
                unknown_policy=UnknownSemanticPolicy.WARN,
                configured_by=("array_field",),
            ),
        ),
    )


# The default of max_expand_group_width; the longest call is stated for it.
_MAX_ROWS_IN_CALL_ESTIMATE = 100_000


class JSONExplodeConfig(DataPluginConfig):
    """Configuration for JSON explode transform.

    Requires 'schema' in config to define input/output expectations.
    Use 'schema: {mode: observed}' for dynamic field handling.

    Extends DataPluginConfig (not TransformDataConfig), so it does not accept
    ``required_input_fields``. Routing fields (on_success, on_error) are owned
    by TransformSettings at the pipeline settings layer, not plugin options;
    on_error routes the rows process() fails (see module docstring).

    _plugin_component_type overrides DataPluginConfig (None) because this
    config extends DataPluginConfig directly, bypassing TransformDataConfig.

    Attributes:
        array_field: Name of the array field to explode (required)
        output_field: Name for the exploded element (default: "item")
        include_index: Whether to include the index field (default: True)
        index_field: Name for the emitted index (default: "item_index")
    """

    _plugin_component_type: ClassVar[str | None] = "transform"

    array_field: str = Field(..., description="Name of the array field to explode")
    output_field: str = Field(default="item", description="Name for the exploded element")
    include_index: bool = Field(default=True, description="Whether to include the element index field")
    index_field: str = Field(
        default="item_index",
        description="Name for the emitted element index; set a distinct name when chaining explodes over nested arrays",
    )

    @field_validator("array_field")
    @classmethod
    def _validate_array_field(cls, v: str, info: Any) -> str:
        if not v or not v.strip():
            raise ValueError(f"{info.field_name} must be non-empty")
        return v

    @field_validator("output_field", "index_field")
    @classmethod
    def _validate_output_identifier(cls, v: str, info: Any) -> str:
        if not v or not v.strip():
            raise ValueError(f"{info.field_name} must be non-empty")
        if not v.isidentifier():
            raise ValueError(f"{info.field_name} must be a valid Python identifier, got {v!r}")
        return v

    @model_validator(mode="after")
    def _reject_field_collision(self) -> JSONExplodeConfig:
        if self.output_field == self.array_field:
            raise ValueError(f"output_field and array_field must differ, both are '{self.output_field}'")
        if self.include_index and self.array_field == self.index_field:
            raise ValueError(
                f"array_field={self.array_field!r} conflicts with index_field "
                "when include_index=True — the generated index would overwrite the very "
                "column being exploded. Set a different index_field or include_index=False."
            )
        if self.include_index and self.output_field == self.index_field:
            raise ValueError(
                f"output_field={self.output_field!r} conflicts with index_field "
                "when include_index=True — the index would overwrite the exploded item"
            )
        return self

    @model_validator(mode="after")
    def _require_statically_resolvable_array_field_when_output_contract_depends_on_it(self) -> JSONExplodeConfig:
        """Fail closed when static output-contract derivation cannot resolve aliases.

        Runtime row access can resolve original headers through ``PipelineRow.contract``,
        but constructor-time contract propagation only sees normalized schema metadata.
        When guaranteed fields or explicit schema fields participate in output-contract
        derivation, the consumed array field must already be expressed in that same
        normalized namespace.
        """
        static_output_inputs: set[str] = set(self.schema_config.guaranteed_fields or ())
        if self.schema_config.fields is not None:
            static_output_inputs.update(field.name for field in self.schema_config.fields)

        if static_output_inputs and self.array_field not in static_output_inputs:
            raise ValueError(
                "array_field must use the normalized field name when schema declares "
                "guaranteed_fields or explicit fields for output-contract propagation. "
                f"Got {self.array_field!r}; known normalized fields are {sorted(static_output_inputs)!r}."
            )

        return self


class JSONExplode(BaseTransform, TimeBoundedCall):
    """Explode a JSON array field into multiple rows.

    This is a deaggregation transform that expands one input row into multiple
    output rows, one for each element in the array field. The creates_tokens=True
    flag signals to the engine that new token IDs should be created for each
    output row with parent linkage to the input token.

    Config options:
        schema: Required. Schema for input/output (use {mode: observed} for any fields)
        array_field: Required. Name of the array field to explode
        output_field: Name for the exploded element (default: "item")
        include_index: Whether to include the index field (default: True)
        index_field: Name for the emitted index (default: "item_index")

    Example:
        Input:  {"id": 1, "items": [{"name": "a"}, {"name": "b"}]}
        Output: [
            {"id": 1, "item": {"name": "a"}, "item_index": 0},
            {"id": 1, "item": {"name": "b"}, "item_index": 1},
        ]

    ROW FAILURES (see module docstring):
        - array_field is not a list/tuple: returns a non-retryable
          ``invalid_input``/``wrong_type`` error, routed by on_error.
        - array_field is an empty list: returns a non-retryable
          ``invalid_input`` error ("empty array"), routed by on_error.
        - array_field is absent from the row: the engine refuses the row before
          ``process()`` (declared input) and routes it by on_error as
          ``missing_field``.
    """

    # array_field is the INPUT column being exploded; output_field and index_field are emitted.
    output_naming_config_keys = frozenset({"output_field", "index_field"})
    name = "json_explode"
    declares_all_new_fields = True
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:7174be43108cffad"
    config_model = JSONExplodeConfig
    usage_when_to_use: str = (
        "Use when one JSON array field in each row must become multiple rows, with the surrounding "
        "row context copied to every emitted array item."
    )
    usage_when_not_to_use: str = (
        "Not for object flattening or batch aggregation: map object fields explicitly with "
        "field_mapper, or choose an aggregation plugin when many input rows must become one result."
    )
    example_use: str = """transform:
  plugin: json_explode
  options:
    array_field: items
    output_field: item
    include_index: true
    schema:
      mode: observed
"""
    capability_tags: tuple[str, ...] = ("json", "array", "fan-out", "deaggregation")
    creates_tokens = True  # CRITICAL: enables new token creation for deaggregation
    preserves_input_values = True

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 backward invariant."""
        return {
            "schema": {"mode": "observed"},
            "array_field": "json_explode_items",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        """Initialize the JSONExplode transform.

        Args:
            config: Configuration dict containing array_field and optional settings

        Raises:
            PluginConfigError: If required config is missing or invalid
        """
        if "on_success" in config:
            raise PluginConfigError(
                "JSONExplode does not accept 'on_success' in plugin options. "
                "Set routing at the settings layer with transforms[].on_success.",
                plugin_class="JSONExplodeConfig",
                component_type="transform",
            )
        super().__init__(config)
        cfg = JSONExplodeConfig.from_dict(config, plugin_name=self.name)
        self._array_field = cfg.array_field
        self._output_field = cfg.output_field
        self._include_index = cfg.include_index
        self._index_field = cfg.index_field
        # The array field is the one column this transform cannot run without:
        # a declared input, so the build and the engine's pre-process check
        # settle its presence (see module docstring), never a KeyError in process().
        self.declared_input_fields = frozenset({cfg.array_field})

        # Sibling fields are duplicated onto every emitted element row (the
        # plugin's own assistance text says so); only the consumed array field
        # is dropped. Same extras-firewall gap line_explode carried
        # (elspeth-15c72686f2). An original-header spelling cannot name the
        # normalized key removed at runtime, so the static declaration
        # abstains while process() resolves that key from row lineage.
        self.forwards_input_fields = is_normalized_field_name(cfg.array_field)
        self.removed_input_fields = frozenset({cfg.array_field}) if self.forwards_input_fields else frozenset()

        # Declare output fields for centralized collision detection in TransformExecutor.
        fields = [cfg.output_field]
        if cfg.include_index:
            fields.append(cfg.index_field)
        self.declared_output_fields = frozenset(fields)

        self._schema_config = cfg.schema_config

        self.input_schema, self.output_schema = self._create_schemas(
            cfg.schema_config,
            "JSONExplode",
            adds_fields=True,
        )
        self._output_schema_config = self._build_json_explode_output_schema_config(cfg)

    def input_semantic_requirements(self) -> InputSemanticRequirements:
        return _build_json_explode_input_requirements(array_field=self._array_field)

    def forward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Inject one valid item so the value-preservation harness reaches emission."""
        return [self._augment_invariant_probe_row(probe, field_name=self._array_field, value=["probe-item"])]

    @classmethod
    def get_agent_assistance(
        cls,
        *,
        issue_code: str | None = None,
    ) -> PluginAssistance | None:
        from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance

        if issue_code is None:
            return PluginAssistance(
                plugin_name="json_explode",
                issue_code=None,
                summary="Deaggregate a list-valued field — emits one row per array element, preserving sibling fields and optionally adding an index field (index_field, default item_index).",
                composer_hints=(
                    ComposerHint(
                        "Feed array_field from a source that natively parses structured data — a json source reading nested arrays puts a real list in the row.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Type that field 'any' in the source schema and give json_explode schema {mode: observed}. ELSPETH rows hold discrete values, so the schema DSL has no list type; 'any' is how a list rides to the explode. See examples/json_explode.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "A JSON-looking STRING is not an array_field, and there is no transform that parses one into a list — the value must arrive list-shaped from the source.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Single-query LLM responses are strings, so do not wire response_field directly to json_explode.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Sibling fields are duplicated onto every emitted row — that's by design for fan-out lineage.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "When chaining json_explode over nested arrays, give the inner node a distinct index_field (e.g. sub_index): the default item_index collides with the outer node's index and fails every row.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        if issue_code != "json_explode.array_field.list":
            return None
        return PluginAssistance(
            plugin_name="json_explode",
            issue_code="json_explode.array_field.list",
            summary=(
                "json_explode expands a field that is already a real list-shaped "
                "pipeline value. A string is not a valid array_field, even when it "
                "contains JSON-looking text."
            ),
            suggested_fixes=(
                "Read the data with a source that parses structure natively — a json source over nested arrays delivers a real list. Type the field 'any' in the source schema and give json_explode schema {mode: observed}; examples/json_explode is the working shape.",
                "Do not look for a parser transform to convert JSON text into a list — none exists, and type_coerce only targets int/float/bool/str. Change where the data enters the pipeline instead.",
                "For single-query llm output, do not wire response_field directly to json_explode; the response_field is a string.",
            ),
        )

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        """Exercise the real array-consumption path for the backward invariant."""
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name=self._array_field,
                value=["only-item"],
            )
        ]

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """``output_field`` is ``any`` (nullable): an element can be anything; ``index_field`` is ``int``."""
        created = [FieldDefinition(name=self._output_field, field_type="any", required=True, nullable=True)]
        if self._include_index:
            created.append(FieldDefinition(name=self._index_field, field_type="int", required=True, nullable=False))
        return tuple(created)

    def _build_json_explode_output_schema_config(self, cfg: JSONExplodeConfig) -> SchemaConfig:
        """Build output schema config excluding array_field.

        JSONExplode removes array_field from output and adds output_field
        (and optionally index_field). The base _build_output_schema_config()
        incorrectly retains array_field in guaranteed_fields.
        """
        base_guaranteed = set(cfg.schema_config.guaranteed_fields or ())
        output_field_defs = cfg.schema_config.fields

        # Remove array_field from output guarantees (it's consumed at runtime)
        base_guaranteed.discard(cfg.array_field)

        if cfg.schema_config.fields is not None:
            # An authored declaration wins; the plugin's own declaration
            # (created_output_fields) fills in the created fields it does
            # not name. In observed mode the config carries no fields and
            # the stamp reads created_output_fields directly.
            kept_fields = tuple(field for field in cfg.schema_config.fields if field.name != cfg.array_field)
            authored = {field.name for field in kept_fields}
            extra_fields = tuple(field for field in self.created_output_fields() if field.name not in authored)
            output_field_defs = (*kept_fields, *extra_fields)

        # Add declared output fields (output_field + optionally index_field)
        output_fields = base_guaranteed | self.declared_output_fields

        # Preserve None-vs-empty-tuple semantics: None = abstain, () = explicitly empty.
        # If upstream declared guarantees or we computed non-empty output, declare explicitly.
        upstream_declared = cfg.schema_config.guaranteed_fields is not None
        if upstream_declared or output_fields:
            guaranteed_fields_result = tuple(sorted(output_fields))
        else:
            guaranteed_fields_result = None

        return SchemaConfig(
            mode=cfg.schema_config.mode,
            fields=output_field_defs,
            guaranteed_fields=guaranteed_fields_result,
            audit_fields=cfg.schema_config.audit_fields,
            required_fields=cfg.schema_config.required_fields,
        )

    @property
    def longest_call_seconds(self) -> float:
        """For an array as wide as an expansion may be by default."""
        return local_call_seconds(output_rows=_MAX_ROWS_IN_CALL_ESTIMATE)

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        """Explode array field into multiple rows.

        Args:
            row: Input row containing the array field
            ctx: Plugin context

        Returns:
            TransformResult.success_multi with one row per array element, or a
            non-retryable TransformResult.error for a wrong-typed or empty
            array_field

        Raises:
            PluginContractViolation: If output_field or index_field would
                overwrite a field already present in the row (Tier 2: the
                engine converts it into a routed, non-retryable error)
        """
        # Direct access: array_field is a declared input, so the engine refused
        # (routed or, for a proven field, aborted on) any row lacking it before
        # process() ran (see module docstring).
        array_value = row[self._array_field]

        # Contract enforcement: array_field must be list or tuple.
        # PipelineRow deep-freezes data (list→tuple), so both are valid.
        # Strings/dicts are iterable but would produce garbage - fail explicitly.
        if not isinstance(array_value, (list, tuple)):
            # A wrong-typed value is a ROW-level failure, not a run-level one:
            # it is a fact about this row's data, identical in kind to the
            # empty-array rejection below, so it takes the same routable exit.
            # Raising a TypeError here instead would abort the whole run: it
            # matches no conversion clause in the engine and escapes every
            # catch site (ADR-008 Correction 2026-08-21, elspeth-181db83da7;
            # see the module docstring). A raised PluginContractViolation, by
            # contrast, is converted and routed. Not coerced: a str or
            # dict is not a list, and iterating one would fabricate rows
            # (one per character, or per key) that the operator never supplied.
            return TransformResult.error(
                {
                    "reason": "invalid_input",
                    "field": self._array_field,
                    "error_type": "wrong_type",
                    "error": f"must be a list, got {type(array_value).__name__}",
                },
                retryable=False,
            )

        row_data = row.to_dict()
        if self._array_field in row_data:
            normalized_array_field = self._array_field
        else:
            # row[self._array_field] above already validated resolvability.
            normalized_array_field = row.contract.resolve_name(self._array_field)
        collisions = detect_field_collisions(set(row_data) - {normalized_array_field}, self.declared_output_fields)
        if collisions:
            raise PluginContractViolation(
                f"Transform '{self.name}' would overwrite existing input fields {collisions}. "
                "This is a pipeline configuration error — the transform's output fields collide with fields already present in the row."
            )
        base = {k: v for k, v in row_data.items() if k != normalized_array_field}

        # Empty array: nothing to deaggregate — quarantine with clear audit trail
        if len(array_value) == 0:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._array_field, "error": "empty array"},
                retryable=False,
            )

        # Explode array into multiple rows
        # Deep copy base for each row to prevent cross-row mutation via shared
        # nested references (e.g., downstream mutating row["metadata"]["key"]
        # would corrupt sibling rows if they shared the same dict object).
        output_rows: list[dict[str, Any]] = []
        for i, item in enumerate(array_value):
            output = copy.deepcopy(base)
            output[self._output_field] = item
            if self._include_index:
                output[self._index_field] = i
            output_rows.append(output)

        fields_added = [self._output_field]
        if self._include_index:
            fields_added.append(self._index_field)

        if len(output_rows) > 1:
            first_keys = set(output_rows[0].keys())
            for i, output_row in enumerate(output_rows[1:], start=1):
                row_keys = set(output_row.keys())
                if row_keys != first_keys:
                    raise ValueError(
                        f"Multi-row output has heterogeneous schema: "
                        f"row 0 has fields {sorted(first_keys)}, "
                        f"row {i} has fields {sorted(row_keys)}"
                    )

        # The output contract: the input contract narrowed to the emitted
        # keys, with every created field carrying its DECLARED contract
        # (output_field 'any' nullable, index_field int, or the operator's
        # type) rather than anything inferred from this row's elements.
        output_contract = narrow_contract_to_output(
            input_contract=row.contract,
            output_row=output_rows[0],
        )
        output_contract = self._apply_declared_output_field_contracts(output_contract)
        output_contract = self._align_output_contract(output_contract)

        return TransformResult.success_multi(
            [PipelineRow(r, output_contract) for r in output_rows],
            success_reason={
                "action": "transformed",
                "fields_added": fields_added,
                "fields_removed": [self._array_field],
            },
        )

    def close(self) -> None:
        """No resources to release."""
        pass
