from __future__ import annotations

import json
from typing import NotRequired, get_origin, get_type_hints

from rfc8785 import IntegerDomainError

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory, ToolInvocationRecord
from elspeth.web.composer.audit import begin_dispatch_or_arg_error, finish_arg_error
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.tool_error_payloads import argument_refusal_body
from tests.unit.web.composer.tool_dictionary.surfaces import ToolId

_KEYS = (
    "actor",
    "arguments_canonical",
    "arguments_hash",
    "cache_hit",
    "error_category",
    "error_class",
    "error_message",
    "finished_at",
    "latency_ms",
    "result_canonical",
    "result_hash",
    "started_at",
    "status",
    "strict_sent",
    "tool_call_id",
    "tool_name",
    "version_after",
    "version_before",
    "wire_conformant",
)


def test_the_class_of_the_product_has_the_keys_that_are_written_out_here() -> None:
    keys = get_type_hints(ToolInvocationRecord, include_extras=True)
    required = {name for name, hint in keys.items() if get_origin(hint) is not NotRequired}
    assert tuple(sorted(required)) == _KEYS
    assert keys.keys() - required == {"authority_arguments_canonical", "authority_arguments_hash", "staged_proposal_id"}


def test_a_refused_set_pipeline_call_can_have_neither_authority_key() -> None:
    """Both writers can refuse the arguments before they have a canonical form."""
    tool = ToolId("set_pipeline")
    arguments = {"extra": 2**53 + 1}
    for variant, actor in (("web.none", "composer-web:anonymous"), ("planner.none", "planner-user")):
        dispatch, error = begin_dispatch_or_arg_error(
            "call_0",
            tool.value,
            CustodySafeArguments.of_call(tool.value, arguments),
            version_before=1,
            actor=actor,
            wire_conformant=False,
        )
        assert isinstance(error, IntegerDomainError), variant
        code = "argument_canonicalization_failed"
        payload = argument_refusal_body(code=code, error="Tool 'set_pipeline' arguments are not canonical JSON (IntegerDomainError).")
        row = finish_arg_error(
            dispatch,
            error_class=type(error).__name__,
            error_message=type(error).__name__,
            error_category=ToolArgumentErrorCategory.CANONICALIZATION,
            error_payload=payload,
        )
        assert row.result_canonical is not None and row.result_hash is not None
        assert set(row.to_dict()) == set(_KEYS)
        assert row.actor == actor and row.error_category is ToolArgumentErrorCategory.CANONICALIZATION
        assert json.loads(row.result_canonical) == payload
