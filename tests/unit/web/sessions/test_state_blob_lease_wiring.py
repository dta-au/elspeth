"""Static authority contracts for state import/export blob reads."""

from __future__ import annotations

import ast
import inspect

from elspeth.web.sessions.routes.composer import state as state_routes

_CANONICAL_LEASE_FINALLIES = {
    ast.dump(ast.parse(source))
    for source in (
        "await lease.close()\n",
        "close_error: BaseExceptionGroup[BaseException] | None = None\n"
        "try:\n"
        "    await lease.close()\n"
        "except BaseExceptionGroup as error:\n"
        "    close_error = error\n"
        "if close_error is not None:\n"
        "    with preserve_http_exception_context(close_error):\n"
        "        raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))\n",
    )
}


def _function(tree: ast.Module, name: str) -> ast.AsyncFunctionDef:
    matches = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name]
    assert len(matches) == 1
    return matches[0]


def _calls(function: ast.AsyncFunctionDef, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name) or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
    ]


def _keyword(call: ast.Call, name: str) -> ast.expr:
    matches = [keyword.value for keyword in call.keywords if keyword.arg == name]
    assert len(matches) == 1
    return matches[0]


def _assert_exact_route_lease(
    function: ast.AsyncFunctionDef,
    *,
    operation_kind: str,
    helper_name: str,
) -> None:
    acquire_calls = _calls(function, "acquire")
    assert len(acquire_calls) == 1
    acquire = acquire_calls[0]
    assert ast.unparse(acquire.func) == "SessionOperationLease.acquire"
    assert len(acquire.args) == 1
    assert ast.unparse(acquire.args[0]) == "service.session_operation_authority"
    assert ast.unparse(_keyword(acquire, "session_id")) == "session.id"
    assert ast.unparse(_keyword(acquire, "operation_kind")) == f"SessionOperationKind.{operation_kind}"
    assert ast.unparse(_keyword(acquire, "owner_instance_id")) == "service.session_operation_owner_instance_id"
    assert ast.unparse(_keyword(acquire, "lease_seconds")) == "service.session_operation_lease_seconds"

    helper_calls = [call for call in _calls(function, helper_name) if ast.unparse(call.func) == helper_name]
    assert len(helper_calls) == 1
    assert ast.unparse(_keyword(helper_calls[0], "session_operation_context")) == "lease.context"

    lease_finallies = [
        try_node.finalbody
        for try_node in ast.walk(function)
        if isinstance(try_node, ast.Try)
        and any(ast.unparse(node) == "await lease.close()" for statement in try_node.finalbody for node in ast.walk(statement))
    ]
    assert len(lease_finallies) == 1
    # The finally is either the bare close or the canonical close that reduces any group it raises.
    assert ast.dump(ast.Module(body=lease_finallies[0], type_ignores=[])) in _CANONICAL_LEASE_FINALLIES


def test_state_import_owns_one_compose_lease_and_threads_its_context() -> None:
    tree = ast.parse(inspect.getsource(state_routes))
    endpoint = _function(tree, "import_state_yaml")
    seed_calls = _calls(endpoint, "seed_state_from_runtime_yaml")
    assert len(seed_calls) == 1
    # Both a pasted import and a library fork enter this one lease owner.
    seed_helper = _function(tree, "seed_state_from_runtime_yaml")
    _assert_exact_route_lease(
        seed_helper,
        operation_kind="COMPOSE",
        helper_name="_state_with_imported_source_blobs",
    )

    # Every import re-bind (source_blob_ids, inline_blob_bindings,
    # source_blob_rows) threads the lease context into the one shared
    # fetch-and-check, which owns the single get_blob call.
    for rebind_helper in (
        "_state_with_imported_source_blobs",
        "_state_with_imported_inline_blobs",
        "_state_with_imported_source_blob_rows",
    ):
        helper = _function(tree, rebind_helper)
        context_arg = helper.args.kwonlyargs[-1]
        assert context_arg.arg == "session_operation_context"
        assert helper.args.kw_defaults[-1] is None
        assert _calls(helper, "get_blob") == []
        fetches = _calls(helper, "_ready_import_blob")
        assert len(fetches) == 1
        assert ast.unparse(_keyword(fetches[0], "session_operation_context")) == "session_operation_context"
    helper = _function(tree, "_ready_import_blob")
    assert helper.args.kwonlyargs[-1].arg == "session_operation_context"
    get_blob_calls = _calls(helper, "get_blob")
    assert len(get_blob_calls) == 1
    assert ast.unparse(_keyword(get_blob_calls[0], "session_operation_context")) == "session_operation_context"
    # The blob layer is HEAD's (open decision 1 on elspeth-4d6c0dd0f5):
    # get_blob takes no session_operation_context; the helper still receives
    # and owns the route's exact context for its session-side writes.


def test_yaml_export_owns_one_blob_read_lease_and_threads_its_context() -> None:
    # The export route records a composer-completion event (record_yaml_export),
    # whose facet requires COMPOSE authority (A-3, elspeth-bf52d495a2): the
    # route takes one exclusive COMPOSE lease and answers 409 while another
    # compose is live. The name is kept: the test still pins that exactly one
    # lease is acquired and threaded, only the kind moved from the shareable
    # read admission to the writer kind.
    tree = ast.parse(inspect.getsource(state_routes))
    endpoint = _function(tree, "get_state_yaml")
    _assert_exact_route_lease(
        endpoint,
        operation_kind="COMPOSE",
        helper_name="_verified_yaml_export_blob_ids",
    )

    helper = _function(tree, "_verified_yaml_export_blob_ids")
    context_arg = helper.args.kwonlyargs[-1]
    assert context_arg.arg == "session_operation_context"
    assert helper.args.kw_defaults[-1] is None
    get_blob_calls = _calls(helper, "get_blob")
    assert len(get_blob_calls) == 1
    # HEAD blob layer (decision 1): no context parameter on get_blob.
