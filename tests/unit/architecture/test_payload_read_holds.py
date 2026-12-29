"""Require registration and the expected owner or site before reading payloads."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_files

_ROOT = Path(__file__).parents[3] / "src/elspeth"
_READS = frozenset({"retrieve", "retrieve_bounded", "read_output", "read_registered"})

_HELD = {
    ("core/landscape/data_flow/tokens.py", "RowTokenRepository.read_committed_expansion"): {"require_read_authority_on", "sites_on"},
    ("core/landscape/execution/calls.py", "CallAuditRepository.get_call_request_data"): {"_require_call_role"},
    ("core/landscape/execution/calls.py", "CallAuditRepository.get_call_response_data"): {"_require_call_role"},
    ("core/landscape/query_repository.py", "QueryRepository._retrieve_and_parse_payload"): {"require_direct_on"},
    ("core/landscape/execution/node_states.py", "NodeStateRepository._materialize_routing_reason_before_insert"): {"store"},
    ("core/payload_ledger/grants.py", "ShareGrants.remint"): {"hold"},
    ("core/payload_ledger/plugin_access.py", "PluginPayloadStore._read"): {"_check"},
    ("core/replay_payload_store.py", "_descriptor_refs"): {"require_published_ref"},
    ("core/replay_payload_store.py", "collect_source_payload_refs"): {"source_page", "require_barrier_tokens_on"},
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.retrieve"): {"_require_source_ref"},
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.retrieve_bounded"): {"_require_source_ref"},
    ("engine/executors/sink_disposition_reason.py", "resolve_sink_disposition_reason"): {"hold_routing_reason"},
    ("engine/executors/sink_effects.py", "SinkEffectCoordinator._hydrate_member"): {"hold_sink_member"},
    ("engine/orchestrator/call_mode_session.py", "AuditedCallModeSession._require_source_policy_operation"): {
        "hold_operation_input",
        "require_published_ref",
    },
    ("engine/orchestrator/source_replay.py", "_quarantine_details"): {"require_published_ref"},
    ("engine/orchestrator/source_snapshot.py", "load_committed_source_snapshot"): {"require_direct_on"},
    ("engine/processor.py", "RowProcessor._load_committed_barrier_payload"): {"hold_barrier_output"},
}
_NO_HOLD = {
    ("core/browser/boundary.py", "_read_evidence"): "The caller supplies the evidence reader.",
    ("core/landscape/execution/operation_payloads.py", "_require_non_snapshot"): "The caller checked the operation input site.",
    ("core/landscape/factory.py", "PayloadStoreReadRepository.retrieve"): "An inspection view over a store that needs no hold.",
    ("core/landscape/journal_payloads.py", "prepare_field"): "The filesystem reader is used only without a RUN hold.",
    ("core/landscape/step_verification.py", "_data_hash"): (
        "_resolve checks RUN read authority and both tokens' recorded sites, then holds reading_page across both reads. "
        "Ephemeral stores need no hold."
    ),
    ("core/payload_ledger/inspection.py", "DiagnosticPayloadStore.exists"): "The bounded reader checks run membership.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.restore_output"): "The output reader checks the source allowlist.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.read_output"): "The output reader checks the source allowlist.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.store"): "The output reader checks the source allowlist.",
}


def _name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else None


def _reads(source: str) -> dict[str, set[str]]:
    """Map each function that reads a payload to the calls made before its first read."""
    found: dict[str, set[str]] = {}

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, scope)
                continue
            inner = (*scope, child.name)
            if not isinstance(child, ast.ClassDef):
                calls = [call for call in ast.walk(child) if isinstance(call, ast.Call)]
                reads = [call for call in calls if isinstance(call.func, ast.Attribute) and call.func.attr in _READS]
                if reads:
                    first = min((call.lineno, call.col_offset) for call in reads)
                    found[".".join(inner)] = {name for call in calls if (call.lineno, call.col_offset) < first and (name := _name(call))}
            visit(child, inner)

    visit(ast.parse(source), ())
    return found


def test_every_engine_and_core_payload_read_names_its_hold() -> None:
    found = {
        (path.relative_to(_ROOT).as_posix(), function): before
        for directory in ("core", "engine")
        for path in iter_gate_files(_ROOT / directory)
        for function, before in _reads(path.read_text(encoding="utf-8")).items()
    }
    assert found.keys() == _HELD.keys() | _NO_HOLD.keys()
    assert {key: holds - found[key] for key, holds in _HELD.items() if holds - found[key]} == {}


def test_the_scan_sees_a_read_before_its_hold() -> None:
    source = "class Reader:\n def late(self, ref):\n  body = self.store.retrieve(ref)\n  hold(ref)\n def early(self, ref):\n  hold(ref)\n  return self.store.retrieve_bounded(ref, max_bytes=1)\n"
    assert _reads(source) == {"Reader.late": set(), "Reader.early": {"hold"}}


def test_stale_unknown_and_late_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.payload_identity import PayloadAuthorityError, PayloadBinding
    from elspeth.contracts.payload_policy import ReopenPolicy
    from elspeth.contracts.payload_store import PayloadNotFoundError
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.core.payload_ledger import files
    from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
    from tests.fixtures.landscape import make_factory
    from tests.fixtures.payload_files import X, _file
    from tests.helpers.payload_writes import _leader

    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'read.db'}") as db:
        store, leader = _leader(db, tmp_path)
        key = store.store(b"verified")
        plugin = PluginPayloadStore(store)
        visits = []
        read = files.read

        def observed(
            binding: PayloadBinding, key: str, *, policy: ReopenPolicy, max_bytes: int | None = None, collect: bool = True
        ) -> bytes | None:
            visits.append(key)
            return read(binding, key, policy=policy, max_bytes=max_bytes, collect=collect)

        monkeypatch.setattr(files, "read", observed)
        with pytest.raises(PayloadNotFoundError):
            plugin.retrieve(X)
        assert visits == []
        assert plugin.retrieve(key) == b"verified"
        path = _file(store.binding, key)
        saved = path.rename(tmp_path / "saved")
        with pytest.raises(files.MissingPayloadError):
            plugin.retrieve(key)
        saved.rename(path)
        assert plugin.retrieve(key) == b"verified"
        make_factory(db).run_coordination.release_seat(token=leader)
        with pytest.raises(PayloadAuthorityError):
            plugin.retrieve(key)
        assert visits == [key, key, key]
