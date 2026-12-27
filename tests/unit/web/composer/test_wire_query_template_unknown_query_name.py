"""A query file belongs to an existing query, even when its template is absent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.unit.web.composer import test_wire_query_template_pending_term as f2

# The F2 module's session fixture, registered here under the same name.
env = f2.env


@pytest.mark.parametrize(("list_form", "target"), [(False, "third"), (True, "2"), (True, "third")])
def test_wiring_a_file_to_a_query_name_the_node_does_not_have(env: dict[str, Any], tmp_path: Path, list_form: bool, target: str) -> None:
    state = f2._admitted_state(tmp_path, list_form=list_form, term=False)
    before = state.to_dict()

    result = f2._wire(env, state, f"node:{f2._NODE}.options.queries.{target}.template", f2._prompt_file(env))

    assert not result.success
    assert result.updated_state is state and state.to_dict() == before
    [error] = result.validation.errors
    assert error.error_code == "inline_blob_field_path_invalid"
    assert target in error.message and "first" in error.message and "second" in error.message
    if list_form:
        assert "0" in error.message and "1" in error.message
