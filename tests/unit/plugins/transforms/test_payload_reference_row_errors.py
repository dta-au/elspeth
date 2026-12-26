"""Every step that reads a payload reference fails only the row when the reference is unusable.

The census comes from the live plugin registry. A new step that reads the
payload store must be added to ``_READERS`` with a call that proves its row
error on the port that a live run supplies.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

import pytest

from elspeth.contracts.errors import ROW_SCOPED_PLUGIN_ERRORS
from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.payload_ledger import files, inline
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.rejections import record_refused_references
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.llm.image_inputs import ImageInputConfig, resolve_image_parts
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.helpers.tree_gate import iter_gate_sources
from tests.unit.core.landscape.test_call_payload_publication import _run
from tests.unit.plugins.transforms.aws.test_textract_inline_analysis import FakeInlineClient, _transform_for_client
from tests.unit.plugins.transforms.aws.test_textract_inline_analysis import _row as _textract_row
from tests.unit.plugins.transforms.aws.test_textract_inline_analysis import _run as _run_textract

_CONTENT = b"bytes that no owner has registered"


def _direct(name: str, **options: Any) -> Callable[[PayloadStore, str], TransformResult]:
    def read(store: PayloadStore, reference: str) -> TransformResult:
        plugin = next(cls for cls in get_shared_plugin_manager().get_transforms() if cls.name == name)
        transform: Any = plugin({**plugin.probe_config(), **options})
        transform._payload_store = store
        row = {"blob_ref": reference, "blob_content_type": "application/json"}
        return transform.process(make_pipeline_row(row), make_context())

    return read


def _web_scrape(store: PayloadStore, reference: str) -> TransformResult:
    options = WebScrapeTransform.probe_config()
    del options["url_field"]
    options.update({"url": "https://example.com/upload", "method": "POST", "request_multipart_field": "parts"})
    transform = WebScrapeTransform(options)
    transform._payload_store = store
    part = {"name": "file", "blob_ref": reference, "filename": "data.bin", "content_type": "application/octet-stream"}
    return transform.process(make_pipeline_row({"parts": [part]}), make_context())


def _textract(store: PayloadStore, reference: str) -> TransformResult:
    transform = _transform_for_client(FakeInlineClient(), store=store)
    return _run_textract(transform, _textract_row(blob_ref=reference))


def _llm(store: PayloadStore, reference: str) -> TransformResult:
    result = resolve_image_parts(
        make_pipeline_row({"picture": reference}),
        payload_store=store,
        specs=(ImageInputConfig(field="picture", format="png"),),
        max_images_per_call=1,
        max_image_bytes=1024,
    )
    assert isinstance(result, TransformResult)
    return result


_READERS: dict[str, Callable[[PayloadStore, str], TransformResult]] = {
    "aws_textract_inline_analysis": _textract,
    "blob_csv_expand": _direct("blob_csv_expand"),
    "blob_json_expand": _direct("blob_json_expand"),
    "blob_text_expand": _direct("blob_text_expand"),
    "llm": _llm,
    "pdf_rasterize": _direct("pdf_rasterize"),
    "web_scrape": _web_scrape,
}


def _reading_modules() -> frozenset[Path]:
    """Plugin modules that call a payload read, apart from a plugin's own in-memory probe store."""
    package = importlib.import_module("elspeth.plugins")
    assert package.__file__ is not None
    root = Path(package.__file__).parent
    found = set()
    for parsed in iter_gate_sources(root):
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("retrieve", "retrieve_bounded")
            and ast.unparse(node.func.value) != "self"
            for node in ast.walk(parsed.tree)
        ):
            found.add(parsed.path)
    return frozenset(found)


def test_every_registered_reader_has_a_row_error_proof() -> None:
    by_module = {Path(inspect.getfile(cls)): cls.name for cls in get_shared_plugin_manager().get_transforms()}
    # The llm step resolves its images in a helper module.
    by_module[Path(inspect.getfile(resolve_image_parts))] = "llm"
    assert {by_module[module] for module in _reading_modules()} == _READERS.keys()


@pytest.mark.parametrize("name", sorted(_READERS))
def test_reader_returns_a_row_error_for_an_unusable_reference(name: str, tmp_path: Path) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        port = PluginPayloadStore(run.store)
        digest = sha256(_CONTENT).hexdigest()
        missing = _READERS[name](port, digest)
        assert missing.status == "error" and missing.reason is not None
        assert missing.reason["reason"] == "blob_not_found"
        malformed = _READERS[name](port, "not-a-digest")
        assert malformed.status == "error"

        # A refusal belongs to the row, whatever is registered later.
        record_refused_references(
            run.store._ledger,
            row_id="refused-row",
            unreadable={digest: (DependencyRejection("read", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD),)},
            owner_table="rows",
            owner_key="refused-row",
            envelope_sha256=digest,
        )
        assert run.store.store(_CONTENT) == digest
        with port.reading_rows(("other-row", "refused-row"), node_id="transform"):
            refused = _READERS[name](port, digest)
        assert refused.status == "error" and refused.reason is not None
        assert refused.reason["reason"] == "blob_not_found"
        with port.reading_rows(("other-row",), node_id="transform"):
            assert port.retrieve(digest) == _CONTENT


@pytest.mark.parametrize("name", sorted(_READERS))
def test_reader_stops_only_the_row_when_the_file_is_not_shown_yet(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "sleep", lambda _: None)
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        digest = run.store.store(_CONTENT)
        policy = RunPayloadPolicy.for_storage(shared=True)
        port = PluginPayloadStore(RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token, policy=policy))
        # Another server's file is late only after its claim is committed.
        inline.settle_naming(run.store._ledger, [digest], deadline=monotonic() + 10)
        path = tmp_path / "payloads" / digest[:2] / digest
        path.rename(path.with_name("not-shown-yet"))
        # The engine records this class as the failure of the row and follows on_error.
        with pytest.raises(ROW_SCOPED_PLUGIN_ERRORS, match="has not shown this file yet"):
            _READERS[name](port, digest)
