#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Roll N per-GPU xron_core streams up into ONE rig cohort view.

A multi-GPU box runs one `xron_core` process per card (see the entrypoint), so
the raw log is N interleaved `[gpu i] …` streams — N heartbeats, N separate
block tallies. On a 16-GPU rig that hides the rig's real power: sixteen
~17.8k H/s lines instead of the ~284k H/s the box is actually doing.

This reader consumes those per-GPU lines on stdin and emits a single cohort:

  * one `[rig u/N]` heartbeat every --every seconds whose hashrate is the SUM of
    every card's latest H/s and whose XNM/XUNI/SUPERS counts are the rig totals;
  * each block-found rolled up to the running rig tally, not a per-card count;
  * SUBMIT lines passed through (they carry the coin + status);
  * the once-per-card startup banner de-duplicated to a single copy.

It never drops a line it doesn't recognise — unknown lines pass through — so a
format change degrades to "slightly noisier", never to "silent". Pure stdin→
stdout; set RIG_AGGREGATE=0 in the entrypoint to bypass it and get raw per-GPU
lines back.
"""
from __future__ import annotations

import argparse
import re
import sys
import time

# [gpu 3] [2026-12-26 01:28:38]  8814000 attempts  18,036.0 H/s  XNM=0 XUNI=0 SUPERS=0
_HEART = re.compile(
    r"\[gpu (\d+)\].*?([\d,]+)\s+attempts\s+([\d,.]+)\s+H/s\s+"
    r"XNM=(\d+)\s+XUNI=(\d+)\s+SUPERS=(\d+)")
# [gpu 14] [..] ↖ XNM BLOCK after 2,956,152 attempts :: …hash
_BLOCK = re.compile(r"\[gpu (\d+)\].*?\b(XNM|XUNI|SUPERS)\s+BLOCK\b")
# [gpu 0] >> XNM SUBMIT status=200 body=...   (or the pre-coin ">> SUBMIT …")
_SUBMIT = re.compile(r"\[gpu \d+\]\s*>>\s*(.+)$")
_TAG = re.compile(r"^\[gpu \d+\]\s?")

_ICON = {"XNM": "⛏", "XUNI": "✦", "SUPERS": "★"}


def _int(s: str) -> int:
    return int(s.replace(",", ""))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="rig_log")
    ap.add_argument("--gpus", type=int, required=True, help="number of cards in the rig")
    ap.add_argument("--every", type=float, default=30.0, help="rig heartbeat seconds")
    args = ap.parse_args(argv)

    latest: dict[int, tuple[int, float, int, int, int]] = {}
    rig_blocks = {"XNM": 0, "XUNI": 0, "SUPERS": 0}
    seen_banner: set[str] = set()
    last_emit = time.monotonic()

    def emit() -> None:
        if not latest:
            return
        attempts = sum(v[0] for v in latest.values())
        hps = sum(v[1] for v in latest.values())
        xnm = sum(v[2] for v in latest.values())
        xuni = sum(v[3] for v in latest.values())
        sup = sum(v[4] for v in latest.values())
        up = len(latest)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(
            f"[rig {up}/{args.gpus}] [{ts}]  {attempts:,} attempts  "
            f"{hps:,.1f} H/s  XNM={xnm} XUNI={xuni} SUPERS={sup}\n")
        sys.stdout.flush()

    for line in sys.stdin:
        raw = line.rstrip("\n")

        m = _HEART.search(raw)
        if m:
            latest[int(m.group(1))] = (
                _int(m.group(2)), float(m.group(3).replace(",", "")),
                _int(m.group(4)), _int(m.group(5)), _int(m.group(6)))
            now = time.monotonic()
            if now - last_emit >= args.every:
                last_emit = now
                emit()
            continue

        mb = _BLOCK.search(raw)
        if mb:
            coin = mb.group(2)
            rig_blocks[coin] = rig_blocks.get(coin, 0) + 1
            ts = time.strftime("%H:%M:%S")
            sys.stdout.write(
                f"[rig] {_ICON.get(coin, '⛏')} {coin} BLOCK  ·  rig totals "
                f"XNM={rig_blocks['XNM']} XUNI={rig_blocks['XUNI']} "
                f"SUPERS={rig_blocks['SUPERS']}  [{ts}]\n")
            sys.stdout.flush()
            continue

        ms = _SUBMIT.search(raw)
        if ms:
            sys.stdout.write(f"[rig] >> {ms.group(1).strip()}\n")
            sys.stdout.flush()
            continue

        # Banner / hint / spacer: strip the per-GPU tag, drop blanks, and show
        # each distinct line once (the banner is printed by all N workers).
        stripped = _TAG.sub("", raw)
        if not stripped.strip():
            continue
        if stripped in seen_banner:
            continue
        if len(seen_banner) > 200:
            seen_banner.clear()
        seen_banner.add(stripped)
        sys.stdout.write(stripped + "\n")
        sys.stdout.flush()

    emit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
