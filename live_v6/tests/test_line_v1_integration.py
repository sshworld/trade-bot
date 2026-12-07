import hashlib
import json
import queue
import runpy
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from live_v6 import runner
from live_v6.engine import V6Engine
from live_v6.events import OrderUpdate, parse_line_market
from live_v6.exchange import BinanceREST, TESTNET_WS
from live_v6.line_v1.config import Policy, SYMBOLS
from live_v6.line_v1.dispatch import Dispatch, EventQueue
from live_v6.line_v1.history import CandleCache
from live_v6.line_v1.timing import summary
from live_v6.notify import NullNotifier
from live_v6.store import JsonStore, MemoryStore
from live_v6.stream import MarketStream
from .test_line_v1_orders import BTC, D, Exchange, OfflineBundle, Rig
from .test_line_v1_parity import reference

PROFILE = {"LIVE_V6_LINE_"+k:v for k,v in dict(RISK_PCT="1",ENTRY_MODE="T",EXIT_MODE="E1",SCORE_MIN="4",
           R_MIN="1.5",SL_ATR_MULT=".25",MAX_OPEN_RISK_PCT="6",MAX_TICK_AGE_MS="600",PROTECT_ACK_MS="800").items()}


@pytest.mark.parametrize("field,value", [("RISK_PCT","nan"),("MAX_OPEN_RISK_PCT","Infinity"),("RISK_PCT","-1"),
                         ("ENTRY_MODE","market"),("EXIT_MODE","E2"),("R_MIN",""),("SCORE_MIN","5"),
                         ("MAX_TICK_AGE_MS","0"),("PROTECT_ACK_MS","2.5"),("MAX_OPEN_RISK_PCT",".3")])
def test_positive_profile_requires_supported_explicit_settings(field,value):
    with pytest.raises(ValueError):
        Policy.read(dict(PROFILE, **{"LIVE_V6_LINE_"+field:value}))


def test_no_positive_mainnet_profile_but_invalid_config_still_recovers(monkeypatch):
    with pytest.raises(ValueError):
        Policy.read(PROFILE, mainnet=True)
    r = Rig(monkeypatch)
    r.view()
    for k,v in PROFILE.items():
        monkeypatch.setenv(k,v)
    monkeypatch.setenv("LIVE_V6_LINE_ENTRY_MODE","bad")
    engine = V6Engine(r.fx,runner.live_settings("bundle_v5"),r.store,NullNotifier(),
                      strategy=OfflineBundle(),clock=r.clock)
    assert engine.line and not engine.line.policy.risk and engine.line.owns(BTC)
    engine.line.io.close()


def test_zero_default_without_numeric_import_side_effect_or_extra_subscription(monkeypatch):
    monkeypatch.delenv("LIVE_V6_LINE_RISK_PCT", raising=False)
    assert not Policy.read({}).risk
    # Fresh interpreter: the disabled production bundle doesn't even import the LINE calculations.
    code = """
import sys
from live_v6.engine import V6Engine
from live_v6.strategies.bundle_v5 import BundleV5
from live_v6.notify import NullNotifier
e = V6Engine(object(), strategy=BundleV5(), notifier=NullNotifier())
assert e.line is None and not e.strategy.wants_trades and "line_v1" not in e.st
assert "numpy" not in sys.modules and "live_v6.line_v1.runtime" not in sys.modules
"""
    subprocess.run([sys.executable,"-c",code],check=True)
    for k,v in PROFILE.items():
        monkeypatch.setenv(k,v)
    eng = V6Engine(Exchange(),runner.live_settings("bundle_v5"), MemoryStore(), NullNotifier(), strategy=OfflineBundle())
    try:
        assert MarketStream(TESTNET_WS,SYMBOLS,("1m",),eng.strategy.wants_trades).url().count("@aggTrade")==6
    finally:
        eng.line.io.close()


def test_line_order_and_page_wire_contract_without_transport():
    ex=object.__new__(BinanceREST)
    calls=[]
    def req(method,path,params,**kw):
        calls.append((method,path,params,kw))
        return [] if "klines" in path else {"orderId":4,"clientOrderId":"single"}
    ex._req=req
    ex.limit_gtc(BTC,"SELL",D("1.2"),D("101"),"single")
    p=calls[-1][2]
    assert (p["type"],p["timeInForce"],p["quantity"],p["price"])==("LIMIT","GTC","1.2","101")
    ex.line_klines(BTC,"1m",60000,10**14)
    assert calls[-1][2]["endTime"]==1001*60000-1
    raw={"e":"aggTrade","s":BTC,"p":"101","q":"2","E":77,"T":76,"a":105}
    ev=parse_line_market(raw)
    assert (ev.t,ev.event_ms,ev.agg_id)==(76,77,105) and ev.receive_ns and ev.receive_ms


def test_actual_trade_pages_use_next_id_across_equal_timestamps():
    ex=object.__new__(BinanceREST)
    ex.clock=lambda: 1.
    params=[]
    def req(method,path,p,**kwargs):
        assert kwargs["critical"]
        params.append(p)
        ids=range(1000) if "fromId" not in p else [1000]
        return [dict(orderId=7,id=i,time=1,side="BUY",qty=".01",price="100",commission="0") for i in ids]
    ex._req=req
    trades=ex.line_trades(BTC,0)
    assert len(trades)==1001 and trades[0]["trade_id"]=="0"
    assert params[1]["fromId"]==1000 and "startTime" not in params[1]


def test_priority_fifo_and_nonblocking_other_symbol_protection(monkeypatch):
    r=Rig(monkeypatch)
    r.view(BTC)
    r.view("ETHUSDT")
    r.rt.io=Dispatch()
    q=EventQueue()
    r.rt.io.queue=q
    entered, release=threading.Event(),threading.Event()
    def wait(fn, sym):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("test barrier")
        return fn(sym)
    r.fx.inject("open_orders",wait,match=lambda s:s==BTC)
    try:
        r.event(BTC)
        assert entered.wait(2)
        # The blocked BTC read cannot hold ETH's first TP behind the market queue.
        j=r.rt.trades["ETHUSDT"]
        r.ex.fill_limit(j["entry"]["cid"],D(".4"))
        q.put(parse_line_market(dict(e="aggTrade",s=BTC,p="101",q="1",T=1,E=1,a=1)))
        q.put(OrderUpdate("ETHUSDT",{},r.eng.now_ms()))
        ev=q.get_nowait()
        assert isinstance(ev,OrderUpdate)
        r.eng.on_event(ev)
        while not j["times"].get("protected_ns"):
            r.eng.on_event(q.get(timeout=3))
        assert not release.is_set() and r.by_role("sl","ETHUSDT") and r.by_role("tp","ETHUSDT")
    finally:
        release.set()
        while r.rt.io.tasks:
            r.eng.on_event(q.get(timeout=3))
        r.rt.io.close()


def test_registered_source_hash_and_cache_mismatch_rolls_back(tmp_path):
    data=reference("data")
    manifest=json.loads((Path(__file__).parents[1]/"line_v1/source_manifest.json").read_bytes())
    if not data.FILTERS.is_file() or not (data.DAILY/"BTCUSDT.npz").is_file():
        pytest.skip("research filter and candle archives unavailable")
    assert hashlib.sha256(data.FILTERS.read_bytes()).hexdigest()==manifest["filter_sha256"]
    for sym in SYMBOLS:
        warm=data.load_daily(sym)
        assert hashlib.sha256(warm.tobytes()).hexdigest()==manifest["symbols"][sym]["daily"][2]
    ref=manifest["symbols"][BTC]["daily"]
    warm=data.load_daily(BTC)
    rows=[dict(open_time=int(b["start"])*60000,close_time=int(b["end"])*60000-1,
               open=b["o"],high=b["h"],low=b["l"],close=b["c"]) for b in warm]
    cache=CandleCache(tmp_path/"history.db",dict(manifest,fingerprint="fixture"))
    cache.append(BTC,1440,rows[:-1],ref[0],ref[1])
    with pytest.raises(ValueError,match="OHLC mismatch"):
        cache.append(BTC,1440,[dict(rows[-1], high=rows[-1]["high"]+1)],ref[0],ref[1])
    assert cache.cursor(BTC,1440,ref[0])==ref[1]-1440
    cache.append(BTC,1440,rows[-1:],ref[0],ref[1])
    cache.db.close()


def test_latency_percentiles_count_and_max():
    assert summary([dict(queue_ms=i) for i in range(1,101)])["queue_ms"] == dict(p50=50,p95=95,p99=99,max=100,count=100)


def test_runner_candle_worker_then_touch_between_minute_decisions(monkeypatch):
    r=Rig(monkeypatch,"T")
    minute=r.eng.now_ms()//60_000
    v=r.view(publish=False)
    class Feed:
        def fetch(self,*args):
            assert args[0]==BTC and args[1]==minute
            return v
    r.rt.feed=Feed()
    r.rt.onboard[BTC]=0
    r.eng.meta["last_bar_close"]=minute*60_000
    q=queue.Queue()
    runner.loop_once(r.eng,q,clock=r.clock,block=False)
    runner.loop_once(r.eng,q,clock=r.clock,block=False)
    assert BTC in r.rt.watches
    for i,px in ((812,"101"),(813,"100")):
        q.put(parse_line_market(dict(e="aggTrade",s=BTC,p=px,q="1",T=r.eng.now_ms(),E=r.eng.now_ms(),a=i)))
    runner.loop_once(r.eng,q,clock=r.clock,block=False)
    assert len(r.by_role("tp"))==len(r.by_role("sl"))==1
    assert sum(1 for n,_ in r.fx.calls if n=="market")==1


def test_existing_gtx_and_bundle_position_exclude_line_and_line_owns_its_exit(monkeypatch):
    r=Rig(monkeypatch)
    r.eng.st["intents"]["other"]={"sym":BTC,"pending":{"ocid":"other"}}
    r.view()
    assert not r.rt.owns(BTC)
    r.eng.st["intents"].clear()
    r.eng.st["pos"][BTC]={"cid":"real-H","bundle_cid":"H-older"}
    r.eng.execute([dict(type="exit",sym=BTC,owner="M-new",owner_time=1,reason="wrong_trade")])
    r.view()
    assert not r.rt.owns(BTC) and not r.ex.accepted
    r.eng.st["pos"].clear()
    r.view()
    assert not r.eng.enter(BTC,D(5),r.eng.now_ms(),fixed=dict(qty=2,stop_px=95,lev=5),bundle_cid="H-new")
    assert sum(1 for n,_ in r.fx.calls if n in ("limit_gtc","market"))==1


def test_triggered_tp_partial_then_expired_child_restores_only_the_e2_deficit(monkeypatch):
    r=Rig(monkeypatch,exit_mode="E2")
    r.ex.wallet=D(5000)
    r.view()
    r.fill("10")
    j=r.rt.trades[BTC]
    old=r.by_role("tp")[0]
    del r.ex.algos[old["id"]]
    child_id=str(next(r.ex._id))
    r.ex._fill(BTC,D(-2),old["stop_price"],child_id)
    r.ex._algo_end(old,"FINISHED",child_id,D(2),old["stop_price"])
    r.ex.algo_hist[old["client_id"]]["order_status"]="PARTIALLY_FILLED"
    r.event()
    assert not r.by_role("tp") and not j.get("be")
    r.ex.algo_hist[old["client_id"]]["order_status"]="EXPIRED"
    r.event()
    assert [o["qty"] for o in r.by_role("tp")]==[D(3)]
    r.ex.set_price(BTC,D(115))
    r.event()
    assert j.get("be") and r.ex.positions([BTC])[BTC]["amt"]==5


def test_no_orphans_after_graceful_shutdown_cancel_ack_delay(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.ex.hold_cancel=True
    r.rt.shutdown()
    assert r.rt.draining() and r.by_role("pre")
    r.ex.hold_cancel=False
    for _ in range(3):
        r.clock.t+=.5
        r.rt.drain_tick()
    r.assert_clean()
    assert not r.rt.draining()


def test_already_pledged_exchange_margin_is_deducted_once(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    reserve=D(r.rt.trades[BTC]["margin_reserved"])
    def available(read):
        return dict(read(),available=D(50),order_margin_by_symbol={BTC:reserve})
    r.fx.inject("account",available,2)
    r.view("ETHUSDT")
    assert "ETHUSDT" in r.rt.trades


def test_mark_equity_halts_only_line_until_engine_daily_guard_triggers(monkeypatch):
    from live_v6.events import Mark
    r=Rig(monkeypatch)
    r.view()
    r.view("ETHUSDT")
    r.fill("1","ETHUSDT")
    # A separate legacy GTX with a journalled CID remains live until the daily guard cancels it.
    cid="v6test-gtx"
    order=r.ex.limit_postonly("SOLUSDT","BUY",D(1),D(98),cid)
    r.eng.st["intents"][cid]={"cid":cid,"T":r.eng.now_ms(),"sym":"SOLUSDT","qty":"1","side":1,"pre_cid":cid+"p",
                              "pending":{"ocid":cid,"order_id":order["id"],"placed_ms":r.eng.now_ms(),"filled":"0"}}
    r.rt.valuation=(r.eng.now_ms(),D(1000),D(0),{"ETHUSDT":(D(1),D(101),D(0))},{})
    r.eng.on_event(Mark("ETHUSDT",D(1),r.eng.now_ms()))
    assert r.rt.state["day"]["halted"]
    assert r.ex.orders[cid]["status"]=="NEW" and not r.rt.owns(BTC)
    assert r.eng.entries_allowed()
    r.eng.meta.update(dl_base="1000")
    r.eng._daily_halt_trigger(r.eng.now_ms(), D(900), D(900))
    assert r.ex.orders[cid]["status"]=="CANCELED" and not r.eng.entries_allowed()
    assert r.by_role("sl","ETHUSDT") and r.by_role("tp","ETHUSDT")


def test_failed_tp_flattens_known_quantity_while_cancel_request_is_blocked(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.rt.io=Dispatch()
    q=EventQueue()
    r.rt.io.queue=q
    entered, release=threading.Event(),threading.Event()
    def wait(fn,*args):
        entered.set()
        assert release.wait(5)
        return fn(*args)
    r.fx.inject("cancel",wait,match=lambda s,o:o["kind"]=="std")
    r.fx.inject("take_profit","reject")
    try:
        r.fill(".4")
        while not entered.is_set() or r.ex.positions([BTC])[BTC]["amt"]:
            r.eng.on_event(q.get(timeout=3))
        assert not release.is_set()
        assert sum(o["executed_qty"] for o in r.ex.orders.values() if o["reduce_only"])==D(".4")
    finally:
        release.set()
        while r.rt.io.tasks:
            r.eng.on_event(q.get(timeout=3))
        r.rt.io.close()
    r.rt.io=Dispatch(immediate=True)
    r.event()
    r.assert_clean()


def test_stream_partial_fill_protected_before_entry_http_ack(monkeypatch):
    r = Rig(monkeypatch)
    r.rt.io = Dispatch()
    events = EventQueue()
    r.rt.io.queue = events
    accepted, release = threading.Event(), threading.Event()

    def delayed_ack(submit, *args):
        ack = dict(submit(*args))
        accepted.set()
        events.put(OrderUpdate(BTC, {}, r.eng.now_ms()))
        assert release.wait(5)
        return ack

    r.fx.inject("limit_gtc", delayed_ack)
    try:
        r.view()
        while not accepted.is_set():
            r.eng.on_event(events.get(timeout=3))
        trade = r.rt.trades[BTC]
        r.fill(".4")
        while not trade["times"].get("protected_ns"):
            r.eng.on_event(events.get(timeout=3))
        assert "reply_ns" not in trade["times"]
        assert r.by_role("tp")[0]["qty"] == r.by_role("sl")[0]["qty"] == D(".4")
        assert r.ex.get_order(BTC, trade["entry"]["cid"])["status"] == "CANCELED"
    finally:
        release.set()
        while r.rt.io.tasks:
            r.eng.on_event(events.get(timeout=3))
        r.rt.io.close()
    assert trade["entry"]["status"] == "CANCELED" and D(trade["entry"]["filled"]) == D(".4")


def test_account_exposure_outside_managed_symbols_blocks_new_risk(monkeypatch):
    r = Rig(monkeypatch)
    def extra_position(read):
        return dict(read(), mark_exposure={"BNBUSDT": (D(1), D(600), D(0))})
    r.fx.inject("account", extra_position)
    r.view()
    assert not r.rt.owns(BTC) and not r.ex.accepted


def test_first_partial_sends_sl_and_enforces_deadline_while_tp_post_waits(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.ex.cancel(BTC, r.by_role("pre")[0])
    r.rt.io = Dispatch()
    events = r.rt.io.queue = EventQueue()
    entered, release = threading.Event(), threading.Event()

    def slow_tp(submit, *args):
        entered.set()
        assert release.wait(5)
        return submit(*args)

    def pump_until(done):
        deadline = time.monotonic() + 3
        while not done():
            assert time.monotonic() < deadline
            try:
                r.eng.on_event(events.get(timeout=.05))
            except queue.Empty:
                pass

    r.fx.inject("take_profit", slow_tp)
    try:
        r.fill(".4")
        pump_until(entered.is_set)
        assert [o["qty"] for o in r.by_role("sl")] == [D(".4")]
        assert not r.by_role("tp") and r.ex.positions([BTC])[BTC]["amt"] == D(".4")
        class IdleMarket:
            def get(self, timeout):
                assert timeout == pytest.approx(.8)  # the normal loop budget is 1 s
                r.clock.t += timeout
                raise queue.Empty
        runner.loop_once(r.eng, IdleMarket(), clock=r.clock)
        pump_until(lambda: r.ex.positions([BTC])[BTC]["amt"] == 0)
        assert not release.is_set()
        assert [a[2] for m, a in r.fx.calls if m == "market" and a[-1] is True] == [D(".4")]
    finally:
        release.set()
        pump_until(lambda: not r.rt.io.tasks)
        r.rt.io.close()
    r.rt.io = Dispatch(immediate=True)
    r.event()
    r.assert_clean()


@pytest.mark.parametrize("cmd", ["status", "check"])
def test_read_commands_do_not_overwrite_a_concurrent_live_journal(monkeypatch, tmp_path, capsys, cmd):
    r = Rig(monkeypatch)
    r.view()
    path = tmp_path / "state.json"
    writer = JsonStore(path)
    state = r.store.load()
    state["pos"]["BTWUSDT"] = {"cid": "v6H", "stop_seq": 41}
    writer.save(state)

    class Reader(JsonStore):
        def load(self):
            old = super().load()
            state["pos"]["BTWUSDT"]["stop_seq"] = 42
            writer.save(state)
            return old

        def save(self, state):
            pytest.fail(f"{cmd} attempted to write the live journal")

    built = []
    def build():
        engine = V6Engine(r.fx, runner.live_settings("bundle_v5"), Reader(path), NullNotifier(), strategy=OfflineBundle())
        built.append(engine)
        return r.ex, engine

    r.ex.base_url = "offline"
    state["line_v1"]["network"] = "offline"
    monkeypatch.setattr(runner, "build", build)
    monkeypatch.setattr(sys, "argv", ["live_v6", cmd])
    try:
        runpy.run_module("live_v6.__main__", run_name="__main__")
        output = json.loads(capsys.readouterr().out)
        assert "positions" in output
        assert writer.load()["pos"]["BTWUSDT"]["stop_seq"] == 42
        assert list(tmp_path.iterdir()) == [path]
    finally:
        for engine in built:
            engine.line.io.close()


@pytest.mark.parametrize("enabled", [False, True])
def test_first_tick_error_uses_retry_only_with_line(caplog, enabled):
    class Engine:
        line = object() if enabled else None
        attempts = 0

        def tick(self, force_reconcile=True):
            self.attempts += 1
            if self.attempts == 1:
                raise ValueError("injected first-tick failure")

    eng = Engine()
    def serve():
        runner.serve(eng, queue.Queue(), lambda: eng.attempts >= 2, block=False)
    if enabled:
        serve()
        assert eng.attempts == 2 and "initial tick failed" in caplog.text
    else:
        with pytest.raises(ValueError, match="injected first-tick"):
            serve()
        assert eng.attempts == 1


def test_enabled_optional_account_and_tick_fields_can_be_malformed():
    ex = object.__new__(BinanceREST)
    ex.line = object()
    ex._req = lambda *args: {"assets": [dict(asset="USDT", walletBalance="31", availableBalance="30")],
                             "positions": [{"openOrderInitialMargin": "0.00000"}, None,
                                           {"symbol": BTC, "positionAmt": "bad"}]}
    account = ex.account()
    assert account["equity"] == account["wallet"] == 31 and not account["exposure_confirmed"]
    for a, event_ms in ((None, 42), ("bad", []), (123, "invalid")):
        trade = parse_line_market(dict(e="aggTrade", s=BTC, p="10", q="2", T=20, E=event_ms, a=a))
        assert (trade.price, trade.qty, trade.t) == (D(10), D(2), 20)
        assert getattr(trade, "agg_id", None) is None
