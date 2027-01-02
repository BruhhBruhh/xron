# SPDX-License-Identifier: MIT
"""Durable outbox: every find is on disk BEFORE the first network attempt.

Without this, a block found while the verify server is down (or answering 5xx)
is printed and lost. Here the mine loop only writes a small file and carries on
hashing; a background thread does the sending and retries until the server gives
a real answer.

Layout, under $XRON_CACHE/outbox (survives a restart if the cache is a volume):

    pending/<id>.json    found, not yet accepted
    rejected/<id>.json   the server said no; kept for inspection, never deleted
    sent.jsonl           one line per accepted find

One file per find, written to a temp name, fsynced and renamed, so a kill at any
point leaves either the whole find or nothing. A multi-GPU box runs one process
per card over the same directory: a file lock elects ONE sender, and if that
process dies another takes over, along with everything still pending.

How the server's answer is read (rules from the reference node_verify.py):

    2xx                         accepted
    no answer / 5xx / other     server trouble: back off, keep everything
    401, memory_cost too low    hold until live difficulty drops to the find's m
    401, XUNI outside window    hold until the next :55-:05 window
    400/401/422, anything else  a verdict: MAX_VERDICTS of those -> rejected/

A find's key is what claims it: the reference server doesn't check that a block
was mined for the account submitting it. So the files are owner-only, and the key
must not be published anywhere (rigID pulse, attester) before on_accepted.

Delivery is at-least-once: if the reply to an accepted block is lost, that block
is sent again. The server sees the same hash, so this can't mint extra work.

    python -m xron_core.outbox          # what is waiting
    python -m xron_core.outbox --send   # send it now, no GPU needed
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from typing import Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from .protocol import in_xuni_window

MAX_VERDICTS = 3          # identical "no" answers before a find is set aside
BACKOFF_MIN = 5.0
BACKOFF_MAX = 300.0
DIFFICULTY_TTL = 60.0     # how often to re-check difficulty while finds are held
POLL = 1.0                # how often the sender looks for other cards' finds

_M_RE = re.compile(r"\$m=(\d+),")
_STALE_RE = re.compile(r"m=\d+|memory_cost|difficulty", re.I)
_WINDOW_RE = re.compile(r"time window", re.I)
_DUP_RE = re.compile(r"already|duplicate", re.I)
_VERDICT_CODES = (400, 401, 409, 422)


def default_dir() -> str:
    cache = os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron"))
    return os.path.join(cache, "outbox")


def find_id(encoded: str) -> str:
    return hashlib.sha256(encoded.encode()).hexdigest()


def memory_cost(encoded: str) -> int:
    m = _M_RE.search(encoded)
    return int(m.group(1)) if m else 0


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class Outbox:
    """`put()` from the mine loop; a daemon thread sends.

    send_fn(rec) -> (http_status, body)    status 0 = no answer
    difficulty_fn() -> int                 may raise; only used for held finds
    on_accepted(rec)                       once the server has the block: publish the
                                           rigID proof, run the send_pow stage
    log(msg)                               one line per event
    """

    def __init__(self, send_fn: Callable[[dict], tuple[int, str]],
                 path: str | None = None,
                 difficulty_fn: Callable[[], int] | None = None,
                 on_accepted: Callable[[dict], None] | None = None,
                 log: Callable[[str], None] = print,
                 clock: Callable[[], float] = time.time,
                 in_window: Callable[[], bool] = in_xuni_window) -> None:
        self.path = path or default_dir()
        self.pending_dir = os.path.join(self.path, "pending")
        self.rejected_dir = os.path.join(self.path, "rejected")
        self._send, self._difficulty = send_fn, difficulty_fn
        self._on_accepted, self._log = on_accepted, log
        self._clock, self._in_window = clock, in_window

        self._mem: dict[str, dict] = {}        # finds the disk refused
        self._mem_lock = threading.Lock()
        self._verdicts: dict[str, int] = {}
        self._retry_at: dict[str, float] = {}
        self._done: set[str] = set()           # finished, but file wouldn't go
        self._floor: int | None = None         # live difficulty, once one is held
        self._floor_at = 0.0
        self._down_until = 0.0
        self._backoff = BACKOFF_MIN
        self._lock_fd: int | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        for d in (self.pending_dir, self.rejected_dir):
            try:
                os.makedirs(d, mode=0o700, exist_ok=True)
            except OSError as e:
                self._log(f"OUTBOX cannot create {d}: {e}")

    # -- mine loop side ------------------------------------------------------ #
    def put(self, encoded: str, key: str, account: str, attempts: int,
            hps: float, worker: int | None = None, tag: str = "normal") -> None:
        """Persist a find. Never raises and never touches the network."""
        fid = find_id(encoded)
        rec = {"id": fid, "tag": tag, "encoded": encoded, "key": key,
               "account": account, "attempts": attempts, "hps": hps,
               "worker": worker, "found_at": self._clock()}
        try:
            self._write(self.pending_dir, rec)
        except OSError as e:
            # Full or read-only disk: still send it, just without the safety net.
            with self._mem_lock:
                self._mem[fid] = rec
            self._log(f"OUTBOX disk write failed ({e}); holding this find in memory")
        self._wake.set()

    def _write(self, folder: str, rec: dict) -> None:
        final = os.path.join(folder, rec["id"] + ".json")
        tmp = f"{final}.{os.getpid()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, final)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(folder)

    # -- state --------------------------------------------------------------- #
    def pending(self) -> list[dict]:
        """Everything unsent on disk, oldest first."""
        out = []
        try:
            names = os.listdir(self.pending_dir)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json"):
                continue
            p = os.path.join(self.pending_dir, name)
            try:
                with open(p) as f:
                    rec = json.load(f)
                if not all(isinstance(rec[k], str)
                           for k in ("id", "tag", "encoded", "key", "account")):
                    raise ValueError("bad field")
                if name != rec["id"] + ".json":
                    raise ValueError("id does not match file name")
                rec["found_at"] = float(rec.get("found_at") or 0)
            except OSError:
                continue            # another process just sent it
            except (ValueError, KeyError, TypeError):
                self._set_aside(p, name)
                continue
            if rec["id"] not in self._done:
                out.append(rec)
        out.sort(key=lambda r: r["found_at"])
        return out

    def _set_aside(self, src: str, name: str) -> None:
        try:
            os.replace(src, os.path.join(self.rejected_dir, name))
            self._log(f"OUTBOX unreadable file moved to rejected/: {name}")
        except OSError:
            pass

    # -- sender side --------------------------------------------------------- #
    def _is_sender(self) -> bool:
        """True if this process holds the box-wide sender lock."""
        if self._lock_fd is not None or fcntl is None:
            return True
        try:
            fd = os.open(os.path.join(self.path, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return True             # no usable disk; sending beats not sending
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:             # filesystem without flock
            os.close(fd)
            return True
        self._lock_fd = fd
        return True

    def _refresh_floor(self) -> None:
        self._floor_at = self._clock()
        if self._difficulty is None:
            return
        try:
            self._floor = int(self._difficulty())
        except Exception:
            pass                    # keep the last known value

    def _ready(self, rec: dict, now: float) -> bool:
        if now < self._retry_at.get(rec["id"], 0.0):
            return False
        if rec["tag"] == "xuni" and not self._in_window():
            return False
        return self._floor is None or memory_cost(rec["encoded"]) >= self._floor

    def _sendable(self) -> bool:
        """Is anything worth waiting for, rather than held or backing off?"""
        now = self._clock()
        if now < self._down_until:
            return False
        with self._mem_lock:
            mem = list(self._mem.values())
        return any(self._ready(r, now) for r in self.pending() + mem)

    def sweep(self) -> int:
        """One pass over everything sendable. Returns how many were accepted."""
        now = self._clock()
        if now < self._down_until:
            return 0
        recs = self.pending() if self._is_sender() else []
        with self._mem_lock:
            recs += list(self._mem.values())
        if not recs:
            return 0
        if self._floor is not None and now - self._floor_at >= DIFFICULTY_TTL:
            self._refresh_floor()
        # XUNI first (its window closes), then supers, then the rest by age.
        rank = {"xuni": 0, "super": 1}
        recs.sort(key=lambda r: (rank.get(r["tag"], 2), r["found_at"]))
        accepted = 0
        for rec in recs:
            if not self._ready(rec, self._clock()):
                continue
            try:
                status, body = self._send(rec)
            except Exception as e:  # a sender bug must not kill the thread
                status, body = 0, f"send error: {e}"
            outcome = self._settle(rec, int(status), str(body))
            if outcome == "down":
                break               # don't hammer a dead server with the rest
            accepted += outcome == "sent"
        return accepted

    def _settle(self, rec: dict, status: int, body: str) -> str:
        fid, coin = rec["id"], {"xuni": "XUNI", "super": "SUPERS"}.get(rec["tag"], "XNM")
        dup = status in _VERDICT_CODES and bool(_DUP_RE.search(body))
        if 200 <= status < 300 or dup:
            self._backoff = BACKOFF_MIN
            self._log(f"{coin} SUBMIT status={status} body={body[:160]}")
            # Before forgetting it: a crash in between repeats this step rather
            # than skipping it. A duplicate counts, since it usually means the
            # reply to our first send was lost.
            if self._on_accepted is not None:
                try:
                    self._on_accepted(rec)
                except Exception as e:
                    self._log(f"OUTBOX post-accept step failed: {e}")
            self._record_sent(rec, status)
            self._forget(rec)
            return "sent"

        if status not in _VERDICT_CODES:
            wait = self._backoff
            self._down_until = self._clock() + wait
            self._backoff = min(self._backoff * 2, BACKOFF_MAX)
            self._log(f"OUTBOX server unavailable (status={status}); "
                      f"{self.count()} find(s) safe on this rig, retry in {wait:.0f}s")
            return "down"

        self._backoff = BACKOFF_MIN
        if rec["tag"] == "xuni" and _WINDOW_RE.search(body):
            # Our clock and the server's disagree about the window's edge.
            self._retry_at[fid] = self._clock() + 60
            return "held"
        if _STALE_RE.search(body):
            self._refresh_floor()
            m = memory_cost(rec["encoded"])
            if self._floor is not None and m < self._floor:
                self._log(f"OUTBOX {coin} held: mined at m={m}, network is at "
                          f"m={self._floor}; will send if difficulty drops back")
            else:
                self._retry_at[fid] = self._clock() + 60
            return "held"

        n = self._verdicts[fid] = self._verdicts.get(fid, 0) + 1
        self._log(f"{coin} SUBMIT status={status} body={body[:160]} "
                  f"(attempt {n}/{MAX_VERDICTS})")
        if n < MAX_VERDICTS:
            self._retry_at[fid] = self._clock() + 10 * n
            return "held"
        try:
            self._write(self.rejected_dir, {**rec, "status": status, "body": body})
        except OSError as e:
            self._log(f"OUTBOX could not save the rejected find: {e}")
        self._forget(rec)
        return "rejected"

    def _record_sent(self, rec: dict, status: int) -> None:
        row = {"id": rec["id"], "tag": rec["tag"], "account": rec["account"],
               "worker": rec.get("worker"), "found_at": rec["found_at"],
               "sent_at": self._clock(), "status": status}
        try:
            with open(os.path.join(self.path, "sent.jsonl"), "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass                    # a log only; the server has the block

    def _forget(self, rec: dict) -> None:
        fid = rec["id"]
        with self._mem_lock:
            self._mem.pop(fid, None)
        try:
            os.unlink(os.path.join(self.pending_dir, fid + ".json"))
        except FileNotFoundError:
            pass
        except OSError:
            self._done.add(fid)     # can't delete it: at least don't resend it
        self._verdicts.pop(fid, None)
        self._retry_at.pop(fid, None)

    def count(self) -> int:
        try:
            n = sum(x.endswith(".json") for x in os.listdir(self.pending_dir))
        except OSError:
            n = 0
        with self._mem_lock:
            return n + len(self._mem)

    # -- thread -------------------------------------------------------------- #
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="xron-outbox", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.sweep()
            except Exception as e:  # never let the sender die quietly
                self._log(f"OUTBOX error: {e}")
            self._wake.wait(POLL)

    def stop(self, drain: float = 0.0) -> None:
        """Give the thread up to `drain` seconds to finish, then stop it.
        Whatever is left stays on disk for the next start."""
        t = self._thread
        if t is not None:
            end = time.monotonic() + drain
            while time.monotonic() < end and self._sendable():
                time.sleep(0.1)
            self._stop.set()
            self._wake.set()
            t.join(timeout=2)
            if t.is_alive():
                return              # mid-request: the lock goes when we exit
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None


def submit_record(rec: dict) -> tuple[int, str]:
    """The live send_fn: POST a saved find to /verify."""
    from .submit import submit_block
    return submit_block(rec["encoded"], rec["key"], rec["account"],
                        rec.get("attempts", 0), rec.get("hps", 0.0), rec.get("worker"))


def main(argv: list[str]) -> int:
    import argparse
    from .difficulty import fetch_difficulty
    ap = argparse.ArgumentParser(prog="xron_core.outbox",
                                 description="Show or send finds saved on this rig")
    ap.add_argument("--dir", default=None, help="outbox folder (default $XRON_CACHE/outbox)")
    ap.add_argument("--send", action="store_true", help="try to send everything once")
    args = ap.parse_args(argv)
    box = Outbox(submit_record, path=args.dir, difficulty_fn=fetch_difficulty)
    if args.send:
        if not box._is_sender():
            print("a running miner is already sending from this outbox")
            return 1
        print(f"accepted {box.sweep()}")
    tags = [r["tag"] for r in box.pending()]
    print(f"waiting: XNM={tags.count('normal')} SUPERS={tags.count('super')} "
          f"XUNI={tags.count('xuni')}  rejected: {len(os.listdir(box.rejected_dir))}")
    box.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
