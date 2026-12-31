"""NullSource - a source that yields nothing.

Used by resume operations where row data comes from the payload store,
not from the original source. Satisfies PipelineConfig.source typing
while actual row data is retrieved separately.
"""

from collections.abc import Iterator
from typing import Any

from pydantic import ConfigDict

from elspeth.contracts import Determinism, PluginSchema, SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.plugins.infrastructure.base import BaseSource


class NullSourceSchema(PluginSchema):
    """Dynamic/observed schema for NullSource - accepts any row structure.

    Since NullSource yields no rows, the schema never validates anything.
    This exists only to satisfy the SourceProtocol.output_schema requirement.

    CRITICAL: Must set extra="allow" to be recognized as an observed schema.
    The DAG validator checks `len(model_fields) == 0 AND model_config["extra"] == "allow"`
    to identify observed schemas (see dag.py:_is_observed_schema). Without this,
    NullSourceSchema would be treated as an explicit schema with zero fields,
    causing resume graph validation to fail when downstream transforms have
    explicit input schemas.
    """

    model_config = ConfigDict(extra="allow")


class NullSource(BaseSource):
    """A source that yields no rows.

    Used during resume when row data comes from the payload store.
    The source slot in PipelineConfig must be filled, but the source
    is never actually called during resume - rows are retrieved from
    stored payloads instead.

    This source is deterministic (always yields nothing) and requires
    no configuration. The schema for type restoration comes from the
    original run's audit trail, not from NullSource.
    """

    name = "null"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:75b441d9065e9935"
    config_model = None  # NullSource requires no config (resume-only)
    determinism = Determinism.DETERMINISTIC
    output_schema: type[PluginSchema] = NullSourceSchema
    # NullSource yields no rows, so it never quarantines - but set to satisfy protocol
    _on_validation_failure: str = "discard"

    usage_when_to_use: str | None = (
        "Use only while reconstructing a graph for resume: this placeholder emits zero rows, while the original run's audit "
        "trail supplies the schema and stored payloads supply row data."
    )
    usage_when_not_to_use: str | None = (
        "Do not use for new ingestion or placeholder data. Web Composer hides this internal resume-only source."
    )
    example_use: str | None = """sources:
  resume_placeholder:
    plugin: "null"
    on_success: output
"""
    capability_tags: tuple[str, ...] = ("internal", "resume", "placeholder")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Resume-only source placeholder that emits no rows.",
                composer_hints=(
                    ComposerHint(
                        "Do not choose null for new ingestion; it yields zero rows by design.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Use null only for resume/internal workflows where rows come from stored payloads.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Downstream schemas are restored from the original audit trail, not from NullSource output.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "If you have been asked to generate source rows yourself, do not pick `null` — this source emits zero rows and is reserved for resume operations that read from the payload store.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Choose `csv`, `json`, or `text` instead.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Bind a generated blob to it via `create_blob` plus `set_source_from_blob`.",
                        frozenset({"create_blob", "set_source_from_blob"}),
                    ),
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        """Initialize NullSource.

        Args:
            config: Configuration dict. Must include 'on_success' with the
                original source's sink name. NullSource requires no other
                specific config, but BaseSource expects schema config. If
                not provided, defaults to dynamic schema since NullSource
                never validates rows anyway.

        """
        config_copy = dict(config)
        if "schema" not in config_copy:
            config_copy["schema"] = {"mode": "observed"}
        super().__init__(config_copy)
        # Set _schema_class to satisfy protocol, but resume will use stored schema from audit trail
        self._schema_class = NullSourceSchema
        # on_success is injected by the caller (cli.py resume path or instantiation bridge)

    def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
        """Yield no rows.

        Resume operations retrieve row data from the payload store,
        not from this source.

        Args:
            ctx: Plugin context (unused).

        Returns:
            Empty iterator.
        """
        return iter([])

    def close(self) -> None:
        """No resources to close."""
        pass
