"""Portable level builder. Every transition consumes only newly closed bars and confirmed pivots."""
from dataclasses import dataclass, replace
from typing import NamedTuple

import numpy as np

from .signals import Market, atr, rsi, structure, weekly_tide


class Pivot(NamedTuple):
    time: int
    confirmed: int
    price: float
    tf: int                  # TF weight 1/2/4/8
    side: int                # low +1, high -1

    @property
    def key(self):
        return self.time * 8 + (self.tf.bit_length() - 1) * 2 + int(self.side < 0)


@dataclass(frozen=True, slots=True)
class Zone:
    lo: float
    hi: float
    role: int
    score: int
    key: int
    pivots: frozenset
    created: int
    kind: str
    credits: tuple

    @property
    def trend(self):
        return self.kind != 'horizontal'


def zone(lo, hi, ids, credits, now, kind):
    members = frozenset(ids)
    vote = sum(1 if p % 2 == 0 else -1 for p in members)
    weights = tuple(sorted(credits.items()))
    return Zone(float(lo), float(hi), (vote > 0) - (vote < 0), sum(credits.values()),
                min(members), members, now, kind, weights)


def confirmed_pivots(bars, weight):
    k = 3 if weight <= 2 else 2
    n = 2*k + 1
    if len(bars) < n:
        return ()
    result = []
    adjacent = bars['start'][1:] == bars['end'][:-1]
    complete = np.lib.stride_tricks.sliding_window_view(adjacent, n-1).all(axis=1)
    for side, col in ((1, 'l'), (-1, 'h')):
        windows = np.lib.stride_tricks.sliding_window_view(bars[col], n)
        center = windows[:, k]
        extreme = windows.min(axis=1) if side == 1 else windows.max(axis=1)
        unique = (windows == center[:, None]).sum(axis=1) == 1
        for j in np.flatnonzero(complete & unique & (center == extreme)):
            result.append(Pivot(int(bars['start'][j+k]), int(bars['end'][j+n-1]),
                                float(center[j]), weight, side))
    return tuple(sorted(result, key=lambda p: (p.confirmed, p.key)))


def horizontal(pivots, daily_atr, now):
    if not daily_atr > 0:
        return ()
    clusters = []
    for p in sorted(pivots, key=lambda p: (p.price, p.key)):
        if not clusters or p.price - clusters[-1][0].price > .5 * daily_atr:
            clusters.append([])
        clusters[-1].append(p)
    out = []
    for group in clusters:
        lo, hi = group[0].price, group[-1].price
        padding = max(0., (.25 * daily_atr - (hi - lo)) / 2)
        credits = {p.key: p.tf for p in group}
        out.append(zone(lo-padding, hi+padding, credits, credits, now, 'horizontal'))
    return tuple(out)


class Trend(NamedTuple):
    a: Pivot
    b: Pivot
    witness: Pivot | None = None   # oldest pivot of a confirmed three-touch continuation

    def value(self, t):
        slope = (self.b.price - self.a.price) / (self.b.time - self.a.time)
        return self.b.price + (t - self.b.time) * slope

    def band(self, t, width):
        center = self.value(t)
        credits = {self.b.key: self.b.tf}
        ids = {self.a.key, self.b.key}
        if self.witness:
            ids.add(self.witness.key)
            credits = {self.a.key: self.a.tf, self.b.key: 2}
        return zone(center - width, center + width, ids, credits, self.b.confirmed, 'trend')


def new_trend(previous, first, second, width):
    if first is None or second.side * (second.price - first.price) <= 0:
        return None
    touched = (previous is not None and first == previous.b
               and second.time >= previous.b.confirmed
               and abs(second.price - previous.value(second.time)) <= width)
    return Trend(first, second, previous.a if touched else None)


def merge_overlap(horizontal_zones, trend_zones, now):
    # Bipartite connected components; horizontal-only and trend-only neighbours stay separate.
    all_z = (*horizontal_zones, *trend_zones)
    groups = list(range(len(all_z)))

    def root(i):
        while groups[i] != i:
            i = groups[i]
        return i

    for j, line in enumerate(trend_zones, len(horizontal_zones)):
        for i, h in enumerate(horizontal_zones):
            if h.lo <= line.hi and line.lo <= h.hi:
                groups[root(j)] = root(i)
    components = {}
    for i, z in enumerate(all_z):
        components.setdefault(root(i), []).append(z)
    out = []
    for parts in components.values():
        if len(parts) == 1:
            out.append(parts[0])
            continue
        credits = {}
        for part in parts:
            for key, weight in part.credits:
                credits[key] = max(weight, credits.get(key, 0))
        out.append(zone(min(z.lo for z in parts), max(z.hi for z in parts),
                        frozenset.union(*(z.pivots for z in parts)), credits, now, 'combined'))
    return tuple(sorted(out, key=lambda z: (z.lo, z.key, z.kind)))


def stamp(zones, previous, now, births=None):
    # A merged band inherits the birth of its earliest pivot, including its role.
    if births is None:
        births = {z.key: (z.created, z.role) for z in previous}
    out = []
    for z in zones:
        born, role = births.setdefault(z.key, (now, z.role))
        out.append(z if (born, role) == (z.created, z.role) else replace(z, created=born, role=role))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Snapshot:
    time: int
    market: Market
    horizontal: tuple
    lines: tuple
    zones: tuple

    births: tuple = ()

    def project(self, t, births=None):
        closed = t - t % 60
        if closed < self.time or closed >= self.time + 240:
            raise ValueError('projection requires the current four-hour snapshot')
        if not self.lines or closed == self.time:
            return self.zones
        if births is None:
            births = dict(self.births)
            births.update((z.key, (z.created, z.role)) for z in self.zones)
        zones = self.zones
        for hour in range(self.time + 60, closed + 1, 60):
            zones = stamp(self.geometry(hour), zones, hour, births)
        return zones

    def geometry(self, t):
        bands = [line.band(t, width) for line, width in self.lines]
        return merge_overlap(self.horizontal, bands, t) if bands else self.horizontal


def broken(zones, daily_close, four_close, daily_atr):
    killed = set()
    for z in zones:
        prices = []
        if z.kind != 'trend' and daily_close is not None:
            prices.append(daily_close)
        if z.kind != 'horizontal' and four_close is not None:
            prices.append(four_close)
        if any((z.role >= 0 and c < z.lo - .5 * daily_atr) or
               (z.role <= 0 and c > z.hi + .5 * daily_atr) for c in prices):
            killed.update(z.pivots)
    return frozenset(killed)


def history(frames, start, end):
    """Return 4h snapshots in [start,end], replaying destruction even during warm-up."""
    four, day, week = (frames[k] for k in ('4h', '1D', '1W'))
    atr4, atrd = atr(four), atr(day)
    rs, tides = rsi(four['c']), weekly_tide(week['c'])
    confirms = {}
    for tf, weight in (('4h', 1), ('1D', 2), ('1W', 4), ('1M', 8)):
        for p in confirmed_pivots(frames[tf], weight):
            confirms.setdefault(p.confirmed, []).append(p)
    times = np.union1d(day['end'], four['end'])
    times = times[times <= end]
    indices = [np.searchsorted(b['end'], times, side='right') - 1 for b in (four, day, week)]
    live, trends, structural = {}, {}, {1: [], -1: []}
    previous = None
    births, horizontal_births = {}, {}
    result = {}
    for t0, i, j, w in zip(times, *indices):
        t = int(t0)
        daily = j >= 0 and day['end'][j] == t
        four_closed = i >= 0 and four['end'][i] == t
        dc = float(day['c'][j]) if daily else None
        fc = float(four['c'][i]) if four_closed else None
        ad = float(atrd[j]) if j >= 0 else np.nan
        a4 = float(atr4[i]) if i >= 0 else np.nan
        new = confirms.get(t, ())
        for p in new:
            if p.tf == 2:
                structural[p.side].append(p.price)
        if not ad > 0:
            live.update((p.key, p) for p in new)
            continue
        dead = frozenset()
        if previous is not None:
            if t-previous.time == 240:
                previous.project(t-60, births)
            old_bands = [line.band(t, width) for line, width in previous.lines]
            dead = broken(previous.horizontal, dc, None, ad) | broken(old_bands, None, fc, ad)
        for key in dead:
            live.pop(key, None)
        for pair, line in tuple(trends.items()):
            if any(p is not None and p.key in dead for p in line):
                del trends[pair]
        for p in sorted(new, key=lambda x: x.key):
            if p.tf <= 2:
                pair = (p.tf, p.side)
                recent = max((q for q in live.values() if (q.tf, q.side) == pair),
                             key=lambda q: q.time, default=None)
                bars, series = (four, atr4) if p.tf == 1 else (day, atrd)
                when = np.searchsorted(bars['end'], p.time, side='right') - 1
                width = .25 * series[when] if when >= 0 else np.nan
                line = new_trend(trends.get(pair), recent, p, width)
                if line:
                    trends[pair] = line
                else:
                    trends.pop(pair, None)
            live[p.key] = p
        price = fc if four_closed else dc
        market = Market(price, a4, ad, float(rs[i]) if i >= 0 else np.nan,
                        int(tides[w]) if w >= 0 else 0, structure(structural[1], structural[-1]))
        changed = bool(new or dead or daily or previous is None)
        while True:
            h = horizontal(live.values(), ad, t) if changed else previous.horizontal
            if changed:
                h = stamp(h, (), t, horizontal_births)
            lines = tuple((line, .25*(a4 if line.b.tf == 1 else ad)) for line in trends.values()
                          if line.b.tf == 2 or a4 > 0)
            snap = Snapshot(t, market, h, lines, ())
            # Each component is invalidated by its own close before making unions.
            bands = [line.band(t, width) for line, width in lines]
            dead = broken(h, dc, None, ad) | broken(bands, None, fc, ad)
            if not dead:
                break
            for key in dead:
                live.pop(key, None)
            trends = {pair: line for pair, line in trends.items()
                      if all(p is None or p.key not in dead for p in line)}
            changed = True
        geometry = merge_overlap(h, bands, t) if bands else h
        zones = stamp(geometry, (), t, births)
        # Only these anchors can reappear during the next three hourly projections.
        anchors = {z.key for z in (*h, *bands)} if bands else ()
        latent = tuple((k, births[k]) for k in anchors if k in births)
        previous = replace(snap, zones=zones, births=latent)
        if four_closed and t >= start:
            result[t] = previous
    return result


def levels_at(frames, t):
    """Reference/live entry point: input includes only bars closed by t."""
    closed = {tf: bars[:np.searchsorted(bars['end'], t, side='right')] for tf, bars in frames.items()}
    h = history(closed, t - t % 240, t)
    base = h.get(t - t % 240)
    return base.project(t) if base else ()
