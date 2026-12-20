"""Settings and CLI diagnostics for rejected database URLs."""

import pytest
import typer
from pydantic import ValidationError

from elspeth import cli
from elspeth.core.config import ElspethSettings, LandscapeSettings

_URL = "postgresql://RoleQ7:NeedleQ7@HostQ7:NeedleQ7/StoreQ7"  # secret-scan: allow-this-line


@pytest.mark.parametrize(
    ("model", "data"),
    [(LandscapeSettings, {"url": _URL}), (ElspethSettings, {"landscape": {"url": _URL}})],
)
def test_rejected_landscape_url_rendering(
    model: type[LandscapeSettings] | type[ElspethSettings],
    data: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    assert any(item["loc"] in (("url",), ("landscape", "url")) and item["input"] == _URL for item in caught.value.errors())

    def reject(_path: object) -> None:
        raise caught.value

    monkeypatch.setattr(cli, "_admit_raw_cli_nonlive_run", reject)
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(typer.Exit) as exited:
        cli.validate(settings="settings.yaml")
    assert exited.value.exit_code == 1
    for detail in (str(caught.value), capsys.readouterr().err):
        for fragment in ("postgresql", "RoleQ7", "HostQ7", "NeedleQ7", "StoreQ7"):
            assert fragment not in detail
        assert "bad_port" in detail
