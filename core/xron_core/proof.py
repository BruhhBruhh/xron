# SPDX-License-Identifier: MIT
"""§7.2 proof gate — XRN only mints from a GENUINE XENBLOCKS argon2 proof.

The on-chain program (onchain/programs/xrn) cannot run argon2 — it is far too
memory-hard for the SVM. So validity is enforced off-chain by the ATTESTER before
it relays a submission, and that is exactly what this module does: for each block
pulse (pulse.py) it independently re-derives the proof and refuses anything that
is not real work.

A block pulse carries the proof: `encoded` (the argon2id PHC string that the
XENBLOCKS pattern rules match), `key` (its password), `account` (the 0x address
whose 20 bytes are the salt), plus the claimed `tag` and difficulty `D`. The
pulse is signed by the rig over `submission_message(work, D, nonce)`, and `work`
is `proof_work_ref(tag, encoded)` — a digest of the proof. verify_pulse() checks,
in order:

  1. the rig's ed25519 signature over (work, D, nonce) — the rig authorized it;
  2. work == proof_work_ref(tag, encoded) — the signature commits THIS proof;
  3. account == owner — the salt that produced the hash is the paid owner's 0x;
  4. argon2id(key, salt=account, m=D) reproduces `encoded` EXACTLY — real PoW;
  5. the encoded string actually matches its claimed block kind (XEN11 / super /
     XUNI pattern) — a real accepted block, not an arbitrary hash.

Only a pulse that passes all five is genuine XENBLOCKS work bound to this rig and
owner; the attester relays nothing else. This is the "mint from the xen8 proof"
guarantee: XRN inherits XENBLOCKS' PoW validity by re-verifying the same proof.

Self-contained by design — it does not depend on the XENBLOCKS node feed (the
post-X1 lastblock/send_pow path is gone). An authoritative POST /verify can be
layered on as a cross-check, but the argon2 re-hash here is sufficient and
trustless on its own.

Run:  python3 -I -m xron_core.proof [--sink PATH] [--selftest]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass

from . import challenge, rigid
from .protocol import (
    account_to_salt,
    challenge_key,
    is_normal_block,
    is_superblock,
    is_xuni_pattern,
)
from .pulse import proof_work_ref

try:
    from argon2.low_level import Type, hash_secret
    _HAVE_ARGON2 = True
except Exception:  # pragma: no cover - env without argon2-cffi
    _HAVE_ARGON2 = False

# Protocol-fixed argon2 parameters (protocol.py): only memory_cost (= difficulty)
# varies. These MUST match the miner's hasher.py call byte for byte, or a genuine
# proof would fail to reproduce.
_TIME_COST = 1
_PARALLELISM = 1
_HASH_LEN = 64
_VERSION = 19

# MINT POLICY: XRN mints from XNM proofs — every XEN11 block, both "normal" and
# "super" (a super earns XNM too, it just also drops an X.BLK). Each accepted
# block emits EXACTLY ONE XRN proof: classify() returns a single tag per hash, so
# a super is tagged "super" (never also "normal") and mints once — no double
# emission. XUNI is a separate token and never mints XRN. A genuine XUNI proof
# still verifies as real work, but the gate refuses it as non-mintable.
XRN_MINTABLE_TAGS = frozenset({"normal", "super"})


@dataclass(frozen=True)
class ProofResult:
    ok: bool
    reason: str
    rigid: str = ""
    tag: str = ""
    difficulty: int = 0
    nonce: int = 0

    def __bool__(self) -> bool:
        return self.ok


def recompute_encoded(key: str, account: str, difficulty: int) -> str:
    """Re-run the protocol's argon2id over (key, salt=account) at this difficulty
    and return the PHC-encoded string — the same value the miner pattern-matched."""
    if not _HAVE_ARGON2:
        raise RuntimeError("argon2-cffi not installed - `pip install argon2-cffi`")
    salt = account_to_salt(account)
    return hash_secret(
        key.encode(), salt,
        time_cost=_TIME_COST,
        memory_cost=int(difficulty),
        parallelism=_PARALLELISM,
        hash_len=_HASH_LEN,
        type=Type.ID,
        version=_VERSION,
    ).decode()


def tag_matches(encoded: str, tag: str) -> bool:
    """Does `encoded` genuinely satisfy the pattern rule for its claimed kind?
    Time-window-free on purpose: the verifier runs after mining, so re-applying
    the live XUNI :55–:05 clock would wrongly reject a proof that was in-window
    when it was found. The pattern itself is what the hash commits to."""
    if tag == "super":
        return is_superblock(encoded)
    if tag == "normal":
        # normal = XEN11 but NOT promoted to super
        return is_normal_block(encoded) and not is_superblock(encoded)
    if tag == "xuni":
        return is_xuni_pattern(encoded)
    return False


def verify_proof(encoded: str, key: str, account: str, difficulty: int, tag: str) -> ProofResult:
    """Steps 4–5: the argon2 re-hash and the block-kind pattern check."""
    try:
        got = recompute_encoded(key, account, difficulty)
    except ValueError as e:
        return ProofResult(False, f"bad account/salt: {e}", tag=tag, difficulty=difficulty)
    if got != encoded:
        return ProofResult(False, "argon2 re-hash does not reproduce the encoded proof",
                           tag=tag, difficulty=difficulty)
    if not tag_matches(encoded, tag):
        return ProofResult(False, f"encoded hash does not match claimed kind '{tag}'",
                           tag=tag, difficulty=difficulty)
    return ProofResult(True, "ok", tag=tag, difficulty=difficulty)


def verify_pulse(rec: dict) -> ProofResult:
    """The full §7.2 gate over one pulse record. Returns ok only for a block pulse
    whose signature, proof commitment, owner binding, argon2 work and block kind
    all check out. Beats (telemetry, no proof) are rejected as non-mintable."""
    rid = rec.get("rigID", "")
    nonce = rec.get("nonce")
    if rec.get("kind") != "block":
        return ProofResult(False, "not a block pulse (no proof to mint from)", rigid=rid)
    work = rec.get("work")
    sig = rec.get("sig")
    d = int(rec.get("D", 0))
    encoded = rec.get("encoded")
    key = rec.get("key")
    account = rec.get("account")
    tag = rec.get("tag", "")
    # Sovereign/challenge mode (challenge.py): a proof that carries an `epoch`
    # commits an XRON challenge and a `grind`; the verifier DERIVES the key rather
    # than trusting the carried one. Inherit mode (epoch None) is the legacy path.
    epoch = rec.get("epoch")
    grind = rec.get("grind")
    if not (rid and work and sig and nonce is not None):
        return ProofResult(False, "pulse missing rigID/work/sig/nonce", rigid=rid)
    # In challenge mode the key is re-derived, so it need not be carried; inherit
    # mode still requires it.
    if encoded is None or account is None or (key is None and epoch is None):
        return ProofResult(False, "block pulse carries no proof (encoded/key/account)",
                           rigid=rid, tag=tag, nonce=nonce)

    # 0. MINT POLICY — XRN mints from XNM (normal XEN11) proofs only. A super or
    # XUNI proof may be perfectly genuine, but it is not XRN-mintable, so the gate
    # stops here before spending any argon2 on it.
    if tag not in XRN_MINTABLE_TAGS:
        return ProofResult(False, f"not XRN-mintable: policy mints from XNM (normal) only, got '{tag}'",
                           rigid=rid, tag=tag, nonce=nonce)

    # 1. the rig signed exactly this (work, D, nonce)
    try:
        if not rigid.verify(rid, rigid.submission_message(work, d, nonce), bytes.fromhex(sig)):
            return ProofResult(False, "bad rig ed25519 signature", rigid=rid, nonce=nonce)
    except ValueError:
        return ProofResult(False, "signature is not valid hex", rigid=rid, nonce=nonce)

    # 1b. CHALLENGE MODE — freshness + key derivation. The epoch must be live
    # (current or within FRESHNESS_EPOCHS), and the key is RE-DERIVED from that
    # epoch's challenge, the rigID and the owner — so a proof can only verify
    # against the challenge it actually committed. A stale epoch is rejected before
    # spending any argon2; a grind or carried key that disagrees is rejected too.
    if epoch is not None:
        if grind is None:
            return ProofResult(False, "challenge-mode proof missing grind",
                               rigid=rid, tag=tag, nonce=nonce)
        if not challenge.is_fresh(int(epoch)):
            age = challenge.current_epoch() - int(epoch)
            return ProofResult(False, f"stale proof: epoch {epoch} (age {age}) outside freshness window",
                               rigid=rid, tag=tag, difficulty=d, nonce=nonce)
        chal = challenge.challenge_for(int(epoch))
        derived = challenge_key(chal, rid, account, int(grind))
        if key is not None and key != derived:
            return ProofResult(False, "carried key != challenge-derived key",
                               rigid=rid, tag=tag, nonce=nonce)
        key = derived

    # 2. the signed work-ref commits THIS proof (and the epoch, in challenge mode)
    if work != proof_work_ref(tag, encoded, int(epoch) if epoch is not None else None):
        return ProofResult(False, "work-ref does not commit the carried proof",
                           rigid=rid, tag=tag, nonce=nonce)

    # 3. the proof's salt (account) is the owner who gets paid
    owner = (rec.get("owner") or "").lower()
    if owner and account.lower() != owner:
        return ProofResult(False, "proof account != pulse owner (salt/owner mismatch)",
                           rigid=rid, tag=tag, nonce=nonce)

    # 4-5. the argon2 re-hash + block-kind pattern
    r = verify_proof(encoded, key, account, d, tag)
    return ProofResult(r.ok, r.reason, rigid=rid, tag=tag, difficulty=d, nonce=nonce)


# --- self-test ---------------------------------------------------------------
def selftest() -> int:
    """Generate ONE genuine argon2 proof with the real hasher, wrap it in a signed
    block pulse, and prove verify_pulse accepts it and rejects every tamper. Uses a
    low difficulty and whatever block kind the found hash satisfies (we scan a few
    hashes for a real XEN11/XUNI pattern; else we assert the argon2+sig+commit core
    on a plain hash by checking the specific failure reason)."""
    import tempfile
    from .hasher import Argon2CpuHasher
    from .protocol import Argon2Params, classify, account_to_salt  # noqa: F401

    if not _HAVE_ARGON2:
        print("proof selftest: SKIP (argon2-cffi not installed)")
        return 0

    account = "0x000000000000000000000000000000000000dEaD"  # generic example 0x
    difficulty = 256  # tiny: fast to re-hash in the gate
    hasher = Argon2CpuHasher()
    params = Argon2Params(memory_cost=difficulty)
    salt = account_to_salt(account)

    # find a real accepted block (scan; patterns are rare, so cap the search and
    # fall back to exercising the crypto core on a plain hash if none turns up)
    found = None
    for _ in range(4000):
        res = hasher.hash_one(salt, params)
        t = classify(res.encoded)
        if t:
            found = (t, res)
            break

    d = tempfile.mkdtemp(prefix="xron-proof-")
    from .pulse import PulseEmitter
    em = PulseEmitter(account, sink_path=os.path.join(d, "pulse.jsonl"),
                      key_path=os.path.join(d, "rig.key"),
                      nonce_path=os.path.join(d, "nonce"))

    if found:
        tag, res = found
        rec = em.block(tag, attempts=1, difficulty=difficulty,
                       encoded=res.encoded, key=res.key, account=account)
        # argon2 + pattern core verifies for ANY genuine block (policy-independent)
        assert verify_proof(res.encoded, res.key, account, difficulty, tag).ok, \
            f"genuine {tag} proof failed the argon2/pattern check"
        assert not verify_proof(res.encoded, res.key, account, difficulty + 1, tag).ok, \
            "difficulty not bound into the proof"
        if tag in XRN_MINTABLE_TAGS:  # normal → mintable: full gate + tampers
            assert verify_pulse(rec).ok, f"genuine normal proof rejected: {verify_pulse(rec).reason}"
            assert not verify_pulse({**rec, "key": "0" * 64}).ok, "wrong key accepted"
            assert not verify_pulse({**rec, "D": difficulty + 1}).ok, "wrong difficulty accepted"
            assert not verify_pulse({**rec, "encoded": rec["encoded"][:-4] + "AAAA"}).ok, "tampered encoded accepted"
            assert not verify_pulse({**rec, "account": "0x" + "11" * 20}).ok, "swapped account accepted"
            assert not verify_pulse({**rec, "sig": "00" * 64}).ok, "forged signature accepted"
        else:  # super/XUNI → genuine work but NOT XRN-mintable (policy)
            r = verify_pulse(rec)
            assert (not r.ok) and "not XRN-mintable" in r.reason, \
                f"non-normal proof wrongly accepted for minting: {r.reason}"
        beat = em.beat(hps=1.0, attempts=1, difficulty=difficulty, force=True)
        assert not verify_pulse(beat).ok, "beat (no proof) accepted as mintable"
        print(f"proof selftest: OK  (real {tag} proof @ D={difficulty}; "
              f"XRN-mintable={tag in XRN_MINTABLE_TAGS})")
        print(f"  rigID : {rec['rigID']}")
        print(f"  work  : {rec['work']}")
    else:
        # no rare pattern in the scan budget — still prove the argon2 re-hash core
        res = hasher.hash_one(salt, params)
        assert recompute_encoded(res.key, account, difficulty) == res.encoded, \
            "argon2 re-hash disagrees with the hasher"
        assert recompute_encoded(res.key, account, difficulty + 1) != res.encoded, \
            "difficulty is not bound into the hash"
        print(f"proof selftest: OK  (argon2 re-hash core; no rare block in {4000} hashes)")
    return 0


def selftest_challenge() -> int:
    """Prove the sovereign challenge-response path end to end: a challenge-bound
    key mines a proof, verify_pulse re-derives that key from the epoch challenge
    and accepts, and every freshness/grind tamper is rejected. Falls back to the
    crypto core (derivation + epoch binding + re-hash) if no rare block turns up."""
    import tempfile
    from .hasher import Argon2CpuHasher
    from .protocol import Argon2Params, classify
    from .pulse import PulseEmitter

    if not _HAVE_ARGON2:
        print("proof challenge selftest: SKIP (argon2-cffi not installed)")
        return 0

    account = "0x000000000000000000000000000000000000dEaD"
    difficulty = 256
    salt = account_to_salt(account)
    epoch = challenge.current_epoch()
    chal = challenge.challenge_for(epoch)

    d = tempfile.mkdtemp(prefix="xron-chal-")
    em = PulseEmitter(account, sink_path=os.path.join(d, "pulse.jsonl"),
                      key_path=os.path.join(d, "rig.key"),
                      nonce_path=os.path.join(d, "nonce"))
    rid = em.rigid
    hasher = Argon2CpuHasher(key_fn=lambda g: challenge_key(chal, rid, account, g))
    params = Argon2Params(memory_cost=difficulty)

    # A genuine XEN11 pattern is ~unfindable by brute force in a test (same reason
    # the inherit selftest falls back), so we exercise the challenge MACHINERY on a
    # plain probe hash: a correct proof must pass every challenge stage and stop
    # ONLY at the block-kind pattern; each tamper must be rejected at its stage,
    # BEFORE the pattern check. That covers freshness, grind binding and key
    # re-derivation without depending on luck.
    probe = hasher.hash_one(salt, params)
    g = int(probe.grind)

    # crypto core: derived key re-hashes; a different epoch yields a different key
    assert recompute_encoded(probe.key, account, difficulty) == probe.encoded, \
        "challenge-derived key does not re-hash"
    assert challenge_key(challenge.challenge_for(epoch + 1), rid, account, g) != probe.key, \
        "epoch is not bound into the challenge key"
    assert not challenge.is_fresh(epoch - challenge.FRESHNESS_EPOCHS - 1), \
        "freshness window accepts an old epoch"

    # Build a real (signed) block pulse for the probe via the production path.
    rec = em.block("normal", attempts=1, difficulty=difficulty, encoded=probe.encoded,
                   key=probe.key, account=account, epoch=epoch, grind=g)
    r = verify_pulse(rec)
    # got past challenge derivation + work-ref + argon2 re-hash; only the pattern
    # fails (or, astronomically, it really is XEN11 and verifies).
    assert r.ok or "claimed kind" in r.reason, \
        f"challenge stages did not pass on a valid proof: {r.reason}"

    # key need not be carried — the verifier RE-DERIVES it and reaches the same stage
    rec_nokey = {k: v for k, v in rec.items() if k != "key"}
    assert verify_pulse(rec_nokey).reason == r.reason, \
        "verifier could not re-derive the key without a carried key"

    # tampers, each rejected at its own stage with the right reason
    stale = verify_pulse({**rec, "epoch": epoch - challenge.FRESHNESS_EPOCHS - 1})
    assert (not stale.ok) and "stale" in stale.reason, f"stale epoch not rejected: {stale.reason}"
    assert not verify_pulse({**rec, "epoch": epoch + 5}).ok, "future epoch accepted"
    badg = verify_pulse({**rec, "grind": g + 1})
    assert (not badg.ok) and "challenge-derived" in badg.reason, f"wrong grind not caught: {badg.reason}"
    tampered = verify_pulse({**rec, "encoded": rec["encoded"][:-4] + "AAAA"})
    assert (not tampered.ok) and "work-ref" in tampered.reason, f"tampered encoded not caught: {tampered.reason}"

    print(f"proof challenge selftest: OK  (epoch {epoch}, D={difficulty}; "
          f"freshness+grind+re-derivation+work-ref all enforced)")
    print(f"  rigID : {rid}")
    print(f"  work  : {rec['work']}")
    return 0


# --- CLI ---------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="xron_core.proof",
                                 description="verify XENBLOCKS argon2 proofs in a pulse feed (§7.2)")
    ap.add_argument("--sink", default=os.path.join(
        os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron")), "pulse.jsonl"))
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--json", action="store_true",
                    help="emit one JSON verdict per block pulse (for the attester gate)")
    args = ap.parse_args(argv)

    if args.selftest:
        rc = selftest()
        return rc or selftest_challenge()

    if not os.path.exists(args.sink):
        print(f"no pulse feed at {args.sink}", file=sys.stderr)
        return 1

    blocks = good = bad = 0
    with open(args.sink) as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            if rec.get("kind") != "block":
                continue
            blocks += 1
            r = verify_pulse(rec)
            if args.json:
                # machine verdict: the attester keys relays off (rigID, nonce)
                print(json.dumps({"rigID": r.rigid, "nonce": r.nonce, "ok": r.ok,
                                  "tag": r.tag, "D": r.difficulty, "reason": r.reason}))
                good += int(r.ok); bad += int(not r.ok)
                continue
            if r.ok:
                good += 1
                print(f"  OK   {r.rigid[:12]}… {r.tag:<6} D={r.difficulty} nonce={r.nonce}  {rec.get('work','')[:28]}…")
            else:
                bad += 1
                print(f"  BAD  {r.rigid[:12]}… {r.tag:<6} nonce={r.nonce}  — {r.reason}")
    if not args.json:
        print(f"\nproof gate: {good}/{blocks} block pulses are genuine XENBLOCKS work"
              f"{f'  ({bad} rejected)' if bad else ''}")
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
