"""Pin the Click/Typer invocation contract used by ElspethCommand."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

import click
import pytest
import typer
from typer.testing import CliRunner

import elspeth.cli as cli


def test_machine_leaf_owns_stdout_before_dotenv_and_through_worker_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.cli_formatters import create_json_formatters
    from elspeth.cli_output import machine_document
    from elspeth.contracts.events import RunStarted
    from elspeth.core.logging import get_logger
    from elspeth.telemetry.exporters.console import ConsoleExporter

    root = typer.Typer(callback=cli.main)

    def noisy_load(*, env_file: object) -> bool:
        print("dotenv diagnostic")
        return False

    @root.command(cls=cli.ElspethCommand)
    def leaf(json_output: bool = typer.Option(False, "--json")) -> None:
        print("printed diagnostic")
        typer.echo("echoed diagnostic")
        get_logger("machine-test").warning("logged diagnostic")
        event = RunStarted(datetime.now(UTC), "test-run", "hash", "csv")
        exporter = ConsoleExporter()
        exporter.configure({"output": "stdout", "format": "pretty"})
        formatter = create_json_formatters()[RunStarted]
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(exporter.export, event).result()
            worker.submit(formatter, event).result()
        raise typer.Exit(3)

    monkeypatch.setattr(cli, "_load_dotenv", noisy_load)
    monkeypatch.setitem(cli._MACHINE_OUTPUTS, leaf, cli._JSON_FLAG)
    original = sys.stdout
    result = CliRunner().invoke(root, ["leaf", "--json"], catch_exceptions=False)
    assert sys.stdout is original
    assert machine_document().stream is original
    assert result.exit_code == 3
    assert json.loads(result.stdout)["event"] == "run_started"
    for diagnostic in ("dotenv diagnostic", "printed diagnostic", "echoed diagnostic", "logged diagnostic", "RunStarted: test-run"):
        assert diagnostic in result.stderr


def test_nested_command_invokes_with_parsed_leaf_options_and_root_object(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True, slots=True)
    class RootOptions:
        output_format: str

    events: list[str] = []
    stored_options: list[RootOptions] = []
    invocations: list[tuple[dict[str, object], object]] = []

    class RecordingCommand(cli.ElspethCommand):
        def invoke(self, ctx: click.Context) -> object:
            events.append("invoke")
            invocations.append((ctx.params.copy(), ctx.find_root().obj))
            return super().invoke(ctx)

    root = typer.Typer(add_completion=False)
    outer = typer.Typer()
    inner = typer.Typer()
    root.add_typer(outer, name="outer")
    outer.add_typer(inner, name="inner")

    @root.callback()
    def configure_root(ctx: typer.Context, output_format: Annotated[str, typer.Option("--format")]) -> None:
        options = RootOptions(output_format=output_format)
        ctx.obj = options
        stored_options.append(options)
        events.append("root callback")

    @inner.callback()
    def shadow_root_object(ctx: typer.Context) -> None:
        # The leaf inherits this object, so a local lookup cannot pass the identity check.
        ctx.obj = object()

    @inner.command("leaf", cls=RecordingCommand)
    def leaf(output_format: Annotated[str, typer.Option("--format")], count: Annotated[int, typer.Option("--count")]) -> None:
        events.append("leaf callback")

    def record_stderr_routing(*, json_lines: bool) -> None:
        events.append(f"route to stderr, JSON lines {json_lines}")

    monkeypatch.setitem(cli._MACHINE_OUTPUTS, leaf, cli._JSON_FORMAT)
    monkeypatch.setattr(cli, "route_elspeth_logs_to_stderr", record_stderr_routing)

    result = CliRunner().invoke(
        root, ["--format", "text", "outer", "inner", "leaf", "--format", "json", "--count", "7"], catch_exceptions=False
    )

    assert result.exit_code == 0, result.output
    assert len(invocations) == 1
    assert events == ["root callback", "invoke", "route to stderr, JSON lines True", "leaf callback"]
    parsed_params, root_object = invocations[0]
    assert parsed_params == {"output_format": "json", "count": 7}
    assert type(parsed_params["count"]) is int
    assert root_object is stored_options[0]
