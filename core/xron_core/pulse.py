# SPDX-License-Identifier: MIT
"""rigID 'pulse' telemetry for the xron miner — XRON thesis §4 / §11.

The miner emits a signed heartbeat ('beat') every XRON_LOG_EVERY seconds and a
signed 'block' pulse on each accepted XEN11 block, each signed by the rig's
rigID key (rigid.py). Before any on-chain XRN exists, pulses go to a local JSONL
sink so the telemetry read-path ("read the pulse", pulse_read.py) can be proven
end to end. Once the X1 program is live, the same signed payloads become XRN
submissions and the monitor reads on-chain mint events instead of this file.

Opt-in: the miner only emits when run with --rigid (or XRON_RIGID=1). Default
behaviour is unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
import time

from . import rigid


def default_sink() -> str:
    cache = os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron"))
    return os.path.join(cache, "pulse.jsonl")


def _default_nonce_path() -> str:
    cache = os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron"))
    return os.path.join(cache, "rigid", "nonce")


def proof_work_ref(tag: str, encoded: str, epoch: int | None = None) -> str:
    """Canonical on-chain work-ref committing a real accepted block: the block
    kind plus sha256 of its argon2 PHC string. Compact (fits `work_ref: String`)
    and 1:1 with the proof, so the rig's signature over it (submission_message)
    binds this exact proof — not a restated or fabricated one. The §7.2 verifier
    (proof.py) re-derives the same digest from the carried `encoded` and checks
    it against the argon2 re-hash before any XRN mints.

    Sovereign/challenge mode passes `epoch`, so the signature also commits the
    epoch the proof was mined in (challenge.py) — the freshness binding. Inherit
    mode omits it and the work-ref is unchanged (backward compatible)."""
    h = hashlib.sha256(encoded.encode()).hexdigest()
    return f"{tag}:{h}" if epoch is None else f"{tag}:{epoch}:{h}"


class PulseEmitter:
    """Signs and appends rigID pulses to a local JSONL feed."""

    def __init__(self, owner_0x: str, sink_path: str | None = None,
                 every: float | None = None, key_path: str | None = None,
                 payout: str | None = None, nonce_path: str | None = None):
        self.sk = rigid.load_or_create(key_path)
        self.rigid = rigid.rig_id(self.sk)
        self.owner = owner_0x
        # the owner's X1/SVM payout address, needed to print a bindable message
        self.payout = payout or os.environ.get("XRON_PAYOUT")
        self.sink = sink_path or default_sink()
        os.makedirs(os.path.dirname(self.sink), exist_ok=True)
        self.every = (float(os.environ.get("XRON_LOG_EVERY", "30"))
                      if every is None else float(every))
        self._last = 0.0
        # The submission nonce is the ON-CHAIN replay guard: it must be strictly
        # increasing per rig for ALL TIME, across restarts (a per-process counter
        # resets to 0 and every post-restart submit is rejected StaleNonce). Persist
        # it, and floor each new nonce at the wall clock (ms) so even a lost nonce
        # file can't hand out a value the chain has already seen.
        self._nonce_path = nonce_path or _default_nonce_path()
        self._nonce = self._load_nonce()

    def _load_nonce(self) -> int:
        try:
            with open(self._nonce_path) as f:
                return int(f.read().strip() or "0")
        except (OSError, ValueError):
            return 0

    def _next_nonce(self) -> int:
        n = max(self._nonce + 1, int(time.time() * 1000))
        self._nonce = n
        try:
            os.makedirs(os.path.dirname(self._nonce_path), exist_ok=True)
            tmp = self._nonce_path + ".tmp"
            with open(tmp, "w") as f:
                f.write(str(n))
            os.replace(tmp, self._nonce_path)  # atomic
        except OSError:
            pass  # telemetry/persistence best-effort; never kill the hot loop
        return n

    def rig_id(self) -> str:
        return self.rigid

    def binding_request(self, nonce: int | None = None) -> str | None:
        """The one-time message the owner signs with their 0x — or None if no
        payout (XRON_PAYOUT) is set, since the payout is part of the signed
        message and must be the owner's choice, not guessed by the rig."""
        if not self.payout:
            return None
        return rigid.binding_message(self.owner, self.payout, nonce=nonce)

    def _emit(self, kind: str, fields: dict, work: str | None = None) -> dict:
        nonce = self._next_nonce()
        # `beat` pulses are telemetry only (no real proof) and carry a synthetic
        # work-ref; the attester never relays them to mint. `block` pulses pass a
        # proof-committing work-ref (proof_work_ref) and the proof itself.
        work = work or f"{kind}:{fields.get('attempts', 0)}:{nonce}"
        d = int(fields.get("D", 0))
        sig = rigid.sign(self.sk, rigid.submission_message(work, d, nonce))
        rec = {
            "rigID": self.rigid, "owner": self.owner.lower(), "kind": kind,
            "work": work, "nonce": nonce, "sig": sig.hex(), "t": time.time(),
            **fields,
        }
        with open(self.sink, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
        return rec

    def beat(self, *, hps: float, attempts: int, difficulty: int, force: bool = False):
        """Heartbeat pulse, throttled to `every` seconds (the live H/s signal).
        Telemetry only — carries no proof and never mints XRN."""
        now = time.monotonic()
        if not force and (now - self._last) < self.every:
            return None
        self._last = now
        return self._emit("beat", {"hps": round(float(hps), 2), "attempts": int(attempts),
                                   "D": int(difficulty)})

    def block(self, tag: str, *, attempts: int, difficulty: int,
              encoded: str | None = None, key: str | None = None,
              account: str | None = None, epoch: int | None = None,
              grind: int | None = None):
        """Block pulse, emitted on each accepted XEN11 block.

        When the real argon2 proof is supplied (`encoded` = the PHC string,
        `key` = its password, `account` = the 0x salt) the pulse commits that
        proof: `work` is proof_work_ref(tag, encoded) and the proof rides in the
        record so the §7.2 verifier (proof.py) can re-run argon2 and confirm the
        block is genuine XENBLOCKS PoW before the attester relays a mint. This is
        the "mint from the xen8 proof" binding — the rig's signature is over the
        proof's digest, so neither the rig nor the attester can swap in fake work.
        `account` must equal the rig owner's 0x (the salt that produced the hash),
        tying the proof to the owner who gets paid."""
        fields = {"tag": tag, "attempts": int(attempts), "D": int(difficulty)}
        if epoch is not None:
            fields["epoch"] = int(epoch)
            if grind is not None:
                fields["grind"] = int(grind)
        work = None
        if encoded is not None:
            fields["encoded"] = encoded
            if key is not None:
                fields["key"] = key
            if account is not None:
                fields["account"] = account.lower()
            work = proof_work_ref(tag, encoded, epoch)
        return self._emit("block", fields, work=work)
