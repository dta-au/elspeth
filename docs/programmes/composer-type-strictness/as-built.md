# Composer type strictness: as built in 0.8.21

[Issue #393](https://github.com/dta-au/elspeth/issues/393) set out to express
the shapes Composer owns as Python types, without changing model feedback,
dispatch decisions, stored state or audit bytes. The work merged into
`release/0.8.21` as PR #395, starting from `ffa7e672`. This note states what
the code now does. Upgrade impact is in the 0.8.21 upgrade notes in
[CHANGELOG.md](../../../CHANGELOG.md).

Source paths below are relative to `src/elspeth/`.

## Saved state

`CompositionState.to_dict` (`web/composer/state.py`) defines the one
snapshot format. Direct restore, persisted-row restore and proposal restore
all read that format and nothing else. Its shape is typed as
`CompositionStatePayload` in `contracts/composer_state.py`.

**Root.** The root carries exactly `version`, `sources`, `nodes`, `edges`,
`outputs` and `metadata`. Restore refuses any other key. `version` must be a
positive integer of type `int`; a boolean or a float is refused. Every
object must have text keys. Sources are stored only in the plural `sources`
object, keyed by source name. The single-source authoring form is converted
to a named entry in `sources` before the graph is saved.

**Singular `source`.** The reader has no fallback to a singular `source`
key, and the reserved singular `source` column of a saved row must be null
(`require_empty_source_column` in `web/sessions/state_envelope.py`). An
earlier draft of the reader plan kept that fallback for older inputs. On
2026-12-06 the maintainer ruled it dropped: before 1.0 there is no
backwards compatibility, so stored records in the retired singular form are
refused, not restored.

**Records.** Source, node, edge and output readers each accept only the
fields their dataclass declares. Restore checks structure and types, not
runnability: an unavailable plugin or an unresolved routing choice still
restores, so partially configured drafts can be saved and reopened.

- An optional field the writer omits when it has no value must be absent.
  A written-out `null` there raises `CompositionOptionalNullError`.
  Required nullable fields, such as a node's `plugin`, `on_success` and
  `on_error`, still accept `null`.
- Restore applies no authoring defaults. A coalesce node must carry its
  `policy` and `merge`, and a `row_union` node with distinct branches must
  store them as an object. A stored shape that an authoring default would
  change raises `CompositionNormalizationMismatchError`. The authoring path
  (`NodeSpec.__post_init__`) still fills those defaults, so the writer
  always produces the stored form.
- `metadata.name` and `metadata.description` must both be text. A non-text
  name raises `CompositionMetadataNameError`. A shared import maps it to
  HTTP 422 (`shared_pipeline_name_not_text`) before it creates the
  recipient's session.
- Plugin options and the stored `trigger` object hold plain JSON: objects
  with text keys, arrays, text, booleans, integers, null, and finite floats
  (`web/composer/_state_json.py`). NaN and ±Infinity are refused. Option
  keys and nested values otherwise stay open, and insertion order and
  duplicates in authored arrays are kept.

Every restore failure is a `CompositionRestoreError`, a subclass of
`ValueError`.

**Persisted rows.** Each JSON column of `composition_states` is stored as
`{"_version": 1, "data": ...}`, and the reader accepts only that envelope or
SQL null (`unwrap_state_column`). `state_from_record`
(`web/sessions/converters.py`) reads null `nodes`, `edges` and `outputs` as
empty lists and null `sources` as an empty object. It refuses a row whose
`metadata_` is null. Two wrappers sit on top of it:

- `state_from_committed_record` serves effective reads and execution
  admission. It raises `AuditIntegrityError` for a row that cannot be
  restored.
- `require_copyable_state` checks a row before revert, fork staging or fork
  settlement copies its raw columns into a new row. It raises
  `AuditIntegrityError` for a row that cannot be restored, so an unreadable
  checkpoint is never copied forward.

**Composer MCP session files.** Each MCP session file holds one serialized
`CompositionState`, and the file format has no version gate. Loading reads
it as strict UTF-8 JSON and restores it through `CompositionState.from_dict`.
Any failure raises `CorruptSessionFileError` (`composer_mcp/session.py`).
Session listing skips an unreadable file instead of failing the whole list.

**Get-pipeline-state response.** The selected `get_pipeline_state` response
contract (`web/composer/tools/state_responses.py`) admits the trigger fields
`count`, `timeout_seconds` and `condition` with their declared types. A
record can pass storage restore and still be refused by this response
contract.

**Session store input.** The fenced session store takes a
`CompositionStateData` record (`web/sessions/protocol.py`). Composer and
recovery callers supply its graph sections from `CompositionState.to_dict()`.
The store adds the checkpoint version, provenance and immutability. A caller
that constructs this record directly must supply admitted graph sections.

## Tool registry and results

The registry (`web/composer/tools/_registry.py`) collects the
`TOOLS_IN_MODULE` tuples of eight declaration modules: 44 declarations, 21
of them discovery tools and 23 mutation tools. Every discovery declaration
has a selected response contract, and cacheable discoveries readmit their
cached payload through it. Mutation results use the mutation envelope. The
dispatcher handles `request_advisor_hint` and `request_interpretation_review`
separately, as asynchronous effects.

| Declaration module | Discovery | Mutation |
| --- | --- | --- |
| Blobs | `list_blobs`, `list_composer_blobs`, `get_blob_metadata`, `get_blob_content`, `read_attachment` | `create_blob`, `update_blob`, `delete_blob`, `wire_blob_inline_ref` |
| Sources | `list_sources`, `inspect_source` | `set_source`, `patch_source_options`, `clear_source`, `set_source_from_blob`, `set_source_from_blobs` |
| Sessions | `get_pipeline_state` | `set_pipeline` |
| Generation | `get_plugin_schema`, `get_expression_grammar`, `explain_validation_error`, `get_plugin_assistance`, `get_audit_info`, `list_models`, `preview_pipeline`, `diff_pipeline` | — |
| Transforms | `list_transforms`, `list_sinks`, `inspect_prompt_targets` | `upsert_node`, `splice_transform`, `upsert_edge`, `remove_node`, `remove_edge`, `set_metadata`, `patch_node_options`, `change_substring` |
| Outputs | — | `set_output`, `remove_output`, `patch_output_options` |
| Secrets | `list_secret_refs`, `validate_secret_ref` | `wire_secret_ref` |
| Reports | — | `report_composer_bug` |

Typed producers now in place:

- **Argument errors.** `canonicalize_pydantic_cause` and
  `canonicalize_schema_violations` return lists of
  `CanonicalValidationDiagnostic` (`contracts/composer_audit.py`).
  `arg_error_payload` (`web/composer/tool_error_payloads.py`) returns
  `ComposerArgErrorPayload`.
- **Tool results.** `ToolResult.to_dict(*, include_data=True)` returns
  `ToolResultPayload` (`web/composer/tools/_common.py`).
- **Model listing.** The `list_models` producer emits the two typed variants
  that `ModelListResponse` and `ModelProvidersResponse`
  (`web/composer/tools/_generation_responses.py`) admit and encode.
- **Admitted arguments.** `_execute_set_output` takes the admitted
  `_SetOutputArgumentsModel` (`web/composer/tools/outputs.py`), and the
  `get_plugin_assistance` core takes `GetPluginAssistanceArgumentsModel`.
- **Failure routes.** An omitted failure route, an explicit null and a
  supplied value are distinct alternatives (`OmittedFailureRoute` and its
  siblings in `web/composer/tools/_common.py`), read from Pydantic
  field presence.
- **Planner attempts.** `finish_attempt` (`web/composer/pipeline_planner.py`)
  takes the phase, outcome and led-to enums from
  `contracts/composer_planner_audit.py`.
- **Provider reasoning.** `_normalize_provider_artifact`
  (`web/composer/llm_response_parsing.py`) types its output as JSON.

## Owned vocabularies

| Vocabulary | Where | Values |
| --- | --- | --- |
| Batch prerequisite resources | `ResourceKind`, `web/composer/batch_dependencies.py` | `component`, `connection`, `edge`, `node`, `output`, `source` |
| Diagnostic evidence domains | `DiagnosticEvidenceDomain`, `web/composer/diagnostic_evidence.py` | `tool-authoring`, `tool-failure`, `provider-failure`, `provider-request`, `planner-candidate`, `operation-failure` |
| Audit information | `AuditInfoResponse`, `web/composer/tools/generation.py` | four keys; `enabled` is always true and `composer_modifiable` always false |

Plugin names, connection and sink names, plugin-owned configuration and
authored text are open values. Registry and graph lookups decide which
names are usable in a given state.

## `set_pipeline` arguments

`build_set_pipeline_candidate` (`web/composer/tools/sessions.py`) tells an
omitted sink `options` field from an explicit empty object by reading the
admitted model's field-presence metadata. The wire path, a frozen custody
retry and a direct Python call therefore make the same decision. For prompt
and inline-blob custody, the handler copies the direct call's original
arguments instead of hashing a model dump, which could change key order,
presence or normalized values.

## Soft-mapping census

The counting rules and per-file counts are in
`config/cicd/soft-mapping-census.yaml`. Totals read from that file:

| Tree | Web Composer soft (80 files) | Web Composer boundary | Repository soft |
| --- | ---: | ---: | ---: |
| `ffa7e672` (programme base) | 868 | 23 | 2,615 |
| `99a10c732c` (PR #395 merged) | 814 | 23 | 2,553 |
