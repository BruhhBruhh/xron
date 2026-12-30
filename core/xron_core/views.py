# SPDX-License-Identifier: MIT
"""Selectable live "watch the miner mine" animations for a TTY.

A small menu of views renders the same Stats in different ways; the default is a
calm one-liner, with fancier opt-in animations:

    standard   calm one-liner (default)
    waterfall  Matrix-style digital rain, denser as the hashrate climbs
    spark      rolling hashrate sparkline

A LiveRenderer paints the chosen view in place at a fixed frame rate from a
background thread (so the animation is smooth regardless of how fast blocks are
hashed), scrolls timestamped block-found lines above it, and lets you switch view
live by pressing its number key. This is pure eye-candy for an interactive
terminal: when stdout is piped to a file the miner uses the plain, greppable
`display.fmt_tick` line instead (see __main__), so a redirected log is untouched.

Views are pure given their inputs (a Stats-like object + an injectable RNG), so
they unit-test with no terminal; LiveRenderer._paint writes to any stream and can
be driven frame-by-frame in a test without threads or termios.
"""
from __future__ import annotations

import random
import shutil
import sys
import threading
import time
from collections import deque
from typing import Callable

from . import display
from .display import B, BG, DIM, G, MAG, _c, _hms

_CURSOR_OFF = "\033[?25l"
_CURSOR_ON = "\033[?25h"
_CLR_DOWN = "\033[J"      # clear from cursor to end of screen
_CLR_EOL = "\033[K"


def _coins(st, color: bool) -> str:
    def seg(label: str, n: int) -> str:
        return _c(f"{label} {n}", (B + BG) if n else DIM, color)
    return "  ".join((seg("XNM", st.normal), seg("XUNI", st.xuni),
                      seg("SUPERS", st.superblocks)))


def _footer(st, color: bool) -> str:
    return ("  " + _c(f"⚡ {st.hashes_per_second:,.0f} H/s", B + G, color)
            + "   " + _coins(st, color)
            + "   " + _c(f"⬦ {display.xnm_mined(st):,.0f} XNM", B + G, color)
            + "   " + _c("⏱ " + _hms(st.elapsed), DIM, color)
            + "  " + _c(f"{st.attempts:,} attempts", DIM, color))


# ── views ──────────────────────────────────────────────────────────────────────
class View:
    name = "base"
    desc = ""

    def render(self, st, *, color: bool = True, width: int = 78,
               height: int = 12) -> list[str]:
        raise NotImplementedError


class StandardView(View):
    name = "standard"
    desc = "calm one-liner (default)"

    def __init__(self) -> None:
        self._spin = 0

    def render(self, st, *, color=True, width=78, height=12):
        self._spin += 1
        sp = display.SPINNER[self._spin % len(display.SPINNER)]
        lit = bool(st.normal or st.xuni or st.superblocks)
        return ["  " + _c(sp, MAG, color) + "   "
                + _c(f"{st.hashes_per_second:,.0f} H/s", B + G, color) + "    "
                + _c(f"XNM {st.normal}", (B + BG) if st.normal else (G if lit else DIM), color)
                + _c("   XUNI " + str(st.xuni), (B + BG) if st.xuni else DIM, color)
                + _c("   SUPERS " + str(st.superblocks), (B + BG) if st.superblocks else DIM, color)
                + _c(f"   ⬦ {display.xnm_mined(st):,.0f} XNM", B + G, color)]


class WaterfallView(View):
    name = "waterfall"
    desc = "Matrix-style digital rain"
    CHARS = "01<>|/\\{}[]#$%&*+=XUNISPRMabcdef"

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self._w = None
        self.heads: list[int] = []
        self.lens: list[int] = []

    def _ensure(self, width: int, rows: int) -> None:
        if self._w != width:
            self._w = width
            self.heads = [self.rng.randint(-rows, 0) for _ in range(width)]
            self.lens = [self.rng.randint(3, max(4, rows - 1)) for _ in range(width)]

    def render(self, st, *, color=True, width=78, height=12):
        rows = max(4, height - 1)
        self._ensure(width, rows)
        # denser, faster rain as the hashrate climbs (0..1)
        density = min(1.0, (st.hashes_per_second or 0) / 5000.0)
        for i in range(width):
            self.heads[i] += 1
            if (self.heads[i] - self.lens[i] > rows
                    and self.rng.random() < 0.03 + 0.25 * density):
                self.heads[i] = 0
                self.lens[i] = self.rng.randint(3, rows)
        grid = [[" "] * width for _ in range(rows)]
        cols = [[None] * width for _ in range(rows)]
        for i in range(width):
            h, ln = self.heads[i], self.lens[i]
            for t in range(ln):
                y = h - t
                if 0 <= y < rows:
                    grid[y][i] = self.rng.choice(self.CHARS)
                    cols[y][i] = (B + BG) if t == 0 else (G if t < ln // 2 else DIM)
        lines = []
        for y in range(rows):
            if color:
                lines.append("".join(
                    _c(grid[y][i], cols[y][i]) if grid[y][i] != " " and cols[y][i]
                    else grid[y][i] for i in range(width)))
            else:
                lines.append("".join(grid[y]))
        lines.append(_footer(st, color))
        return lines


class SparkView(View):
    name = "spark"
    desc = "rolling hashrate sparkline"
    BARS = "▁▂▃▄▅▆▇█"

    def __init__(self, maxlen: int = 72) -> None:
        self.samples: deque[float] = deque(maxlen=maxlen)

    def render(self, st, *, color=True, width=78, height=12):
        self.samples.append(float(st.hashes_per_second or 0))
        lo, hi = min(self.samples), max(self.samples)
        span = (hi - lo) or 1.0
        spark = "".join(
            self.BARS[min(len(self.BARS) - 1, int((v - lo) / span * (len(self.BARS) - 1)))]
            for v in self.samples)
        return [
            "",
            "  " + _c(spark, G, color),
            "",
            _footer(st, color),
        ]


# 5-row block font for the rising wordmark (only the glyphs we need)
_FONT = {
    "X": ("#...#", ".#.#.", "..#..", ".#.#.", "#...#"),
    "R": ("####.", "#...#", "####.", "#..#.", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", ".###."),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#"),
    "I": ("###", ".#.", ".#.", ".#.", "###"),
    "E": ("####", "#...", "###.", "#...", "####"),
}
_LETTER = "█"          # a lit wordmark pixel (detectable with color off)


def _word_rows(text: str) -> list[str]:
    """Render a word into 5 rows of '#'/space, letters 1 column apart."""
    rows = []
    for r in range(5):
        rows.append(" ".join(_FONT[ch][r] for ch in text))
    return rows


def _center(rows: list[str], width: int) -> list[str]:
    w = max(len(r) for r in rows)
    width = max(width, w)
    pad = (width - w) // 2
    return [" " * pad + r.ljust(w) + " " * (width - w - pad) for r in rows]


class RiserView(View):
    name = "riser"
    desc = "XRON / MINER rising through the stream"
    _BG = ".:'`·"

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self._frame = 0
        wmax = max(len(_word_rows("XRON")[0]), len(_word_rows("MINER")[0]))
        xron = _center(_word_rows("XRON"), wmax)
        miner = _center(_word_rows("MINER"), wmax)
        self._band = xron + [" " * wmax, " " * wmax] + miner   # XRON, gap, MINER
        self._bandw = wmax

    def render(self, st, *, color=True, width=78, height=12):
        rows = max(6, height - 1)
        period = rows + len(self._band) + 4
        off = self._frame
        self._frame += 1
        density = min(1.0, (st.hashes_per_second or 0) / 5000.0)
        bg_p = 0.04 + 0.12 * density
        start = (width - self._bandw) // 2
        lines = []
        for y in range(rows):
            bs = (y + off) % period
            trow = self._band[bs] if 0 <= bs < len(self._band) else None
            cells = []
            for x in range(width):
                bx = x - start
                lit = trow is not None and 0 <= bx < self._bandw and trow[bx] == "#"
                if lit:
                    cells.append(_c(_LETTER, B + BG, color))
                elif self.rng.random() < bg_p:
                    cells.append(_c(self.rng.choice(self._BG), DIM, color))
                else:
                    cells.append(" ")
            lines.append("".join(cells))
        lines.append(_footer(st, color))
        return lines


VIEW_CLASSES: list[type[View]] = [StandardView, WaterfallView, SparkView, RiserView]
VIEW_NAMES: list[str] = [c.name for c in VIEW_CLASSES]


def make_view(name: str) -> View:
    for c in VIEW_CLASSES:
        if c.name == name:
            return c()
    raise ValueError(f"unknown view {name!r}; choose from {', '.join(VIEW_NAMES)}")


def menu_lines(color: bool = True) -> list[str]:
    out = [_c("  available views:", DIM, color)]
    for i, c in enumerate(VIEW_CLASSES, 1):
        out.append("    " + _c(f"[{i}]", B + BG, color) + f" {c.name:<10} "
                   + _c(c.desc, DIM, color))
    return out


def hint_line(current: str, color: bool = True) -> str:
    parts = []
    for i, c in enumerate(VIEW_CLASSES, 1):
        tag = f"[{i}] {c.name}"
        parts.append(_c(tag, B + BG, color) if c.name == current else _c(tag, DIM, color))
    return "  " + "  ".join(parts) + _c("   · press a number to switch, Ctrl-C to stop", DIM, color)


# ── live renderer (fixed-fps, in-place, thread-driven) ──────────────────────────
class LiveRenderer:
    """Paint `view` in place from `get_stats()` at `fps`, scrolling posted event
    lines above the live block. Thread-driven so the animation is smooth no matter
    the hash cadence. Testable headless: pass interactive=False, out=a StringIO,
    size=(w, h), and call _paint() directly."""

    def __init__(self, get_stats: Callable[[], object], view: str = "standard", *,
                 out=None, color: bool = True, fps: int = 12,
                 size: tuple[int, int] | None = None, interactive: bool = True,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.get_stats = get_stats
        self.out = out or sys.stdout
        self.color = color
        self.fps = max(1, fps)
        self._size = size
        self.interactive = interactive
        self._sleep = sleep
        self._views = [c() for c in VIEW_CLASSES]
        self._idx = VIEW_NAMES.index(view) if view in VIEW_NAMES else 0
        self._events: deque[str] = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev_n = 0

    # public API ---------------------------------------------------------------
    def post_event(self, line: str) -> None:
        with self._lock:
            self._events.append(line)

    def set_view(self, idx: int) -> None:
        if 0 <= idx < len(self._views):
            self._idx = idx

    def current_view_name(self) -> str:
        return self._views[self._idx].name

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    # internals ------------------------------------------------------------------
    def _dims(self) -> tuple[int, int]:
        if self._size:
            return self._size
        s = shutil.get_terminal_size((80, 24))
        return min(s.columns, 100), min(max(s.lines - 6, 8), 16)

    def _drain(self) -> list[str]:
        with self._lock:
            evs = list(self._events)
            self._events.clear()
        return evs

    def _paint(self) -> None:
        st = self.get_stats()
        if st is None:
            return
        w, h = self._dims()
        frame = self._views[self._idx].render(st, color=self.color, width=w, height=h)
        o = self.out
        o.write("\r")
        if self._prev_n:
            o.write(f"\033[{self._prev_n}A")     # back to top of the live block
        evs = self._drain()
        if evs:
            o.write(_CLR_DOWN)
            for ev in evs:
                o.write(_CLR_EOL + ev + "\n")     # permanent, scrolls into history
        o.write(_CLR_DOWN)
        o.write("\n".join(frame) + "\n")          # cursor ends just below the block
        self._prev_n = len(frame)
        o.flush()

    def _run(self) -> None:
        self.out.write(_CURSOR_OFF)
        self.out.flush()
        raw = self._enter_raw() if self.interactive else None
        try:
            while not self._stop.is_set():
                self._paint()
                key = self._wait_key(1.0 / self.fps)
                if key and key.isdigit():
                    self.set_view(int(key) - 1)
        finally:
            if raw is not None:
                self._exit_raw(raw)
            self.out.write(_CURSOR_ON)
            self.out.flush()

    def _enter_raw(self):
        try:
            import termios
            import tty
        except ImportError:
            return None
        if not (hasattr(self.out, "isatty") and self.out.isatty()
                and sys.stdin.isatty()):
            return None
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        return (termios, fd, old)

    def _exit_raw(self, raw) -> None:
        termios, fd, old = raw
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    def _wait_key(self, timeout: float) -> str | None:
        if not self.interactive:
            self._sleep(timeout)
            return None
        try:
            import select
            if not sys.stdin.isatty():
                self._sleep(timeout)
                return None
            r, _, _ = select.select([sys.stdin], [], [], timeout)
            if r:
                return sys.stdin.read(1)
        except Exception:  # noqa: BLE001 — never let key handling crash the view
            self._sleep(timeout)
        return None
