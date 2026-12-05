# Composer contract inventory on release 0.8.21

The inventory starts at `dc37104c`. The synchronous registry contained 44 declarations. All 21 discovery declarations already had a selected response contract. The 23 mutation declarations use the mutation result path. The census counted 832 soft annotations in 80 Composer files, plus 23 boundary-parsed sites. Closed sets of text values also need an inventory because a parameter annotated `str` does not appear in those counts.

## Registered tools

The names below come from the eight `TOOLS_IN_MODULE` tuples collected by `tools/_registry.py`. Discovery payloads pass through the declaration's selected response contract. Cacheable discoveries also readmit the cached payload. Mutation results use the mutation envelope. The dispatcher handles the asynchronous effects `request_advisor_hint` and `request_interpretation_review` separately.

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

## Internal decisions and producer contracts

| Contract | ELSPETH owns | Compatibility check |
| --- | --- | --- |
| Batch prerequisites | The six resource kinds used to match a failed call with a later dependent call | Exercise each kind against absent and present resources. A caller can choose the resource name. The wire selector continues to accept only its existing subset of kinds. |
| Pipeline diff | The change keys, optional baseline and source sections, warning lists and total | Compare Web and MCP results, field order and omissions. Verify the selected response contract and the tool's uncached policy. |
| Audit information | The four output keys and the two fixed boolean values | Exercise the producer, exact boolean validation, selected encoding and cache readmission. |
| Private diagnostic identity | The six domains used to distinguish evidence IDs | Compare the stored ID prefix and digest. Correlation IDs are caller data. Unknown domains retain their existing runtime refusal. |
| Advisor sign-off | The reason carried from the advisor decision to the wording selector | Exercise flagged, unavailable, held and published paths, including the existing fallback and treatment of private findings. |
| Validation explanation | The result keys in each explanation branch | Compare the first matching explanation, presence and position of `error_code`, and the original input text. |

## Argument admission and custody

`build_set_pipeline_candidate` needs to distinguish an omitted sink `options` field from an explicit empty object. Its admitted output model records that distinction. The wire, frozen custody retry and direct Python paths can use the same field-presence decision.

The registered `set_pipeline` handler retains the original arguments for prompt and inline-blob custody. Hashing a model dump there could change key order, presence or normalized values. The original mapping is the input to that hash.

Plugin names, connection and sink names, plugin-owned configuration, and authored text are open values. Registry or graph lookups establish which names are usable in a given state. Each new typed result family belongs at its producer, with the existing selected-response contract continuing to govern egress.

## Saved state

The current writer defines the snapshot format for both direct restore and proposal restore. The root carries `version`, `sources`, `nodes`, `edges`, `outputs` and `metadata`. Source names are object keys. The existing single-source authoring form is converted before the graph is saved. A positive integer version can be carried into tool results, discovery caches and diffs after admission.

Restore checks structural fields without requiring a draft to be runnable. A named plugin can be unavailable and a required routing decision can be unresolved. Plugin option keys and nested JSON values remain open. Preserve insertion order, duplicates in authored arrays, nullable fields and the writer's omission rules. Compare current-format writer bytes and proposal hashes directly with the release fixtures.

The stored `trigger` object preserves JSON values. A selected `get_pipeline_state` response admits the authored trigger fields `count`, `timeout_seconds` and `condition` with their declared types. A record can pass storage restore and still be refused by this response contract.

Check the storage adapters too. Copying a checkpoint or applying a proposal must refuse unreadable stored state before publishing a replacement. Shared import must verify the name before it creates a session. See the upgrade notes for existing records that need reinspection. [Upgrade notes](../../../CHANGELOG.md)

The fenced session store takes an internal `CompositionStateData` record. Composer and recovery callers supply graph sections from `CompositionState.to_dict()`. A caller constructing this DTO directly is responsible for supplying admitted graph sections. The store adds checkpoint version, provenance and immutability guarantees.

## Census checkpoints

The tracked census and its counting rules are in `config/cicd/soft-mapping-census.yaml`. Each Web Composer measurement includes 80 files and counts 23 boundary-parsed annotations separately.

| Checkpoint | Web Composer soft annotations | Repository soft annotations |
| --- | ---: | ---: |
| Release base `ffa7e672` | 868 | 2,615 |
| Eight original slices through `0186a309` | 841 | 2,592 |
| Planner and state hardening through `dc37104c` | 832 | 2,570 |
| Current-format restore and diagnostic projections through `2f839983` | 814 | 2,553 |
