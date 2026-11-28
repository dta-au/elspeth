"""SQLite twin of the collector pre-hold restore cases.

The scenarios live with their PostgreSQL cases in
``tests/testcontainer/core/test_collector_pre_hold_restore_postgres.py`` and
take any ``LandscapeDB``; this file runs the same functions on a fresh SQLite
database per case, inside the default selection.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from elspeth.core.landscape.database import LandscapeDB


def _fresh_sqlite(tmp_path: Path) -> LandscapeDB:
    return LandscapeDB(f"sqlite:///{tmp_path / 'collector-pre-hold.db'}")


def test_collector_pre_hold_restore_is_fenced_and_readopts_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import exercise_pre_hold_reset_is_fenced_and_readopts_once

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_pre_hold_reset_is_fenced_and_readopts_once(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_holdless_row_with_group_history_is_not_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import exercise_holdless_row_with_group_history_is_not_reset

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_holdless_row_with_group_history_is_not_reset(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_holdless_row_with_its_own_collector_state_is_not_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import (
        exercise_holdless_row_with_its_own_collector_state_is_not_reset,
    )

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_holdless_row_with_its_own_collector_state_is_not_reset(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_holdless_row_with_a_terminal_outcome_is_not_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import exercise_holdless_row_with_a_terminal_outcome_is_not_reset

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_holdless_row_with_a_terminal_outcome_is_not_reset(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_adopted_loss_without_open_hold_is_not_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import exercise_adopted_loss_without_open_hold_is_not_reset

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_adopted_loss_without_open_hold_is_not_reset(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_adopted_loss_with_open_hold_is_reset_and_settles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import exercise_adopted_loss_with_open_hold_is_reset_and_settles

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_adopted_loss_with_open_hold_is_reset_and_settles(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_unadopted_loss_without_open_hold_is_reset_and_settles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import (
        exercise_unadopted_loss_without_open_hold_is_reset_and_settles,
    )

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_unadopted_loss_without_open_hold_is_reset_and_settles(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()


def test_collector_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.testcontainer.core.test_collector_pre_hold_restore_postgres import (
        exercise_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort,
    )

    db = _fresh_sqlite(tmp_path)
    try:
        exercise_unadopted_loss_without_open_hold_is_reset_and_flushes_best_effort(db, str(tmp_path / "payloads"), monkeypatch)
    finally:
        db.close()
