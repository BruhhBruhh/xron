#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# xron container entrypoint.
#
#   1. validate WALLET_ADDR (your 0x mining address)
#   2. build the argon2-gpu CUDA kernel for THIS card on first start, then cache
#   3. launch one miner per visible GPU, streaming to stdout (docker/vast logs)
#
# Env knobs (all optional except WALLET_ADDR):
#   WALLET_ADDR   0x… EVM address that gets credited          (REQUIRED)
#   DRY_RUN       1 = hash but DO NOT submit blocks            (default 0 = live)
#   MINE_SECONDS  run time; 0 = run until the container stops  (default 0)
#   MODE          scan (C-side keygen, fastest) | gpu          (default gpu)
#   BATCH         GPU batch size                               (default 384)
#   DEPTH         GPU pipeline depth                           (default 3)
#   WORKER_BASE   first --worker id                            (default 0)
#   RIG_AGGREGATE 1 = multi-GPU box logs as ONE rig cohort     (default 1; 0=per-GPU)
#   XRON_LOG_EVERY  seconds between hashrate heartbeat lines   (default 30)
#   XRON_CACHE    where the compiled kernel is cached          (default /opt/xron/cache)
set -uo pipefail

CORE="${XRON_CORE:-/opt/xron/core}"
CACHE="${XRON_CACHE:-/opt/xron/cache}"
GPUBUILD="$CACHE/xron-gpu"
DRY_RUN="${DRY_RUN:-0}"
MINE_SECONDS="${MINE_SECONDS:-0}"
MODE="${MODE:-gpu}"
BATCH="${BATCH:-384}"
DEPTH="${DEPTH:-3}"
WORKER_BASE="${WORKER_BASE:-0}"

log(){ echo "[$(date -u +%H:%M:%S)] xron: $*"; }
die(){ echo "ERROR: $*" >&2; exit 1; }

# --- 1. validate the mining address -----------------------------------------
ADDR="${WALLET_ADDR:-}"
[ -n "$ADDR" ] || die "set WALLET_ADDR=0xYourAddress (the address that gets credited)."
if ! printf '%s' "$ADDR" | grep -qiE '^0x[0-9a-f]{40}$'; then
  die "WALLET_ADDR '$ADDR' is not a valid 0x address (0x + 40 hex chars)."
fi

# --- GPU present? ------------------------------------------------------------
command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found — run with '--gpus all' (Docker) or on a GPU host."
N=$(nvidia-smi -L 2>/dev/null | wc -l | tr -d ' ')
[ "${N:-0}" -ge 1 ] || die "no GPUs detected. On Docker pass '--gpus all'; on a cloud rig pick a GPU instance."
log "$N GPU(s): $(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | paste -sd', ' -)"

# --- 2. build (or reuse) the CUDA kernel for THIS card -----------------------
mkdir -p "$CACHE"
HASH_BIN="$CACHE/xron_hash"
MINE_BIN="$CACHE/xron_mine"
if [ -x "$HASH_BIN" ] && [ -x "$MINE_BIN" ]; then
  log "using cached kernel in $CACHE (delete it to force a rebuild)"
else
  log "first start: compiling the argon2-gpu kernel for this card (a few minutes)…"
  bash "$CORE/gpu/build_rig.sh" "$GPUBUILD" 2>&1 | sed -u 's/^/  build_rig: /'
  bash "$CORE/gpu/compile_glue.sh" "$GPUBUILD/argon2-gpu" "$CORE/gpu" 2>&1 | sed -u 's/^/  glue: /'
  [ -x "$GPUBUILD/argon2-gpu/xron_hash" ] || die "GPU build failed — see the build log above."
  cp "$GPUBUILD/argon2-gpu/xron_hash" "$HASH_BIN"
  cp "$GPUBUILD/argon2-gpu/xron_mine" "$MINE_BIN"
  log "kernel built and cached: $HASH_BIN"
fi

# --- 3. launch one miner per GPU, streamed to stdout -------------------------
EXEC="--execute"; MODELABEL="LIVE (submitting to /verify)"
if [ "$DRY_RUN" = "1" ]; then EXEC=""; MODELABEL="DRY-RUN (no submit)"; fi
SECONDS_ARG="--seconds $MINE_SECONDS"   # 0 = run until stopped

case "$MODE" in
  scan) ENGINE="--scan --mine-exe $MINE_BIN" ;;
  gpu)  ENGINE="--gpu --xron-hash $HASH_BIN" ;;
  *)    die "MODE must be 'scan' or 'gpu' (got '$MODE')." ;;
esac

log "mining to $ADDR — $MODELABEL — mode=$MODE batch=$BATCH depth=$DEPTH runtime=$([ "$MINE_SECONDS" = 0 ] && echo 'until stopped' || echo "${MINE_SECONDS}s")"
cd "$CORE"

# Stop children cleanly when the container is stopped.
pids=()
AGG=""
cleanup(){ log "stopping…"; for p in "${pids[@]:-}" ${AGG:+$AGG}; do kill "$p" 2>/dev/null || true; done; }
trap cleanup TERM INT

run_one(){ # $1 = gpu index -> emits "[gpu i] …" lines
  local i="$1" w=$((WORKER_BASE + $1))
  CUDA_VISIBLE_DEVICES="$i" python3 -m xron_core \
    --account "$ADDR" $ENGINE --batch "$BATCH" --depth "$DEPTH" \
    --worker "$w" $SECONDS_ARG $EXEC 2>&1 | sed -u "s/^/[gpu $i] /"
}

# Multi-GPU rig: roll all N per-card streams into ONE rig cohort view (summed
# hashrate + combined block tally) via rig_log.py, so the box reads as a single
# miner instead of N scattered [gpu i] streams. Each worker writes to a FIFO the
# aggregator reads. Set RIG_AGGREGATE=0 to keep the raw per-GPU lines.
USE_AGG=0
if [ "$N" -gt 1 ] && [ "${RIG_AGGREGATE:-1}" = "1" ]; then
  FIFO="$(mktemp -u /tmp/xron-rig.XXXXXX)"
  if mkfifo "$FIFO" 2>/dev/null; then USE_AGG=1; else log "rig aggregate unavailable; per-GPU lines"; fi
fi

if [ "$USE_AGG" = "1" ]; then
  log "rolling $N GPUs into one rig cohort (set RIG_AGGREGATE=0 for per-GPU lines)"
  python3 "$CORE/gpu/rig_log.py" --gpus "$N" --every "${XRON_LOG_EVERY:-30}" < "$FIFO" &
  AGG=$!
  exec 3>"$FIFO"            # hold the FIFO open so one worker restarting isn't EOF
  for i in $(seq 0 $((N-1))); do
    run_one "$i" >"$FIFO" &
    pids+=($!)
  done
  wait "${pids[@]}"
  exec 3>&-                 # last writer closes -> aggregator drains and exits
  wait "$AGG" 2>/dev/null || true
  rm -f "$FIFO"
elif [ "$N" -eq 1 ]; then
  run_one 0 &
  pids+=($!)
  wait
else
  for i in $(seq 0 $((N-1))); do
    run_one "$i" &
    pids+=($!)
  done
  wait
fi
