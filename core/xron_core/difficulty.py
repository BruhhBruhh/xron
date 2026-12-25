# SPDX-License-Identifier: MIT
"""Live difficulty client. The value IS the Argon2 memory_cost the server enforces.

Always track this; a hashrate measured at a stale difficulty is meaningless
(memory-hard: lower memory_cost = far faster). Live value was 10000 (2026-12).
"""
from __future__ import annotations

import json
import urllib.request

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
