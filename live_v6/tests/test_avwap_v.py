"""V's closed-bar geometry, restart and optional comparison to the original C++ engine."""
import importlib
import json
import shutil
from pathlib import Path

import numpy as np
import pytest

from live_v6.strategies import bundle_v5_avwap as V
from live_v6.strategies import bundle_v5_signals as SG
from live_v6.strategies.bundle_v5 import BundleConfig, BundleDriver, EnginePort, Market, PaperPort, sizing_from_env


def bar(t, high, low, close, price, volume):
    return dict(t=t, o=close, h=high, l=low, c=close, v=volume, qv=price * volume)


BASE = V.RESEARCH_START + 14 * SG.DAY
PATH = [(101, 90, 99, 98, 2), (110, 97, 108, 100, 3), (115, 106, 110, 110, 1),
        (112, 100, 108, 106, 2), (113, 99, 108, 0, 0), (109, 93, 94, 95, 4),
        (102, 89, 90, 96, 3), (112, 90, 111, 105, 1)]


class Tape(Market):
    def __init__(self, start=BASE, scale=1.):
        self.start = start
        self.bars = {}
        self.calls = []
        for k, (h, l, c, p, v) in enumerate(PATH):
            self.bars[start+k] = bar(start+k, h*scale, l*scale, c*scale, p*scale, v)
        self.day = start // SG.DAY * SG.DAY
        self.days = [bar(self.day - k * SG.DAY, 105*scale, 95*scale, 100*scale, 100*scale, 10)
                     for k in range(14, 0, -1)]
        self.tick = scale / 100

    def bar(self, sym, i, forming=False):
        self.calls.append(("bar", i, forming))
        return self.bars.get(i)

    mark = bar

    def klines(self, sym, interval, end_i, n):
        self.calls.append(("klines", interval, end_i))
        if interval == 1 and end_i <= self.start:
            return [dict(t=t, qv=0.) for t in range(end_i-n, end_i)]
        rows = self.days if interval == SG.DAY else self.bars.values()
        return [b for b in rows if end_i - n * interval <= b["t"] < end_i]

    def qvol_rows(self, sym, interval, start, end):
        if interval == 60:
            return [(t, sum(self.bars.get(m, {}).get("qv", 0.) for m in range(t, t+60)))
                    for t in range(start, end, 60)]
        rows = self.klines(sym, 1, end, end-start)
        return [(b["t"], b["qv"] if b.get("ok", True) else np.nan) for b in rows]

    def filters(self, sym):
        return .001, .001, .01, self.tick

    def funding(self, sym, i):
        return 0.


def config(pct=.5):
    return BundleConfig(risk_pct=(0, 0, 0, 0), margin="pooled", v_risk_pct=pct, v_exit_policy=V.EXIT_POLICY)


def test_release_profile_and_required_combinations():
    profile = Path(__file__).parents[1] / "deploy" / "ssanggeuli-live.env"
    env = dict(line.split("=", 1) for line in profile.read_text().splitlines())
    cfg = BundleConfig(**sizing_from_env(env))
    assert (cfg.risk_pct, cfg.b_risk_pct, cfg.v_risk_pct, cfg.v_exit_policy) == ((0, 0, 0, 0), 0, 4, V.EXIT_POLICY)
    assert cfg.v_qvol_min == BundleConfig().v_qvol_min == 0.8952299698488486
    assert BundleConfig(**sizing_from_env(env | {"LIVE_V6_V_QVOL_MIN": "0"})).v_qvol_min == 0
    for val in ("-1", "nan", "inf", "x"):
        with pytest.raises(ValueError):
            BundleConfig(**sizing_from_env(env | {"LIVE_V6_V_QVOL_MIN": val}))
    assert cfg.v_floor_pct == 6                          # 2026-12-10: 성헌 "모든 종목 다 진입할 수 있게"
    assert BundleConfig(**sizing_from_env({k: v for k, v in env.items() if k != "LIVE_V6_BUNDLE_V_FLOOR_PCT"})).v_floor_pct == 0
    assert BundleConfig(**sizing_from_env(env | {"LIVE_V6_BUNDLE_V_FLOOR_PCT": ".5"})).v_floor_pct == .5
    for val in ("-1", "nan", "x"):
        with pytest.raises(ValueError):
            BundleConfig(**sizing_from_env(env | {"LIVE_V6_BUNDLE_V_FLOOR_PCT": val}))
    assert BundleConfig(**sizing_from_env({})).v_risk_pct == 0
    assert cfg.v_dedicated_account                       # 2026-12-09: 성헌 승인, V 6종목 수동 거래 없음
    assert BundleConfig(**sizing_from_env(env | {"LIVE_V6_BUNDLE_V_DEDICATED_ACCOUNT": "1"})).v_dedicated_account
    for key, val in [("LIVE_V6_ENTRY_MODE", "postonly_timeout"), ("LIVE_V6_BUNDLE_MARGIN", "sleeve"),
                     ("LIVE_V6_BUNDLE_V_EXIT_POLICY", ""), ("LIVE_V6_BUNDLE_RISK_PCT", "M:0,D:0,R:0,H:0,V:nan")]:
        with pytest.raises(ValueError):
            BundleConfig(**sizing_from_env(env | {key: val}))


def test_atr_uses_the_previous_day_and_wilder_seed():
    days = Tape().days
    days.append(bar(BASE, 122, 99, 120, 120, 1))
    atr = V.daily_atrs(days)
    assert atr == {BASE: 10., BASE+SG.DAY: (13*10+23)/14}
    days[-1]["h"] = 200
    assert V.daily_atrs(days)[BASE] == 10


def test_pivots_delay_expiry_and_future_truncation():
    bars = list(Tape().bars.values())
    def trace(rows):
        swing = V.Swing()
        lines = []
        for b in rows:
            lines.append(swing.line(b["t"]))
            swing.advance(b, 10)
        return lines, swing
    full, swing = trace(bars)
    assert full[:3] == [None]*3
    assert full[3] == V.Line(BASE, BASE+2, 1, 101, 115)
    assert full[5].entry == full[4].entry == 102.25  # zero-volume wick still contributes to X
    assert full[5].side == 1 and full[6].side == -1 and full[6].anchor == BASE+2
    for n in range(1, len(bars)):
        prefix, old = trace(bars[:n])
        assert prefix == full[:n] and old.line(BASE+n) == full[n]
        saved = V.Swing(json.loads(json.dumps(old.state())))
        for b in bars[n:]:
            saved.advance(b, 10)
        assert saved.state() == swing.state()
    assert swing.line(swing.confirmed + V.LIFE)
    assert swing.line(swing.confirmed + V.LIFE + 1) is None


def test_minute_quote_and_restart_ignore_unfilled_touches():
    market = Tape()
    sleeve = V.Sleeve(market)
    for i in range(BASE+1, BASE+4):
        quote, _ = sleeve.signal("DOGEUSDT", i)
    assert (quote["e"], quote["sl"], quote["tp"]) == (101, 98, 113.6)
    assert quote["info"] == dict(anchor=BASE, confirmed=BASE+2, avwap=101, q=98, extreme=115, atr=10)
    assert all(call[1] <= BASE+3 if call[2] else call[1] < BASE+3 for call in market.calls if call[0] == "bar")
    # Only the new minute's opening price is observable at submission. Changing its eventual range,
    # close and flow cannot change an order. Reading the same checkpoint twice is idempotent.
    saved_bar = market.bars[BASE+3].copy()
    market.bars[BASE+3].update(h=9999, l=1, c=50, v=1e8, qv=999)
    assert sleeve.signal("DOGEUSDT", BASE+3)[0] == quote
    market.bars[BASE+3] = saved_bar
    restarted = V.Sleeve(market, json.loads(json.dumps(sleeve.states)))
    for i in (BASE+4, BASE+5):
        quote, _ = sleeve.signal("DOGEUSDT", i)
        assert quote["e"] == 102.25 and quote["sl"] == 98
        assert restarted.signal("DOGEUSDT", i)[0] == quote
    # A fill consumes this confirmation even on restart. The next reversal replaces the old setup.
    filled = V.Sleeve(Tape(), json.loads(json.dumps(sleeve.states)))
    assert filled.signal("DOGEUSDT", BASE+6, BASE+2)[0] is None
    assert filled.states["DOGEUSDT"]["swing"]["confirmed"] == BASE+5
    muted = V.Sleeve(Tape())
    assert muted.signal("DOGEUSDT", BASE+3, BASE+2)[0] is None


@pytest.mark.parametrize("side", [1, -1])
def test_symmetric_prices_and_eligibility(side):
    e = 100
    line = V.Line(0, 2, side, e, e+side*10)
    def quote(q, current=101, line=line):
        return V.candidate("X", 3, line, q, current, 2., .01)
    c, _ = quote(e-side*2, current=102)
    assert (c["e"], c["sl"], c["tp"], c["sd"]) == (e, e-side*2, e+side*9, side)
    assert quote(e-side*2, current=102.01)[1] == "out_of_range"
    assert quote(e)[1] == quote(e+side)[1] == quote(e-side*1.19)[1] == "geometry"
    assert quote(e-side*6.01)[1] == quote(e-side*2, line=V.Line(0, 2, side, e, e-side))[1] == "geometry"
    assert quote(e-side*1.2)[0] and quote(e-side*6)[0]
    bars = [bar(k, 120, 80, 100, p, v) for k, (p, v) in enumerate([(105, 2), (98, 5), (120, 0), (110, 3)])]
    assert V.weighted_stop(bars, side) == (98 if side > 0 else 110)


def test_zero_risk_differential_on_legacy_market_signals():
    from .test_bundle_v5 import SynthMarket, EVENT
    results = []
    for risk in ("M:2,D:0,R:0,H:0", "M:2,D:0,R:0,H:0,V:0"):
        m, port = SynthMarket(), EnginePort()
        cfg = BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_RISK_PCT": risk, "LIVE_V6_BUNDLE_MARGIN": "pooled"}))
        d = BundleDriver(m, port, cfg, macro=[(EVENT, "release", "id")], regime=lambda _: 0)
        for i in range(EVENT, EVENT+35):
            assert d.process(i)
        results.append((d.state_dict(), port.take(), m.calls))
        assert d.v is None and "v" not in d.state_dict()
    assert any(it["type"] == "enter" for it in results[0][1])
    assert results[0] == results[1]


def test_same_side_quotes_are_not_capped_by_count():
    m, port = Tape(), EnginePort()
    d = BundleDriver(m, port, config(1), macro=[])
    for i in range(BASE+1, BASE+4):
        assert d.process(i)
        quotes = [a for a in port.take() if a["type"] == "enter"]
    assert sorted(a["sym"] for a in quotes) == sorted(SG.S) and {a["side"] for a in quotes} == {1}


def test_paper_books_only_a_working_limit_that_trades_through(tmp_path):
    m = Tape()
    m.bars[BASE+3]["l"] = 101.1  # the first resting limit remains untouched
    m.bars[BASE+4]["l"] = 100.  # through the updated limit
    bars = m.klines
    m.klines = lambda sym, *args: bars(sym, *args) if sym == "DOGEUSDT" else []
    path = tmp_path / "paper.jsonl"
    d = BundleDriver(m, PaperPort(path), config(), macro=[])
    for i in range(BASE+1, BASE+5):
        assert d.process(i)
        assert not d.book.positions()
    assert d.process(BASE+5)
    _, slot = d.book.positions()[0]
    assert slot["ep"] == 102.25 and slot["c"].i == BASE+4 and slot["sl"] == 98
    assert d.book.v_filled == {"DOGEUSDT": BASE+2}
    entries = [r for r in map(json.loads, path.read_text().splitlines()) if r["kind"] == "enter"]
    assert len(entries) == 1 and entries[0]["entry"] == 102.25


@pytest.fixture
def own_lines(tmp_path, monkeypatch):
    source = Path("/Users/sshworld/develop/everything/research/tradebot/own_lines/lib")
    if not source.is_dir():
        pytest.skip("own_lines research checkout unavailable")
    # Its binding compiles engine.cpp on import. Keep the compiler cache in pytest's scratch directory.
    dest = tmp_path / "v_reference" / "lib"
    dest.mkdir(parents=True)
    for name in ("__init__.py", "model.py", "market.py", "engine.cpp"):
        shutil.copyfile(source / name, dest / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    ref = importlib.import_module("v_reference.lib.model")
    market = importlib.import_module("v_reference.lib.market")
    return ref, market


def test_original_own_lines_snapshots(own_lines):
    ref, market = own_lines
    n = 420
    rng = np.random.default_rng(207)
    c = 100 + 12*np.sin(np.arange(n)/13) + rng.normal(0, .7, n)
    h, l = c+rng.uniform(.2, 1.6, n), c-rng.uniform(.2, 1.6, n)
    v = rng.integers(0, 9, n).astype(float)
    qv = (l+(h-l)*rng.uniform(0, 1, n))*v
    arrays = {key: np.zeros(n) for key in market.FIELDS}
    arrays.update(o=c, c=c, h=h, l=l, v=v, qv=qv, atr=np.full(n, 3.))
    data = market.Market("BTCUSDT", 0, arrays, dict(tick=.01, step=.001, min_qty=.001, min_notional=5))
    book = ref.Book(data, k=2.)
    bars, swing, sides = [], V.Swing(), set()
    try:
        for t in range(n):
            expected, line = book.snapshot(t, qi=2), swing.line(t)
            if expected is None:
                assert line is None
            else:
                assert (line.anchor, line.confirmed, line.side) == tuple(expected[:3])
                assert (line.entry, V.weighted_stop(bars[line.anchor:], line.side), line.extreme) == pytest.approx(
                    (expected[3], expected[5], expected[6]), rel=1e-12)
                sides.add(line.side)
            b = dict(t=t, h=h[t], l=l[t], c=c[t], v=v[t], qv=qv[t])
            bars.append(b)
            swing.advance(b, arrays["atr"][t])
    finally:
        book.close()
    assert sides == {-1, 1}


def test_first_unfilled_touch_research_and_revision_one(own_lines, tmp_path):
    ref, market = own_lines
    tape = Tape()
    tape.bars[BASE+3]["l"] = 101.  # just touches the active AVWAP
    tape.bars[BASE+4]["l"] = 100.  # penetrates the next quote on the same leg
    # The research simulator excludes entries within 72 h of its end boundary.
    n = V.HOLD + 12
    arrays = {k: np.full(n, 108.) for k in market.FIELDS}
    arrays["atr"][:] = 10
    arrays["rate"][:] = 0
    arrays["v"][:] = 0
    arrays["qv"][:] = 0
    for t, b in tape.bars.items():
        for key in ("o", "h", "l", "c", "v", "qv"):
            arrays[key][t-BASE] = b[key]
        for key in ("o", "h", "l", "c"):
            arrays["m"+key][t-BASE] = b[key]
    data = market.Market("DOGEUSDT", BASE, arrays, dict(tick=.01, step=.001, min_qty=.001, min_notional=.01))
    book = ref.Book(data, k=2.)
    try:
        result = ref.simulate([book], (0, n), qi=2)
        assert 2 in result["misses"]["conf"] and 2 not in result["trades"]["conf"]
    finally:
        book.close()
    read = tape.klines
    tape.klines = lambda sym, *args: read(sym, *args) if sym == "DOGEUSDT" else []
    drv = BundleDriver(tape, PaperPort(tmp_path/"paper.jsonl"), config(), macro=[])
    for i in range(BASE+1, BASE+6):
        assert drv.process(i)
    assert not drv.book.positions() and drv.book.audit["entries"] == 0
    assert drv.book.v_filled == {"DOGEUSDT": BASE+2}


def test_driver_drops_a_quote_the_minute_open_already_crossed():
    m, port = Tape(), EnginePort()
    d = BundleDriver(m, port, config(1), macro=[])
    entered = {}
    for i in range(BASE+1, BASE+6):
        assert d.process(i)
        entered[i] = [a for a in port.take() if a["type"] == "enter"]
    assert entered[BASE+4] and not entered[BASE+5]   # BASE+5 opens at 94, under the long quote
