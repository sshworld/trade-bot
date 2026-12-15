"""V entry gate against v_revalidate/final/run.py qvol_of."""
import json
import math

import httpx
import numpy as np
import pytest

from live_v6.bundle_paper import RestMarket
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
    anchor = count
    conf = anchor + len(leg) - 1
    qv = np.full(conf + 2, np.nan)
    qv[-1] = 1e9
    qv[:count] = rate
    qv[anchor:conf+1] = leg
    origin = V.RESEARCH_START
    market = Tape()
    market.qvol_rows = lambda sym, interval, start, end: [
        (t, qv[t-origin:t-origin+interval].sum()) for t in range(start, end, interval)]
    line = V.Line(origin+anchor, origin+conf, 1, 100, 110)
    actual = V.Sleeve(market)._qvol(SYM, line)
    expected = reference(qv, anchor, conf)
    assert math.isnan(actual) if math.isnan(expected) else actual == expected


class History(Tape):
    def __init__(self, rate):
        super().__init__()
        self.rate = rate
        self.reads = 0

    def qvol_rows(self, sym, interval, start, end):
        self.reads += 1
        if interval == 60:
            return [(t, self.rate * 60) for t in range(start, end, 60)]
        return super().qvol_rows(sym, interval, start, end)

    def klines(self, sym, interval, end_i, n):
        if interval == 1 and end_i <= BASE:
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
        assert market.reads == 2
    saved = json.loads(json.dumps(sleeve.states, allow_nan=False))
    assert saved[SYM]["qvol"] == [BASE, BASE+2, 202./rate if rate > 0 else None]
    assert V.Sleeve(market, saved).signal(SYM, BASE+4) == result
    assert market.reads == 2


@pytest.mark.parametrize("failure", ["timeout", "http", "empty", "forming"])
def test_unconfirmed_base_gap_retries_without_caching(failure):
    market = History(100.)
    read = market.qvol_rows

    def broken(sym, interval, start, end):
        if failure == "timeout":
            raise V.DataNotReady("timeout")
        if failure == "http":
            raise httpx.ReadTimeout("timeout")
        rows = read(sym, interval, start, end)
        if failure == "empty":
            return []
        if failure == "short":
            return rows[:1] + rows[2:]
        return rows[:-1] + [(end, 0.)]

    sleeve = V.Sleeve(market)
    market.qvol_rows = broken
    with pytest.raises(V.DataNotReady):
        sleeve.signal(SYM, BASE+3)
    market.qvol_rows = read
    assert sleeve.signal(SYM, BASE+3)[0]
    market.qvol_rows = broken
    assert sleeve.signal(SYM, BASE+4)[0]
    with pytest.raises(V.DataNotReady):
        sleeve.signal(SYM, BASE+6)
    assert sleeve.states[SYM]["qvol"][:2] == [BASE, BASE+2]


def test_weak_reversal_replaces_previous_quote_and_recomputes_once():
    market = History(210.)
    sleeve = V.Sleeve(market)
    assert sleeve.signal(SYM, BASE+3)[0]
    assert sleeve.signal(SYM, BASE+6) == (None, "weak_leg_volume")
    assert sleeve.states[SYM]["swing"]["confirmed"] == BASE+5
    assert sleeve.signal(SYM, BASE+7) == (None, "weak_leg_volume")
    assert market.reads == 5


def test_equal_threshold_passes_and_explicit_missing_minutes_do_not_count():
    market = History(202.)
    sleeve = V.Sleeve(market, qvol_min=1.)
    assert sleeve.signal(SYM, BASE+3)[0]
    assert sleeve.states[SYM]["qvol"] == [BASE, BASE+2, 1.]
    market.bars[BASE+1].update(ok=False, qv=1e9)
    assert sleeve._qvol_sum(SYM, BASE, BASE+3) == (306., 2)


def test_rest_ranges_parity_and_restart():
    origin = V.RESEARCH_START
    anchor = 30 * V.DAY + 17
    conf = anchor + 3 * V.DAY + 24
    qv = np.random.default_rng(42).uniform(1, 500, conf+2)
    qv[16] = qv[-1] = 1e7
    calls = []

    class Feed:
        def get(self, path, params):
            assert path == "/fapi/v1/klines"
            step = {"1m": 1, "1h": 60}[params["interval"]]
            start = params["startTime"] // 60000 - origin
            end = (params["endTime"] + 1) // 60000 - origin
            assert (end-start) == params["limit"] * step
            assert params["limit"] <= (59 if step == 1 else 1000)
            calls.append(step)
            return [[(origin+t)*60000, 0, 0, 0, 0, 0, (origin+t+step)*60000-1, str(qv[t:t+step].sum())]
                    for t in range(start, end, step)]

    market = RestMarket(Feed(), clock=lambda: (origin+conf+1)*60)
    line = V.Line(origin+anchor, origin+conf, 1, 100, 110)
    sleeve = V.Sleeve(market)
    ratio = sleeve._qvol(SYM, line)
    assert ratio == pytest.approx(reference(qv, anchor, conf), rel=1e-9)
    assert calls == [1, 60, 1, 1, 60, 1]
    calls.clear()
    assert sleeve._qvol(SYM, line) == ratio
    restored = V.Sleeve(market, json.loads(json.dumps(sleeve.states)))
    assert restored._qvol(SYM, line) == ratio
    assert not calls


def test_long_hour_range_is_chunked_at_1000_hours():
    from live_v6.strategies import bundle_v5_avwap as V
    calls = []
    class M:
        def qvol_rows(self, sym, step, lo, hi):
            calls.append((step, (hi - lo) // step))
            return [(t, 1.0) for t in range(lo, hi, step)]
    s = V.Sleeve(M(), qvol_min=0.5)
    total, count = s._qvol_sum("BTCUSDT", 0, 2500 * 60)
    assert [c for c in calls if c[0] == 60] == [(60, 1000), (60, 1000), (60, 500)]
    assert count == 2500 * 60 and total == 2500


def test_repeated_short_page_is_a_real_gap_and_skipped_like_the_reference():
    market = History(100.)
    read = market.qvol_rows
    market.qvol_rows = lambda sym, interval, start, end: (lambda r: r[:1] + r[2:] if len(r) > 2 else r)(read(sym, interval, start, end))
    assert V.Sleeve(market).signal(SYM, BASE+3) is not None


def test_short_page_once_then_full_is_retried_within_the_call():
    market = History(100.)
    read = market.qvol_rows
    seen = []
    def flaky(sym, interval, start, end):
        rows = read(sym, interval, start, end)
        seen.append(1)
        return rows[:1] + rows[2:] if len(seen) == 1 and len(rows) > 2 else rows
    market.qvol_rows = flaky
    full = V.Sleeve(History(100.)).signal(SYM, BASE+3)
    assert V.Sleeve(market).signal(SYM, BASE+3) == full
