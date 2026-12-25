# SPDX-License-Identifier: GPL-2.0-or-later
"""Verify the GPU glue: (1) raw digests match the CPU reference byte-for-byte,
(2) the wired synchronous path (GpuHasher + make_cuda_backend) measures H/s,
(3) the PIPELINED path (PipelinedGpuHasher) measures H/s and stays correct.
Run ON the rig after compile_glue.sh (needs argon2-cffi + xron_core on path)."""
from __future__ import annotations

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))   # xron_core
sys.path.insert(0, HERE)                        # cuda_backend

from xron_core.protocol import Argon2Params, account_to_salt, generate_key  # noqa: E402
from xron_core.encoding import encode_phc  # noqa: E402
from cuda_backend import make_cuda_backend, PipelinedGpuHasher  # noqa: E402

EXE = os.environ.get("XRON_HASH", "/root/xron_hash")
ADDR = os.environ.get("XRON_ADDR", "0xbdb175e6451A3AAA1CB2d0a2a9Af924AEedEf653")
M = int(os.environ.get("XNM_MEMORY_COST", "10000"))
SECS = float(os.environ.get("XRON_BENCH_SECS", "4"))


def main() -> int:
    salt = account_to_salt(ADDR)
    params = Argon2Params(memory_cost=M)
    backend = make_cuda_backend(EXE, salt, params)

    from argon2.low_level import Type, hash_secret_raw

    def ref_raw(k: str) -> bytes:
        return hash_secret_raw(k.encode(), salt, time_cost=params.time_cost,
                               memory_cost=M, parallelism=params.parallelism,
                               hash_len=params.hash_len, type=Type.ID, version=params.version)

    # (1) correctness vs CPU reference (the required 64/64 cross-check) --------
    keys = [generate_key() for _ in range(64)]
    gpu = backend(salt, params, keys)
    mism = sum(1 for k, g in zip(keys, gpu) if g != ref_raw(k))
    print(f"cross-check vs CPU reference: {len(keys)-mism}/{len(keys)} match "
          f"({'PASS' if mism == 0 else 'FAIL'})")

    # (2) synchronous wired throughput (baseline) ------------------------------
    from xron_core.hasher import GpuHasher
    print("synchronous path (GpuHasher + make_cuda_backend):")
    for b in (512, 768, 1024):  # 1536+ OOMs at m=10000 on 12GB (~10MB/hash)
        h = GpuHasher(backend, batch=b)
        h.hash_batch(salt, params, b)  # warm (sizes the persistent unit)
        t0 = time.time(); total = 0
        while time.time() - t0 < SECS:
            h.hash_batch(salt, params, b); total += b
        dt = time.time() - t0
        print(f"  batch={b:<5} {total/dt:>10,.0f} H/s  ({total} hashes / {dt:.2f}s)")
    backend.worker.close()

    # (3) PIPELINED throughput (double-buffered driver) ------------------------
    # Separate worker per batch size (the worker binds nothing to batch; the
    # pipeline owns a fixed batch). Also re-checks correctness on a live batch.
    print("pipelined path (PipelinedGpuHasher, depth=3) — overlaps keygen/IO/encode:")
    NCHK = 16  # keys cross-checked per batch (the CPU ref at m=10000 is slow)
    pipe_bad = 0
    for b in (512, 768):
        h = PipelinedGpuHasher(EXE, salt, params, batch=b, depth=3)
        for _ in range(3):
            h.next_batch()  # warm + fill the pipeline
        t0 = time.time(); total = 0; last = None
        while time.time() - t0 < SECS:
            last = h.next_batch(); total += len(last)
        dt = time.time() - t0
        h.close()  # stop the pipeline BEFORE the slow CPU cross-check (else the
                   # reader stalls on a full queue and hangs the worker)
        print(f"  batch={b:<5} {total/dt:>10,.0f} H/s  ({total} hashes / {dt:.2f}s)")
        # correctness: a sample of the last pipelined batch must equal the CPU ref
        for r in (last or [])[:NCHK]:
            if r.encoded != encode_phc(ref_raw(r.key), salt, params):
                pipe_bad += 1
    print(f"pipelined correctness (sampled {NCHK}/batch): "
          f"{'PASS' if pipe_bad == 0 else f'FAIL ({pipe_bad})'}")

    return 0 if (mism == 0 and pipe_bad == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
