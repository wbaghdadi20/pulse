"""A real Redis behind a port that can stop answering, as an outage does: refused (the
process is gone), silent (it hangs) or dropped (packets never arrive)."""

import contextlib
import socket
import threading


class RedisValve:
    """Forwards 127.0.0.1:<port> to Redis while it is open."""

    def __init__(self, host: str, port: int) -> None:
        self._redis = (host, port)
        self._listener: socket.socket | None = None
        self._accepting: threading.Thread | None = None
        self._sockets: list[socket.socket] = []
        self._pumps: list[threading.Thread] = []
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port: int = probe.getsockname()[1]
        self.open()

    def open(self) -> None:
        self.refuse()
        self._accepting = threading.Thread(
            target=self._forward, args=(self._listen(50),), daemon=True
        )
        self._accepting.start()

    def refuse(self) -> None:
        """Nothing listens, and what was connected is closed. Each thread ends before
        its socket is closed: it could otherwise use the number of the next one."""
        listener, self._listener = self._listener, None
        if listener is not None:
            _shut(listener)
        if self._accepting is not None:
            self._accepting.join()
            self._accepting = None
        for each in self._sockets:
            _shut(each)
        for pump in self._pumps:
            pump.join()
        for each in self._sockets:
            each.close()
        if listener is not None:
            listener.close()
        self._sockets, self._pumps = [], []

    def hang(self) -> None:
        """Connections are taken by the system, and nothing ever answers them."""
        self.refuse()
        self._listen(50)

    def drop(self) -> None:
        """The backlog is full: Linux drops the packets of a new connection."""
        self.refuse()
        self._listen(0)
        for _ in range(2):
            filler = socket.socket()
            filler.setblocking(False)
            filler.connect_ex(("127.0.0.1", self.port))
            self._sockets.append(filler)

    def _listen(self, backlog: int) -> socket.socket:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(backlog)
        self._listener = listener
        return listener

    def _forward(self, listener: socket.socket) -> None:
        while True:
            try:
                near, _ = listener.accept()
            except OSError:
                return
            far = socket.create_connection(self._redis)
            self._sockets += [near, far]
            for source, sink in ((near, far), (far, near)):
                pump = threading.Thread(target=_pump, args=(source, sink), daemon=True)
                self._pumps.append(pump)
                pump.start()


def _shut(each: socket.socket) -> None:
    with contextlib.suppress(OSError):
        each.shutdown(socket.SHUT_RDWR)


def _pump(source: socket.socket, sink: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := source.recv(65536):
            sink.sendall(data)
    _shut(sink)
