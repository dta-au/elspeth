"""Review new access to persisted node errors and transform verdicts.

The inventory includes SQL projections, transport and exact byte comparisons.
Where text is interpreted we also check the shared reader's import and argument.
Runtime tests own the decoder's grammar, status rules and control flow. This
check covers Python field access and simple aliases, not arbitrary dynamic SQL.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_LANDSCAPE = "elspeth.core.landscape"
_SERIALIZATION = f"{_LANDSCAPE}.data_flow.serialization"
_RECORDED = "elspeth.contracts.recorded_error"
_FIELDS = {"error_json", "error_details_json"}
_READERS = {"read_node_error", "read_transform_verdict", "decode_recorded_json", "restore_recorded_reason"}
_NODE = "node_states_table.c.error_json"
_TRANSFORM = "transform_errors_table.c.error_details_json"
_STATES = "select(node_states_table)"
_ERRORS = "select(transform_errors_table)"
_RESTORE = "core/landscape/scheduler/restore_read_model.py:BarrierRestoreReadModel."
_PENDING_ROUTING = "core/landscape/scheduler/pending_routing.py:"
_PENDING_TRANSFORM = "core/landscape/scheduler/pending_transform.py:"
_STATE_REPO = "core/landscape/execution/node_states.py:NodeStateRepository."
_QUERY = "core/landscape/query_repository.py:QueryRepository."
_EXPORT = "core/landscape/export_read_model.py:ConnectionBoundExportReadModel."
_ERROR_REPO = "core/landscape/data_flow/errors.py:ErrorAuditRepository."

# A second access in a reviewed function needs review too. Keep the multiplicity.
_REVIEWED = {
    # Raw transport into models, SQL projections and write-side readback.
    "core/landscape/execution/calls.py:CallAuditRepository._settle_call": ("outcome.error_json",),
    "core/landscape/execution/calls.py:CallAuditRepository._settle_on": ("call.error_json",),
    _QUERY + "get_node_states_for_token": (_STATES,),
    _QUERY + "get_node_states_for_tokens": (_STATES,),
    _QUERY + "get_all_node_states_for_run": (_STATES,),
    _EXPORT + "get_transform_errors_for_run": (_ERRORS,),
    _EXPORT + "get_node_states_for_tokens": (_STATES,),
    _ERROR_REPO + "get_transform_errors_for_token": (_ERRORS,),
    _ERROR_REPO + "get_transform_errors_for_run": (_ERRORS,),
    "core/landscape/model_loaders.py:NodeStateLoader.load": ("row.error_json", "row.error_json"),
    "core/landscape/model_loaders.py:TransformErrorLoader.load": ("row.error_details_json",),
    "core/landscape/terminal_transform_failures.py:_ranked_errors": ("errors.c.error_details_json",),
    "core/landscape/terminal_transform_failures.py:deciding_transform_errors": ("ranked.c.error_details_json",),
    # Reads its own insert back and compares it with what it wrote.
    _STATE_REPO + "record_failed_source_state_on": (_STATES, "loaded.error_json"),
    _STATE_REPO + "validate_existing_source_completed_node_state_on": (_STATES,),
    # Compares the exact recorded bytes with the work item's own message.
    _STATE_REPO + "validate_existing_source_rejected_node_state_on": (_STATES,),
    _STATE_REPO + "get_node_state": (_STATES,),
    _STATE_REPO + "_completion_readback": (_STATES,),
    _STATE_REPO + "_complete_on": ("completion.error_json",),
    _STATE_REPO + "_complete_node_states_many": (_STATES, "row.error_json"),
    "core/landscape/execution/sink_effect_finalization.py:SinkEffectFinalization._resolve_current_states": (_STATES,),
    # Collector holds compare exact expected bytes. Failure holds use a separate parser.
    "core/landscape/collector_success.py:validate_collector_on": (_STATES, "row.error_json"),
    "core/landscape/scheduler/collector_residual.py:_member_evidence": (_STATES, _STATES, "hold.error_json"),
    "core/landscape/completion_failures.py:_doubtful_reason": ("read_node_error(text)",),
    "core/landscape/terminal_transform_failures.py:deciding_collector_group_failures": (_NODE, "row.error_json"),
    _RESTORE + "get_recorded_collector_group_failures": (_NODE, "row.error_json"),
    "core/landscape/collector_group_failure_holds.py:parse_collector_group_failure_hold": ("read_node_error(error_json)",),
    _RESTORE + "get_recorded_coalesce_failure": ("states.error_json", "row.error_json"),
    "core/landscape/scheduler/restore_read_model.py:_recorded_coalesce_group_verdict": ("decode_recorded_json(error_json)",),
    "core/landscape/run_status_projection.py:AuditRunStatusProjection.count_failed_coalesce_barrier_rows": (
        _NODE,
        "db_row.error_json",
        "db_row.error_json",
        "decode_recorded_json(db_row.error_json)",
    ),
    # Resume compares raw batch copies first. The processor restores the verdict before disposition.
    _RESTORE + "list_recorded_aggregation_failures": (
        _NODE,
        _TRANSFORM,
        "header.error_json",
        "header.error_json",
        "header.error_json",
        "row.error_details_json",
    ),
    "engine/processor.py:RowProcessor._prepare_recorded_aggregation_failure": ("restore_recorded_reason(verdict.reason_json)",),
    # Pending sink claims check the original producer before restoring the parked verdict.
    # Gate and quarantine errors are ExecutionErrors. A refused expansion has no failed state.
    _PENDING_ROUTING + "pending_producer_states": ("s.error_json",),
    _PENDING_ROUTING + "_gate_digest": (f"{_RECORDED}.decode_recorded_json(row.config_json)",),
    _PENDING_ROUTING + "_check_decision": (
        "row.error_json",
        "row.error_json",
        "row.error_json",
        f"{_RECORDED}.read_node_error(row.error_json)",
    ),
    _PENDING_TRANSFORM + "_row_producers": ("errors.error_details_json", "row.error_details_json"),
    _PENDING_TRANSFORM + "_batch_producers": (
        "e.error_details_json",
        "row.error_details_json",
        "row.error_details_json",
        "row.error_details_json",
    ),
    _PENDING_TRANSFORM + "_check_converted_exception": ("read_node_error(text)",),
    _PENDING_TRANSFORM + "validate_pending_transforms": (
        "read_transform_verdict(producer.text)",
        "row.error_json",
        "row.error_json",
        "row.error_json",
    ),
    "engine/scheduler_drain.py:SchedulerDrainCoordinator.row_result_from_pending_sink": (
        "restore_recorded_reason(scheduled.pending_error_message)",
    ),
    # The Landscape facade itself calls the same contract decoder for restored and newly recorded text.
    "core/landscape/data_flow/serialization.py:restore_recorded_reason": (f"{_RECORDED}.read_transform_verdict(text)",),
    "core/landscape/data_flow/serialization.py:recorded_text": (f"{_RECORDED}.read_transform_verdict(text)",),
    "engine/executors/sink.py:SinkExecutor._close_refusing_states": (
        "current.error_json",
        "current.error_json",
        "read_node_error(current.error_json)",
    ),
    "engine/orchestrator/source_replay.py:_require_recorded_refusal": (
        "state.error_json",
        "state.error_json",
        "read_node_error(state.error_json)",
    ),
    "engine/orchestrator/source_replay.py:_quarantine_details": (
        "source_failure.error_json",
        "source_failure.error_json",
        "read_node_error(source_failure.error_json)",
    ),
    "plugins/transforms/aws/textract_document_analysis.py:AWSTextractDocumentAnalysis._source_row": (
        "state.error_json",
        "state.error_json",
        "read_node_error(state.error_json)",
    ),
    "plugins/transforms/web_scrape_errors.py:_recorded_page_time_limit": (
        "state.error_json",
        "state.error_json",
        f"{_RECORDED}.read_node_error(state.error_json)",
    ),
    "plugins/transforms/web_scrape_errors.py:repeat_url_refusal": (
        "state.error_json",
        "state.error_json",
        f"{_RECORDED}.read_node_error(state.error_json)",
    ),
    "plugins/infrastructure/row_time_limit.py:SourceAttempt.confirm": (
        f"{_RECORDED}.read_node_error(record_transform_reason(result.reason).text)",
    ),
    "plugins/infrastructure/row_time_limit.py:SourceAttempt._source_failure": (
        "state.error_json",
        "state.error_json",
        f"{_RECORDED}.read_node_error(state.error_json)",
    ),
    "plugins/infrastructure/clients/retrieval/base.py:RetrievalNotSentError.from_source_row": (
        "state.error_json",
        "state.error_json",
        f"{_RECORDED}.read_node_error(state.error_json)",
    ),
    # Export and lineage validate the stored text without replacing it. CLI and MCP serialize the full dataclass.
    "core/landscape/exporter.py:LandscapeExporter._iter_records": (
        "transform_error.error_details_json",
        "read_transform_verdict(error_details_json)",
    ),
    "core/landscape/export_mappers.py:node_state_to_export_record": ("state.error_json", "read_node_error(error_json)"),
    "core/landscape/lineage.py:explain": (
        "state.error_json",
        "read_node_error(state.error_json)",
        "error.error_details_json",
        "read_transform_verdict(error.error_details_json)",
    ),
    "cli.py:explain": ("serialize lineage",),
    "mcp/analyzers/queries.py:explain_token": ("serialize lineage",),
    "mcp/analyzers/queries.py:get_errors": (_ERRORS, "row.error_details_json", "read_transform_verdict(row.error_details_json)"),
    "mcp/analyzers/queries.py:get_node_states": (
        _NODE,
        "row.error_json",
        "row.error_json",
        "row.error_json",
        "read_node_error(row.error_json)",
    ),
    "mcp/analyzers/diagnostics.py:get_failure_context": (
        _TRANSFORM,
        "e.error_details_json",
        "read_transform_verdict(e.error_details_json)",
    ),
    "mcp/analyzers/reports.py:get_error_analysis": ("deciding.c.error_details_json", "read_transform_verdict(r[0])"),
    "web/execution/failure_samples.py:load_top_failure_categories": (
        "deciding.c.error_details_json",
        "read_transform_verdict(error_details_json)",
    ),
    # The command line and the discard summary report the reason category only.
    "core/landscape/transform_failure_summary.py:read_transform_failures": (
        "record.error_details_json",
        "read_transform_verdict(record.error_details_json)",
    ),
    # CLI completion groups terminal failures by validated transform verdict or closed output refusal kind.
    "core/landscape/completion_failures.py:_transform_reason": ("read_transform_verdict(text)",),
    "core/landscape/completion_failures.py:_failures": ("deciding.c.error_details_json", "states.c.error_json"),
    "web/execution/diagnostics.py:load_run_diagnostics_from_db": (
        _NODE,
        _NODE,
        "row.error_json",
        "row.error_json",
        "failed_state_row.error_json",
        "read_node_error(row.error_json)",
        f"{_RECORDED}.decode_recorded_json(row.success_reason_json, success=True)",
    ),
    "web/execution/diagnostics.py:_node_state_error_correlating_exception": ("read_node_error(error_json)",),
    "tui/screens/explain_screen.py:ExplainScreen._add_execution_state": ("state.error_json", "state.error_json"),
    "tui/widgets/node_detail.py:NodeDetailPanel.render_content": (
        "self._state['error_json']",
        "self._state['error_json']",
        "read_node_error(error_json)",
    ),
}

# calls.error_json has its own contract. Exclude only these particular receivers.
_CALL_ERRORS = {
    "contracts/audit.py:Call.__post_init__": "self.error_json",
    "core/landscape/model_loaders.py:CallLoader.load": "row.error_json",
    "core/landscape/execution/calls.py:CallAuditRepository.record_call": "prepared.error_json",
    "core/landscape/execution/calls.py:CallAuditRepository.record_operation_call": "prepared.error_json",
    "core/landscape/export_mappers.py:call_to_export_record": "call.error_json",
    "engine/orchestrator/call_mode_session.py:_retained_error_evidence": "call.error_json",
    # Compares the whole record with the one constant that the writer of an ended permit wait stores.
    "web/execution/service.py:_run_token_usage_entries": "calls_table.c.error_json",
}


class _Reads(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.scope: list[str] = []
        self.names: dict[str, str] = {}
        self.reads: Counter[tuple[str, str]] = Counter()

    def record(self, form: str) -> None:
        site = f"{self.path}:{'.'.join(self.scope)}"
        if _CALL_ERRORS.get(site) != form:
            self.reads[site, form] += 1

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.names[node.name] = node.name
        outer = self.names.copy()
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()
        self.names = outer

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_arg(self, node: ast.arg) -> None:
        self.names[node.arg] = node.arg
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for name in node.names:
            self.names[name.asname or name.name] = f"{node.module}.{name.name}"

    def visit_Import(self, node: ast.Import) -> None:
        for name in node.names:
            if name.asname:
                self.names[name.asname] = name.name

    def resolve(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.names.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self.resolve(node.value)}.{node.attr}"
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Call) and self.resolve(node.func) in {_LANDSCAPE + ".explain", _LANDSCAPE + ".lineage.explain"}:
            return "lineage result"
        return ""

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.names[target.id] = self.resolve(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if isinstance(node.target, ast.Name) and node.value is not None:
            self.names[node.target.id] = self.resolve(node.value)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _FIELDS and isinstance(node.ctx, ast.Load):
            self.record(ast.unparse(node))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load) and self.resolve(node.slice) in _FIELDS:
            self.record(ast.unparse(node))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = self.resolve(node.func)
        owner, _, method = name.rpartition(".")
        if owner in {_SERIALIZATION, _RECORDED} and method in _READERS:
            # Keep direct contract imports distinguishable from the reviewed Landscape re-exports.
            reader = name if owner == _RECORDED else method
            arguments = ", ".join(ast.unparse(arg) for arg in (*node.args, *node.keywords))
            self.record(f"{reader}({arguments})")
        elif method == "select":
            for arg in node.args:
                table = self.resolve(arg).split(".")[-1]
                if table in {"node_states_table", "transform_errors_table"}:
                    self.record(f"select({table})")
        elif method in {"get", "__getitem__", "getattr", "itemgetter", "attrgetter"} and any(
            self.resolve(arg) in _FIELDS for arg in node.args
        ):
            self.record(ast.unparse(node))
        elif method in {"dataclass_to_dict", "asdict"} and any(self.resolve(arg) == "lineage result" for arg in node.args):
            self.record("serialize lineage")
        self.generic_visit(node)


def _scan(path: str, tree: ast.Module) -> Counter[tuple[str, str]]:
    visitor = _Reads(path)
    visitor.visit(tree)
    return visitor.reads


def test_recorded_error_readers_match_reviewed_sources() -> None:
    actual: Counter[tuple[str, str]] = Counter()
    for source in iter_gate_sources(_ROOT):
        if any(word in source.source for word in (*_FIELDS, "node_states_table", "transform_errors_table", "explain", *_READERS)):
            actual.update(_scan(source.path.relative_to(_ROOT).as_posix(), source.tree))
    expected = Counter((site, form) for site, forms in _REVIEWED.items() for form in forms)
    assert actual == expected, (actual - expected, expected - actual)


@pytest.mark.parametrize(
    "expression",
    ["alias.error_json", "alias['error_details_json']", "alias.get(key)", "alias.c.error_json", "getattr(alias, key)", "select(alias)"],
)
def test_added_error_reader_requires_review(expression: str) -> None:
    tree = ast.parse(f"from models import node_states_table as alias\nkey: str = 'error_json'\ndef added(): return {expression}")
    assert sum(_scan("other.py", tree).values()) == 1


@pytest.mark.parametrize("owner,reader", [(_SERIALIZATION, "read_node_error"), (_RECORDED, f"{_RECORDED}.read_node_error")])
def test_unchanged_projection_cannot_lose_its_decoder(owner: str, reader: str) -> None:
    source = f"from {owner} import read_node_error as decode\ndef read(row): return decode(row.error_json)"
    original = _scan("other.py", ast.parse(source))
    assert original == Counter({("other.py:read", "row.error_json"): 1, ("other.py:read", f"{reader}(row.error_json)"): 1})
    assert _scan("other.py", ast.parse(source.replace("decode(row.error_json)", "row.error_json"))) != original
    assert _scan("other.py", ast.parse(source.replace(owner, "unrelated"))) != original
    other_owner = _SERIALIZATION if owner == _RECORDED else _RECORDED
    assert _scan("other.py", ast.parse(source.replace(owner, other_owner))) != original
    assert _scan("other.py", ast.parse(source.replace("decode(row.error_json)", "decode(row.error_json, extra=True)"))) != original
    assert _scan("other.py", ast.parse(source.replace("read(row)", "read(row, decode)"))) != original
    assert _scan("other.py", ast.parse(source.replace("return decode", "raw = row.error_json; return decode"))) != original


def test_lineage_serialization_and_unrelated_calls_are_distinct() -> None:
    source = f"from {_LANDSCAPE} import explain as lookup\nfrom dataclasses import asdict\ndef show(): return asdict(lookup())"
    assert _scan("other.py", ast.parse(source)) == Counter({("other.py:show", "serialize lineage"): 1})
    call = ast.parse("def call_to_export_record(call): return call.error_json")
    assert not _scan("core/landscape/export_mappers.py", call)
