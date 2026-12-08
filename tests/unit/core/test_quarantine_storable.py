"""Source quarantine descriptions must be storable, deterministic and bounded."""

import json
import os
import subprocess
import sys
from collections import OrderedDict, namedtuple
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType

import numpy as np
import pandas as pd
import pytest

from elspeth.contracts.errors import QuarantineSubstitution
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.quarantine_storable import storable_quarantine_row


class Unprintable:
    def __repr__(self) -> str:
        raise AssertionError("plugin repr invoked")


@pytest.mark.parametrize(
    ("raw", "name", "description"),
    [
        ("\ud800", "builtins.str", r"'\ud800'"),
        (float("nan"), "builtins.float", "nan"),
        (float("inf"), "builtins.float", "inf"),
        (-float("inf"), "builtins.float", "-inf"),
        (2**53, "builtins.int", str(2**53)),
        (1 << 20000, "builtins.int", "<int: 6021 digits>"),
        ({1, "x"}, "builtins.set", "<builtins.set object>"),
        (frozenset({1, "x"}), "builtins.frozenset", "<builtins.frozenset object>"),
        (np.datetime64("2020-01-01"), "numpy.datetime64", "<numpy.datetime64 object>"),
        (pd.NA, type(pd.NA).__module__ + ".NAType", "<pandas._libs.missing.NAType object>"),
        (Unprintable(), __name__ + ".Unprintable", "<" + __name__ + ".Unprintable object>"),
    ],
    ids=[
        "text",
        "nan",
        "inf",
        "negative-inf",
        "integer",
        "huge",
        "set",
        "frozenset",
        "numpy-datetime",
        "checkpoint-only-refusal",
        "plugin",
    ],
)
def test_rejected_leaves(raw, name, description):
    result = storable_quarantine_row({"~/": (raw, date(2026, 1, 1))})
    assert result.value == {"~/": [None, date(2026, 1, 1)]}
    assert result.substitutions == (QuarantineSubstitution("/~0~1/0", name, description),)
    canonical_json(result.value)
    checkpoint_dumps(result.value)
    assert not storable_quarantine_row(result.value).substitutions


class StringKey(str):
    pass


def test_container_subclasses_are_copied_to_plain_containers():
    point = namedtuple("Point", ["x", "y"])
    result = storable_quarantine_row(OrderedDict(position=point(1, 2)))
    assert result.value == {"position": [1, 2]}
    assert type(result.value) is dict
    assert type(result.value["position"]) is list
    assert result.substitutions == ()
    assert storable_quarantine_row(result.value) == result


def test_container_subclass_overrides_are_never_called():
    def unexpected(*args):
        raise AssertionError("container override called")

    class Mapping(dict):
        items = __iter__ = unexpected

    class SequenceList(list):
        __len__ = __getitem__ = __iter__ = unexpected

    class SequenceTuple(tuple):
        __len__ = __getitem__ = __iter__ = unexpected

    result = storable_quarantine_row(Mapping(children=SequenceList([SequenceTuple((1, 2))])))
    assert result.value == {"children": [[1, 2]]}
    assert result.substitutions == ()
    assert storable_quarantine_row(result.value) == result


@pytest.mark.parametrize(
    ("key", "spelling"), [(3, "3"), (None, "None"), (True, "True"), (1.5, "1.5"), (b"key", "b'key'"), ("\ud800", r"'\ud800'")]
)
def test_bad_key_replaces_whole_mapping(key, spelling):
    result = storable_quarantine_row([{"ok": 1, key: "invalid"}])
    assert result.value == [None]
    assert result.substitutions == (QuarantineSubstitution("/0", "builtins.dict", f"invalid keys: #2 {spelling}"),)


def test_bad_keys_are_bounded_in_source_order():
    result = storable_quarantine_row({1: 0, "\ud800": 1, "x" * 200 + "\ud800": 2, 4: 3})
    description = result.substitutions[0].repr
    assert description.startswith(r"invalid keys: #1 1, #2 '\ud800', #3 'xxx")
    assert description.endswith("...', ...")
    assert len(description) <= 200


@pytest.mark.parametrize("key", [StringKey("ordinary"), np.str_("ordinary")])
def test_text_subclass_key_is_stored_as_plain_text(key):
    result = storable_quarantine_row({key: 3})
    assert result.value == {"ordinary": 3}
    assert type(next(iter(result.value))) is str
    assert result.substitutions == ()


def test_encoder_recursion_and_datetime_overflow_are_recorded():
    backing = {}
    proxy = MappingProxyType(backing)
    backing["self"] = proxy
    row = [proxy, datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))]
    result = storable_quarantine_row(row)
    assert result.value == [None, None]
    assert [(r.path, r.type) for r in result.substitutions] == [("/0", "builtins.mappingproxy"), ("/1", "datetime.datetime")]


def test_plugin_integer_conversion_error_propagates():
    class BrokenInteger(int):
        def __int__(self):
            raise RuntimeError("broken conversion")

    with pytest.raises(RuntimeError, match="broken conversion"):
        storable_quarantine_row(row=BrokenInteger(1))


@pytest.mark.parametrize("size", [200, 201])
def test_bounded_description(size):
    raw = "\ud800" + "a" * (size - 8)
    assert len(ascii(raw)) == size
    expected = ascii(raw) if size == 200 else ascii(raw)[:196] + "...'"
    assert storable_quarantine_row(raw).substitutions == (QuarantineSubstitution("", "builtins.str", expected),)


@pytest.mark.parametrize("value", [-(10**199), 10**200, 10**310 + 1], ids=["negative-201", "positive-201", "multi-chunk"])
def test_oversized_integer_description_records_digit_count(value):
    assert storable_quarantine_row(value).substitutions[0].repr == f"<int: {len(str(abs(value)))} digits>"


def test_array():
    result = storable_quarantine_row(np.array([1.0, np.nan]))
    assert result.value == [1.0, None]
    assert result.substitutions == (QuarantineSubstitution("/1", "builtins.float", "nan"),)


def test_cycle_and_alias_are_distinguished():
    branch = []
    branch.append(branch)
    result = storable_quarantine_row([branch, branch])
    assert result.value == [[None], [None]]
    assert [record.path for record in result.substitutions] == ["/0/0", "/1/0"]


def test_type_identity_uses_type_descriptors():
    class Meta(type):
        def __getattribute__(self, name):
            if name in ("__module__", "__qualname__"):
                raise AssertionError("plugin metadata hook invoked")
            return super().__getattribute__(name)

    class Value(metaclass=Meta):
        def __repr__(self):
            raise AssertionError("plugin repr invoked")

    result = storable_quarantine_row(Value())
    assert result.substitutions[0].type == __name__ + ".test_type_identity_uses_type_descriptors.<locals>.Value"


def test_set_description_is_independent_of_hash_seed():
    script = """from elspeth.core.quarantine_storable import storable_quarantine_row
import json
print(json.dumps(storable_quarantine_row({1,'abc','xyz'}).substitutions[0].repr))"""
    for seed in ("2", "31"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        assert json.loads(subprocess.check_output([sys.executable, "-c", script], env=env)) == "<builtins.set object>"


def test_nonfinite_float_subclass_cannot_run_plugin_repr():
    class PluginNumber(float):
        def __repr__(self) -> str:
            raise AssertionError("plugin repr invoked")

    result = storable_quarantine_row(PluginNumber("nan"))
    assert result.value is None
    assert result.substitutions[0].repr == f"<{PluginNumber.__module__}.{PluginNumber.__qualname__} object>"


def test_distinct_keys_with_the_same_plain_text_are_recorded():
    class DistinctText(str):
        __hash__ = object.__hash__
        __eq__ = object.__eq__

    source = {DistinctText("same"): 1, DistinctText("same"): 2}
    assert len(source) == 2
    result = storable_quarantine_row(source)
    assert result.value is None
    assert result.substitutions == (QuarantineSubstitution("", "builtins.dict", "invalid keys: #2 'same' (same text as #1)"),)


def test_key_with_custom_class_property_is_described_by_its_actual_type():
    class ExternalKey:
        @property
        def __class__(self):
            return str

    result = storable_quarantine_row({ExternalKey(): 1})
    assert result.value is None
    assert result.substitutions[0].repr.startswith("invalid keys: #1 <")
