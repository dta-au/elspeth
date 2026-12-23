"""Which sinks name the file or object they write, and when two of them name the same one."""

from __future__ import annotations

from typing import Any, cast

import pytest

from elspeth.contracts.sink import SinkWriteTarget
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.config_base import LocalFileSinkConfig
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

_SCHEMA = {"schema": {"mode": "observed"}}
_AZURE = {"container": "reports", "format": "jsonl", **_SCHEMA}
_ACCOUNT = {"account_url": "https://store.blob.core.windows.net", "use_managed_identity": True}
_CONNECTION = (
    "DefaultEndpointsProtocol=https;AccountName=store;AccountKey=a2V5;EndpointSuffix=core.windows.net"  # secret-scan: allow-this-line
)


def _target(plugin: str, **options: Any) -> SinkWriteTarget | None:
    with plugin_preflight_mode(True):
        sink = get_shared_plugin_manager().create_sink(plugin, options)
    try:
        return sink.write_target()
    finally:
        sink.close()


def test_every_registered_sink_is_classified() -> None:
    """A sink that replaces what it finds must say where it writes; the others only add rows."""
    sinks = [cast(type[BaseSink], sink) for sink in get_shared_plugin_manager().get_sinks()]
    local = {sink.name for sink in sinks if sink.config_model is not None and issubclass(sink.config_model, LocalFileSinkConfig)}
    declaring = {sink.name for sink in sinks if sink.write_target is not BaseSink.write_target}
    assert local == {"csv", "document", "json", "text"}
    assert declaring == local | {"aws_s3", "azure_blob"}
    assert {sink.name for sink in sinks} - declaring == {"database", "dataverse", "power_automate"}


def test_s3_targets_match_on_bucket_key_and_endpoint() -> None:
    options = {"bucket": "reports", "key": "runs/{{ run_id }}/rows.jsonl", "format": "jsonl", **_SCHEMA}
    first = _target("aws_s3", **options)
    assert first is not None
    assert first.on_existing == "exclusive"
    assert first.display == "s3://reports/runs/{{ run_id }}/rows.jsonl"
    for overwrite in (True, False):
        same = _target("aws_s3", **{**options, "key": "runs/{{run_id}}/rows.jsonl", "overwrite": overwrite})
        assert same is not None
        assert same.on_existing == "exclusive"
        assert same.location == first.location
    for change in ({"bucket": "other"}, {"key": "runs/{{ timestamp }}/rows.jsonl"}, {"key": "runs/{{ run_id }}/other.jsonl"}):
        other = _target("aws_s3", **{**options, **change})
        assert other is not None
        assert other.location != first.location


@pytest.mark.parametrize("account", [_ACCOUNT, {"connection_string": _CONNECTION}], ids=["url", "connection-string"])
def test_azure_targets_match_on_account_container_and_path(account: dict[str, Any]) -> None:
    first = _target("azure_blob", **_AZURE, **_ACCOUNT, blob_path="{{ run_id }}/rows.jsonl")
    same = _target("azure_blob", **_AZURE, **account, blob_path="{{run_id}}/rows.jsonl")
    other = _target("azure_blob", **{**_AZURE, "container": "other"}, **account, blob_path="{{ run_id }}/rows.jsonl")
    assert first is not None
    assert same is not None
    assert other is not None
    assert first.on_existing == "exclusive"
    assert same.location == first.location != other.location
    assert "a2V5" not in f"{same.location}{same.display}"
