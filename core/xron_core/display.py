# SPDX-License-Identifier: MIT
"""Human-facing CLI rendering for the miner.

Two surfaces from one set of pure string builders (no I/O, so they unit-test
without a terminal):

  * a TTY ("fun GUI"): a colorized ASCII banner plus a live single-line HUD with
    a spinner, elapsed clock, hashrate, and the running coin tallies — repainted
    in place with a carriage return. Block hits scroll above it as timestamped,
    highlighted lines.
  * a pipe/file (non-TTY): the same facts as plain ASCII, no escape codes, so a
    redirected log stays greppable (the fleet dashboard parses `attempts` and
    `H/s` out of it).

Coins are spelled out everywhere:
  normal XEN11 block -> XNM, XUNI[0-9] block -> XUNI, superblock -> SUPERS.
Every block-found line carries a local date+time stamp.
"""
from __future__ import annotations

import time
from typing import Protocol

# ── theme (stdlib ANSI; mirrors dashboard.py's hacker green) ───────────────────
G = "\033[32m"; BG = "\033[92m"; DIM = "\033[2m"; B = "\033[1m"; R = "\033[0m"
CY = "\033[36m"; YEL = "\033[33m"; MAG = "\033[95m"; RED = "\033[31m"
_CLR_EOL = "\033[K"          # erase to end of line (clean repaint after a block)

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"       # braille wheel

# tag (from protocol.classify) -> spelled-out coin label
COIN = {"normal": "XNM", "xuni": "XUNI", "super": "SUPERS"}
_ICON = {"normal": "⛏", "xuni": "✦", "super": "★"}


class _StatsLike(Protocol):  # just what we read off miner.Stats
    attempts: int
    normal: int
    xuni: int
    superblocks: int
    submitted: int
    @property
    def elapsed(self) -> float: ...
    @property
    def hashes_per_second(self) -> float: ...


# ── XNM production (block counts -> coins) ─────────────────────────────────────
# XNM follows a YEARLY halving ladder (10 -> 5 -> 2.5 -> 1.25 ...); only XNM
# halves — XUNI and X.BLK (super) awards are fixed. We are in year 4 -> 1.25.
# A superblock is a promoted XEN11 block, so it earns the XNM reward too; thus
# XNM produced = (normal + superblocks) XEN11 blocks x the block reward.
XNM_PER_BLOCK = 1.25


def xnm_mined(st: _StatsLike) -> float:
    """XNM coins produced so far from the XEN11 (normal+super) block count."""
    return (st.normal + st.superblocks) * XNM_PER_BLOCK


def _c(s: str, col: str, color: bool = True) -> str:
    return f"{col}{s}{R}" if color else s


def _hms(seconds: float) -> str:
    s = int(max(seconds, 0))
    return f"{s // 3600:d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def stamp(when: float | None = None) -> str:
    """Local YYYY-MM-DD HH:MM:SS."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))


def _short(addr: str) -> str:
    addr = addr or ""
    return addr if len(addr) <= 14 else f"{addr[:8]}…{addr[-4:]}"


# ── banner (printed once at start) ─────────────────────────────────────────────
_RULE = "═" * 52


def banner(account: str, difficulty: int, hasher: str, mode: str,
           *, color: bool = True) -> str:
    """Opening banner. `mode` is the human string from __main__ (contains
    'EXECUTE' when live-submitting, else dry-run)."""
    live = "EXECUTE" in mode
    mode_s = _c(" ● LIVE — submitting ", B + RED, color) if live \
        else _c(" ○ dry-run ", DIM, color)
    title = (_c("  ⛏  X R O N   M I N E R", B + BG, color)
             + _c("   ·   XNM · XUNI · SUPERS", DIM, color))
    rule = _c("  " + _RULE, DIM, color)
    info = (f"  account {_c(_short(account), CY, color)}   "
            f"difficulty {_c(f'{difficulty:,}', B + CY, color)}   "
            f"hasher {_c(hasher, G, color)}  {mode_s}")
    return title + "\n" + rule + "\n" + info


# ── block-found line ───────────────────────────────────────────────────────────
def fmt_found(tag: str, attempts: int, hash_suffix: str,
              *, color: bool = True, when: float | None = None) -> str:
    """A single highlighted, timestamped line for an accepted block.
    `hash_suffix` is the tail of the PHC string (e.g. res.encoded[-24:])."""
    coin = COIN.get(tag, tag.upper())
    icon = _ICON.get(tag, "⛏")
    ts = stamp(when)
    head = f"[{ts}] {icon}  {coin} BLOCK"
    rest = f"  after {attempts:,} attempts  ::  …{hash_suffix}"
    if not color:
        return head + rest
    return _c(f"[{ts}]", DIM) + " " + _c(f"{icon}  {coin} BLOCK", B + BG) \
        + _c(rest, DIM)


# ── live HUD line (repainted in place on a TTY) ────────────────────────────────
def fmt_tick(st: _StatsLike, *, color: bool = True, spin: int = 0) -> str:
    """One status line. Plain form keeps the `attempts` and `H/s` tokens the
    fleet dashboard greps for; coins are spelled out as XNM/XUNI/SUPERS."""
    hps = st.hashes_per_second
    if not color:
        return (f"  {st.attempts} attempts  {hps:,.1f} H/s  "
                f"XNM={st.normal} XUNI={st.xuni} SUPERS={st.superblocks}"
                f"  = {xnm_mined(st):,.2f} XNM")

    sp = SPINNER[spin % len(SPINNER)]

    def coin(label: str, n: int) -> str:
        return _c(f"{label} {n}", B + BG if n else DIM)

    return ("  " + _c(sp, MAG) + "  "
            + _c("⏱ " + _hms(st.elapsed), DIM) + "   "
            + _c(f"⚡ {hps:,.0f} H/s", B + G) + "   "
            + coin("XNM", st.normal) + _c(" · ", DIM)
            + coin("XUNI", st.xuni) + _c(" · ", DIM)
            + coin("SUPERS", st.superblocks) + "   "
            + _c(f"⬦ {xnm_mined(st):,.0f} XNM", B + G) + "   "
            + _c(f"{st.attempts:,} attempts", DIM))


def fmt_done(st: _StatsLike, *, color: bool = True) -> str:
    """Closing summary line."""
    mined = xnm_mined(st)
    body = (f"done: {st.attempts:,} attempts in {st.elapsed:.1f}s "
            f"= {st.hashes_per_second:,.1f} H/s | "
            f"XNM={st.normal} XUNI={st.xuni} SUPERS={st.superblocks} "
            f"= {mined:,.2f} XNM  submitted={st.submitted}")
    if not color:
        return body
    return _c("done: ", B) + _c(
        f"{st.attempts:,} attempts in {st.elapsed:.1f}s "
        f"= {st.hashes_per_second:,.1f} H/s", G) + _c(" | ", DIM) \
        + _c(f"XNM={st.normal} XUNI={st.xuni} SUPERS={st.superblocks}", B + BG) \
        + _c(f" = {mined:,.2f} XNM", B + G) \
        + _c(f"  submitted={st.submitted}", DIM)
