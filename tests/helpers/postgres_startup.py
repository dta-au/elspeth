"""A loopback server that answers only PostgreSQL's start-up exchange.

A client driver that connects here raises the error of its own that the same
answer from a real server would give. No database is behind it.
"""

from __future__ import annotations

import socket
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread

_ENCRYPTION_REQUESTS = (80877103, 80877104)  # SSLRequest, GSSENCRequest


def _message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


def _body(client: socket.socket) -> bytes:
    size = struct.unpack("!I", client.recv(4, socket.MSG_WAITALL))[0]
    return client.recv(size - 4, socket.MSG_WAITALL)


def _answer(client: socket.socket, sqlstate: str, *, after_password: bool) -> None:
    while struct.unpack("!I", _body(client)[:4])[0] in _ENCRYPTION_REQUESTS:
        client.sendall(b"N")
    if after_password:
        client.sendall(_message(b"R", struct.pack("!I", 3)))
        client.recv(1)
        _body(client)
    fields = b"SFATAL\0VFATAL\0C" + sqlstate.encode() + b"\0Mrefused\0\0"
    client.sendall(_message(b"E", fields))


@contextmanager
def startup_server(sqlstate: str | None, *, after_password: bool = False) -> Iterator[int]:
    """Yield a port whose server refuses each session with ``sqlstate``, or never answers when it is None."""
    stop = Event()
    held: list[socket.socket] = []

    def serve() -> None:
        while not stop.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            held.append(client)
            client.settimeout(5.0)
            if sqlstate is not None:
                _answer(client, sqlstate, after_password=after_password)
                client.close()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.05)
        thread = Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            stop.set()
            thread.join(10.0)
            for client in held:
                client.close()
    assert not thread.is_alive()
