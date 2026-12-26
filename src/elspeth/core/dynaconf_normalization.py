"""Dynaconf key normalization for Elspeth settings loading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Never

STRUCTURAL_OPTION_KEYS = frozenset({"schema", "schema_config"})
USER_DATA_KEYS = frozenset({"options", "routes", "branches"})
SINK_NAME_COLLECTION_KEYS = frozenset({"sinks"})


def output_name_in_a_run(written: str) -> str:
    """The name a run gives an output: one written all in capitals becomes lower case, any other stays as it is."""
    return written.lower() if written.isupper() else written


def _refuse_two_spellings(place: tuple[str | int, ...], first: object, second: object) -> Never:
    where = ".".join(str(part) for part in place) or "settings"
    raise ValueError(f"{where}: {first!r} and {second!r} differ only in capitals; rename or remove one of them")


def merge_dicts_preserving_env_override(base: dict[Any, Any], override: dict[Any, Any]) -> dict[Any, Any]:
    """Merge normalized duplicate dict keys, with override values winning."""
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = merge_dicts_preserving_env_override(existing, value)
        else:
            merged[key] = value
    return merged


@dataclass(frozen=True, slots=True)
class DynaconfKeyNormalizer:
    """Lowercase Dynaconf schema keys while preserving declared user-data maps.

    Two keys of one mapping that would become one key are refused: one of the
    two values would be lost. ``schema`` and ``SCHEMA`` among the options are
    merged.
    """

    structural_option_keys: frozenset[str] = STRUCTURAL_OPTION_KEYS
    user_data_keys: frozenset[str] = USER_DATA_KEYS
    sink_name_collection_keys: frozenset[str] = SINK_NAME_COLLECTION_KEYS

    def normalize(self, obj: Any) -> Any:
        return self._normalize(obj, place=(), preserve_nested=False, in_sink_names=False, in_options=False)

    def _normalize(
        self,
        obj: Any,
        *,
        place: tuple[str | int, ...],
        preserve_nested: bool,
        in_sink_names: bool,
        in_options: bool,
    ) -> Any:
        if isinstance(obj, dict):
            return self._normalize_dict(
                obj, place=place, preserve_nested=preserve_nested, in_sink_names=in_sink_names, in_options=in_options
            )
        if isinstance(obj, list):
            return [
                self._normalize(
                    item, place=(*place, index), preserve_nested=preserve_nested, in_sink_names=in_sink_names, in_options=in_options
                )
                for index, item in enumerate(obj)
            ]
        return obj

    def _normalize_dict(
        self,
        obj: dict[Any, Any],
        *,
        place: tuple[str | int, ...],
        preserve_nested: bool,
        in_sink_names: bool,
        in_options: bool,
    ) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        written: dict[Any, Any] = {}
        env_structural_option_keys: set[str] = set()
        for key, value in obj.items():
            is_env_structural_option_key = (
                in_options and isinstance(key, str) and key.isupper() and key.lower() in self.structural_option_keys
            )

            if is_env_structural_option_key:
                new_key = key.lower()
            elif preserve_nested:
                new_key = key
            elif in_sink_names:
                new_key = output_name_in_a_run(key)
            else:
                new_key = key.lower()

            child = self._normalize_child(
                new_key,
                value,
                place=(*place, new_key),
                is_env_structural_option_key=is_env_structural_option_key,
                preserve_nested=preserve_nested,
                in_sink_names=in_sink_names,
            )
            may_meet = is_env_structural_option_key or new_key in env_structural_option_keys
            if new_key in result and not may_meet:
                _refuse_two_spellings(place, written[new_key], key)
            written[new_key] = key
            self._merge_child(
                result,
                env_structural_option_keys,
                new_key,
                child,
                is_env_structural_option_key=is_env_structural_option_key,
            )
        return result

    def _normalize_child(
        self,
        new_key: Any,
        value: Any,
        *,
        place: tuple[str | int, ...],
        is_env_structural_option_key: bool,
        preserve_nested: bool,
        in_sink_names: bool,
    ) -> Any:
        if is_env_structural_option_key:
            return self._normalize(value, place=place, preserve_nested=False, in_sink_names=False, in_options=False)
        if preserve_nested:
            return self._normalize(value, place=place, preserve_nested=True, in_sink_names=False, in_options=False)
        if new_key == "options":
            return self._normalize(value, place=place, preserve_nested=True, in_sink_names=False, in_options=True)
        if new_key in self.user_data_keys:
            return self._normalize(value, place=place, preserve_nested=True, in_sink_names=False, in_options=False)
        if new_key in self.sink_name_collection_keys:
            return self._normalize(value, place=place, preserve_nested=False, in_sink_names=True, in_options=False)
        if in_sink_names:
            return self._normalize(value, place=place, preserve_nested=False, in_sink_names=False, in_options=False)
        return self._normalize(value, place=place, preserve_nested=preserve_nested, in_sink_names=False, in_options=False)

    @staticmethod
    def _merge_child(
        result: dict[Any, Any],
        env_structural_option_keys: set[str],
        new_key: Any,
        child: Any,
        *,
        is_env_structural_option_key: bool,
    ) -> None:
        if new_key not in result:
            result[new_key] = child
            if is_env_structural_option_key:
                env_structural_option_keys.add(new_key)
            return

        if is_env_structural_option_key:
            if isinstance(result[new_key], dict) and isinstance(child, dict):
                result[new_key] = merge_dicts_preserving_env_override(result[new_key], child)
            else:
                result[new_key] = child
            env_structural_option_keys.add(new_key)
            return

        if isinstance(child, dict) and isinstance(result[new_key], dict):
            result[new_key] = merge_dicts_preserving_env_override(child, result[new_key])


def lowercase_schema_keys(obj: Any) -> Any:
    return DynaconfKeyNormalizer().normalize(obj)


def refuse_names_dynaconf_joins(obj: Any) -> None:
    """Refuse two spellings of one name in a mapping that Dynaconf has yet to merge into the settings.

    A run keeps the output names ``Main`` and ``main`` apart, but Dynaconf joins
    them while it merges, so here output names are compared like all others.
    """
    DynaconfKeyNormalizer(sink_name_collection_keys=frozenset()).normalize(obj)
