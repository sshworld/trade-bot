"""V sleeve. A quote for UTC minute t reads closed contract bars through t−1."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from sys import float_info

import httpx

from .base import DataNotReady


class FormingMinuteNotPublished(DataNotReady):
    """The exchange has not published the new minute's opening price yet: retry the whole minute, keep resting quotes."""
from .bundle_v5_signals import DAY, true_range

QVOL_MIN = 0.8952299698488486
LIFE = 14 * DAY
HOLD = 3 * DAY
EXIT_POLICY = "v_exit_v1"
RESEARCH_START = 27875520  # 2023-01-01 00:00 UTC


def daily_atrs(bars):
    """Keyed by the day allowed to use the value. Wilder starts with the mean of 14 TRs."""
    result = {}
    ranges = true_range(bars)
    if len(ranges) >= 14:
        atr = sum(ranges[:14]) / 14
        for i in range(13, len(bars)):
            if i > 13:
                atr = (13 * atr + ranges[i]) / 14
            result[bars[i]["t"] + DAY] = atr
    return result


@dataclass
class Leg:
    anchor: int
    pivot: float
    extreme: float
    volume: float = 0.
    quote: float = 0.

    @classmethod
    def start(cls, side, b):
        return cls(b["t"], b["l"] if side > 0 else b["h"], b["h"] if side > 0 else b["l"])

    def add(self, side, b):
        self.extreme = max(self.extreme, b["h"]) if side > 0 else min(self.extreme, b["l"])
        if b["v"] > 0:
            self.volume += b["v"]
            self.quote += b["qv"]


@dataclass(frozen=True)
class Line:
    anchor: int
    confirmed: int
    side: int
    entry: float
    extreme: float


def weighted_stop(bars, side):
    """The first representative price whose cumulative base volume reaches q of the total."""
    return _quantile([(b["qv"] / b["v"], b["v"]) for b in bars if b["v"] > 0], side)


def _quantile(samples, side):
    samples.sort()
    if not samples:
        return math.nan
    target = (.2 if side > 0 else .8) * math.fsum(w for _, w in samples)
    cumulative = 0.
    for price, weight in samples:
        cumulative += weight
        if cumulative >= target:
            return price
    return samples[-1][0]


class Swing:
    """The current leg and the possible next pivot each carry their own sums back to the extreme.

    The journal stays constant-size even if a pivot predates its confirmation by months.
    Sleeve reconstructs the quantile distribution from closed klines for the active anchor.
    """

    def __init__(self, state=None):
        st = state or {}
        self.trend = st.get("trend", 0)
        self.confirmed = st.get("confirmed")
        for key in ("high", "low", "active"):
            setattr(self, key, Leg(**st[key]) if st.get(key) else None)

    def state(self):
        return dict(trend=self.trend, confirmed=self.confirmed,
                    high=asdict(self.high) if self.high else None, low=asdict(self.low) if self.low else None,
                    active=asdict(self.active) if self.active else None)

    def line(self, minute):
        a = self.active
        if a and self.confirmed < minute <= self.confirmed + LIFE and a.volume > 0:
            return Line(a.anchor, self.confirmed, self.trend, a.quote / a.volume, a.extreme)
        return None

    def advance(self, b, atr):
        """Close one minute. A wick cannot tell us whether an exchange order filled."""
        t = b["t"]
        if self.active:
            if t > self.confirmed + LIFE:
                self.active = None
            else:
                self.active.add(self.trend, b)
        if self.trend >= 0:
            if self.high is None or b["h"] > self.high.pivot:
                self.high = Leg.start(-1, b)
            self.high.add(-1, b)
        if self.trend <= 0:
            if self.low is None or b["l"] < self.low.pivot:
                self.low = Leg.start(1, b)
            self.low.add(1, b)
        up = self.trend <= 0 and b["c"] - self.low.pivot >= 2 * atr
        down = self.trend >= 0 and self.high.pivot - b["c"] >= 2 * atr
        if up and down:  # own_lines.detect tie-break, including equal timestamps
            up = self.high.anchor > self.low.anchor
            down = not up
        if up or down:
            self.trend = 1 if up else -1
            self.confirmed = t
            self.active = self.low if up else self.high
            self.high, self.low = (Leg.start(-1, b), None) if up else (None, Leg.start(1, b))
            (self.high or self.low).add(-self.trend, b)


def sync_extreme(bounds, b, atr):
    """Find a minute whose trend AND extreme are independent of history before a cold-start window.

    For every possible incoming uptrend track the interval of possible highs, likewise lows for
    a downtrend. Survivors retain their extreme; reversals reset it to this bar. Merging intervals
    can delay certainty. A single remaining direction with a fresh strict extreme is conclusive.
    """
    up, down = bounds
    h, l, c = b["h"], b["l"], b["c"]
    reversal = 2 * atr
    highs, lows = [], []
    if up:
        lo, hi = max(up[0], h), max(up[1], h)
        if hi - c >= reversal:
            lows.append((l, l))
        if lo - c < reversal:
            highs.append((lo, min(hi, math.nextafter(c + reversal, math.inf))))
    if down:
        lo, hi = min(down[0], l), min(down[1], l)
        if c - lo >= reversal:
            highs.append((h, h))
        if c - hi < reversal:
            lows.append((max(lo, math.nextafter(c - reversal, -math.inf)), hi))
    def envelope(ranges):
        return (min(x[0] for x in ranges), max(x[1] for x in ranges)) if ranges else None
    side = 0
    if not lows and (not up or h > up[1]):
        side = 1
    elif not highs and (not down or l < down[0]):
        side = -1
    return (envelope(highs), envelope(lows)), side


def v_floor_qty(qty, price, distance, step, min_qty, min_notional, wallet, floor_pct):
    """Raise a V quantity under the exchange minimum to the smallest valid lot if that stop loss fits floor_pct."""
    if floor_pct <= 0 or (qty >= min_qty and qty * price >= min_notional):
        return qty
    lots = (max(0, min_notional / price - min_qty) / step).to_integral_value(rounding=ROUND_CEILING)
    lifted = min_qty + lots * step                    # LOT_SIZE: (qty − minQty) % stepSize == 0
    return lifted if lifted * distance <= wallet * floor_pct / 100 else qty


def candidate(sym, i, line, q, current, atr, tick):
    s = line.side
    if not (atr > 0 and abs(current - line.entry) <= atr):
        return None, "out_of_range"
    unit = Decimal(str(tick))
    def price(px):
        return float((Decimal(str(px)) / unit).to_integral_value(rounding=ROUND_HALF_UP) * unit)
    e, sl = price(line.entry), price(q)
    tp = price(line.extreme - .1 * (line.extreme - e))
    d, g = s * (e - sl), s * (tp - e)
    if not (e > 0 and sl > 0 and tp > 0 and d > 0 and g > 0
            and d + e * 1e-13 >= .012 * e and g + e * 1e-13 >= 1.5 * d):
        return None, "geometry"
    return dict(g=5, sym=sym, i=i, sd=s, e=e, sl=sl, tp=tp, L=5., last=i + HOLD,
                info=dict(anchor=line.anchor, confirmed=line.confirmed, avwap=line.entry, q=q,
                          extreme=line.extreme, atr=atr)), ""


class Sleeve:
    """Closed-history adapter for the six bundle symbols. The driver snapshots states with its book."""

    def __init__(self, market, states=None, *, qvol_min=QVOL_MIN):
        self.market = market
        self.states = states or {}
        self.daily = {}
        self.samples = {}
        self.qvol_min = qvol_min
        self.last_close = {}  # display only: /signals uses the closed contract candle, without a REST read

    def _atrs(self, sym, day):
        cached = self.daily.get(sym)
        if cached is None or cached[0] != day:
            # Same UTC origin and arithmetic seed as own_lines. No forming daily candle.
            n = max(14, (day - RESEARCH_START) // DAY)
            bars = self.market.klines(sym, DAY, day, n)
            if (len(bars) != n or any(b["t"] != day - (n-k)*DAY or b.get("forming") or not b.get("ok", True)
                                      for k, b in enumerate(bars))):
                raise DataNotReady(f"{sym} V daily close before {day}")
            self.daily[sym] = day, daily_atrs(bars)
        return self.daily[sym][1]

    def _minutes(self, sym, start, end):
        while start < end:
            stop = min(end, (start // DAY + 1) * DAY)
            bars = self.market.klines(sym, 1, stop, stop - start)
            if not bars or bars[-1]["t"] != stop - 1:
                last = self.market.bar(sym, stop - 1)
                if not last or last.get("t") != stop - 1 or last.get("ok", True) or last.get("forming"):
                    raise DataNotReady(f"{sym} V closed minutes through {stop - 1}")
                bars = [*bars, last]  # the closed tape explicitly records the missing tail minute
            for b in bars:
                if start <= b["t"] < stop:
                    yield b
            start = stop

    @staticmethod
    def _start(start, known):
        st = {"next": start, "swing": {}}
        if not known:
            st.update(start=start, bounds=[(0., float_info.max), (0., float_info.max)])
        return st

    @staticmethod
    def _advance(st, swing, b, atr):
        if "bounds" in st:
            st["bounds"], side = sync_extreme(st["bounds"], b, atr)
            if side:
                del st["bounds"]
                st["sync"] = b["t"]
                swing.trend = side
                leg = Leg.start(-side, b)
                leg.add(-side, b)
                if side > 0:
                    swing.high = leg
                else:
                    swing.low = leg
            return None
        swing.advance(b, atr)
        if "sync" in st and (swing.confirmed is not None or b["t"] > st["sync"] + LIFE):
            st.pop("start", None)
            del st["sync"]

    def _qvol_sum(self, sym, start, end, total=0.):
        count = 0
        first = min(end, start + (-start % 60))
        last = max(first, end - end % 60)
        hours = [(lo, min(last, lo + 1000 * 60), 60) for lo in range(first, last, 1000 * 60)]
        spans = [(start, first, 1), *hours, (last, end, 1)]
        for lo, hi, step in spans:
            if lo >= hi:
                continue
            rows = self._qvol_rows(sym, step, lo, hi)
            for t, qv in rows:
                if math.isfinite(qv):
                    total += qv
                    # Counting 60 per hour differs from the reference only for missing minutes within that hour.
                    count += step
        return total, count

    def _qvol_rows(self, sym, step, lo, hi):
        rows = self.market.qvol_rows(sym, step, lo, hi)
        if len(rows) == (hi - lo) // step and [t for t, _ in rows] == list(range(lo, hi, step)):
            return rows
        # A short page is either a transient reply or minutes the exchange never published.
        # The same timestamps twice in a row are taken as a real gap; the reference skips missing minutes too.
        again = self.market.qvol_rows(sym, step, lo, hi)
        times = [t for t, _ in again]
        if times == list(range(lo, hi, step)):
            return again
        if (not again or times != [t for t, _ in rows] or times != sorted(set(times))
                or any(not lo <= t < hi or (t - lo) % step for t in times)):
            raise DataNotReady(f"{sym} V qvol incomplete range {lo}..{hi}")
        return again

    def _qvol(self, sym, line):
        a, conf = line.anchor, line.confirmed
        cached = self.states.get(sym, {}).get("qvol")
        if cached and cached[:2] == [a, conf]:
            return cached[2] if cached[2] is not None else math.nan
        start = max(RESEARCH_START, a - 30 * DAY)
        try:
            base, n_base = self._qvol_sum(sym, start, a)
            total, n_leg = self._qvol_sum(sym, a, conf + 1, base)
        except httpx.RequestError as exc:
            raise DataNotReady(f"{sym} V qvol through {conf}") from exc
        leg_rate = (total - base) / max(n_leg, 1)
        base_rate = base / n_base if n_base > 1000 else math.nan
        ratio = leg_rate / base_rate if base_rate > 0 else math.nan
        self.states.setdefault(sym, {})["qvol"] = [a, conf, ratio if math.isfinite(ratio) else None]
        return ratio

    def _stop(self, sym, line, end, last_bar):
        # One distribution per symbol. A restart, rollback or new pivot rebuilds from closed bars.
        cached = self.samples.get(sym)
        if cached and cached[:2] == (line.anchor, end):
            return _quantile(cached[2], line.side)
        if cached and cached[:2] == (line.anchor, end - 1):
            samples = cached[2]
            if last_bar.get("ok", True) and last_bar["v"] > 0:
                samples.append((last_bar["qv"] / last_bar["v"], last_bar["v"]))
        else:
            samples = []
            for b in self._minutes(sym, line.anchor, end):
                if b.get("forming"):
                    raise DataNotReady(f"{sym} forming V distribution bar at {b['t']}")
                if b.get("ok", True) and b["v"] > 0:
                    samples.append((b["qv"] / b["v"], b["v"]))
        self.samples[sym] = line.anchor, end, samples
        return _quantile(samples, line.side)

    def signal(self, sym, i, filled=None):
        t = i - 1
        day = t - t % DAY
        quote_day = i - i % DAY
        atrs = self._atrs(sym, quote_day)
        if day not in atrs:
            return None, "atr_warmup"
        first = min(atrs)
        if sym not in self.states:
            start = max(first, day - LIFE)
            self.states[sym] = self._start(start, start == first)
        st = self.states[sym]
        swing = Swing(st["swing"])
        if st["next"] > i:
            raise DataNotReady(f"{sym} V checkpoint is later than minute {i}")
        # Cold/re-enabled: replay one closed day per symbol and decision until caught up.
        # Start farther back if the incoming swing still matters.
        if st["next"] < t:
            end = min(t, (st["next"] // DAY + 1) * DAY)
            for b in self._minutes(sym, st["next"], end):
                if b.get("forming"):
                    raise DataNotReady(f"{sym} forming V history at {b['t']}")
                if b.get("ok", True) and b["t"] - b["t"] % DAY in atrs:
                    self._advance(st, swing, b, atrs[b["t"] - b["t"] % DAY])
                st["next"] = b["t"] + 1
            st["swing"] = swing.state()
            if end < t:
                return None, "history_warmup"
        if "start" in st:
            start = max(first, st["start"] - LIFE)
            self.states[sym] = self._start(start, start == first)
            return None, "history_warmup"
        b = self.market.bar(sym, t)
        if b is None or b["t"] != t or b.get("forming"):
            raise DataNotReady(f"{sym} V closed minute {t}")
        if not b.get("ok", True):
            # own_lines skips missing closes and retains the previous leg and volume.
            st["next"] = i
            return None, "bar_gap"
        if st["next"] == t:
            self._advance(st, swing, b, atrs[day])
            st.update(swing=swing.state(), next=i)
        self.last_close[sym] = (t, b["c"])
        line = swing.line(i)
        if line is None or (filled is not None and line.confirmed <= filled):
            return None, ""
        if self.qvol_min and self._qvol(sym, line) < self.qvol_min:
            return None, "weak_leg_volume"
        atr = atrs.get(quote_day, 0.)
        opening = self.market.bar(sym, i, forming=True)
        if opening is None:
            raise FormingMinuteNotPublished(f"{sym} V forming minute {i}")
        if opening["t"] != i or not opening.get("ok", True):
            return None, "no_current_price"
        current = opening["o"]
        if abs(current - line.entry) > atr:
            return None, "out_of_range"
        f = self.market.filters(sym)
        if f is None:
            return None, "no_filters"
        quote, why = candidate(sym, i, line, self._stop(sym, line, i, b), current, atr, f[3])
        if quote:
            quote["filters"] = f
        return quote, why
