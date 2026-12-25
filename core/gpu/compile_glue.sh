#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Build the GPU workers by adding them to argon2-gpu's OWN CMake, so they link
# EXACTLY like their working binaries. (A hand-rolled `nvcc ... -lcudart` link
# compiles fine but then enumerates 0 CUDA devices at runtime — the toolchain
# linkage from cuda_add_* matters.) Run ON the rig after build_rig.sh.
#   usage: compile_glue.sh [argon2-gpu-dir] [gpu-src-dir]
# Builds:
#   xron_hash  — digest worker (Python driver encodes/scans; keeps check_glue 64/64)
#   xron_mine  — full miner (C-side keygen+encode+scan, option 2; emits only hits)
set -euo pipefail
B="${1:-/root/xron-gpu/argon2-gpu}"
SRCDIR="${2:-/root/core/gpu}"

# sources into argon2-gpu's src/ (xron_mine.cpp includes xron_scan.h from here)
cp "$SRCDIR/xron_hash.cpp" "$B/src/xron_hash.cpp"
cp "$SRCDIR/xron_mine.cpp" "$B/src/xron_mine.cpp"
cp "$SRCDIR/xron_scan.h"   "$B/src/xron_scan.h"

grep -q "add_executable(xron_hash" "$B/CMakeLists.txt" || cat >> "$B/CMakeLists.txt" <<'EOF'

add_executable(xron_hash src/xron_hash.cpp)
target_link_libraries(xron_hash argon2-cuda argon2-gpu-common)
EOF
grep -q "add_executable(xron_mine" "$B/CMakeLists.txt" || cat >> "$B/CMakeLists.txt" <<'EOF'

add_executable(xron_mine src/xron_mine.cpp)
target_link_libraries(xron_mine argon2-cuda argon2-gpu-common)
EOF

cd "$B" && cmake . >/dev/null
make xron_hash xron_mine 2>&1 | tail -6
echo "built $B/xron_hash and $B/xron_mine"
