# SPDX-License-Identifier: MIT
"""CLI: python -m xron_core --account 0x... [--execute]

Defaults to DRY-RUN (no network). Use --difficulty to run the CPU reference fast
for a smoke test; real mining uses the live difficulty and a GPU hasher.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import display, views
from .config import MinerConfig
from .difficulty import DifficultyWatch, fetch_difficulty
from .outbox import memory_cost
from .miner import LiveHasher, Retuner, Stats, live_events, mine
from .protocol import Argon2Params, account_to_salt


def _env_account() -> str | None:
    for p in (os.path.join(os.path.dirname(__file__), "..", "..", ".env"),):
        if os.path.exists(p):
            for ln in open(p):
                ln = ln.strip()
                if ln.startswith("WALLET_ADDR="):
                    return ln.split("=", 1)[1].strip().strip('"')
    return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="xron_core", description="XNM miner core (reference)")
    ap.add_argument("--account", default=_env_account(), help="0x EVM mining address")
    ap.add_argument("--objective", default="balanced", choices=("fast", "effective", "balanced"))
    ap.add_argument("--difficulty", type=int, default=None, help="override memory_cost (smoke test)")
    ap.add_argument("--seconds", type=float, default=10.0, help="run time (0 = until Ctrl+C)")
    ap.add_argument("--max-attempts", type=int, default=None)
    ap.add_argument("--worker", type=int, default=None)
    ap.add_argument("--gpu", action="store_true",
                    help="use the GPU hasher (PipelinedGpuHasher over xron_hash)")
    ap.add_argument("--xron-hash", default=os.environ.get("XRON_HASH", "/root/xron_hash"),
                    help="path to the compiled xron_hash GPU worker (with --gpu)")
    ap.add_argument("--batch", type=int, default=512, help="GPU batch size (--gpu/--scan)")
    ap.add_argument("--depth", type=int, default=3, help="GPU pipeline depth (with --gpu)")
    ap.add_argument("--scan", action="store_true",
                    help="use the full C miner (xron_mine, option 2 / C-side keygen) — "
                         "keygen+scan GPU-side, no Python driver cap")
    ap.add_argument("--mine-exe", default=os.environ.get("XRON_MINE", "/root/xron_mine"),
                    help="path to the compiled xron_mine worker (with --scan)")
    ap.add_argument("--max-blocks", type=int, default=None,
                    help="stop after this many XEN11 (normal+super) blocks")
    ap.add_argument("--view", default="standard", choices=views.VIEW_NAMES,
                    help="live TTY animation to watch the miner: "
                         + "; ".join(f"{c.name} ({c.desc})" for c in views.VIEW_CLASSES)
                         + " (piped output is always the plain line)")
    ap.add_argument("--list-views", action="store_true",
                    help="list the available live views and exit")
    ap.add_argument("--execute", action="store_true", help="SUBMIT real blocks (off by default)")
    ap.add_argument("--attest", action="store_true",
                    help="also run the second-stage send_pow Merkle attestation after each "
                         "accepted XEN11 block (with --execute; fetches the last-block set, "
                         "needs passlib)")
    ap.add_argument("--rigid", action="store_true",
                    default=os.environ.get("XRON_RIGID", "") == "1",
                    help="emit signed rigID pulses (live telemetry) to "
                         "$XRON_CACHE/pulse.jsonl; opt-in, no effect on mining. "
                         "Read them with `python -m xron_core.pulse_read`. (XRON_RIGID=1)")
    args = ap.parse_args(argv)

    if args.list_views:
        for ln in views.menu_lines(color=sys.stdout.isatty()):
            print(ln)
        return 0

    if not args.account:
        print("error: --account 0x... required (or set WALLET_ADDR in ../.env)", file=sys.stderr)
        return 2

    cfg = MinerConfig(account=args.account, worker=args.worker,
                      objective=args.objective, execute=args.execute)
    m = args.difficulty if args.difficulty is not None else fetch_difficulty(fallback=10000)
    # Follow the network while mining, unless --difficulty pinned a value.
    watch = DifficultyWatch(int(m), every=float(os.environ.get("XRON_DIFFICULTY_POLL", "10")))
    if args.difficulty is None:
        watch.start()

    # rigID live telemetry (thesis §4/§11): opt-in signed "pulse" feed. Before the
    # on-chain XRN program exists these go to a local JSONL sink so the read-path
    # can be proven; later the same signed payloads become on-chain XRN submissions.
    emitter = None
    if args.rigid:
        from .pulse import PulseEmitter
        emitter = PulseEmitter(args.account)
        print(f"rigID: {emitter.rig_id()}", flush=True)
        print(f"  pulse feed: {emitter.sink}", flush=True)
        _req = emitter.binding_request()
        if _req:
            print("  bind once — sign this EXACTLY in your 0x wallet on a trusted machine:",
                  flush=True)
            print("    " + _req.replace("\n", "\n    "), flush=True)
        else:
            print("  to bind this rig, run on a trusted machine (set your X1 payout):",
                  flush=True)
            print(f"    python -m xron_core.rigid --owner {args.account} "
                  f"--payout <your-X1-address>", flush=True)

    # XRN mints from XNM proofs: one pulse per XEN11 block, naming the difficulty
    # it was mined at. The proof contains the key, and whoever has the key can
    # claim the block, so it is published only once the server has credited it.
    def pulse_proof(tag, encoded, key, account, attempts):
        emitter.block(tag, attempts=attempts, difficulty=memory_cost(encoded),
                      encoded=encoded, key=key, account=account)

    def pulse_found(tag, res, st):
        if emitter is None:
            return
        if tag == "xuni":           # telemetry only, carries no proof
            emitter.block(tag, attempts=st.attempts, difficulty=memory_cost(res.encoded))
        elif outbox is None:        # not submitting XNM, so nothing to wait for
            pulse_proof(tag, res.encoded, res.key, args.account, st.attempts)

    # Finds go to disk first; a background thread sends and retries them, so a
    # server outage costs no blocks and a slow reply never stalls hashing.
    # `say` routes its lines through the live view once one is running.
    submit_fn = None
    outbox = None
    say = [lambda msg: print(f"\n  >> {msg}", flush=True)]
    if args.execute:
        from .outbox import Outbox, submit_record

        def on_accepted(rec):
            if rec["tag"] not in ("normal", "super"):
                return
            if emitter is not None:
                pulse_proof(rec["tag"], rec["encoded"], rec["key"], rec["account"],
                            rec.get("attempts", 0))
            if args.attest:
                from .submit import submit_superblock
                res = submit_superblock(rec["encoded"], rec["key"], rec["account"])
                if res is None:
                    say[0]("SEND_POW skipped (no verifiable last-block records)")
                else:
                    say[0](f"SEND_POW status={res[0]} body={res[1][:160]}")

        outbox = Outbox(submit_record, difficulty_fn=watch.poll,
                        on_accepted=on_accepted, log=lambda msg: say[0](msg))
        submit_fn = outbox.put

    # GPU workers bind salt + difficulty when they start, so the Retuner replaces
    # the worker when the network's difficulty moves.
    def retuner(make, units=1, vram_mib=None):
        return Retuner(make, lambda: watch.current, int(m), args.batch, vram_mib=vram_mib,
                       units=units, log=lambda msg: say[0](msg))

    def params_at(difficulty: int) -> Argon2Params:
        return Argon2Params(memory_cost=difficulty, time_cost=cfg.time_cost,
                            parallelism=cfg.parallelism)

    salt = account_to_salt(args.account)
    hasher = None
    if args.gpu:
        if not os.path.exists(args.xron_hash):
            print(f"error: xron_hash worker not found at {args.xron_hash} "
                  f"(build it with core/gpu/compile_glue.sh, or pass --xron-hash)",
                  file=sys.stderr)
            return 2
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gpu"))
        from cuda_backend import PipelinedGpuHasher, card_memory_mib  # noqa: E402
        hasher = LiveHasher(retuner(
            lambda d, batch: PipelinedGpuHasher(args.xron_hash, salt, params_at(d),
                                                batch=batch, depth=args.depth),
            vram_mib=card_memory_mib()))
    elif not args.scan:
        from .hasher import Argon2CpuHasher

        class _Cpu(Argon2CpuHasher):
            def close(self) -> None: ...

        hasher = LiveHasher(retuner(lambda d, batch: _Cpu()))

    hname = "gpu-cuda-scan" if args.scan else (hasher.name if hasher is not None else "cpu-argon2")
    mode = "EXECUTE (submitting)" if args.execute else "dry-run"

    # Fun GUI on a real terminal (color + a live, repainted HUD); plain,
    # greppable lines when piped to a file (what the rig logs, what the fleet
    # dashboard parses). Coins are spelled out either way; block lines are
    # timestamped. See display.py.
    color = sys.stdout.isatty()
    print(display.banner(args.account, int(m), hname, mode, color=color), flush=True)

    # On a terminal: a fixed-fps live view (picked by --view, switchable with its
    # number key) painted from a background thread, so the animation is smooth
    # whatever the hash cadence. Piped to a file: the plain, greppable fmt_tick
    # line the fleet dashboard parses — no threads, no escape codes.
    renderer = None
    if color:
        print(views.hint_line(args.view, color=True), flush=True)
        holder: dict[str, Stats | None] = {"st": None}
        renderer = views.LiveRenderer(lambda: holder["st"], view=args.view, color=True)
        say[0] = lambda msg: renderer.post_event(f"  >> {msg}")

        def tick(st: Stats) -> None:
            holder["st"] = st
            if emitter is not None:
                emitter.beat(hps=st.hashes_per_second, attempts=st.attempts, difficulty=watch.current)

        def on_found(tag: str, res, st: Stats) -> None:
            holder["st"] = st
            pulse_found(tag, res, st)
            renderer.post_event(
                display.fmt_found(tag, st.attempts, res.encoded[-24:], color=True))
    else:
        # Piped / non-TTY (cloud logs: vast, docker, k8s). Line-based log panes
        # can't show a line repainted in place with a carriage return, so emit a
        # plain, greppable hashrate line that is newline-terminated, throttled to
        # one every XRON_LOG_EVERY seconds (default 30) so it reads as a live
        # heartbeat instead of spamming per batch. The first tick prints at once.
        _every = max(0.0, float(os.environ.get("XRON_LOG_EVERY", "30")))
        _last = [0.0]

        def tick(st: Stats) -> None:
            if emitter is not None:
                emitter.beat(hps=st.hashes_per_second, attempts=st.attempts, difficulty=watch.current)
            now = time.monotonic()
            if now - _last[0] < _every:
                return
            _last[0] = now
            sys.stdout.write(
                f"[{display.stamp()}]{display.fmt_tick(st, color=False)}\n")
            sys.stdout.flush()

        def on_found(tag: str, res, st: Stats) -> None:
            pulse_found(tag, res, st)
            sys.stdout.write(
                display.fmt_found(tag, st.attempts, res.encoded[-24:], color=False) + "\n")
            sys.stdout.flush()

    worker = None
    if renderer is not None:
        renderer.start()
    if outbox is not None:
        waiting = outbox.count()
        if waiting:
            say[0](f"OUTBOX {waiting} find(s) saved earlier on this rig, sending")
        outbox.start()
    try:
        if args.scan:
            # Option 2: the C worker does keygen+scan; we just consume hits.
            if not os.path.exists(args.mine_exe):
                print(f"error: xron_mine worker not found at {args.mine_exe} "
                      f"(build with core/gpu/compile_glue.sh)", file=sys.stderr)
                return 2
            sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "gpu"))
            from cuda_backend import XronMineWorker, card_memory_mib  # noqa: E402
            from .miner import scan_mine
            worker = retuner(
                lambda d, batch: XronMineWorker(args.mine_exe, salt, params_at(d),
                                                batch=batch, depth=args.depth),
                units=args.depth, vram_mib=card_memory_mib())
            st = scan_mine(cfg, live_events(worker), difficulty=m, submit_fn=submit_fn,
                           on_found=on_found, tick=tick,
                           max_seconds=(args.seconds or None), max_blocks=args.max_blocks)
        else:
            st = mine(cfg, hasher=hasher, difficulty=m, max_attempts=args.max_attempts,
                      max_seconds=(args.seconds or None), on_found=on_found,
                      tick=tick, submit_fn=submit_fn,
                      batch=(args.batch if args.gpu else None))
    except KeyboardInterrupt:
        if renderer is not None:
            renderer.stop()
        print("\n^C"); return 130
    finally:
        watch.stop()
        if outbox is not None:
            outbox.stop(drain=10.0)
        if renderer is not None:
            renderer.stop()
        if hasher is not None and hasattr(hasher, "close"):
            hasher.close()
        if worker is not None:
            worker.close()
    print("\n" + display.fmt_done(st, color=color))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
