"""What the fairness load test checks and notifies (loadtest/fairness.py). Standard
library only.

    GET  /fast          200 after 50 ms
    GET  /hang          never answers; the caller's timeout ends it
    GET  /flap/<n>      500 for two minutes, then 200 for two, `n` seconds out of step
    GET  /shared        200, or 500 while POST /shared/down holds
    POST /hooks/...     a destination's receiver: 204 after 20 ms; those of `noisy` never
                        answer once POST /receivers/hang was sent
    GET  /stats         how many /hang were open at once at most, since the last call

Port 9 of the same host has no listener: a target that refuses connections.
"""

import asyncio
import json
import time

hanging = hanging_at_most = 0
shared_is_down = receivers_hang = False


async def hang(reader: asyncio.StreamReader) -> None:
    global hanging, hanging_at_most
    hanging += 1
    hanging_at_most = max(hanging_at_most, hanging)
    try:
        await asyncio.wait_for(reader.read(), 120)  # until the caller gives up
    finally:
        hanging -= 1


async def answer(method: str, path: str) -> tuple[int, str]:
    global shared_is_down, receivers_hang, hanging_at_most
    if path.startswith("/flap/"):
        down = (time.time() + int(path.removeprefix("/flap/"))) % 240 < 120
        await asyncio.sleep(0.05)
        return (500 if down else 200), ""
    if path == "/stats":
        seen, hanging_at_most = hanging_at_most, hanging
        return 200, json.dumps({"hanging_at_most": seen})
    if method == "POST" and path.startswith("/shared/"):
        shared_is_down = path == "/shared/down"
        return 204, ""
    if path == "/receivers/hang":
        receivers_hang = True
        return 204, ""
    if method == "POST":
        await asyncio.sleep(0.02)
        return 204, ""
    await asyncio.sleep(0.05)
    return (500 if path == "/shared" and shared_is_down else 200), ""


async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        method, path, _ = head.split(b"\r\n", 1)[0].decode().split(" ", 2)
        if path == "/hang":
            await hang(reader)
            return
        if receivers_hang and path.startswith("/hooks/noisy/"):
            await asyncio.wait_for(reader.read(), 120)
            return
        status, body = await answer(method, path)
        writer.write(
            f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n{body}".encode()
        )
        await writer.drain()
    except ConnectionError, asyncio.IncompleteReadError, TimeoutError:
        pass
    finally:
        writer.close()


async def main() -> None:
    server = await asyncio.start_server(serve, "0.0.0.0", 8000, backlog=1024)
    await server.serve_forever()


asyncio.run(main())
