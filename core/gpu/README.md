# xron GPU hot-path

The memory-hard argon2id kernel — reused, not reinvented. We stand on
**[argon2-gpu](https://gitlab.com/omos/argon2-gpu)** (Ondrej Mosnáček, **MIT**),
which ships a CUDA Argon2**id** backend with exactly our batch shape: one fixed
salt (the miner's 0x address) + per-lane varying passwords, arbitrary 64-byte raw
output, a `ProcessingUnit(batchSize)` API, and an `argon2-gpu-bench` binary.

## What we own vs. reuse
- **Reuse:** the CUDA kernel (raw argon2id digests, in batch).
- **Own (and already proven offline):** key generation, `encode_phc` (reproduces
  argon2's PHC string **byte-for-byte** vs argon2-cffi — see `tests/test_encoding.py`),
  pattern scan (XEN11 / ≥50-uppercase superblock / XUNI window), submission.
- The `GpuHasher` Python path is complete and tested with a CPU-raw stand-in
  backend (`tests/test_gpu_path.py`, 12/12 green). Dropping in the CUDA backend
  swaps *only* the raw-digest step.

## Build + validate on a GPU rig
```bash
bash core/gpu/build_rig.sh            # clone, patch arch, build, test, bench
```
`build_rig.sh` auto-detects the card's compute capability (argon2-gpu hard-codes
Kepler `sm_30`, dropped by modern nvcc) and patches it, builds with CMake, runs
`argon2-gpu-test -m cuda` (correctness on the card), then benches argon2id at the
live memory_cost to get real throughput.

## Binding the kernel into the miner
Two options; `build_rig.sh` builds the stock bench first (guaranteed signal):
1. **C-ABI glue** `xron_gpu.cpp` → `libxron_gpu.so`, loaded by `ctypes`. Exposes
   `xron_argon2id_batch(salt, t, m, lanes, outlen, keys[], n, out[])`. This becomes
   the real `cuda_raw_backend` behind `GpuHasher`.
2. A persistent glue process for the live miner hot loop (avoids per-batch spawn).

## Sovereign (epoch-challenge) mode on GPU
`--sovereign` binds every proof to the current epoch challenge (see
`core/xron_core/challenge.py`) by deriving the argon2 password as
`sha256("XRON1|<challenge>|<rigID>|<account>|<grind>")` instead of a random key.

- **`--gpu` (pipelined path):** keygen stays Python-side (`PipelinedGpuHasher`
  takes a `key_fn`), so the GPL worker is unchanged — **no rebuild needed**. The
  grind counter rides on each `HashResult` so the verifier re-derives the key.
- **`--scan` (C-side keygen, `xron_mine`):** the worker does the challenge keygen
  itself. Pass the prefix via `XRON_CHALLENGE_PREFIX` (the CLI sets this); it
  emits `HIT <tag> <grind> <key> <encoded>`. The SHA-256 + `gen_key_challenge` in
  `xron_scan.h` reproduce `protocol.challenge_key` **byte-for-byte**
  (`test_challenge_key`, off-GPU). This path **requires rebuilding `xron_mine`**
  (`build_rig.sh`) on the rig — an older binary ignores the env and emits the
  4-field HIT, which the sovereign driver drops.

## Auto-tuner (DESIGN.md)
`batch × lanes` is the non-privileged lever (vast denies `nvidia-smi -pl`). Size the
batch to the VRAM budget (6/8/12 GB) and the objective (fast / effective / balanced).
Reference target to beat: woodysoil ~9,850 H/s on an A2000 at difficulty 10000.

## License
This directory links argon2-gpu and is **GPL-2.0-or-later** (`COPYING`). The free
miner is GPL; the proprietary Pro tier must stay a separate networked service that
never links this code. See `../LICENSING.md`.
