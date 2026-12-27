"""How long this process stood still: a frozen host or container, a stopped process.
Its clocks do not say, since they all run on, so a thread notes how late it wakes
(docs/adr/0010)."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

TICK_S = 0.02


class Standstill:
    longest_s = 0.0  # in one piece


@contextmanager
def watched() -> Iterator[Standstill]:
    """What it yields is read after the block. A standstill may be seen up to TICK_S
    shorter than it was, never longer."""
    seen = Standstill()
    ended = threading.Event()

    def watch(woke_at: float) -> None:
        last_round = False
        while not last_round:
            last_round = ended.wait(TICK_S)
            now = time.perf_counter()
            seen.longest_s = max(seen.longest_s, now - woke_at - TICK_S)
            woke_at = now

    thread = threading.Thread(target=watch, args=(time.perf_counter(),), daemon=True)
    thread.start()
    try:
        yield seen
    finally:
        ended.set()
        thread.join()
