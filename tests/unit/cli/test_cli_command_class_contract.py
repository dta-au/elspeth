"""Pin the Click/Typer invocation contract used by ElspethCommand."""

from dataclasses import dataclass
from typing import Annotated

import click
import pytest
import typer
from typer.testing import CliRunner

import elspeth.cli as cli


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

    def record_stderr_routing() -> None:
        events.append("route to stderr")

    monkeypatch.setitem(cli._MACHINE_OUTPUTS, leaf, cli._JSON_FORMAT)
    monkeypatch.setattr(cli, "route_elspeth_logs_to_stderr", record_stderr_routing)

    result = CliRunner().invoke(
        root, ["--format", "text", "outer", "inner", "leaf", "--format", "json", "--count", "7"], catch_exceptions=False
    )

    assert result.exit_code == 0, result.output
    assert len(invocations) == 1
    assert events == ["root callback", "invoke", "route to stderr", "leaf callback"]
    parsed_params, root_object = invocations[0]
    assert parsed_params == {"output_format": "json", "count": 7}
    assert type(parsed_params["count"]) is int
    assert root_object is stored_options[0]
