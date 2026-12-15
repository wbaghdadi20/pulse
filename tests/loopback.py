"""A throwaway HTTP/1.1 server on loopback, in a thread, for the tests of Pulse's
shared httpx clients: what matters there is how many TCP connections a client
opens, and a mocked transport has none to count. It counts every connection it
accepts, sets a cookie on every response and keeps the Cookie header of every
request. The `server` fixture in tests/conftest.py starts one per test.

expired_tls_server() offers TLS with a certificate no client trusts, for the
probe's TLS class. streaming_server() answers with a body sent as fast as loopback
takes it, for the limits on what Pulse reads.

memory_peak() measures what Python allocated while its block ran."""

import socket
import ssl
import tempfile
import threading
import tracemalloc
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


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


@contextmanager
def counting_server() -> Iterator[CountingServer]:
    with CountingServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.cookies = []
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()


@contextmanager
def streaming_server(
    status: int,
    body: Callable[[], Iterable[bytes]],
    headers: dict[str, str] | None = None,
) -> Iterator[str]:
    """A loopback server that answers every request with `status`, `headers` and the
    chunks `body()` yields, then closes the connection: the body has no length.
    Yields the server's URL."""

    class Streaming(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for chunk in body():
                    self.wfile.write(chunk)
            except OSError:
                pass  # the client stopped reading and closed, as it may

        do_GET = do_POST = answer

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Streaming) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{httpd.server_port}/"
        httpd.shutdown()
        thread.join()


def zeros(total: int, chunk: int = 64 * 1024) -> Iterator[bytes]:
    """`total` bytes of zeros, in chunks."""
    block = bytes(chunk)
    for _ in range(total // chunk):
        yield block


def gzipped_zeros(total: int) -> Iterator[bytes]:
    """`total` bytes of zeros, gzip-compressed: about a thousandth of that is sent."""
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    for block in zeros(total):
        if out := compressor.compress(block):
            yield out
    yield compressor.flush()


@contextmanager
def memory_peak() -> Iterator[list[int]]:
    """The most memory Python held, above what it held when the block began, in
    bytes; read it after the block as `peak[0]`."""
    peak = [0]
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        yield peak
        peak[0] = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


@contextmanager
def expired_tls_server() -> Iterator[int]:
    """A loopback port whose server completes no TLS handshake a client can trust:
    its certificate is self-signed and expired. Yields the port."""
    with tempfile.TemporaryDirectory() as folder:
        cert, key = _expired_certificate(Path(folder))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            stop = threading.Event()
            thread = threading.Thread(
                target=_offer_tls, args=(listener, context, stop), daemon=True
            )
            thread.start()
            yield listener.getsockname()[1]
            stop.set()
            thread.join()


def _offer_tls(
    listener: socket.socket, context: ssl.SSLContext, stop: threading.Event
) -> None:
    listener.settimeout(0.1)
    while not stop.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        with conn:
            conn.settimeout(5)
            try:
                with context.wrap_socket(conn, server_side=True):
                    pass
            except OSError:
                pass  # the client refused the certificate, as it should


def _expired_certificate(folder: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "expired.test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=30))
        .not_valid_after(now - timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("expired.test")]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path
