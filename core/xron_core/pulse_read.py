# SPDX-License-Identifier: MIT
"""Read the rigID pulse feed — XRON thesis §4 / §11 ("read the pulse").

Reads the signed JSONL pulse feed the miner emits (pulse.py), VERIFIES each
pulse's ed25519 signature against its rigID, drops stale/replayed nonces
(monotonic per rig), and prints live per-rig and per-0x (fleet) telemetry:
current H/s, attempts, blocks, last-seen. This is the exact aggregation the
monitor site will do against on-chain XRN mint events once the X1 program is
live — proven here against the local feed before any token exists.

Run:  python3 -I -m xron_core.pulse_read [--sink PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import rigid


def read(path: str):
    rigs: dict[str, dict] = {}
    last_nonce: dict[str, int] = {}
    valid = 0
    rejected = 0
    with open(path) as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
                rid, sig, nonce, work = rec["rigID"], rec["sig"], rec["nonce"], rec["work"]
            except Exception:
                rejected += 1
                continue
            # verify the rig's ed25519 signature over the canonical message
            if not rigid.verify(rid, rigid.submission_message(work, int(rec.get("D", 0)), nonce), bytes.fromhex(sig)):
                rejected += 1
                continue
            # monotonic-nonce replay guard (same rule the on-chain program uses)
            if nonce <= last_nonce.get(rid, -1):
                rejected += 1
                continue
            last_nonce[rid] = nonce
            valid += 1
            r = rigs.setdefault(rid, {"owner": rec.get("owner"), "beats": 0, "blocks": 0,
                                      "attempts": 0, "hps": 0.0, "last": 0.0})
            r["owner"] = rec.get("owner") or r["owner"]
            if rec.get("kind") == "beat":
                r["beats"] += 1
                r["hps"] = rec.get("hps", r["hps"])
            elif rec.get("kind") == "block":
                r["blocks"] += 1
            r["attempts"] = max(r["attempts"], int(rec.get("attempts", 0)))
            r["last"] = max(r["last"], float(rec.get("t", 0.0)))
    return rigs, valid, rejected


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="xron_core.pulse_read", description="read the rigID pulse feed")
    ap.add_argument("--sink", default=os.path.join(
        os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron")), "pulse.jsonl"))
    args = ap.parse_args(argv)

    if not os.path.exists(args.sink):
        print(f"no pulse feed at {args.sink}", file=sys.stderr)
        return 1

    rigs, valid, rejected = read(args.sink)
    now = time.time()
    print(f"pulse feed: {args.sink}  ({valid} valid pulses, {rejected} rejected)")
    print("--- live per-rig ---")
    fleet: dict[str, dict] = {}
    for rid, r in sorted(rigs.items()):
        age = now - r["last"]
        state = "LIVE" if age < 120 else f"stale {int(age)}s"
        print(f"  rig {rid[:12]}…  {r['hps']:,.1f} H/s  beats={r['beats']} "
              f"blocks={r['blocks']} attempts={r['attempts']:,}  "
              f"last-seen {int(age)}s ago  [{state}]  owner={str(r['owner'])[:10]}…")
        o = fleet.setdefault(r["owner"], {"rigs": 0, "hps": 0.0, "blocks": 0})
        o["rigs"] += 1
        o["hps"] += r["hps"]
        o["blocks"] += r["blocks"]
    print("--- fleet (per 0x) ---")
    for owner, o in fleet.items():
        print(f"  {owner}  rigs={o['rigs']}  {o['hps']:,.1f} H/s  blocks={o['blocks']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
