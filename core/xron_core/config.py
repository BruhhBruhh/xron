# SPDX-License-Identifier: MIT
"""Miner configuration. VRAM is the engineering axis; objective is the dial."""
from __future__ import annotations

from dataclasses import dataclass

OBJECTIVES = ("fast", "effective", "balanced")


@dataclass
class MinerConfig:
    account: str                 # 0x EVM mining address (also the Argon2 salt)
    worker: int | None = None
    objective: str = "balanced"  # fast=max H/s | effective=max H/s per watt | balanced=knee
    vram_gb: float = 8.0         # working-set budget the tuner fits the batch into
    time_cost: int = 1
    parallelism: int = 1
    execute: bool = False        # True = submit real blocks; False = dry-run (no network)

    def __post_init__(self) -> None:
        if self.objective not in OBJECTIVES:
            raise ValueError(f"objective must be one of {OBJECTIVES}")
