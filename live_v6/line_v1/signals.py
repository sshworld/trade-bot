"""Signal calculations on closed bars; NumPy is the only external dependency."""
from dataclasses import dataclass
from typing import NamedTuple
from decimal import Decimal
from functools import lru_cache
import math

import numpy as np


@dataclass(frozen=True, slots=True)
class Settings:
    score: int = 4
    reward: float = 1.5
    margin: float = .25
    fill: str = 'L'
    exit: str = 'E1'
    direction: str = 'structure'
    use_rsi: bool = True


class Market(NamedTuple):
    price: float
    atr: float
    daily_atr: float
    rsi: float
    tide: int
    structure: int


class Plan(NamedTuple):
    key: int
    pivots: frozenset
    side: int
    entry: float
    stop: float
    tp: float
    atr: float
    score: int
    trend: bool
    edge: float | None = None


def smooth(x, period, alpha):
    """Seed with the first full simple mean, preserve the warm-up as NaN."""
    out = np.full(len(x), np.nan)
    first = np.flatnonzero(np.isfinite(x))
    if not len(first):
        return out
    i = int(first[0]) + period - 1
    if i >= len(x):
        return out
    out[i] = np.mean(x[i-period+1:i+1])
    for j in range(i + 1, len(x)):
        out[j] = out[j-1] + alpha * (x[j] - out[j-1])
    return out


def atr(bars, period=14):
    if not len(bars):
        return np.empty(0)
    h, l, c = (bars[k] for k in 'hlc')
    prev = np.r_[c[0], c[:-1]]
    return smooth(np.maximum(h - l, np.maximum(abs(h - prev), abs(l - prev))),
                  period, 1 / period)


def rsi(c, period=14):
    change = np.diff(c, prepend=np.nan)
    gain = smooth(np.maximum(change, 0), period, 1 / period)
    loss = smooth(np.maximum(-change, 0), period, 1 / period)
    with np.errstate(divide='ignore', invalid='ignore'):
        return np.where(gain + loss == 0, 50., 100 * gain / (gain + loss))


def weekly_tide(c):
    macd = smooth(c, 12, 2/13) - smooth(c, 26, 2/27)
    hist = macd - smooth(macd, 9, 2/10)
    delta = np.diff(hist, prepend=np.nan)
    return np.nan_to_num(np.sign(delta)).astype(int)


def structure(lows, highs):
    if len(lows) < 2 or len(highs) < 2:
        return 0
    a = np.sign(lows[-1] - lows[-2])
    b = np.sign(highs[-1] - highs[-2])
    return int(a) if a == b else 0


@lru_cache(maxsize=64)
def tick_decimals(tick):
    return max(0, -Decimal(str(tick)).normalize().as_tuple().exponent)


def tick_price(value, tick, up):
    units = value / tick
    # Remove arithmetic noise at an integral tick, then emit the exchange decimal.
    nearest = round(units)
    if abs(units-nearest) <= 2 * math.ulp(units):
        units = nearest
    count = math.ceil(units) if up else math.floor(units)
    return round(count * tick, tick_decimals(tick))


def next_target(zones, side, reference, atr4, score, tick):
    edges = [z.lo if side == 1 else z.hi for z in zones
             if z.role != side and z.score >= score
             and side * ((z.lo if side == 1 else z.hi) - reference) > 0]
    if not edges:
        return None
    edge = min(edges) if side == 1 else max(edges)
    return tick_price(edge - side * .1 * atr4, tick, up=side < 0)


def update_target(old, zones, side, price, entry, atr4, score, tick):
    target = next_target(zones, side, price, atr4, score, tick)
    return target if target is not None and side * (target - entry) > 0 else old


def trailing_stop(old, side, extreme, atr4, tick):
    new = tick_price(extreme - side * 3 * atr4, tick, up=side < 0)
    return max(old, new) if side == 1 else min(old, new)


def nearby_entries(zones, price, daily_atr):
    return tuple(z for z in zones if z.role and
                 abs(price - (z.hi if z.role == 1 else z.lo)) <= 3 * daily_atr)


def plans(zones, market, cfg, tick, used=frozenset(), *, entries=None):
    """Price approach is applied separately so that an inside zone can wait for clearance."""
    if not market.atr > 0:
        return ()
    result = []
    for z in nearby_entries(zones if entries is None else entries, market.price, market.daily_atr):
        s = z.role
        if not s or z.score < cfg.score or z.pivots <= used:
            continue
        if cfg.direction != 'none' and market.tide != s:
            continue
        if cfg.direction == 'structure' and market.structure == -s:
            continue
        if cfg.use_rsi and not s * (market.rsi - 50) < 0:
            continue
        entry = tick_price(z.hi if s == 1 else z.lo, tick, up=s < 0)
        far = z.lo if s == 1 else z.hi
        stop = tick_price(far - s * cfg.margin * market.atr, tick, up=s < 0)
        tp = next_target(zones, s, entry, market.atr, cfg.score, tick)
        risk = s * (entry - stop)
        if tp is None or risk <= 0 or s * (tp - entry) < cfg.reward * risk:
            continue
        result.append(Plan(z.key, z.pivots, s, entry, stop, tp, market.atr, z.score, z.trend,
                           z.hi if s == 1 else z.lo))
    return tuple(result)


def approach(candidates, price, waiting=frozenset(), previous_bar=None, *,
             daily_atr=math.inf, unchanged=None, resting=None):
    """Choose by raw edge distance, score and stable ID on each arming path."""
    blocked, ready = set(), []
    for p in candidates:
        identity = (p.key, p.side)
        edge = p.entry if p.edge is None else p.edge
        distance = p.side * (price - edge)
        reach = distance
        if previous_bar is not None and (unchanged is None or identity in unchanged):
            extreme = previous_bar[1] if p.side == 1 else previous_bar[2]
            reach = max(reach, p.side * (extreme-edge))
        if p != resting and (distance <= 0 or (identity in waiting and reach <= .25 * p.atr)):
            blocked.add(identity)
        elif abs(distance) <= 3 * daily_atr:
            ready.append((abs(distance), -p.score, p.key, p))
    best = min(ready, key=lambda item: item[:3])[-1] if ready else None
    return best, frozenset(blocked)
