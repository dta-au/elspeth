"""CLI and Web startup require an empty parent before first provisioning."""

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from elspeth.cli import app as cli
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.provisioning import PayloadRootPopulatedError, require_ready_payload_root
from tests.integration.cli.test_cli import _make_jsonl_settings
from tests.unit.core.payload_ledger.provisioning_cases import (
    POPULATED,
    ledger_rows,
    listing,
    plant_canonical,
    plant_empty_dir,
    plant_hidden,
)

from .conftest import _TEST_AUTHED_USER_ID, _build_audit_readiness_app, _lifespan_test_client


@pytest.mark.parametrize("entry", ["cli", "web"])
@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(plant_canonical, id="canonical"),
        pytest.param(plant_hidden, id="hidden"),
        pytest.param(plant_empty_dir, id="empty-child"),
        pytest.param(None, id="empty-root"),
    ],
)
def test_provision_refuses_populated_payload_root(tmp_path: Path, entry: str, plant: Callable[[Path], None] | None) -> None:
    root = tmp_path / "payloads"
    root.mkdir(mode=0o700)
    if plant is not None:
        plant(root)
    original = listing(root)
    assert bool(original) is (plant is not None)

    if entry == "cli":
        database = tmp_path / "landscape.db"
        settings = _make_jsonl_settings(tmp_path)
        result = CliRunner().invoke(cli, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
        if plant is None:
            assert result.exit_code == 0, result.output
            assert (tmp_path / "output.jsonl").is_file()
        else:
            assert result.exit_code == 1, result.output
            assert POPULATED in result.output
            assert not database.exists()
            assert not (tmp_path / "output.jsonl").exists()
    else:
        database = tmp_path / "runs" / "audit.db"
        app = _build_audit_readiness_app(tmp_path, authed_user_id=_TEST_AUTHED_USER_ID)
        assert app.state.settings.get_payload_store_path() == root
        assert app.state.settings.get_landscape_url() == f"sqlite:///{database}"
        if plant is None:
            with _lifespan_test_client(app):
                assert app.state.share_grants.binding.root == root / "shares"
        else:
            with pytest.raises(PayloadRootPopulatedError) as refused, _lifespan_test_client(app):
                pytest.fail("Unexpected startup")
            assert str(refused.value) == POPULATED

    if plant is not None:
        assert listing(root) == original
    if plant is None or database.exists():
        with LandscapeDB.from_url(f"sqlite:///{database}", create_tables=False, read_only=True) as db:
            if plant is None:
                assert require_ready_payload_root(db, root).root == root
            else:
                assert ledger_rows(db) == ([], [])
