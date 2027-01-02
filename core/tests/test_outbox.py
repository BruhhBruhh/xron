# SPDX-License-Identifier: MIT
"""Run from core/:  python3 -m unittest discover tests"""
import json, os, signal, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

CORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, CORE)
from xron_core.outbox import Outbox  # noqa: E402

ACCT = "0x" + "ab" * 20


def enc(n, m=1000):
    return f"$argon2id$v=19$m={m},t=1,p=1$c2FsdA$XEN11{n}"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now, self.window, self.diff = 1000.0, True, 1000
        self.replies, self.sent, self.lines = [], [], []

    def box(self, **kw):
        def send(rec):
            self.sent.append(rec["encoded"])
            return self.replies.pop(0) if self.replies else (200, "saved")
        b = Outbox(send, path=self.tmp.name, difficulty_fn=lambda: self.diff,
                   log=self.lines.append, clock=lambda: self.now,
                   in_window=lambda: self.window, **kw)
        self.addCleanup(b.stop)
        return b

    def put(self, b, n=1, m=1000, tag="normal"):
        # Distinct found_at per find (as a real clock gives), so the sender's
        # oldest-first order is deterministic and not left to listdir ordering.
        self.now += 0.001
        b.put(enc(n, m), "aa", ACCT, 5, 1.0, 0, tag)

    def rejected(self):
        return os.listdir(os.path.join(self.tmp.name, "rejected"))


class TestOutbox(Base):
    def test_on_disk_before_any_send_then_cleared(self):
        b = self.box(); self.put(b)
        self.assertEqual((len(b.pending()), self.sent), (1, []))
        self.assertEqual(b.sweep(), 1)
        self.assertEqual(b.count(), 0)
        with open(os.path.join(self.tmp.name, "sent.jsonl")) as f:
            self.assertEqual(json.loads(f.read())["status"], 200)

    def test_outage_keeps_all_and_backs_off(self):
        b = self.box(); self.put(b, 1); self.put(b, 2)
        self.replies = [(0, "network error"), (503, "down")]
        b.sweep(); self.assertEqual(len(self.sent), 1)      # stopped after one
        b.sweep(); self.assertEqual(len(self.sent), 1)      # still backing off
        self.now += 6; b.sweep()
        self.now += 6; b.sweep(); self.assertEqual(len(self.sent), 2)  # 10s now
        self.now += 5; self.assertEqual(b.sweep(), 2)

    def test_restart_resends(self):
        b = self.box(); self.put(b); b.stop()
        self.assertEqual(self.box().sweep(), 1)

    def test_low_difficulty_held_until_it_drops(self):
        b = self.box(); self.put(b, 1, 1000); self.put(b, 2, 1000); self.put(b, 3, 2000)
        self.diff = 2000
        self.replies = [(401, "Hash does not contain 'm=2000'. Your memory_cost ...")]
        self.assertEqual(b.sweep(), 1)                      # only the m=2000 one
        self.assertEqual(len(self.sent), 2)                 # #2 wasn't even tried
        self.now += 3600; b.sweep(); self.assertEqual(len(self.sent), 2)
        self.diff = 900; self.now += 61
        self.assertEqual(b.sweep(), 2)
        self.assertEqual(self.rejected(), [])

    def test_xuni_waits_for_window(self):
        b = self.box(); self.put(b, tag="xuni"); self.window = False
        b.sweep(); self.assertEqual(self.sent, [])
        self.window = True; self.assertEqual(b.sweep(), 1)

    def test_real_rejection_set_aside_not_deleted(self):
        b = self.box(); self.put(b)
        self.replies = [(401, "Hash verification failed.")] * 3
        for _ in range(3):
            b.sweep(); self.now += 60
        self.assertEqual((b.count(), len(self.rejected())), (0, 1))

    def test_duplicate_counts_as_sent(self):
        got = []; b = self.box(on_accepted=got.append); self.put(b)
        self.replies = [(0, "reply lost"), (400, "Block already exists")]
        b.sweep(); self.assertEqual(got, [])
        self.now += 60; self.assertEqual(b.sweep(), 1); self.assertEqual(len(got), 1)

    def test_attest_only_after_accept(self):
        got = []; b = self.box(on_accepted=got.append); self.put(b)
        self.replies = [(500, "x")]; b.sweep(); self.assertEqual(got, [])
        self.now += 60; b.sweep(); self.assertEqual(len(got), 1)

    def test_only_one_sender_and_takeover(self):
        a, b = self.box(), self.box()
        self.put(a, 1); a.sweep(); self.put(b, 2)
        self.assertEqual(b.sweep(), 0)                      # a holds the lock
        a.stop(); self.assertEqual(b.sweep(), 1)            # b takes over

    def test_disk_failure_still_sends(self):
        b = self.box()
        def full(*_): raise OSError(28, "No space left on device")
        b._write = full
        self.put(b); self.assertEqual(b.count(), 1)
        self.assertEqual(b.sweep(), 1); self.assertEqual(b.count(), 0)

    def test_corrupt_file_does_not_block_others(self):
        b = self.box()
        for name, text in (("x.json", "{oops"), ("y.json", "[]"), ("z.json", "null")):
            with open(os.path.join(b.pending_dir, name), "w") as f:
                f.write(text)
        self.put(b); self.assertEqual(b.sweep(), 1)
        self.assertEqual(len(self.rejected()), 3)


class TestEndToEnd(unittest.TestCase):
    """The real CLI, real hashes, a local stand-in for /verify, and a kill -9."""

    def test_outage_kill_restart(self):
        try:
            import argon2  # noqa: F401
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("argon2-cffi not installed")
        got, state = [], {"up": False}

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if state["up"]:
                    got.append(body)
                self.send_response(200 if state["up"] else 503)
                self.end_headers(); self.wfile.write(b"{}")
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        # Ordinary hashes at m=8, with an easier target so finds come quickly.
        code = ("import sys\n"
                "from xron_core import protocol, submit, __main__ as M\n"
                "protocol.NORMAL_TARGET = 'XE'\n"
                f"submit.submit_block.__defaults__ = (None, 'http://127.0.0.1:{srv.server_port}/verify', 5)\n"
                f"sys.exit(M.main(['--account','{ACCT}','--difficulty','8','--execute','--rigid','--seconds',sys.argv[1]]))\n")
        env = {**os.environ, "XRON_CACHE": tmp.name, "PYTHONPATH": CORE}
        pend = os.path.join(tmp.name, "outbox", "pending")
        p = subprocess.Popen([sys.executable, "-c", code, "60"], env=env,
                             stdout=subprocess.DEVNULL)
        end = time.time() + 40
        while time.time() < end and not (os.path.isdir(pend) and len(
                [x for x in os.listdir(pend) if x.endswith(".json")]) >= 3):
            time.sleep(0.05)
        p.send_signal(signal.SIGKILL); p.wait()
        saved = {x[:-5] for x in os.listdir(pend) if x.endswith(".json")}
        self.assertGreaterEqual(len(saved), 3)
        self.assertEqual(got, [])
        # Nobody can claim the unsent blocks: no key has left the outbox.
        feed = os.path.join(tmp.name, "pulse.jsonl")
        with open(feed) as f:
            self.assertNotIn('"key"', f.read())
        self.assertEqual(os.stat(pend).st_mode & 0o077, 0)

        state["up"] = True
        subprocess.run([sys.executable, "-c", code, "3"], env=env, check=True,
                       stdout=subprocess.DEVNULL, timeout=60)
        from xron_core.outbox import find_id
        self.assertLessEqual(saved, {find_id(g["hash_to_verify"]) for g in got})
        with open(feed) as f:       # ...and each is published once it's credited
            pulsed = {find_id(r["encoded"]) for r in map(json.loads, f) if "encoded" in r}
        self.assertLessEqual(saved, pulsed)
        self.assertEqual(set(got[0]), {"hash_to_verify", "key", "account",
                                       "attempts", "hashes_per_second", "worker"})


if __name__ == "__main__":
    unittest.main()
