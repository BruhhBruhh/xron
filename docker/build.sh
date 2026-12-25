#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Build the xron image from the repo root (where core/ lives).
#   bash docker/build.sh [tag]        # default tag: xron:latest
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${1:-xron:latest}"
cd "$ROOT"
echo "building $TAG from $ROOT …"
docker build -f docker/Dockerfile -t "$TAG" .
echo
echo "built $TAG"
echo "run it:  docker run --gpus all -e WALLET_ADDR=0xYourAddress $TAG"
