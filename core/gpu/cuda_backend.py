# SPDX-License-Identifier: GPL-2.0-or-later
"""CUDA RawBatchFn backend — drives the xron_hash worker as a persistent process.

Two drivers live here, both talking to the same persistent `xron_hash` worker
(which owns the GPU Argon2id kernel). The salt and Argon2 params are bound when
the worker starts (they're constant for a mining run):

  * ``XronHashWorker`` / ``make_cuda_backend`` — the simple *synchronous*
    RawBatchFn: send one batch, block, read it back. This is the reference path
    and what ``check_glue.py`` uses for its byte-for-byte correctness check.

        from xron_core.hasher import GpuHasher
        from gpu.cuda_backend import make_cuda_backend
        backend = make_cuda_backend("/root/xron_hash", salt, params)
        hasher  = GpuHasher(backend, batch=512)

  * ``PipelinedGpuHasher`` — a double-buffered driver that OVERLAPS the
    Python-side work (key generation, pipe I/O, PHC encoding) with GPU compute,
    so the worker's GPU never sits idle waiting on the Python driver. A feeder
    thread keeps the worker's stdin primed with the next batch's keys while the
    GPU is still hashing the current batch; a reader thread drains digests and
    PHC-encodes them. This closes the ~27% "driver stall" gap measured on the
    synchronous path (see results/GLUE_WIRED.md). It is a drop-in
    ``xron_core.hasher.Hasher``.

        from gpu.cuda_backend import PipelinedGpuHasher
        h = PipelinedGpuHasher("/root/xron_hash", salt, params, batch=512)
        batch = h.next_batch()   # list[HashResult], pipelined
        h.close()

The pipeline keeps the clean split intact: the GPL C worker still only hashes;
all protocol logic (keygen + PHC encode + classify) stays in the MIT core — this
module just schedules it so it overlaps the GPU.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from typing import Sequence

_DEBUG = bool(os.environ.get("XRON_DEBUG"))


def _dbg(msg: str) -> None:
    if _DEBUG:
        sys.stderr.write(f"[{time.time():.3f}] {msg}\n")
        sys.stderr.flush()


# --------------------------------------------------------------------------- #
# Synchronous path (reference / correctness)
# --------------------------------------------------------------------------- #
class XronHashWorker:
    def __init__(self, exe: str, salt: bytes, time_cost: int, memory_cost: int,
                 lanes: int, out_len: int) -> None:
        self.out_len = out_len
        self.p = subprocess.Popen(
            [exe, salt.hex(), str(time_cost), str(memory_cost), str(lanes), str(out_len)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def batch(self, keys: Sequence[str]) -> list[bytes]:
        n = len(keys)
        assert self.p.stdin and self.p.stdout
        self.p.stdin.write((f"{n}\n" + "\n".join(keys) + "\n").encode())
        self.p.stdin.flush()
        out: list[bytes] = []
        for _ in range(n):
            line = self.p.stdout.readline().decode().strip()
            out.append(bytes.fromhex(line))
        return out

    def close(self) -> None:
        try:
            if self.p.stdin:
                self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


class XronMineWorker:
    """Driver for the full C miner (`xron_mine`, option 2). The worker does
    keygen + encode + pattern scan itself and emits only a sparse event stream;
    this reads it. No per-hash Python work -> no driver cap.

    Protocol (worker stdout): ``PROG <count>`` and ``HIT <tag> <key> <encoded>``.
    ``events()`` yields ``("prog", n)`` / ``("hit", tag, key, encoded)``.
    """
    def __init__(self, exe: str, salt: bytes, params, batch: int = 512,
                 depth: int = 3, challenge_prefix: str | None = None) -> None:
        # Sovereign/challenge mode: pass the per-epoch key prefix
        # ("XRON1|<challenge>|<rigID>|<account>|") to the worker via env. The worker
        # then does counter keygen (key = sha256(prefix + grind)) instead of random,
        # and emits the grind in each HIT so the verifier can re-derive the key.
        self.sovereign = bool(challenge_prefix)
        env = dict(os.environ)
        if self.sovereign:
            env["XRON_CHALLENGE_PREFIX"] = challenge_prefix  # type: ignore[assignment]
        self.p = subprocess.Popen(
            [exe, salt.hex(), str(params.time_cost), str(params.memory_cost),
             str(params.parallelism), str(params.hash_len), str(batch), str(depth)],
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env,
        )

    def events(self):
        assert self.p.stdout
        for raw in self.p.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("PROG "):
                try:
                    yield ("prog", int(line[5:]))
                except ValueError:
                    pass
            elif line.startswith("HIT "):
                if self.sovereign:
                    # HIT <tag> <grind> <key> <encoded>
                    parts = line.split(" ", 4)
                    if len(parts) == 5:
                        yield ("hit", int(parts[1]), parts[3], parts[4], int(parts[2]))
                else:
                    # HIT <tag> <key> <encoded>
                    parts = line.split(" ", 3)
                    if len(parts) == 4:
                        yield ("hit", int(parts[1]), parts[2], parts[3])

    def close(self) -> None:
        try:
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()
            self.p.wait()       # its GPU memory must be free before a replacement starts


def card_memory_mib() -> int | None:
    """Total memory of the card this process mines on, or None if unknown."""
    card = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0].strip() or "0"
    try:
        out = subprocess.run(
            ["nvidia-smi", "-i", card, "--query-gpu=memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True).stdout
        return int(out.split()[0])
    except Exception:
        return None


def make_cuda_backend(exe: str, salt: bytes, params):
    """Return a RawBatchFn bound to a persistent xron_hash worker."""
    w = XronHashWorker(exe, salt, params.time_cost, params.memory_cost,
                       params.parallelism, params.hash_len)

    def backend(_salt: bytes, _params, keys: Sequence[str]) -> list[bytes]:
        return w.batch(list(keys))

    backend.worker = w  # type: ignore[attr-defined]  # so callers can .close()
    return backend


# --------------------------------------------------------------------------- #
# Pipelined path (throughput)
# --------------------------------------------------------------------------- #
class PipelinedGpuHasher:
    """Double-buffered driver for the xron_hash worker.

    The worker hashes one fixed-size batch at a time (serial on the GPU). The
    only way to approach the kernel ceiling is to guarantee the worker never
    waits on the Python driver: its stdin must already hold the next batch's
    keys when it finishes the current one, and its stdout must be drained
    promptly. We achieve that with two background threads around the worker:

      feeder:  generate_key()*batch  ->  write to worker stdin
      reader:  read batch digests    ->  PHC-encode -> HashResult list

    While the worker's GPU hashes batch N (tens of ms), the feeder is already
    building and shipping batch N+1 and the reader is encoding batch N-1. All of
    that Python/CPU work (and the pipe I/O) thus overlaps GPU compute instead of
    serializing with it. ``depth`` bounds how many batches may be in flight.

    This is a ``xron_core.hasher.Hasher`` (``name``, ``hash_one``, ``hash_batch``)
    plus ``next_batch()``, the natural pipelined API: pull the next completed
    batch of ``HashResult``. Keygen and PHC encoding come from the MIT core, so
    this GPL glue adds no protocol logic — only scheduling.
    """
    name = "gpu-cuda-pipelined"

    def __init__(self, exe: str, salt: bytes, params, batch: int = 512,
                 depth: int = 3, key_fn=None) -> None:
        # Imported here (not at module load) so the GPL glue module stays
        # importable without xron_core on the path; the MIT core owns this logic.
        from xron_core.protocol import generate_key
        from xron_core.encoding import encode_phc
        from xron_core.hasher import HashResult

        self._generate_key = generate_key
        self._encode_phc = encode_phc
        self._HashResult = HashResult
        # Sovereign/challenge mode: if key_fn is given, keys are key_fn(grind) and
        # the grind counter rides on each HashResult so the verifier can re-derive
        # (challenge.py). None -> inherit mode (random generate_key, grind None).
        # Keygen stays Python-side here, so the GPL worker is unchanged.
        self._key_fn = key_fn
        self._grind = 0

        self.salt = salt
        self.params = params
        self.batch = int(batch)
        self.depth = max(2, int(depth))
        self.out_len = params.hash_len

        self.p = subprocess.Popen(
            [exe, salt.hex(), str(params.time_cost), str(params.memory_cost),
             str(params.parallelism), str(params.hash_len)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

        # FIFO of key-lists that have been written to the worker and are awaiting
        # their digests. Bounds how far ahead the feeder may run (back-pressure).
        self._inflight: "queue.Queue[list[str]]" = queue.Queue(maxsize=self.depth)
        # FIFO of completed HashResult batches for the consumer.
        self._done: "queue.Queue[list]" = queue.Queue(maxsize=self.depth)
        self._stop = threading.Event()
        self._err: BaseException | None = None

        self._feeder = threading.Thread(target=self._feed, name="xron-feeder", daemon=True)
        self._reader = threading.Thread(target=self._read, name="xron-reader", daemon=True)
        self._feeder.start()
        self._reader.start()

    # -- threads ------------------------------------------------------------- #
    def _feed(self) -> None:
        try:
            stdin = self.p.stdin
            assert stdin is not None
            n = self.batch
            header = f"{n}\n".encode()
            gen = self._generate_key
            kf = self._key_fn
            i = 0
            while not self._stop.is_set():
                if kf is not None:
                    pairs = []
                    for _ in range(n):
                        g = self._grind
                        self._grind += 1
                        pairs.append((kf(g), g))
                else:
                    pairs = [(gen(), None) for _ in range(n)]
                keys = [k for k, _ in pairs]
                payload = header + ("\n".join(keys) + "\n").encode()
                # Enqueue BEFORE writing so the reader always finds the matching
                # keys by the time the digests come back (FIFO == pipe order).
                # Blocks once `depth` batches are unconsumed — that's the limit.
                _dbg(f"feeder: batch {i} inflight.put (qsize={self._inflight.qsize()})")
                self._inflight.put(pairs)
                if self._stop.is_set():
                    break
                _dbg(f"feeder: batch {i} write {len(payload)}B")
                stdin.write(payload)
                stdin.flush()
                _dbg(f"feeder: batch {i} written+flushed")
                i += 1
        except Exception as e:  # pragma: no cover - worker/pipe teardown
            if not self._stop.is_set():
                self._err = e

    def _read(self) -> None:
        try:
            stdout = self.p.stdout
            assert stdout is not None
            n = self.batch
            encode = self._encode_phc
            HashResult = self._HashResult
            salt, params = self.salt, self.params
            i = 0
            while not self._stop.is_set():
                raws: list[bytes] = []
                for j in range(n):
                    line = stdout.readline()
                    if not line:  # worker closed stdout / exited
                        _dbg(f"reader: batch {i} EOF at line {j}")
                        return
                    raws.append(bytes.fromhex(line.decode().strip()))
                _dbg(f"reader: batch {i} read {n} lines")
                pairs = self._inflight.get()
                results = [HashResult(key=k, encoded=encode(r, salt, params), grind=g)
                           for (k, g), r in zip(pairs, raws)]
                _dbg(f"reader: batch {i} done.put (qsize={self._done.qsize()})")
                self._done.put(results)
                _dbg(f"reader: batch {i} done.put OK")
                i += 1
        except Exception as e:  # pragma: no cover - worker/pipe teardown
            if not self._stop.is_set():
                self._err = e

    # -- consumer API -------------------------------------------------------- #
    def next_batch(self) -> list:
        """Block until the next pipelined batch of HashResults is ready."""
        while True:
            if self._err is not None:
                raise RuntimeError("xron_hash pipeline failed") from self._err
            try:
                return self._done.get(timeout=1.0)
            except queue.Empty:
                if not self._reader.is_alive() and self._done.empty():
                    raise RuntimeError("xron_hash worker exited before producing a batch")

    def hash_batch(self, salt: bytes, params, n: int) -> list:
        """Hasher contract. The pipeline runs at its own fixed `batch`; `n` is
        advisory (mining should consume whole pipelined batches via next_batch)."""
        return self.next_batch()

    def hash_one(self, salt: bytes, params):
        return self.next_batch()[0]

    def close(self) -> None:
        self._stop.set()
        # Drain BOTH queues so a feeder blocked on inflight.put() and a reader
        # blocked on done.put() can wake, see _stop, and exit. (If the consumer
        # stops pulling while the pipeline keeps producing, the reader would
        # otherwise sit on a full _done queue and never drain the worker's
        # stdout, hanging the worker on a full stdout pipe.)
        for q in (self._inflight, self._done):
            try:
                while True:
                    q.get_nowait()
            except Exception:
                pass
        try:
            if self.p.stdin:
                self.p.stdin.close()
        except Exception:
            pass
        try:
            # The worker keeps no state, so don't wait for it to finish a batch
            # nobody will read (it would block on a full stdout pipe).
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()
            self.p.wait()       # its GPU memory must be free before a replacement starts
