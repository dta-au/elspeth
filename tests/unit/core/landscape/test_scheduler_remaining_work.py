"""The order in which a run's remaining work goes down."""

from dataclasses import replace

from elspeth.core.landscape.scheduler.read_model import RemainingWork


def test_rows_that_enter_the_queue_are_not_lost_progress() -> None:
    """A leader can queue source rows faster than a follower claims them."""
    before = RemainingWork(rows_entered=1, by_position={(1, False): (1, 0)}, sink_handoffs=0, peer_leases=0)
    assert not before.advanced_since(before)
    assert not replace(before, by_position={(1, False): (9, 0)}).advanced_since(before)
    assert replace(before, rows_entered=9, by_position={(1, False): (9, 0)}).advanced_since(before)
