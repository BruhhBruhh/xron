# SPDX-License-Identifier: MIT
"""Sovereign epoch challenge for XRON proofs (Phase-2 freshness).

The freshness hole in the inherit model: a XENBLOCKS argon2 proof is a STATIC
artifact — nothing in its preimage is time-varying or XRON-controlled, so a proof
found a year ago re-hashes identically today and the verifier can't tell them
apart. The old live-attestation path that would have caught this is gone
(xenminer.mooo.com lastblock feed is dead post-X1).

Fix: XRON issues its own per-EPOCH challenge, derived from an X1 blockhash, and
folds it into the argon2 PASSWORD (protocol.challenge_key). Because the challenge
is inside the hash input, work done before the challenge was published is
worthless — freshness by construction. The challenge comes from X1, which we CAN
read, so it needs nothing from XENBLOCKS.

Determinism: challenge_for(epoch) must return the SAME value for the miner and the
verifier. The anchor is the X1 blockhash at the epoch's start slot — immutable
once finalized — so both sides agree after the fact. Offline/test falls back to a
deterministic per-epoch anchor so the whole path runs without a network.

epoch_secs MUST exceed the expected time-to-find a proof at target difficulty, or
a rig rotates to a new challenge before it ever lands one. 30 min is the default
given XEN11 block rarity (see factory_template.json proof.challenge).
"""
from __future__ import annotations

import bisect
import hashlib
import json
import os
import threading
import time
import urllib.request

from .protocol import challenge_key

CHALLENGE_TAG = "XRON-CHALLENGE-v1"
# Epoch 0 starts here (unix). Keep fixed once tokens are live — it anchors every
# epoch index. 2027-01-01T00:00:00Z.
GENESIS_TS = 1_798_761_600
EPOCH_SECS = 1800          # 30 min — must exceed time-to-find at target difficulty
FRESHNESS_EPOCHS = 2       # accept the current epoch and the one just before it
X1_RPC = "https://rpc.mainnet.x1.xyz"
X1_SLOT_MS = int(os.environ.get("XRON_X1_SLOT_MS", "400"))
# The X1 slot finalized at GENESIS_TS. Set it (here or via XRON_X1_GENESIS_SLOT)
# to PIN each epoch's anchor to its start slot, so every node derives the same
# challenge for an epoch. Left 0 (unknown), we fall back to the latest finalized
# blockhash — fine within one process, but two nodes can briefly disagree on the
# current epoch's anchor until it finalizes.
X1_GENESIS_SLOT = int(os.environ.get("XRON_X1_GENESIS_SLOT", "0"))

_ANCHOR_CACHE: dict[int, str] = {}


def current_epoch(now: float | None = None) -> int:
    """The live epoch index: full EPOCH_SECS windows since GENESIS_TS."""
    t = time.time() if now is None else now
    return max(0, int((t - GENESIS_TS) // EPOCH_SECS))


def epoch_start_ts(epoch: int) -> int:
    return GENESIS_TS + epoch * EPOCH_SECS


def _rpc(method: str, params: list) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": params}).encode()
    req = urllib.request.Request(X1_RPC, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def epoch_start_slot(epoch: int) -> int:
    """The X1 slot at this epoch's start, from the genesis-slot pin (deterministic)."""
    return X1_GENESIS_SLOT + (epoch_start_ts(epoch) - GENESIS_TS) * 1000 // X1_SLOT_MS


def _fetch_x1_anchor(epoch: int) -> str | None:
    """The X1 blockhash that anchors this epoch — the same value on every node.

    With a genesis-slot pin (X1_GENESIS_SLOT set), read the blockhash of the
    epoch's START slot, walking forward over any skipped slots. It's immutable once
    finalized, so miner and verifier agree after the fact. Without the pin, fall
    back to the latest finalized blockhash (cached per epoch in-process). Returns
    None on any failure — the caller then uses a deterministic offline anchor.
    XRON_CHALLENGE_OFFLINE=1 forces that fallback (selftests, offline runs)."""
    if os.environ.get("XRON_CHALLENGE_OFFLINE"):
        return None
    try:
        if X1_GENESIS_SLOT > 0:
            slot = epoch_start_slot(epoch)
            for s in range(slot, slot + 16):       # step past empty slots, bounded
                blk = _rpc("getBlock", [s, {"encoding": "base64",
                           "transactionDetails": "none", "rewards": False,
                           "maxSupportedTransactionVersion": 0}]).get("result")
                if blk and blk.get("blockhash"):
                    return str(blk["blockhash"])
            return None
        val = _rpc("getLatestBlockhash", [{"commitment": "finalized"}])
        return str(val["result"]["value"]["blockhash"])
    except Exception:
        return None


def _anchor(epoch: int) -> str:
    if epoch in _ANCHOR_CACHE:
        return _ANCHOR_CACHE[epoch]
    a = _fetch_x1_anchor(epoch)
    if a is None:
        # Deterministic offline fallback — both sides compute the same value.
        a = "offline:" + hashlib.sha256(f"xron-epoch-{epoch}".encode()).hexdigest()[:32]
    _ANCHOR_CACHE[epoch] = a
    return a


def challenge_for(epoch: int, anchor: str | None = None) -> str:
    """The canonical challenge string for an epoch: H(tag | epoch | x1-anchor).
    Pass `anchor` to pin it explicitly (tests, or a known finalized blockhash)."""
    a = anchor if anchor is not None else _anchor(epoch)
    return hashlib.sha256(f"{CHALLENGE_TAG}|{epoch}|{a}".encode()).hexdigest()


def is_fresh(epoch: int, now: float | None = None) -> bool:
    """True iff `epoch` is the current epoch or within FRESHNESS_EPOCHS of it."""
    age = current_epoch(now) - int(epoch)
    return 0 <= age < FRESHNESS_EPOCHS


class RollingChallenge:
    """Epoch-aware sovereign key source for long runs.

    A run can outlast an epoch (EPOCH_SECS), and a proof found under a stale
    challenge is rejected by the verifier once it ages past FRESHNESS_EPOCHS. So
    the key source must track wall-clock: `key_for(grind)` always derives the
    password under the CURRENT epoch's challenge (re-fetching the X1 anchor when
    the epoch rolls, cached per epoch), instead of pinning one challenge at start.

    Because the grind counter is monotonic, the epoch used for each grind is a
    monotonic step function of grind: we record (grind_at_segment_start -> epoch)
    once per epoch boundary, so a found proof recovers its OWN epoch via
    `epoch_of(grind)` — even if the epoch rolled mid-run and many keys from earlier
    epochs are still in flight (GPU pipeline). Thread-safe: the GPU feeder thread
    calls key_for while the main thread calls epoch_of.
    """

    def __init__(self, rigid_b58: str, account: str) -> None:
        self.rigid = rigid_b58
        self.account = account
        self._acct = (account[2:] if account[:2].lower() == "0x" else account).lower()
        self._lock = threading.Lock()
        self._cache: dict[int, str] = {}   # epoch -> challenge
        self._starts: list[int] = []       # grind at which each epoch segment began
        self._epochs: list[int] = []       # parallel: the epoch for that segment

    def _challenge(self, epoch: int) -> str:
        c = self._cache.get(epoch)
        if c is None:
            c = challenge_for(epoch)
            self._cache[epoch] = c
        return c

    def current(self) -> tuple[int, str]:
        """(epoch, challenge) for the current wall-clock epoch."""
        ep = current_epoch()
        with self._lock:
            return ep, self._challenge(ep)

    def key_for(self, grind: int) -> str:
        """The argon2 password for this grind, under the current epoch. Records the
        epoch boundary so epoch_of(grind) can recover it later. Drop-in KeyFn."""
        ep = current_epoch()
        with self._lock:
            chal = self._challenge(ep)
            if not self._epochs or self._epochs[-1] != ep:
                # grind is monotonic across calls, so _starts stays sorted.
                self._starts.append(grind)
                self._epochs.append(ep)
        return challenge_key(chal, self.rigid, self.account, grind)

    def epoch_of(self, grind: int) -> int:
        """The epoch whose challenge derived this grind's key."""
        with self._lock:
            if not self._starts:
                return current_epoch()
            idx = bisect.bisect_right(self._starts, grind) - 1
            return self._epochs[max(0, idx)]

    def prefix(self, epoch: int | None = None) -> str:
        """The C worker's key prefix for an epoch (--scan). It appends str(grind),
        so this must match challenge_key's preimage byte for byte."""
        ep = current_epoch() if epoch is None else epoch
        with self._lock:
            chal = self._challenge(ep)
        return f"XRON1|{chal}|{self.rigid}|{self._acct}|"
