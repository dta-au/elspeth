"""Tests for the ToolDeclaration primitive and the create_blob migration.

Ticket: elspeth-6c9972ccbf (Composer tools — ToolDeclaration paradigm).

Step 1 introduces ``ToolDeclaration`` and migrates ``create_blob`` as the
exemplar. The migration must be byte-identity-preserving — the schema the LLM
sees pre- and post-migration is identical — and the declaration's invariants
must crash early when violated (see the ``engine-patterns-reference`` skill
§Offensive Programming Examples).

These tests guard the migration's correctness independent of the import-time
parity assertions in ``_dispatch.py``: parity asserts the declaration agrees
with the registry as it stands today; these tests pin the post-migration
shape (so a future refactor cannot silently re-author the LLM-facing schema).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from elspeth.contracts.blobs import ALLOWED_MIME_TYPES
from elspeth.contracts.composer_provider_request import FrozenToolDefinition, ToolDefinition
from elspeth.web.composer.redaction import (
    CreateBlobArgumentsModel,
    SetSourceArgumentsModel,
    SetSourceFromBlobArgumentsModel,
    UpdateBlobArgumentsModel,
)
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools.blobs import (
    _CREATE_BLOB_DECLARATION,
    _DELETE_BLOB_DECLARATION,
    _LIST_COMPOSER_BLOBS_DECLARATION,
    _UPDATE_BLOB_DECLARATION,
    _WIRE_BLOB_INLINE_REF_DECLARATION,
    BlobIdArgumentsModel,
)
from elspeth.web.composer.tools.declarations import (
    ToolDeclaration,
    ToolKind,
    assert_unique_names,
    derive_blob_store_only_names,
    derive_cacheable_names,
    derive_handler_map_for,
    derive_name_set_for,
    derive_tool_definitions_by_name,
)
from elspeth.web.composer.tools.sources import _SET_SOURCE_FROM_BLOB_DECLARATION

_EXPECTED_CREATE_BLOB_DEFINITION: dict[str, object] = {
    "name": "create_blob",
    "description": (
        "Create a new file (blob) from inline content. "
        "Use this to create seed input files (URLs, JSON, CSV snippets) "
        "mid-conversation without requiring manual upload. Returns the new blob's `blob_id`, `filename`, `mime_type`, "
        "`content_hash`, `size_bytes`, and `originated_in` (`this_tool_call`: the blob was authored by "
        "this call, not uploaded)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename for the blob (e.g. 'urls.csv', 'seed.json').",
            },
            "mime_type": {
                "type": "string",
                "enum": sorted(ALLOWED_MIME_TYPES),
                "description": "MIME type of the content.",
            },
            "content": {
                "type": "string",
                "description": "The file content as a string.",
            },
            "description": {
                "type": "string",
                "description": "Optional description of the file's purpose.",
            },
        },
        "required": ["filename", "mime_type", "content"],
        "additionalProperties": False,
    },
}


_EXPECTED_UPDATE_BLOB_DEFINITION: dict[str, object] = {
    "name": "update_blob",
    "description": (
        "Replace an assistant text file only if neither the saved pipeline nor the draft uses it. For file_inject, ask the user to upload the "
        "changed file and connect that upload with wire_blob_inline_ref. For other user files, bound files, PDFs or images, use "
        "create_blob and connect the new file. Keeps name and MIME type; content you write makes the file yours, not the user's, "
        "so binding it as a source needs the user's review. Returns `blob_id`, `filename`, `mime_type`, `content_hash`, "
        "`size_bytes`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to update.",
            },
            "content": {
                "type": "string",
                "description": "New file content.",
            },
        },
        "required": ["blob_id", "content"],
        "additionalProperties": False,
    },
}


_EXPECTED_DELETE_BLOB_DEFINITION: dict[str, object] = {
    "name": "delete_blob",
    "description": (
        "Delete an unbound blob belonging to the assistant and its storage. Neither the draft nor the saved pipeline may use it. "
        "For changes, use create_blob and connect the new file. Delete the old file in a later turn. Only the user can "
        "delete a user file, on the page. Returns the deleted `blob_id` and `deleted`: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to delete.",
            },
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
}


class TestCreateBlobMigration:
    """The declaration stays pinned except for its shared MIME authority."""

    def test_get_tool_definitions_emits_expected_create_blob_definition(self) -> None:
        """The LLM-facing schema derives MIME values from the shared contract."""
        definitions = get_tool_definitions()
        create_blob = next(d for d in definitions if d["name"] == "create_blob")
        assert create_blob == _EXPECTED_CREATE_BLOB_DEFINITION

    def test_declaration_binds_create_blob_arguments_model(self) -> None:
        assert _CREATE_BLOB_DECLARATION.binding.model is CreateBlobArgumentsModel

    def test_declaration_kind_is_blob_mutation(self) -> None:
        assert _CREATE_BLOB_DECLARATION.kind is ToolKind.BLOB_MUTATION

    def test_declaration_blob_kwarg_shape(self) -> None:
        """create_blob is blob-store-only (never advances CompositionState)."""
        assert _CREATE_BLOB_DECLARATION.blob_store_only is True

    def test_declaration_is_not_cacheable(self) -> None:
        """Mutations are forbidden from being cacheable; create_blob is no exception."""
        assert _CREATE_BLOB_DECLARATION.cacheable is False


class TestUpdateBlobMigration:
    """update_blob migration: byte-identity + correct kind (BLOB_MUTATION, store-only)."""

    def test_get_tool_definitions_emits_expected_update_blob_definition(self) -> None:
        definitions = get_tool_definitions()
        update_blob = next(d for d in definitions if d["name"] == "update_blob")
        assert update_blob == _EXPECTED_UPDATE_BLOB_DEFINITION

    def test_declaration_binds_update_blob_arguments_model(self) -> None:
        assert _UPDATE_BLOB_DECLARATION.binding.model is UpdateBlobArgumentsModel

    def test_declaration_kind_is_blob_mutation(self) -> None:
        assert _UPDATE_BLOB_DECLARATION.kind is ToolKind.BLOB_MUTATION

    def test_declaration_blob_kwarg_shape(self) -> None:
        """update_blob is blob-store-only (never advances CompositionState)."""
        assert _UPDATE_BLOB_DECLARATION.blob_store_only is True


class TestDeleteBlobMigration:
    """delete_blob migration: byte-identity + correct kind (BLOB_MUTATION, store-only)."""

    def test_get_tool_definitions_emits_expected_delete_blob_definition(self) -> None:
        definitions = get_tool_definitions()
        delete_blob = next(d for d in definitions if d["name"] == "delete_blob")
        assert delete_blob == _EXPECTED_DELETE_BLOB_DEFINITION

    def test_declaration_binds_blob_id_arguments_model(self) -> None:
        assert _DELETE_BLOB_DECLARATION.binding.model is BlobIdArgumentsModel

    def test_declaration_blob_kwarg_shape(self) -> None:
        """delete_blob removes a row; blob-store-only (never advances CompositionState)."""
        assert _DELETE_BLOB_DECLARATION.blob_store_only is True


class TestSetSourceFromBlobMigration:
    """set_source_from_blob migration: byte-identity + correct kwarg shape (no blob-store-only)."""

    def test_get_tool_definitions_emits_expected_set_source_from_blob_definition(self) -> None:
        from elspeth.web.composer.tools._common import (
            _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
        )
        from elspeth.web.composer.tools.sources import _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE

        expected = {
            "name": "set_source_from_blob",
            "description": (
                "Wire a blob as the pipeline source. Resolves the blob's storage path internally and infers the source plugin from its "
                "MIME type. Use 'options' for plugin-specific config (e.g., 'column' and 'schema' for text sources). Rebinding with the "
                "same plugin: omit 'options' to reuse settings except file-specific ones. Check what was kept. The binding and reviews "
                "follow the new file. Supplied options replace all settings. Set on_validation_failure outside options. "
                "A drawn output edge follows on_success or disappears for a processing connection. "
                "Inspect first. If refused, check the named setting and "
                "send options for the new file. Stored delimiters and formats stay. Column guarantees can drop. "
                "Check unverified settings yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "blob_id": {"type": "string", "description": "Blob ID to use as source."},
                    "source_name": {
                        "type": "string",
                        "description": "Source root name to bind. Defaults to 'source'.",
                    },
                    "plugin": {
                        "type": "string",
                        "description": "Source plugin override (e.g. 'csv'). Inferred from MIME type if omitted.",
                    },
                    "on_success": {
                        "type": "string",
                        "description": (
                            "Published connection. Match a downstream 'input', 'branches' value or 'sink_name' by name, not node ID."
                        ),
                        "examples": ["raw_url_rows", "csv_rows", "fetched_text"],
                    },
                    "on_validation_failure": {
                        "type": ["string", "null"],
                        "description": _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
                    },
                    "options": {
                        "type": "object",
                        "description": (
                            "Plugin-specific config (merged with blob path). Required fields vary by plugin: "
                            "text sources need 'column' (output field name) and 'schema' (e.g., {mode: 'observed'})."
                            + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE
                        ),
                    },
                },
                "required": ["blob_id", "on_success"],
                "additionalProperties": False,
            },
        }
        definitions = get_tool_definitions()
        emitted = next(d for d in definitions if d["name"] == "set_source_from_blob")
        assert emitted == expected

    def test_declaration_binds_set_source_from_blob_arguments_model(self) -> None:
        assert _SET_SOURCE_FROM_BLOB_DECLARATION.binding.model is SetSourceFromBlobArgumentsModel

    def test_declaration_kind_is_blob_mutation(self) -> None:
        """Despite changing CompositionState, set_source_from_blob is dispatched via the blob path
        (its handler reads session_engine + session_id from ToolContext to resolve the blob row)."""
        assert _SET_SOURCE_FROM_BLOB_DECLARATION.kind is ToolKind.BLOB_MUTATION

    def test_declaration_blob_kwarg_shape(self) -> None:
        """set_source_from_blob does not WRITE a blob — not store-only (it advances
        CompositionState by setting the source)."""
        assert _SET_SOURCE_FROM_BLOB_DECLARATION.blob_store_only is False


class TestStep2RegistryAggregation:
    """The blob-mutation declarations are aggregated into _REGISTERED_TOOLS at import time."""

    def test_all_blob_mutation_tools_are_declared(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        declared = {d.name for d in _REGISTERED_TOOLS if d.kind is ToolKind.BLOB_MUTATION}
        expected = {
            "create_blob",
            "report_composer_bug",
            "update_blob",
            "delete_blob",
            "set_source_from_blob",
            "set_source_from_blobs",
            "wire_blob_inline_ref",
        }
        assert declared == expected

    def test_registered_tools_count_at_least_five(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        # Step 2 registered blob-mutation tools. Step 3 adds more tiers
        # (discovery first); the count strictly grows as tiers migrate.
        assert len(_REGISTERED_TOOLS) >= 5

    def test_request_interpretation_review_is_not_a_normal_tool_declaration(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        assert "request_interpretation_review" not in {d.name for d in _REGISTERED_TOOLS}


class TestStep3DiscoveryTierMigration:
    """All 13 discovery tools must carry declarations with byte-identical schemas.

    Each tool's ``json_schema`` field on its ``ToolDeclaration`` must round-trip
    through ``derive_tool_definitions_by_name`` to the same JSON shape the
    LLM saw before the migration. The fixed-expected-dict comparisons below
    pin that shape so a future drift cannot silently re-author the LLM-facing
    schema.
    """

    def _get(self, name: str) -> ToolDefinition:
        return next(d for d in get_tool_definitions() if d["name"] == name)

    def test_list_sources(self) -> None:
        assert self._get("list_sources") == {
            "name": "list_sources",
            "description": (
                "List available source plugins. Each entry summarizes its options in `config_fields` "
                "(name, type, required, description, default per option), usage guidance, "
                "and `secret_requirements`. "
                "The result's `prohibited` array names any source categorically banned from "
                "the web authoring surface by security policy, with its closed reason and "
                "explanation — cite it when a user asks why a specific plugin is unavailable. "
                "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
                "only for a fact it lacks. Call get_plugin_schema for a chosen plugin's option contract and hints."
            ),
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_list_sources_description_states_config_fields_not_name_and_summary(self) -> None:
        """The listing already carries config_fields; the description must say so."""
        description = self._get("list_sources")["description"]
        assert "config_fields" in description
        assert "with name and summary" not in description

    def test_list_transforms(self) -> None:
        assert self._get("list_transforms") == {
            "name": "list_transforms",
            "description": (
                "List available transform plugins as a selection index: each entry carries only `name`, "
                "`description`, `capability_tags`, `web_config_authority` and `policy_capabilities` "
                "(`capability`, `control_role`, `blocks_positive_detection`), with no configuration. "
                "Use `details_tool` (get_plugin_schema) for one plugin's configuration and "
                "get_plugin_assistance for its guidance. "
                "The result's `prohibited` array names any transform categorically banned from "
                "the web authoring surface by security policy, with its closed `reason` and "
                "`explanation` — cite it when a user asks why a specific plugin is unavailable. "
                "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
                "only for a fact it lacks."
            ),
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_list_transforms_description_states_an_index_without_configuration(self) -> None:
        description = self._get("list_transforms")["description"]
        assert "selection index" in description
        assert "config_fields" not in description
        assert "`details_tool` (get_plugin_schema)" in description

    def test_list_sinks(self) -> None:
        assert self._get("list_sinks") == {
            "name": "list_sinks",
            "description": (
                "List available sink plugins. Each entry summarizes its options in `config_fields` "
                "(name, type, required, description, default per option), usage guidance, "
                "and `secret_requirements`. "
                "The result's `prohibited` array names any sink categorically banned from "
                "the web authoring surface by security policy, with its closed reason and "
                "explanation — cite it when a user asks why a specific plugin is unavailable. "
                "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
                "only for a fact it lacks. Call get_plugin_schema for a chosen plugin's option contract and hints."
            ),
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_list_sinks_description_states_config_fields_not_name_and_summary(self) -> None:
        description = self._get("list_sinks")["description"]
        assert "config_fields" in description
        assert "with name and summary" not in description

    def test_get_plugin_schema(self) -> None:
        assert self._get("get_plugin_schema") == {
            "name": "get_plugin_schema",
            "description": (
                "Get a plugin's configuration schema. Both `data` shapes share `json_schema`, `knob_schema`, `composer_hints`, "
                "`aggregation_output_modes`, `usage_when_not_to_use`, `web_config_authority`, `secret_requirements`. Compact results add"
                " `plugin_id` and `schema_hash`. Full results add `name`, `plugin_type` and `description`. `usage_when_not_to_use` is "
                "binding on selection. It may come from a profile and is null if none applies. `web_config_authority` tells you how to "
                "configure the plugin (`user_configurable` — author raw `options` directly; `user_configurable_with_policy` — author raw"
                " `options` the same way; `operator_profiled` — supply `options.profile` and any other required public fields. Leave "
                "profile-managed settings alone)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "plugin_type": {
                        "type": "string",
                        "enum": ["source", "transform", "sink"],
                        "description": "Plugin type.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Plugin name (e.g. 'csv').",
                    },
                },
                "required": ["plugin_type", "name"],
                "additionalProperties": False,
            },
        }

    def test_get_expression_grammar(self) -> None:
        assert self._get("get_expression_grammar") == {
            "name": "get_expression_grammar",
            "description": "Get the expression syntax reference for gate conditions, value_transform expressions and LLM result_checks. The result carries the full reference text under `grammar`.",
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_explain_validation_error(self) -> None:
        assert self._get("explain_validation_error") == {
            "name": "explain_validation_error",
            "description": "Get a human-readable explanation of a validation error with suggested fixes. Pass the entry's `error_code` "
            "first. A full `message` or embedded code can also match. Returns the `error_text` echoed, an `explanation`, "
            "a `suggested_fix`, and — when the text matched a closed code — the `error_code`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "error_text": {
                        "type": "string",
                        "description": "Prefer the exact error_code. You can also pass the full message.",
                    },
                },
                "required": ["error_text"],
                "additionalProperties": False,
            },
        }

    def test_get_plugin_assistance(self) -> None:
        assert self._get("get_plugin_assistance") == {
            "name": "get_plugin_assistance",
            "description": (
                "Retrieve plugin-owned guidance for a source, transform, or sink. Two modes by ``issue_code``:\n  * Omit ``issue_code`` "
                "(or pass null) to get discovery-time guidance     — a `summary` of the plugin and its `composer_hints`. Check "
                "get_plugin_schema for profile-specific hints. `examples`     may also be populated in this mode — it is plugin-defined,"
                " not exclusive     to failure mode.\n  * Pass an ``issue_code`` (validators emit these as requirement_code     on "
                "semantic_contracts entries) to get failure-time guidance —     `summary`, `suggested_fixes` (strings), and `examples` "
                "with a `title`. Either `before` or `after` can be null.\nEvery result names the `plugin_name` and `plugin_type` it "
                "describes; a plugin with no published guidance returns `summary` null and empty lists."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "plugin_type": {
                        "type": "string",
                        "enum": ["source", "transform", "sink"],
                        "description": "Plugin family. 'source', 'transform', or 'sink'.",
                    },
                    "plugin_name": {
                        "type": "string",
                        "description": "Plugin name (e.g. 'csv', 'web_scrape', 'database').",
                    },
                    "issue_code": {
                        "type": ["string", "null"],
                        "description": (
                            "Optional. Stable issue identifier owned by the plugin "
                            "for failure-time guidance. Omit or pass null for "
                            "discovery-time guidance."
                        ),
                    },
                },
                "required": ["plugin_type", "plugin_name"],
                "additionalProperties": False,
            },
        }

    def test_list_models(self) -> None:
        assert self._get("list_models") == {
            "name": "list_models",
            "description": "List available LLM model identifiers. Without a provider "
            "filter, returns provider names and counts. With a provider filter, "
            "returns matching model IDs (capped at limit). For provider='openrouter/' "
            "the returned slugs are normalised to OpenRouter's HTTP API form "
            "(without the litellm-internal 'openrouter/' routing prefix) — these "
            "are the values to put directly in `model:`. Result `data` carries "
            "`providers` (provider name → model count) with `total_models` and a "
            "`hint` on narrowing the query when no filter is given, or `models` with "
            "`count` (matches found) and `truncated` (true when the limit cut the "
            "list) with a filter.",
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {
                        "type": "string",
                        "description": "Provider prefix to filter by (e.g. 'openrouter/', 'azure/'). "
                        "Omit to get a provider summary instead of individual models.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max models to return (default 50).",
                        "minimum": 1,
                        "default": 50,
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        }

    def test_get_audit_info(self) -> None:
        assert self._get("get_audit_info") == {
            "name": "get_audit_info",
            "description": (
                "Return facts about ELSPETH's Landscape audit trail. Call this BEFORE answering any user question that mentions audit "
                "logging, audit database, SQLite/Postgres audit, audit backend, audit export, Landscape, or 'how do I record what the "
                "pipeline did'. Audit is mandatory and operator-managed; the composer cannot configure the backend. Returns `enabled`, "
                "the `composer_modifiable` flag, a canonical `summary` to paraphrase, and `audit_export_summary` (the optional "
                "operator-configured export feature, also not composer-controllable). Does NOT return the audit URL/path/DSN — that is "
                "operator-internal and intentionally not surfaced to the LLM."
            ),
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_get_pipeline_state(self) -> None:
        assert self._get("get_pipeline_state") == {
            "name": "get_pipeline_state",
            "description": "Inspect graph or since_start changes. Oversized whole-graph reads return a structural `view`, "
            "or are refused when full diagnostics leave no room (name a component or field_path); "
            "pages carry exact `content`, `encoding`, `field_path`, `offset_chars`, `total_chars`, `next_offset_chars` and `sha256`. "
            "Use field_path for exact values; pass the hash to continue. "
            "When full diagnostics would crowd out any other page, its `validation` lists only the first error codes and a `post_call_hints` line gives the totals; "
            "preview_pipeline returns the full diagnostics. "
            "Changes give `baseline_kind`, `from_version`, `projection`, and `changes` with `operation`, `path`, optional `value`; `sources_order` or a node's `branches_order` is there only if that order changed. "
            'For the web set_pipeline tool, put the flat `set_pipeline_arguments` document inside {"pipeline": <document>}; do not send its source/nodes/edges/outputs fields at the top level. '
            "Full diagnostic reads include `inspection`: `requested_component`, `resolved_component` and `accepted_full_state_aliases`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field_path": {
                        "type": "string",
                        "maxLength": 512,
                        "description": "Exact JSON pointer: node /input or /options/system_prompt; output /options/<key>. Wrapper /node/input works. Source /sources/<name>/on_success. Use /on_success only for a sole source in a source read. Empty reads bounded pages.",
                    },
                    "offset_chars": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Page `offset_chars` (default 0) within `total_chars`. Follow `next_offset_chars`; supply the returned `sha256` as expected_sha256.",
                    },
                    "expected_sha256": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{64}$",
                        "description": "Content identity returned by the previous page; required when offset_chars is greater than zero.",
                    },
                    "since_start": {
                        "type": "boolean",
                        "description": "Requires request_start. Return `changes` with `baseline_kind` and `from_version`: each `operation` has a `path` and optional `value`. The `projection` keys components by ID. Do not combine with component; default false.",
                    },
                    "component": {
                        "type": "string",
                        "description": (
                            "Use 'source' for all sources. Exact node IDs, output names and source names take precedence over full-state aliases. For "
                            "full state omit component, or pass 'full', 'all', 'pipeline', or pass the empty string. Use "
                            "'set_pipeline_arguments' for the flat authoring document; the web set_pipeline call requires {\"pipeline\": "
                            "<document>}. It includes each input's blob_id when bound to one file. If exact replay is unavailable "
                            "(round_trip_unavailable), read the node or output by its id instead. Ordinary inspection "
                            "output is diagnostic only."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        }

    def test_preview_pipeline(self) -> None:
        assert self._get("preview_pipeline") == {
            "name": "preview_pipeline",
            "description": "Preview the current pipeline without executing it, checking observed CSV gates with schema or schema_config. "
            "The envelope's `validation` is the authoring check and "
            "`runtime_preflight` (top-level, when a runtime check ran) is the dry-run. `data` carries `preview_is_valid` "
            "(true only when the authoring check, the runtime check and the source proof all pass), `preview_errors` "
            "(entries only the preview stage produces, such as `runtime_preflight_not_run`), `edge_contracts` (one entry "
            "per producer->consumer pair that was checked, and a pair is checked only where the consumer REQUIRES fields "
            "— through `required_fields`, through a fixed/flexible schema's declared fields, or, for a sink, through an "
            "option naming the field it writes from — so an edge requiring none has no entry and an empty list is not "
            "proof of a satisfied contract: `from`, `to` which is `output:<name>` for a sink, the `producer_guarantees` "
            "and `consumer_requires` field names, the `missing_fields` between them, and `satisfied`), "
            "`proof_diagnostics` (never row data), `structural_preview` when present (an advisory re-check whose"
            " `is_valid` is not the verdict), and a read-only overview: `sources` (keyed by source name, each with "
            "`plugin`, `on_success` and `has_schema_config`), `nodes` (each with `id`, `node_type`, `plugin`), `outputs` "
            "(each with `name`, `plugin`), `node_count`, `output_count`.",
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_diff_pipeline(self) -> None:
        assert self._get("diff_pipeline") == {
            "name": "diff_pipeline",
            "description": "Compare by identity. Web uses the newest available validated baseline (`baseline_kind` `last_validated`), "
            "including a valid request start after edits, or falls back to `request_start`. Planner uses `request_start`."
            " MCP compares from session creation or load without `baseline_kind`. With no edits yet this turn, "
            "`last_validated` compares with the validated version before the current one. With that history, a broken "
            "pipeline compares with its last validated version; a valid one with the previous validated version. Name "
            "`from_version` and envelope `version`: `version` is the working pipeline's number at this call. Give it as "
            "the compared version, not the user's final version. For `last_validated`, `from_version` is a validated "
            "milestone selectable in the version menu, which marks milestones; older history may be missing from the "
            "menu. If `total_changes` is 0, report no component or metadata differences from `from_version` (the "
            "validated baseline or request start as indicated). `order_changed` names reordered collections. "
            "Each counts toward `total_changes`. Reordering a merge's branches marks it `modified`. `data`: `from_version` "
            "(baseline), `sources_changed`, `metadata_changed`, `total_changes`, `warnings_introduced`, "
            "`warnings_resolved`, and per-collection `added` / `removed` / `modified` lists under `nodes`, `edges`, "
            "`outputs`, and — only when `sources_changed` — `sources`. Without a baseline, `validation.errors` starts "
            "with `diff_baseline_unavailable` and the failure gives `error` and `error_code` in `data`.",
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_cacheable_subset_is_correct(self) -> None:
        """The 10 discovery tools that should be cacheable are; the 3
        session-mutable ones are not."""
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
        from elspeth.web.composer.tools.declarations import derive_cacheable_names

        cacheable = derive_cacheable_names(_REGISTERED_TOOLS)
        expected_cacheable = {
            "list_sources",
            "list_transforms",
            "list_sinks",
            "get_plugin_schema",
            "get_expression_grammar",
            "explain_validation_error",
            "get_plugin_assistance",
            "list_models",
            "get_audit_info",
        }
        assert expected_cacheable <= cacheable
        # The three session-mutable discovery tools MUST NOT be cacheable.
        assert "get_pipeline_state" not in cacheable
        assert "preview_pipeline" not in cacheable
        assert "diff_pipeline" not in cacheable


class TestStep3MutationTierMigration:
    """All 13 standard mutation tools must carry declarations with byte-identical schemas.

    These tests pin the post-migration JSON shape so a future drift cannot silently
    re-author the LLM-facing schema. The schemas for ``upsert_node`` and ``set_pipeline``
    are particularly load-bearing — they document the connection-name vocabulary the
    LLM uses to wire pipelines, and any drift would break composer convergence.
    """

    def _get(self, name: str) -> ToolDefinition:
        return next(d for d in get_tool_definitions() if d["name"] == name)

    def test_set_source_kind_and_model(self) -> None:
        from elspeth.web.composer.tools.sources import _SET_SOURCE_DECLARATION

        assert _SET_SOURCE_DECLARATION.kind is ToolKind.MUTATION
        assert _SET_SOURCE_DECLARATION.binding.model is SetSourceArgumentsModel
        assert _SET_SOURCE_DECLARATION.cacheable is False

    def test_clear_source(self) -> None:
        assert self._get("clear_source") == {
            "name": "clear_source",
            "description": (
                "Clear a source. Before clearing a named source, repoint its edges with upsert_edge or remove them with remove_edge. "
                "Clearing the default 'source' leaves its edges in place for reconfiguration."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_name": {
                        "type": "string",
                        "description": "Source root name to clear. Defaults to 'source'.",
                        "minLength": 1,
                        "default": "source",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        }

    def test_remove_node(self) -> None:
        assert self._get("remove_node") == {
            "name": "remove_node",
            "description": "Remove a node and all its edges.",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Node ID to remove."},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        }

    def test_remove_edge(self) -> None:
        assert self._get("remove_edge") == {
            "name": "remove_edge",
            "description": "Remove an edge by ID. Removing a source edge leaves its required on_success route in place.",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Edge ID to remove."},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        }

    def test_remove_output(self) -> None:
        assert self._get("remove_output") == {
            "name": "remove_output",
            "description": "Remove a pipeline output (sink) by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sink_name": {"type": "string", "description": "Sink name to remove."},
                },
                "required": ["sink_name"],
                "additionalProperties": False,
            },
        }

    def test_set_metadata(self) -> None:
        assert self._get("set_metadata") == {
            "name": "set_metadata",
            "description": (
                "Update pipeline metadata (name and description only). Omit description to leave it unchanged. "
                "Pass an empty string to clear it. Name can only be replaced with a nonblank string. "
                "When the change is applied, `changed_fields` lists the fields whose values changed. When nothing changed it is empty, and `message` says so."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "patch": {
                        "type": "object",
                        "description": "Partial metadata update. Only included fields are changed.",
                        "additionalProperties": False,
                        "properties": {
                            "name": {"type": "string", "description": "Pipeline name. Cannot be cleared; a pipeline always has a name."},
                            "description": {"type": "string"},
                        },
                    },
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        }

    def test_patch_source_options(self) -> None:
        from elspeth.web.composer.tools.sources import _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE

        assert self._get("patch_source_options") == {
            "name": "patch_source_options",
            "description": "Apply a shallow merge-patch to a named source's options. "
            "Keys in the patch overwrite existing keys. "
            "Keys set to null are deleted. Missing keys are unchanged.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source_name": {"type": "string", "description": "Source root name to patch. Defaults to 'source'."},
                    "patch": {
                        "type": "object",
                        "description": "Merge-patch to apply to source options." + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
                    },
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        }

    def test_set_source_description_byte_identity(self) -> None:
        """The set_source description references _SOURCE_VALIDATION_FAILURE_DESCRIPTION;
        verify the resolved value lands byte-identical in the emitted def."""
        from elspeth.web.composer.tools._common import _SOURCE_VALIDATION_FAILURE_DESCRIPTION

        defn = self._get("set_source")
        params = defn["parameters"]
        assert isinstance(params, dict)
        properties = params["properties"]
        assert isinstance(properties, dict)
        on_vf = properties["on_validation_failure"]
        assert isinstance(on_vf, dict)
        assert on_vf["description"] == _SOURCE_VALIDATION_FAILURE_DESCRIPTION

    def test_set_pipeline_source_validation_failure_resolved(self) -> None:
        """Full replacement describes required choices without update preservation."""
        defn = self._get("set_pipeline")
        params = defn["parameters"]
        assert isinstance(params, dict)
        source = params["properties"]["source"]
        assert isinstance(source, dict)
        on_vf = source["properties"]["on_validation_failure"]
        assert isinstance(on_vf, dict)
        assert on_vf["type"] == "string"
        assert "on_validation_failure" in source["required"]
        assert "Full replacement does not reuse prior choices" in on_vf["description"]
        assert "Omit only" not in on_vf["description"]

    def test_set_pipeline_required_top_level(self) -> None:
        """set_pipeline.required is exactly ['nodes', 'edges', 'outputs'].

        A caller supplies either singular ``source`` or the ``sources`` map,
        so neither is unconditionally required; ``oneOf`` enforces the union.
        """
        defn = self._get("set_pipeline")
        params = defn["parameters"]
        assert isinstance(params, dict)
        assert params["required"] == ["nodes", "edges", "outputs"]
        assert params["oneOf"] == [
            {"required": ["source"]},
            {"required": ["sources"]},
        ]

    def test_narrow_edit_tool_descriptions_are_explicit(self) -> None:
        set_pipeline = self._get("set_pipeline")
        splice = self._get("splice_transform")
        patch_node = self._get("patch_node_options")

        assert "create or fully rebuild" in str(set_pipeline["description"])
        assert "narrow edit" in str(set_pipeline["description"])
        assert "splice_transform" in str(set_pipeline["description"])
        for intent_word in ("insert", "between", "before", "after", "direct linear"):
            assert intent_word in str(splice["description"])
        assert "option-only" in str(patch_node["description"])

    def test_set_pipeline_names_every_narrow_edit_tool_it_defers_to(self) -> None:
        """The narrow-edit steer names tools, not "the dedicated patch tool".

        A planner that reads an unnamed route has to probe for it. Session
        891b7b1e spent a turn doing exactly that and then fell back to a full
        replace (elspeth-ee89aca5d0).
        """
        description = str(self._get("set_pipeline")["description"])

        for named_tool in ("patch_node_options", "splice_transform", "upsert_node", "upsert_edge"):
            assert named_tool in description
        assert "dedicated patch tool" not in description

    def test_core_skill_routes_each_edit_shape_to_one_supported_tool(self) -> None:
        skill = (Path(__file__).parents[4] / "src/elspeth/web/composer/skills/pipeline_composer.md").read_text(encoding="utf-8")

        assert "one-transform insertion" in skill
        assert "`splice_transform`" in skill
        assert "option-only edit" in skill
        assert "`patch_node_options`" in skill
        assert "intentional full rebuild" in skill
        assert "`set_pipeline`" in skill
        # Adding/rewiring a node in an EXISTING pipeline is its own row. Without
        # it the planner has no named route for that shape and falls back to a
        # full replace (elspeth-ee89aca5d0).
        assert "Add or rewire a node in an existing pipeline" in skill
        assert "`upsert_node` / `upsert_edge`" in skill

    def test_core_skill_teaches_that_a_broken_promise_costs_the_row(self) -> None:
        """Planner guidance must not contradict ADR-016's runtime contract."""
        skill = " ".join(
            (Path(__file__).parents[4] / "src/elspeth/web/composer/skills/pipeline_composer.md").read_text(encoding="utf-8").split()
        )

        assert "every promised column must be present; its value may be empty" in skill
        assert "it follows `on_validation_failure`, and the run goes on" in skill
        assert "a guarantee of any other field is refused before a run" in skill
        assert "An output that declares a field by its header spelling ends the run because the setting is wrong for every row." in skill
        assert (
            "A row missing a required field follows the output's `on_write_failure` route unless the build proved the field present."
            in skill
        )
        assert "stops the run" not in skill

    def test_core_skill_keeps_the_full_rebuild_steer_scoped_to_new_builds(self) -> None:
        """Staged new builds do not turn focused existing-pipeline edits into rebuilds."""
        # Prose is hard-wrapped, so match on whitespace-normalized text: a
        # reflow must not read as a doctrine change.
        skill = " ".join(
            (Path(__file__).parents[4] / "src/elspeth/web/composer/skills/pipeline_composer.md").read_text(encoding="utf-8").split()
        )

        assert "Create a new pipeline or perform an intentional full rebuild | `set_pipeline`, or bounded construction batches" in skill
        assert "The narrower tools also support staged construction of a new pipeline" in skill
        assert "Preserve existing components when extending a saved draft" in skill
        assert "use a full replacement only when you can supply the exact current bindings and the requested complete state" in skill
        assert "Make an option-only edit to an existing node | `patch_node_options`" in skill
        assert "Add or rewire a node in an existing pipeline, when no narrower row above fits | `upsert_node` / `upsert_edge`" in skill
        assert (
            "Follow focused repair diagnostics without discarding already verified components or narrowing the requested final topology"
            in skill
        )
        assert "On a pipeline that already exists, edit with the narrow tools" in skill

    def test_upsert_node_required(self) -> None:
        defn = self._get("upsert_node")
        params = defn["parameters"]
        assert isinstance(params, dict)
        assert params["required"] == ["id", "node_type", "input"]

    def test_gate_routes_match_condition_results_and_pair_fork_fields(self) -> None:
        node = self._get("upsert_node")
        fields = node["parameters"]["properties"]
        assert "Return a boolean or a text route label" in fields["condition"]["description"]
        assert "both 'true' and 'false' for booleans, or the returned text labels" in fields["routes"]["description"]
        assert "'fork' with fork_to" in fields["routes"]["description"]
        assert "exactly when a gate route targets 'fork'" in fields["fork_to"]["description"]
        assert "Pair a 'fork' destination with fork_to" in node["description"]

    def test_upsert_edge_required(self) -> None:
        defn = self._get("upsert_edge")
        params = defn["parameters"]
        assert isinstance(params, dict)
        assert params["required"] == ["id", "from_node", "to_node", "edge_type"]

    def test_no_mutation_tool_is_cacheable(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        mutations = [d for d in _REGISTERED_TOOLS if d.kind is ToolKind.MUTATION]
        for d in mutations:
            assert d.cacheable is False, f"{d.name} mutation must not be cacheable"
        # Confirm we have all standard mutations.
        names = {d.name for d in mutations}
        expected = {
            "set_source",
            "upsert_node",
            "upsert_edge",
            "remove_node",
            "remove_edge",
            "set_metadata",
            "set_output",
            "remove_output",
            "patch_source_options",
            "patch_node_options",
            "change_substring",
            "patch_output_options",
            "set_pipeline",
            "clear_source",
            "splice_transform",
        }
        assert names == expected


class TestStep3BlobDiscoveryTierMigration:
    """All blob-discovery tools must carry declarations with byte-identical schemas."""

    def _get(self, name: str) -> ToolDefinition:
        return next(d for d in get_tool_definitions() if d["name"] == name)

    def test_list_blobs(self) -> None:
        assert self._get("list_blobs") == {
            "name": "list_blobs",
            "description": (
                "List uploaded/created files (blobs) in this session. Each entry carries `id`, `filename`, `created_at`, "
                "`mime_type`, `size_bytes`, `status`, `created_by`, and `creation_modality`. At most 50 per page, newest "
                "first. Start at `offset` 0. In `post_call_hints`, `Incomplete list:` gives the number of older files and "
                "the next offset or End of list. "
                "Use eligible ready files on other pages by ID. No tool finds a file by name."
            ),
            "parameters": {
                "type": "object",
                "properties": {"offset": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}},
                "required": [],
                "additionalProperties": False,
            },
        }

    def test_list_composer_blobs(self) -> None:
        assert self._get("list_composer_blobs") == {
            "name": "list_composer_blobs",
            "description": (
                "List ready files. Only text files can be used inline. Returns a `blobs` list whose entries carry only "
                "`blob_id`, `mime_type`, `size_bytes`, `content_hash`, `filename`, and `created_at`. Never returns content bytes. "
                "At most 50 per page, newest first. Start at `offset` 0. In `post_call_hints`, `Incomplete list:` gives the "
                "number of older files and the next offset or End of list. Use eligible ready files on other pages by ID. "
                "No tool finds a file by name."
            ),
            "parameters": {
                "type": "object",
                "properties": {"offset": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}},
                "required": [],
                "additionalProperties": False,
            },
        }

    def test_list_composer_blobs_declaration_kind(self) -> None:
        assert _LIST_COMPOSER_BLOBS_DECLARATION.kind is ToolKind.BLOB_DISCOVERY

    def test_get_blob_metadata(self) -> None:
        assert self._get("get_blob_metadata") == {
            "name": "get_blob_metadata",
            "description": "Get metadata for a specific blob (file) by ID: `id`, `filename`, `mime_type`, `size_bytes`, `content_hash`, and `status`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "blob_id": {"type": "string", "description": "Blob ID."},
                },
                "required": ["blob_id"],
                "additionalProperties": False,
            },
        }

    def test_get_blob_content(self) -> None:
        assert self._get("get_blob_content") == {
            "name": "get_blob_content",
            "description": (
                "Retrieve a blob for inspection: `blob_id`, `filename`, `mime_type`, and strictly decoded `content`. "
                "Each complete JSON tool response, including metadata, is bounded to 4,096 UTF-8 bytes and preserves original Unicode code points. "
                "Read `next_offset_chars` with `expected_content_hash` to continue; ranges are [start_char,end_char), "
                "page sizes vary, so never guess later offsets or parallelize dependent pages of one blob. "
                "`total_chars` counts the full decoded text and `content_hash` identifies the verified original bytes. "
                "`truncated` means end_char < total_chars, not whole-file inspection; `size_bytes` is the full byte size. "
                "The result also carries the blob's recorded origin — `created_by` (user, assistant, or pipeline) and "
                "`creation_modality` — so content the assistant generated earlier is not mistaken for a discovered file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "blob_id": {
                        "type": "string",
                        "description": "ID of the blob to read.",
                    },
                    "offset_chars": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "Start offset in original Unicode code points.",
                    },
                    "expected_content_hash": {
                        "type": ["string", "null"],
                        "pattern": "^[0-9a-f]{64}$",
                        "description": (
                            "Verified original-byte SHA256. Use null at offset 0 for no expected identity constraint; "
                            "a canonical non-null hash is required after offset 0. Every non-null hash is checked, even at offset 0."
                        ),
                    },
                },
                "required": ["blob_id"],
                "additionalProperties": False,
            },
        }

    def test_inspect_source(self) -> None:
        assert self._get("inspect_source") == {
            "name": "inspect_source",
            "description": (
                "Return bounded structural facts about a blob-backed source: `source_kind`, `observed_headers`, "
                "`runtime_headers`, `field_name_mapping` (raw CSV labels to runtime row keys), `sample_row_count`, "
                "`inferred_types` (lexical scalar-type observations per column, not runtime coercions), `observed_column_count`, "
                "`url_candidates` (always null), `url_candidate_count`, "
                "and `warnings`, plus `byte_range_inspected` (the byte window inspected) and `redacted_identity` "
                "(`filename`, `mime_type`, `byte_size`, `blob_id`, `content_hash_prefix` — nothing secret). Samples up to "
                "100 rows within the first 8 KiB and streams the full file to verify its integrity hash. Use this before "
                "declaring a fixed CSV/JSON schema. CSV labels are the first record and can be values when no bound source names the columns. "
                "When a bound source names columns, file labels and URL text are withheld while their counts and configured-name type hints remain. "
                "For headered CSV, declare runtime_headers exactly (case_study_ becomes "
                "case_study), or the source field_mapping target; field_name_mapping preserves the raw-label provenance and "
                "headerless columns are carried as written. Expect null runtime_headers outside CSV/TSV. If null for "
                "CSV/TSV, check warnings about names, parsing, truncation or encoding before declaring fields. For CSV/TSV, "
                "pass encoding when the intended source encoding is known (for example utf-8-sig for a UTF-8 BOM). This "
                "selects only the inspection's decoding; configure the same encoding on the source separately. "
                "Uploaded/path-bound headers are samples, not guaranteed_fields: use a flexible/fixed schema with "
                "non-optional fields for a runtime contract, or source_data_contract review and user acknowledgement for "
                "observed-mode guarantees. Numbers and numeric strings can look alike. Check runtime types and convert as "
                "needed before a numeric gate or value_transform."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "blob_id": {
                        "type": "string",
                        "description": "ID of the blob to inspect.",
                    },
                    "encoding": {
                        "type": ["string", "null"],
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "Explicit CSV/TSV text encoding for this bounded inspection only. Use null for default blob inspection.",
                    },
                },
                "required": ["blob_id"],
                "additionalProperties": False,
            },
        }

    def test_all_blob_discovery_tools_registered(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        names = {d.name for d in _REGISTERED_TOOLS if d.kind is ToolKind.BLOB_DISCOVERY}
        assert names == {"list_blobs", "list_composer_blobs", "get_blob_metadata", "get_blob_content", "read_attachment", "inspect_source"}

    def test_wire_blob_inline_ref(self) -> None:
        from elspeth.web.composer.tools._common import _BLOB_INLINE_REF_OWNERSHIP_SCHEMA_NOTE

        assert self._get("wire_blob_inline_ref") == {
            "name": "wire_blob_inline_ref",
            "description": (
                "Author a widened blob_ref inline_content marker at a canonical field_path. Composer pins sha256 from blob "
                "metadata; callers must not pass content bytes. Only inline-text MIME is accepted; upload or create a "
                "plain-text .txt or .md file for a prompt. Each prompt file must fit 262144 bytes. Templates must also fit 65536 bytes. "
                "User and agent UTF-8 prompt files need full-content "
                "llm_prompt_template approval after binding or changes. One card covers all prompt text of the step and "
                "appears once no prompt is missing. Only "
                "prompt_template, system_prompt, and individual query templates accept prompt files, never model or whole "
                "queries. Wiring a file onto prompt_template REPLACES the whole prompt, whatever was there: "
                "prompt_template_parts and every vague-term review of the old text (pending or accepted) are removed, and "
                "the file needs approval. Wiring a file onto system_prompt or one query template replaces only that text and"
                " removes no term review. A query template is refused (vague_term_query_override) if the wire would strand "
                "pending node-level term reviews. The refusal names the repairs. Once applied, returns `field_path`, `filename` and, for"
                " removed prompt reviews, `superseded_review_ids`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "field_path": {
                        "type": "string",
                        "description": (
                            "Canonical path: source.options.<field>, source:<name>.options.<field>, "
                            "node:<node_id>.options.<field> for a transform, aggregation, or collector, "
                            "or output:<name>.options.<field>. Address an existing list item by its 0-based position, "
                            "e.g. node:<node_id>.options.queries.0.template; a position never creates an item or a key."
                            + _BLOB_INLINE_REF_OWNERSHIP_SCHEMA_NOTE
                        ),
                    },
                    "blob_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Ready inline-text blob ID; binary MIME is refused. For a prompt, upload or create plain text (.txt or .md).",
                    },
                    "encoding": {
                        "type": "string",
                        "enum": ["latin-1", "utf-16", "utf-8", "utf-8-sig"],
                        "default": "utf-8",
                        "description": "Text decoder used at runtime. Defaults to utf-8.",
                    },
                },
                "required": ["field_path", "blob_id"],
                "additionalProperties": False,
            },
        }

    def test_wire_blob_inline_ref_declaration_kind(self) -> None:
        assert _WIRE_BLOB_INLINE_REF_DECLARATION.kind is ToolKind.BLOB_MUTATION
        assert _WIRE_BLOB_INLINE_REF_DECLARATION.blob_store_only is False


class TestStep3SecretTierMigration:
    """All 3 secret tools must carry declarations (2 discovery + 1 mutation)."""

    def _get(self, name: str) -> ToolDefinition:
        return next(d for d in get_tool_definitions() if d["name"] == name)

    def test_list_secret_refs(self) -> None:
        assert self._get("list_secret_refs") == {
            "name": "list_secret_refs",
            "description": (
                "List secret references by `name`, `scope`, `source_kind`, inventory availability (`available`) and `reason` when "
                "unavailable. Never returns values. Use validate_secret_ref to check access."
            ),
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }

    def test_validate_secret_ref(self) -> None:
        assert self._get("validate_secret_ref") == {
            "name": "validate_secret_ref",
            "description": (
                "Check if a secret reference exists and is accessible to the current user. Returns the checked reference `name` "
                "and `available` (true when it resolves for you). When the reference appears in your inventory, also returns "
                "its `scope`, `source_kind`, and `reason` (null when available; otherwise the reason it cannot resolve)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Secret reference name (e.g. 'OPENROUTER_API_KEY')."},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        }

    def test_wire_secret_ref(self) -> None:
        assert self._get("wire_secret_ref") == {
            "name": "wire_secret_ref",
            "description": (
                "Place a secret reference marker in the pipeline config. The secret will be resolved at execution time. "
                "Wiring is deny-by-default: the deployment's server-authored secret wiring allowlist must authorize the "
                "exact secret/component/option destination, and a denial cannot be repaired by retrying."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Secret reference name."},
                    "target": {
                        "type": "string",
                        "enum": ["source", "node", "output"],
                        "description": "Which component to wire the secret into.",
                    },
                    "target_id": {"type": "string", "description": "Node ID, output name or source name. Optional only for a sole source."},
                    "option_key": {"type": "string", "description": "Top-level config option key to set (e.g. 'api_key')."},
                },
                "required": ["name", "target", "option_key"],
                "additionalProperties": False,
            },
        }

    def test_secret_tier_kinds(self) -> None:
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        discovery = {d.name for d in _REGISTERED_TOOLS if d.kind is ToolKind.SECRET_DISCOVERY}
        mutation = {d.name for d in _REGISTERED_TOOLS if d.kind is ToolKind.SECRET_MUTATION}
        assert discovery == {"list_secret_refs", "validate_secret_ref"}
        assert mutation == {"wire_secret_ref"}

    def test_no_secret_tool_is_cacheable(self) -> None:
        """Secret state mutates outside the composer; never cache."""
        from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS

        for d in _REGISTERED_TOOLS:
            if d.kind in (ToolKind.SECRET_DISCOVERY, ToolKind.SECRET_MUTATION):
                assert d.cacheable is False, f"{d.name} secret tool must not be cacheable"

    def test_wire_secret_ref_is_last_in_get_tool_definitions(self) -> None:
        """Cache-marker stability: wire_secret_ref must remain the trailing tool name
        in get_tool_definitions() so the Anthropic prompt-cache marker stays stable
        across deploys (see _dispatch.py line ~1001 for the rationale)."""
        defs = get_tool_definitions()
        assert defs[-1]["name"] == "wire_secret_ref"


class TestToolDeclarationInvariants:
    """The constructor must crash early on inconsistent declarations."""

    @staticmethod
    def _make(**overrides: object) -> ToolDeclaration:
        defaults: dict[str, object] = {
            "name": "test_tool",
            "binding": _CREATE_BLOB_DECLARATION.binding,
            "kind": ToolKind.DISCOVERY,
            "description": "A test tool.",
            "json_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        }
        defaults.update(overrides)
        return ToolDeclaration(**defaults)  # type: ignore[arg-type]

    def test_empty_name_raises(self) -> None:
        with pytest.raises(ValueError, match="must be non-empty"):
            self._make(name="")

    def test_non_toolkind_kind_raises(self) -> None:
        with pytest.raises(TypeError, match="must be a ToolKind member"):
            self._make(kind="discovery")

    def test_cacheable_mutation_raises(self) -> None:
        with pytest.raises(ValueError, match="cacheable=True is forbidden"):
            self._make(kind=ToolKind.MUTATION, cacheable=True)

    def test_cacheable_blob_mutation_raises(self) -> None:
        """Inverted cacheability invariant (Python-engineer M3, 2026-05-23):
        the check fires for every non-DISCOVERY kind, not only the original
        mutation triplet."""
        with pytest.raises(ValueError, match="Only DISCOVERY tools may be cacheable"):
            self._make(kind=ToolKind.BLOB_MUTATION, cacheable=True)

    def test_cacheable_secret_mutation_raises(self) -> None:
        """Inverted cacheability invariant: SECRET_MUTATION is non-DISCOVERY
        and must reject cacheable=True at the declaration site."""
        with pytest.raises(ValueError, match="Only DISCOVERY tools may be cacheable"):
            self._make(kind=ToolKind.SECRET_MUTATION, cacheable=True)

    def test_cacheable_blob_discovery_raises(self) -> None:
        """Inverted cacheability invariant: BLOB_DISCOVERY tools are NOT
        part of the per-call cache contract (``_registry.py`` enforces
        ``_CACHEABLE_DISCOVERY_TOOL_NAMES ⊆ _DISCOVERY_TOOL_NAMES``). The
        constructor must reject ``cacheable=True`` at declaration time so
        the error surfaces at the call site of the misconfigured
        declaration, not at registry import (Python-engineer M3 review
        finding, 2026-05-23)."""
        with pytest.raises(ValueError, match="Only DISCOVERY tools may be cacheable"):
            self._make(kind=ToolKind.BLOB_DISCOVERY, cacheable=True)

    def test_cacheable_secret_discovery_raises(self) -> None:
        """Inverted cacheability invariant: SECRET_DISCOVERY tools are
        excluded from caching by the same registry subset assertion as
        BLOB_DISCOVERY. The constructor catches the misconfiguration at
        declaration time."""
        with pytest.raises(ValueError, match="Only DISCOVERY tools may be cacheable"):
            self._make(kind=ToolKind.SECRET_DISCOVERY, cacheable=True)

    def test_invalid_json_schema_raises(self) -> None:
        """Systems-thinker recommendation #3 (2026-05-23): the ``json_schema``
        field must meta-validate against Draft 2020-12 at construction time.
        Without this a malformed schema (typo in ``type``, structural error)
        escapes to the LLM API edge and fails as an opaque upstream 400."""
        with pytest.raises(ValueError, match="is not a valid JSON Schema"):
            # ``type: "objet"`` (sic) is a typo the metaschema rejects via
            # its ``simpleTypes`` enum. This catches the canonical class of
            # mistake the check defends against.
            self._make(json_schema={"type": "objet", "properties": {}, "required": []})

    def test_invalid_json_schema_structural_error_raises(self) -> None:
        """``properties`` MUST be an object per Draft 2020-12; passing a
        list instead is a structural error the metaschema catches."""
        with pytest.raises(ValueError, match="is not a valid JSON Schema"):
            self._make(json_schema={"type": "object", "properties": ["wrong"], "required": []})

    def test_json_schema_root_must_be_object(self) -> None:
        with pytest.raises(ValueError, match="root schema must be an object"):
            self._make(json_schema={"type": "array", "items": {"type": "string"}})

    def test_json_schema_root_must_be_closed(self) -> None:
        with pytest.raises(ValueError, match="additionalProperties=false"):
            self._make(json_schema={"type": "object", "properties": {}, "required": []})

    def test_json_schema_root_rejects_dynamic_additional_properties(self) -> None:
        with pytest.raises(ValueError, match="additionalProperties=false"):
            self._make(
                json_schema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": {"type": "string"},
                }
            )

    def test_tool_kind_has_no_session_aware_value(self) -> None:
        """SESSION_AWARE was a dead enum value advertising a shape no
        declaration carried — removed by the 2026-05-23 four-agent review
        cleanup. When ``elspeth-f5da936747`` widens ``ToolDeclaration`` to
        admit async handlers, ``SESSION_AWARE`` will be re-added together
        with the first declaration that uses it. This test pins that
        invariant so the kind cannot silently re-appear unaccompanied.
        """
        assert "SESSION_AWARE" not in ToolKind.__members__

    def test_non_blob_mutation_with_blob_store_only_raises(self) -> None:
        with pytest.raises(ValueError, match="blob_store_only=True is "):
            self._make(kind=ToolKind.SECRET_MUTATION, blob_store_only=True)

    def test_json_schema_is_deeply_frozen(self) -> None:
        """Storing the json_schema deep-freezes — mutation of source dict cannot bleed in."""
        source: dict[str, object] = {
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "required": ["x"],
            "additionalProperties": False,
        }
        decl = self._make(json_schema=source)
        # Mutate source post-construction; the declaration must be unaffected.
        source["required"] = ["y"]
        # deep_freeze converts the inner list to a tuple.
        assert decl.json_schema["required"] == ("x",)

    def test_derivation_freezes_so_registry_cannot_be_aliased(self) -> None:
        """derive_tool_definitions_by_name returns a deeply-immutable mapping.

        Python-engineer H1 review finding (2026-05-23): the registry must be
        deeply frozen so a caller of get_tool_definitions cannot mutate the
        source-of-truth ``parameters`` dict through the returned reference.
        Emission-side thawing (in ``get_tool_definitions``) hands callers
        fresh isolated mutable copies — see
        ``test_get_tool_definitions_returns_isolated_mutable_copies`` below.
        """
        from types import MappingProxyType

        from elspeth.web.composer.tools.declarations import derive_tool_definitions_by_name

        decl = self._make(
            json_schema={
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "required": ["x"],
                "additionalProperties": False,
            }
        )
        emitted = derive_tool_definitions_by_name([decl])[decl.name]
        # The entry is a frozen record.
        assert type(emitted) is FrozenToolDefinition
        with pytest.raises(FrozenInstanceError):
            emitted.__setattr__("parameters", {})
        # Parameters subtree is frozen — caller cannot append to ``required``.
        assert isinstance(emitted.parameters, MappingProxyType)
        assert emitted.parameters["required"] == ("x",)  # tuple, not list

    def test_get_tool_definitions_returns_isolated_mutable_copies(self) -> None:
        """get_tool_definitions hands callers fresh mutable copies on every call.

        Python-engineer H1 review finding (2026-05-23): two consecutive calls
        must not share mutable state. Mutating one returned ``parameters`` dict
        must not be visible in a later call, and must not corrupt the registry.
        """
        from elspeth.web.composer.tools._dispatch import get_tool_definitions

        first = get_tool_definitions()
        second = get_tool_definitions()
        # External-facing dicts are mutable for LiteLLM / MCP compatibility.
        assert isinstance(first[0]["parameters"], dict)
        first[0]["parameters"]["required"] = ["sabotaged"]
        # Second call is not contaminated by the first call's mutation.
        assert second[0]["parameters"]["required"] != ["sabotaged"]
        # Third call also pristine — confirms the registry itself is intact.
        third = get_tool_definitions()
        assert third[0]["parameters"]["required"] != ["sabotaged"]


class TestDerivationHelpers:
    """Each derive_* helper projects an iterable of declarations purely."""

    def test_handler_map_filters_by_kind(self) -> None:
        result = derive_handler_map_for([_CREATE_BLOB_DECLARATION], ToolKind.BLOB_MUTATION)
        assert result.keys() == {"create_blob"}
        assert result["create_blob"] is _CREATE_BLOB_DECLARATION

    def test_handler_map_excludes_other_kinds(self) -> None:
        result = derive_handler_map_for([_CREATE_BLOB_DECLARATION], ToolKind.DISCOVERY)
        assert dict(result) == {}

    def test_name_set_for_blob_mutation(self) -> None:
        assert derive_name_set_for([_CREATE_BLOB_DECLARATION], ToolKind.BLOB_MUTATION) == {"create_blob"}

    def test_tool_definitions_by_name_round_trip(self) -> None:
        """The thawed record is value-equal to the JSON-shaped expected fixture,
        so it is round-trip safe through the freeze/thaw boundary."""
        result = derive_tool_definitions_by_name([_CREATE_BLOB_DECLARATION])
        assert result["create_blob"].thawed() == _EXPECTED_CREATE_BLOB_DEFINITION

    def test_blob_store_only_names_includes_create_blob(self) -> None:
        assert derive_blob_store_only_names([_CREATE_BLOB_DECLARATION]) == {"create_blob"}

    def test_cacheable_names_empty_for_blob_mutation(self) -> None:
        assert derive_cacheable_names([_CREATE_BLOB_DECLARATION]) == frozenset()


class TestAssertUniqueNames:
    """Duplicate tool names must fail at aggregation time, not at dispatch."""

    def test_unique_names_passes(self) -> None:
        assert_unique_names([_CREATE_BLOB_DECLARATION])

    def test_duplicate_names_raise(self) -> None:
        with pytest.raises(RuntimeError, match="registered more than once"):
            assert_unique_names([_CREATE_BLOB_DECLARATION, _CREATE_BLOB_DECLARATION])


@pytest.mark.parametrize("tool", ["upsert_edge", "set_pipeline"])
def test_registered_edge_enum_preserves_wire_order(tool: str) -> None:
    schema = next(definition["parameters"] for definition in get_tool_definitions() if definition["name"] == tool)
    properties = schema["properties"]
    if tool == "set_pipeline":
        properties = properties["edges"]["items"]["properties"]
    edge_type = properties["edge_type"]
    expected = ["on_success", "on_error", "route_true", "route_false", "fork"]
    assert edge_type["enum"] == expected
    validator = Draft202012Validator(edge_type)
    assert all(validator.is_valid(value) for value in expected)
    assert not validator.is_valid("unlisted")


def test_registered_upsert_node_enum_preserves_wire_order() -> None:
    schema = next(definition["parameters"] for definition in get_tool_definitions() if definition["name"] == "upsert_node")
    node_type = schema["properties"]["node_type"]
    expected = ["transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]
    assert node_type["enum"] == expected
    validator = Draft202012Validator(node_type)
    assert all(validator.is_valid(value) for value in expected)
    assert not validator.is_valid("unlisted")
