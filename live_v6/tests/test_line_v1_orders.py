"""Exercise actual engine callbacks, journal, conditional children and read-back using an offline exchange."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from live_v6.engine import V6Engine
from live_v6.events import AccountUpdate, LineTrade, Mark, OrderUpdate, StreamStatus, parse_line_market
from live_v6.line_v1.config import Policy, SYMBOLS
from live_v6.line_v1.history import View
from live_v6.line_v1.levels import Snapshot, zone
from live_v6.line_v1.orders import net
from live_v6.line_v1.runtime import LineRuntime
from live_v6.line_v1.signals import Market
from live_v6.notify import NullNotifier
from live_v6.runner import live_settings
from live_v6.store import MemoryStore
from live_v6.strategies.base import Strategy
from . import fakes
from .fakes import FakeExchange, FaultEx, ProcessKilled

D = Decimal
BTC = SYMBOLS[0]
MIDNIGHT = 1796569200  # UTC 15:00 / KST 00:00
WRITES = {"limit_gtc", "market", "stop", "take_profit", "cancel", "set_margin_type", "set_leverage"}


class Clock:
    def __init__(self):
        self.t = (MIDNIGHT+32400)//86400*86400-32400

    def __call__(self):
        return self.t


class OfflineBundle(Strategy):
    name = "bundle_v5"
    stream_intervals = ("1m",)


class Exchange(FakeExchange):
    def __init__(self):
        super().__init__(prices={s: "101" for s in SYMBOLS})
        self.lev = dict.fromkeys(SYMBOLS, 5)
        self.mt = dict.fromkeys(SYMBOLS, "CROSSED")
        self.hold_cancel = False
        self.reflected_margin = {}

    def exchange_info(self):
        info = super().exchange_info()
        row = deepcopy(next(s for s in info["symbols"] if s["symbol"] == "DOGEUSDT"))
        row["symbol"] = "ADAUSDT"
        info["symbols"].append(row)
        return info

    def brackets(self, sym):
        return super().brackets("DOGEUSDT" if sym == "ADAUSDT" else sym)

    def limit_gtc(self, sym, side, qty, price, cid):
        return super().limit_postonly(sym, side, qty, price, cid)

    def line_trades(self, sym, start, from_id):
        return [r for r in self.fills if r["symbol"] == sym and r["time"] >= start
                and (from_id is None or int(r["trade_id"]) >= from_id)]

    def cancel(self, sym, order):
        if self.hold_cancel and order["kind"] == "std":
            return
        super().cancel(sym, order)

    def algo_order(self, sym, cid):
        row = super().algo_order(sym, cid)
        if row and row.get("order_id") and "order_status" not in row:
            row["order_status"] = "FILLED"
        return row

    def account(self):
        return dict(super().account(), order_margin_by_symbol=self.reflected_margin)


def policy(mode="L", exit_mode="E1", **kw):
    env = dict(RISK_PCT="1", ENTRY_MODE=mode, EXIT_MODE=exit_mode, SCORE_MIN="4", R_MIN="1.5",
               SL_ATR_MULT=".25", MAX_OPEN_RISK_PCT="6", MAX_TICK_AGE_MS="600", PROTECT_ACK_MS="800")
    return Policy.read({"LIVE_V6_LINE_"+k:v for k,v in dict(env,**kw).items()}, simulated=True)


class Rig:
    def __init__(self, monkeypatch, mode="L", exit_mode="E1"):
        self.clock = Clock()
        monkeypatch.setattr(fakes, "time", SimpleNamespace(time=self.clock))
        self.ex = Exchange()
        self.fx = FaultEx(self.ex)
        self.store = MemoryStore()
        self.p = policy(mode, exit_mode)
        self.boot()
        self.rt.refresh_account()

    def boot(self, policy_override=None):
        eng = V6Engine(self.fx, live_settings("bundle_v5"), self.store, NullNotifier(),
                       clock=self.clock, sleep=lambda _: None, strategy=OfflineBundle())
        if eng.line:
            eng.line.io.close()
        self.eng = eng
        self.rt = eng.line = LineRuntime(eng, policy_override or self.p, immediate=True)
        eng.startup()
        assert eng.started
        eng.strategy.wants_trades = self.rt.policy.entry == "T"

    def view(self, sym=BTC, target=114, side=1, *, publish=True, entry=100):
        minute = int(self.clock.t//60)
        snap_t = minute-minute%240
        price = entry+side
        zones = [zone(entry-4,entry,[2],{2:4},snap_t,"horizontal") if side==1 else
                 zone(entry,entry+4,[3],{3:4},snap_t,"horizontal")]
        if target is not None:
            z = (target,target+1,3) if side==1 else (target-1,target,2)
            zones.append(zone(z[0],z[1],[z[2]],{z[2]:4},snap_t,"horizontal"))
        snap = Snapshot(snap_t, Market(price,4.,4.,49 if side==1 else 51,side,0),tuple(zones),(),tuple(zones))
        bar = (price,price,price,price)
        v = View(sym,minute,snap,bar,bar,price,price)
        if publish:
            self.rt.publish(v)
        return v

    def trade(self, price, seq, *, age=0, sym=BTC):
        t = self.eng.now_ms()-age
        self.eng.on_event(LineTrade(sym,D(str(price)),D(1),t,seq,t,100))

    def event(self, sym=BTC):
        self.eng.on_event(OrderUpdate(sym, {}, self.eng.now_ms()))

    def fill(self, q, sym=BTC):
        j = self.rt.trades[sym]
        cid = j["entry"]["cid"]
        self.ex.fill_limit(cid,D(q))
        o = self.ex.get_order(sym,cid)
        update = OrderUpdate(sym,{"s":sym,"c":cid,"i":o["id"],"z":str(o["executed_qty"]),"ap":str(o["avg_price"]),
                                  "X":o["status"],"x":"TRADE","T":self.eng.now_ms()},self.eng.now_ms())
        self.eng.on_event(update)
        return update

    def by_role(self, role, sym=BTC):
        j = self.rt.trades[sym]
        cids = {o["cid"] for o in j["legs"] if o["role"] == role}
        return [o for o in self.ex.open_orders(sym) if o["client_id"] in cids]

    def assert_clean(self, sym=BTC):
        assert sym not in self.rt.trades
        assert self.ex.positions([sym])[sym]["amt"] == 0
        assert not self.ex.open_orders(sym)
        assert all(n==1 for n in self.ex.accepted.values())


def test_l_partial_cancel_race_dedup_and_full_cleanup(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    j = r.rt.trades[BTC]
    assert j["entry"]["status"] == "NEW" and D(j["qty"]) == 2
    assert r.ex.orders[j["entry"]["cid"]]["price"] == 100
    assert not r.rt.state["used"] and len(r.by_role("pre")) == 1
    r.ex.hold_cancel = True
    update = r.fill(".4")
    assert [o["qty"] for o in r.by_role("sl")] == [D(".4")]
    assert sum(o["qty"] for o in r.by_role("tp")) == D(".4")
    r.fill(".3")
    r.eng.on_event(update)
    assert net(j) == D(".7") and r.rt.state["used"][BTC] == [2]
    assert [o["qty"] for o in r.by_role("sl")] == [D(".7")]
    assert sum(o["qty"] for o in r.by_role("tp")) == D(".7")
    r.ex.hold_cancel = False
    r.event()
    r.ex.set_price(BTC, D("94"))
    r.event()
    r.assert_clean()


@pytest.mark.parametrize("side", [1,-1])
def test_t_first_contract_tick_same_millisecond_market_once(monkeypatch,side):
    r = Rig(monkeypatch,"T")
    r.ex.price[BTC] = D(100+side)
    r.view(side=side,target=114 if side==1 else 86)
    r.eng.on_event(Mark(BTC,D(100),r.eng.now_ms()))
    assert not r.ex.accepted
    r.trade(100+side,22)
    r.ex.price[BTC] = D(100)
    r.trade(100,23)
    r.trade(100-side,24)
    r.trade(100,24)
    entries = [o for o in r.ex.orders.values() if not o["reduce_only"]]
    assert len(entries) == 1
    assert len(r.by_role("tp")) == len(r.by_role("sl")) == 1
    assert entries[0]["side"] == ("BUY" if side==1 else "SELL")


@pytest.mark.parametrize("fault", ["duplicate","reverse","gap","old","disconnect","boundary","missing_event_time"])
def test_bad_ticks_and_old_arms_never_enter(monkeypatch,fault):
    r=Rig(monkeypatch,"T")
    r.view()
    r.trade(101,10)
    if fault=="disconnect":
        r.eng.on_event(StreamStatus("user",False))
        r.eng.on_event(StreamStatus("user",True))
    if fault=="boundary":
        r.clock.t+=3600
    if fault == "missing_event_time":
        r.eng.on_event(parse_line_market(dict(e="aggTrade",s=BTC,p="100",q="1",T=r.eng.now_ms(),a=11)))
    else:
        r.trade(100,{"duplicate":10,"reverse":9,"gap":13}.get(fault,11),age=601 if fault=="old" else 0)
    assert not r.ex.accepted


@pytest.mark.parametrize("method", ["stop","limit_gtc"])
def test_prearm_or_entry_reject_no_orphan(monkeypatch,method):
    r=Rig(monkeypatch)
    r.fx.inject(method,"reject")
    r.view()
    r.assert_clean()
    assert not r.rt.state["used"]
    if method=="stop":
        assert not any(n=="limit_gtc" for n,_ in r.fx.calls)


@pytest.mark.parametrize("method", ["take_profit","stop"])
def test_unprotected_first_fill_cancel_and_flatten(monkeypatch,method):
    r=Rig(monkeypatch)
    r.view()
    r.fx.inject(method,"reject")
    r.fill(".4")
    r.event()
    r.assert_clean()
    assert [o["executed_qty"] for o in r.ex.orders.values() if o["reduce_only"]] == [D(".4")]


def test_tp_replacement_old_survives_rejection_and_new_ack_precedes_cancel(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.fill("2")
    old = r.by_role("tp")[0]
    sl = r.by_role("sl")[0]
    r.clock.t+=4*3600
    r.fx.inject("take_profit","reject")
    r.view(target=112)
    assert r.by_role("tp")==[old] and r.by_role("sl")==[sl]
    for target in (118,111,None):
        r.clock.t+=4*3600
        r.view(target=target)
        r.event()
        assert r.by_role("sl")==[sl]
        assert len(r.by_role("tp"))==1
        assert r.by_role("tp")[0]["stop_price"] == (D(target)-D(".4") if target else D("110.6"))


def test_kst_halt_at_inclusive_threshold_keeps_protection_and_restart(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.view("ETHUSDT")
    r.fill("1", "ETHUSDT")
    r.ex.price["ETHUSDT"]=D(100)
    r.ex.wallet=D("900.01")
    r.rt.refresh_account()
    assert not r.rt.state["day"]["halted"]
    r.ex.wallet=D(900)
    r.eng.on_event(AccountUpdate({},r.eng.now_ms()))
    assert r.rt.state["day"]["halted"] and not r.rt.available()
    assert r.eng.entries_allowed()
    r.assert_clean(BTC)
    assert r.by_role("tp","ETHUSDT") and r.by_role("sl","ETHUSDT")
    r.ex.wallet=D(1000)
    r.boot()
    r.rt.refresh_account()
    r.view()
    assert BTC not in r.rt.trades
    r.clock.t+=86400
    r.rt.refresh_account()
    assert r.eng.entries_allowed()
    r.view()
    assert BTC in r.rt.trades


def test_first_boot_midday_and_net_withdrawal(monkeypatch):
    r=Rig(monkeypatch)
    r.ex.wallet=D(850)
    r.ex.incomes.append(dict(type="TRANSFER",amount=D(-150),time=r.eng.now_ms(),tran_id="4",symbol=""))
    r.rt.refresh_account()
    assert r.rt.available()
    r.clock.t+=86400+60
    r.rt.refresh_account()
    assert not r.rt.available() and "base" not in r.rt.state["day"]
    r.clock.t += 86400-60
    r.rt.refresh_account()
    assert r.rt.available() and D(r.rt.state["day"]["base"]) == 850


@pytest.mark.parametrize("boundary", ["pre","entry","tp","close","cleanup"])
def test_crash_after_write_recover_by_same_cid(monkeypatch,boundary):
    r=Rig(monkeypatch)
    if boundary in ("pre","entry"):
        r.fx.inject("stop" if boundary=="pre" else "limit_gtc","kill_after")
        with pytest.raises(ProcessKilled):
            r.view()
    else:
        r.view()
        if boundary=="tp":
            r.fx.inject("take_profit","kill_after")
        elif boundary=="close":
            r.fx.inject("take_profit","reject")
            r.fx.inject("market","kill_after")
        else:
            r.fill("2")
            r.ex.set_price(BTC,D(94))
            r.fx.inject("cancel","kill_after")
        with pytest.raises(ProcessKilled):
            r.event() if boundary=="cleanup" else r.fill(".4")
    r.boot(Policy())
    r.event()
    if r.ex.positions([BTC])[BTC]["amt"]:
        assert r.by_role("sl") and r.by_role("tp")
        r.ex.set_price(BTC,D(94))
        r.event()
    r.assert_clean()


def test_shared_account_leaves_foreign_position_and_prefix_order_untouched(monkeypatch):
    r=Rig(monkeypatch)
    r.ex.open_position_raw(BTC,"1")
    ext = r.ex.stop("ETHUSDT","BUY",D(110),"v6looks-ownedp",D(1))
    r.boot()
    r.eng.started=False
    r.fx.calls.clear()
    r.eng.startup()
    r.eng.tick()
    r.eng.emergency_flatten_all("test")
    assert not [(m,a) for m,a in r.fx.calls if m in WRITES and a[0] in (BTC,"ETHUSDT")]
    assert r.ex.positions([BTC])[BTC]["amt"]==1 and r.ex.open_orders("ETHUSDT")==[ext]


def test_manual_reopening_same_amount_never_closed(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.fill("1")
    r.ex.set_price(BTC,D(94))
    r.ex.open_position_raw(BTC,"1")
    calls=len(r.fx.calls)
    r.event()
    r.boot(Policy())
    assert r.rt.trades[BTC]["quarantine"]
    assert not [(n,a) for n,a in r.fx.calls[calls:] if n in ("stop","take_profit","market","set_leverage","set_margin_type")]
    assert r.ex.positions([BTC])[BTC]["amt"]==1


def test_e2_only_half_taken_breakeven_then_monotone_trail_and_expiry(monkeypatch):
    r = Rig(monkeypatch, exit_mode="E2")
    r.ex.wallet = D(5000)
    r.view()
    r.fill("10")
    j = r.rt.trades[BTC]
    original = r.by_role("tp")[0]
    assert original["qty"] == 5
    r.clock.t += 4*3600
    r.view(target=117)
    assert j["tp_deferred"] == "atomic_partial_amend_unavailable" and r.by_role("tp") == [original]
    r.ex.set_price(BTC,D(120))
    r.event()
    assert net(j) == 5 and D(j["stop"]) >= D(j["be"]) > 100
    assert not r.by_role("tp")
    assert r.by_role("sl")[0]["qty"] == 5
    r.clock.t += 4*3600
    view = r.view(target=106,publish=False)
    view.high=129
    r.rt.publish(view)
    assert D(j["stop"])==117
    r.clock.t += 4*3600
    r.view()
    assert D(j["stop"])==117
    r.clock.t = j["expires"]/1000
    r.rt.tick()
    r.event()
    r.assert_clean()


def test_subminimum_half_sticks_to_whole_tp(monkeypatch):
    r = Rig(monkeypatch, exit_mode="E2")
    r.view()
    r.ex.hold_cancel = True
    r.fill(".001")
    j = r.rt.trades[BTC]
    assert j["fallback"]=="partial_below_minimum"
    r.fill(".999")
    assert j["exit"]=="E1" and sum(o["qty"] for o in r.by_role("tp"))==1


def test_failed_protection_ban_recovery_and_new_fill_while_close_pending(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.ex.hold_cancel = True
    def ban(fn,*a):
        r.fx.inject("positions","unavailable",2)
        raise fakes.OrderRejected(-2010,"protection rejected")
    r.fx.inject("take_profit",ban)
    r.fill(".4")
    j = r.rt.trades[BTC]
    assert j["closing"]=="initial_tp_rejected" and r.by_role("pre")
    r.ex.fill_limit(j["entry"]["cid"],D(".3"))
    r.ex.hold_cancel = False
    r.boot(Policy())
    for _ in range(3):
        r.event()
    r.assert_clean()
    assert sum(o["executed_qty"] for o in r.ex.orders.values() if o["reduce_only"])==D(".7")


def test_protect_ack_deadline_lost_response_and_zero_qty_not_assumed(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fx.inject("take_profit","unavailable")
    r.fill(".4")
    j = r.rt.trades[BTC]
    tp, = [leg for leg in j["legs"] if leg["role"] == "tp"]
    assert j.get("deadline") and tp["status"] == "SENDING"
    assert r.by_role("sl")[0]["qty"] == D(".4")
    r.clock.t += .801
    r.rt.tick()
    r.event()
    assert r.ex.positions([BTC])[BTC]["amt"]==0
    assert not r.ex.open_orders(BTC) and j["cleanup_due"]
    # A successful CID query, both order lists, the fill ledger and explicit flat now agree.
    r.boot(Policy())
    assert not r.rt.owns(BTC) and tp["status"] == "UNSENT"
    assert len([a for m,a in r.fx.calls if m=="take_profit"])==1


def test_missing_position_or_one_empty_order_book_never_releases(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    j=r.rt.trades[BTC]
    r.fx.inject("positions",lambda fn, syms:{})
    r.event()
    r.fx.inject("open_orders",lambda fn, s:[o for o in fn(s) if o["kind"]=="std"])
    r.event()
    assert r.rt.owns(BTC) and not j.get("closing")
    assert len(r.by_role("sl"))==len(r.by_role("tp"))==1


def test_restart_during_tp_replace_and_cancel_ack_still_open(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.fill("2")
    sl=r.by_role("sl")[0]
    r.clock.t+=4*3600
    r.fx.inject("take_profit","kill_after")
    with pytest.raises(ProcessKilled):
        r.view(target=116)
    assert len(r.by_role("tp"))==2 and r.by_role("sl")==[sl]
    r.fx.inject("cancel",lambda *a:None)
    r.boot(Policy())
    for _ in range(3):
        r.event()
    assert r.by_role("sl")==[sl]
    assert [o["stop_price"] for o in r.by_role("tp")]==[D("115.6")]
    assert r.rt.trades[BTC]["tp"]=="115.6"
    r.ex.set_price(BTC,D(116))
    r.event()
    r.assert_clean()


def test_zero_risk_restart_cancels_pending_but_manages_open_and_only_own_orders(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.view("ETHUSDT")
    r.fill("2","ETHUSDT")
    r.boot(Policy())
    r.assert_clean(BTC)
    assert r.by_role("sl","ETHUSDT") and r.by_role("tp","ETHUSDT")
    r.clock.t+=4*3600
    r.view("ETHUSDT",target=116)
    r.event("ETHUSDT")
    assert r.by_role("tp","ETHUSDT")[0]["stop_price"]==D("115.6")
    assert not [m for m,_ in r.fx.calls if m=="market"]
    r.rt.shutdown()
    assert r.by_role("tp","ETHUSDT") and r.by_role("sl","ETHUSDT")


def test_pending_repricing_waits_for_terminal_and_retains_pre_stop(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    j=r.rt.trades[BTC]
    r.ex.hold_cancel=True
    r.clock.t+=3600*4
    r.view(entry=99)
    assert r.rt.trades[BTC] is j and not r.rt.state["used"] and r.by_role("pre")
    assert len([m for m,_ in r.fx.calls if m=="limit_gtc"])==1
    r.ex.hold_cancel=False
    r.event()
    r.event()
    assert r.rt.trades[BTC] is not j and D(r.rt.trades[BTC]["entry"]["px"])==99
    assert len(r.ex.open_orders(BTC))==2


def test_shared_reservations_all_six_and_new_filter_guard(monkeypatch):
    r=Rig(monkeypatch)
    r.rt.policy=policy(MAX_OPEN_RISK_PCT="3")
    for sym in SYMBOLS:
        r.view(sym)
    assert list(r.rt.trades)==list(SYMBOLS[:3])
    assert sum(D(j["risk"]) for j in r.rt.trades.values())==30
    r.rt.shutdown()
    assert not r.rt.trades
    r.rt.stopping=False
    r.rt.policy=policy(RISK_PCT=".0001")
    r.view()
    assert not r.rt.trades and r.rt.available()
    r.rt.policy=policy()
    r.fx.inject("brackets",lambda fn,s:[])
    r.view()
    assert not r.rt.trades


def test_response_loss_after_market_submit_single_cid_and_no_retroactive_tick(monkeypatch):
    r=Rig(monkeypatch,"T")
    r.view()
    r.trade(101,5)
    r.fx.inject("market","lost")
    r.trade(100,6)
    assert sum(1 for n,_ in r.fx.calls if n=="market")==1
    assert len(r.by_role("tp"))==len(r.by_role("sl"))==1
    r.boot(Policy())
    assert len(r.by_role("tp"))==len(r.by_role("sl"))==1
    r.trade(100,7)
    assert sum(1 for n,_ in r.fx.calls if n=="market")==1


def test_l_restores_only_valid_pending_plan_and_preserves_budget(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    orig=deepcopy(r.rt.trades[BTC]["entry"])
    r.boot()
    r.view()
    assert r.rt.trades[BTC]["entry"]==orig
    assert len([n for n,_ in r.fx.calls if n=="limit_gtc"])==1


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_restart_distinguishes_gtc_fill_before_or_after_old_plan_expiry(monkeypatch, offset):
    r = Rig(monkeypatch)
    r.view()
    entry = r.rt.trades[BTC]
    boundary = entry["valid_until"] // 1000
    r.clock.t = boundary + offset
    r.ex.fill_limit(entry["entry"]["cid"], D(".4"))
    r.clock.t = boundary + 5
    r.boot(Policy())
    r.event()
    if offset < 0:
        assert r.by_role("tp")[0]["qty"] == r.by_role("sl")[0]["qty"] == D(".4")
        assert r.ex.positions([BTC])[BTC]["amt"] == D(".4")
    else:
        r.assert_clean()
        assert r.rt.state["last_closed"][BTC]["closing"] == "fill_after_invalid_plan"


def test_new_filter_after_prearm_prevents_entry_without_spending_pivots(monkeypatch):
    r=Rig(monkeypatch)
    def change_later(fn,*args):
        def tighten(read):
            info=read()
            sym=next(s for s in info["symbols"] if s["symbol"]==BTC)
            next(f for f in sym["filters"] if f["filterType"]=="MIN_NOTIONAL")["notional"]="10000"
            return info
        r.fx.inject("exchange_info",tighten)
        return fn(*args)
    r.fx.inject("stop",change_later)
    r.view()
    r.assert_clean()
    assert BTC not in r.rt.state["used"]
    assert not [n for n,_ in r.fx.calls if n=="limit_gtc"]


def test_late_entry_after_tp_is_closed_even_when_both_fills_precede_one_poll(monkeypatch):
    r=Rig(monkeypatch)
    r.view()
    r.ex.hold_cancel=True
    r.fill(".4")
    j=r.rt.trades[BTC]
    r.ex.set_price(BTC,D(114))
    assert r.ex.positions([BTC])[BTC]["amt"]==0
    r.ex.fill_limit(j["entry"]["cid"],D(".3"))
    r.ex.hold_cancel=False
    r.event()
    r.event()
    r.assert_clean()
    assert sum(o["executed_qty"] for o in r.ex.orders.values() if o["reduce_only"])==D(".3")


def test_local_tick_age_checked_after_prearm_and_again_before_submission(monkeypatch):
    r=Rig(monkeypatch,"T")
    def delayed(fn,*args):
        response=fn(*args)
        r.clock.t+=.601
        return response
    r.fx.inject("stop",delayed)
    r.view()
    r.trade(101,1)
    r.trade(100,2)
    r.assert_clean()
    assert not [n for n,_ in r.fx.calls if n=="market"]


def test_reduction_after_actual_418_waits_for_unban_and_preserves_pre_stop(monkeypatch):
    from live_v6.exchange import RateLimited
    r=Rig(monkeypatch)
    r.view()
    def reject_and_ban(fn,*a):
        def blocked(read,*args):
            raise RateLimited("418")
        r.fx.inject("open_orders",blocked,1)
        raise fakes.OrderRejected(-2010,"TP")
    r.fx.inject("take_profit",reject_and_ban)
    r.fill(".4")
    j=r.rt.trades[BTC]
    assert j["closing"]=="initial_tp_rejected"
    assert r.ex.positions([BTC])[BTC]["amt"]==D(".4") and r.by_role("pre")
    r.boot(Policy())
    r.event()
    r.assert_clean()


def test_quarantine_keeps_and_restores_owned_protection(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    sl, = r.by_role("sl")
    tp, = r.by_role("tp")
    foreign = r.ex.limit_postonly(BTC, "BUY", D(1), D(98), "manual-limit")
    r.fx.calls.clear()
    r.event()
    r.rt.suspend("daily_halt")
    r.boot(Policy())
    assert r.rt.trades[BTC]["quarantine"]
    assert r.by_role("sl") == [sl] and r.by_role("tp") == [tp]
    assert not [m for m, _ in r.fx.calls if m in WRITES]
    r.ex.cancel(BTC, sl)
    r.event()
    new, = r.by_role("sl")
    assert new["client_id"] != sl["client_id"] and new["qty"] == 2 and new["reduce_only"]
    assert r.by_role("tp") == [tp] and r.ex.get_order(BTC, foreign["client_id"])["status"] == "NEW"


def test_quarantine_with_unattributed_fills_cancels_only_remaining_entry(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.ex.hold_cancel = True
    r.fill(".4")
    j = r.rt.trades[BTC]
    protections = {o["client_id"] for o in r.ex.open_orders(BTC) if o["kind"] == "algo"}
    r.ex.market(BTC, "SELL", D(".1"), "manual-close", True)
    r.ex.hold_cancel = False
    r.fx.calls.clear()
    r.event()
    r.rt.shutdown()
    assert j["quarantine"] and j["unmatched"]
    assert {a[1]["client_id"] for m, a in r.fx.calls if m == "cancel"} == {j["entry"]["cid"]}
    assert {o["client_id"] for o in r.ex.open_orders(BTC)} == protections
    assert not [m for m, _ in r.fx.calls if m in ("stop", "take_profit", "market")]


@pytest.mark.parametrize("cause", ["line_day", "engine_halt", "stream_down", "shutdown"])
def test_halt_with_partial_entry_retains_every_existing_protection(monkeypatch, cause):
    r = Rig(monkeypatch)
    r.view()
    r.ex.hold_cancel = True
    r.fill(".4")
    entry = r.rt.trades[BTC]["entry"]["cid"]
    protections = {row["client_id"] for row in r.ex.open_orders(BTC) if row["kind"] == "algo"}
    assert len(protections) == 3  # pre-stop, filled-quantity stop, take-profit
    r.fx.calls.clear()
    r.ex.hold_cancel = False
    if cause == "line_day":
        assert not r.rt.account_check(D(900), D(0))
    elif cause == "engine_halt":
        r.eng.halt("operator")
    elif cause == "stream_down":
        r.eng.on_event(StreamStatus("market", False))
    else:
        r.rt.shutdown()
    r.event()
    assert r.ex.get_order(BTC, entry)["status"] == "CANCELED"
    assert {a[1]["client_id"] for m, a in r.fx.calls if m == "cancel"} == {entry}
    assert {row["client_id"] for row in r.ex.open_orders(BTC)} == protections


def test_unsent_reduction_resolves_by_cid_after_418_and_restart(monkeypatch):
    from live_v6.exchange import RateLimited
    r = Rig(monkeypatch)
    r.view()
    r.fx.inject("take_profit", "reject")
    def local_ban(submit, sym, side, qty, cid, reduce_only):
        assert reduce_only
        def blocked(*args):
            raise RateLimited("local 418 (not sent)")
        r.fx.inject("get_order", blocked, times=20, match=lambda s, c: c == cid)
        raise RateLimited("local 418 (not sent)")
    r.fx.inject("market", local_ban)
    r.fill(".4")
    j = r.rt.trades[BTC]
    close, = [leg for leg in j["legs"] if leg["role"] == "close"]
    assert close["status"] == "SENDING" and r.ex.positions([BTC])[BTC]["amt"] == D(".4")
    r.boot(Policy())
    r.event()
    assert [a[3] for m, a in r.fx.calls if m == "market"] == [close["cid"]]
    r.fx.clear()
    r.fx.calls.clear()
    for _ in range(4):
        r.event()
    r.assert_clean()
    attempt, = [i for i, (m, a) in enumerate(r.fx.calls) if m == "market"]
    assert ("get_order", (BTC, close["cid"])) in r.fx.calls[:attempt]
    assert r.fx.calls[attempt][1][2:] == (D(".4"), close["cid"], True)


@pytest.mark.parametrize("quotes, mode", [([101, 103], "market"), ([101, 101, 103], "postonly_timeout"),
                                         ([101, 101, 101, 103], "postonly_timeout")])
def test_final_bundle_price_respects_reserved_line_risk(monkeypatch, quotes, mode):
    r = Rig(monkeypatch)
    r.view()
    sym = "ETHUSDT"
    r.eng.cfg.entry_mode = mode
    r.ex.gtx_reject = int(len(quotes) == 4)
    prices = iter(quotes)
    def quote(read, symbol):
        r.ex.price[symbol] = D(next(prices))
        return read(symbol)
    r.fx.inject("book", quote, len(quotes), match=lambda s: s == sym)
    assert not r.eng.enter(sym, D(5), r.eng.now_ms(), fixed={"qty": 10, "lev": 5, "stop_px": 96},
                           bundle_cid=f"H-{sym}-123")
    assert r.eng.meta["skip_log"][-1][2] == "line_reserved"
    assert not r.ex.open_orders(sym) and r.ex.positions([sym])[sym]["amt"] == 0
    assert D(r.rt.trades[BTC]["risk"]) == 10


def test_last_line_trade_finishes_during_halt_then_zero_restart(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.ex.wallet = D(900)
    r.rt.refresh_account()
    assert r.rt.state["day"]["halted"] and not r.rt.trades and r.eng.entries_allowed()
    r.ex.wallet = D(1000)  # the LINE latch survives recovery in equity, independent of the engine's guard
    # Real configure() with zero risk and only a saved day record returns to the base engine.
    e = V6Engine(r.fx, live_settings("bundle_v5"), r.store, NullNotifier(),
                 strategy=OfflineBundle(), clock=r.clock, sleep=lambda _: None)
    e.startup()
    assert e.line is None and e.entries_allowed()
    r.boot()
    r.rt.refresh_account()
    assert r.rt.state["day"]["halted"] and not r.rt.available() and r.eng.entries_allowed()
    r.clock.t += 86400
    r.rt.refresh_account()
    assert r.rt.available() and D(r.rt.state["day"]["base"]) == 1000


def test_zero_recovery_returns_to_base_as_soon_as_last_trade_finishes(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    r.boot(Policy())
    r.ex.set_price(BTC, D(94))
    r.event()
    assert r.eng.line is None and not r.store.data["line_v1"]["trades"]
    r.ex.open_position_raw("ETHUSDT", D(1))
    r.eng.reconcile()
    assert "ETHUSDT" in r.eng.st["unknown"] and r.ex.open_orders("ETHUSDT")


def test_incomplete_journal_cancels_entry_and_keeps_other_symbols_managed(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.view("ETHUSDT")
    r.fill("2", "ETHUSDT")
    del r.store.data["line_v1"]["trades"][BTC]["valid_until"]
    r.boot(Policy())
    r.eng.tick()
    r.assert_clean(BTC)
    assert r.by_role("sl", "ETHUSDT") and r.by_role("tp", "ETHUSDT")
    assert any("진입 유효시각 누락" in msg for msg in r.eng.tg.sent)


def test_unreadable_trade_leaves_protection_in_place_and_other_trades_reconcile(monkeypatch):
    r = Rig(monkeypatch)
    for sym in (BTC, "ETHUSDT"):
        r.view(sym)
        r.fill("2", sym)
    before = r.ex.open_orders(BTC)
    del r.store.data["line_v1"]["trades"][BTC]["entry"]["qty"]
    r.ex.cancel("ETHUSDT", r.by_role("sl", "ETHUSDT")[0])
    r.boot(Policy())
    r.eng.tick()
    r.event(BTC)
    assert BTC in r.rt.invalid and r.ex.open_orders(BTC) == before
    assert r.by_role("sl", "ETHUSDT")[0]["qty"] == 2 and r.by_role("tp", "ETHUSDT")
    assert any("복구 저널 불완전" in msg for msg in r.eng.tg.sent)


def test_valid_unsent_entry_rechecked_with_same_cid_after_crash(monkeypatch):
    r = Rig(monkeypatch)
    r.fx.inject("limit_gtc", "kill_before")
    with pytest.raises(ProcessKilled):
        r.view()
    cid = r.store.data["line_v1"]["trades"][BTC]["entry"]["cid"]
    assert not r.ex.get_order(BTC, cid)
    r.boot()
    r.event()
    assert r.rt.trades[BTC]["entry"]["status"] == "NEW"
    assert [a[-1] for m, a in r.fx.calls if m == "limit_gtc"] == [cid, cid]
    assert r.ex.accepted[cid] == 1


def test_unsent_tp_replacement_reuses_cid_without_losing_old_protection(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    sl, = r.by_role("sl")
    old, = r.by_role("tp")
    r.clock.t += 4*3600
    r.fx.inject("take_profit", "unavailable")
    r.view(target=117)
    pending = r.rt.trades[BTC]["replacement"]["cid"]
    assert r.by_role("tp") == [old] and r.by_role("sl") == [sl]
    for _ in range(4):
        r.event()
    assert [o["client_id"] for o in r.by_role("tp")] == [pending]
    assert r.ex.accepted[pending] == 1 and r.by_role("sl") == [sl]


def test_saved_midnight_snapshot_and_first_account_after_midnight():
    from live_v6.line_v1.risk import DAY_MS, day_check
    start = MIDNIGHT * 1000
    state = {"start": start, "base": "1000", "transfers": "0", "halted": False}
    assert not day_check(state, start+40_000, D(1050), D(150))
    assert state["base"] == "1000" and state["halted"]
    tomorrow = start + DAY_MS
    assert not day_check(state, tomorrow+70_000, D(1200), D(200))
    assert "base" not in state
    assert day_check(state, tomorrow+70_000, D(1200), D(200), midnight=(D(1000), D(0), "income"))
    assert (state["base"], state["transfers"], state["observed_ms"]) == ("1000", "0", tomorrow)
    assert day_check(state, tomorrow+80_000, D(1100), D(100))  # withdrawal after the snapshot
    assert not day_check(state, tomorrow+90_000, D(980), D(100))


def test_line_daily_halt_allows_a_bundle_order_within_shared_limit(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    assert not r.rt.account_check(D(900), D(0))
    sym = "ETHUSDT"
    assert r.eng.enter(sym, D(5), r.eng.now_ms(), fixed=dict(qty=1, lev=5, stop_px=96), bundle_cid=f"H-{sym}-12")
    assert r.ex.positions([sym])[sym]["amt"] == 1 and r.by_role("sl")[0]["qty"] == 2
