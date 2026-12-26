#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Build + validate the argon2-gpu CUDA kernel on a GPU rig.
# Uses argon2-gpu (MIT, Argon2id): a copy baked into the image at build time
# (XRON_ARGON2_VENDOR) if present, otherwise fetched from mirrors with retries.
# No single host (e.g. a gitlab-blocked rig) can brick the build. Run ON the rig:
#   bash build_rig.sh [workdir]
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${1:-/root/xron-gpu}"
VENDOR="${XRON_ARGON2_VENDOR:-/opt/xron/vendor/argon2-gpu}"
MCOST="${XNM_MEMORY_COST:-10000}"   # live difficulty = argon2 memory_cost
mkdir -p "$WORK" && cd "$WORK"

echo "== 1. toolchain =="
nvcc --version 2>/dev/null | tail -2 || { echo "!! no nvcc (CUDA toolkit) in PATH"; }
cmake --version | head -1 || { echo "!! no cmake"; exit 1; }
CAP=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1 | tr -d ' .')
[ -z "$CAP" ] && CAP=86
SM="sm_${CAP}"
echo "GPU compute capability -> arch ${SM}"

echo "== 2. fetch argon2-gpu (MIT) =="
if [ ! -d argon2-gpu ]; then
  if [ -d "$VENDOR" ]; then
    echo "using vendored argon2-gpu baked into the image ($VENDOR) — no network needed"
    cp -a "$VENDOR" argon2-gpu
  else
    echo "no vendored source; fetching argon2-gpu from mirrors (gitlab -> github)…"
    bash "$HERE/fetch_argon2.sh" "$PWD/argon2-gpu" || { echo "!! clone failed"; exit 1; }
  fi
fi
cd argon2-gpu
# A vendored copy already has its submodules populated; this is best-effort and
# offline-safe (won't fail the build if there's no network).
git submodule update --init --recursive 2>/dev/null || true

echo "== 3. patch Kepler sm_30 -> ${SM} (modern nvcc dropped sm_30) =="
# argon2-gpu hard-codes -arch sm_30 in CUDA_NVCC_FLAGS; retarget to this card.
sed -i "s/sm_30/${SM}/g" CMakeLists.txt || true
grep -n "arch" CMakeLists.txt | head -3 || true

echo "== 4. build =="
cmake -DCMAKE_BUILD_TYPE=Release . 2>&1 | tail -8
make -j"$(nproc)" 2>&1 | tail -15
echo "built binaries:"; ls -1 argon2-gpu-bench argon2-gpu-test 2>/dev/null || echo "  (check build output above)"

echo "== 5. correctness on the card (Argon2id via CUDA) =="
./argon2-gpu-test -m cuda 2>&1 | tail -20 || echo "  (test binary flags may differ; try ./argon2-gpu-test --help)"

echo "== 6. throughput bench @ memory_cost=${MCOST} =="
./argon2-gpu-bench --help 2>&1 | head -25 || true
# Best-effort default bench; adjust flags per --help output above.
./argon2-gpu-bench -m cuda -t id -v 13 2>&1 | tail -30 || \
  ./argon2-gpu-bench 2>&1 | tail -30 || echo "  (set bench flags from --help)"

echo "== done. Next: build the C-ABI glue (xron_gpu.cpp) against this lib, then"
echo "   wire xron_core.hasher.cuda_raw_backend to libxron_gpu.so via ctypes. =="
