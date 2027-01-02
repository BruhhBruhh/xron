# SPDX-License-Identifier: MIT
"""Hashers — the one interface the whole engine is built around.

`Hasher` is the contract. The CPU reference implementation is correct and slow;
it IS the spec a GPU kernel must match byte-for-byte. The GPU hasher is a stub
here: the CUDA kernel computes argon2id over a big batch and returns the same
PHC-encoded strings, behind this identical interface. The VRAM/objective
auto-tuner (see DESIGN.md) lives inside the GPU hasher, sizing batch x lanes to
the working-set budget — the protocol layer never needs to know the GPU exists.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass

from typing import Callable, Sequence

from .encoding import encode_phc
from .protocol import Argon2Params, generate_key

try:
    from argon2.low_level import Type, hash_secret, hash_secret_raw
    _HAVE_ARGON2 = True
except Exception:  # pragma: no cover - env without argon2-cffi
    _HAVE_ARGON2 = False

# A raw backend hashes many keys (fixed salt) and returns their raw digests.
# The GPU kernel is one of these; a CPU one (below) lets us test the path offline.
RawBatchFn = Callable[[bytes, Argon2Params, Sequence[str]], list[bytes]]


@dataclass
class HashResult:
    key: str       # the password that produced this hash (submitted as "key")
    encoded: str   # the PHC-encoded argon2id string that gets pattern-matched
    grind: int | None = None  # challenge-mode grind counter (None in inherit mode)


# A key factory turns a grind counter into the argon2 password. In inherit mode it
# is None (keys are random, via generate_key). In sovereign/challenge mode the
# caller passes `lambda g: challenge_key(chal, rigID, account, g)` so each attempt
# commits the epoch challenge; the grind is carried on HashResult so the verifier
# can re-derive the key (challenge.py, protocol.challenge_key).
KeyFn = Callable[[int], str]


class Hasher(abc.ABC):
    name = "base"

    @abc.abstractmethod
    def hash_one(self, salt: bytes, params: Argon2Params) -> HashResult:
        ...

    def hash_batch(self, salt: bytes, params: Argon2Params, n: int) -> list[HashResult]:
        """Default = n sequential hashes. GPU overrides this with one kernel launch."""
        return [self.hash_one(salt, params) for _ in range(n)]


class Argon2CpuHasher(Hasher):
    """Reference hasher: correct, portable, slow. Uses argon2-cffi (same C lib
    as the reference miner's passlib backend), so the encoded output is identical."""
    name = "cpu-argon2"

    def __init__(self, key_fn: KeyFn | None = None) -> None:
        if not _HAVE_ARGON2:
            raise RuntimeError("argon2-cffi not installed - `pip install argon2-cffi`")
        self._key_fn = key_fn
        self._grind = 0

    def hash_one(self, salt: bytes, params: Argon2Params) -> HashResult:
        if self._key_fn is not None:
            g = self._grind
            self._grind += 1
            key = self._key_fn(g)
        else:
            g = None
            key = generate_key()
        encoded = hash_secret(
            key.encode(), salt,
            time_cost=params.time_cost,
            memory_cost=params.memory_cost,
            parallelism=params.parallelism,
            hash_len=params.hash_len,
            type=Type.ID,
            version=params.version,
        ).decode()
        return HashResult(key=key, encoded=encoded, grind=g)


def cpu_raw_backend(salt: bytes, params: Argon2Params, keys: Sequence[str]) -> list[bytes]:
    """Reference RAW backend (argon2-cffi). Stands in for the GPU kernel so the
    whole GPU path can be tested offline — it must return identical digests."""
    if not _HAVE_ARGON2:
        raise RuntimeError("argon2-cffi not installed")
    return [hash_secret_raw(k.encode(), salt, time_cost=params.time_cost,
                            memory_cost=params.memory_cost, parallelism=params.parallelism,
                            hash_len=params.hash_len, type=Type.ID, version=params.version)
            for k in keys]


def cuda_raw_backend(*_: object, **__: object) -> list[bytes]:
    """The native CUDA backend: argon2-gpu (gitlab.com/omos/argon2-gpu, MIT,
    Argon2id) computes a batch of raw argon2id digests per launch. Built on a GPU
    rig via core/gpu/build_rig.sh and bound through core/gpu/ (ctypes or the glue
    binary). Not available until that lib is compiled on the target card."""
    raise NotImplementedError("CUDA backend not built yet - run core/gpu/build_rig.sh on a GPU rig")


class GpuHasher(Hasher):
    """The accelerator path. Identical contract to the CPU hasher; the heavy,
    memory-hard work is done by a RAW batch backend (the argon2-gpu CUDA kernel),
    and THIS class owns only the cheap part: generate keys, PHC-encode the raw
    digests (encode_phc, proven equal to argon2-cffi), and hand them up to the
    classifier. The VRAM/objective auto-tuner sizes `batch` to the card.

    Pass any RawBatchFn: `cpu_raw_backend` for offline tests, `cuda_raw_backend`
    (or a ctypes-bound libargon2-cuda) for real speed.
    """
    name = "gpu-cuda"

    def __init__(self, raw_batch_fn: RawBatchFn = cuda_raw_backend, batch: int = 4096,
                 key_fn: KeyFn | None = None) -> None:
        self._raw = raw_batch_fn
        self.batch = batch
        self._key_fn = key_fn
        self._grind = 0

    def hash_batch(self, salt: bytes, params: Argon2Params, n: int) -> list[HashResult]:
        if self._key_fn is not None:
            grinds = list(range(self._grind, self._grind + n))
            self._grind += n
            keys = [self._key_fn(g) for g in grinds]
        else:
            grinds = [None] * n
            keys = [generate_key() for _ in range(n)]
        raws = self._raw(salt, params, keys)
        return [HashResult(key=k, encoded=encode_phc(r, salt, params), grind=g)
                for k, r, g in zip(keys, raws, grinds)]

    def hash_one(self, salt: bytes, params: Argon2Params) -> HashResult:
        return self.hash_batch(salt, params, 1)[0]
