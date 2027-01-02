# SPDX-License-Identifier: MIT
"""Run from core/:  python3 -m unittest discover tests"""
import json, os, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

CORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, CORE)
from xron_core.difficulty import DifficultyWatch  # noqa: E402
from xron_core.miner import Retuner, fit_batch, live_events  # noqa: E402

ACCT = "0x" + "ab" * 20


class TestWatch(unittest.TestCase):
    def watch(self, *values):
        it = iter(values)
        return DifficultyWatch(1000, fetch=lambda: next(it))

    def test_rise_is_immediate(self):
        w = self.watch(1200); w.poll(); self.assertEqual(w.current, 1200)

    def test_drop_needs_two_in_a_row(self):
        w = self.watch(100, 1000, 100, 100); seen = []
        for _ in range(4):
            w.poll(); seen.append(w.current)
        self.assertEqual(seen, [1000, 1000, 1000, 100])

    def test_bad_value_keeps_last(self):
        w = self.watch(0)
        with self.assertRaises(ValueError):
            w.poll()
        self.assertEqual(w.current, 1000)


class TestFit(unittest.TestCase):
    def test_batch(self):
        self.assertEqual(fit_batch(384, 10000, 10000), 384)
        self.assertEqual(fit_batch(384, 10000, 100), 384)            # never grows
        self.assertEqual(fit_batch(384, 10000, 20000), 192)          # same memory
        self.assertEqual(fit_batch(384, 10000, 20000, 24576), 384)   # big card: room
        self.assertEqual(fit_batch(900, 100, 10000, 24576, 3), 713)  # 3 buffers share it
        self.assertEqual(fit_batch(384, 10000, 10**9, 24576), 0)     # can't fit


class FakeWorker:
    alive = 0
    def __init__(self, m, batch):
        FakeWorker.alive += 1
        assert FakeWorker.alive == 1, "two workers held the GPU at once"
        self.m = m
    def events(self):
        for i in range(1, 4):
            yield ("hit", 1, "k", f"$m={self.m},")
            yield ("prog", i * 10)
    def close(self): FakeWorker.alive -= 1


class TestRetuner(unittest.TestCase):
    def setUp(self): FakeWorker.alive = 0

    def test_scan_switches_and_keeps_counting(self):
        live = {"m": 1000}
        r = Retuner(FakeWorker, lambda: live["m"], 1000, 8, log=lambda s: None)
        progs, hits = [], []
        for ev in live_events(r):
            if ev[0] == "prog":
                progs.append(ev[1])
                live["m"] = 2000
            else:
                hits.append(ev[3])
        self.assertEqual(progs, [10, 20, 30, 40])
        self.assertEqual(hits, ["$m=1000,"] + ["$m=2000,"] * 3)
        self.assertEqual(r.batch, 4)

    def test_impossible_difficulty_keeps_mining(self):
        log = []
        r = Retuner(FakeWorker, lambda: 10**9, 1000, 8, log=log.append)
        self.assertFalse(r.changed()); self.assertFalse(r.changed())
        self.assertEqual((r.m, len(log)), (1000, 1))


# Stand-ins for the GPU binaries: same argv and pipe protocol, real argon2 on CPU.
FAKE_HASH = '''#!{py}
import sys
from argon2.low_level import hash_secret_raw, Type
salt=bytes.fromhex(sys.argv[1]); m=int(sys.argv[3])
while True:
    l=sys.stdin.readline()
    if not l: break
    for k in [sys.stdin.readline().strip() for _ in range(int(l))]:
        print(hash_secret_raw(k.encode(),salt,1,m,1,64,Type.ID).hex())
    sys.stdout.flush()
'''
FAKE_MINE = '''#!{py}
import sys, os, hashlib
sys.path.insert(0, {core!r})
from argon2.low_level import hash_secret, Type
salt=bytes.fromhex(sys.argv[1]); m=int(sys.argv[3]); b=int(sys.argv[6]); n=0
while True:
    for _ in range(b):
        k=hashlib.sha256(os.urandom(16)).hexdigest()
        e=hash_secret(k.encode(),salt,1,m,1,64,Type.ID).decode()
        if "XE" in e[-87:]: print("HIT 1",k,e)
    n+=b; print("PROG",n); sys.stdout.flush()
'''


class TestEndToEnd(unittest.TestCase):
    """The real CLI against a server that enforces difficulty, which then rises."""

    def run_mode(self, flags, script=None):
        try:
            import argon2  # noqa: F401
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("needs argon2-cffi and cryptography")
        net, ok, refused, hashes = {"m": 64}, [], [], set()

        class H(BaseHTTPRequestHandler):
            def reply(self, code, obj):
                self.send_response(code); self.end_headers()
                self.wfile.write(json.dumps(obj).encode())
            def do_GET(self): self.reply(200, {"difficulty": net["m"]})
            def do_POST(self):
                b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                m = int(b["hash_to_verify"].split("$m=")[1].split(",")[0])
                if m < net["m"]:
                    refused.append(m)
                    self.reply(401, {"message": f"Hash does not contain 'm={net['m']}'."})
                else:
                    ok.append(m); hashes.add(b["hash_to_verify"]); self.reply(200, {})
            def log_message(self, *a): pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        exe = os.path.join(tmp.name, "worker")
        if script:
            with open(exe, "w") as f:
                f.write(script.format(py=sys.executable, core=CORE))
            os.chmod(exe, 0o755)
        url = f"http://127.0.0.1:{srv.server_port}"
        code = ("import sys\n"
                "from xron_core import protocol, submit, difficulty, __main__ as M\n"
                "protocol.NORMAL_TARGET = 'XE'\n"
                f"submit.submit_block.__defaults__ = (None, '{url}/verify', 5)\n"
                f"difficulty.fetch_difficulty.__defaults__ = ('{url}/difficulty', 5, None)\n"
                "sys.exit(M.main(sys.argv[1:]))\n")
        env = {**os.environ, "XRON_CACHE": tmp.name, "PYTHONPATH": CORE,
               "XRON_DIFFICULTY_POLL": "1"}
        p = subprocess.Popen(
            [sys.executable, "-c", code, "--account", ACCT, "--execute", "--rigid",
             "--seconds", "7", "--batch", "16", *[a.replace("EXE", exe) for a in flags]],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(3); net["m"] = 128
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn(64, ok, out); self.assertIn(128, ok, out)
        self.assertIn("DIFFICULTY 64 -> 128", out)
        self.assertLessEqual(len(refused), 3, out)
        # rigID proofs: each block pulse names the difficulty it was mined at.
        seen = set()
        with open(os.path.join(tmp.name, "pulse.jsonl")) as f:
            for rec in map(json.loads, f):
                if rec["kind"] == "block":
                    self.assertIn(rec["encoded"], hashes)   # accepted ones only
                    self.assertIn(f"$m={rec['D']},", rec["encoded"]); seen.add(rec["D"])
        self.assertEqual(seen, {64, 128})

    def test_cpu(self): self.run_mode([])
    def test_gpu_pipeline(self): self.run_mode(["--gpu", "--xron-hash", "EXE"], FAKE_HASH)
    def test_scan(self): self.run_mode(["--scan", "--mine-exe", "EXE"], FAKE_MINE)


if __name__ == "__main__":
    unittest.main()
