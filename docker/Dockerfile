# SPDX-License-Identifier: GPL-2.0-or-later
#
# xron-miner — a lean, single-purpose XNM (XENBLOCKS) GPU miner image for
# vast.ai, RunPod, Lambda, and any CUDA cloud. No aggregator, no fleet ops, no
# MCP — just the miner.
#
# The argon2-gpu CUDA kernel is compiled on FIRST container start, targeting the
# exact card you rented (it is arch-specific), then cached. Build the image with:
#
#   docker build -f docker/Dockerfile -t xron-miner .      # from the repo root
#
# Run it (mine to YOUR 0x address):
#
#   docker run --gpus all -e WALLET_ADDR=0xYourAddress xron-miner
#
# See docker/README.md for cloud-by-cloud instructions.

FROM nvidia/cuda:12.8.1-devel-ubuntu22.04

LABEL org.opencontainers.image.title="xron-miner" \
      org.opencontainers.image.description="Single-purpose XNM (XENBLOCKS) GPU miner" \
      org.opencontainers.image.licenses="GPL-2.0-or-later"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    XRON_CACHE=/opt/xron/cache

# Build toolchain for argon2-gpu (cmake/nvcc from the -devel base) + runtime deps.
RUN apt-get update -y && \
    apt-get install -y --no-install-recommends \
        git cmake build-essential curl ca-certificates \
        python3 python3-pip \
        ocl-icd-opencl-dev opencl-headers && \
    pip3 install --no-cache-dir argon2-cffi passlib cryptography && \
    rm -rf /var/lib/apt/lists/*

# --- the miner only: the MIT core (no aggregator/ops/mcp/market/model) + the
#     GPL GPU build sources. Copied file-by-file so the agg layers never ship. ---
WORKDIR /opt/xron/core
COPY core/xron_core/__init__.py   xron_core/__init__.py
COPY core/xron_core/__main__.py   xron_core/__main__.py
COPY core/xron_core/config.py     xron_core/config.py
COPY core/xron_core/encoding.py   xron_core/encoding.py
COPY core/xron_core/hasher.py     xron_core/hasher.py
COPY core/xron_core/miner.py      xron_core/miner.py
COPY core/xron_core/protocol.py   xron_core/protocol.py
COPY core/xron_core/difficulty.py xron_core/difficulty.py
COPY core/xron_core/submit.py     xron_core/submit.py
COPY core/xron_core/outbox.py     xron_core/outbox.py
COPY core/xron_core/display.py    xron_core/display.py
COPY core/xron_core/views.py      xron_core/views.py
COPY core/xron_core/rigid.py      xron_core/rigid.py
COPY core/xron_core/pulse.py      xron_core/pulse.py

# GPU build sources + scripts (GPL-2.0; links argon2-gpu at build time).
COPY core/gpu/build_rig.sh    gpu/build_rig.sh
COPY core/gpu/fetch_argon2.sh gpu/fetch_argon2.sh
COPY core/gpu/compile_glue.sh gpu/compile_glue.sh
COPY core/gpu/cuda_backend.py gpu/cuda_backend.py
COPY core/gpu/check_glue.py   gpu/check_glue.py
COPY core/gpu/rig_log.py      gpu/rig_log.py
COPY core/gpu/xron_hash.cpp   gpu/xron_hash.cpp
COPY core/gpu/xron_mine.cpp   gpu/xron_mine.cpp
COPY core/gpu/xron_scan.h     gpu/xron_scan.h
COPY core/gpu/COPYING         gpu/COPYING
COPY core/LICENSE             /opt/xron/LICENSE

COPY docker/entrypoint.sh /opt/xron/entrypoint.sh
RUN chmod +x /opt/xron/entrypoint.sh gpu/build_rig.sh gpu/fetch_argon2.sh gpu/compile_glue.sh

# Vendor the argon2-gpu source INTO the image at build time, so a rented rig
# NEVER has to reach gitlab at runtime. A blocked/flaky host (gitlab TLS
# "gnutls_handshake() failed") would otherwise brick the GPU build and loop the
# container forever. The arch-specific kernel is still compiled per-card on
# first start — only the network clone is removed from the runtime path.
ENV XRON_ARGON2_VENDOR=/opt/xron/vendor/argon2-gpu
RUN bash gpu/fetch_argon2.sh "$XRON_ARGON2_VENDOR"

# Cache dir for the compiled kernel; mount a volume here to keep it across
# container restarts (otherwise it rebuilds on each fresh container).
RUN mkdir -p /opt/xron/cache
VOLUME /opt/xron/cache

# SOLPOW rigid pull transport: the entrypoint serves the read-only pulse feed on
# this port when PULSE_PORT is set, so the trusted attester box can pull it.
# Declared so cloud hosts (vast.ai) will map it.
EXPOSE 8737

WORKDIR /opt/xron
ENTRYPOINT ["/opt/xron/entrypoint.sh"]
