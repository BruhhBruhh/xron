#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# xron one-line bootstrap — NO Docker, NO registry, NO image to push.
# Turns any stock CUDA box (a vast.ai `nvidia/cuda:*-devel` instance, a Lambda
# node, your own GPU host) into an XNM miner straight from this public repo.
#
#   curl -fsSL https://raw.githubusercontent.com/BruhhBruhh/xron/main/bootstrap.sh \
#     | WALLET_ADDR=0xYourAddress bash
#
# On vast.ai: paste the curl line above as the instance **On-start script** and
# add `WALLET_ADDR=0x...` to the environment. That's the whole setup.
#
# Honors the same knobs as the container: DRY_RUN, MINE_SECONDS, MODE, BATCH, DEPTH.
set -euo pipefail

: "${WALLET_ADDR:?set WALLET_ADDR=0xYourAddress (the address that gets credited)}"
REPO="${XRON_REPO:-https://github.com/BruhhBruhh/xron.git}"
BRANCH="${XRON_BRANCH:-main}"
WORK="${XRON_WORK:-/opt/xron}"

echo "[xron] bootstrap: repo=$REPO work=$WORK"
export DEBIAN_FRONTEND=noninteractive
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y --no-install-recommends \
    git cmake build-essential curl ca-certificates python3 python3-pip
fi
pip3 install --no-cache-dir argon2-cffi passlib

mkdir -p "$WORK"
rm -rf "$WORK/src"
git clone --depth 1 --branch "$BRANCH" "$REPO" "$WORK/src"
chmod +x "$WORK/src/docker/entrypoint.sh" "$WORK/src/core/gpu/"*.sh || true

# Reuse the container entrypoint (builds the CUDA kernel for THIS card, caches
# it, then launches one miner per GPU). XRON_CORE points it at the cloned tree.
export XRON_CORE="$WORK/src/core"
export XRON_CACHE="${XRON_CACHE:-$WORK/cache}"
exec bash "$WORK/src/docker/entrypoint.sh"
