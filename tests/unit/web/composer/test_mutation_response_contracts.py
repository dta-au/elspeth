"""Every registered mutation checks the producer's frozen data before publication."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest

from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
from elspeth.web.composer.tools.binding import BoundToolCall
from elspeth.web.composer.tools.declarations import ToolKind
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool


def test_every_mutation_owns_a_response_contract() -> None:
    mutations = [decl for decl in _REGISTERED_TOOLS if decl.kind in {ToolKind.MUTATION, ToolKind.BLOB_MUTATION, ToolKind.SECRET_MUTATION}]
    assert mutations
    for declaration in mutations:
        assert declaration.response_contract is not None, declaration.name
        with pytest.raises(FrameworkBugError):
            declaration.response_contract.admit(success=True, data={"unknown": True})


@pytest.mark.parametrize("fields", [frozenset({"name"}), ["foreign"], ["name", "name"]])
def test_dispatch_refuses_malformed_producer_output(fields: object) -> None:
    state, catalog = _empty_state(), _mock_catalog()
    arguments = {"patch": {"name": "A new name"}}
    good = execute_tool("set_metadata", arguments, state, catalog)
    assert good.success and good.to_dict()["data"] == {"changed_fields": ["name"]}
    malformed = replace(good, data={"changed_fields": fields})
    with (
        patch.object(BoundToolCall, "run", return_value=malformed) as dispatch,
        pytest.raises(FrameworkBugError, match="Invalid mutation response"),
    ):
        execute_tool("set_metadata", arguments, state, catalog)
    dispatch.assert_called_once()
