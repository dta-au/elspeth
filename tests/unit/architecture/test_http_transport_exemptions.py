"""Inventory the reviewed transport-only response decisions."""

import ast
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers.tree_gate import iter_gate_files

_SRC = Path(__file__).resolve().parents[3] / "src"
_OWNER = "elspeth/plugins/infrastructure/clients/http.py"
type Site = tuple[str, str, str, tuple[str, ...]]

_REVIEWED: tuple[Site, ...] = ()


def _aliases(nodes: Iterable[ast.AST]) -> dict[str, str]:
    return {item.asname: item.name for node in nodes if isinstance(node, ast.ImportFrom) for item in node.names if item.asname}


def _transport_sites(path: str, module: ast.Module) -> tuple[Site, ...]:
    nodes = tuple(ast.walk(module))
    parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    imports = _aliases(nodes)

    sites: list[Site] = []
    for constructor in nodes:
        if not isinstance(constructor, (ast.Name, ast.Attribute, ast.Call)) or _static_name(constructor, imports) != "TransportOnly":
            continue
        node = parents[constructor]
        if path == _OWNER and _is_type_reference(constructor, node, parents):
            continue
        assert isinstance(node, ast.Call) and node.func is constructor, (
            path,
            constructor.lineno,
            "TransportOnly must be constructed directly",
        )
        keyword = parents[node]
        request = parents[keyword]
        assert isinstance(keyword, ast.keyword) and keyword.arg == "response_classifier", (path, node.lineno)
        assert isinstance(request, ast.Call) and isinstance(request.func, ast.Attribute), (path, node.lineno)
        assert len(node.keywords) == 1 and node.keywords[0].arg == "rows" and not node.args, (path, node.lineno)
        rows = ast.literal_eval(node.keywords[0].value)
        assert isinstance(rows, tuple) and rows and all(isinstance(row, str) for row in rows), (path, node.lineno)

        scope: ast.AST = request
        while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = parents[scope]
        method = request.func.attr
        if request.args and isinstance(first := request.args[0], ast.Constant) and isinstance(first.value, str):
            method = f"{method}:{first.value}"
        scope_name = scope.name if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else "<module>"
        sites.append((path, scope_name, method, rows))
    return tuple(sites)


def _is_type_reference(constructor: ast.expr, parent: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Recognize the classifier type declaration and the owner's runtime type checks."""
    if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitOr):
        alias = parents[parent]
        return isinstance(alias, ast.TypeAlias) and alias.name.id == "ResponseClassifier"
    if isinstance(parent, ast.Compare):
        return (
            parent.comparators == [constructor]
            and len(parent.ops) == 1
            and isinstance(parent.ops[0], ast.IsNot)
            and isinstance(parent.left, ast.Call)
            and isinstance(parent.left.func, ast.Name)
            and parent.left.func.id == "type"
        )
    return (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "isinstance"
        and len(parent.args) == 2
        and parent.args[1] is constructor
    )


def _check_reviewed_sites(actual: tuple[Site, ...], reviewed: tuple[Site, ...]) -> None:
    actual_counts, reviewed_counts = Counter(actual), Counter(reviewed)
    new = actual_counts - reviewed_counts
    stale = reviewed_counts - actual_counts
    assert not new and not stale, f"Unreviewed transport-only uses {new}. Stale exemptions {stale}."


def test_no_production_request_uses_transport_only() -> None:
    actual = tuple(
        site
        for path in iter_gate_files(_SRC)
        for site in _transport_sites(path.relative_to(_SRC).as_posix(), ast.parse(path.read_bytes(), filename=str(path)))
    )
    assert _REVIEWED == ()
    _check_reviewed_sites(actual, _REVIEWED)


def test_transport_only_inventory_detects_an_unlisted_use() -> None:
    module = ast.parse(
        "from elspeth.plugins.infrastructure.clients.http import TransportOnly as Exemption\n"
        "def fetch(client):\n"
        "    client.get('/data', response_classifier=Exemption(rows=('Z-999',)))\n"
    )
    with pytest.raises(AssertionError, match=r"Unreviewed transport-only uses.*Z-999"):
        _check_reviewed_sites(_transport_sites("extra.py", module), ())


def test_transport_only_inventory_detects_a_stale_exemption() -> None:
    with pytest.raises(AssertionError, match=r"Stale exemptions.*Z-999"):
        _check_reviewed_sites((), (("extra.py", "fetch", "get:/data", ("Z-999",)),))


@pytest.mark.parametrize(
    "reference", ["Exemption", "http.TransportOnly", "getattr(http, 'TransportOnly')"], ids=["import-alias", "qualified", "getattr"]
)
def test_transport_only_inventory_rejects_constructor_assignment(reference: str) -> None:
    module = ast.parse(
        "from elspeth.plugins.infrastructure.clients.http import TransportOnly as Exemption\n"
        "from elspeth.plugins.infrastructure.clients import http\n"
        f"constructor = {reference}\n"
        "def fetch(client):\n"
        "    client.get('/data', response_classifier=constructor(rows=('Z-999',)))\n"
    )
    with pytest.raises(AssertionError, match="TransportOnly must be constructed directly"):
        _transport_sites("extra.py", module)


_REASONS = {
    "MalformedResponseError": frozenset(
        [
            "json.invalid",
            "json.non_text_body",
            "content_safety.invalid_analysis",
            "prompt_shield.invalid_analysis",
            "lro.submit_status",
            "lro.operation_location_missing",
            "lro.operation_location_untrusted",
            "lro.poll_status",
            "lro.poll_result",
            "lro.invalid_result",
            "cu.contents_missing",
            "cu.contents_not_list",
            "cu.content_not_object",
            "cu.markdown_not_str",
            "cu.kind_missing",
            "cu.kind_not_str",
            "cu.kind_unknown",
            "cu.page_range_invalid",
            "search.invalid_results",
            "search.invalid_chunk",
            "search.non_finite_score",
            "completion.contract_header",
            "completion.invalid_envelope",
            "readiness.invalid_document",
            "flow.invalid_http_response",
            "flow.invalid_page",
            "flow.invalid_effect",
            "search.invalid_count",
            "content.invalid",
            "coding.invalid",
            "media_type.invalid",
            "charset.label_invalid",
            "result.invalid_page",
            "result.aggregate_invalid",
            "result.inline_invalid",
            "classifier_failed",
        ]
    ),
    "ResponseRefusedError": frozenset(
        [
            "content_type_not_allowed",
            "link.not_allowed",
            "not_retained.audit_bound",
            "not_retained.link_relation",
            "not_retained.link_parameters",
            "not_retained.link_whitespace",
            "not_retained.capability_query",
            "not_retained.query_fields",
            "not_retained.empty_query_key",
            "not_retained.replay_unsafe",
            "not_followed.multiple_next_targets",
            "model_not_served",
            "capability_missing",
            "contract_mismatch",
            "charset_not_allowed",
            "charset.default_decode_failed",
            "content.empty_not_extractable",
            "json.local_limit",
            "json.canonical_limit",
            "coding.not_supported",
            "coding.decoder_stalled",
            "coding.length_unmeasured",
            "coding.ratio_limit",
            "xml.doctype_not_allowed",
            "response.size_limit",
            "result.limit_exceeded",
            "result.multiple_pages",
        ]
    ),
    "ServiceReportedFailureError": frozenset({"readiness.not_ready", "job.failed", "job.canceled", "job.partial_success"}),
}


def _static_name(expr: ast.expr, imports: dict[str, str]) -> str:
    """Resolve a direct name, qualified attribute or literal getattr access."""
    if isinstance(expr, ast.Name):
        return imports.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Call) and len(expr.args) >= 2 and _static_name(expr.func, imports) == "getattr":
        field = expr.args[1]
        if isinstance(field, ast.Constant) and isinstance(field.value, str):
            return field.value
    return ""


def test_http_policy_codes_partition_transport_body_and_limiter_failures() -> None:
    from elspeth.contracts.http_policy import HTTP_FAILURE_CODES
    from elspeth.contracts.malformed_response import HTTP_BODY_POLICY_CODES

    transport_only = {"authority_refused", "deadline_exceeded", "transport_failed"}
    no_send = {"limiter_wait_exceeded"}
    body = set(HTTP_BODY_POLICY_CODES.values())
    assert body.isdisjoint(transport_only | no_send)
    assert transport_only | no_send | body == HTTP_FAILURE_CODES


def _check_response_reasons(module: ast.Module, *, http_client: bool = False) -> None:
    """Check direct constructor arguments as well as references to closed enum members."""
    from elspeth.contracts.malformed_response import (
        HTTP_BODY_POLICY_CODES,
        MalformedResponseReason,
        ResponseRefusedReason,
        ServiceReportedFailureReason,
    )

    families = {enum.__name__: enum for enum in (MalformedResponseReason, ResponseRefusedReason, ServiceReportedFailureReason)}
    imports = _aliases(ast.walk(module))

    def name(expr: ast.expr) -> str:
        return _static_name(expr, imports)

    http_errors = (
        {node.name for node in ast.walk(module) if isinstance(node, ast.ClassDef) and any(name(base) == "HTTPError" for base in node.bases)}
        if http_client
        else set()
    )
    classified_types = _REASONS.keys() | {"HTTPResponseBodyRefused"}
    for node in ast.walk(module):
        if isinstance(node, ast.Attribute) and (owner := name(node.value)) in families:
            assert node.attr in families[owner].__members__, f"Unregistered reason {owner}.{node.attr}"
        if not isinstance(node, ast.Call):
            continue
        error = name(node.func)
        if (
            error not in _REASONS
            and error not in {"HTTPCallError", "HTTPResponseBodyRefused", "HTTPPolicyError"}
            and not (http_client and error == "_refuse")
            and not (error in http_errors and any(kw.arg == "reason" for kw in node.keywords))
        ):
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords}
        reason = kwargs.get("reason")
        if error == "_refuse" and node.args:
            reason = node.args[0]
        if error == "HTTPPolicyError" and reason is None:
            code = node.args[0] if node.args else kwargs.get("code")
            if not isinstance(code, ast.Constant) or code.value not in HTTP_BODY_POLICY_CODES.values():
                continue
        if error == "HTTPCallError" and reason is None:
            kind = node.args[0] if node.args else kwargs.get("type")
            message = node.args[1] if len(node.args) > 1 else kwargs.get("message")
            classified = (
                (isinstance(kind, ast.Constant) and kind.value in classified_types)
                or (isinstance(kind, ast.Attribute) and kind.attr == "__name__" and name(kind.value) in classified_types)
                or (isinstance(kind, ast.Call) and name(kind.func) == "response_error_type")
                or (
                    isinstance(kind, ast.Constant)
                    and kind.value == "HTTPPolicyError"
                    and isinstance(message, ast.Constant)
                    and message.value in HTTP_BODY_POLICY_CODES.values()
                )
            )
            if not classified:
                continue
        assert reason is not None, f"Missing reason for {error}"
        # Nominal construction checks forwarded variables and exception fields.
        if isinstance(reason, ast.Name) or (
            isinstance(reason, ast.Attribute) and name(reason.value) not in families and reason.attr != "value"
        ):
            continue
        assert isinstance(reason, ast.Attribute) and (family := name(reason.value)) in families, (
            f"Unregistered reason for {error}: {ast.unparse(reason)}"
        )
        if error in _REASONS:
            assert family == error.removesuffix("Error") + "Reason", f"Unregistered reason for {error}: {ast.unparse(reason)}"
        elif error != "HTTPCallError":
            assert reason.attr in families[family].__members__ and families[family][reason.attr] in HTTP_BODY_POLICY_CODES, (
                f"Unregistered reason for {error}: {ast.unparse(reason)}"
            )


def test_production_response_reasons_are_closed() -> None:
    from typing import get_args, get_type_hints

    from elspeth.contracts.errors import TransformErrorReason
    from elspeth.contracts.malformed_response import (
        NOT_RETAINED_REASONS,
        MalformedResponseReason,
        ResponseRefusedReason,
        ServiceReportedFailureReason,
    )
    from elspeth.plugins.infrastructure.clients.fingerprinting import LinkRetention
    from elspeth.plugins.transforms.web_scrape_pagination import _LINK_LIMITS

    assert get_args(get_type_hints(TransformErrorReason)["refusal"]) == (ResponseRefusedReason.LINK_NOT_ALLOWED.value,)
    assert frozenset(reason for reason in ResponseRefusedReason if reason.value.startswith("not_retained.")) == NOT_RETAINED_REASONS
    assert all(type(reason) is ResponseRefusedReason for reason in NOT_RETAINED_REASONS)
    assert {reason for reason, _ in _LINK_LIMITS.values()} == NOT_RETAINED_REASONS
    assert set(_LINK_LIMITS) == set(LinkRetention)
    assert {
        enum.__name__.removesuffix("Reason") + "Error": frozenset(member.value for member in enum)
        for enum in (MalformedResponseReason, ResponseRefusedReason, ServiceReportedFailureReason)
    } == _REASONS
    for path in iter_gate_files(_SRC):
        _check_response_reasons(ast.parse(path.read_bytes(), filename=str(path)), http_client=path.is_relative_to((_SRC / _OWNER).parent))


def test_azure_malformed_errors_require_a_reason() -> None:
    from inspect import Parameter, signature

    from elspeth.plugins.transforms.azure.analyze_result import MalformedPollBodyError
    from elspeth.plugins.transforms.azure.errors import MalformedResponseError

    for error in (MalformedResponseError, MalformedPollBodyError):
        reason = signature(error).parameters["reason"]
        assert reason.kind is Parameter.KEYWORD_ONLY
        assert reason.default is Parameter.empty


@pytest.mark.parametrize("family", sorted(_REASONS))
def test_reason_inventory_rejects_missing_reason(family: str) -> None:
    with pytest.raises(AssertionError, match="Missing reason"):
        _check_response_reasons(ast.parse(f"raise {family}('invalid')"))


@pytest.mark.parametrize("family", sorted(_REASONS))
@pytest.mark.parametrize("planted", ["'unregistered'", "{enum}.UNREGISTERED"], ids=["literal", "enum"])
def test_reason_inventory_rejects_unknown_classification(family: str, planted: str) -> None:
    reason = planted.format(enum=family.removesuffix("Error") + "Reason")
    with pytest.raises(AssertionError, match="Unregistered reason"):
        _check_response_reasons(ast.parse(f"raise {family}('invalid', reason={reason})"))


@pytest.mark.parametrize(
    "expression",
    [
        "HTTPResponseBodyRefused(response_payload=body)",
        "HTTPResponseBodyRefused(reason='coding.invalid', response_payload=body)",
        "reader._refuse('coding.invalid')",
        "reader._refuse(MalformedResponseReason.CONTENT_INVALID.value)",
        "HTTPPolicyError('invalid_encoding')",
        "HTTPCallError(type='HTTPPolicyError', message='response_too_large')",
        "HTTPCallError(type='ResponseRefusedError', message='invalid')",
        "HTTPCallError(type=response_error_type(reason), message='invalid')",
        "HTTPCallError(type='MalformedResponseError', message='invalid', reason='coding.invalid')",
        "getattr(http, 'HTTPResponseBodyRefused')(response_payload=body)",
        "HTTPResponseBodyRefused(response_payload=body, reason=getattr(data, 'reason'))",
        "getattr(errors, 'ResponseRefusedError')('invalid', reason='response.size_limit')",
        "HTTPResponseBodyRefused(response_payload=body, reason=ServiceReportedFailureReason.NOT_READY)",
        "class Other(httpx.HTTPError): pass\nraise Other(reason='invalid_encoding')",
        "HTTPCallError(type=MalformedResponseError.__name__, message='invalid')",
        "HTTPCallError(type='HTTPResponseBodyRefused', message='invalid')",
    ],
)
def test_body_refusal_gate_rejects_unclassified_calls(expression: str) -> None:
    with pytest.raises(AssertionError, match=r"Missing reason|Unregistered reason"):
        _check_response_reasons(ast.parse(expression), http_client=True)


def test_body_refusal_gate_allows_classified_and_transport_failures() -> None:
    _check_response_reasons(
        ast.parse(
            "HTTPResponseBodyRefused(reason=MalformedResponseReason.CONTENT_CODING_INVALID, response_payload=body)\n"
            "HTTPCallError(type=response_error_type(reason), message=reason.value, reason=reason)\n"
            "HTTPCallError(type='ReadError', message='connection closed')\n"
            "HTTPCallError(type='HTTPPolicyError', message='deadline_exceeded')\n"
            "HTTPPolicyError('deadline_exceeded')\n"
        )
    )


def test_body_refusals_require_a_nominal_reason_at_runtime() -> None:
    from elspeth.contracts.call_data import HTTPCallError, HTTPCallResponse
    from elspeth.contracts.malformed_response import MalformedResponseReason, ServiceReportedFailureReason
    from elspeth.plugins.infrastructure.clients.http import HTTPResponseBodyRefused

    payload = HTTPCallResponse(200, {})
    invalid: Any
    for invalid in (None, MalformedResponseReason.CONTENT_INVALID.value, ServiceReportedFailureReason.NOT_READY):
        with pytest.raises(ValueError, match="invalid HTTP body refusal classification"):
            HTTPResponseBodyRefused(reason=invalid, response_payload=payload)
        with pytest.raises(ValueError, match=r"classified reason|invalid HTTP response classification"):
            HTTPCallError(type="MalformedResponseError", message="invalid", reason=invalid)
    for family in _REASONS:
        with pytest.raises(ValueError, match="classified reason"):
            HTTPCallError(type=family, message="invalid")
    assert "reason" not in HTTPCallError(type="ReadError", message="connection closed").to_dict()


def _check_encoded_reader(tree: ast.Module) -> None:
    """Only encoded octets establish coding completeness in the live reader."""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Attribute, ast.Call)):
            continue
        field = _static_name(node, {})
        assert field not in {"content", "text", "iter_bytes", "iter_text", "is_stream_consumed"}, (
            f"Unexpected predecoded HTTP input: {ast.unparse(node)}"
        )
        if field == "read":
            receiver = node.value if isinstance(node, ast.Attribute) else node.args[0]
            assert _static_name(receiver, {}) != "response", f"Unexpected predecoded HTTP input: {ast.unparse(node)}"


def test_live_body_reader_uses_encoded_stream() -> None:
    from inspect import getsource
    from textwrap import dedent

    from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, _ResponseBodyReader

    for owner in (_ResponseBodyReader, AuditedHTTPClient._consume_response):
        _check_encoded_reader(ast.parse(dedent(getsource(owner))))


@pytest.mark.parametrize(
    "expression",
    [
        "self.response.content",
        "response.iter_bytes()",
        "response.read()",
        "response.is_stream_consumed",
        "getattr(response, 'content')",
        "getattr(response, 'read')()",
    ],
)
def test_raw_reader_gate_controls(expression: str) -> None:
    with pytest.raises(AssertionError, match="predecoded"):
        _check_encoded_reader(ast.parse(expression))
    _check_encoded_reader(ast.parse("reader.read(); stream = self.response.stream"))


# HTTP clients decode admitted bytes explicitly. Every remaining .text read
# belongs to an owned document field or a third-party document model.
_NON_HTTP_TEXT = {
    "elspeth/contracts/chat_parts.py": {"self": 2, "part": 3},
    "elspeth/contracts/composer_messages.py": {"self": 3, "block": 1},
    "elspeth/contracts/errors.py": {"self": 2},
    "elspeth/contracts/plugin_assistance.py": {"self": 3},  # ComposerHint validation and serialization
    "elspeth/contracts/prompt_guard.py": {"self": 1, "part": 3},
    "elspeth/contracts/recorded_error.py": {"recorded": 1, "self": 1},
    "elspeth/contracts/results.py": {"carrier": 2, "_recorded": 1},
    "elspeth/contracts/sink_effects.py": {"self": 12},
    "elspeth/core/landscape/data_flow/serialization.py": {"reason": 2, "recorded": 1},
    "elspeth/core/landscape/scheduler/pending_transform.py": {"producer": 5, "self": 1},
    "elspeth/engine/token_traversal.py": {"recorded": 1},
    "elspeth/plugins/infrastructure/row_time_limit.py": {"record_transform_reason(result.reason)": 1},
    "elspeth/plugins/sinks/csv_sink.py": {"routing.error_reason": 1, "routing.disposition_reason": 1},
    "elspeth/plugins/transforms/aws/textract_document_analysis.py": {"normalized": 1, "query": 1},
    "elspeth/plugins/transforms/aws/textract_inline_analysis.py": {"normalized": 1, "query": 1},
    "elspeth/plugins/transforms/blob_csv_expand.py": {"loaded": 1},
    "elspeth/plugins/transforms/pdf_rasterize.py": {"page": 7},
    "elspeth/plugins/transforms/rag/core.py": {"formatted": 1},
    "elspeth/plugins/transforms/web_scrape.py": {"admitted": 2},
    "elspeth/plugins/transforms/web_scrape_pagination.py": {"admitted": 1},
    "elspeth/web/catalog/schemas.py": {"hint": 1},
    "elspeth/web/composer/advisor_abandonment.py": {"part": 3},
    "elspeth/web/composer/advisor_checkpoint.py": {"part": 4},
    "elspeth/web/composer/advisor_context.py": {
        "_advisor_screenable_prompt_file(key, prompt_files.file(marker), limits_enforced=prompt_files.screen_limits_enforced)": 1,
        "part": 16,
        "prompt_file": 4,
        "value": 2,
        "unit": 2,
    },
    "elspeth/web/composer/advisor_prompt_files.py": {"self": 3},
    # The next one, and visible_tool_event.py below, read RecordedText: a tool call's own arguments, already judged.
    "elspeth/web/composer/advisor_transcript.py": {
        "recorded_call_text(value['tool_name'], value['effective_arguments'])": 1,
    },
    "elspeth/web/composer/call_arguments.py": {"self": 3},
    "elspeth/web/composer/context_budget.py": {"part": 1},
    "elspeth/web/composer/edit_limits.py": {"p": 1},  # A part of the advisor's summary of the draft.
    "elspeth/web/composer/hint_projection.py": {"hint": 2},
    "elspeth/web/composer/prompt_guard.py": {"part": 4},
    "elspeth/web/composer/prompt_guard_rendering.py": {"part": 1, "unit": 3},
    "elspeth/web/composer/proposals.py": {"redacted_arguments": 9},
    "elspeth/web/composer/tools/blobs.py": {"hint": 1},
    "elspeth/web/composer/tools/sources.py": {"caution": 1},
    "elspeth/web/composer/tools/transforms.py": {"hint": 1},
    "elspeth/web/composer/visible_tool_event.py": {"recorded": 2},
    "elspeth/web/coordination/identity_authority.py": {"self": 4, "query": 2},
    "elspeth/web/execution/_rendered_pipeline_yaml.py": {"self._source": 1, "self": 2},
    "elspeth/web/sessions/prompt_file_approval.py": {"selected": 1},  # A reviewed file binding from the prompt snapshot.
    "elspeth/web/sessions/prompt_file_review.py": {"self": 1, "binding": 1},
}


def _text_receiver(node: ast.AST) -> ast.expr | None:
    if isinstance(node, ast.Attribute) and node.attr == "text" and isinstance(node.ctx, ast.Load):
        return node.value
    if (
        isinstance(node, ast.Call)
        and ast.unparse(node.func) in {"getattr", "builtins.getattr"}
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "text"
    ):
        return node.args[0]
    return None


def test_text_gate_controls() -> None:
    for expression in ('getattr(response, "text")', 'builtins.getattr(response, "text", None)', "response.text"):
        receiver = _text_receiver(ast.parse(expression, mode="eval").body)
        assert receiver is not None and ast.unparse(receiver) == "response"
    assert _text_receiver(ast.parse('getattr(response, "content")', mode="eval").body) is None


def _text_receivers(tree: ast.Module) -> Counter[str]:
    return Counter(ast.unparse(receiver) for node in ast.walk(tree) if (receiver := _text_receiver(node)) is not None)


def test_text_inventory_rejects_extra_and_substituted_receivers() -> None:
    reviewed = _NON_HTTP_TEXT["elspeth/web/composer/hint_projection.py"]
    assert _text_receivers(ast.parse("hint.text, hint.text")) == reviewed
    assert _text_receivers(ast.parse("hint.text, response.text")) != reviewed
    assert _text_receivers(ast.parse("hint.text, hint.text, hint.text")) != reviewed


def test_http_response_text_inventory() -> None:
    other: dict[str, Counter[str]] = {}
    for path in iter_gate_files(_SRC):
        if receivers := _text_receivers(ast.parse(path.read_bytes())):
            other[path.relative_to(_SRC).as_posix()] = receivers
    assert other == _NON_HTTP_TEXT


def _link_reparses(path: Path, tree: ast.Module) -> list[int]:
    if path.name in {"uri.py", "link_header.py"} and path in {
        _SRC / "elspeth/contracts/uri.py",
        _SRC / "elspeth/plugins/infrastructure/clients/link_header.py",
    }:
        return []
    banned = {
        "urljoin",
        "urlsplit",
        "urlparse",
        "parse_qsl",
        "match",
        "search",
        "fullmatch",
        "findall",
        "finditer",
        "sub",
        "subn",
        "compile",
    }
    imports = _aliases(ast.walk(tree))

    def reads_raw(expr: ast.expr) -> bool:
        return any(isinstance(part, (ast.Attribute, ast.Call)) and _static_name(part, imports) == "raw" for part in ast.walk(expr))

    hits = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        link_scope = (
            path.name == "web_scrape_pagination.py"
            or (path.name == "web_scrape.py" and function.name in {"process", "_process_url", "_validate_pagination_url"})
            or function.name in {"assess_links", "retain_link", "safe_link_header_for_audit"}
            or any(
                isinstance(part, ast.Name) and part.id in {"LinkHeader", "LinkValue", "UriReference", "LinkAssessment"}
                for part in ast.walk(function)
            )
        )
        for call in ast.walk(function):
            if not isinstance(call, ast.Call):
                continue
            name = _static_name(call.func, imports)
            if name in {"parse_uri_reference", "parse_http_target"} and any(
                reads_raw(arg) for arg in [*call.args, *(kw.value for kw in call.keywords)]
            ):
                hits.append(call.lineno)
                continue
            if name == "urljoin" and not link_scope:
                continue
            if name in {"split", "partition"} and isinstance(call.func, (ast.Attribute, ast.Call)):
                receiver = call.func.value if isinstance(call.func, ast.Attribute) else call.func.args[0]
                if (
                    reads_raw(receiver)
                    or "link" in ast.unparse(receiver).lower()
                    or (link_scope and isinstance(receiver, (ast.Name, ast.Attribute)))
                ):
                    hits.append(call.lineno)
                continue
            if name not in banned and not ast.unparse(call.func).startswith("re."):
                continue
            if link_scope or any("link" in ast.unparse(arg).lower() or "href" in ast.unparse(arg).lower() for arg in call.args):
                hits.append(call.lineno)
    return hits


# These calls handle an OData JSON continuation, a DOM anchor or a CSS
# selector. Keep each visible and require exactly one hit at each site.
_NON_HTTP_LINK_CALLS = {
    _SRC / "elspeth/plugins/infrastructure/clients/dataverse.py": (
        "DataversePageResponse",
        "for_source_read",
        "urllib.parse.urlsplit(self.next_link)",
    ),
    _SRC / "elspeth/plugins/transforms/web_scrape_markdown.py": ("MarkdownConverter", "convert_a", "_ABSOLUTE_LINK.fullmatch(href)"),
    _SRC / "elspeth/plugins/transforms/web_scrape_pagination.py": (
        "PaginationConfig",
        "_validate_mode",
        "soupsieve.compile(self.next_link_selector)",
    ),
}


def _check_link_consumers(path: Path, tree: ast.Module) -> None:
    hits = _link_reparses(path, tree)
    if path not in _NON_HTTP_LINK_CALLS:
        assert not hits, (path, hits)
        return
    owner, method, expression = _NON_HTTP_LINK_CALLS[path]
    reviewed = [
        call.lineno
        for cls in tree.body
        if isinstance(cls, ast.ClassDef) and cls.name == owner
        for function in cls.body
        if isinstance(function, ast.FunctionDef) and function.name == method
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and ast.unparse(call) == expression
    ]
    assert len(reviewed) == 1 and hits == reviewed, (path, hits, reviewed)


def test_link_consumers_use_owned_parse() -> None:
    remaining = set(_NON_HTTP_LINK_CALLS)
    for path in iter_gate_files(_SRC):
        _check_link_consumers(path, ast.parse(path.read_bytes()))
        remaining.discard(path)
    assert not remaining, f"Stale non-HTTP sites: {remaining}"


@pytest.mark.parametrize("path", tuple(_NON_HTTP_LINK_CALLS))
def test_reviewed_link_calls_are_exact_and_unique(path: Path) -> None:
    owner, method, expression = _NON_HTTP_LINK_CALLS[path]
    source = f"class {owner}:\n    def {method}(self):\n        {expression}\n"
    _check_link_consumers(path, ast.parse(source))
    for changed in (
        source.replace(method, "other"),
        source.replace(expression, "pass"),
        source.replace(expression, "re.compile(href)"),
        source + f"        {expression}\n",
        source + "        urlsplit(href)\n",
    ):
        with pytest.raises(AssertionError):
            _check_link_consumers(path, ast.parse(changed))


@pytest.mark.parametrize(
    "expression",
    [
        "urlsplit(value)",
        "urlparse(value)",
        "urllib.parse.urlparse(value)",
        'getattr(urllib.parse, "urljoin")(base, value)',
        "urljoin(base, value)",
        "parse_qsl(value)",
        "re.match('x',value)",
        "pattern.fullmatch(value)",
        'value.split(",")',
        'value.partition(";")',
        'value.target.raw.split("?")',
        'value.raw.partition(",")',
        'getattr(value.target, "raw").split("?")',
        'getattr(value.target.raw, "split")("?")',
        "parse_uri_reference(value.target.raw)",
        "parse_http_target(value.target.raw)",
    ],
)
def test_link_gate_controls(expression: str) -> None:
    path = Path("web_scrape_pagination.py")
    assert _link_reparses(path, ast.parse(f"def read(value): return {expression}")) == [1]
    assert not _link_reparses(path, ast.parse("def read(value): return value.target"))


def test_link_gate_receiver_controls() -> None:
    path = Path("consumer.py")
    for expression in ('value.target.raw.split("?")', 'link.partition(",")', 'headers["Link"].split(",")'):
        assert _link_reparses(path, ast.parse(f"def read(value): return {expression}")) == [1]
    assert not _link_reparses(path, ast.parse('def read(value): return value.partition(";")'))
    assert _link_reparses(path, ast.parse("def read(outcome): return parse_http_target(outcome.target.raw)")) == [1]
    assert not _link_reparses(path, ast.parse("def read(outcome): return parse_http_target(outcome.target)"))
