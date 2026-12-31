"""Keep every chat message insert inside one of the reviewed writers."""

from collections import Counter
from pathlib import Path

from tests.unit.web.sessions.test_static_direct_writers import scan_writers

_ROOT = Path(__file__).resolve().parents[3]
_REVIEWED_INSERTS = Counter(
    {
        ("src/elspeth/web/sessions/service.py", "SessionServiceImpl._insert_chat_message"): 1,
        ("src/elspeth/web/coordination/repository.py", "_ForkChildSessionMutations.append_child_messages"): 1,
        ("src/elspeth/web/coordination/run_diagnostics_authority.py", "RepositoryRunDiagnosticsAuditAuthority.append_audit_messages"): 1,
    }
)


def test_chat_message_insert_sites_are_exactly_the_three_reviewed_writers() -> None:
    live = Counter(
        (site.path, site.enclosing_symbol)
        for site in scan_writers([_ROOT / "src"], path_anchor=_ROOT)
        if site.table == "chat_messages" and site.operation in {"sqlalchemy_insert_call", "sqlalchemy_table_insert"}
    )
    assert live == _REVIEWED_INSERTS
