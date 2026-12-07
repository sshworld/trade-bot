"""Compare production decisions under the same minute fill convention, plus independent quantity and cash checks."""
import json
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from live_v6.line_v1 import levels, signals
from live_v6.line_v1.config import SYMBOLS
from live_v6.line_v1.history import View
from live_v6.line_v1.selection import select
from live_v6.rules import floor_to
from . import fakes
from .test_line_v1_orders import Rig, policy
from .test_line_v1_parity import reference

# One observed 8h settlement per instrument from the registered train ledger. Move these rates together
# onto the synthetic tape so that the six positions settle on one account clock.
FUNDING = dict(BTCUSDT=.00002369, ETHUSDT=-.00000471, SOLUSDT=.0001, XRPUSDT=-.00001682, DOGEUSDT=.0001, ADAUSDT=.0001)


@pytest.mark.parametrize("mode", ["L","T"])
@pytest.mark.parametrize("exit_mode", ["E1","E2"])
def test_six_symbol_shared_minute_replay(mode, exit_mode):
    ref, rl, rs, data = (reference(s) for s in ("replay","levels","signals","data"))
    manifest = json.loads(Path(levels.__file__).with_name("source_manifest.json").read_bytes())
    t = data.minute("2024-01-02")
    n = 9
    instruments, local_snaps, states = {}, {}, {}
    p = policy(mode, exit_mode)

    for idx, sym in enumerate(SYMBOLS):
        # BTC gaps at activation, ETH opens exactly at the limit, others penetrate on the following minute.
        bars = np.tile([101.,102.,100.5,101.], (n+1,1))
        bars[1]=[99 if idx==0 else 100 if idx==1 else 101, 118, 99.5 if idx else 98,101]
        bars[2]=[101,102,99,101]
        bars[3]=[101,109,100,104]
        bars[4]=[104,116,101,112]
        bars[5]=[112,114,98,99]
        mark = bars.copy()
        if idx==2:
            mark[4]=[104,116,93,96]  # Mark alone goes through SL in a contract TP minute.
        fallback = np.zeros(n+1,bool)
        fallback[3] = True              # label the explicit contract substitute
        raw = data.Minutes(t-1,bars,mark,fallback)
        def snapshot(L,S):
            zones=(L.zone(96,100,[2],{2:4},t,"horizontal"), L.zone(114,116,[3],{3:4},t,"horizontal"))
            return L.Snapshot(t,S.Market(101,4.,4.,49,1,0),zones,(),zones)
        local_snaps[sym]=snapshot(levels,signals)
        instruments[sym]=ref.Instrument(raw,{}, {t:snapshot(rl,rs)},data.Filters(**manifest["symbols"][sym]["filters"]),
                                        {t+2-480:FUNDING[sym],t+2:FUNDING[sym]})
        states[sym]={}

    class ProductionDecisions(ref.Replay):
        def prepare(self, minute, resume=False):
            for sym,d in self.data.items():
                book=self.orders[sym]
                prev=tuple(d.raw.contract[minute-d.raw.start-1])
                v=View(sym,minute,local_snaps[sym],prev,tuple(d.raw.contract[0]),prev[1],prev[2])
                chosen=select(states[sym],v,p,d.filters.tick,book.used,sym in self.positions)
                if self.account.halted or not ref.can_enter(minute,self.end):
                    chosen=None
                size = (lambda plan: self.limit_size(minute, plan, d.filters)) if mode == "L" else None
                book.select(chosen, minute, size)

    cfg=rs.Settings(fill=mode,exit=exit_mode)
    expected=ref.Replay(instruments,cfg,t,t+10089,diagnostics=False)
    actual=ProductionDecisions(instruments,cfg,t,t+10089,diagnostics=False)
    for minute in range(t,t+n):
        expected.step(minute)
        actual.step(minute)
        assert expected.account.wallet==actual.account.wallet
        assert expected.account.halted==actual.account.halted
        for sym in SYMBOLS:
            assert expected.orders[sym].current==actual.orders[sym].current
            assert expected.orders[sym].used==actual.orders[sym].used
    assert actual.rows==expected.rows and len(actual.rows)==6
    assert actual.account.audit(actual.rows)==pytest.approx(0,abs=1e-7)
    for row in actual.rows:
        f,*exits=row["fills"]
        assert row["mark_fallbacks"]==1 and all(x["time"]>f["time"] for x in exits)
        assert row["reason"] in (("stop",) if row["sym"] == "SOLUSDT" else ("stop", "tp"))
        assert bool(f["maker"]) == (mode=="L" and row["sym"]!="BTCUSDT")
        fills=[f,*exits]
        gross=sum(x["qty"]*(x["raw"]-f["raw"]) for x in exits)
        fees=sum(x["qty"]*x["price"]*(.0002 if x["maker"] else .0005) for x in fills)
        slip=sum(x["qty"]*abs(x["raw"]-x["price"]) for x in fills)
        fund=sum(-x[1]*x[2]*x[3] for x in row["funding"])
        stress_fund=sum(-x[1]*x[2]*max(.0001,x[3]) for x in row["funding"])
        assert row["normal"]==pytest.approx(gross-fees-slip+fund)
        assert row["stress"]==pytest.approx(gross-sum(.0015*x["qty"]*x["raw"] for x in fills)+stress_fund)
        step=Decimal(str(instruments[row["sym"]].filters.step))
        price=Decimal(str(row["entry"] if mode=="T" else row["entry_level"]))
        equity = Decimal(str(row["equity_at_entry"])) if mode=="T" else Decimal(100000)
        qty=floor_to(equity*Decimal(".01")/abs(price-Decimal(str(row["initial_stop"]))),step)
        assert float(qty)==pytest.approx(row["qty"])
    assert ref.can_enter(t,t+10081) and not ref.can_enter(t,t+10080)


@pytest.mark.parametrize("mode", ["L", "T"])
@pytest.mark.parametrize("exit_mode", ["E1", "E2"])
def test_production_order_ledger_against_six_symbol_reference(monkeypatch, mode, exit_mode):
    ref, rl, rs, data = (reference(name) for name in ("replay", "levels", "signals", "data"))
    r = Rig(monkeypatch, mode, exit_mode)
    for filters in (fakes.FILTERS, fakes.EXTRA, fakes.BRACKETS):
        monkeypatch.setitem(filters, "ADAUSDT", filters["DOGEUSDT"])
    r.ex.wallet = Decimal(5000)
    r.clock.t = (r.clock.t // 14400 + 1) * 14400
    r.rt.refresh_account()
    start = int(r.clock.t // 60)
    n = 4 * len(SYMBOLS) + 1
    instruments, bars, touches = {}, {}, {}
    for i, sym in enumerate(SYMBOLS):
        touch = touches[sym] = start + 1 + 4*i
        tape = np.tile([101., 101., 101., 101.], (n + 1, 1))
        offset = touch - start + 1  # tape[0] is the previous closed minute
        tape[offset] = [101, 101, 99, 100]
        tape[offset + 1] = [101, 102, 94, 96] if i % 2 else [105, 115, 104, 112]
        tape[offset + 2] = [105, 108, 100, 101]
        bars[sym] = tape
        zones = (rl.zone(96, 100, [2], {2: 4}, start, "horizontal"),
                 rl.zone(114, 115, [3], {3: 4}, start, "horizontal"))
        snap = rl.Snapshot(start, rs.Market(101, 4., 4., 49, 1, 0), zones, (), zones)
        raw = data.Minutes(start-1, tape, tape.copy(), np.zeros(n+1, bool))
        instruments[sym] = ref.Instrument(raw, {}, {start: snap}, data.Filters(*map(float, fakes.FILTERS[sym])),
                                          {touch+1: FUNDING[sym]})
        r.view(sym)
    expected = ref.Replay(instruments, rs.Settings(fill=mode, exit=exit_mode), start, start+10081+n,
                          initial=5000, diagnostics=False)

    # The venue reports actual maker/taker fees and 2 bp taker slippage. Only the
    # venue matches resting orders. Production chooses the CIDs, prices and quantities.
    fill = r.ex._fill
    def venue_fill(sym, signed, raw, oid):
        maker = mode == "L" and signed > 0
        price = raw if maker else raw * (1 + (1 if signed > 0 else -1) * Decimal(".0002"))
        fill(sym, signed, price, oid)
        execution = r.ex.fills[-1]
        fee = abs(signed) * price * Decimal(".0002" if maker else ".0005")
        r.ex.wallet += execution["commission"] - fee
        execution.update(commission=fee, maker=maker)
        next(row for row in reversed(r.ex.incomes) if row["type"] == "COMMISSION")["amount"] = -fee
    monkeypatch.setattr(r.ex, "_fill", venue_fill)

    def move(sym, px):
        for order in r.ex.open_orders(sym):
            if order["kind"] != "algo" or not r.ex.positions([sym])[sym]["amt"]:
                continue
            trigger = order["stop_price"]
            hit = px >= trigger if order["type"] == "TAKE_PROFIT_MARKET" else px <= trigger
            if hit:
                r.ex.set_price(sym, trigger)
                r.event(sym)
                break
        r.ex.price[sym] = px

    for minute in range(start, start+n):
        r.clock.t = minute * 60
        expected.step(minute)
        for sym in SYMBOLS:
            o, h, low, c = map(lambda v: Decimal(str(v)), bars[sym][minute-start+1])
            if minute == touches[sym]:
                r.ex.price[sym] = Decimal(100)
                if mode == "T":
                    r.trade(101, 11, sym=sym)
                    r.trade(100, 12, sym=sym)
                else:
                    r.fill(r.rt.trades[sym]["qty"], sym)
                assert r.by_role("sl", sym) and r.by_role("tp", sym)
            if minute == touches[sym]+1:
                amount = -r.ex.positions([sym])[sym]["amt"] * o * Decimal(str(FUNDING[sym]))
                r.ex.wallet += amount
                r.ex.incomes.append(dict(type="FUNDING_FEE", symbol=sym, amount=amount,
                                         time=r.eng.now_ms(), tran_id=f"fund-{sym}"))
            for px in (o, low, h, c):
                move(sym, px)
    assert len(expected.rows) == len(SYMBOLS) and not r.rt.trades
    assert float(r.ex.wallet) == pytest.approx(expected.account.wallet, abs=1e-8)
    for row in expected.rows:
        sym = row["sym"]
        j = r.store.load()["line_v1"]["last_closed"][sym]
        roles = {leg["cid"]: leg["role"] for leg in [j["entry"], *j["legs"]]}
        actual = sorted(j["fills"].values(), key=lambda f: (int(f["time"]), int(f["trade_id"])))
        assert [roles[f["cid"]] for f in actual] == [
            "sl" if f["reason"] == "stop" else f["reason"] for f in row["fills"]]
        for f, oracle in zip(actual, row["fills"], strict=True):
            assert (int(f["time"]) // 60_000, f["maker"]) == (oracle["time"], oracle["maker"])
            assert [float(f[k]) for k in ("qty", "price", "commission")] == pytest.approx(
                [oracle["qty"], oracle["price"], oracle["fee"]])
        fees = sum(Decimal(f["commission"]) for f in actual)
        pnl = sum(Decimal(f["realized_pnl"]) for f in actual) - fees + Decimal(j["funding"])
        assert float(pnl) == pytest.approx(row["normal"])
        assert float(j["actual_risk"]) == pytest.approx(row["risk"])
        assert not r.ex.open_orders(sym) and r.ex.positions([sym])[sym]["amt"] == 0
