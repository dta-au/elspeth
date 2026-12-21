"""Unproved evidence sites per plugin file, by path below the plugin root.

The runtime limits still apply to them. Lower a count when a site is proved.
Raise one only for a value that is bounded by something the source cannot
show here, such as a validated option.
"""

from __future__ import annotations

from typing import Final

UNPROVED_SITES: Final[dict[str, int]] = {
    "infrastructure/clients/http.py": 1,
    "infrastructure/pooling/executor.py": 8,
    "transforms/_batch_row_types.py": 5,
    "transforms/aws/_guardrail_transform.py": 10,
    "transforms/aws/textract_document_analysis.py": 27,
    "transforms/aws/textract_inline_analysis.py": 12,
    "transforms/azure/analyze_lro.py": 9,
    "transforms/azure/base.py": 13,
    "transforms/azure/content_safety.py": 2,
    "transforms/azure/content_understanding.py": 1,
    "transforms/azure/document_intelligence.py": 1,
    "transforms/azure/prompt_shield.py": 1,
    "transforms/batch_classifier_metrics.py": 5,
    "transforms/batch_data_quality_report.py": 2,
    "transforms/batch_distribution_profile.py": 6,
    "transforms/batch_drift_compare.py": 8,
    "transforms/batch_duplicate_annotator.py": 2,
    "transforms/batch_effect_size.py": 7,
    "transforms/batch_experiment_compare.py": 7,
    "transforms/batch_outlier_annotator.py": 8,
    "transforms/batch_paired_preference.py": 10,
    "transforms/batch_rank.py": 4,
    "transforms/batch_replicate.py": 6,
    "transforms/batch_stats.py": 8,
    "transforms/batch_threshold_summary.py": 4,
    "transforms/batch_top_k.py": 3,
    "transforms/blob_csv_expand.py": 4,
    "transforms/blob_fetch.py": 11,
    "transforms/blob_json_expand.py": 17,
    "transforms/blob_text_expand.py": 10,
    "transforms/field_mapper.py": 3,
    "transforms/file_inject.py": 5,
    "transforms/json_explode.py": 3,
    "transforms/keyword_filter.py": 4,
    "transforms/line_explode.py": 6,
    "transforms/llm/image_inputs.py": 22,
    "transforms/llm/result_checks.py": 1,
    "transforms/llm/transform.py": 36,
    "transforms/llm/validation.py": 1,
    "transforms/pdf_rasterize.py": 18,
    "transforms/rag/core.py": 8,
    "transforms/rag/query.py": 8,
    "transforms/reference_join.py": 2,
    "transforms/report_assemble.py": 2,
    "transforms/truncate.py": 3,
    "transforms/type_coerce.py": 3,
    "transforms/value_transform.py": 3,
    "transforms/web_scrape.py": 28,
    "transforms/web_scrape_errors.py": 3,
    "transforms/web_scrape_links.py": 1,
}
