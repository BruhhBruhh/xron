#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Fetch the argon2-gpu CUDA kernel source (MIT, Argon2id) into <dest>.
#
# Used two ways:
#   1. at image BUILD time, to vendor the source INTO the image, so a rented
#      rig never has to reach gitlab at runtime; and
#   2. as a runtime FALLBACK if no vendored copy is baked in.
#
# Tries several mirrors, each a few times, so one flaky or blocked host (e.g.
# gitlab TLS "gnutls_handshake() failed") can't brick the GPU build. Override
# the mirror list with XRON_ARGON2_MIRRORS (space-separated URLs) and the retry
# count with XRON_ARGON2_RETRIES.
set -uo pipefail

DEST="${1:?usage: fetch_argon2.sh <dest-dir>}"
MIRRORS="${XRON_ARGON2_MIRRORS:-https://gitlab.com/omos/argon2-gpu.git https://github.com/WOnder93/argon2-gpu.git}"
ATTEMPTS="${XRON_ARGON2_RETRIES:-3}"

for url in $MIRRORS; do
  n=1
  while [ "$n" -le "$ATTEMPTS" ]; do
    echo "fetch argon2-gpu: $url (attempt $n/$ATTEMPTS)"
    rm -rf "$DEST"
    if git clone --depth 1 --recurse-submodules "$url" "$DEST"; then
      ( cd "$DEST" && git submodule update --init --recursive 2>/dev/null || true )
      echo "fetch argon2-gpu: OK via $url -> $DEST"
      exit 0
    fi
    echo "fetch argon2-gpu: failed ($url, attempt $n/$ATTEMPTS)"
    n=$((n + 1))
    [ "$n" -le "$ATTEMPTS" ] && sleep $((n * 3))
  done
done

echo "fetch argon2-gpu: ALL mirrors failed -> $MIRRORS" >&2
exit 1
