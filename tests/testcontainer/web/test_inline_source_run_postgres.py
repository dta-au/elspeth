"""Exercise the Web source resolution writer against PostgreSQL."""

from pathlib import Path

import pytest
from tests.integration.web.test_inline_source_run import check_inline_source_run
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair
from tests.testcontainer.web.test_run_settlement_postgres import _settings, databases

__all__ = ["databases"]


@pytest.mark.testcontainer
@pytest.mark.asyncio
async def test_inline_source_run_postgres(databases: _DatabasePair, tmp_path: Path) -> None:
    for directory in ("blobs", "outputs", "payloads"):
        (tmp_path / directory).mkdir(mode=0o700)
    settings = _settings(databases.session_runtime_url, databases.landscape_runtime_url, tmp_path)
    await check_inline_source_run(settings, "postgresql")
