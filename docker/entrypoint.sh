#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# xron container entrypoint.
#
#   1. validate WALLET_ADDR (your 0x mining address)
#   2. build the argon2-gpu CUDA kernel for THIS card on first start, then cache
#   3. (SOLPOW rigid mode) materialize a persistent rigID + print the one-time
#      binding message the owner signs to claim the rig's XRN/SOLPOW
#   4. launch one miner per visible GPU, streaming to stdout (docker/vast logs)
#   5. (SOLPOW rigid mode) ship signed block pulses out to the attester
#
# Env knobs (all optional except WALLET_ADDR):
#   WALLET_ADDR   0x… EVM address that gets credited          (REQUIRED)
#   DRY_RUN       1 = hash but DO NOT submit XNM blocks        (default 0 — always submits; set 1 for SOLPOW-only)
#   MINE_SECONDS  run time; 0 = run until the container stops  (default 0)
#   MODE          scan (C-side keygen, fastest) | gpu          (default gpu)
#   BATCH         GPU batch size                               (default 384)
#   DEPTH         GPU pipeline depth                           (default 3)
#   WORKER_BASE   first --worker id                            (default 0)
#   RIG_AGGREGATE 1 = multi-GPU box logs as ONE rig cohort     (default 1; 0=per-GPU)
#   XRON_LOG_EVERY  seconds between hashrate heartbeat lines   (default 30)
#   XRON_CACHE    where the compiled kernel + rigID are cached (default /opt/xron/cache)
#
#   --- SOLPOW rigid mode (XRN on X1) -----------------------------------------
#   XRON_RIGID    1 = emit signed rigID pulses for SOLPOW      (default 0 = plain XNM)
#   XRON_PAYOUT   your X1/SVM address SOLPOW is minted to      (REQUIRED if rigid)
#   ATTESTER_URL  POST each block pulse here (push model)      (optional)
#   PULSE_PORT    serve the pulse feed read-only on this port  (optional; pull model)
#   BIND_NONCE    pin the binding nonce (default: persisted)   (optional)
#
# In rigid mode the rig makes its own ed25519 key (the rigID); the private half
# never leaves the box, and WALLET_ADDR / XRON_PAYOUT are PUBLIC addresses only.
# Nothing here can move funds — the owner authorizes payout by signing the
# printed binding message with their 0x wallet on a TRUSTED machine (not here).
set -uo pipefail

CORE="${XRON_CORE:-/opt/xron/core}"
CACHE="${XRON_CACHE:-/opt/xron/cache}"
GPUBUILD="$CACHE/xron-gpu"
MINE_SECONDS="${MINE_SECONDS:-0}"
MODE="${MODE:-gpu}"
BATCH="${BATCH:-384}"
DEPTH="${DEPTH:-3}"
WORKER_BASE="${WORKER_BASE:-0}"
RIGID="${XRON_RIGID:-0}"
PAYOUT="${XRON_PAYOUT:-}"
# XNM /verify submission: LIVE by default, rigid or not. An XNM miner who points
# rigs at xron keeps every block on the XENBLOCKS leaderboard AND mints SOLPOW
# from the same work — switching costs them nothing. Opt out with DRY_RUN=1 only
# if you deliberately want SOLPOW-only and no XNM credit.
DRY_RUN="${DRY_RUN:-0}"
FEED="$CACHE/pulse.jsonl"
export FEED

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

# --- 3. SOLPOW rigid identity + one-time binding message ---------------------
# All workers share $XRON_CACHE, so they share ONE persistent rigID (rigid/rig.key)
# and write to ONE pulse feed — the whole box reads as a single rig.
RIGID_ARGS=""
if [ "$RIGID" = "1" ]; then
  [ -n "$PAYOUT" ] || die "rigid mode (XRON_RIGID=1) needs XRON_PAYOUT=<your X1/SVM payout address>."
  mkdir -p "$CACHE/rigid"
  NONCE_FILE="$CACHE/rigid/bind.nonce"
  if [ -n "${BIND_NONCE:-}" ]; then NONCE="$BIND_NONCE"; echo "$NONCE" > "$NONCE_FILE"
  elif [ -s "$NONCE_FILE" ]; then NONCE="$(cat "$NONCE_FILE")"
  else NONCE="$(date -u +%s)"; echo "$NONCE" > "$NONCE_FILE"; fi
  log "SOLPOW rigid mode ON — owner $ADDR  payout $PAYOUT"
  echo "══════════════════════════════════════════════════════════════════════"
  echo "  CLAIM THIS RIG — sign the message below EXACTLY with the $ADDR"
  echo "  wallet on a TRUSTED machine (never here), then register it on X1:"
  echo "  ----------------------------------------------------------------------"
  ( cd "$CORE" && python3 -m xron_core.rigid --owner "$ADDR" --payout "$PAYOUT" --nonce "$NONCE" ) 2>&1 | sed 's/^/  /'
  echo "══════════════════════════════════════════════════════════════════════"
  RIGID_ARGS="--rigid"
  export XRON_RIGID=1 XRON_PAYOUT="$PAYOUT"
fi

# --- 4. launch one miner per GPU, streamed to stdout -------------------------
EXEC="--execute"; MODELABEL="LIVE (submitting XNM to /verify)"
if [ "$DRY_RUN" = "1" ]; then EXEC=""; MODELABEL="no XNM submit"; fi
[ "$RIGID" = "1" ] && MODELABEL="SOLPOW rigid${EXEC:+ + XNM submit}"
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
AGG=""; SHIP=""; SERVE=""
cleanup(){ log "stopping…"; for p in "${pids[@]:-}" ${AGG:+$AGG} ${SHIP:+$SHIP} ${SERVE:+$SERVE}; do kill "$p" 2>/dev/null || true; done; }
trap cleanup TERM INT

# --- 5. ship signed block pulses out to the attester (rigid only) ------------
# Push model: POST each block pulse to ATTESTER_URL. Pull model: serve the feed
# read-only on PULSE_PORT (map it on vast) so a trusted attester can poll it.
# Only the pulse feed is exposed — never the rig key or the rest of the cache.
if [ "$RIGID" = "1" ]; then
  touch "$FEED"
  if [ -n "${ATTESTER_URL:-}" ]; then
    log "shipping block pulses -> $ATTESTER_URL (push)"
    ( tail -n +1 -F "$FEED" 2>/dev/null | while IFS= read -r line; do
        case "$line" in
          *'"kind": "block"'*|*'"kind":"block"'*)
            curl -fsS -X POST -H 'Content-Type: application/json' \
                 --data-binary "$line" "$ATTESTER_URL" >/dev/null 2>&1 \
              && log "shipped a block pulse to the attester" ;;
        esac
      done ) &
    SHIP=$!
  fi
  if [ -n "${PULSE_PORT:-}" ]; then
    log "serving pulse feed read-only on :$PULSE_PORT (pull) — map this port on vast"
    python3 -c '
import http.server, os
F = os.environ["FEED"]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            d = open(F, "rb").read()
        except OSError:
            d = b""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)
    def log_message(self, *a):
        pass
http.server.HTTPServer(("0.0.0.0", int(os.environ["PULSE_PORT"])), H).serve_forever()
' &
    SERVE=$!
  fi
fi

run_one(){ # $1 = gpu index -> emits "[gpu i] …" lines
  local i="$1" w=$((WORKER_BASE + $1))
  CUDA_VISIBLE_DEVICES="$i" python3 -m xron_core \
    --account "$ADDR" $ENGINE --batch "$BATCH" --depth "$DEPTH" \
    --worker "$w" $SECONDS_ARG $EXEC $RIGID_ARGS 2>&1 | sed -u "s/^/[gpu $i] /"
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
