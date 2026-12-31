"""Two runs on one Landscape, in two processes: a run outlives the long transaction of the other."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape import database
from elspeth.core.landscape.schema import payload_uses_table, rows_table, sink_effect_members_table
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import runtime
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment
from tests.integration.core.test_purge_beside_a_run import _beside, _run_arguments, _run_that_holds_its_transaction, _until

# In place of the shipped 30 s of a payload step and 80 s of another write. The hold outlasts both.
_SHORTENED_SECONDS: float | None = 0.5
_HOLD_SECONDS = 3.0


@pytest.fixture
def landscape_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'landscape.db'}"


def _with_an_output_of_its_own(case: PublicPurgeDeployment, output: Path) -> Path:
    config = yaml.safe_load(case.settings.read_text())
    config["sinks"]["default"]["options"]["path"] = str(output)
    settings = output.with_suffix(".yaml")
    settings.write_text(yaml.safe_dump(config))
    return settings


def _shorten(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    shipped = RunPayloadPolicy.for_storage

    def brief(*, shared: bool) -> RunPayloadPolicy:
        policy = shipped(shared=shared)
        return replace(policy, operation_seconds=seconds, limits=replace(policy.limits, lock_timeout_ms=100))

    monkeypatch.setattr(RunPayloadPolicy, "for_storage", brief)
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 2 * seconds)


class TwoRunsCases:
    def test_a_run_waits_for_the_payload_lock_that_another_run_holds(
        self, landscape_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with enrolled_deployment(landscape_url, tmp_path) as case:
            signals = tmp_path / "signals"
            other = replace(case, settings=_with_an_output_of_its_own(case, tmp_path / "other.jsonl"))
            with _beside(other, partial(_run_that_holds_its_transaction, competing=case.binding), signals) as holder:
                verify = runtime.RunPayloadStore.verify
                met: list[float] = []
                freed: list[float] = []

                def give_back() -> None:
                    freed.append(monotonic())
                    (signals / "release").touch()

                timer = threading.Timer(_HOLD_SECONDS, give_back)

                def storing(self: runtime.RunPayloadStore, *args: Any, **kwargs: Any) -> Any:
                    if self.authority.active_run and not met:
                        # This run is at work. Its next payload step meets the other run's transaction.
                        (signals / "competing").touch()
                        _until(signals / "held", holder.is_alive)
                        met.append(monotonic())
                        timer.start()
                    return verify(self, *args, **kwargs)

                if _SHORTENED_SECONDS is not None:
                    _shorten(monkeypatch, _SHORTENED_SECONDS)
                monkeypatch.setattr(runtime.RunPayloadStore, "verify", storing)
                result = CliRunner().invoke(app, _run_arguments(case.settings), env=case.env)
                ended = monotonic()
                timer.cancel()
                assert result.exit_code == 0, (result.output, result.exception)
                # It ended after the lock was free, so it did meet the lock and waited for it.
                assert met and freed and ended > freed[0] >= met[0] + _HOLD_SECONDS - 0.1
                holder.join(60)
                assert holder.exitcode == 0, (signals / "output").read_text()
            with case.db.read_only_connection() as conn:
                assert list(conn.scalars(select(runs.c.status))) == ["completed", "completed"]
                digest = stable_hash({"id": "1", "name": "alice"})
                rows = conn.execute(select(rows_table.c.run_id, rows_table.c.row_id, rows_table.c.source_data_ref)).all()
                assert len(rows) == len({r.run_id for r in rows}) == 2 and {r.source_data_ref for r in rows} == {digest}
                u = payload_uses_table.c
                uses = set(
                    conn.execute(
                        select(u.owner_id, u.site).where(
                            u.namespace == case.binding.namespace, u.owner_kind == "RUN", u.purpose == "CONTENT", u.digest == digest
                        )
                    )
                )
                members = conn.execute(select(sink_effect_members_table)).all()
                assert len(members) == 2
                assert {(m.run_id, m.row_id, m.ordinal, m.payload_hash) for m in members} == {(r.run_id, r.row_id, 0, digest) for r in rows}
                expected = {(r.run_id, stable_hash((r.run_id, "rows", r.row_id)) + stable_hash("source_data_ref")) for r in rows}
                for member in members:
                    prefix = stable_hash((member.run_id, "sink_effect_members", canonical_json((member.effect_id, 0))))
                    expected.add((member.run_id, prefix + stable_hash("payload_hash")))
                assert uses == expected
            for output in ("output.jsonl", "other.jsonl"):
                assert [json.loads(line) for line in (tmp_path / output).read_text().splitlines()] == [{"id": "1", "name": "alice"}]


class TestTwoRunsSQLite(TwoRunsCases):
    """The file has one write lock for both runs."""
