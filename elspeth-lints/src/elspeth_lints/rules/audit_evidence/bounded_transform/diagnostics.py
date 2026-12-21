"""Closed field and argument contracts of the owned diagnostic builders."""

from __future__ import annotations

import ast

from elspeth_lints.rules.audit_evidence.bounded_transform.bindings import Bindings

_COUNTS = frozenset(
    {
        "count",
        "skipped_count",
        "valid_count",
        "total_count",
        "succeeded_count",
        "row_count",
        "line_count",
        "page_count",
        "batch_size",
        "row_errors_omitted",
        "rows_skipped",
        "collisions_omitted",
        "skipped_non_finite",
        "skipped_non_finite_indices_omitted",
        "attempts",
        "discarded_successful_queries",
        "queries_completed",
        "content_length",
        "field_length",
        "body_size",
        "completion_tokens",
        "prompt_tokens",
        "match_length",
        "malformed_count",
        "guarded_units",
        "total_units",
    }
)
_INDICES = frozenset({"list_index", "lookup_index", "query_index", "failed_query_index", "emitted_index", "match_position"})
_TEXT = frozenset({"error", "message", "body_preview", "raw_response", "content_after_fence_strip", "detail", "match_context", "expected"})
_METADATA_COUNTS = frozenset(
    {"count", "row_count", "skipped_count", "chunk_count", "warning_count", "quarantined_count", "quarantined_omitted"}
)
_TYPE_LABEL_BYTES = 32
_EXPECTED = frozenset({"int", "float", "bool", "str", "list", "dict", "tuple", "bytes"})
_BATCH_CAUSES = frozenset(
    {"missing_label", "missing_value", "non_finite_value", "non_finite_group_key", "non_finite_variant", "duplicate_variant_in_pair"}
)


def row_error_sample(value: ast.expr, bindings: Bindings) -> bool:
    """Only the direct expansion of checked index groups can supply row_errors."""
    return (
        isinstance(value, ast.Call)
        and bindings.helpers.get(value) == "sample_row_errors"
        and not value.keywords
        and bool(value.args)
        and all(
            isinstance(group, ast.Tuple)
            and len(group.elts) == 2
            and isinstance(group.elts[0], ast.Constant)
            and group.elts[0].value in _BATCH_CAUSES
            and isinstance(group.elts[1], (ast.Name, ast.Attribute))
            for group in value.args
        )
    )


def _arguments(call: ast.Call, *names: str) -> dict[str, ast.expr] | None:
    if len(call.args) > len(names) or any(isinstance(v, ast.Starred) for v in call.args):
        return None
    values = dict(zip(names, call.args, strict=False))
    for kw in call.keywords:
        if kw.arg is None or kw.arg not in names or kw.arg in values:
            return None
        values[kw.arg] = kw.value
    if any(name != "row_index" and name not in values for name in names):
        return None
    return values


def _builtin_call(value: ast.expr, name: str, bindings: Bindings) -> bool:
    return (
        isinstance(value, ast.Call)
        and bindings.builtin(value.func, name)
        and len(value.args) == 1
        and not value.keywords
        and not isinstance(value.args[0], ast.Starred)
    )


def _position(value: ast.expr, bindings: Bindings, *, checked_by: str = "evidence_index") -> bool:
    resolved = bindings.resolve(value, checked_by=checked_by)
    return isinstance(resolved, ast.Constant) and type(resolved.value) is int and 0 <= resolved.value < 2**53


def _count_source(value: ast.expr, bindings: Bindings) -> bool:
    # Only actual cardinalities. The helper enforces the range of the final sum.
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        return _builtin_call(value.left, "len", bindings) and _builtin_call(value.right, "len", bindings)
    return _position(value, bindings, checked_by="evidence_count") or _builtin_call(value, "len", bindings)


def _type_label(call: ast.Call, bindings: Bindings) -> bool:
    helper = bindings.helpers.get(call)
    return bool((helper == "evidence_type" and _arguments(call, "value")) or (helper == "evidence_type_name" and _arguments(call, "name")))


def formatted_diagnostic(node: ast.JoinedStr, path: tuple[str | None, ...], bindings: Bindings, limit: int) -> bool:
    """Count only literal text and the default renderings of finite labels and exact ordinals."""
    if path[:-1] != ("error",) or path[-1] not in {"expected", "error", "message"}:
        return False
    for part in node.values:
        if isinstance(part, ast.Constant) and type(part.value) is str:
            try:
                limit -= len(part.value.encode())
            except UnicodeEncodeError:
                return False
        elif isinstance(part, ast.FormattedValue) and part.conversion == -1 and part.format_spec is None:
            value = bindings.resolve(part.value)
            if not isinstance(value, ast.Call):
                return False
            if _type_label(value, bindings):
                limit -= _TYPE_LABEL_BYTES
                continue
            args = _arguments(value, "value")
            helper = bindings.helpers.get(value)
            if not args or not (
                (helper == "evidence_count" and _count_source(args["value"], bindings))
                or (helper == "evidence_index" and _position(args["value"], bindings))
            ):
                return False
            limit -= 16  # 2**53 - 1
        else:
            return False
    return limit >= 0


def diagnostic_shape(call: ast.Call, path: tuple[str | None, ...], bindings: Bindings, width: int) -> tuple[int, int] | None:
    """Return extra nodes and depth beyond this call's node. None means unresolved."""
    helper = bindings.helpers.get(call)
    if helper is None:
        return None
    if helper == "describe_value" and path in {("error", "response"), ("success", "metadata", "value_description")}:
        args = _arguments(call, "field", "expected", "value", "row_index")
        if args is None or not any(bindings.builtin(args["expected"], name) for name in _EXPECTED):
            return None
        index = args.get("row_index")
        if index is None or (isinstance(index, ast.Constant) and index.value is None) or _position(index, bindings):
            return 4, 1
    if helper == "evidence_fields" and path in {("error", "response"), ("success", "metadata", "field_sample")}:
        args = _arguments(call, "fields")
        if args and (isinstance(args["fields"], (ast.List, ast.Tuple)) or _builtin_call(args["fields"], "sorted", bindings)):
            # One list plus both counts and every possible retained label.
            return width + 3, 2
    if helper == "evidence_field" and path in {("error", "field"), ("error", "group_by")} and _arguments(call, "field"):
        return 0, 0
    if path in {("error", "actual_type"), ("error", "expected")} and _type_label(call, bindings):
        return 0, 0
    args = _arguments(call, "value")
    if args is None:
        return None
    value = args["value"]
    if (
        helper == "evidence_count"
        and (
            (path[:-1] == ("error",) and path[-1] in _COUNTS)
            or path == ("success", "queries_completed")
            or (path[:-1] == ("success", "metadata") and path[-1] in _METADATA_COUNTS)
        )
        and _count_source(value, bindings)
    ):
        return 0, 0
    if (
        helper == "evidence_index"
        and (
            (path[:-1] == ("error",) and path[-1] in _INDICES)
            or path
            in {
                ("error", "row_errors", None, "row_index"),
                ("error", "skipped_non_finite_indices", None),
                ("success", "metadata", "quarantined", None, "row_index"),
            }
        )
        and _position(value, bindings)
    ):
        return 0, 0
    if path[:-1] == ("error",) and helper == "excerpt_text" and path[-1] in _TEXT and bindings.checked_text(value):
        return 0, 0
    return None
