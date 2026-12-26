"""A stand-in for GitHub: github.com, api.github.com and the storage its downloads
redirect to, over HTTPS behind a local CONNECT proxy, so the real git and curl run
against it unchanged (`https_proxy`, and its certificate as their CA)."""

import base64
import datetime
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

WEB, API = "github.com", "api.github.com"
STORAGE = "release-assets.githubusercontent.com"
SIGNATURE = "short-lived-signature"
ASSET = "release-images.txt"


class Request(NamedTuple):
    host: str
    path: str
    authorization: str | None


class GitHub:
    """One repository, acme/pulse, whose git files are `git_root`/pulse.git."""

    def __init__(self, folder: Path, token: str) -> None:
        self.folder = folder
        self.token = token
        self.private = True
        self.redirects = True
        self.signature = SIGNATURE
        self.storage_status = 200
        self.releases: dict[str, str] = {}
        self.release_changes: dict[str, Any] = {}
        self.answer: tuple[int, dict[str, str]] | None = None
        self.requests: list[Request] = []
        self.ca = folder / "ca.pem"
        self.tls = self._certificate()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.proxy = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(
            target=self.server.serve_forever, args=(0.02,), daemon=True
        ).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def authorized(self) -> list[Request]:
        return [request for request in self.requests if request.authorization]

    def _certificate(self) -> ssl.SSLContext:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "GitHub stand-in")])
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(host) for host in (WEB, API, STORAGE)]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        pem = certificate.public_bytes(serialization.Encoding.PEM)
        self.ca.write_bytes(pem)
        both = self.folder / "server.pem"
        both.write_bytes(
            pem
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(both)
        return context

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        github = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            host = ""

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_CONNECT(self) -> None:
                self.host = self.path.removesuffix(":443")
                self.send_response_only(200)
                self.end_headers()
                self.wfile.flush()
                self.connection = github.tls.wrap_socket(
                    self.connection, server_side=True
                )
                self.rfile = self.connection.makefile("rb")
                self.wfile = self.connection.makefile("wb")
                self.close_connection = False

            def do_GET(self) -> None:
                authorization = self.headers.get("Authorization")
                github.requests.append(Request(self.host, self.path, authorization))
                status, headers, body = github.respond(
                    self.host, self.path, authorization, self.headers.get("Accept", "")
                )
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def respond(
        self, host: str, path: str, authorization: str | None, accept: str
    ) -> tuple[int, dict[str, str], bytes]:
        if host == STORAGE:
            # Azure's storage refuses a signed request that also carries a credential.
            if authorization or not path.endswith(f"?sig={self.signature}"):
                return 400, {}, b"AuthenticationFailed"
            file = self.releases[path.split("/")[1]].encode()
            return self.storage_status, {"Location": f"https://{WEB}/"}, file
        if host == API:
            return self._api(path, authorization, accept)
        if path.startswith("/acme/pulse.git/"):
            return self._git(path, authorization)
        version = path.removeprefix("/acme/pulse/releases/download/").split("/")[0]
        if self.private or path != f"/acme/pulse/releases/download/{version}/{ASSET}":
            return 404, {}, b"Not Found"
        if version not in self.releases:
            return 404, {}, b"Not Found"
        return 302, {"Location": self._signed(version)}, b""

    def _signed(self, version: str) -> str:
        return f"https://{STORAGE}/{version}/asset?sig={self.signature}"

    def _git(
        self, path: str, authorization: str | None
    ) -> tuple[int, dict[str, str], bytes]:
        sent = base64.b64decode((authorization or "").removeprefix("Basic ")).decode()
        if self.private and sent.partition(":")[2] != self.token:
            return 401, {"WWW-Authenticate": 'Basic realm="GitHub"'}, b""
        file = self.folder / path.removeprefix("/acme/").partition("?")[0]
        if not file.is_file():
            return 404, {}, b""
        return 200, {}, file.read_bytes()

    def _api(
        self, path: str, authorization: str | None, accept: str
    ) -> tuple[int, dict[str, str], bytes]:
        if self.answer is not None:
            status, headers = self.answer
            return status, headers, b'{"message": "as the test asked"}'
        if authorization not in (None, f"Bearer {self.token}"):
            return 401, {}, b'{"message": "Bad credentials"}'
        versions = list(self.releases)
        prefix = "/repos/acme/pulse/releases/"
        what = path.removeprefix(prefix)
        if self.private and authorization is None:
            return 404, {}, b'{"message": "Not Found"}'
        if what.startswith("tags/") and what.removeprefix("tags/") in versions:
            version = what.removeprefix("tags/")
            release = {
                "tag_name": version,
                "draft": False,
                "body": f'"assets": [{{"id": 1, "name": "{ASSET}"}}]',
                "assets": [
                    {"id": 1, "name": "other.txt", "uploader": {"id": 1}},
                    {"id": 100 + versions.index(version), "name": ASSET},
                ],
            }
            return 200, {}, json.dumps({**release, **self.release_changes}).encode()
        if what.startswith("assets/1"):
            version = versions[int(what.removeprefix("assets/")) - 100]
            if accept != "application/octet-stream":
                return 200, {}, json.dumps({"name": ASSET}).encode()
            if not self.redirects:
                return 200, {}, self.releases[version].encode()
            return 302, {"Location": self._signed(version)}, b""
        return 404, {}, b'{"message": "Not Found"}'
