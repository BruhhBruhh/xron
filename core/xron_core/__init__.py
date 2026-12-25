# SPDX-License-Identifier: MIT
"""xron_core — a clean, MIT, dependency-light XENBLOCKS (XNM) miner core.

Layers:
  protocol   - the rules (Argon2 params, block patterns). Pure, no GPU/network.
  hasher     - the one interface; CPU reference now, CUDA kernel later.
  difficulty - live network memory_cost.
  submit     - the only outward side effect (POST /verify).
  miner      - the hash -> classify -> submit loop with stats.
  ops        - fleet operations (vast provisioning, miner control, chain reads,
               spend gate); the single source reused by the MCP server + dashboard.
  mcp_server - MCP stdio server exposing ops as spend-gated tools (`xron mcp`).
"""
from .config import MinerConfig
from .encoding import encode_phc
from .hasher import (
    Argon2CpuHasher,
    GpuHasher,
    HashResult,
    Hasher,
    cpu_raw_backend,
    cuda_raw_backend,
)
from .miner import Stats, mine
from .protocol import (
    Argon2Params,
    account_to_salt,
    classify,
    generate_key,
    is_normal_block,
    is_superblock,
    is_xuni_pattern,
)

__all__ = [
    "MinerConfig", "Hasher", "Argon2CpuHasher", "GpuHasher", "HashResult",
    "cpu_raw_backend", "cuda_raw_backend", "encode_phc",
    "Stats", "mine", "Argon2Params", "account_to_salt", "classify",
    "generate_key", "is_normal_block", "is_superblock", "is_xuni_pattern",
]
