# SPDX-License-Identifier: MIT
"""XENBLOCKS (XNM) protocol — pure, dependency-light, clean-room reference.

No GPU, no network here — just the rules, so they are easy to read and test.

Reference behaviour (github.com/jacklevin74/xenminer, miner.py + node_verify.py):
  hash  = argon2id(password=key, salt=account_bytes); the PHC-ENCODED string is
          what gets pattern-matched (e.g. "$argon2id$v=19$m=...$<b64salt>$<b64hash>").
  key   = sha256(<random 1..128 chars>).hexdigest()            -> 64 lowercase hex
  salt  = bytes.fromhex(account[2:])                            -> 20 bytes (0x addr)
  params: version=19, time_cost=1, parallelism=1, hash_len=64,
          memory_cost = the live network "difficulty" (GET /difficulty).
  normal block : "XEN11" appears in encoded[-87:]
  superblock   : >= 50 uppercase letters in encoded.split("$")[-1]  (the hash seg)
  XUNI         : regex r"XUNI[0-9]" anywhere, only when the local minute is in
                 {0..4, 55..59} (the :55–:05 window).
"""
from __future__ import annotations

import datetime
import hashlib
import random
import re
import string
from dataclasses import dataclass

ARGON2_VERSION = 19
HASH_LEN = 64
DEFAULT_TIME_COST = 1
DEFAULT_PARALLELISM = 1

NORMAL_TARGET = "XEN11"
XUNI_RE = re.compile(r"XUNI[0-9]")
SUPERBLOCK_MIN_UPPERCASE = 50
# For hash_len=64 the encoded string ends with "$" + an 86-char base64 segment.
TAIL_LEN = 87

_KEY_ALPHABET = string.ascii_letters + string.digits + string.punctuation


@dataclass(frozen=True)
class Argon2Params:
    """The Argon2id parameters for one hashing attempt.

    memory_cost is the live network difficulty; everything else is fixed by the
    protocol. Keeping this in one object is what lets the CPU reference hasher and
    a future GPU kernel share an identical contract.
    """
    memory_cost: int
    time_cost: int = DEFAULT_TIME_COST
    parallelism: int = DEFAULT_PARALLELISM
    hash_len: int = HASH_LEN
    version: int = ARGON2_VERSION


def account_to_salt(account: str) -> bytes:
    """0x-prefixed EVM address -> 20 raw salt bytes (the reference salt)."""
    a = account[2:] if account[:2].lower() == "0x" else account
    salt = bytes.fromhex(a)
    if len(salt) != 20:
        raise ValueError(f"account must be 20 bytes (40 hex chars); got {len(salt)}")
    return salt


def generate_key(rng: random.Random | None = None) -> str:
    """The per-attempt 'key' / password: sha256 of 1..128 random chars -> 64 hex.

    Matches the reference. NOTE: the reference uses the non-crypto `random`; a
    production hasher should prefer a CSPRNG, but the *format* is what the server
    verifies, so we keep it identical and allow an injected rng for tests.
    """
    r = rng or random
    raw = "".join(r.choice(_KEY_ALPHABET) for _ in range(r.randrange(1, 129)))
    return hashlib.sha256(raw.encode()).hexdigest()


def challenge_key(challenge: str, rigid_b58: str, account: str, grind: int) -> str:
    """XRON sovereign-mode password (challenge.py). Unlike generate_key (a random
    grind used in inherit mode), this COMMITS the epoch challenge, the rig and the
    owner into the argon2 input — only `grind` varies across attempts. Because the
    challenge is inside the hash, work done before the challenge was published is
    worthless, which is the freshness guarantee. The verifier re-derives this exact
    key from (epoch's challenge, rigID, account, grind) instead of trusting a
    carried key, so it can only accept fresh, rig-bound work."""
    acct = account[2:] if account[:2].lower() == "0x" else account
    return hashlib.sha256(
        f"XRON1|{challenge}|{rigid_b58}|{acct.lower()}|{grind}".encode()
    ).hexdigest()


def hash_segment(encoded: str) -> str:
    """The final '$'-delimited segment of a PHC string (the base64 hash)."""
    return encoded.split("$")[-1]


def is_normal_block(encoded: str) -> bool:
    return NORMAL_TARGET in encoded[-TAIL_LEN:]


def uppercase_count(encoded: str) -> int:
    return sum(1 for ch in hash_segment(encoded) if ch.isupper())


def is_superblock(encoded: str) -> bool:
    return is_normal_block(encoded) and uppercase_count(encoded) >= SUPERBLOCK_MIN_UPPERCASE


def is_xuni_pattern(encoded: str) -> bool:
    return XUNI_RE.search(encoded) is not None


def in_xuni_window(now: datetime.datetime | None = None) -> bool:
    """True in the :55–:05 window (minute 0..4 or 55..59)."""
    minute = (now or datetime.datetime.now()).minute
    return minute < 5 or minute >= 55


def classify(encoded: str, now: datetime.datetime | None = None) -> str | None:
    """What this hash is worth submitting as: 'super' | 'normal' | 'xuni' | None.

    XEN11 wins first (and promotes to 'super' at >=50 uppercase); otherwise a
    XUNI pattern counts only inside the time window.
    """
    if is_normal_block(encoded):
        return "super" if uppercase_count(encoded) >= SUPERBLOCK_MIN_UPPERCASE else "normal"
    if is_xuni_pattern(encoded) and in_xuni_window(now):
        return "xuni"
    return None
