"""A local TCP relay in front of a real server, to take that server away from one client and bring it back."""

from __future__ import annotations

import socket
import threading
from contextlib import suppress
from typing import Self


class TcpRelay:
    """Listen on a local port and pass every connection on to ``target``.

    ``cut`` ends every open connection and refuses new ones, as a server that
    is gone from the network does; ``restore`` listens again on the same port.
    The server behind it is not touched, so its other clients go on.
    """

    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._lock = threading.Lock()
        self._links: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._listener: socket.socket | None = None
        self._accepting: threading.Thread | None = None
        self.port = self._listen(0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _listen(self, port: int) -> int:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        # A short wait, so that a closed listener ends its accept loop soon.
        listener.settimeout(0.05)
        accepting = threading.Thread(target=self._accept, args=(listener,), daemon=True)
        with self._lock:
            self._listener = listener
            self._accepting = accepting
        accepting.start()
        return int(listener.getsockname()[1])

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _address = listener.accept()
            except TimeoutError:
                with self._lock:
                    if self._listener is not listener:
                        return
                continue
            except OSError:
                return
            try:
                server = socket.create_connection(self._target, timeout=10)
            except OSError:
                client.close()
                continue
            client.settimeout(None)
            server.settimeout(None)
            pumps = [
                threading.Thread(target=self._pump, args=(client, server), daemon=True),
                threading.Thread(target=self._pump, args=(server, client), daemon=True),
            ]
            with self._lock:
                if self._listener is not listener:
                    client.close()
                    server.close()
                    return
                self._links += [client, server]
                self._threads += pumps
            for pump in pumps:
                pump.start()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        with suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        for end in (source, sink):
            with suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def cut(self) -> None:
        """End every open connection and refuse new ones until ``restore``."""
        with self._lock:
            listener, accepting = self._listener, self._accepting
            self._listener = self._accepting = None
            links, self._links = self._links, []
            threads, self._threads = self._threads, []
        if listener is not None:
            listener.close()
        if accepting is not None:
            accepting.join(timeout=10)
        for link in links:
            with suppress(OSError):
                link.shutdown(socket.SHUT_RDWR)
            link.close()
        for thread in threads:
            thread.join(timeout=10)

    def restore(self) -> None:
        """Listen again on the same port."""
        with self._lock:
            listening = self._listener is not None
        if not listening:
            self._listen(self.port)

    def close(self) -> None:
        self.cut()
