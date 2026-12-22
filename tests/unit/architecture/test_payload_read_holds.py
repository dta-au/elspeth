"""Every engine and core payload read names the hold that it relies on.

A RUN payload store refuses a digest for which this worker has no hold. The
in-memory test store has no such rule, so a new read can pass every test that
uses it and then end a real run. Add a new read to ``_HELD`` with the call that
takes the hold in the same function, or to ``_NO_HOLD`` with the reason why it
does not need one. Plugins read through ``PluginPayloadStore``, which acquires
its own hold for any registered digest.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.helpers.tree_gate import iter_gate_files

_ROOT = Path(__file__).parents[3] / "src/elspeth"
_READS = frozenset({"retrieve", "retrieve_bounded", "read_output"})

_HELD = {
    ("core/landscape/data_flow/tokens.py", "RowTokenRepository.read_committed_expansion"): {"hold_published"},
    ("core/landscape/execution/calls.py", "CallAuditRepository.get_call_request_data"): {"_require_call_role"},
    ("core/landscape/execution/calls.py", "CallAuditRepository.get_call_response_data"): {"_require_call_role"},
    ("core/landscape/execution/node_payloads.py", "RoutingPayload.acquire"): {"journal_hold"},
    ("core/landscape/execution/node_states.py", "NodeStateRepository._materialize_routing_reason_before_insert"): {"store"},
    ("core/payload_ledger/grants.py", "ShareGrants.remint"): {"hold"},
    ("core/payload_ledger/plugin_access.py", "PluginPayloadStore.retrieve"): {"_hold"},
    ("core/payload_ledger/plugin_access.py", "PluginPayloadStore.retrieve_bounded"): {"_hold"},
    ("core/replay_payload_store.py", "collect_source_payload_refs"): {"require_published_ref", "_require_declaration"},
    ("engine/executors/sink_disposition_reason.py", "resolve_sink_disposition_reason"): {"hold_routing_reason"},
    ("engine/executors/sink_effects.py", "SinkEffectCoordinator._hydrate_member"): {"hold_sink_member"},
    ("engine/orchestrator/call_mode_session.py", "AuditedCallModeSession._require_source_policy_operation"): {
        "hold_operation_input",
        "require_published_ref",
    },
    ("engine/orchestrator/source_replay.py", "_quarantine_details"): {"require_published_ref"},
    ("engine/orchestrator/source_snapshot.py", "load_committed_source_snapshot"): {"adopt"},
    ("engine/processor.py", "RowProcessor._load_committed_barrier_payload"): {"hold_barrier_output"},
}
_NO_HOLD = {
    ("core/browser/boundary.py", "_read_evidence"): "The caller supplies the evidence reader.",
    ("core/landscape/execution/operation_payloads.py", "_require_non_snapshot"): "The caller prepared a publication that holds the input.",
    ("core/landscape/factory.py", "PayloadStoreReadRepository.retrieve"): "An inspection view over a store that needs no hold.",
    ("core/landscape/journal_payloads.py", "prepare_field"): "The filesystem reader is used only without a RUN hold.",
    ("core/landscape/query_repository.py", "QueryRepository._retrieve_and_parse_payload"): (
        "Inspection, or a replay that checked the source row's publication first."
    ),
    ("core/payload_ledger/inspection.py", "DiagnosticPayloadStore.exists"): "A diagnostic reader claims no hold.",
    ("core/payload_ledger/permit.py", "stage_for_permit"): "Staging reads back the bytes that it has just sealed.",
    ("core/payload_ledger/runtime.py", "RunPayloadStore.store_as"): "The digest is already in this store's receipts.",
    ("core/payload_ledger/runtime.py", "RunPayloadStore.exists"): "The hold is the caller's.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.retrieve"): "Admission held every source reference.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.retrieve_bounded"): "Admission held every source reference.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.restore_output"): "Admission held every source reference.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.read_output"): "Admission held every source reference.",
    ("core/replay_payload_store.py", "SourceBoundPayloadStore.store"): "Admission held every source reference.",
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
