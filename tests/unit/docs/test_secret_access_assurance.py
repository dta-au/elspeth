"""Public assurance readers describe the complete secret-access lifecycle."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _text(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _flat(relative: str) -> str:
    return " ".join(_text(relative).split())


def test_secret_assurance_names_every_recording_outcome_and_scope() -> None:
    secrets = _flat("docs/security-assurance/07-secrets-and-key-management.md")
    logging = _flat("docs/security-assurance/08-logging-audit-and-monitoring.md")

    for document in (secrets, logging):
        assert "`env`, `keyvault` and `user`" in document or "`env`, `keyvault` or `user`" in document
        assert "pending" in document
        assert "structured" in document.lower() and "secret_access" in document
        assert "value length" in document or "its length" in document
    assert "Repeating a prepared Web start retains the first start's rows" in secrets
    assert "each server or worker that resolves the same declaration writes a separate row" in secrets
    assert "requesting principal" in secrets
    assert "provider SDK's default credential chain" in secrets
    assert "A check whether a declared name is available returns metadata and creates no `secret_resolutions` row." in secrets
    assert "A check whether a declared name is available returns metadata and creates no `secret_resolutions` row." in logging


def test_secret_guarantee_keeps_its_promise_and_names_log_only_records() -> None:
    guarantees = _flat("docs/release/guarantees.md")

    assert "**Promise:** Every secret resolution writes a record to the `secret_resolutions` audit table." in guarantees
    assert "**Not yet met in 0.8.22:** A check whether a stored name is available creates no record." in guarantees
    assert "An access without a writable Landscape produces one structured log record" in guarantees
    assert "A pending row has no success or failure meaning" in guarantees
    assert "each server and worker access remains distinct" in guarantees
    assert "provider SDK" in guarantees


def test_key_vault_runbook_queries_begin_outcome_and_all_sources() -> None:
    runbook = _flat("docs/runbooks/configure-keyvault-secrets.md")

    for column in (
        "occurrence_id",
        "occurrence_kind",
        "env_var_name",
        "principal_id",
        "source",
        "outcome",
        "failure_class",
        "settled_at",
    ):
        assert column in runbook
    assert "source `env`" in runbook
    assert "default credential chain" in runbook
    assert "pending has no terminal meaning" in runbook
