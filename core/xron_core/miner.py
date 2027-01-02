# SPDX-License-Identifier: MIT
"""The mine loop: hash -> classify -> (optionally) submit, with live stats.

Deliberately tiny. The CPU reference hasher makes this slow but correct; swap in
the GPU hasher (same interface) for speed. Nothing here knows about CUDA.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Callable

from typing import Iterable, Iterator

from .config import MinerConfig
from .difficulty import fetch_difficulty
from .hasher import Argon2CpuHasher, HashResult, Hasher
from .protocol import Argon2Params, account_to_salt, classify, in_xuni_window


@dataclass
class Stats:
    attempts: int = 0
    normal: int = 0
    xuni: int = 0
    superblocks: int = 0
    submitted: int = 0
    t0: float = field(default_factory=time.time)

    @property
    def elapsed(self) -> float:
        return max(time.time() - self.t0, 1e-9)

    @property
    def hashes_per_second(self) -> float:
        return self.attempts / self.elapsed


def fit_batch(batch: int, start_m: int, m: int, vram_mib: int | None = None,
              units: int = 1) -> int:
    """GPU batch size to use at difficulty m; 0 = one hash can't fit.

    Each hash needs m KiB, so the batch that fit at start_m can run out of memory
    after a rise. `batch` is never exceeded. Above start_m, use what fits in 85%
    of the card (`units` buffers of batch*m KiB), or at least the memory already
    proven to work at start_m.
    """
    if m <= start_m:
        return batch
    fits = batch * start_m // m
    if vram_mib:
        fits = max(fits, int(vram_mib * 1024 * 0.85) // (units * m))
    return min(batch, fits)


class Retuner:
    """Owns the GPU worker and rebuilds it when live difficulty moves.

    make(m, batch) -> a worker with .close(). The old one is closed before the
    new one starts, so the two never hold GPU memory together.
    """

    def __init__(self, make: Callable[[int, int], object], current: Callable[[], int],
                 start_m: int, batch: int, vram_mib: int | None = None, units: int = 1,
                 log: Callable[[str], None] = print) -> None:
        self._make, self._current, self._log = make, current, log
        self._start = (batch, start_m)
        self._vram, self._units = vram_mib, units
        self._refused: int | None = None
        self.m, self.batch = start_m, batch
        self.worker = make(start_m, batch)

    def changed(self) -> bool:
        """Follow the live difficulty. True if the worker was replaced."""
        m = self._current()
        if m == self.m or m == self._refused:
            return False
        batch = fit_batch(*self._start, m, self._vram, self._units)
        if batch < 1:
            self._refused = m
            self._log(f"DIFFICULTY {m:,} needs more memory than this card has; "
                      f"staying at {self.m:,}, so blocks are held until it drops")
            return False
        self._refused = None
        self._log(f"DIFFICULTY {self.m:,} -> {m:,}"
                  + (f", batch {self.batch} -> {batch}" if batch != self.batch else ""))
        self.worker.close()
        self.m, self.batch = m, batch
        self.worker = self._make(m, batch)
        return True

    def close(self) -> None:
        self.worker.close()


class LiveHasher(Hasher):
    """A Hasher that follows live difficulty, for mine()."""

    def __init__(self, retuner: Retuner) -> None:
        self._r = retuner

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._r.worker.name

    @property
    def batch(self) -> int:
        return self._r.batch

    def hash_batch(self, salt, params, n):
        self._r.changed()
        return self._r.worker.hash_batch(salt, replace(params, memory_cost=self._r.m), n)

    def hash_one(self, salt, params):
        return self.hash_batch(salt, params, 1)[0]

    def close(self) -> None:
        self._r.close()


def live_events(retuner: Retuner) -> Iterator[tuple]:
    """The scan worker's events across difficulty changes, for scan_mine().
    Each worker counts from zero, so progress is carried over."""
    base = count = 0
    while True:
        replaced = False
        for ev in retuner.worker.events():
            if ev[0] != "prog":
                yield ev
                continue
            count = base + ev[1]
            yield ("prog", count)
            if retuner.changed():
                replaced = True
                break
        if not replaced:
            return              # the worker ended by itself
        base = count


def mine(
    cfg: MinerConfig,
    hasher: Hasher | None = None,
    difficulty: int | None = None,
    max_attempts: int | None = None,
    max_seconds: float | None = None,
    on_found: Callable[[str, HashResult, Stats], None] | None = None,
    tick: Callable[[Stats], None] | None = None,
    tick_every: int = 50,
    submit_fn: Callable[..., tuple[int, str]] | None = None,
    send_pow_fn: Callable[..., tuple[int, str] | None] | None = None,
    batch: int | None = None,
) -> Stats:
    """Run until a stop condition. Returns Stats.

    Batch-driven: each iteration pulls a whole batch of HashResults from the
    hasher and classifies every one. This is what lets a GPU hasher actually
    accelerate mining — the CPU reference hasher (no `batch` attr) falls back to
    one-at-a-time, so behaviour is unchanged for it. The loop size is
    `batch` (or the hasher's own `.batch`, e.g. PipelinedGpuHasher's 512).

    - dry-run (cfg.execute False): never touches the network; use it to measure
      and to prove the pipeline. Real submission is injected via `submit_fn` so
      tests never hit the wire.
    """
    hasher = hasher or Argon2CpuHasher()
    salt = account_to_salt(cfg.account)
    m = difficulty if difficulty is not None else fetch_difficulty(fallback=10000)
    params = Argon2Params(memory_cost=int(m), time_cost=cfg.time_cost,
                          parallelism=cfg.parallelism)
    st = Stats()
    bs = int(batch or getattr(hasher, "batch", 1) or 1)

    def _record(res: HashResult) -> None:
        st.attempts += 1
        tag = classify(res.encoded)
        if tag:
            if tag == "super":
                st.superblocks += 1
            elif tag == "xuni":
                st.xuni += 1
            else:
                st.normal += 1
            if on_found:
                on_found(tag, res, st)
            # All three kinds are credited through POST /verify (one node handler
            # accepts XEN1 and XUNI[0-9]); classify() has already applied the XUNI
            # :55-:05 window, so reaching here with tag=="xuni" means it's in-window.
            if cfg.execute and submit_fn is not None and tag in ("normal", "super", "xuni"):
                status = submit_fn(res.encoded, res.key, cfg.account, st.attempts,
                                   st.hashes_per_second, cfg.worker, tag)
                st.submitted += 1
                # Second stage: after an accepted XEN11 block the node fires the
                # send_pow Merkle attestation of the last sealed block set. Opt-in
                # via send_pow_fn; only on a 200 from /verify, never for XUNI.
                if (send_pow_fn is not None and tag in ("normal", "super")
                        and isinstance(status, tuple) and status[0] == 200):
                    send_pow_fn(res.encoded, res.key, cfg.account)
        if tick and st.attempts % tick_every == 0:
            tick(st)

    while True:
        # Honour max_attempts at hash granularity: never ask the CPU hasher for
        # more than the remaining budget, and trim an oversized GPU batch.
        n = bs if max_attempts is None else min(bs, max_attempts - st.attempts)
        for res in hasher.hash_batch(salt, params, n):
            if max_attempts is not None and st.attempts >= max_attempts:
                break
            _record(res)
        if max_attempts is not None and st.attempts >= max_attempts:
            break
        if max_seconds and st.elapsed >= max_seconds:
            break
    return st


def scan_mine(
    cfg: MinerConfig,
    events: Iterable[tuple],
    difficulty: int | None = None,
    submit_fn=None,
    send_pow_fn=None,
    on_found=None,
    tick=None,
    max_seconds: float | None = None,
    max_blocks: int | None = None,
) -> Stats:
    """Drive the C-side-keygen worker (option 2). It emits a sparse event stream
    (`("prog", count)` / `("hit", tag, key, encoded)`); all per-hash work already
    happened GPU-side, so here we only tally, apply the XUNI time-window gate, and
    submit normal/super/XUNI blocks via /verify (dry-run unless cfg.execute +
    submit_fn). An optional send_pow_fn fires the second-stage Merkle attestation
    after an accepted XEN11 block.

    tag: 1=normal, 2=super, 3=xuni (pattern; XUNI only counts inside :55-:05).
    Stops on max_seconds or max_blocks (normal+super)."""
    st = Stats()
    for ev in events:
        if ev[0] == "prog":
            st.attempts = ev[1]
            if tick:
                tick(st)
            if max_seconds and st.elapsed >= max_seconds:
                break
            continue
        # hit events are ("hit", tag, key, encoded[, grind]); grind is present only
        # in sovereign/challenge mode (the worker's counter keygen, challenge.py).
        tag = ev[1]; key = ev[2]; encoded = ev[3]
        grind = ev[4] if len(ev) > 4 else None
        if tag == 3:
            if not in_xuni_window():        # right pattern, wrong time -> ignore
                continue
            st.xuni += 1; name = "xuni"
        elif tag == 2:
            st.superblocks += 1; name = "super"
        else:
            st.normal += 1; name = "normal"
        res = HashResult(key=key, encoded=encoded, grind=grind)
        if on_found:
            on_found(name, res, st)
        # XUNI already passed in_xuni_window() above; all three go to /verify.
        if cfg.execute and submit_fn is not None and name in ("normal", "super", "xuni"):
            status = submit_fn(res.encoded, res.key, cfg.account, st.attempts,
                               st.hashes_per_second, cfg.worker, name)
            st.submitted += 1
            if (send_pow_fn is not None and name in ("normal", "super")
                    and isinstance(status, tuple) and status[0] == 200):
                send_pow_fn(res.encoded, res.key, cfg.account)
        if max_blocks and (st.normal + st.superblocks) >= max_blocks:
            break
    return st
