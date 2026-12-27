"""PassThrough transform plugin.

Passes rows through unchanged. Useful for testing and debugging pipelines.

IMPORTANT: Transforms use allow_coercion=False to catch upstream bugs.
If the source outputs wrong types, the transform crashes immediately.
"""

import copy
from typing import Any

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult


class PassThroughConfig(TransformDataConfig):
    """Configuration for passthrough transform.

    Requires 'schema' in config to define input/output expectations.
    Use 'schema: {mode: observed}' for dynamic field handling.
    """


class PassThrough(BaseTransform):
    """Pass rows through unchanged.

    Use cases:
    - Testing pipeline wiring without modification
    - Debugging data flow (add logging in subclass)
    - Placeholder for future transform logic

    Config options:
        schema: Required. Schema for input/output (use {mode: observed} for any fields)
    """

    name = "passthrough"
    declares_all_new_fields = True
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:19e098745500b0d8"
    config_model = PassThroughConfig
    usage_when_to_use: str = (
        "Use as an explicit wiring, schema, or debugging boundary when a pipeline stage should emit an unchanged copy of every input row."
    )
    usage_when_not_to_use: str = (
        "Not for a business transformation, filtering, or enrichment: choose the plugin that performs "
        "the required data change instead of adding an inert stage."
    )
    example_use: str = """transform:
  plugin: passthrough
  options:
    schema:
      mode: observed
"""
    capability_tags: tuple[str, ...] = ("wiring", "schema", "debugging")

    # ADR-007: PassThrough emits a deep copy of the input row unchanged, so every
    # input field is present on every emitted row. Canonical pass-through exemplar.
    passes_through_input = True
    # elspeth-e6e552ce34: the deep copy also means no forwarded VALUE is ever
    # rewritten — canonical value-preservation exemplar too.
    preserves_input_values = True

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Deep-copies each row unchanged for wiring or debugging stages.",
                composer_hints=(
                    ComposerHint(
                        "Use passthrough only when you need a named stage that preserves every input field.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "It does not rename, drop, coerce, filter, or add fields; choose another transform for data changes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use schema.mode=observed for flexible wiring, or an explicit schema to enforce upstream shape.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = PassThroughConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)

        self._schema_config = cfg.schema_config
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)
        self.input_schema, self.output_schema = self._create_schemas(cfg.schema_config, "PassThrough")

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 §Clause 4 invariant harness."""
        return {"schema": {"mode": "observed"}}

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        """Return row unchanged (deep copy to prevent mutation).

        Args:
            row: Input row data
            ctx: Plugin context

        Returns:
            TransformResult with unchanged row data

        Raises:
            PluginContractViolation: Raised by executor if row fails input schema
                validation. This indicates a bug in the upstream source/transform.
        """
        # The operator's schema.fields types the fields it declares; the ONE
        # stamp writes that declaration onto the emitted contract (ADR-050
        # Decision 2). The strict input check already admitted each value.
        output_contract = self._align_output_contract(self._apply_declared_output_field_contracts(row.contract))
        return TransformResult.success(
            PipelineRow(copy.deepcopy(row.to_dict()), output_contract),
            success_reason={"action": "passthrough"},
        )

    def close(self) -> None:
        """No resources to release."""
        pass
