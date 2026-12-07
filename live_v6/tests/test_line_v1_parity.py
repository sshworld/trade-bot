"""Portable reference comparison. The fixed oracle and candle tests also run without the research checkout."""
import hashlib
import importlib
import importlib.util
import sys
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pytest

from live_v6.line_v1 import history as bars, levels, signals

ROOT = Path("/Users/sshworld/develop/everything/research/tradebot/line_method/lib")
HASHES = {"levels": "8720aed35d7a1a289e919f68d1fcab48740ea01f8f0cb06afa1be36255f62710",
          "signals": "3c1b2ff21a9fd80241b4876818a4ea76604dc9fbbec454020b47f4f15bb760ad"}
# Research R2 adds optional timeframe selection and short-only mode. Its default
# profile still uses every v1 timeframe and both sides. Pin both files as a pair.
R2_HASHES = {"levels": "661dac3221f1d3b0900ab253397ecf1b60176c4b88dd0a272b9a75f34f247d58",
             "signals": "7d5db4e327efa74ecc6f49ec6d76a4423cc2957a64b6495edb95bce873df6bf3"}


def reference(name):
    if not (ROOT / f"{name}.py").is_file():
        pytest.skip("research checkout unavailable")
    package = "_line_v1_reference"
    if package not in sys.modules:
        spec = importlib.util.spec_from_loader(package, loader=None, is_package=True)
        module = importlib.util.module_from_spec(spec)
        module.__path__ = [str(ROOT)]
        sys.modules[package] = module
    return importlib.import_module(f"{package}.{name}")


def test_fixed_hashes_and_tick_oracle():
    for name, digest in HASHES.items():
        assert hashlib.sha256(Path(getattr(sys.modules[__name__], name).__file__).read_bytes()).hexdigest() == digest
    zs = (levels.zone(99, 100, [2], {2: 4}, 240, "horizontal"),
          levels.zone(110, 111, [3], {3: 4}, 240, "horizontal"))
    p, = signals.plans(zs, signals.Market(101, 2, 4, 49, 1, 0), signals.Settings(), .1)
    assert (p.key, p.entry, p.stop, p.tp) == (2, 100, 98.5, 109.8)
    assert signals.approach([p], 100)[0] is None
    assert signals.approach([p], 100.5, {(2, 1)})[0] is None
    assert signals.approach([p], 100.6, {(2, 1)})[0] == p


def test_utc_completeness_cache_atomic_and_restart(tmp_path):
    ref = reference("data")
    t = int(np.datetime64("2024-02-01", "m").astype(int))
    days = bars.candles((d, d+1440, 100, 105, 95, 102) for d in range(t, t+29*1440, 1440))
    for days_ in (days, np.delete(days, 12)):
        for span, monthly in ((10080, False), ("month", True)):
            np.testing.assert_array_equal(bars.group(days_, span), ref.calendar_bars(days_, monthly))
    assert len(bars.group(days, "month")) == 1 and not len(bars.group(days[1:], "month"))
    rows = [dict(open_time=i*60_000, close_time=(i+1)*60_000-1, open=100, high=102, low=99, close=101)
            for i in range(t, t+241)]
    path = tmp_path / "history.db"
    cache = bars.CandleCache(path)
    assert cache.append("A", 1, rows[:129], t, t+129) == t+129
    cache.db.close()
    cache = bars.CandleCache(path)
    for bad in ([rows[130]], [dict(rows[128], high=103)], [rows[129], rows[131]], [dict(rows[129], low=110)], [rows[240]]):
        with pytest.raises(ValueError):
            cache.append("A", 1, bad, t, t+240)
        assert cache.cursor("A", 1, t) == t+129
    cache.append("A", 1, rows[128:240], t, t+240)
    raw = ref.Minutes(t, np.array([[100,102,99,101]]*240), None, None)
    full = ref.frames(raw, bars.candles([]))
    for k,v in cache.frames("A", t+240).items():
        np.testing.assert_array_equal(v, full[k])
    cache.db.close()


def test_reference_cutoffs_and_every_signal_output():
    rl, rs = reference("levels"), reference("signals")
    sources = {name: hashlib.sha256((ROOT / f"{name}.py").read_bytes()).hexdigest() for name in HASHES}
    assert sources in (HASHES, R2_HASHES)
    if sources == R2_HASHES:
        assert rs.Settings().level_tfs == ("4h", "1D", "1W", "1M") and not rs.Settings().short_only
    rng = np.random.default_rng(42)
    start = int(np.datetime64("2024-01-28", "m").astype(int))
    def series(t, n, span):
        p = 100 + np.sin(np.arange(n)*.8)*4 + rng.random(n)
        return bars.candles((t+i*span,t+(i+1)*span,x,x+1,x-1,x+.3) for i,x in enumerate(p))
    four = series(start-20*240, 62, 240)
    days = series(start-320*1440, 327, 1440)
    frames = {"4h": four, "1D": days, "1W": bars.group(days,10080), "1M": bars.group(days,"month")}
    full = levels.history(frames, start, int(four[-1]["end"]))
    expected = rl.history(frames, start, int(four[-1]["end"]))
    assert full.keys() == expected.keys()
    for a, b in ((signals.atr(four),rs.atr(four)), (signals.rsi(days["c"]),rs.rsi(days["c"])),
                 (signals.weekly_tide(frames["1W"]["c"]),rs.weekly_tide(frames["1W"]["c"]))):
        np.testing.assert_array_equal(a,b)
    cuts = set(rng.choice(np.arange(start+240,start+7*1440), 300, replace=False))
    cuts.update(t+d for t in range(start+240,start+7*1440,60) for d in (-1,0,1))
    checked = {}
    for t in sorted(cuts):
        base = t-t%240
        prefix = {k:v[v["end"] <= t] for k,v in frames.items()}
        snap = full.get(base)
        zones = snap.project(t) if snap else ()
        oracle = expected[base].project(t) if snap else ()
        assert [asdict(z) for z in zones] == [asdict(z) for z in oracle]
        # Recompute each independent prefix once per distinct set of closed input bars.
        if base not in checked:
            block = levels.history(prefix, base, base).get(base)
            checked[base] = block
            assert levels.levels_at(prefix, t) == zones
            assert [asdict(z) for z in rl.levels_at(prefix,t)] == [asdict(z) for z in zones]
        cut = checked[base]
        assert (cut.project(t) if cut else ()) == zones
        if not snap:
            continue
        market = snap.market
        p = signals.plans(zones, market, signals.Settings(), .1)
        q = rs.plans(oracle, market, rs.Settings(), .1)
        assert p == q
        assert signals.approach(p,market.price) == rs.approach(q,market.price)
        for side in (1,-1):
            args = (side,market.price,market.price,market.atr,4,.1)
            assert signals.update_target(99,zones,*args) == rs.update_target(99,oracle,*args)
            if np.isfinite(market.atr):
                assert signals.trailing_stop(99,side,102,market.atr,.1) == rs.trailing_stop(99,side,102,market.atr,.1)


def test_paged_warm_history_live_increment_and_restart_match_reference(tmp_path,monkeypatch):
    ref=reference("data")
    rl=reference("levels")
    origin=bars.ORIGIN
    first=origin-72*1440
    monkeypatch.setattr(bars,"START",first)
    sym="BTCUSDT"
    def make(start,n,span):
        ix=np.arange(n)
        base=100+np.sin(ix*.009)*3
        return bars.candles(zip(start+ix*span,start+(ix+1)*span,base,base+1,base-1,base+.1))
    warm,minutes=make(first,72,1440),make(origin,66*60+2,1)
    class Source:
        def line_klines(self,symbol,interval,start,end):
            data=(warm if interval=="1d" else minutes)
            part=data[(data["start"]>=start//60000)&(data["end"]<=(end+1)//60000)][:1000]
            return [dict(open_time=int(b["start"])*60000,close_time=int(b["end"])*60000-1,open=b["o"],
                         high=b["h"],low=b["l"],close=b["c"]) for b in part]
    source=Source()
    def block(a):
        return [int(a[0]["start"]),int(a[-1]["end"]),hashlib.sha256(a.tobytes()).hexdigest()]
    def feed():
        f=bars.HistoryFeed(tmp_path/"line.db",source)
        f.manifest=dict(fingerprint="test",symbols={sym:dict(daily=block(warm),minutes=[block(minutes[:3600])])})
        return f
    f=feed()
    t=origin+66*60
    while (view:=f.fetch(sym,t,first*60000,None,None)) is None:
        pass
    oh=np.column_stack([minutes[k] for k in "ohlc"])
    raw=ref.Minutes(origin,oh,oh.copy(),np.zeros(len(oh),bool))
    expected=rl.levels_at(ref.frames(raw.before(t),warm),t)
    assert [asdict(z) for z in view.snapshot.project(t)]==[asdict(z) for z in expected]
    last=source.line_klines(sym,"1m",t*60000,(t+1)*60000-1)[0]
    next_view=feed().fetch(sym,t+1,first*60000,last,None)
    assert next_view.snapshot==view.snapshot and next_view.bar==tuple(oh[t-origin])
    with pytest.raises(ValueError,match="source conflict"):
        feed().fetch(sym,t+1,first*60000,dict(last,high=last["high"]+1),None)


@pytest.mark.parametrize("side",[1,-1])
def test_signal_filter_edges_ties_and_waiting(side):
    rs=reference("signals")
    zs=(levels.zone(99,100,[2],{2:4},240,"horizontal"),levels.zone(110,111,[3],{3:4},240,"horizontal"))
    entry=100 if side==1 else 110
    m=signals.Market(entry+side*3,2,1,49 if side==1 else 51,side,0)
    for module in (signals,rs):
        cfg=module.Settings()
        p,=module.plans(zs,m,cfg,.1)
        assert not module.plans(zs,m._replace(price=m.price+side*.00001),cfg,.1)
        assert not module.plans(zs,m._replace(rsi=50),cfg,.1)
        assert not module.plans(zs,m,cfg,.1,p.pivots)
        assert not module.plans(zs[:1],m,cfg,.1)
        better=p._replace(key=20,score=p.score+1)
        earlier=better._replace(key=10)
        assert module.approach((better,p,earlier),m.price)[0]==earlier
        _,waiting=module.approach((p,),entry)
        assert module.approach((p,),entry+.5*side,waiting)[0] is None
        assert module.approach((p,),entry+.51*side,waiting)[0]==p
