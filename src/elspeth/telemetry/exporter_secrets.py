"""Owned declarations for telemetry exporter secret options."""

from __future__ import annotations


class ExporterSecretDeclaration:
    """Declare exact secret-bearing option fields without inspecting values."""

    secret_option_fields: frozenset[str] = frozenset()
    secret_option_mapping_fields: frozenset[str] = frozenset()

    @property
    def name(self) -> str:
        """Registered exporter name supplied by every concrete exporter."""
        raise NotImplementedError

    @classmethod
    def declared_secret_option_paths(cls, option_paths: frozenset[tuple[str, ...]]) -> frozenset[tuple[str, ...]]:
        paths: set[tuple[str, ...]] = {(field,) for field in cls.secret_option_fields}
        for field in cls.secret_option_mapping_fields:
            child_paths = {path for path in option_paths if len(path) == 2 and path[0] == field}
            if child_paths:
                paths.update(child_paths)
            else:
                paths.add((field,))
        return frozenset(paths)
