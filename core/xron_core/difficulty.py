# SPDX-License-Identifier: MIT
"""Live difficulty client. The value IS the Argon2 memory_cost the server enforces.

Always track this; a hashrate measured at a stale difficulty is meaningless
(memory-hard: lower memory_cost = far faster). Live value was 10000 (2026-12).
"""
from __future__ import annotations

import json
import threading
import urllib.request
from typing import Callable

DIFFICULTY_URL = "http://xenblocks.io/difficulty"


def fetch_difficulty(url: str = DIFFICULTY_URL, timeout: int = 10,
                     fallback: int | None = None) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return int(json.loads(r.read())["difficulty"])
    except Exception:
        if fallback is not None:
            return fallback
        raise


class DifficultyWatch:
    """Polls live difficulty so a running rig can follow it.

    A rise applies at once: the server refuses blocks mined below the current
    difficulty. A drop needs two readings in a row, because blocks mined above
    the current difficulty still count and restarting the GPU worker costs a few
    seconds, so a one-off low reading isn't worth chasing. Failed polls keep the
    last known value.
    """

    def __init__(self, start: int, fetch: Callable[[], int] = fetch_difficulty,
                 every: float = 10.0) -> None:
        self.current = int(start)
        self._fetch, self._every = fetch, max(1.0, float(every))
        self._lower_seen = False
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def poll(self) -> int:
        """Read the server now and return its raw answer. Raises if it's down."""
        v = int(self._fetch())
        if v <= 0:
            raise ValueError(f"bad difficulty {v}")
        with self._lock:
            if v > self.current or (v < self.current and self._lower_seen):
                self.current, self._lower_seen = v, False
            else:
                self._lower_seen = v < self.current
        return v

    def start(self) -> None:
        threading.Thread(target=self._loop, name="xron-difficulty", daemon=True).start()

    def _loop(self) -> None:
        while not self._stop.wait(self._every):
            try:
                self.poll()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
