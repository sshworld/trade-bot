"""Validated contract candles. A single background worker owns each SQLite connection."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import SOURCE
from .levels import history

MINUTE = 60_000
DAY = 1440
START = 26_297_280   # 2020-01-01 UTC
ORIGIN = 27_875_520  # 2023-01-01 UTC
BAR = np.dtype([("start", "<i8"), ("end", "<i8"), *[(k, "<f8") for k in "ohlc"]])


def candles(rows):
    return np.array([tuple(row) for row in rows], dtype=BAR)


def group(bars, step):
    if not len(bars):
        return bars.copy()
    starts = bars["start"]
    if step == "month":
        months = starts.astype("datetime64[m]").astype("datetime64[M]")
        left = months.astype("datetime64[m]").astype("int64")
        right = (months + np.timedelta64(1, "M")).astype("datetime64[m]").astype("int64")
    else:
        offset = 3 * DAY if step == 7 * DAY else 0
        left = starts - (starts + offset) % step
        right = left + step
    ix = np.r_[0, np.flatnonzero(np.diff(left)) + 1]
    ends = np.r_[ix[1:], len(bars)]
    duration = bars["end"] - starts
    complete = np.add.reduceat(duration, ix) == right[ix] - left[ix]
    return candles(zip(left[ix][complete], right[ix][complete], bars["o"][ix][complete],
                       np.maximum.reduceat(bars["h"], ix)[complete], np.minimum.reduceat(bars["l"], ix)[complete],
                       bars["c"][ends - 1][complete]))


class CandleCache:
    def __init__(self, path, manifest=None):
        self.manifest = manifest
        self.source = SOURCE if manifest is None else SOURCE + ":" + manifest["fingerprint"]
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS bar (
                sym TEXT, span INTEGER, t INTEGER, o REAL, h REAL, l REAL, c REAL,
                PRIMARY KEY(sym,span,t)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS cursor (
                sym TEXT, span INTEGER, end INTEGER, fingerprint TEXT, source TEXT,
                PRIMARY KEY(sym,span)) WITHOUT ROWID;
        """)

    def cursor(self, sym, span, first):
        row = self.db.execute("SELECT end,source FROM cursor WHERE sym=? AND span=?", (sym, span)).fetchone()
        if row and row[1] != self.source:
            raise ValueError("LINE cache version mismatch")
        return row[0] if row else first

    def read(self, sym, span, start, end):
        rows = self.db.execute("SELECT t,t+span,o,h,l,c FROM bar WHERE sym=? AND span=? AND t>=? AND t+span<=? ORDER BY t",
                               (sym, span, start, end))
        return candles(rows)

    def append(self, sym, span, rows, first, until):
        """Atomically check overlaps and continuity, derive complete UTC hours, advance source cursor."""
        cursor = self.cursor(sym, span, first)
        fresh = []
        prev = None
        for row in rows:
            ms = int(row["open_time"])
            t = ms // MINUTE
            values = tuple(float(row[k]) for k in ("open", "high", "low", "close"))
            o, h, low, c = values
            if (ms % (span * MINUTE) or row["close_time"] + 1 != ms + span * MINUTE or t + span > until
                    or t < first or (prev is not None and t < prev) or not all(np.isfinite(values))
                    or low <= 0 or low > min(o, c) or h < max(o, c)):
                raise ValueError(f"{sym} invalid or unclosed candle at {t}")
            if t == prev:
                if values != previous_values:
                    raise ValueError(f"{sym} conflicting duplicate at {t}")
                continue
            prev, previous_values = t, values
            if t < cursor:
                old = self.db.execute("SELECT o,h,l,c FROM bar WHERE sym=? AND span=? AND t=?", (sym, span, t)).fetchone()
                if old != values:
                    raise ValueError(f"{sym} source conflict at {t}")
                continue
            if t != cursor:
                raise ValueError(f"{sym} missing {span}m candle at {cursor}")
            fresh.append((sym, span, t, *values))
            cursor += span
        if fresh:
            with self.db:
                self.db.executemany("INSERT INTO bar VALUES(?,?,?,?,?,?,?)", fresh)
                if self.manifest:
                    source = self.manifest["symbols"][sym]
                    blocks = [source["daily"]] if span == DAY else source["minutes"]
                    for start, end, expected in blocks:
                        if fresh[0][2] < end <= cursor:
                            values = self.read(sym, span, start, end)
                            if hashlib.sha256(values.tobytes()).hexdigest() != expected:
                                raise ValueError(f"{sym} research OHLC mismatch [{start},{end})")
                if span == 1:
                    closed = group(self.read(sym, 1, fresh[0][2] // 60 * 60, cursor), 60)
                    self.db.executemany("INSERT INTO bar VALUES(?,?,?,?,?,?,?)",
                                        ((sym, 60, int(b["start"]), *(float(b[k]) for k in "ohlc")) for b in closed))
                old = self.db.execute("SELECT fingerprint FROM cursor WHERE sym=? AND span=?", (sym, span)).fetchone()
                digest = hashlib.sha256((old[0] if old else SOURCE).encode())
                digest.update(candles((t, t + span, *v) for _, _, t, *v in fresh).tobytes())
                self.db.execute("INSERT OR REPLACE INTO cursor VALUES(?,?,?,?,?)", (sym, span, cursor, digest.hexdigest(), self.source))
        return cursor

    def frames(self, sym, end):
        hours = self.read(sym, 60, ORIGIN, end)
        days = np.concatenate((self.read(sym, DAY, START, min(ORIGIN, end)), group(hours, DAY)))
        return {"1h": hours, "4h": group(hours, 240), "1D": days,
                "1W": group(days, 7 * DAY), "1M": group(days, "month")}


@dataclass
class View:
    sym: str
    minute: int
    snapshot: object
    bar: tuple
    hour_bar: tuple
    # High/low of completed minutes since the previous published view (post-entry only).
    high: float
    low: float
    reviews: tuple = ()


class HistoryFeed:
    """One bounded page per turn. REST, historical replay and disk I/O stay off the engine thread."""
    def __init__(self, path, exchange):
        self.path, self.ex = path, exchange
        self.snapshots = {}
        raw = Path(__file__).with_name("source_manifest.json").read_bytes()
        self.manifest = dict(json.loads(raw), fingerprint=hashlib.sha256(raw).hexdigest())

    def fetch(self, sym, minute, onboard_ms, event_bar, extreme_since, reviewed_through=None, recheck=None):
        cache = CandleCache(self.path, self.manifest)
        try:
            onboard = onboard_ms // MINUTE
            for span, first, end in ((DAY, max(START, onboard // DAY * DAY), ORIGIN),
                                     (1, max(ORIGIN, (onboard_ms + MINUTE - 1) // MINUTE), minute)):
                cursor = cache.cursor(sym, span, first)
                if cursor < end:
                    if span == 1 and event_bar and event_bar["open_time"] == cursor * MINUTE and cursor + 1 == end:
                        rows = [event_bar]
                    else:
                        rows = self.ex.line_klines(sym, "1d" if span == DAY else "1m", cursor * MINUTE, end * MINUTE - 1)
                    if not rows or cache.append(sym, span, rows, first, end) <= cursor:
                        raise ValueError(f"{sym} history unavailable at {cursor}")
                    if cache.cursor(sym, span, first) < end:
                        return None
                elif span == 1 and event_bar and event_bar["open_time"] // MINUTE + 1 == minute:
                    cache.append(sym, span, [event_bar], first, end)
            if recheck is not None:
                rows = self.ex.line_klines(sym, "1m", recheck*MINUTE, (recheck+1)*MINUTE-1)
                if len(rows) != 1 or rows[0]["open_time"] != recheck*MINUTE:
                    raise ValueError(f"{sym} missing authoritative minute {recheck}")
                cache.append(sym, 1, rows, first, minute)
            four = minute - minute % 240
            snap = self.snapshots.get(sym)
            first_review = four if reviewed_through is None else min(four, (reviewed_through//240+1)*240)
            if snap is None or snap.time != four or first_review < four:
                snapshots = history(cache.frames(sym, four), first_review, four)
                snap = snapshots.get(four)
                if snap is None:
                    raise ValueError(f"{sym} incomplete four-hour history")
                self.snapshots[sym] = snap
            else:
                snapshots = {four: snap}
            reviews = []
            if reviewed_through is not None:
                for t, boundary in snapshots.items():
                    if t > reviewed_through:
                        closed = cache.read(sym, 1, max(reviewed_through, t-240), t)
                        if len(closed):
                            reviews.append((boundary, float(closed["h"].max()), float(closed["l"].min())))
            hour = minute // 60 * 60
            last = cache.read(sym, 1, minute - 1, minute)
            at_hour = cache.read(sym, 1, hour - 1, hour)
            if not len(last) or not len(at_hour):
                raise ValueError(f"{sym} missing closed minute")
            extreme = cache.read(sym, 1, min(minute - 1, extreme_since), minute) if extreme_since is not None else last
            def ohlc(row):
                return tuple(float(row[k]) for k in "ohlc")
            return View(sym, minute, snap, ohlc(last[0]), ohlc(at_hour[0]),
                        float(extreme["h"].max()), float(extreme["l"].min()), tuple(reviews))
        finally:
            cache.db.close()
