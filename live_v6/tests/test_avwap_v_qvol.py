"""V entry gate against v_revalidate/final/run.py qvol_of."""
import math

import httpx
import numpy as np
import pytest

from live_v6.strategies import bundle_v5_avwap as V
from .test_avwap_v import BASE, Tape

SYM = "DOGEUSDT"


def reference(qv, anchor, conf):
    cum = np.r_[0., np.cumsum(np.nan_to_num(qv))]
    cnt = np.r_[0, np.cumsum(np.isfinite(qv))]
    n_leg = cnt[conf + 1] - cnt[anchor]
    leg_rate = (cum[conf + 1] - cum[anchor]) / max(n_leg, 1)
    b0 = max(0, anchor - 30 * V.DAY)
    n_base = cnt[anchor] - cnt[b0]
    base_rate = (cum[anchor] - cum[b0]) / n_base if n_base > 1000 else np.nan
    return leg_rate / base_rate if base_rate > 0 else np.nan


@pytest.mark.parametrize("count,rate", [(1000, 3), (1001, 3), (43200, 3), (43200, 0)])
@pytest.mark.parametrize("leg", [[4, np.nan, 0, 8], [np.nan], [5]])
def test_reference_bounds_and_counts(count, rate, leg):
    anchor = 43201
    conf = anchor + len(leg) - 1
    qv = np.full(conf + 2, np.nan)
    qv[0] = qv[-1] = 1e9
    qv[1:1+count] = rate
    qv[anchor:conf+1] = leg
    origin = V.RESEARCH_START
    market = Tape()
    market.klines = lambda sym, interval, end, n: [
        dict(t=t, qv=qv[t-origin]) for t in range(end-n, end)]
    line = V.Line(origin+anchor, origin+conf, 1, 100, 110)
    actual = V.Sleeve(market)._qvol(SYM, line)
    expected = reference(qv, anchor, conf)
    assert math.isnan(actual) if math.isnan(expected) else actual == expected


class History(Tape):
    def __init__(self, rate):
        super().__init__()
        self.rate = rate
        self.reads = 0

    def klines(self, sym, interval, end_i, n):
        if interval == 1 and end_i <= BASE:
            self.reads += 1
            return [dict(t=t, qv=self.rate) for t in range(end_i-n, end_i)]
        return super().klines(sym, interval, end_i, n)


@pytest.mark.parametrize("rate", [100., 0., math.nan, 300.])
def test_gate_and_cache(rate):
    market = History(rate)
    sleeve = V.Sleeve(market)
    legacy = V.Sleeve(market, qvol_min=0)
    for i in (BASE+3, BASE+4):
        before = legacy.signal(SYM, i)
        assert before[0]
        result = sleeve.signal(SYM, i)
        assert result == ((None, "weak_leg_volume") if rate == 300 else before)
    assert market.reads == 14  # research origin clips the first window
    assert sleeve.states == legacy.states
    assert V.Sleeve(market, sleeve.states).signal(SYM, BASE+4) == result
    assert market.reads == 28


@pytest.mark.parametrize("failure", ["timeout", "http", "empty", "short", "forming"])
def test_unconfirmed_base_gap_retries_without_caching(failure):
    market = History(300.)
    read = market.klines

    def broken(sym, interval, end, n):
        rows = read(sym, interval, end, n)
        if interval == 1 and end <= BASE:
            if failure == "timeout":
                raise V.DataNotReady("timeout")
            if failure == "http":
                raise httpx.ReadTimeout("timeout")
            if failure == "empty":
                return []
            if failure == "short":
                return rows[1:]
            rows[0]["forming"] = True
        return rows

    market.klines = broken
    sleeve = V.Sleeve(market)
    with pytest.raises(V.DataNotReady):
        sleeve.signal(SYM, BASE+3)
    market.klines = read
    assert sleeve.signal(SYM, BASE+3) == (None, "weak_leg_volume")


def test_weak_reversal_replaces_previous_quote_and_recomputes_once():
    market = History(210.)
    sleeve = V.Sleeve(market)
    assert sleeve.signal(SYM, BASE+3)[0]
    assert sleeve.signal(SYM, BASE+6) == (None, "weak_leg_volume")
    assert sleeve.states[SYM]["swing"]["confirmed"] == BASE+5
    assert sleeve.signal(SYM, BASE+7) == (None, "weak_leg_volume")
    assert market.reads == 28


def test_equal_threshold_passes_and_explicit_missing_minutes_do_not_count():
    market = History(202.)
    read = market.klines

    def with_gap(sym, interval, end, n):
        rows = read(sym, interval, end, n)
        if interval == 1 and end <= BASE:
            rows[0].update(ok=False, qv=1e9)
        return rows

    market.klines = with_gap
    sleeve = V.Sleeve(market, qvol_min=1.)
    assert sleeve.signal(SYM, BASE+3)[0]
    assert sleeve.qvol_cache[SYM] == (BASE, BASE+2, 1.)
