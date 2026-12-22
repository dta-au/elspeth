"""Bounded source rows and exact counts for terminal transform failures."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import cast

from sqlalchemy import and_, select
from sqlalchemy.engine import Connection

from elspeth.contracts.errors import AuditIntegrityError, TransformErrorCategory
from elspeth.contracts.transform_failures import TransformFailureDetailsError, TransformFailureRow, TransformFailureSummary
from elspeth.core.landscape.data_flow.serialization import read_transform_verdict
from elspeth.core.landscape.schema import rows_table, tokens_table
from elspeth.core.landscape.terminal_transform_failures import deciding_transform_errors

TRANSFORM_FAILURE_LIMIT = 5
_logger = logging.getLogger(__name__)

# Both displays use this vocabulary. No exception message or row content enters the report.
TRANSFORM_REASON_TEXT: Mapping[TransformErrorCategory, str] = {
    "required_input_field_blank": "A required input field was blank.",
    "api_error": "The service reported an error.",
    "api_call_failed": "The service request failed.",
    "llm_call_failed": "The language model request failed.",
    "network_error": "A network error interrupted the request.",
    "permanent_error": "The step encountered a permanent error.",
    "retry_exhausted": "The step used all its retry attempts.",
    "retry_timeout": "The step ran out of time to retry.",
    "transient_error_no_retry": "A temporary error occurred while retries were disabled.",
    "missing_field": "A required field was missing.",
    "missing_scan_field": "A field selected for scanning was missing.",
    "no_scannable_fields": "The row had no text fields to scan.",
    "type_mismatch": "A value had the wrong type.",
    "validation_failed": "The row failed validation.",
    "invalid_input": "The step could not use the input.",
    "too_many_lines": "The input exceeded the line limit.",
    "output_too_large": "The output exceeded the size limit.",
    "blob_not_found": "The stored input could not be found.",
    "blob_too_large": "The stored input exceeded the size limit.",
    "decode_failed": "The input could not be decoded.",
    "empty_csv": "The CSV file was empty.",
    "csv_exhausted_during_skip_rows": "The CSV file ended while skipping initial rows.",
    "csv_parse_error": "The CSV data could not be parsed.",
    "csv_header_error": "The CSV header was invalid.",
    "csv_config_error": "The CSV settings were invalid.",
    "csv_column_count_mismatch": "The CSV row had the wrong number of columns.",
    "too_many_rows": "The input exceeded the row limit.",
    "too_many_images": "The request exceeded the image limit.",
    "expand_width_exceeded": "The expansion would have produced too many rows.",
    "pdf_encrypted": "The PDF was password protected.",
    "pdf_malformed": "The PDF could not be parsed.",
    "pdf_page_render_failed": "A PDF page could not be rendered.",
    "pdf_page_too_large": "A PDF page exceeded the pixel limit.",
    "pdf_output_too_large": "The rendered PDF exceeded the output size limit.",
    "render_timeout": "Rendering took too long.",
    "template_rendering_failed": "The template could not be rendered.",
    "template_context_failed": "The step could not prepare the template inputs.",
    "all_templates_failed": "Every template failed to render.",
    "json_parse_failed": "The step could not parse the JSON.",
    "invalid_json": "The input was invalid JSON.",
    "invalid_json_response": "The service returned invalid JSON.",
    "invalid_json_type": "The JSON value had the wrong type.",
    "empty_choices": "The model returned no choices.",
    "malformed_response": "The service response had an unexpected format.",
    "missing_output_field": "A required output field was missing.",
    "response_truncated": "The response ended before it was complete.",
    "batch_error": "An error occurred during batch processing.",
    "batch_create_failed": "The batch could not be created.",
    "batch_failed": "The batch failed.",
    "batch_cancelled": "The batch was cancelled.",
    "batch_expired": "The batch expired.",
    "batch_timeout": "The batch took too long.",
    "batch_retrieve_failed": "The batch could not be retrieved.",
    "file_upload_failed": "The file upload failed.",
    "file_download_failed": "The file download failed.",
    "all_output_lines_malformed": "Every output line was malformed.",
    "all_rows_failed": "Every row in the batch failed.",
    "result_not_found": "The step could not find the result.",
    "query_failed": "The query failed.",
    "multi_query_failed": "One of the required queries failed.",
    "context_length_exceeded": "The request exceeded the model's context limit.",
    "rate_limited": "The service limited the request rate.",
    "content_extraction_failed": "The step could not extract the content.",
    "non_text_content_type": "The response did not contain text.",
    "unsupported_content_type": "The content format was unsupported.",
    "body_too_large": "The response exceeded the size limit.",
    "retrieval_failed": "The search request failed.",
    "no_results": "The search returned no results.",
    "no_regex_match": "The text did not match the pattern.",
    "regex_timeout": "Matching the pattern took too long.",
    "blocked_content": "A content check blocked the row.",
    "content_filtered": "The service filtered the content.",
    "content_safety_violation": "The content failed a safety check.",
    "prompt_injection_detected": "The scan detected a prompt injection.",
    "guardrail_partial_coverage": "The safety check covered only part of the input.",
    "unknown_category": "The service returned an unknown category.",
    "non_string_field": "A field selected for scanning did not contain text.",
    "field_type_mismatch": "An output field had the wrong type.",
    "field_collision": "The output would have overwritten an existing field.",
    "declared_field_is_header_spelling": "An input field used the original header instead of the normalized name.",
    "target_is_header_spelling": "An output field used the original header instead of the normalized name.",
    "contract_violation": "The row violated a data contract.",
    "multiple_contract_violations": "The row violated several data contract rules.",
    "float_overflow": "A calculation exceeded the numeric range.",
    "non_finite_usage": "The model returned invalid usage numbers.",
    "shutdown_requested": "Shutdown interrupted a retry.",
    "cancelled_after_partial_work": "Stopped during shutdown after an earlier step ran. The row was not retried to avoid repeating that step.",
    "unexpected_pool_error": "A worker stopped with an unexpected error.",
    "test_error": "The test step returned an error.",
    "property_test_error": "A property test failed.",
    "simulated_failure": "The step simulated a failure.",
    "deliberate_failure": "The step deliberately failed the row.",
    "intentional_failure": "The step was configured to fail intentionally.",
    "empty_batch": "The batch was empty.",
    "all_non_finite": "The batch contained no finite numbers.",
    "transport_exception": "The connection failed while retrieving the batch.",
    "invalid_copies": "The requested number of copies was invalid.",
    "analysis_failed": "Document analysis failed.",
    "poll_timeout": "The step timed out waiting for analysis to finish.",
    "operation_location_missing": "The service omitted the analysis status address.",
    "operation_location_untrusted": "The analysis status address was untrusted.",
    "bucket_region_mismatch": "The storage bucket was in a different region than expected.",
    "bucket_region_unverified": "The storage bucket's region could not be verified.",
    "submit_failed": "The document could not be submitted for analysis.",
    "poll_failed": "The step could not check the analysis status.",
    "partial_success": "The service completed only part of the analysis.",
    "pagination_cycle": "The service repeated a results page.",
    "pagination_limit_exceeded": "The results exceeded the page limit.",
    "too_many_blocks": "The document exceeded the block limit.",
    "result_too_large": "The analysis result exceeded the size limit.",
    "limiter_wait_exceeded": "The request waited too long for the rate limiter.",
    "unexpected_tool_calls": "The model called tools instead of answering.",
    "empty_completion": "The model returned an empty answer.",
    "reference_miss": "No matching reference value was found.",
    "file_inject_miss": "No file matched the row's key.",
}


INVALID_TRANSFORM_DETAILS = TransformFailureDetailsError("Invalid transform failure details in the audit record.")
_INVALID_POSITION = TransformFailureDetailsError("Missing or invalid source position in the audit record.")


def _recorded_reason(details_json: str | None) -> TransformErrorCategory | TransformFailureDetailsError:
    try:
        return cast(TransformErrorCategory, read_transform_verdict(details_json)["reason"])
    except AuditIntegrityError:
        return INVALID_TRANSFORM_DETAILS


def read_transform_failures(
    conn: Connection, run_ids: Sequence[str], *, include_routed: bool = False
) -> dict[str, TransformFailureSummary]:
    """Read deciding discards, plus named error routes when reporting all CLI failures.

    The two outer joins target unique keys, so each deciding token contributes
    once even if its position is missing. Count before reading details. A bad
    record anywhere in a run invalidates that run's entire reason projection.
    """
    deciding = deciding_transform_errors(run_ids).subquery()
    tokens, rows = tokens_table, rows_table
    query = (
        select(deciding, tokens.c.row_id, rows.c.source_row_index)
        .select_from(
            deciding.outerjoin(tokens, and_(tokens.c.run_id == deciding.c.run_id, tokens.c.token_id == deciding.c.token_id)).outerjoin(
                rows, and_(rows.c.run_id == tokens.c.run_id, rows.c.row_id == tokens.c.row_id)
            )
        )
        .order_by(deciding.c.run_id, rows.c.source_row_index, deciding.c.transform_id, tokens.c.row_id, deciding.c.token_id)
    )
    totals: Counter[str] = Counter()
    errors: dict[str, TransformFailureDetailsError] = {}
    counts: dict[str, Counter[tuple[str, TransformErrorCategory]]] = {run_id: Counter() for run_id in run_ids}
    samples: dict[str, list[TransformFailureRow]] = {run_id: [] for run_id in run_ids}
    for record in conn.execute(query.execution_options(yield_per=256)):
        run_id = record.run_id
        included = include_routed or record.destination == "discard"
        if included:
            totals[run_id] += 1
        if run_id in errors:
            continue
        if record.row_id is None or type(record.source_row_index) is not int or record.source_row_index < 0:
            errors[run_id] = _INVALID_POSITION
            continue
        reason = _recorded_reason(record.error_details_json)
        if isinstance(reason, TransformFailureDetailsError):
            errors[run_id] = reason
            continue
        if not included:
            continue
        counts[run_id][record.transform_id, reason] += 1
        sample = samples[run_id]
        if len(sample) < TRANSFORM_FAILURE_LIMIT:
            sample.append(TransformFailureRow(record.row_id, record.source_row_index, record.token_id, record.transform_id, reason))

    summaries: dict[str, TransformFailureSummary] = {}
    for run_id in run_ids:
        if run_id in errors:
            problem = errors[run_id]
            _logger.error("Run %s: %s: %s", run_id, problem.error_type, problem.message)
            summaries[run_id] = TransformFailureSummary(totals[run_id], {}, (), problem)
        else:
            summaries[run_id] = TransformFailureSummary(totals[run_id], counts[run_id], tuple(samples[run_id]))
    return summaries
