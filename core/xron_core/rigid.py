#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Rig-generated ed25519 identity for XRN — XRON thesis §7.4 (rigID binding).

Non-custodial by construction: the RIG makes its own ed25519 keypair; the
private half never leaves the box. The public half, base58-encoded, is the
**rigID** (a valid X1/Solana-style ed25519 pubkey). The owner binds
rigID -> their 0x exactly once by signing a canonical authorization message
with their EVM wallet on a TRUSTED machine — never on the rig. The rig then
signs each XRN submission with the rigID key, so the on-chain program and the
monitor can attribute work to this rig without ever holding anything that can
move funds. A stolen rigID can submit work (credited to the owner's 0x anyway)
but cannot touch funds — rotate it and move on.

Client side only. The on-chain rigID->0x registry (a PDA) and the per-submission
ed25519 verification live in the X1 program; this module produces exactly the
artifacts that program consumes:
  * the rigID (base58 ed25519 pubkey),
  * the binding message the owner's 0x signs once, and
  * the per-submission signature the program checks against the rigID.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
BIND_TAG = "XRON owner binding v1"
SUBMIT_TAG = "XRON-XRN-submit v1"


# --- base58 (Bitcoin/Solana alphabet), no external dep -----------------------
def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    pad = len(b) - len(b.lstrip(b"\x00"))
    return "1" * pad + out


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58.index(ch)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + body


# --- key material ------------------------------------------------------------
def _raw_priv(sk: Ed25519PrivateKey) -> bytes:
    return sk.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def _raw_pub(pk: Ed25519PublicKey) -> bytes:
    return pk.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def default_key_path() -> str:
    """Per-rig key, stored in the kernel cache so it survives container
    restarts when that dir is a mounted volume (otherwise a fresh container
    gets a fresh rigID, which is acceptable — just rebind it)."""
    cache = os.environ.get("XRON_CACHE", os.path.expanduser("~/.xron"))
    return os.path.join(cache, "rigid", "rig.key")


def load_or_create(path: str | None = None) -> Ed25519PrivateKey:
    """Load the rig's ed25519 key, or generate + persist one at 0600."""
    path = path or default_key_path()
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        s = data.strip()
        # A hex-64 file (optionally with trailing whitespace) decodes to the
        # 32-byte seed. Otherwise the file IS the raw 32-byte key — never .strip()
        # it: a raw ed25519 key can begin or end with an ASCII-whitespace byte
        # (0x09/0x0a/0x0d/0x20/0x0b/0x0c), and stripping truncated it below 32,
        # raising "An Ed25519 private key is 32 bytes long" on ~5% of keys.
        if len(s) == 64:
            try:
                return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(s.decode())[:32])
            except ValueError:
                pass
        return Ed25519PrivateKey.from_private_bytes(data[:32])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sk = Ed25519PrivateKey.generate()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(_raw_priv(sk))
    return sk


def rig_id(sk: Ed25519PrivateKey) -> str:
    """The rigID: base58 of the 32-byte ed25519 public key."""
    return b58encode(_raw_pub(sk.public_key()))


# --- the two messages the on-chain program consumes --------------------------
def binding_message(
    owner_0x: str, payout: str, *, chain: str = "X1", nonce: int | None = None
) -> str:
    """Canonical text the OWNER signs once, with their 0x EVM wallet, on a
    trusted machine, to authorize `0x -> payout` (the owner's X1/SVM address).
    EIP-191 personal_sign-friendly plain text. The rig never sees the 0x key; it
    only shows this message.

    Bound at the OWNER level, not per rig: every XENBLOCKS proof is salted by the
    0x, so this ONE signature authorizes SOLPOW for every rig the owner runs.

    This MUST match, byte for byte, what the on-chain `register_owner` rebuilds and
    secp256k1-recovers (`onchain/programs/xrn/src/lib.rs`): tag, owner, payout,
    chain, nonce — in that order. The `payout` line binds the payout address inside
    the signed message, so it cannot be swapped by a relayer."""
    if not _ADDR_RE.match(owner_0x):
        raise ValueError(f"owner_0x '{owner_0x}' is not a 0x + 40-hex address")
    try:
        if len(b58decode(payout)) != 32:
            raise ValueError
    except ValueError:
        raise ValueError(f"payout '{payout}' is not a 32-byte X1/SVM base58 address")
    nonce = int(time.time()) if nonce is None else nonce
    return (
        f"{BIND_TAG}\n"
        f"owner: {owner_0x.lower()}\n"
        f"payout: {payout}\n"
        f"chain: {chain}\n"
        f"nonce: {nonce}"
    )


def submission_message(work_ref: str, difficulty: int, nonce: int) -> bytes:
    """Canonical bytes the RIG signs per XRN submission. The rigID is NOT in the
    message: the signing key's public half IS the rigID, and the on-chain ed25519
    precompile binds this signature to that pubkey — so the program reads identity
    from the key, not the text. `difficulty` is committed here too, so neither the
    rig nor the relaying attester can restate it. The attester wraps this exact
    signature into the submit_work transaction (the rig never signs a tx or pays
    fees)."""
    return f"{SUBMIT_TAG}\nwork: {work_ref}\nD: {difficulty}\nnonce: {nonce}".encode()


def sign(sk: Ed25519PrivateKey, msg: bytes) -> bytes:
    return sk.sign(msg)


def verify(rigid_b58: str, msg: bytes, sig: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(b58decode(rigid_b58)).verify(sig, msg)
        return True
    except Exception:
        return False


# --- self-test ---------------------------------------------------------------
def selftest() -> int:
    import tempfile

    d = tempfile.mkdtemp(prefix="xron-rigid-")
    p = os.path.join(d, "rig.key")

    sk1 = load_or_create(p)
    rid1 = rig_id(sk1)
    assert len(b58decode(rid1)) == 32, "rigID is not a 32-byte ed25519 pubkey"

    # persistence: reloading yields the SAME rigID, and the file is 0600
    sk2 = load_or_create(p)
    assert rig_id(sk2) == rid1, "rigID not stable across reload"
    assert (os.stat(p).st_mode & 0o777) == 0o600, "key file is not 0600"

    # sign -> verify roundtrip, tamper detection, no cross-key leak
    msg = submission_message("xenblock:deadbeefcafe", 10000, 1)
    sig = sign(sk1, msg)
    assert verify(rid1, msg, sig), "valid signature failed to verify"
    assert not verify(rid1, msg + b"!", sig), "tampered message still verified"
    other = Ed25519PrivateKey.generate()
    assert not verify(rig_id(other), msg, sig), "a different rigID verified the sig"

    # binding message: lower-cases the 0x, carries the payout, rejects junk, deterministic
    owner = "0x1111111111111111111111111111111111111111"   # dummy EVM address (selftest only)
    payout = "11111111111111111111111111111111"             # dummy X1/SVM address (32-byte base58)
    bm = binding_message(owner, payout, nonce=42)
    assert "owner: 0x1111111111111111111111111111111111111111" in bm
    assert f"payout: {payout}" in bm, "payout line missing from binding message"
    assert "rigID:" not in bm, "owner binding must not carry a rigID line"
    assert binding_message(owner, payout, nonce=42) == bm, "binding message not deterministic"
    try:
        binding_message("not-an-address", payout)
        raise AssertionError("bad address accepted")
    except ValueError:
        pass
    try:
        binding_message(owner, "not-a-valid-pubkey")
        raise AssertionError("bad payout accepted")
    except ValueError:
        pass

    print("rigid selftest: OK")
    print("  sample rigID :", rid1)
    print("  key file     :", p, "(0600)")
    print("  binding msg   |", bm.replace("\n", " \u00b7 "))
    return 0


# --- CLI ---------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="xron_core.rigid", description=__doc__.splitlines()[0])
    ap.add_argument("--path", help="key file (default $XRON_CACHE/rigid/rig.key)")
    ap.add_argument("--owner", help="your 0x address, to print the one-time binding request")
    ap.add_argument("--payout", help="your X1/SVM payout address (required with --owner)")
    ap.add_argument("--nonce", type=int, help="binding nonce (default: unix time)")
    ap.add_argument("--selftest", action="store_true", help="run the self-test and exit")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    sk = load_or_create(args.path)
    rid = rig_id(sk)
    print(rid)
    if args.owner:
        if not args.payout:
            print("error: --payout <your X1/SVM address> is required with --owner",
                  file=sys.stderr)
            return 2
        print("\n--- sign this EXACTLY in your 0x wallet (trusted machine), then register it ---")
        print(binding_message(args.owner, args.payout, nonce=args.nonce))
    return 0


if __name__ == "__main__":
    sys.exit(main())
