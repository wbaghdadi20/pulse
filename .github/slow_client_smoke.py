"""Fails when clients that are slow to send or to read hold the API's processes, or stay
connected (docs/adr/0053, "Slow clients"). CI's compose job runs it against the shipped
proxy:

    slow_client_smoke.py --host <name> --address <IP> --port <HTTPS port>
        --ca <root certificate> --large <path of an answer of about 1 MB>
        --too-large <path of one over response_buffers>

Never through 127.0.0.1: Docker's own proxy would read the answers this script leaves.
Standard library only.
"""

import argparse
import socket
import ssl
import sys
import time

BODIES = 4  # twice the api's processes
ANSWERS = 8
TOO_LARGE = 40
IN_A_ROW = 5  # on one connection: more than the kernel can take off the proxy's hands
SCRIPTS = 400  # what stops the proxy when it keeps each in memory
AT_ONCE_S = 5
BODY_GIVEN_UP_S = 35  # read_body is 30 s
ANSWER_GIVEN_UP_S = 20  # write_idle is 15 s
MAX_BODY = 64 * 1024
SCRIPT = "/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js"


class Proxy:
    def __init__(self, host: str, address: str, port: int, ca: str) -> None:
        self.host, self.address, self.port = host, address, port
        self.context = ssl.create_default_context(cafile=ca)
        self.context.set_alpn_protocols(["h2", "http/1.1"])

    def send(self, request: str) -> ssl.SSLSocket:
        plain = socket.socket()
        plain.settimeout(AT_ONCE_S)
        # So that an answer left unread does not fit on the way.
        plain.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        plain.connect((self.address, self.port))
        connection = self.context.wrap_socket(plain, server_hostname=self.host)
        if connection.selected_alpn_protocol() != "http/1.1":
            raise SystemExit("the proxy speaks HTTP/2: one connection, many requests")
        connection.sendall(request.encode())
        return connection

    def get(self, path: str, in_a_row: int = 1) -> ssl.SSLSocket:
        request = f"GET {path} HTTP/1.1\r\nHost: {self.host}\r\n\r\n"
        return self.send(request * in_a_row)

    def post(self, length: int, body: str) -> ssl.SSLSocket:
        return self.send(
            f"POST /login HTTP/1.1\r\nHost: {self.host}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {length}\r\n\r\n{body}"
        )

    def health(self) -> str:
        """The status, or what went wrong."""
        try:
            with self.get("/health") as connection:
                return connection.recv(64).split(b" ")[1].decode()
        except OSError as error:
            return repr(error)


def read(connection: ssl.SSLSocket) -> tuple[int, bool]:
    """The bytes that still come, and whether the proxy then closed."""
    count = 0
    try:
        while data := connection.recv(65536):
            count += len(data)
    except TimeoutError:
        return count, False
    except OSError:
        pass
    return count, True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--large", required=True)
    parser.add_argument("--too-large", required=True)
    args = parser.parse_args()
    proxy = Proxy(args.host, args.address, args.port, args.ca)
    failures: list[str] = []

    def expect(what: str, found: object, expected: object) -> None:
        if found != expected:
            failures.append(what)
        print(f"{what}: {found}{'' if found == expected else f', not {expected}'}")

    bodies = [proxy.post(100, "{") for _ in range(BODIES)]
    bodies_sent = time.monotonic()
    time.sleep(AT_ONCE_S)
    expect(f"{BODIES} bodies not sent, /health", proxy.health(), "200")
    if failures:
        return 1  # the api is held: the rest would only wait for it

    whole, _ = read(proxy.get(args.large))
    expect("the large answer is over 900 kB", whole > 900_000, True)
    answers = [proxy.get(args.large, IN_A_ROW) for _ in range(ANSWERS)]
    answers_asked = time.monotonic()
    time.sleep(AT_ONCE_S)
    expect(f"{ANSWERS} readers of nothing, /health", proxy.health(), "200")
    if failures:
        return 1

    # Each from its own start, so that a slow machine only takes longer.
    given_up = max(bodies_sent + BODY_GIVEN_UP_S, answers_asked + ANSWER_GIVEN_UP_S)
    time.sleep(max(0, given_up - time.monotonic()))
    expect("an unfinished body is given up", read(bodies[0])[1], True)
    late, _ = read(answers[0])
    expect("unread answers are given up", late < whole * IN_A_ROW, True)
    print(f"  ({late:,} of {whole * IN_A_ROW:,} bytes had left the proxy)")
    for connection in bodies + answers:
        connection.close()

    scripts = [proxy.get(SCRIPT) for _ in range(SCRIPTS)]
    time.sleep(AT_ONCE_S)
    expect(f"{SCRIPTS} scripts not read, /health", proxy.health(), "200")

    # Held by the API itself (core/large_answers.py): the proxy cannot take these whole.
    whole, _ = read(proxy.get(args.too_large))
    expect("the other is over 2 MiB", whole > 2 * 1024 * 1024, True)
    answers = [proxy.get(args.too_large) for _ in range(TOO_LARGE)]
    time.sleep(1)
    expect(f"{TOO_LARGE} of those not read, /health", proxy.health(), "200")
    for connection in scripts + answers:
        connection.close()

    with proxy.post(MAX_BODY + 1, "{" * (MAX_BODY + 1)) as connection:
        answer = connection.recv(4096)
    expect(f"a body of {MAX_BODY + 1} bytes", answer.split(b" ")[1].decode(), "413")
    expect("its answer is JSON", b"application/json" in answer, True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
