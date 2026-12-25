# SPDX-License-Identifier: MIT
"""Submission. Sends found blocks to the XenBlocks verify server, which credits
the account's mapped X1 (SVM) address. This is the only outward side effect in
the core, so the miner stays in dry-run until explicitly told to execute.

Three submission paths, all reverse-engineered from the reference node
(github.com/jacklevin74/xenminer, miner.py + node_verify.py + merkleroot.py) and
documented in results/SUBMIT_PROTOCOL.md:

  * normal / super block  -> POST /verify           (submit_block)
  * XUNI block            -> POST /verify           (submit_xuni, same payload,
                                                      guarded by the time window)
  * send_pow attestation  -> POST :4446/send_pow     (submit_superblock)

The send_pow stage is the Merkle attestation the node fires after EVERY accepted
XEN11 block (the node's "superblock" label is cosmetic — see the protocol doc);
it proves the miner validated the last sealed block set.

Everything here is non-custodial: the only account value is the public 0x mining
address, used verbatim as it already is in the proven /verify path. No private
keys, ever.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from typing import Callable, Sequence

VERIFY_URL = "http://xenblocks.io/verify"
SEND_POW_URL = "http://xenblocks.io:4446/send_pow"
# The reference node's config.conf `last_block_url`: the recent-block set the
# Merkle root is built over.
LAST_BLOCK_URL = "http://xenminer.mooo.com:4445/getblocks/lastblock"

# The node derives the send_pow block_id as int(last_record_block_id / 100).
SEND_POW_BLOCK_DIVISOR = 100


# --------------------------------------------------------------------------- #
# HTTP helper                                                                  #
# --------------------------------------------------------------------------- #
def _post_json(url: str, payload: dict, timeout: int) -> tuple[int, str]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()[:200]
    except urllib.error.HTTPError as e:  # 400/401 carry a useful body
        return e.code, e.read().decode()[:200]
    except (urllib.error.URLError, OSError) as e:  # DNS/connection down: never crash mining
        return 0, f"network error: {e}"[:200]


def _get_json(url: str, timeout: int):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# --------------------------------------------------------------------------- #
# Stage 1: /verify  (normal, super, and XUNI all land here)                    #
# --------------------------------------------------------------------------- #
def submit_block(encoded: str, key: str, account: str, attempts: int,
                 hashes_per_second: float, worker: int | None = None,
                 url: str = VERIFY_URL, timeout: int = 15) -> tuple[int, str]:
    """POST a normal/super/XUNI block to /verify. Returns (http_status, body[:200]).

    This is the proven path (a live run mined two XEN11 blocks the server saved
    with HTTP 200). The payload matches the node's miner.py byte-for-byte: note
    the field is `worker` even though the server reads `worker_id` and ignores
    it — we keep the node's exact shape rather than "fixing" it.
    """
    payload = {
        "hash_to_verify": encoded,
        "key": key,
        "account": account,
        "attempts": attempts,
        "hashes_per_second": hashes_per_second,
        "worker": worker,
    }
    return _post_json(url, payload, timeout)


def submit_xuni(encoded: str, key: str, account: str, attempts: int,
                hashes_per_second: float, worker: int | None = None,
                url: str = VERIFY_URL, timeout: int = 15,
                now=None) -> tuple[int, str] | None:
    """Submit a XUNI block. XUNI is credited through the *same* /verify endpoint
    as a normal block (confirmed in node_verify.py: one handler accepts both
    `XEN1` and `XUNI[0-9]`), but the server rejects XUNI outside the :55-:05
    window with HTTP 401. So we apply the same time-window guard the node applies
    client-side and skip the call entirely (returns None) when out of window,
    rather than burning a request on a guaranteed 401.
    """
    # Imported here to avoid a submit<->protocol import cycle at module load.
    from .protocol import in_xuni_window
    if not in_xuni_window(now):
        return None
    return submit_block(encoded, key, account, attempts, hashes_per_second,
                        worker=worker, url=url, timeout=timeout)


# --------------------------------------------------------------------------- #
# Merkle construction (pure; the heart of the send_pow attestation)            #
# --------------------------------------------------------------------------- #
def hash_value(value: str) -> str:
    """sha256 of a UTF-8 string -> lowercase hex. The node's leaf/node hash."""
    return hashlib.sha256(value.encode()).hexdigest()


def merkle_leaf(block_id, hash_to_verify: str, key: str, account: str) -> str:
    """One Merkle leaf for a last-block record.

    Faithful to the node: leaf = sha256(str(block_id) + hash_to_verify + key +
    account), no separators, block_id stringified first.
    """
    return hash_value(f"{block_id}{hash_to_verify}{key}{account}")


def build_merkle_root(leaves: Sequence[str]) -> str:
    """Bottom-up binary Merkle root over hex-string leaves.

    Matches the node's build_merkle_tree exactly: pair left+right (string
    concatenation of the hex), sha256 the pair, duplicate the last leaf when a
    level has an odd count, recurse until one element remains. Raises on an empty
    input (the node guards against that upstream with `if verified_hashes:`).
    """
    if not leaves:
        raise ValueError("cannot build a Merkle root over zero leaves")
    level = list(leaves)
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left  # dup if odd
            nxt.append(hash_value(left + right))
        level = nxt
    return level[0]


def _default_verifier(key: str, encoded: str) -> bool:
    """Argon2 verify a last-block record (password=key against its PHC hash).

    The node filters the last-block set to records that re-verify before hashing
    them into leaves. passlib reads the cost params straight out of the PHC
    string, so this validates each foreign record at its own difficulty.
    """
    from passlib.hash import argon2  # optional dep; only needed for live send_pow
    try:
        return argon2.verify(key, encoded)
    except Exception:
        return False


def merkle_root_from_records(
    records: Sequence[dict],
    verify_fn: Callable[[str, str], bool] | None = _default_verifier,
) -> tuple[str, int]:
    """Build (merkle_root, block_id) from a last-block record array.

    Each record needs block_id / hash_to_verify / key / account. Records are
    taken in the order served; those missing key or hash are skipped; the rest
    are kept only if verify_fn(key, hash) is true (pass verify_fn=None to trust
    the feed and skip the argon2 re-check, e.g. in tests). The returned block_id
    is int(last_record_block_id / divisor) over the *last* record in the array,
    verified or not — this reproduces the node's leftover-loop-variable exactly.
    """
    leaves: list[str] = []
    last_block_id = None
    for rec in records:
        last_block_id = rec.get("block_id")
        h = rec.get("hash_to_verify")
        k = rec.get("key")
        acct = rec.get("account")
        if k is None or h is None:
            continue
        if verify_fn is not None and not verify_fn(k, h):
            continue
        leaves.append(merkle_leaf(last_block_id, h, k, acct))
    if not leaves:
        raise ValueError("no verified records to build a Merkle root from")
    if last_block_id is None:
        raise ValueError("record set carried no block_id")
    return build_merkle_root(leaves), int(int(last_block_id) / SEND_POW_BLOCK_DIVISOR)


# --------------------------------------------------------------------------- #
# Stage 2: :4446/send_pow  (the Merkle attestation after an accepted XEN11)    #
# --------------------------------------------------------------------------- #
def submit_superblock(encoded: str, key: str, account: str,
                      *,
                      last_block_url: str = LAST_BLOCK_URL,
                      url: str = SEND_POW_URL,
                      fetch_fn: Callable[[], Sequence[dict]] | None = None,
                      verify_fn: Callable[[str, str], bool] | None = _default_verifier,
                      timeout: int = 15) -> tuple[int, str] | None:
    """Second-stage send_pow attestation for an accepted XEN11 block.

    The node runs this after every XEN11 block that /verify accepts with 200 (the
    "superblock" print is cosmetic). It fetches the recent last-block set, rebuilds
    the Merkle root over the verified records, and POSTs:

        {account_address, block_id, merkle_root, key, hash_to_verify}

    to :4446/send_pow, where `key`/`hash_to_verify` are the JUST-MINED block's
    password and encoded PHC string, and the server argon2-verifies that pair
    before storing the root. Returns (status, body[:200]), or None if the feed
    yields no verifiable records (the node simply skips send_pow then).

    Non-custodial: `account` is the public 0x mining address, nothing else.
    `fetch_fn`/`verify_fn` are injectable so tests never hit the wire.
    """
    try:
        records = fetch_fn() if fetch_fn is not None else _get_json(last_block_url, timeout)
        merkle_root, block_id = merkle_root_from_records(records, verify_fn=verify_fn)
    except ValueError:
        return None  # nothing verifiable -> node skips the attestation
    except (urllib.error.URLError, OSError) as e:
        # last-block feed unreachable (e.g. the pre-X1 node host is gone): skip the
        # attestation rather than crash the mine loop. Never fatal to mining.
        return None
    payload = {
        "account_address": account,
        "block_id": block_id,
        "merkle_root": merkle_root,
        "key": key,
        "hash_to_verify": encoded,
    }
    return _post_json(url, payload, timeout)
