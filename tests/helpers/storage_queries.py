"""Inject a single disk inquiry failure at a specific filesystem entry."""

import errno
import os
from pathlib import Path

import pytest


def fail_stat_once(patch: pytest.MonkeyPatch, target: Path, *, include_lstat: bool = True) -> list[Path]:
    hits: list[Path] = []

    def intercept(original):
        def query(path, *args, **kwargs):
            if not hits and not isinstance(path, int) and Path(path) == target:
                hits.append(target)
                raise OSError(errno.EIO, "inspection failed", str(target))
            return original(path, *args, **kwargs)

        return query

    patch.setattr(os, "stat", intercept(os.stat))
    if include_lstat:
        patch.setattr(os, "lstat", intercept(os.lstat))
    return hits
