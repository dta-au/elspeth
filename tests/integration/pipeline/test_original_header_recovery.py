"""Exercise original column names through fenced publication and cold recovery."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import PendingOutcome
from elspeth.contracts.enums import NodeType, RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import PluginContractViolation
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.engine.executors.sink import SinkExecutor
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSink
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.json_sink import JSONSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import leader_coordination_token
from tests.integration.pipeline import quarantine_resume_matrix as matrix
from tests.integration.pipeline.test_builtin_sink_effect_recovery import _begin, _register_sink, _tokens, _write
from tests.unit.plugins.sinks.test_remote_object_sink_effects import _AzureStore, _s3, _S3Store


def _contract(field: str, original: str) -> SchemaContract:
    return SchemaContract("OBSERVED", (FieldContract(field, original, object, False, "inferred"),))


def _direct_sink_graph(source: str, sink: str) -> ExecutionGraph:
    graph = ExecutionGraph()
    graph.add_node(source, node_type=NodeType.SOURCE, plugin_name="source")
    graph.add_node(sink, node_type=NodeType.SINK, plugin_name="output")
    graph.add_edge(source, sink, label="output")
    return graph


def test_two_sources_keep_their_own_quarantine_spelling(tmp_path: Path) -> None:
    import copy

    first = matrix.QuarantineKind(
        "first.jsonl",
        '{"Customer ID":"bad"}\n',
        "json",
        {
            "format": "jsonl",
            "schema": {"mode": "fixed", "fields": ["customer_id: int"]},
        },
    )
    settings = matrix.write_settings(tmp_path, first, f"sqlite:///{tmp_path / 'landscape.db'}")
    config = yaml.safe_load(settings.read_text())
    config["concurrency"] = {"max_workers": 1}
    other = copy.deepcopy(config["sources"]["src"])
    other_path = tmp_path / "other.jsonl"
    other_path.write_text('{"Customer-ID":"bad"}\n')
    other["options"].update(path=str(other_path), on_validation_failure="other_bad")
    config["sources"]["other"] = other
    config["sinks"]["bad"]["options"]["headers"] = "original"
    other_bad = copy.deepcopy(config["sinks"]["bad"])
    other_bad["options"]["path"] = str(tmp_path / "other-bad.jsonl")
    config["sinks"]["other_bad"] = other_bad
    settings.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
    assert result.exit_code == 1, result.output
    assert json.loads((tmp_path / "bad/bad.jsonl").read_text()) == {"Customer ID": "bad"}
    assert json.loads((tmp_path / "other-bad.jsonl").read_text()) == {"Customer-ID": "bad"}
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db:
        config["replay_from"] = matrix.run_id_of(db)
    for run_mode in ("replay", "verify"):
        config["run_mode"] = run_mode
        settings.write_text(yaml.safe_dump(config))
        result = CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute", "--format", "json"])
        assert result.exit_code == 1, result.output
        assert json.loads(result.output.splitlines()[-1])["status"] == "completed_with_failures"


@pytest.mark.parametrize(("window", "programmatic"), [("W1", False), ("W3", False), ("W3", True)])
def test_resumes_mapped_and_source_quarantine_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: str, programmatic: bool
) -> None:
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    kind = matrix.QuarantineKind(
        "input.csv", "Customer ID\n1\nbad\n3\n", "csv", {"schema": {"mode": "fixed", "fields": ["customer_id: int"]}}
    )
    settings_path = matrix.write_settings(tmp_path, kind, url)
    config = yaml.safe_load(settings_path.read_text())
    config["sources"]["src"]["on_success"] = "incoming"
    config["transforms"] = [
        {
            "name": "rename",
            "plugin": "field_mapper",
            "input": "incoming",
            "on_success": "out",
            "on_error": "discard",
            "options": {"mapping": {"customer_id": "acct_id"}, "schema": {"mode": "observed"}},
        }
    ]
    for name, field in (("out", "acct_id"), ("bad", "customer_id")):
        config["sinks"][name]["options"].update(headers="original", schema={"mode": "fixed", "fields": [f"{field}: any"]})
    if programmatic:
        # Only an output that keeps the existing file has its target checked on resume.
        config["sinks"]["out"]["options"].update(mode="append", collision_policy="append_or_create")
    settings_path.write_text(yaml.safe_dump(config, sort_keys=False))
    matrix.crash_run(settings_path, url, matrix.WINDOWS[window], process_death=False, monkeypatch=monkeypatch)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        image = matrix.assert_crash_image(tmp_path, db, matrix.WINDOWS[window])
        matrix.lapse_crashed_leases(db, image.run_id, seat=False)
        if programmatic:
            from elspeth import cli
            from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
            from elspeth.core.payload_store import FilesystemPayloadStore
            from elspeth.core.security.command_accesses import command_accesses
            from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose

            with command_accesses("resume"):
                settings = cli._load_settings_with_secrets(settings_path).settings
            purpose = SinkEffectExecutionPurpose.RESUME
            plugins = cli._instantiate_plugins_for_runtime_preflight(settings, purpose=purpose)
            cli._configure_execution_sinks_for_resume(plugins.sinks)
            _, modes, admission = cli._preflight_execution_sinks(settings, plugins, purpose=purpose)
            graph = cli._build_resume_graph(settings, plugins)
            point = RecoveryManager(db, CheckpointManager(db)).get_resume_point(image.run_id, graph)
            with cli._orchestrator_context(
                settings,
                graph,
                plugins,
                db=db,
                output_format="none",
                checkpoint_always=True,
                sink_effect_modes=modes,
                sink_effect_admission=admission,
            ) as ctx:
                # The mapped output is already complete at W3. Its target must
                # still be checked when the only outstanding handoff is "bad".
                mapped = tmp_path / "out/out.jsonl"
                published = mapped.read_bytes()
                mapped.write_text('{"wrong": 1}\n')
                with pytest.raises(ValueError, match="Cannot resume with sink 'out'"):
                    ctx.orchestrator.resume(
                        point, ctx.pipeline_config, graph, payload_store=FilesystemPayloadStore(tmp_path / "payloads"), settings=settings
                    )
                assert CheckpointManager(db).get_latest_checkpoint(image.run_id).checkpoint_id == point.checkpoint.checkpoint_id
                mapped.write_bytes(published)
                ctx.orchestrator.resume(
                    point, ctx.pipeline_config, graph, payload_store=FilesystemPayloadStore(tmp_path / "payloads"), settings=settings
                )
                assert plugins.sinks["out"].validate_output_target().valid
        else:
            result = matrix.resume(settings_path, image.run_id)
            assert result.exit_code in (0, 1), result.output
        from elspeth.contracts import RunStatus
        from tests.fixtures.landscape import make_factory

        assert make_factory(db).run_lifecycle.get_run(image.run_id).status is RunStatus.COMPLETED_WITH_FAILURES
    assert [json.loads(line) for line in (tmp_path / "bad/bad.jsonl").read_text().splitlines()] == [{"Customer ID": "bad"}]
    assert [json.loads(line) for line in (tmp_path / "out/out.jsonl").read_text().splitlines()] == [{"Customer ID": 1}, {"Customer ID": 3}]


@pytest.mark.parametrize("collision", [False, True])
def test_cold_cumulative_sink_keeps_predecessor_names(tmp_path: Path, collision: bool) -> None:
    output = tmp_path / "rows.json"
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name="json")
        tokens = _tokens(factory, run_id=run_id, source_id=source, rows=[{"a": 1}, {"b": 2}])
        first, second = [
            replace(token, row_data=PipelineRow(token.row_data.to_dict(), _contract(field, original)))
            for token, field, original in zip(
                tokens, ("a", "b"), ("Retail Amount", "Retail Amount" if collision else "Wholesale Amount"), strict=True
            )
        ]

        def sink() -> JSONSink:
            result = inject_write_failure(
                JSONSink({"path": str(output), "format": "json", "headers": "original", "schema": {"mode": "observed"}})
            )
            result.node_id = sink_id
            return result

        _write(factory=factory, run_id=run_id, sink=sink(), tokens=[first])
        assert json.loads(output.read_text()) == [{"Retail Amount": 1}]
        if collision:
            with pytest.raises(PluginContractViolation, match="same original header"):
                _write(factory=factory, run_id=run_id, sink=sink(), tokens=[second])
            assert json.loads(output.read_text()) == [{"Retail Amount": 1}]
            return

        def interrupt(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_RESERVATION:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            _write(factory=factory, run_id=run_id, sink=sink(), tokens=[second], fault_hook=interrupt)
        _write(factory=factory, run_id=run_id, sink=sink(), tokens=[second])
        assert json.loads(output.read_text()) == [{"Retail Amount": 1}, {"Wholesale Amount": 2}]


def test_writes_of_refused_rows_only_leave_the_header_names_to_the_first_written_row(tmp_path: Path) -> None:
    """A write whose rows were all refused records no names. The next process has none to restore, and needs none."""
    taken, refused = tmp_path / "taken.jsonl", tmp_path / "refused.jsonl"
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        output_id = _register_sink(factory, run_id, name="output", plugin_name="json")
        fallback_id = _register_sink(factory, run_id, name="fallback", plugin_name="json")
        edge = factory.data_flow.register_edge(
            output_id, fallback_id, "__failsink__", RoutingMode.DIVERT, coordination_token=leader_coordination_token(factory, run_id)
        )
        tokens = [
            replace(token, row_data=PipelineRow(token.row_data.to_dict(), _contract("id", "Customer ID")))
            for token in _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": "one"}, {"id": "two"}, {"id": 3}])
        ]
        for token in tokens:
            # Every write is made by a new process: new sinks and a new executor.
            sinks = [
                inject_write_failure(JSONSink({"path": str(path), "format": "jsonl", "headers": headers, "schema": schema}), way)
                for path, headers, schema, way in (
                    (taken, "original", {"mode": "flexible", "fields": ["id: int"]}, "fallback"),
                    (refused, "normalized", {"mode": "observed"}, "discard"),
                )
            ]
            sinks[0].node_id, sinks[1].node_id = output_id, fallback_id
            SinkExecutor(
                factory.execution,
                factory.data_flow,
                SpanFactory(),
                run_id,
                factory=factory,
                worker_id="worker-a",
                coordination_token=leader_coordination_token(factory, run_id),
            ).write(
                sinks[0],
                [token],
                PluginContext(run_id=run_id, config={}, landscape=factory.plugin_audit_writer(), node_id=output_id),
                1,
                sink_name="output",
                pending_outcome=PendingOutcome(
                    outcome=TerminalOutcome.FAILURE, path=TerminalPath.QUARANTINED_AT_SOURCE, error_hash="a" * 16
                ),
                effect_mode="write",
                failsink=sinks[1],
                failsink_name="fallback",
                failsink_effect_mode="write",
                failsink_edge_id=edge.edge_id,
                join_group_id_by_token={token.token_id: None},
                error_hash_by_token={token.token_id: "a" * 16},
            )

    assert [json.loads(line)["id"] for line in refused.read_text().splitlines()] == ["one", "two"]
    assert [json.loads(line) for line in taken.read_text().splitlines()] == [{"Customer ID": 3}]


@pytest.mark.parametrize("provider", ["aws_s3", "azure_blob"])
def test_cloud_restage_reads_predecessor_spelling_after_worker_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))
    s3, azure = _S3Store(), _AzureStore()
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node_id = _register_sink(factory, run_id, name="out", plugin_name=provider)
        tokens = _tokens(factory, run_id=run_id, source_id=source, rows=[{"retail": 1}, {"wholesale": 2}])
        retail, wholesale = [
            replace(token, row_data=PipelineRow(token.row_data.to_dict(), _contract(field, original)))
            for token, field, original in zip(tokens, ("retail", "wholesale"), ("Retail Amount", "Wholesale Amount"), strict=True)
        ]

        def sink():
            if provider == "aws_s3":
                plugin = _s3(s3, headers="original")
            else:
                plugin = inject_write_failure(
                    AzureBlobSink(
                        {
                            "use_managed_identity": True,
                            "account_url": "https://test.blob.core.windows.net",
                            "container": "container",
                            "blob_path": "out.json",
                            "format": "json",
                            "overwrite": True,
                            "headers": "original",
                            "schema": {"mode": "observed"},
                        }
                    )
                )
                monkeypatch.setattr(plugin, "_container_client", azure)
            plugin.node_id = node_id
            return plugin

        def lose_spool(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_PLAN_CAS:
                raise SinkEffectInjectedFault(seam)

        _write(factory=factory, run_id=run_id, sink=sink(), tokens=[retail])
        with pytest.raises(SinkEffectInjectedFault):
            _write(factory=factory, run_id=run_id, sink=sink(), tokens=[wholesale], fault_hook=lose_spool)
        successor = next(effect for effect in factory.execution.sink_effects.get_effects_for_run(run_id) if effect.predecessor_effect_id)
        plan = SinkEffectCoordinator._load_plan(successor)
        stage = Path(str(plan.safe_evidence["staging_path"]))
        expected = stage.read_bytes()
        assert json.loads(expected) == [{"Retail Amount": 1}, {"Wholesale Amount": 2}]
        stage.unlink()
        _write(factory=factory, run_id=run_id, sink=sink(), tokens=[wholesale])
        stored = s3.value if provider == "aws_s3" else azure.value
        assert stored is not None
        assert stored.body == expected


def test_worker_observes_predecessor_that_published_between_binding_and_reservation(tmp_path: Path) -> None:
    from tests.fixtures.landscape import make_factory

    output = tmp_path / "interleaved.json"
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="output", plugin_name="json")
        tokens = _tokens(factory, run_id=run_id, source_id=source, rows=[{"a": 1}, {"b": 2}])
        first, second = [
            replace(token, row_data=PipelineRow(token.row_data.to_dict(), _contract(key, key.upper())))
            for token, key in zip(tokens, ("a", "b"), strict=True)
        ]

        def independent_sink() -> JSONSink:
            sink = inject_write_failure(
                JSONSink({"path": str(output), "format": "json", "headers": "original", "schema": {"mode": "observed"}})
            )
            sink.node_id = node
            return sink

        def run_peer(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_RESERVATION:
                _write(
                    factory=make_factory(db, payload_store=factory.payload_store), run_id=run_id, sink=independent_sink(), tokens=[second]
                )
                assert json.loads(output.read_text()) == [{"B": 2}]

        _write(factory=factory, run_id=run_id, sink=independent_sink(), tokens=[first], fault_hook=run_peer)
        assert json.loads(output.read_text()) == [{"B": 2}, {"A": 1}]


@pytest.mark.parametrize("kind", ["csv", "jsonl"])
def test_fixed_layout_remains_valid_with_projected_resume_batch(tmp_path: Path, kind: str) -> None:
    from tests.fixtures.landscape import make_factory

    output = tmp_path / f"out.{kind}"
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="output", plugin_name="csv" if kind == "csv" else "json")
        first, second = _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": 1, "opt": 2}, {"id": 3}])
        id_contract = _contract("id", "Customer ID")
        full = id_contract.merge_for_batch(_contract("opt", "Optional Amount"))
        first = replace(first, row_data=PipelineRow(first.row_data.to_dict(), full))
        second = replace(second, row_data=PipelineRow(second.row_data.to_dict(), id_contract))

        def append_sink():
            config = {
                "path": str(output),
                "headers": "original",
                "schema": {"mode": "fixed", "fields": ["id: int", "opt: int?"]},
                "mode": "append",
            }
            plugin = inject_write_failure(CSVSink(config) if kind == "csv" else JSONSink(dict(config, format="jsonl")))
            plugin.node_id = node
            return plugin

        _write(factory=factory, run_id=run_id, sink=append_sink(), tokens=[first])
        cold = append_sink()
        _write(factory=make_factory(db, payload_store=factory.payload_store), run_id=run_id, sink=cold, tokens=[second])
        assert cold.validate_output_target().valid
        lines = output.read_text().splitlines()
        if kind == "csv":
            assert lines == ["Customer ID,Optional Amount", "1,2", "3,"]
        else:
            assert [json.loads(line) for line in lines] == [{"Customer ID": 1, "Optional Amount": 2}, {"Customer ID": 3}]


@pytest.mark.parametrize("mode", ["fixed", "flexible"])
def test_jsonl_resume_admits_absent_optional_field_only(tmp_path: Path, mode: str) -> None:
    output = tmp_path / "partial.jsonl"
    sink = inject_write_failure(
        JSONSink(
            {"path": str(output), "format": "jsonl", "headers": "original", "schema": {"mode": mode, "fields": ["id: int", "opt: int?"]}}
        )
    )
    sink.bind_original_header_contract(_contract("id", "Customer ID").merge_for_batch(_contract("opt", "Optional Amount")))
    output.write_text('{"Customer ID": 1}\n')
    assert sink.validate_output_target().valid
    output.write_text('{"Optional Amount": 1}\n')
    assert not sink.validate_output_target().valid
    output.write_text('{"Customer ID": 1, "Extra": 2}\n')
    assert sink.validate_output_target().valid == (mode == "flexible")


@pytest.mark.parametrize("order", ["literal_first", "literal_second", "one_batch"])
def test_quarantine_literal_spelling_cannot_borrow_another_producers_name(tmp_path: Path, order: str) -> None:
    from elspeth.engine.tokens import quarantine_pipeline_row

    output = tmp_path / "out.jsonl"
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="output", plugin_name="json")
        literal, normalized = _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": 1}, {"id": 2}])
        literal = replace(literal, row_data=quarantine_pipeline_row({"id": 1}))
        normalized = replace(normalized, row_data=PipelineRow({"id": 2}, _contract("id", "Customer ID")))

        def sink():
            writer = inject_write_failure(
                JSONSink({"format": "jsonl", "path": str(output), "headers": "original", "schema": {"mode": "observed"}})
            )
            writer.node_id = node
            return writer

        tokens = [literal, normalized] if order == "literal_first" else [normalized, literal]
        if order == "one_batch":
            with pytest.raises(PluginContractViolation, match="same normalized field"):
                _write(factory=factory, sink=sink(), run_id=run_id, tokens=tokens)
            assert not output.exists()
        else:
            _write(factory=factory, sink=sink(), run_id=run_id, tokens=tokens[:1])
            published = output.read_bytes()
            with pytest.raises(PluginContractViolation, match="same normalized field"):
                _write(factory=factory, sink=sink(), run_id=run_id, tokens=tokens[1:])
            assert output.read_bytes() == published


@pytest.mark.parametrize("kind", ["csv", "jsonl"])
def test_sparse_first_batch_keeps_headers_of_admitted_existing_file(tmp_path: Path, kind: str) -> None:
    from elspeth.engine.executors.sink import validate_original_header_target
    from tests.fixtures.landscape import leader_coordination_token

    output = tmp_path / f"baseline.{kind}"
    baseline = "Customer ID,Optional Amount\n1,2\n" if kind == "csv" else '{"Customer ID":1,"Optional Amount":2}\n'
    output.write_text(baseline)
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node_id = _register_sink(factory, run_id, name="out", plugin_name="csv")
        factory.run_lifecycle.record_source_field_resolution(
            {"Customer ID": "id", "Optional Amount": "opt"}, "test", coordination_token=leader_coordination_token(factory, run_id)
        )
        (token,) = _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": 3}])
        token = replace(token, row_data=PipelineRow({"id": 3}, _contract("id", "Customer ID")))

        def append_sink():
            config = {
                "mode": "append",
                "headers": "original",
                "path": str(output),
                "schema": {"mode": "fixed", "fields": ["id: int", "opt: int?"]},
            }
            sink = inject_write_failure(CSVSink(config) if kind == "csv" else JSONSink(dict(config, format="jsonl")))
            sink.node_id = node_id
            return sink

        sink = append_sink()
        graph = _direct_sink_graph(source, node_id)
        assert validate_original_header_target(factory, run_id, node_id, sink, graph=graph).valid
        _write(factory=factory, run_id=run_id, sink=sink, tokens=[token])
        assert validate_original_header_target(factory, run_id, node_id, append_sink(), graph=graph).valid
        if kind == "csv":
            assert output.read_text().splitlines() == ["Customer ID,Optional Amount", "1,2", "3,"]
        else:
            assert [json.loads(line) for line in output.read_text().splitlines()] == [
                {"Customer ID": 1, "Optional Amount": 2},
                {"Customer ID": 3},
            ]
        output.write_text(baseline.replace("Optional Amount", "opt"))
        assert not validate_original_header_target(factory, run_id, node_id, append_sink(), graph=graph).valid


@pytest.mark.parametrize("mode", ["write", "append"])
@pytest.mark.parametrize("kind", ["csv", "jsonl"])
def test_resume_binds_recorded_names_and_checks_the_target_of_an_appending_sink_only(tmp_path: Path, kind: str, mode: str) -> None:
    from elspeth.engine.orchestrator.resume import check_original_header_output_for_resume
    from elspeth.plugins.infrastructure.display_headers import get_effective_display_headers
    from tests.fixtures.landscape import leader_coordination_token

    output = tmp_path / f"earlier.{kind}"
    output.write_text("sku\n1\n" if kind == "csv" else '{"sku":1}\n')
    with LandscapeDB.in_memory() as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="out", plugin_name="csv" if kind == "csv" else "json")
        factory.data_flow.update_node_output_contract(
            node, _contract("id", "Customer ID"), member_token=leader_coordination_token(factory, run_id).membership
        )
        config = {"path": str(output), "headers": "original", "mode": mode, "schema": {"mode": "fixed", "fields": ["id: int"]}}
        sink = inject_write_failure(CSVSink(config) if kind == "csv" else JSONSink(dict(config, format="jsonl")))

        checked = check_original_header_output_for_resume(
            factory, run_id, node, sink, effect_mode=mode, graph=_direct_sink_graph(source, node)
        )

        assert checked.valid is (mode == "write")
        assert get_effective_display_headers(sink) == {"id": "Customer ID"}


@pytest.mark.parametrize("cut", ["before_transform", "before_sink"])
@pytest.mark.parametrize("kind", ["jsonl", "csv"])
def test_existing_append_target_resumes_with_mapped_headers_before_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, cut: str
) -> None:
    from sqlalchemy import select

    from elspeth.core.landscape.schema import nodes_table
    from elspeth.engine.executors.sink import SinkExecutor
    from elspeth.engine.executors.transform import TransformExecutor

    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    source = matrix.QuarantineKind("input.csv", "Customer ID\n1\n", "csv", {"schema": {"mode": "fixed", "fields": ["customer_id: int"]}})
    settings = matrix.write_settings(tmp_path, source, url)
    config = yaml.safe_load(settings.read_text())
    config["sources"]["src"]["on_success"] = "incoming"
    config["transforms"] = [
        {
            "name": "rename",
            "plugin": "field_mapper",
            "input": "incoming",
            "on_success": "out",
            "on_error": "discard",
            "options": {"mapping": {"customer_id": "acct_id"}, "schema": {"mode": "observed"}},
        }
    ]
    target = tmp_path / "out" / f"existing.{kind}"
    options = {"mode": "append", "path": str(target), "headers": "original", "schema": {"mode": "fixed", "fields": ["acct_id: int"]}}
    if kind == "jsonl":
        options["format"] = "jsonl"
    config["sinks"]["out"].update(plugin="json" if kind == "jsonl" else "csv", options=options)
    settings.write_text(yaml.safe_dump(config, sort_keys=False))
    original = '{"Customer ID":0}\n' if kind == "jsonl" else "Customer ID\n0\n"
    target.write_text(original)

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted before first sink write")

    with monkeypatch.context() as patcher:
        if cut == "before_transform":
            patcher.setattr(TransformExecutor, "execute_transform", interrupt)
        else:
            patcher.setattr(SinkExecutor, "_check_rows", interrupt)
        result = CliRunner().invoke(app, ["--no-dotenv", "run", "-s", str(settings), "--execute"])
    assert result.exit_code != 0 and "interrupted before first sink write" in result.output, (result.output, result.exception)
    assert target.read_text() == original
    with LandscapeDB.from_url(url, create_tables=False) as db:
        run_id = matrix.run_id_of(db)
        with db.connection() as conn:
            output_contracts = conn.execute(select(nodes_table.c.node_type, nodes_table.c.output_contract_json)).tuples().all()
        assert [contract is not None for node_type, contract in output_contracts if node_type == "transform"] == [cut == "before_sink"]
        assert all(contract is None for node_type, contract in output_contracts if node_type == "sink")
        matrix.lapse_crashed_leases(db, run_id, seat=False)

        if cut == "before_transform":
            from elspeth import cli
            from elspeth.contracts.types import SinkName
            from elspeth.core.landscape.factory import RecorderFactory

            # This cut also leaves the source unsealed, which independently
            # prevents a full resume. Exercise the same target preflight directly.
            from elspeth.core.security.command_accesses import command_accesses
            from elspeth.engine.executors.sink import validate_original_header_target
            from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose

            with command_accesses("resume"):
                cfg = cli._load_settings_with_secrets(settings).settings
            plugins = cli._instantiate_plugins_for_runtime_preflight(cfg, purpose=SinkEffectExecutionPurpose.RESUME)
            graph = cli._build_resume_graph(cfg, plugins)
            sink_id = graph.get_sink_id_map()[SinkName("out")]
            factory = RecorderFactory(db)
            sink = plugins.sinks["out"]
            target.write_text(original.replace("Customer ID", "acct_id"))
            assert not validate_original_header_target(factory, run_id, sink_id, sink, graph=graph).valid
            target.write_text(original)
            assert validate_original_header_target(factory, run_id, sink_id, sink, graph=graph).valid
            return

    wrong = original.replace("Customer ID", "acct_id")
    target.write_text(wrong)
    rejected = matrix.resume(settings, run_id)
    assert "Cannot resume with sink 'out'" in rejected.output, (rejected.output, rejected.exception)
    assert target.read_text() == wrong
    target.write_text(original)
    resumed = matrix.resume(settings, run_id)
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    if kind == "jsonl":
        assert [json.loads(line) for line in target.read_text().splitlines()] == [{"Customer ID": 0}, {"Customer ID": 1}]
    else:
        assert target.read_text().splitlines() == ["Customer ID", "0", "1"]


def test_append_header_resolution_uses_only_evidence_on_the_incoming_routes(tmp_path: Path) -> None:
    from elspeth.engine.executors.sink import validate_original_header_target
    from tests.fixtures.landscape import leader_coordination_token, register_test_node

    target = tmp_path / "out.jsonl"
    with LandscapeDB.in_memory() as db:
        factory, run_id, source = _begin(db)
        other = register_test_node(factory.data_flow, run_id, "other", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = _register_sink(factory, run_id, name="out", plugin_name="json")
        graph = ExecutionGraph()
        graph.add_node(sink_id, node_type=NodeType.SINK, plugin_name="json")
        for node, spelling in ((source, "Customer ID"), (other, "Other ID")):
            graph.add_node(node, node_type=NodeType.SOURCE, plugin_name="source")
            factory.run_lifecycle.record_run_source(
                source_node_id=node,
                source_name=node,
                plugin_name="source",
                config_hash="0" * 64,
                lifecycle_state="loading",
                field_resolution_mapping={spelling: "id"},
                normalization_version="test",
                coordination_token=leader_coordination_token(factory, run_id),
            )

        def validate(header: str, destination: str = sink_id) -> bool:
            target.write_text(json.dumps({header: 1}) + "\n")
            sink = JSONSink(
                {
                    "format": "jsonl",
                    "headers": "original",
                    "mode": "append",
                    "path": str(target),
                    "schema": {"mode": "fixed", "fields": ["id: int"]},
                }
            )
            return validate_original_header_target(factory, run_id, destination, sink, graph=graph).valid

        # The other source is in the run, but only the first source feeds this chain.
        for name in ("drop", "recreate"):
            register_test_node(factory.data_flow, run_id, name, node_type=NodeType.TRANSFORM, plugin_name=name)
            graph.add_node(
                name,
                node_type=NodeType.TRANSFORM,
                plugin_name=name,
                forwards_input_fields=True,
                removed_input_fields=frozenset({"id"}) if name == "drop" else frozenset(),
                declared_output_fields=frozenset({"id"}) if name == "recreate" else frozenset(),
            )
        graph.add_edge(source, "drop", label="next")
        graph.add_edge("drop", "recreate", label="next")
        graph.add_edge("recreate", sink_id, label="next")
        assert validate("id")
        assert not validate("Customer ID")
        assert not validate("Other ID")
        untouched = _register_sink(factory, run_id, name="untouched", plugin_name="json")
        graph.add_node(untouched, node_type=NodeType.SINK, plugin_name="json")
        previous = source
        for name in ("first_passthrough", "second_passthrough"):
            register_test_node(factory.data_flow, run_id, name, node_type=NodeType.TRANSFORM, plugin_name=name)
            graph.add_node(name, node_type=NodeType.TRANSFORM, plugin_name=name, passes_through_input=True)
            graph.add_edge(previous, name, label="next")
            previous = name
        graph.add_edge(previous, untouched, label="next")
        assert validate("Customer ID", untouched)
        assert not validate("id", untouched)
        # Two live producers now disagree about the very same normalized key.
        graph.add_edge(other, sink_id, label="next")
        with pytest.raises(ValueError, match="ambiguous across incoming routes"):
            validate("Other ID")


def test_source_with_literal_fields_can_resume_without_a_resolution_mapping(tmp_path: Path) -> None:
    from elspeth.engine.executors.sink import validate_original_header_target
    from tests.fixtures.landscape import leader_coordination_token

    target = tmp_path / "literal.jsonl"
    target.write_text('{"id":1}\n')
    with LandscapeDB.in_memory() as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="out", plugin_name="json")
        factory.data_flow.update_node_output_contract(
            source, _contract("id", "id"), member_token=leader_coordination_token(factory, run_id).membership
        )
        sink = JSONSink(
            {
                "format": "jsonl",
                "headers": "original",
                "mode": "append",
                "path": str(target),
                "schema": {"mode": "fixed", "fields": ["id: int"]},
            }
        )
        assert factory.run_lifecycle.get_resume_field_resolution(run_id) is None
        assert validate_original_header_target(factory, run_id, node, sink, graph=_direct_sink_graph(source, node)).valid


def test_sparse_sink_contract_owns_its_spelling_after_a_rename(tmp_path: Path) -> None:
    from elspeth.engine.executors.sink import validate_original_header_target
    from tests.fixtures.landscape import leader_coordination_token

    target = tmp_path / "append.jsonl"
    with LandscapeDB.in_memory() as db:
        factory, run_id, source = _begin(db)
        node = _register_sink(factory, run_id, name="out", plugin_name="json")
        authority = leader_coordination_token(factory, run_id)
        graph = _direct_sink_graph(source, node)
        factory.run_lifecycle.record_source_field_resolution({"Customer ID": "old"}, "test", coordination_token=authority)
        factory.data_flow.update_node_output_contract(node, _contract("new", "Customer ID"), member_token=authority.membership)

        def validate(row):
            target.write_text(json.dumps(row) + "\n")
            sink = JSONSink(
                {
                    "format": "jsonl",
                    "headers": "original",
                    "mode": "append",
                    "path": str(target),
                    "schema": {"mode": "fixed", "fields": ["new: int", "old: int?"]},
                }
            )
            return validate_original_header_target(factory, run_id, node, sink, graph=graph).valid

        assert validate({"Customer ID": 1})
        assert not validate({"Customer ID": 1, "old": 2})
