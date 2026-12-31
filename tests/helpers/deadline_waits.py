"""Keep the resource unavailable well past the test's five-second guard."""

import socket
import sqlite3
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from unittest.mock import patch


@contextmanager
def blocked_dns() -> Iterator[None]:
    """Use a private resolver pool so exit joins the worker even after a timeout."""
    entered = threading.Event()
    release = threading.Event()

    def resolve(*_args: object, **_kwargs: object) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        entered.set()
        release.wait(30)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    with (
        patch.object(socket, "getaddrinfo", resolve),
        ThreadPoolExecutor(max_workers=1) as pool,
        patch("elspeth.core.security.web._dns_pool", pool),
    ):
        try:
            yield
            assert entered.wait(60), "the call never reached DNS"
        finally:
            release.set()


@contextmanager
def long_sqlite_wait() -> Iterator[None]:
    """Set the native wait before RateLimiter saves it for restoration after each attempt."""
    with patch.object(sqlite3, "connect", partial(sqlite3.connect, timeout=30)):
        yield
