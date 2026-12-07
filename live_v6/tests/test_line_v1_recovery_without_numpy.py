"""Start a fresh interpreter with NumPy unavailable and a real persisted LINE order."""
import json
import os
import subprocess
import sys
from decimal import Decimal as D
from types import SimpleNamespace


def check_disabled_bundle(risk):
    from live_v6.engine import V6Engine
    from live_v6.events import Trade
    from live_v6.exchange import TESTNET_WS
    from live_v6.notify import NullNotifier
    from live_v6.runner import live_settings
    from live_v6.store import MemoryStore
    from live_v6.strategies.bundle_v5 import BundleV5, BundleConfig, Market
    from live_v6.strategies.bundle_v5_core import Cand, H_EXIT_V2, H_EXIT_V2_TERMS
    from live_v6.stream import MarketStream
    from live_v6.tests import fakes

    class Quotes(Market):
        def btc_closes(self, day):
            return [100] * 400

        def bar(self, *args):
            return dict(o=.15, h=.151, l=.149, c=.15, qv=100_000)

        mark = bar

        def funding(self, *args):
            return 0.

        def daily_history(self, day):
            return {sym: [dict(t=day-i*1440, h=.151, l=.149, c=.15, qv=100_000) for i in range(400, -1, -1)]}

    if risk is None:
        os.environ.pop("LIVE_V6_LINE_RISK_PCT", None)
    else:
        os.environ["LIVE_V6_LINE_RISK_PCT"] = risk
    sym, last = "DOGEUSDT", 1796572810 // 60
    opened = last - 10080
    cid = f"H-{sym}-{opened}"
    now = SimpleNamespace(t=opened*60+10)
    fakes.time = SimpleNamespace(time=lambda: now.t)
    ex, store = fakes.FakeExchange(), MemoryStore()
    fx = fakes.FaultEx(ex)
    cfg = BundleConfig(risk_pct=(0, 0, 0, 0), margin="pooled", h_exit_policy=H_EXIT_V2)

    def engine():
        return V6Engine(fx, live_settings("bundle_v5", symbols=(sym,)), store, NullNotifier(), clock=lambda: now.t,
                        sleep=lambda _: None, strategy=BundleV5(market=Quotes(), cfg=cfg))

    eng = engine()
    eng.startup()
    assert eng.enter(sym, D(".02"), opened*60_000, model_id=opened*60_000, bundle_cid=cid,
                     fixed=dict(qty=100, lev=5, stop_px=".13", h_exit=dict(H_EXIT_V2_TERMS)))
    drv = eng.strategy.drv
    c = Cand(cid, 3, sym, opened, 1., .15, .13, 0., 5., 1., 1., 5., .00001, last, {})
    drv.book.slots[0].update(c=c, q=100., iq=100., ep=.15, sl=.13, best=.15, dist=.02, protected=True,
                             h_exit=dict(H_EXIT_V2_TERMS))
    drv.book.open_i, drv.book.closed_i, drv.book.lo, drv.next_i = last-1, last-2, opened, last
    eng.st["strategy"] = {"drv": drv.state_dict()}
    eng.meta["last_bar_close"] = (last-1)*60_000
    eng.save()
    ex.cancel(sym, next(o for o in ex.open_orders(sym) if o["type"] == "STOP_MARKET"))
    ex.limit_postonly(sym, "BUY", D(4), D(".10"), "manual-order")
    now.t = last*60+10
    fx.calls.clear()
    eng = engine()
    eng.tick()
    assert eng.started and eng.line is None and "live_v6.line_v1.runtime" not in sys.modules
    assert [a[2] for m, a in fx.calls if m == "stop"] == [D(".13"), D(".145")]
    tp = sorted((o for o in ex.open_orders(sym) if o["type"] == "TAKE_PROFIT_MARKET"), key=lambda o: o["stop_price"])
    assert [o["qty"] for o in tp] == [25, 75]
    ex.set_price(sym, tp[0]["stop_price"])
    eng.reconcile()
    assert ex.positions([sym])[sym]["amt"] == 75
    now.t += 60
    eng.tick()
    assert ex.positions([sym])[sym]["amt"] == 0 and ex.orders["manual-order"]["status"] == "NEW"
    assert eng.meta["trades"][-1]["reason"] == "bundle_time"
    stream = MarketStream(TESTNET_WS, (sym,), ("1m",), True)
    assert type(stream.parse({"data": dict(e="aggTrade", s=sym, p=".15", q="2", T=99, a=None)})) is Trade


def recover(state):
    from live_v6.engine import V6Engine
    from live_v6.line_v1.dispatch import Dispatch
    from live_v6.notify import NullNotifier
    from live_v6.runner import live_settings
    from live_v6.store import MemoryStore
    from live_v6.strategies.base import Strategy
    from live_v6.strategies.bundle_v5_core import H_EXIT_V2_TERMS
    from live_v6.tests import fakes

    class Venue(fakes.FakeExchange):
        def line_trades(self, sym, start, cursor):
            return [f for f in self.fills if f["symbol"] == sym and f["time"] >= start
                    and (cursor is None or int(f["trade_id"]) >= cursor)]

    class Bundle(Strategy):
        name = "bundle_v5"

    sym, doge = "BTCUSDT", "DOGEUSDT"
    j = state["trades"][sym]
    now = SimpleNamespace(t=j["created"] / 1000 + .1)
    clock = lambda: now.t
    fakes.time = SimpleNamespace(time=clock)
    ex = Venue()
    fx = fakes.FaultEx(ex)
    ex.price[sym] = D(101)
    pre = ex.stop(sym, "SELL", D(j["initial_stop"]), j["legs"][0]["cid"], D(j["qty"]))
    order = ex.limit_postonly(sym, "BUY", D(j["qty"]), D(j["entry"]["px"]), j["entry"]["cid"])
    assert order["id"] == j["entry"]["oid"]
    ex.fill_limit(order["client_id"], D(".4"))
    ex.cancel(sym, pre)

    store = MemoryStore()
    def engine(symbols):
        return V6Engine(fx, live_settings("bundle_v5", symbols=symbols), store, NullNotifier(),
                        clock=clock, sleep=lambda _: None, strategy=Bundle())
    # A second, legacy journal loses its stop during the same downtime.
    old = engine((doge,))
    old.startup()
    assert old.enter(doge, D(".02"), old.now_ms(), fixed=dict(qty=100, lev=5, stop_px=".13", h_exit=dict(H_EXIT_V2_TERMS)),
                     bundle_cid="H-DOGEUSDT-1")
    ex.cancel(doge, next(o for o in ex.open_orders(doge) if o["type"] == "STOP_MARKET"))
    ex.limit_postonly(doge, "BUY", D(20), D(".10"), "manual-limit")
    store.data["line_v1"] = state
    fx.calls.clear()
    eng = engine((sym, doge))
    line = eng.line
    line.io.close()
    line.io = Dispatch(immediate=True)
    eng.tick()
    assert eng.started and line.protection_only and not line.available() and not eng.strategy.wants_trades
    assert sum("NumPy" in msg for msg in eng.tg.sent) == 1
    protection = {o["type"]: o["qty"] for o in ex.open_orders(sym)}
    assert protection == {"STOP_MARKET": D(".4"), "TAKE_PROFIT_MARKET": D(".4")}
    assert ex.get_order(sym, order["client_id"])["status"] == "CANCELED"
    assert [o["stop_price"] for o in ex.open_orders(doge) if o["type"] == "STOP_MARKET"] == [D(".13")]
    assert eng.move_stop(doge, D(".145")) == "ok"
    assert sorted(o["qty"] for o in ex.open_orders(doge) if o["type"] == "TAKE_PROFIT_MARKET") == [25, 75]
    assert not any(m in ("market", "limit_gtc", "line_klines", "server_time") for m, _ in fx.calls)
    now.t = line.trades[sym]["expires"] / 1000 + 60
    for _ in range(4):
        line.tick()
    assert ex.positions([sym])[sym]["amt"] == 0 and not ex.open_orders(sym)
    assert line.state["last_closed"][sym]["closing"] == "seven_days"
    assert [a[2] for m, a in fx.calls if m == "market" and a[-1] is True] == [D(".4")]
    eng.emergency_flatten_all("recovery test")
    assert ex.positions([doge])[doge]["amt"] == 0 and eng.meta["trades"][-1]["sym"] == doge
    assert [o["client_id"] for o in ex.open_orders(doge)] == ["manual-limit"]
    assert sys.modules.get("numpy") is None


def test_recovery_only_without_numpy(monkeypatch):
    from .test_line_v1_orders import Rig
    r = Rig(monkeypatch)
    r.view()
    subprocess.run([sys.executable, "-m", "live_v6.tests.test_line_v1_recovery_without_numpy"],
                   input=json.dumps(r.store.data["line_v1"]), text=True, check=True)


if __name__ == "__main__":
    sys.modules["numpy"] = None
    check_disabled_bundle(None)
    check_disabled_bundle("0")
    recover(json.load(sys.stdin))
