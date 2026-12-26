"""A real Redis behind a port that can stop answering, as an outage does: refused (the
process is gone), silent (it hangs) or dropped (packets never arrive)."""

import contextlib
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import redis

# The valve's own user, so that refusing its writes refuses nobody else's.
USER = "redis-valve"
# Busy, Redis reads nothing: what it was sent waits in its sockets, and is done after.
STAY_BUSY = """
local started = os.clock()
while os.clock() - started < tonumber(ARGV[1]) do end
"""
# On, for at most five seconds.
LINGER = struct.pack("ii", 1, 5)


class RedisValve:
    """Forwards `url` to Redis while it is open."""

    def __init__(self, behind: redis.Redis) -> None:
        server = behind.connection_pool.connection_kwargs
        self._redis = (server.get("host", "localhost"), server.get("port", 6379))
        self._admin: Any = behind
        self._listener: socket.socket | None = None
        self._accepting: threading.Thread | None = None
        self._sockets: list[socket.socket] = []
        self._pumps: list[threading.Thread] = []
        self._answers_after_s = 0.0
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port: int = probe.getsockname()[1]
        self.url = f"redis://{USER}:x@127.0.0.1:{self.port}/{server.get('db', 0)}"
        self.open()

    def close(self) -> None:
        self.refuse()
        self._admin.acl_deluser(USER)

    def open(self) -> None:
        self.refuse()
        self.slow(0)
        self.take_writes()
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
            # close() then waits until the other side has the news. Under load it can
            # take milliseconds: a client that writes before then loses its command.
            each.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER)
            each.close()
        if listener is not None:
            listener.close()
        self._sockets, self._pumps = [], []

    def hang(self) -> None:
        """Connections are taken by the system, and nothing ever answers them."""
        self.refuse()
        self._listen(50)

    def refuse_writes(self) -> None:
        """Reads are answered, on the connections already open too."""
        self._allow("+@all", "-@write")

    def take_writes(self) -> None:
        self._allow("+@all")

    def _allow(self, *rules: str) -> None:
        self._admin.execute_command(
            "ACL", "SETUSER", USER, "reset", "on", ">x", "~*", "&*", *rules
        )

    def slow(self, seconds: float) -> None:
        """Each answer takes that long, on the connections already open too."""
        self._answers_after_s = seconds

    @contextlib.contextmanager
    def paused(self, seconds: float) -> Iterator[None]:
        """Redis itself stops for that long, then does all it was sent, by callers
        that gave up too. Leaving waits for it."""
        connection = self._admin.connection_pool.get_connection()
        try:
            connection.send_command("EVAL", STAY_BUSY, 0, seconds)
            yield
            connection.read_response()
        finally:
            self._admin.connection_pool.release(connection)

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
            for pumping in ((near, far, lambda: 0.0), (far, near, self._delay)):
                pump = threading.Thread(target=_pump, args=pumping, daemon=True)
                self._pumps.append(pump)
                pump.start()

    def _delay(self) -> float:
        return self._answers_after_s


def _shut(each: socket.socket) -> None:
    with contextlib.suppress(OSError):
        each.shutdown(socket.SHUT_RDWR)


def _pump(
    source: socket.socket, sink: socket.socket, delay: Callable[[], float]
) -> None:
    with contextlib.suppress(OSError):
        while data := source.recv(65536):
            time.sleep(delay())
            sink.sendall(data)
    _shut(sink)
