"""Owned classifications for unusable service responses."""

import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from elspeth.contracts.http_policy import HTTPFailureCode

CAUSE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")


class MalformedResponseReason(StrEnum):
    INVALID_JSON = "json.invalid"
    NON_TEXT_BODY = "json.non_text_body"
    CONTENT_SAFETY_SHAPE = "content_safety.invalid_analysis"
    PROMPT_SHIELD_SHAPE = "prompt_shield.invalid_analysis"
    SUBMIT_STATUS = "lro.submit_status"
    LOCATION_MISSING = "lro.operation_location_missing"
    LOCATION_UNTRUSTED = "lro.operation_location_untrusted"
    POLL_STATUS = "lro.poll_status"
    POLL_RESULT = "lro.poll_result"
    ANALYZE_RESULT = "lro.invalid_result"
    CU_CONTENTS_MISSING = "cu.contents_missing"
    CU_CONTENTS_NOT_LIST = "cu.contents_not_list"
    CU_CONTENT_NOT_OBJECT = "cu.content_not_object"
    CU_MARKDOWN_NOT_STR = "cu.markdown_not_str"
    CU_KIND_MISSING = "cu.kind_missing"
    CU_KIND_NOT_STR = "cu.kind_not_str"
    CU_KIND_UNKNOWN = "cu.kind_unknown"
    CU_PAGE_RANGE_INVALID = "cu.page_range_invalid"
    SEARCH_SHAPE = "search.invalid_results"
    SEARCH_CHUNK = "search.invalid_chunk"
    SEARCH_SCORE = "search.non_finite_score"
    COMPLETION_CONTRACT = "completion.contract_header"
    COMPLETION_ENVELOPE = "completion.invalid_envelope"
    READINESS_DOCUMENT = "readiness.invalid_document"
    FLOW_HTTP = "flow.invalid_http_response"
    FLOW_PAGE = "flow.invalid_page"
    FLOW_EFFECT = "flow.invalid_effect"
    SEARCH_COUNT = "search.invalid_count"
    CONTENT_INVALID = "content.invalid"
    CONTENT_CODING_INVALID = "coding.invalid"
    MEDIA_TYPE_INVALID = "media_type.invalid"
    CHARSET_LABEL_INVALID = "charset.label_invalid"
    RESULT_PAGE = "result.invalid_page"
    RESULT_AGGREGATE = "result.aggregate_invalid"
    RESULT_INLINE = "result.inline_invalid"
    CLASSIFIER_FAILED = "classifier_failed"


class ResponseRefusedReason(StrEnum):
    CONTENT_TYPE_NOT_ALLOWED = "content_type_not_allowed"
    LINK_NOT_ALLOWED = "link.not_allowed"
    NOT_RETAINED_AUDIT_BOUND = "not_retained.audit_bound"
    NOT_RETAINED_LINK_RELATION = "not_retained.link_relation"
    NOT_RETAINED_LINK_PARAMETERS = "not_retained.link_parameters"
    NOT_RETAINED_LINK_WHITESPACE = "not_retained.link_whitespace"
    NOT_RETAINED_CAPABILITY_QUERY = "not_retained.capability_query"
    NOT_RETAINED_QUERY_FIELDS = "not_retained.query_fields"
    NOT_RETAINED_EMPTY_QUERY_KEY = "not_retained.empty_query_key"
    NOT_RETAINED_REPLAY_UNSAFE = "not_retained.replay_unsafe"
    NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS = "not_followed.multiple_next_targets"
    MODEL_NOT_SERVED = "model_not_served"
    CAPABILITY_MISSING = "capability_missing"
    CONTRACT_MISMATCH = "contract_mismatch"
    CHARSET_NOT_ALLOWED = "charset_not_allowed"
    DEFAULT_CHARSET = "charset.default_decode_failed"
    EMPTY_BODY_NOT_EXTRACTABLE = "content.empty_not_extractable"
    JSON_LIMIT = "json.local_limit"
    JSON_CANONICAL_LIMIT = "json.canonical_limit"
    CONTENT_CODING_NOT_SUPPORTED = "coding.not_supported"
    DECODER_STALLED = "coding.decoder_stalled"
    LENGTH_UNMEASURED = "coding.length_unmeasured"
    DECOMPRESSION_RATIO = "coding.ratio_limit"
    XML_DOCTYPE = "xml.doctype_not_allowed"
    SIZE_LIMIT = "response.size_limit"
    RESULT_LIMIT = "result.limit_exceeded"
    PAGE_COUNT = "result.multiple_pages"


NOT_RETAINED_REASONS: frozenset[ResponseRefusedReason] = frozenset(
    {
        ResponseRefusedReason.NOT_RETAINED_AUDIT_BOUND,
        ResponseRefusedReason.NOT_RETAINED_LINK_RELATION,
        ResponseRefusedReason.NOT_RETAINED_LINK_PARAMETERS,
        ResponseRefusedReason.NOT_RETAINED_LINK_WHITESPACE,
        ResponseRefusedReason.NOT_RETAINED_CAPABILITY_QUERY,
        ResponseRefusedReason.NOT_RETAINED_QUERY_FIELDS,
        ResponseRefusedReason.NOT_RETAINED_EMPTY_QUERY_KEY,
        ResponseRefusedReason.NOT_RETAINED_REPLAY_UNSAFE,
    }
)


class ServiceReportedFailureReason(StrEnum):
    NOT_READY = "readiness.not_ready"
    JOB_FAILED = "job.failed"
    JOB_CANCELED = "job.canceled"
    PARTIAL_SUCCESS = "job.partial_success"


type HTTPBodyReason = MalformedResponseReason | ResponseRefusedReason
type ResponseReason = HTTPBodyReason | ServiceReportedFailureReason

# Only these reasons are raised during wire consumption and canonical
# admission. The policy preserves its public codes while audit names the
# owner and the exact reason.
HTTP_BODY_POLICY_CODES: Mapping[HTTPBodyReason, HTTPFailureCode] = MappingProxyType(
    {
        MalformedResponseReason.CONTENT_CODING_INVALID: "invalid_encoding",
        MalformedResponseReason.CONTENT_INVALID: "invalid_encoding",
        ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED: "invalid_encoding",
        ResponseRefusedReason.DECODER_STALLED: "invalid_encoding",
        ResponseRefusedReason.LENGTH_UNMEASURED: "invalid_encoding",
        ResponseRefusedReason.SIZE_LIMIT: "response_too_large",
        ResponseRefusedReason.DECOMPRESSION_RATIO: "response_too_large",
        ResponseRefusedReason.JSON_CANONICAL_LIMIT: "invalid_json",
    }
)


class MalformedResponseError(Exception):
    """A service response that fails an owned admission rule."""

    def __init__(self, message: str, *, reason: MalformedResponseReason) -> None:
        super().__init__(message)
        if type(reason) is not MalformedResponseReason:
            raise ValueError("invalid malformed response classification")
        self.reason = reason


class ResponseRefusedError(Exception):
    """The configured policy cannot accept a well-formed response."""

    def __init__(self, message: str, *, reason: ResponseRefusedReason) -> None:
        super().__init__(message)
        if type(reason) is not ResponseRefusedReason:
            raise ValueError("invalid refused response classification")
        self.reason = reason


class ServiceReportedFailureError(Exception):
    """The service itself reported an unsuccessful outcome."""

    def __init__(self, message: str, *, reason: ServiceReportedFailureReason, cause: str | None = None) -> None:
        super().__init__(message)
        if type(reason) is not ServiceReportedFailureReason:
            raise ValueError("invalid service failure classification")
        if cause is not None and (type(cause) is not str or CAUSE_TOKEN.fullmatch(cause) is None):
            raise ValueError("invalid service cause")
        self.reason = reason
        self.cause = cause


def response_error_type(reason: ResponseReason) -> str:
    if type(reason) is MalformedResponseReason:
        return MalformedResponseError.__name__
    if type(reason) is ResponseRefusedReason:
        return ResponseRefusedError.__name__
    if type(reason) is ServiceReportedFailureReason:
        return ServiceReportedFailureError.__name__
    raise ValueError("invalid HTTP response classification")
