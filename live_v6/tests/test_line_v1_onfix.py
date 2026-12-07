"""Pre-activation regressions on the exchange, journal and production engine entry points."""
import queue
import threading
import time

import pytest

from live_v6.exchange import BinanceREST, ExchangeError
from live_v6.line_v1.config import Policy
from live_v6.line_v1.dispatch import Dispatch, EventQueue
from .fakes import ProcessKilled
from .test_line_v1_off import DOGE, enter_h
from .test_line_v1_orders import BTC, D, Rig


def held_line_and_h(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    r.ex.price[DOGE] = D(".15")
    assert enter_h(r.eng)
    return r


@pytest.mark.parametrize("recover", [False, True], ids=["enabled", "zero-recovery"])
def test_bundle_with_manual_limit_restores_trails_flattens_and_books(monkeypatch, recover):
    r = held_line_and_h(monkeypatch)
    stop, = [o for o in r.ex.open_orders(DOGE) if o["type"] == "STOP_MARKET"]
    r.ex.cancel(DOGE, stop)
    r.ex.limit_postonly(DOGE, "BUY", D(20), D(".10"), "manual-limit")
    r.boot(Policy() if recover else r.p)
    stop, = [o for o in r.ex.open_orders(DOGE) if o["type"] == "STOP_MARKET"]
    assert stop["stop_price"] == D(".13")
    assert r.eng.move_stop(DOGE, D(".14")) == "ok"
    assert any("예상 밖 주문 LIMIT manual-limit" in msg for msg in r.eng.tg.sent)
    r.eng.emergency_flatten_all("owner test")
    assert r.ex.positions([DOGE])[DOGE]["amt"] == 0 and DOGE not in r.eng.st["pos"]
    assert [t["qty"] for t in r.eng.meta["trades"] if t["sym"] == DOGE] == ["100"]
    assert [o["client_id"] for o in r.ex.open_orders(DOGE)] == ["manual-limit"]


def test_unknown_still_receives_legacy_stop_during_line_recovery(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    sym = "XRPUSDT"
    r.ex.open_position_raw(sym, "100")
    r.boot(Policy())
    stop, = r.ex.open_orders(sym)
    assert r.eng.st["unknown"][sym]["stop_cid"] == stop["client_id"]
    assert stop["close_position"] and stop["side"] == "SELL"
    r.eng.emergency_flatten_all("owner test")
    assert r.ex.positions([sym])[sym]["amt"] == 100


def test_pending_line_preflight_does_not_own_a_new_external_position(monkeypatch):
    r = Rig(monkeypatch)
    r.rt.claims[BTC] = object()
    r.ex.open_position_raw(BTC, "1")
    r.eng.reconcile()
    stop, = r.ex.open_orders(BTC)
    assert stop["client_id"] == r.eng.st["unknown"][BTC]["stop_cid"]
    assert stop["close_position"] and not r.rt.trades


def test_restart_removes_only_the_unknown_positions_own_emergency_stop(monkeypatch):
    r = Rig(monkeypatch)
    r.ex.open_position_raw(BTC, "1")
    r.eng.reconcile()
    own = r.eng.st["unknown"][BTC]["stop_cid"]
    other = r.ex.stop(BTC, "SELL", D(80), "v6-other-stop", D(1))
    r.ex.pos.pop(BTC)  # the exchange still lists the conditional orders after the manual close
    r.boot()
    assert r.ex.open_orders(BTC) == [other]
    assert any(m == "cancel" and a[1]["client_id"] == own for m, a in r.fx.calls)


def test_manual_handoff_restarts_cleanup_and_booking_with_line(monkeypatch):
    r = held_line_and_h(monkeypatch)
    r.fx.inject("cancel", "kill_before")
    with pytest.raises(ProcessKilled):
        r.eng._manual_takeover(DOGE, "test")
    r.ex.limit_postonly(DOGE, "BUY", D(20), D(".10"), "manual-limit")
    r.boot(Policy())
    assert [o["client_id"] for o in r.ex.open_orders(DOGE)] == ["manual-limit"]
    r.ex.market(DOGE, "SELL", D(100), "manual-exit", True)
    r.clock.t += 60
    r.eng.tick()
    assert r.eng.meta["manual"][DOGE]["booked"]
    assert r.eng.meta["trades"][-1]["reason"] == "manual_close"


@pytest.mark.parametrize("trigger", ["restart", "model_exit"])
def test_same_price_same_qty_bundle_reopen_remains_manual(monkeypatch, trigger):
    r = held_line_and_h(monkeypatch)
    r.clock.t += 1
    r.ex.market(DOGE, "SELL", D(100), "manual-close", True)
    r.ex.market(DOGE, "BUY", D(100), "manual-reopen")
    if trigger == "restart":
        r.boot(Policy())
    r.eng.execute([{"type": "exit", "sym": DOGE, "reason": "bundle_time"}])
    assert r.ex.positions([DOGE])[DOGE]["amt"] == 100
    assert r.eng.in_manual(DOGE) and not r.ex.open_orders(DOGE)


def test_foreign_stop_with_bundle_prefix_survives_bundle_cleanup(monkeypatch):
    r = held_line_and_h(monkeypatch)
    other = r.ex.stop(DOGE, "SELL", D(".08"), "v6-other-bot-stop", D(100))
    assert r.eng.close(DOGE, "bundle_time")
    r.eng.reconcile()
    assert r.ex.open_orders(DOGE) == [other]
    assert not r.eng.meta["cleanup_due"].get(DOGE)


def test_bundle_close_keeps_all_tp_versions_identifiable_after_crash(monkeypatch):
    r = held_line_and_h(monkeypatch)
    j = r.eng.st["pos"][DOGE]
    j.setdefault("tp_revisions", {})["t1"] = {"rev": 1, "filled": "0"}
    old = next(o for o in r.ex.open_orders(DOGE) if o["client_id"] == j["cid"] + "t1")
    r.ex.take_profit(DOGE, "SELL", old["stop_price"], r.eng._tp_cid(j, "t1"), old["qty"])
    r.eng.save()
    r.fx.inject("open_orders", "kill_before", match=lambda s: s == DOGE and DOGE not in r.eng.st["pos"])
    with pytest.raises(ProcessKilled):
        r.eng.close(DOGE, "bundle_time")
    r.boot(Policy())
    assert not r.ex.open_orders(DOGE) and DOGE not in r.eng.meta["cleanup_due"]


def test_rejected_line_stop_with_external_order_flattens_only_own_qty(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    r.ex.limit_postonly(BTC, "BUY", D(1), D(90), "manual-limit")
    r.ex.cancel(BTC, r.by_role("sl")[0])
    r.fx.inject("stop", "reject")
    r.event()
    assert r.ex.positions([BTC])[BTC]["amt"] == 0
    assert BTC not in r.rt.trades and r.rt.state["last_closed"][BTC]["closing"] == "stop_rejected"
    assert [o["client_id"] for o in r.ex.open_orders(BTC)] == ["manual-limit"]


def test_same_client_id_with_different_venue_id_never_authorises_cancel(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    entry = r.rt.trades[BTC]["entry"]["cid"]
    manual = r.ex.limit_postonly(BTC, "BUY", D(1), D(90), "manual-limit")
    def wrong_client(read, sym):
        return [dict(o, client_id=entry) if o["id"] == manual["id"] else o for o in read(sym)]
    r.fx.inject("open_orders", wrong_client)
    r.event()
    assert r.ex.orders["manual-limit"]["status"] == "NEW"
    assert not [a for m, a in r.fx.calls if m == "cancel" and a[1]["id"] == manual["id"]]


def test_emergency_flatten_includes_held_and_pending_line(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.view("ETHUSDT")
    r.fill("2")
    r.ex.limit_postonly(BTC, "BUY", D(1), D(90), "manual-limit")
    r.eng.emergency_flatten_all("test L3")
    assert r.eng.meta["halted"]
    assert r.ex.positions([BTC])[BTC]["amt"] == 0
    assert [o["client_id"] for o in r.ex.open_orders(BTC)] == ["manual-limit"]
    r.assert_clean("ETHUSDT")
    assert not r.rt.trades


def test_all_line_emergency_closes_survive_a_crash_during_the_first_post(monkeypatch):
    r = Rig(monkeypatch)
    for sym in (BTC, "ETHUSDT"):
        r.view(sym)
        r.fill("2", sym)
    r.eng.halt("operator")
    r.fx.inject("market", "kill_before")
    with pytest.raises(ProcessKilled):
        r.eng.emergency_flatten_all("test L3")
    r.boot(Policy())
    for _ in range(4):
        r.event(BTC)
        r.event("ETHUSDT")
    r.assert_clean(BTC)
    r.assert_clean("ETHUSDT")


@pytest.mark.parametrize("visible_fill", [True, False], ids=["manual", "liquidated-before-fill-history"])
def test_external_flat_cleans_line_orders_and_reports_once_across_restart(monkeypatch, visible_fill):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    qty = D(2)
    r.ex.limit_postonly(BTC, "BUY", D(1), D(91), "manual-limit")
    if visible_fill:
        r.ex.market(BTC, "SELL", qty, "manual-exit", True)
    else:
        r.ex.pos.pop(BTC)
    r.boot(Policy())
    for _ in range(3):
        r.clock.t += 1
        r.event()
    assert [o["client_id"] for o in r.ex.open_orders(BTC)] == ["manual-limit"]
    closed = r.store.data["line_v1"]["last_closed"][BTC]
    assert closed["closing"] == "external_flat" and D(closed["external_close_qty"]) == qty
    assert not r.store.data["line_v1"]["trades"]
    assert sum("외부 청산" in msg for msg in r.eng.tg.sent) == 1
    assert not [a for m, a in r.fx.calls if m == "market"]


def test_external_flat_settles_an_unacknowledged_unsent_tp(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fx.inject("take_profit", "unavailable")
    r.fill("2")
    assert any(o["role"] == "tp" and o["status"] == "SENDING" for o in r.rt.trades[BTC]["legs"])
    r.ex.market(BTC, "SELL", D(2), "manual-flat", True)
    r.boot(Policy())
    for _ in range(5):
        r.event()
    r.assert_clean()
    assert r.rt.state["last_closed"][BTC]["closing"] == "external_flat"


def test_one_stale_flat_row_cannot_remove_protection(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    protected = r.ex.open_orders(BTC)
    def stale(read, symbols):
        rows = read(symbols)
        rows[BTC]["amt"] = D(0)
        return rows
    r.fx.inject("positions", stale)
    r.event()
    r.event()
    assert r.ex.open_orders(BTC) == protected and BTC in r.rt.trades


@pytest.mark.parametrize("reject_stop", [False, True], ids=["deadline", "stop-rejected"])
def test_stalled_algo_history_cannot_hold_first_fill_or_deadline(monkeypatch, reject_stop):
    r = Rig(monkeypatch)
    r.view()
    pre = r.by_role("pre")[0]
    r.ex.cancel(BTC, pre)
    r.rt.io = Dispatch()
    events = r.rt.io.queue = EventQueue()
    waiting, release = threading.Event(), threading.Event()

    def slow_history(read, *args):
        waiting.set()
        assert release.wait(5)
        return read(*args)

    def pump_until(done):
        end = time.monotonic() + 1.5
        while not done() and time.monotonic() < end:
            try:
                r.eng.on_event(events.get(timeout=.02))
            except queue.Empty:
                pass
        return done()

    r.fx.inject("algo_order", slow_history, match=lambda s, cid: cid == pre["client_id"])
    try:
        r.event()
        assert waiting.wait(1)
        if reject_stop:
            r.fx.inject("stop", "reject")
        r.fill(".4")
        if not reject_stop:
            assert pump_until(lambda: [o["qty"] for o in r.by_role("sl")] == [D(".4")])
            r.clock.t += .901
            r.rt.tick()
        assert pump_until(lambda: r.ex.positions([BTC])[BTC]["amt"] == 0)
        assert not release.is_set()
        assert [a[2] for m, a in r.fx.calls if m == "market" and a[-1] is True] == [D(".4")]
    finally:
        release.set()
        assert pump_until(lambda: not r.rt.io.tasks)
        r.rt.io.close()
    r.rt.io = Dispatch(immediate=True)
    r.event()
    r.assert_clean()


def test_missed_midnight_cannot_absorb_loss_or_reuse_old_midday_base(monkeypatch):
    r = Rig(monkeypatch)
    start = r.eng.now_ms()
    r.clock.t += 12 * 3600
    r.ex.wallet = D(880)
    for old in ({}, {"start": start, "base": "880", "transfers": "0", "observed_ms": r.eng.now_ms()}):
        r.rt.state["day"].clear()
        r.rt.state["day"].update(old)
        r.eng.save()
        r.boot()
        r.rt.refresh_account()
        assert "base" not in r.rt.state["day"]
        r.view()
        assert not r.rt.available() and not r.rt.trades and not r.ex.accepted


@pytest.mark.parametrize("opened_today", [True, False], ids=["flat-at-midnight", "overnight-position"])
def test_midnight_income_reconstruction_requires_provable_boundary_exposure(monkeypatch, opened_today):
    r = Rig(monkeypatch)
    start = r.eng.now_ms()
    r.clock.t += 12 * 3600
    r.rt.state["day"].clear()
    rows = [dict(symbol=s, positionAmt="0", openOrderInitialMargin="0", updateTime=0) for s in r.rt.symbols]
    rows[0]["updateTime"] = start + 2000
    account = dict(wallet=D(910), equity=D(910), available=D(910))
    BinanceREST._line_exposure(account, rows)
    monkeypatch.setattr(r.ex, "account", lambda: dict(account))
    r.ex.incomes.extend([dict(type="REALIZED_PNL", amount=D(-120), time=start+2000, tran_id="1", symbol=BTC),
                         dict(type="TRANSFER", amount=D(30), time=start+3000, tran_id="2", symbol="")])
    for number, side in enumerate(("BUY", "SELL") if opened_today else ("SELL",), start=1):
        r.ex.fills.append(dict(symbol=BTC, order_id=str(number), trade_id=str(number), time=start+number*1000,
                               side=side, qty=D(2), price=D(160 if side == "BUY" else 100),
                               realized_pnl=D(0 if side == "BUY" else -120)))
    def no_mark(sym, start):
        raise ExchangeError("midnight mark unavailable")
    monkeypatch.setattr(r.ex, "line_midnight_mark", no_mark, raising=False)
    r.rt.refresh_account()
    day = r.rt.state["day"]
    if opened_today:
        assert D(day["base"]) == 1000 and day["halted"]
    else:
        assert "base" not in day
    r.view()
    assert not r.rt.trades


def test_income_restores_overnight_equity_using_the_midnight_mark(monkeypatch):
    r = Rig(monkeypatch)
    start = r.eng.now_ms()
    r.clock.t += 12 * 3600
    r.rt.state["day"].clear()
    # At midnight, a short from 180 marked at 150 had 60 USDT unrealised.
    # At noon it still has the same cost and quantity, but its unrealised PnL is -60.
    rows = [dict(symbol=s, positionAmt="0", updateTime=0) for s in r.rt.symbols]
    rows[0].update(positionAmt="-2", entryPrice="180", unrealizedProfit="-60", updateTime=start-1000)
    account = dict(wallet=D(940), equity=D(880), available=D(800))
    BinanceREST._line_exposure(account, rows)
    monkeypatch.setattr(r.ex, "account", lambda: dict(account))
    ex = object.__new__(BinanceREST)
    def midnight_bar(method, path, params, **kwargs):
        assert path == "/fapi/v1/markPriceKlines" and params["symbol"] == BTC and params["startTime"] == start
        return [[start, "150", "151", "149", "151", "0", start+59_999]]
    ex._req = midnight_bar
    monkeypatch.setattr(r.ex, "line_midnight_mark", lambda sym, at: ex.line_midnight_mark(sym, at), raising=False)
    r.rt.refresh_account()
    assert D(r.rt.state["day"]["base"]) == 1000 and r.rt.state["day"]["halted"]


def test_line_halt_preserves_bundle_gtx_and_replaces_held_tp(monkeypatch):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    sym = "SOLUSDT"
    r.eng.cfg.entry_mode = "postonly_timeout"
    assert r.eng.enter(sym, D(5), r.eng.now_ms(), fixed=dict(qty=1, lev=5, stop_px=96), bundle_cid=f"H-{sym}-12")
    entry = next(iter(r.eng.st["intents"].values()))["pending"]["ocid"]
    old, = r.by_role("tp")
    sl, = r.by_role("sl")
    assert not r.rt.account_check(D(900), D(0))
    r.clock.t += 4 * 3600
    r.view(target=110)
    for _ in range(3):
        r.event()
    new, = r.by_role("tp")
    assert new["stop_price"] == D("109.6") and new["client_id"] != old["client_id"]
    assert r.by_role("sl") == [sl] and r.ex.orders[entry]["status"] == "NEW" and r.eng.entries_allowed()


@pytest.mark.parametrize("reason", ["foreign-limit", "both-daily-halts"])
def test_confirmed_held_line_can_amend_its_tp_with_entries_blocked(monkeypatch, reason):
    r = Rig(monkeypatch)
    r.view()
    r.fill("2")
    assert not r.rt.account_check(D(900), D(0))
    if reason == "foreign-limit":
        r.ex.limit_postonly(BTC, "BUY", D(1), D(91), "manual-limit")
        r.event()
    else:
        r.eng.meta.update(dl_base="1000")
        r.eng._daily_halt_trigger(r.eng.now_ms(), D(900), D(900))
    r.clock.t += 4 * 3600
    r.view(target=110)
    for _ in range(3):
        r.event()
    assert [o["stop_price"] for o in r.by_role("tp")] == [D("109.6")]
    assert [o["qty"] for o in r.by_role("sl")] == [D(2)]
    if reason == "foreign-limit":
        assert r.ex.orders["manual-limit"]["status"] == "NEW"


@pytest.mark.parametrize("missing", [None, ""])
def test_missing_external_position_amount_blocks_line_entry(monkeypatch, missing):
    r = Rig(monkeypatch)
    ex = object.__new__(BinanceREST)
    ex.line = r.rt
    row = dict(symbol="ETCUSDT", entryPrice="100", unrealizedProfit="-95", openOrderInitialMargin="0")
    if missing is not None:
        row["positionAmt"] = missing
    ex._req = lambda *args: dict(assets=[dict(asset="USDT", walletBalance="1000", marginBalance="905",
                                              availableBalance="800")], positions=[row])
    monkeypatch.setattr(r.ex, "account", ex.account)
    r.view()
    assert not r.rt.trades and not r.ex.accepted
    assert not ex.account()["exposure_confirmed"]
