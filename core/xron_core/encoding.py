# SPDX-License-Identifier: MIT
"""PHC encoding — the bridge between a raw GPU hash and the pattern rules.

A GPU kernel (argon2-gpu) returns the RAW argon2id digest bytes. XENBLOCKS,
though, matches patterns on the PHC-ENCODED string (e.g.
"$argon2id$v=19$m=...,t=...,p=...$<b64salt>$<b64hash>"). This module rebuilds
that exact string from (raw_hash, salt, params) so the GPU path scans identically
to the CPU reference. `test_encoding.py` proves it equals argon2-cffi byte-for-byte.

argon2's encoding uses standard Base64 (A-Za-z0-9+/) with NO '=' padding.
"""
from __future__ import annotations

import base64

from .protocol import Argon2Params


def b64_nopad(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def encode_phc(raw_hash: bytes, salt: bytes, params: Argon2Params) -> str:
    """Reconstruct the argon2id PHC string from raw digest + salt + params."""
    return (
        f"$argon2id$v={params.version}$"
        f"m={params.memory_cost},t={params.time_cost},p={params.parallelism}$"
        f"{b64_nopad(salt)}${b64_nopad(raw_hash)}"
    )
