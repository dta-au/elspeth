"""Retention properties over enrolled runs, published rows and durable purge outcomes."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadPermitState
from elspeth.core.payload_ledger.discovery import PurgeCursor, preview_purge
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from tests.fixtures.retention import RetentionLandscape, enrolled_landscape

retention_days = st.integers(min_value=1, max_value=365)
row_counts = st.integers(min_value=1, max_value=10)


@contextmanager
def _completed(
    tmp_path_factory: pytest.TempPathFactory, num_rows: int, age: timedelta
) -> Iterator[tuple[RetentionLandscape, tuple[str, ...]]]:
    # Each generated example owns a new store, database and activation record.
    with (
        TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as root,
        enrolled_landscape(Path(root)) as deployment,
    ):
        run = deployment.start("completed")
        refs = tuple(run.row(i, {"row": i}) for i in range(num_rows))
        assert refs == tuple(stable_hash({"row": i}) for i in range(num_rows))
        run.finish()
        deployment.age("completed", age)
        yield deployment, refs


def _expired(deployment: RetentionLandscape, days: int) -> set[str]:
    preview = deployment.preview(days)
    assert not preview.has_more
    assert not preview.due_run and not preview.due_share and not preview.recovery
    assert all(item.holder.holder_id == "completed" for item in preview.retirements)
    return {item.sha256 for item in preview.retirements}


class TestRetentionAgeMonotonicityProperties:
    @given(days_short=retention_days, days_long=retention_days, num_rows=row_counts)
    @settings(max_examples=50)
    def test_longer_retention_fewer_expired(
        self, tmp_path_factory: pytest.TempPathFactory, days_short: int, days_long: int, num_rows: int
    ) -> None:
        """Straddle the cutoff so an empty or constant projection cannot pass."""
        assume(days_short < days_long)
        with _completed(tmp_path_factory, num_rows, timedelta(days=days_short, hours=12)) as (deployment, refs):
            short = _expired(deployment, days_short)
            long = _expired(deployment, days_long)
            assert long < short
            assert short == set(refs)
            assert long == set()

    @given(num_rows=row_counts)
    @settings(max_examples=20)
    def test_very_large_retention_no_expiry(self, tmp_path_factory: pytest.TempPathFactory, num_rows: int) -> None:
        with _completed(tmp_path_factory, num_rows, timedelta(days=2)) as (deployment, refs):
            assert _expired(deployment, 9999) == set()
            assert _expired(deployment, 1) == set(refs)

    @given(num_rows=row_counts, days=retention_days)
    @settings(max_examples=20)
    def test_current_cutoff_includes_recent_runs_but_positive_retention_keeps_them(
        self, tmp_path_factory: pytest.TempPathFactory, num_rows: int, days: int
    ) -> None:
        with _completed(tmp_path_factory, num_rows, timedelta(seconds=1)) as (deployment, refs):
            binding = require_ready_payload_root(deployment.db, deployment.store.base_path)
            with deployment.db.read_only_connection() as conn:
                now = read_landscape_decision_time(conn)
            projection = preview_purge(deployment.db, binding, cutoff=now, cursor=PurgeCursor(), limit=100)
            assert not projection.has_more
            assert {candidate.sha256 for candidate in projection.retirements} == set(refs)
            assert _expired(deployment, days) == set()
            assert all(deployment.store.exists(ref) for ref in refs)


class TestCutoffMonotonicityProperties:
    @given(earlier=st.integers(31, 60), later=st.integers(1, 30), num_rows=row_counts)
    @settings(max_examples=30)
    def test_later_cutoff_more_expired(self, tmp_path_factory: pytest.TempPathFactory, earlier: int, later: int, num_rows: int) -> None:
        """Vary only the cutoff via the read-only projection, with both times in the past."""
        with _completed(tmp_path_factory, num_rows, timedelta(days=30, hours=12)) as (deployment, refs):
            db = deployment.db
            binding = require_ready_payload_root(db, deployment.store.base_path)
            with db.read_only_connection() as conn:
                now = read_landscape_decision_time(conn)

            def expired(days_ago: int) -> set[str]:
                projection = preview_purge(db, binding, cutoff=now - timedelta(days=days_ago), cursor=PurgeCursor(), limit=100)
                assert not projection.has_more
                return {candidate.sha256 for candidate in projection.retirements}

            assert expired(earlier) == set()
            assert expired(later) == set(refs)


class TestPurgeAccountingProperties:
    @pytest.mark.parametrize("presence", ["present", "absent", "mixed"])
    @given(num_rows=row_counts, mask=st.integers(min_value=0, max_value=1023))
    @settings(max_examples=20)
    def test_purge_accounts_for_each_digest(
        self, tmp_path_factory: pytest.TempPathFactory, presence: str, num_rows: int, mask: int
    ) -> None:
        """Independently compare every receipt, count and byte total to the original files."""
        with _completed(tmp_path_factory, num_rows, timedelta(days=30)) as (deployment, refs):
            files = {ref: deployment.store.base_path / ref[:2] / ref for ref in refs}
            sizes = {ref: path.stat().st_size for ref, path in files.items()}
            absent = {ref for i, ref in enumerate(refs) if presence == "absent" or (presence == "mixed" and mask & (1 << i))}
            for ref in absent:
                files[ref].unlink()
            result = deployment.purge(1)
            assert result.complete
            assert result.exit_code == 0
            dispositions = [item for batch in result.batches for item in batch.dispositions]
            actual = {item.issuance.reservation.member.sha256: item.state for item in dispositions}
            assert len(dispositions) == len(refs)
            assert actual == {ref: PayloadPermitState.ABSENT if ref in absent else PayloadPermitState.REMOVED for ref in refs}
            assert result.physical_removals == num_rows - len(absent)
            assert result.absent == len(absent)
            assert result.logical_completions == 0
            assert result.removed_bytes == sum(size for ref, size in sizes.items() if ref not in absent)
            assert all(batch.advisory_seconds >= 0 and batch.pages >= 0 for batch in result.batches)
            assert all(not path.exists() for path in files.values())
            assert _expired(deployment, 1) == set()
