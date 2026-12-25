"""The documented calls of the audit MCP server work as written."""

import re
import subprocess
from pathlib import Path

import pytest

from elspeth.contracts.database_url import database_url_location
from elspeth.core.landscape.database import LandscapeDB
from elspeth.mcp.analyzer import LandscapeAnalyzer

REPO_ROOT = Path(__file__).resolve().parents[3]
KEY_VAULT_README = REPO_ROOT / "examples/azure_keyvault_secrets/README.md"


def test_each_documented_database_argument_is_a_url() -> None:
    documents = subprocess.run(["git", "ls-files", "*.md"], cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout.splitlines()
    arguments = [
        (document, argument)
        for document in documents
        for argument in re.findall(r"elspeth-mcp --database (\S+)", (REPO_ROOT / document).read_text(encoding="utf-8"))
    ]

    assert KEY_VAULT_README.relative_to(REPO_ROOT).as_posix() in {document for document, _ in arguments}
    for document, argument in arguments:
        assert database_url_location(argument.strip("\"'`")), document


def test_key_vault_example_query_runs_on_a_current_store(tmp_path: Path) -> None:
    (query,) = re.findall(r'> query\(sql="([^"]+)"\)', KEY_VAULT_README.read_text(encoding="utf-8"))
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    LandscapeDB(url).close()
    analyzer = LandscapeAnalyzer(url)
    try:
        assert analyzer.query(query) == []
    finally:
        analyzer.close()


def test_a_path_is_not_a_database_url() -> None:
    with pytest.raises(ValueError):
        database_url_location("runs/audit.db")
