# tests/core/test_canonical.py
"""Tests for canonical JSON serialization and hashing."""

import base64
import hashlib
from datetime import UTC, date, datetime, time
from decimal import Decimal
from uuid import UUID

import numpy as np
import pandas as pd
import pytest


@pytest.mark.parametrize(
    ("value", "expected_hash"),
    [
        (None, "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b"),
        (True, "b5bea41b6c623f7c09f1bf24dcae58ebab3c0cdd90ad966bc43a45b44867e12b"),
        ("café 雪", "1587a1b7b8713c8642c0cdc2fb2178e1096e4c14e0737b473209eb8489e10dde"),
        (2**53 - 1, "f40b423c2dd95ff2b2f027e22208f438cf7242862e5e746860e697308c9add26"),
        (-(2**53 - 1), "4c933a456bb8f2e9894b2d0b26480439cd72d52fb8a27cbf8fd7f323f22c7815"),
        (0.125, "52c003e77e74cbacd60930b997433027175ca60b20b7fbb4ec6073b2c4932bb9"),
        ({"z": [1, None, False], "a": {"deep": "value"}}, "d300d2a8068d712c258e6b95656f003c3bbdf04f7ee210c6600b7a3b364f71d6"),
        (("first", 2, {"third": True}), "5d0c829369b4caa892db2d524c9524d6c84a513a023bb3b4b587bd49c3376f8e"),
        (np.int64(42), "73475cb40a568e8da8a045ced110137e159f890ac4da883b6b17dc651b3a8049"),
        (np.float64(1.25), "004a9e0878ff83e6b91f50d50dad439d2065c6cbb0d20f1f328b2fd75e085d6a"),
        (pd.Timestamp("2026-01-02T03:04:05Z"), "79e0efd148417f4f2095bd06dec6863187689d3a98129063a152017845738199"),
        (datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), "79e0efd148417f4f2095bd06dec6863187689d3a98129063a152017845738199"),
        (date(2026, 1, 2), "5dfe28dc540201810deee4b2457f71fcdc1c15dc9c9b5542824f16c675e203ba"),
        (time(3, 4, 5), "1af6896174d385a417ed67d438cca361f8670c2e1724e486bd1bf76a512b5b8b"),
        (Decimal("123.4500"), "42fdbdb048d0f6e0b6a193aa25515b0996a2d2cd89f4a7fc31cb3b7793f3e37b"),
        (UUID("12345678-1234-5678-1234-567812345678"), "be6bf1ea57078ff17fa690d9c62d24fb803c8aac2368bb9088431187034a2cfe"),
        ([{"stamp": date(2026, 1, 2)}, (Decimal("1.25"), "λ")], "24b218ece7daa37c9ac189abf90595ab2bafb718dba3d893ffe95d4c28faf102"),
        (b"\x00\xffabc", "9424da9fc7fd67382c0e13a5bf61776f98afad62abf067b8c45647a4710c2976"),
        ({"__elspeth_canonical_type__": {"literal": True}}, "5530f965a45087df67e62bf18589bca5b4fd045e219e534dc4db0d27b4eec4b4"),
    ],
)
def test_canonical_hash_corpus_golden(value: object, expected_hash: str) -> None:
    from elspeth.core.canonical import stable_hash

    assert stable_hash(value) == expected_hash


class TestNanInfinityRejection:
    """NaN and Infinity must be rejected, not silently converted.

    NOTE: Basic float NaN/Infinity rejection tests are in test_canonical_mutation_gaps.py
    (TestNanInfinityOrLogic, TestTypeCheckCoversBothFloatTypes, TestNormalFloatsPassThrough)
    which have better documentation of mutation testing targets.

    This class focuses on numpy ARRAY handling which is not covered there.
    """

    def test_numpy_array_with_nan_rejected(self) -> None:
        """BUG-CANON-01: Multi-dimensional arrays with NaN must be rejected."""
        from elspeth.core.canonical import _normalize_value

        # 2D array with NaN
        array_with_nan = np.array([[1.0, float("nan")], [2.0, 3.0]])
        with pytest.raises(ValueError, match="NaN/Infinity found in NumPy array"):
            _normalize_value(array_with_nan)

    def test_numpy_array_with_inf_rejected(self) -> None:
        """BUG-CANON-01: Multi-dimensional arrays with Infinity must be rejected."""
        from elspeth.core.canonical import _normalize_value

        # 3D array with Inf
        array_with_inf = np.array([[[1.0, 2.0], [3.0, float("inf")]], [[5.0, 6.0], [7.0, 8.0]]])
        with pytest.raises(ValueError, match="NaN/Infinity found in NumPy array"):
            _normalize_value(array_with_inf)

    def test_numpy_array_all_finite_accepted(self) -> None:
        """BUG-CANON-01: Arrays with all finite values should pass validation."""
        from elspeth.core.canonical import _normalize_value

        # Valid 2D array
        valid_array = np.array([[1.0, 2.0], [3.0, 4.0]])
        result = _normalize_value(valid_array)
        assert result == [[1.0, 2.0], [3.0, 4.0]]

        # Valid 1D array
        valid_1d = np.array([1.0, 2.0, 3.0])
        result_1d = _normalize_value(valid_1d)
        assert result_1d == [1.0, 2.0, 3.0]

        # Empty array (edge case)
        empty_array = np.array([])
        result_empty = _normalize_value(empty_array)
        assert result_empty == []

    def test_numpy_string_array_passes(self) -> None:
        """BUG-CANON-01: Non-numeric arrays should not raise TypeError."""
        from elspeth.core.canonical import _normalize_value

        # String arrays don't have NaN/Inf, should pass
        string_array = np.array(["hello", "world"])
        result = _normalize_value(string_array)
        assert result == ["hello", "world"]


class TestDecimalNonFiniteRejection:
    """Decimal NaN and Infinity must be rejected like float NaN/Infinity.

    Per the ``engine-patterns-reference`` skill §Canonical JSON: "NaN and
    Infinity are strictly rejected, not silently converted."
    This applies to Decimal as well as float - both are numeric types that can
    represent non-finite values which would corrupt audit hash integrity.
    """

    @pytest.mark.parametrize(
        "value",
        [
            Decimal("NaN"),
            Decimal("sNaN"),  # Signaling NaN - also non-finite
            Decimal("Infinity"),
            Decimal("-Infinity"),
        ],
    )
    def test_decimal_non_finite_raises_value_error(self, value: Decimal) -> None:
        from elspeth.core.canonical import _normalize_value

        with pytest.raises(ValueError, match="non-finite"):
            _normalize_value(value)

    def test_decimal_normal_values_allowed(self) -> None:
        from elspeth.core.canonical import _normalize_value

        # These should NOT raise - all are finite Decimal values
        assert _normalize_value(Decimal("0")) == "0"
        assert _normalize_value(Decimal("-0")) == "-0"  # Decimal preserves signed zero
        assert _normalize_value(Decimal("-123.456")) == "-123.456"
        assert _normalize_value(Decimal("1E+100")) == "1E+100"
        assert _normalize_value(Decimal("1E-100")) == "1E-100"
        assert _normalize_value(Decimal("123.456789012345678901234567890")) == "123.456789012345678901234567890"


class TestNumpyTypeConversion:
    """NumPy types must be converted to Python primitives."""

    def test_numpy_int64_converts_to_int(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.int64(42))
        assert result == 42
        assert type(result) is int

    def test_numpy_float64_converts_to_float(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.float64(3.14))
        assert result == 3.14
        assert type(result) is float

    # NOTE: numpy float64 NaN/Infinity rejection tests are in test_canonical_mutation_gaps.py
    # (TestTypeCheckCoversBothFloatTypes) which tests float32, float64, and Python floats

    def test_numpy_bool_converts_to_bool(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.bool_(True))
        assert result is True
        assert type(result) is bool

    def test_numpy_array_converts_to_list(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.array([1, 2, 3]))
        assert result == [1, 2, 3]
        assert type(result) is list
        assert all(type(x) is int for x in result)

    def test_numpy_zero_dim_array_converts_to_primitive(self) -> None:
        """BUG-CANON-02: Scalar arrays should normalize as scalar primitives."""
        from elspeth.core.canonical import _normalize_value

        int_result = _normalize_value(np.array(5))
        assert int_result == 5
        assert type(int_result) is int

        float_result = _normalize_value(np.array(3.5))
        assert float_result == 3.5
        assert type(float_result) is float


class TestPandasTypeConversion:
    """Pandas types must be converted to JSON-safe primitives."""

    def test_pandas_timestamp_naive_to_utc_iso(self) -> None:
        from elspeth.core.canonical import _normalize_value

        ts = pd.Timestamp("2026-01-12 10:30:00")
        result = _normalize_value(ts)
        assert result == "2026-01-12T10:30:00+00:00"
        assert type(result) is str

    def test_pandas_timestamp_aware_to_utc_iso(self) -> None:
        from elspeth.core.canonical import _normalize_value

        ts = pd.Timestamp("2026-01-12 10:30:00", tz="US/Eastern")
        result = _normalize_value(ts)
        # Should be converted to UTC
        assert "+00:00" in result or "Z" in result
        assert type(result) is str

    def test_pandas_nat_to_none(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(pd.NaT)
        assert result is None

    def test_pandas_na_to_none(self) -> None:
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(pd.NA)
        assert result is None


class TestSpecialTypeConversion:
    """Special Python types must be converted consistently."""

    def test_datetime_naive_to_utc_iso(self) -> None:
        from elspeth.core.canonical import _normalize_value

        # Naive datetime (no tzinfo) - test that _normalize_value treats it as UTC
        dt = datetime(2026, 1, 12, 10, 30, 0, tzinfo=None)  # noqa: DTZ001
        result = _normalize_value(dt)
        assert result == "2026-01-12T10:30:00+00:00"

    def test_datetime_aware_to_utc_iso(self) -> None:
        from elspeth.core.canonical import _normalize_value

        dt = datetime(2026, 1, 12, 10, 30, 0, tzinfo=UTC)
        result = _normalize_value(dt)
        assert result == "2026-01-12T10:30:00+00:00"

    def test_bytes_to_base64_text(self) -> None:
        from elspeth.core.canonical import _normalize_value

        data = b"hello world"
        result = _normalize_value(data)
        assert result == base64.b64encode(data).decode("ascii")

    def test_bytes_text_and_caller_mapping_have_distinct_hashes(self) -> None:
        from elspeth.core.canonical import canonical_json, stable_hash

        data = b"hello world"
        user_mapping = {"__bytes__": base64.b64encode(data).decode("ascii")}

        assert canonical_json(data) != canonical_json(user_mapping)
        assert stable_hash(data) != stable_hash(user_mapping)

    def test_reserved_key_mapping_is_canonicalized_verbatim(self) -> None:
        from elspeth.core.canonical import canonical_json, stable_hash

        data = b"hello world"
        encoded = base64.b64encode(data).decode("ascii")
        user_mapping = {
            "__elspeth_canonical_type__": "bytes",
            "base64": encoded,
        }

        assert canonical_json(data) != canonical_json(user_mapping)
        assert stable_hash(data) != stable_hash(user_mapping)
        assert canonical_json(user_mapping) == f'{{"__elspeth_canonical_type__":"bytes","base64":"{encoded}"}}'

    def test_decimal_to_string(self) -> None:
        from elspeth.core.canonical import _normalize_value

        # Decimal preserves precision as string
        result = _normalize_value(Decimal("123.456789012345"))
        assert result == "123.456789012345"
        assert type(result) is str

    def test_date_to_iso_string(self) -> None:
        """date objects convert to ISO 8601 date strings."""
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(date(2024, 1, 15))
        assert result == "2024-01-15"
        assert type(result) is str

    def test_time_to_iso_string(self) -> None:
        """time objects convert to ISO 8601 time strings."""
        from elspeth.core.canonical import _normalize_value

        # Without microseconds
        result = _normalize_value(time(14, 30, 0))
        assert result == "14:30:00"
        assert type(result) is str

        # With microseconds
        result_micro = _normalize_value(time(14, 30, 0, 123456))
        assert result_micro == "14:30:00.123456"

    def test_uuid_to_string(self) -> None:
        """UUID objects convert to their string representation."""
        from elspeth.core.canonical import _normalize_value

        u = UUID("12345678-1234-5678-1234-567812345678")
        result = _normalize_value(u)
        assert result == "12345678-1234-5678-1234-567812345678"
        assert type(result) is str


class TestDateTimeUuidCanonicalJson:
    """Regression tests for date, time, and UUID canonical JSON serialization.

    Bug fix: These types were not handled by _normalize_value, causing
    CanonicalizationError when they appeared in coalesce collision values.
    """

    def test_canonical_json_handles_date(self) -> None:
        """date objects serialize correctly in canonical JSON."""
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"d": date(2024, 1, 15)})
        assert result == '{"d":"2024-01-15"}'

    def test_canonical_json_handles_time(self) -> None:
        """time objects serialize correctly in canonical JSON."""
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"t": time(14, 30, 0)})
        assert '"t":"14:30:00"' in result

    def test_canonical_json_handles_time_with_microseconds(self) -> None:
        """time objects with microseconds serialize correctly."""
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"t": time(14, 30, 0, 123456)})
        assert '"t":"14:30:00.123456"' in result

    def test_canonical_json_handles_uuid(self) -> None:
        """UUID objects serialize correctly in canonical JSON."""
        from elspeth.core.canonical import canonical_json

        u = UUID("12345678-1234-5678-1234-567812345678")
        result = canonical_json({"id": u})
        assert result == '{"id":"12345678-1234-5678-1234-567812345678"}'

    def test_stable_hash_date_deterministic(self) -> None:
        """date values produce deterministic hashes."""
        from elspeth.core.canonical import stable_hash

        hash1 = stable_hash({"d": date(2024, 1, 15)})
        hash2 = stable_hash({"d": date(2024, 1, 15)})
        assert hash1 == hash2

    def test_stable_hash_time_deterministic(self) -> None:
        """time values produce deterministic hashes."""
        from elspeth.core.canonical import stable_hash

        hash1 = stable_hash({"t": time(14, 30, 0)})
        hash2 = stable_hash({"t": time(14, 30, 0)})
        assert hash1 == hash2

    def test_stable_hash_uuid_deterministic(self) -> None:
        """UUID values produce deterministic hashes."""
        from elspeth.core.canonical import stable_hash

        u = UUID("12345678-1234-5678-1234-567812345678")
        hash1 = stable_hash({"id": u})
        hash2 = stable_hash({"id": u})
        assert hash1 == hash2


class TestUnsupportedTypeRejection:
    """Unsupported types must be rejected during canonical serialization.

    Edge case: Types not explicitly handled by _normalize_value() pass through
    normalization unchanged and fail at RFC 8785 serialization boundary with TypeError.
    This is defense-in-depth - external system data must be validated at ingress.
    """

    def test_uuid_now_serializable(self) -> None:
        """UUID objects are now normalized to strings and serialize correctly.

        NOTE: This test was updated when UUID support was added. Previously,
        UUIDs would pass through _normalize_value unchanged and fail at
        rfc8785.dumps(). Now they are converted to strings during normalization.
        """
        from elspeth.core.canonical import canonical_json

        obj = {"id": UUID("550e8400-e29b-41d4-a716-446655440000")}
        result = canonical_json(obj)
        assert result == '{"id":"550e8400-e29b-41d4-a716-446655440000"}'

    def test_custom_class_instance_rejected(self) -> None:
        """Custom class instances must fail canonical serialization.

        Documents that application-specific types must be converted to primitives
        (str, int, dict, etc.) before reaching canonical_json().
        """
        import rfc8785

        from elspeth.core.canonical import canonical_json

        class CustomData:
            def __init__(self, value: int) -> None:
                self.value = value

        obj = {"data": CustomData(42)}

        # Custom class passes through _normalize_value but fails at rfc8785.dumps()
        with pytest.raises(rfc8785.CanonicalizationError, match="unsupported type"):
            canonical_json(obj)

    def test_set_rejected_during_serialization(self) -> None:
        """Set objects are not JSON-serializable (order non-deterministic).

        Documents that collections must be converted to lists before canonicalization.
        """
        import rfc8785

        from elspeth.core.canonical import canonical_json

        obj = {"tags": {"red", "green", "blue"}}

        # set passes through _normalize_value but fails at rfc8785.dumps()
        with pytest.raises(rfc8785.CanonicalizationError, match="unsupported type"):
            canonical_json(obj)


class TestRecursiveNormalization:
    """Nested structures must be normalized recursively."""

    def test_dict_with_numpy_values(self) -> None:
        from elspeth.core.canonical import normalize_for_canonical

        data = {"count": np.int64(42), "rate": np.float64(3.14)}
        result = normalize_for_canonical(data)
        assert result == {"count": 42, "rate": 3.14}
        assert type(result["count"]) is int
        assert type(result["rate"]) is float

    def test_list_with_mixed_types(self) -> None:
        from elspeth.core.canonical import normalize_for_canonical

        data = [np.int64(1), pd.Timestamp("2026-01-12"), None]
        result = normalize_for_canonical(data)
        assert result[0] == 1
        assert "2026-01-12" in result[1]
        assert result[2] is None

    def test_nested_dict(self) -> None:
        from elspeth.core.canonical import normalize_for_canonical

        data = {
            "outer": {
                "inner": np.int64(42),
                "list": [np.float64(1.0), np.float64(2.0)],
            }
        }
        result = normalize_for_canonical(data)
        assert result["outer"]["inner"] == 42
        assert result["outer"]["list"] == [1.0, 2.0]

    def test_tuple_converts_to_list(self) -> None:
        from elspeth.core.canonical import normalize_for_canonical

        data = (1, 2, 3)
        result = normalize_for_canonical(data)
        assert result == [1, 2, 3]
        assert type(result) is list

    def test_nan_in_nested_raises(self) -> None:
        from elspeth.core.canonical import normalize_for_canonical

        data = {"values": [1.0, float("nan"), 3.0]}
        with pytest.raises(ValueError, match="non-finite"):
            normalize_for_canonical(data)


class TestCanonicalJsonSerialization:
    """RFC 8785 canonical JSON serialization."""

    def test_canonical_json_delegates_after_domain_normalization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core import canonical as canonical_mod

        seen: dict[str, object] = {}

        def fake_primitive_canonical_json(obj: object) -> str:
            seen["obj"] = obj
            return '"delegated"'

        monkeypatch.setattr(canonical_mod, "_primitive_canonical_json", fake_primitive_canonical_json)

        result = canonical_mod.canonical_json(
            {
                "count": np.int64(42),
                "timestamp": pd.Timestamp("2026-01-12 10:30:00"),
            }
        )

        assert result == '"delegated"'
        assert seen["obj"] == {
            "count": 42,
            "timestamp": "2026-01-12T10:30:00+00:00",
        }

    def test_canonical_json_sorts_keys(self) -> None:
        from elspeth.core.canonical import canonical_json

        # Keys should be sorted alphabetically
        data = {"z": 1, "a": 2, "m": 3}
        result = canonical_json(data)
        assert result == '{"a":2,"m":3,"z":1}'

    def test_canonical_json_no_whitespace(self) -> None:
        from elspeth.core.canonical import canonical_json

        data = {"key": "value", "list": [1, 2, 3]}
        result = canonical_json(data)
        assert " " not in result
        assert "\n" not in result

    def test_canonical_json_handles_numpy(self) -> None:
        from elspeth.core.canonical import canonical_json

        data = {"count": np.int64(42)}
        result = canonical_json(data)
        assert result == '{"count":42}'

    def test_canonical_json_handles_zero_dim_numpy_array(self) -> None:
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"value": np.array(5)})
        assert result == '{"value":5}'


class TestStableHash:
    """Stable hashing with versioned algorithm."""

    def test_stable_hash_delegates_after_domain_normalization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.core import canonical as canonical_mod

        seen: dict[str, object] = {}

        def fake_primitive_stable_hash(obj: object) -> str:
            seen["obj"] = obj
            return "0" * 64

        monkeypatch.setattr(canonical_mod, "_primitive_stable_hash", fake_primitive_stable_hash)

        result = canonical_mod.stable_hash({"value": np.array(5)})

        assert result == "0" * 64
        assert seen["obj"] == {"value": 5}

    def test_stable_hash_returns_hex_string(self) -> None:
        from elspeth.core.canonical import stable_hash

        result = stable_hash({"key": "value"})
        assert isinstance(result, str)
        assert len(result) == 64  # SHA-256 hex

    def test_stable_hash_deterministic(self) -> None:
        from elspeth.core.canonical import stable_hash

        data = {"a": 1, "b": [2, 3]}
        hash1 = stable_hash(data)
        hash2 = stable_hash(data)
        assert hash1 == hash2

    def test_stable_hash_key_order_independent(self) -> None:
        from elspeth.core.canonical import stable_hash

        # Different key order should produce same hash
        hash1 = stable_hash({"a": 1, "b": 2})
        hash2 = stable_hash({"b": 2, "a": 1})
        assert hash1 == hash2

    def test_stable_hash_verifiable(self) -> None:
        from elspeth.core.canonical import canonical_json, stable_hash

        data = {"test": "data"}
        hash_result = stable_hash(data)
        # Should match manual computation
        canonical = canonical_json(data)
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        assert hash_result == expected

    def test_stable_hash_handles_zero_dim_numpy_array(self) -> None:
        from elspeth.core.canonical import stable_hash

        value_hash = stable_hash({"value": np.array(5)})
        expected_hash = stable_hash({"value": 5})
        assert value_hash == expected_hash


class TestCrossProcessStability:
    """Hash must be stable across processes and time."""

    def test_golden_hash_stability(self) -> None:
        """Verify hash matches known golden value.

        This test catches accidental changes to canonicalization.
        If it fails, audit trail integrity may be compromised.
        """
        from elspeth.core.canonical import stable_hash

        # Fixed test data with multiple types
        data = {
            "string": "hello",
            "int": 42,
            "float": 3.14,
            "bool": True,
            "null": None,
            "list": [1, 2, 3],
            "nested": {"a": 1},
        }

        # Golden hash computed once, verified forever
        golden_hash = "aed53055632a45e17618f46527c07dba463b2ae719e2f6832b2735308a3bf2e1"

        result = stable_hash(data)
        assert result == golden_hash, (
            f"Hash stability broken! Got {result}, expected {golden_hash}. This may indicate audit trail integrity issues."
        )

    def test_version_constant_exists(self) -> None:
        """CANONICAL_VERSION must be available for audit records."""
        from elspeth.core.canonical import CANONICAL_VERSION

        assert CANONICAL_VERSION == "sha256-rfc8785-v2"


class TestPublicAPI:
    """Public API must be importable from elspeth.core."""

    def test_import_from_core_module(self) -> None:
        """canonical_json and stable_hash importable from elspeth.core."""
        from elspeth.core import CANONICAL_VERSION, canonical_json, stable_hash

        # Verify they work
        assert callable(canonical_json)
        assert callable(stable_hash)
        assert isinstance(CANONICAL_VERSION, str)


class TestStorableQuarantineRow:
    """Regression: storable_quarantine_row must handle tuples and numpy floats.

    The sanitizer is used at Tier-3 quarantine boundaries to replace non-finite
    floats with None so quarantined data can still be hashed.
    """

    def test_sanitize_tuple_with_nan(self) -> None:
        """Tuples containing NaN are sanitized (NaN replaced with None)."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": (1.0, float("nan"), 3.0)}).value
        assert result == {"x": [1.0, None, 3.0]}

    def test_sanitize_tuple_with_infinity(self) -> None:
        """Tuples containing Infinity are sanitized."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": (float("inf"),)}).value
        assert result == {"x": [None]}

    def test_sanitize_nested_tuple(self) -> None:
        """Nested tuples are recursively sanitized."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"outer": (1.0, (float("-inf"), 2.0))}).value
        assert result == {"outer": [1.0, [None, 2.0]]}

    def test_sanitize_numpy_float_nan(self) -> None:
        """numpy float32/64 NaN values are replaced with None."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": np.float32("nan")}).value
        assert result == {"x": None}

        result = storable_quarantine_row({"x": np.float64("inf")}).value
        assert result == {"x": None}

    def test_sanitize_numpy_finite_unchanged(self) -> None:
        """Finite numpy floats are NOT replaced."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": np.float64(3.14)}).value
        assert result == {"x": np.float64(3.14)}

    def test_sanitize_dict_with_mixed_nan(self) -> None:
        """Mixed dict values are sanitized correctly."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        data = {"a": 1, "b": float("nan"), "c": "ok", "d": None}
        result = storable_quarantine_row(data).value
        assert result == {"a": 1, "b": None, "c": "ok", "d": None}

    def test_sanitize_list_with_nan(self) -> None:
        """Lists containing NaN are sanitized."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row([1.0, float("nan"), 3.0]).value
        assert result == [1.0, None, 3.0]

    def test_sanitize_finite_floats_unchanged(self) -> None:
        """Finite floats pass through unchanged."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": 3.14, "y": 0.0, "z": -1.5}).value
        assert result == {"x": 3.14, "y": 0.0, "z": -1.5}

    def test_sanitize_numpy_longdouble_nan(self) -> None:
        """np.longdouble NaN/Inf must be sanitized — the encoder rejects all non-finite NumPy floats."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": np.longdouble("nan")}).value
        assert result == {"x": None}

        result = storable_quarantine_row({"x": np.longdouble("inf")}).value
        assert result == {"x": None}

        result = storable_quarantine_row({"x": np.longdouble("-inf")}).value
        assert result == {"x": None}

    def test_sanitize_numpy_longdouble_finite_unchanged(self) -> None:
        """Finite np.longdouble values pass through unchanged."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": np.longdouble(3.14)}).value
        assert result == {"x": np.longdouble(3.14)}

    def test_sanitize_numpy_longdouble_beyond_double_range_is_replaced(self) -> None:
        """A finite np.longdouble beyond the double range is replaced: canonical JSON refuses it.

        The sanitizer's job is to make a quarantined row hashable. The value is
        finite in longdouble but ``canonical_json`` refuses it (it overflows the
        IEEE 754 double JSON numbers use), so keeping it — as the finiteness-only
        rule did — left the quarantine record's hash to fail. The walker tests the value with the canonical encoder.
        """
        from elspeth.core.canonical import canonical_json
        from elspeth.core.quarantine_storable import storable_quarantine_row

        # 2^1024 is finite in np.longdouble (max_exp=16384) but overflows float64
        large_val = np.longdouble(2.0) ** np.longdouble(1024)
        assert np.isfinite(large_val), "Test precondition: value must be finite in longdouble"
        with pytest.raises(ValueError):
            canonical_json({"x": large_val})

        result = storable_quarantine_row({"x": large_val}).value
        assert result == {"x": None}
        canonical_json(result)

    @pytest.mark.parametrize(
        "value",
        [2**53, -(2**53), 2**60, np.int64(2**60), Decimal("NaN"), Decimal("Infinity")],
        ids=["2**53", "-(2**53)", "2**60", "np.int64(2**60)", "Decimal-NaN", "Decimal-Infinity"],
    )
    def test_sanitize_replaces_numbers_canonical_json_refuses(self, value: object) -> None:
        """An integer outside ±(2**53-1), or a non-finite Decimal, is replaced so the quarantine row hashes."""
        from elspeth.core.canonical import canonical_json
        from elspeth.core.quarantine_storable import storable_quarantine_row

        result = storable_quarantine_row({"x": value, "nested": [value]}).value
        assert result == {"x": None, "nested": [None]}
        canonical_json(result)

    @pytest.mark.parametrize(
        "value",
        [2**53 - 1, -(2**53 - 1), True, 0.0, np.int64(5), Decimal("1.5"), "9007199254740993"],
        ids=["2**53-1", "-(2**53-1)", "bool", "0.0", "np.int64(5)", "Decimal-1.5", "digit-string"],
    )
    def test_sanitize_keeps_numbers_canonical_json_admits(self, value: object) -> None:
        """Every value canonical JSON admits, and every non-number, passes through unchanged."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        assert storable_quarantine_row({"x": value}).value == {"x": value}


class TestQuarantineNumpyArrays:
    """Regression tests for elspeth-4122ad82e0: np.ndarray was missing from
    storable_quarantine_row(), causing quarantine hashing to fail on arrays
    containing NaN/Inf.
    """

    def test_sanitize_ndarray_with_nan(self) -> None:
        """np.ndarray containing NaN is converted to list with None."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        arr = np.array([1.0, float("nan"), 3.0])
        result = storable_quarantine_row({"x": arr}).value
        assert result == {"x": [1.0, None, 3.0]}

    def test_sanitize_ndarray_with_inf(self) -> None:
        """np.ndarray containing Inf is converted to list with None."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        arr = np.array([float("inf"), 2.0, float("-inf")])
        result = storable_quarantine_row({"x": arr}).value
        assert result == {"x": [None, 2.0, None]}

    def test_sanitize_ndarray_finite_unchanged(self) -> None:
        """np.ndarray with all-finite values is converted to list, values preserved."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        arr = np.array([1.0, 2.0, 3.0])
        result = storable_quarantine_row({"x": arr}).value
        assert result == {"x": [1.0, 2.0, 3.0]}

    def test_sanitize_ndarray_2d(self) -> None:
        """Multi-dimensional np.ndarray is recursively sanitized."""
        from elspeth.core.quarantine_storable import storable_quarantine_row

        arr = np.array([[1.0, float("nan")], [float("inf"), 4.0]])
        result = storable_quarantine_row({"x": arr}).value
        assert result == {"x": [[1.0, None], [None, 4.0]]}


class TestNumpyLongdoubleCanonicalOverflow:
    """np.longdouble values that are finite but overflow IEEE 754 double.

    Bug fix for elspeth-7ab03de217: _normalize_value used math.isnan/isinf
    which implicitly downcast np.longdouble through float(), causing:
    - Finite values falsely rejected as non-finite
    - Distinct high-precision values collapsing onto the same hash
    """

    def test_normalize_longdouble_overflow_raises_clear_error(self) -> None:
        """Finite longdouble that overflows float64 must raise a clear error, not misreport as non-finite."""
        from elspeth.core.canonical import _normalize_value

        large_val = np.longdouble(2.0) ** np.longdouble(1024)
        assert np.isfinite(large_val), "Test precondition"

        with pytest.raises(ValueError, match="exceeds IEEE 754 double range"):
            _normalize_value(large_val)

    def test_normalize_longdouble_nan_rejected_correctly(self) -> None:
        """np.longdouble NaN must still be rejected as non-finite."""
        from elspeth.core.canonical import _normalize_value

        with pytest.raises(ValueError, match="non-finite"):
            _normalize_value(np.longdouble("nan"))

    def test_normalize_longdouble_inf_rejected_correctly(self) -> None:
        """np.longdouble Infinity must still be rejected as non-finite."""
        from elspeth.core.canonical import _normalize_value

        with pytest.raises(ValueError, match="non-finite"):
            _normalize_value(np.longdouble("inf"))

    def test_normalize_longdouble_representable_value_works(self) -> None:
        """np.longdouble values within float64 range convert normally."""
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.longdouble(3.14))
        assert result == 3.14
        assert type(result) is float


class TestNumpyDatetime64Normalization:
    """np.datetime64 values must be normalized to ISO 8601 strings.

    BUG FIX: P1-2026-02-14 — np.datetime64 could pass schema validation
    (contract layer treats it as datetime) but crashed canonical hashing
    because _normalize_value had no branch for it.
    """

    def test_np_datetime64_converts_to_iso_string(self) -> None:
        """np.datetime64 with a valid date converts to UTC ISO 8601."""
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.datetime64("2024-01-01"))
        assert isinstance(result, str)
        assert "2024-01-01" in result
        assert "+00:00" in result  # UTC timezone

    def test_np_datetime64_with_time_converts_to_iso_string(self) -> None:
        """np.datetime64 with datetime precision converts correctly."""
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.datetime64("2024-06-15T10:30:00"))
        assert isinstance(result, str)
        assert "2024-06-15" in result
        assert "10:30:00" in result

    def test_np_datetime64_nat_converts_to_none(self) -> None:
        """np.datetime64('NaT') must convert to None (missing value)."""
        from elspeth.core.canonical import _normalize_value

        result = _normalize_value(np.datetime64("NaT"))
        assert result is None

    def test_np_datetime64_stable_hash_deterministic(self) -> None:
        """np.datetime64 values must produce stable hashes."""
        from elspeth.core.canonical import stable_hash

        data1 = {"event_time": np.datetime64("2024-01-01")}
        data2 = {"event_time": np.datetime64("2024-01-01")}

        assert stable_hash(data1) == stable_hash(data2)

    def test_np_datetime64_matches_pd_timestamp_hash(self) -> None:
        """np.datetime64 and pd.Timestamp for same date produce same hash."""
        from elspeth.core.canonical import stable_hash

        np_data = {"event_time": np.datetime64("2024-01-01")}
        pd_data = {"event_time": pd.Timestamp("2024-01-01")}

        assert stable_hash(np_data) == stable_hash(pd_data)

    def test_np_datetime64_canonical_json_succeeds(self) -> None:
        """canonical_json should handle np.datetime64 without error."""
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"ts": np.datetime64("2024-03-15T08:00:00")})
        assert isinstance(result, str)
        assert "2024-03-15" in result

    def test_np_datetime64_nat_in_nested_structure(self) -> None:
        """NaT in nested structures normalizes to null in canonical JSON."""
        from elspeth.core.canonical import canonical_json

        result = canonical_json({"values": [np.datetime64("2024-01-01"), np.datetime64("NaT")]})
        assert "null" in result

    def test_np_datetime64_in_dict_with_other_types(self) -> None:
        """np.datetime64 works alongside other numpy/pandas types."""
        from elspeth.core.canonical import normalize_for_canonical

        data = {
            "timestamp": np.datetime64("2024-01-01"),
            "count": np.int64(42),
            "rate": np.float64(3.14),
        }
        result = normalize_for_canonical(data)
        assert isinstance(result["timestamp"], str)
        assert result["count"] == 42
        assert result["rate"] == 3.14


class TestCoreIntegration:
    """Core module integration - all Phase 1 components exportable."""

    def test_dag_importable_from_core(self) -> None:
        from elspeth.core import ExecutionGraph, GraphValidationError

        assert ExecutionGraph is not None
        assert GraphValidationError is not None

    def test_config_importable_from_core(self) -> None:
        from elspeth.config_loading import load_settings
        from elspeth.core import ElspethSettings

        assert ElspethSettings is not None
        assert callable(load_settings)

    def test_payload_store_importable_from_core(self) -> None:
        from elspeth.core import FilesystemPayloadStore, PayloadStore

        assert FilesystemPayloadStore is not None
        assert PayloadStore is not None
