"""Exercise original column names through fenced publication and cold recovery."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.errors import PluginContractViolation
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSink
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.json_sink import JSONSink
from tests.fixtures.base_classes import inject_write_failure
from tests.integration.pipeline import quarantine_resume_matrix as matrix
from tests.integration.pipeline.test_builtin_sink_effect_recovery import _begin, _register_sink, _tokens, _write
from tests.unit.plugins.sinks.test_remote_object_sink_effects import _AzureStore, _s3, _S3Store


def _contract(field: str, original: str) -> SchemaContract:
    return SchemaContract("OBSERVED", (FieldContract(field, original, object, False, "inferred"),))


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
    settings_path.write_text(yaml.safe_dump(config, sort_keys=False))
    matrix.crash_run(settings_path, url, matrix.WINDOWS[window], process_death=False, monkeypatch=monkeypatch)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        image = matrix.assert_crash_image(tmp_path, db, matrix.WINDOWS[window])
        matrix.lapse_crashed_leases(db, image.run_id, seat=False)
        if programmatic:
            from elspeth import cli
            from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
            from elspeth.core.payload_store import FilesystemPayloadStore
            from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose

            settings, _ = cli._load_settings_with_secrets(settings_path)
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


def test_sparse_first_batch_keeps_headers_of_admitted_existing_csv(tmp_path: Path) -> None:
    from elspeth.engine.executors.sink import validate_original_header_target
    from tests.fixtures.landscape import leader_coordination_token

    output = tmp_path / "baseline.csv"
    output.write_text("Customer ID,Optional Amount\n1,2\n")
    with LandscapeDB(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        factory, run_id, source = _begin(db)
        node_id = _register_sink(factory, run_id, name="out", plugin_name="csv")
        factory.run_lifecycle.record_source_field_resolution(
            {"Customer ID": "id", "Optional Amount": "opt"}, "test", coordination_token=leader_coordination_token(factory, run_id)
        )
        (token,) = _tokens(factory, run_id=run_id, source_id=source, rows=[{"id": 3}])
        token = replace(token, row_data=PipelineRow({"id": 3}, _contract("id", "Customer ID")))
        sink = inject_write_failure(
            CSVSink(
                {
                    "mode": "append",
                    "headers": "original",
                    "path": str(output),
                    "schema": {"mode": "fixed", "fields": ["id: int", "opt: int?"]},
                }
            )
        )
        sink.node_id = node_id
        assert validate_original_header_target(factory, run_id, node_id, sink).valid
        _write(factory=factory, run_id=run_id, sink=sink, tokens=[token])
        assert output.read_text().splitlines() == ["Customer ID,Optional Amount", "1,2", "3,"]
