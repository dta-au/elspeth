"""The hand-written receipt and curation dispatches cover their owned vocabularies."""

import ast
import inspect

import pytest

from elspeth.contracts.literal_values import literal_values
from elspeth.web.coordination import library_authority
from elspeth.web.sessions import protocol
from elspeth.web.sessions.routes import operation_receipts
from elspeth.web.sessions.routes.workflow import library


def test_safe_receipt_failure_mapping_matches_the_failure_code_owner() -> None:
    # HTTP status and operator wording are assigned here, not by the Literal.
    assert set(operation_receipts._SAFE_FAILURES) == set(literal_values(protocol.OperationReceiptFailureCode))


@pytest.mark.parametrize("mapping", ["writers", "mutations"])
def test_library_curation_mapping_matches_the_event_action_owner(mapping: str) -> None:
    # The maps bind request-scoped methods. Inspect their keys without calling
    # the audit recorder or the mutation authority.
    (curate,) = ast.parse(inspect.getsource(library._curate)).body
    assert isinstance(curate, ast.AsyncFunctionDef)
    matches = [
        statement.value
        for statement in curate.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == mapping
    ]
    assert len(matches) == 1, mapping
    (dispatch,) = matches
    assert isinstance(dispatch, ast.Dict), mapping
    keys: set[str] = set()
    for key in dispatch.keys:
        assert isinstance(key, ast.Constant) and isinstance(key.value, str), mapping
        keys.add(key.value)
    assert set(literal_values(library_authority.LibraryCurationAction)) == keys, mapping
