"""Start a fresh interpreter with NumPy unavailable and a real persisted LINE order."""
import json
import subprocess
import sys
from decimal import Decimal as D
from types import SimpleNamespace

def recover(state):
    from live_v6.engine import V6Engine
    from live_v6.line_v1.dispatch import Dispatch
    from live_v6.notify import NullNotifier
    from live_v6.runner import live_settings
    from live_v6.store import MemoryStore
    from live_v6.strategies.base import Strategy
    from live_v6.tests import fakes

    class Venue(fakes.FakeExchange):
        def line_trades(self, sym, start, cursor):
            return [f for f in self.fills if f["symbol"] == sym and f["time"] >= start
                    and (cursor is None or int(f["trade_id"]) >= cursor)]

    class Bundle(Strategy):
        name = "bundle_v5"

    sym, doge = "BTCUSDT", "DOGEUSDT"
    j = state["trades"][sym]
    clock = lambda: j["created"] / 1000 + .1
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
    assert old.enter(doge, D(".02"), old.now_ms(), fixed=dict(qty=100, lev=5, stop_px=".13"), bundle_cid="H-DOGEUSDT-1")
    ex.cancel(doge, next(o for o in ex.open_orders(doge) if o["type"] == "STOP_MARKET"))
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
    assert any(o["type"] == "STOP_MARKET" for o in ex.open_orders(doge))
    assert not any(m in ("market", "limit_gtc", "line_klines", "server_time") for m, _ in fx.calls)
    assert sys.modules.get("numpy") is None


def test_recovery_only_without_numpy(monkeypatch):
    from .test_line_v1_orders import Rig
    r = Rig(monkeypatch)
    r.view()
    subprocess.run([sys.executable, "-m", "live_v6.tests.test_line_v1_recovery_without_numpy"],
                   input=json.dumps(r.store.data["line_v1"]), text=True, check=True)


if __name__ == "__main__":
    sys.modules["numpy"] = None
    recover(json.load(sys.stdin))
