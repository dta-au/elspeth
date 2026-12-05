"""Characterize the raw lookup and construction behavior of source restore."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.web.composer.state import CompositionState, SourceSpec


def _source_fields() -> dict[str, object]:
    return {"plugin": "csv", "on_success": "rows", "options": {"schema": {"fields": ["amount"]}}, "on_validation_failure": "discard"}


_REQUIRED_READS = [("read", key) for key in ("plugin", "on_success", "options", "on_validation_failure")]


class _DescriptionLookupFailed(Exception):
    pass


class _OptionsLookupFailed(Exception):
    pass


class _DuckSource:
    def __init__(self, values: dict[str, object], *, description_present: bool | None) -> None:
        self.values = values
        self.description_present = description_present
        self.reads: list[tuple[str, str]] = []

    def __getitem__(self, key: str) -> object:
        self.reads.append(("read", key))
        return self.values[key]

    def __contains__(self, key: str) -> bool:
        self.reads.append(("contains", key))
        if self.description_present is None:
            raise _DescriptionLookupFailed("membership failed")
        return self.description_present


class _BadOptions(dict[str, object]):
    def items(self) -> Any:
        raise _OptionsLookupFailed("freezing options failed")


@pytest.mark.parametrize("description_present", [False, True])
def test_source_restore_obeys_duck_membership_and_lookup_order(description_present: bool) -> None:
    opaque = object()
    duck = _DuckSource({**_source_fields(), "description": opaque, "ignored": "extra"}, description_present=description_present)
    assert not isinstance(duck, Mapping)
    payload: Any = duck  # Exercise an existing untyped call, not a Mapping subclass.

    restored = SourceSpec.from_dict(payload)

    assert type(restored) is SourceSpec
    assert restored.description is (opaque if description_present else None)
    assert duck.reads == [*_REQUIRED_READS, ("contains", "description"), *([("read", "description")] if description_present else [])]
    assert type(restored.options) is MappingProxyType
    assert restored.options["schema"]["fields"] == ("amount",)


@pytest.mark.parametrize("missing", ["plugin", "on_validation_failure", None])
def test_source_restore_failure_order_precedes_description_membership_and_freeze(missing: str | None) -> None:
    values = {**_source_fields(), "options": _BadOptions()}
    if missing is not None:
        del values[missing]
    duck = _DuckSource(values, description_present=None)
    payload: Any = duck

    if missing is None:
        with pytest.raises(_DescriptionLookupFailed, match=r"^membership failed$"):
            SourceSpec.from_dict(payload)
        assert duck.reads == [*_REQUIRED_READS, ("contains", "description")]
    else:
        with pytest.raises(KeyError) as error:
            SourceSpec.from_dict(payload)
        assert error.value.args == (missing,)
        assert duck.reads == _REQUIRED_READS[: _REQUIRED_READS.index(("read", missing)) + 1]

    # Positive control: the same options carrier does fail once all lookups pass.
    with pytest.raises(_OptionsLookupFailed, match=r"^freezing options failed$"):
        SourceSpec.from_dict({**_source_fields(), "options": values["options"]})


def test_source_restore_calls_inherited_constructor_with_five_keywords_then_freezes() -> None:
    calls: list[tuple[str, object]] = []

    class ObservedSource(SourceSpec):
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("construct", tuple(kwargs.items())))
            super().__init__(**kwargs)

        def __post_init__(self) -> None:
            calls.append(("post_init", self.options))
            super().__post_init__()

    payload = _source_fields()
    restored = ObservedSource.from_dict(payload)

    assert type(restored) is ObservedSource
    assert calls == [("construct", (*payload.items(), ("description", None))), ("post_init", payload["options"])]
    assert type(calls[1][1]) is dict
    assert type(restored.options) is MappingProxyType


def test_source_restore_passes_through_opaque_values_and_writer_omits_null_description() -> None:
    opaque = object()
    # An object need not be JSON-compatible to reach the ordinary direct reader.
    source = {"plugin": opaque, "on_success": None, "options": None, "on_validation_failure": False}
    state = CompositionState.from_dict(
        {
            "version": 1,
            "metadata": {"name": "Legacy", "description": ""},
            "sources": {"source": {**source, "description": None, "extra": 17}},
            "nodes": [],
            "edges": [],
            "outputs": [],
        }
    )

    written = state.to_dict()["sources"]["source"]
    assert written == source
    assert tuple(written) == tuple(source)
    assert written["plugin"] is opaque


def test_ordinary_reader_fails_on_winning_source_before_later_sections() -> None:
    payload = {
        "sources": {"primary": {"plugin": None, "options": _BadOptions()}},
        "source": _source_fields(),
        "nodes": None,
    }
    with pytest.raises(KeyError) as error:
        CompositionState.from_dict(payload)
    assert error.value.args == ("on_success",)
