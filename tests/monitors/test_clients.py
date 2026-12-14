"""The webhook client, against a real socket on loopback.

What matters here is how many TCP connections each client opens, and a mocked
transport has no connections to count. `server` is a throwaway HTTP/1.1 server in
a thread that counts every connection it accepts, sets a cookie on every response
and keeps the Cookie header of every request.
"""

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import outbound
from monitors import clients


class CountingServer(ThreadingHTTPServer):
    connections = 0
    cookies: list[str | None]  # one per request; None if it carried no cookie

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/"


class Handler(BaseHTTPRequestHandler):
    server: CountingServer
    protocol_version = "HTTP/1.1"  # keeps the connection open if the client wants to

    def setup(self) -> None:
        self.server.connections += 1
        super().setup()

    def do_GET(self) -> None:
        self.server.cookies.append(self.headers["Cookie"])
        self.send_response(200)
        self.send_header("Set-Cookie", "session=secret")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[CountingServer]:
    with CountingServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.cookies = []
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()


def test_each_client_is_built_once_per_process():
    assert clients.webhook_client() is clients.webhook_client()
    assert outbound.client() is not clients.webhook_client()


def test_the_webhook_client_reuses_its_connection(server):
    for _ in range(3):
        clients.webhook_client().get(server.url)

    assert server.connections == 1


def test_the_webhook_client_takes_its_timeout_from_settings(settings):
    settings.PULSE_WEBHOOK_TIMEOUT_S = 9
    clients.webhook_client.cache_clear()
    try:
        timeout = clients.webhook_client().timeout
    finally:
        clients.webhook_client.cache_clear()

    assert timeout.connect == timeout.read == 9
