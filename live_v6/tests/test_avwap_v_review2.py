"""Second review. The exchange clock and matching engine run independently of the bot."""
from decimal import Decimal as D

import pytest

from live_v6.engine import UNKNOWN_ORDER
from live_v6.events import AccountUpdate, Kline
from live_v6.exchange import ExchangeUnavailable
from live_v6.strategies.bundle_v5_avwap import HOLD
from . import fakes
from .test_avwap_v import BASE
from .test_avwap_v_orders import DOGE, desk, pending, quote
from .test_avwap_v_review import own_exits, start_quote, trade


def amount(desk):
    return desk.ex.positions((DOGE,))[DOGE]["amt"]


def stops(desk):
    return [o for o in own_exits(desk) if o["type"] == "STOP_MARKET"]


def stop_event(eng, stop, status):
    eng.on_event(AccountUpdate({"e": "ALGO_UPDATE", "o": {
        "s": DOGE, "caid": stop["client_id"], "X": status, "ai": stop["id"]}}, eng.now_ms()))


def manual_add(desk):
    desk.ex.limit_postonly(DOGE, "BUY", D(40), D(".149"), "human-add")
    desk.ex.fill_limit("human-add", 40)


def test_prearm_trigger_before_any_user_event(desk):
    desk.ex.wallet = D(90)
    eng = desk.start(dedicated=False)
    eng.execute([quote(eng)])
    desk.ex.market(DOGE, "BUY", 40, "human")
    for order in desk.ex.open_orders(DOGE):
        if not order["reduce_only"]:
            desk.ex.fill_limit(order["client_id"], 7)
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 40
    assert not any(n in ("stop", "limit_postonly") for n, _ in desk.fx.calls)


def test_one_way_venue_cannot_attribute_an_already_working_prearm(desk):
    # Reproduce a broken isolation assumption on the exchange itself, before any handler can run.
    desk.ex.limit_postonly(DOGE, "BUY", 112, D(".149"), "entry")
    desk.ex.stop(DOGE, "SELL", D(".145"), "prearm", qty=112)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit("entry", 7)
    desk.ex.set_price(DOGE, ".140")
    assert desk.ex.algo_hist["prearm"]["executed_qty"] == 47 and amount(desk) == 0


def test_one_way_reduce_only_stop_and_market_can_both_sell_manual_units(desk):
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.limit_postonly(DOGE, "BUY", 112, D(".149"), "v-entry")
    desk.ex.fill_limit("v-entry", 7)
    desk.ex.cancel(DOGE, desk.ex.get_order(DOGE, "v-entry"))
    desk.ex.stop(DOGE, "SELL", D(".145"), "v-stop", qty=7)
    desk.ex.set_price(DOGE, ".140")
    desk.ex.market(DOGE, "SELL", 7, "v-time-exit", reduce_only=True)
    assert desk.ex.algo_hist["v-stop"]["executed_qty"] == 7 and amount(desk) == 33


def test_mixed_rejected_tp_cancel_reserves_its_remaining_quantity(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    tp, = [o for o in own_exits(desk) if o["type"] == "LIMIT"]
    manual_add(desk)
    desk.fx.inject("cancel", "unavailable", times=10, match=lambda s, o: o["client_id"] == tp["client_id"])
    trade(eng, "human-add")
    assert not any(o["close_position"] for o in own_exits(desk))
    assert sum(o["qty"] - (o.get("executed_qty") or 0) for o in own_exits(desk)) <= 7
    desk.ex.fill_limit(tp["client_id"], 7)
    desk.ex.set_price(DOGE, ".140")  # both prices before another bot invocation
    assert amount(desk) == 40


def test_mixed_cleanup_retries_and_alerts_each_tick_during_429(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    tp, = [o for o in own_exits(desk) if o["type"] == "LIMIT"]
    manual_add(desk)
    desk.fx.inject("cancel", "unavailable", times=12, match=lambda s, o: o["client_id"] == tp["client_id"])
    desk.ex.clock, desk.ex.backoff_until = eng.clock, eng.clock() + 70
    trade(eng, "human-add")
    for _ in range(2):
        count = len(eng.tg.sent)
        desk.fx.calls.clear()
        desk.now[0] += 1
        eng.tick(force_reconcile=False)
        assert any(n == "cancel" and args[1]["client_id"] == tp["client_id"] for n, args in desk.fx.calls)
        assert any("🚨" in msg for msg in eng.tg.sent[count:])
    desk.fx.clear()
    eng.tick(force_reconcile=False)
    stop, = own_exits(desk)
    assert stop["type"] == "STOP_MARKET" and stop["qty"] == 7 and not stop["close_position"]


@pytest.mark.parametrize("status", ["CANCELED", "FINISHED"])
def test_lost_stop_event_cancels_entry_before_another_reconcile(desk, status):
    eng, cid = start_quote(desk)
    if status == "FINISHED":
        desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
        desk.ex.fill_limit(cid, 7)
        trade(eng, cid)
    stop, = stops(desk)
    if status == "CANCELED":
        desk.ex.cancel(DOGE, stop)
    else:
        desk.ex.set_price(DOGE, ".144")
    stop_event(eng, stop, status)
    assert desk.ex.orders[cid]["status"] == "CANCELED"


def test_sl_fired_with_failed_cancel_covers_refill_before_next_poll(desk):
    eng, cid = start_quote(desk)
    desk.fx.inject("cancel", "unavailable", times=20, match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    stop, = stops(desk)
    desk.ex.set_price(DOGE, ".144")
    stop_event(eng, stop, "FINISHED")
    desk.ex.set_price(DOGE, ".149")
    desk.ex.fill_limit(cid, 3)
    desk.ex.set_price(DOGE, ".140")  # no refill event or reconcile in between
    assert amount(desk) == 0


@pytest.mark.parametrize("restart", [False, True])
def test_lost_close_before_send_keeps_stop_and_retries_same_id(desk, restart):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    calls = []
    def lost(send, sym, side, qty, client, **kw):
        calls.append((client, [o["qty"] for o in stops(desk)]))
        if len(calls) == 1:
            raise ExchangeUnavailable("market request never arrived")
        return send(sym, side, qty, client, **kw)
    desk.fx.inject("market", lost, times=10)
    desk.now[0] += HOLD * 60
    eng.reconcile()
    assert amount(desk) == 7 and [o["qty"] for o in stops(desk)] == [7]
    if restart:
        eng = desk.start(0)
    for _ in range(4):
        desk.now[0] += 1
        eng.reconcile()
    assert len(calls) == 2 and calls[0] == calls[1] and calls[1][1] == [7]
    assert amount(desk) == 0 and not own_exits(desk)


def test_shared_stop_can_match_before_market_reaches_exchange(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    attempts = []
    def stop_then_market(send, sym, *args, **kw):
        attempts.append(sym)
        desk.ex.set_price(sym, ".140")
        return send(sym, *args, **kw)
    desk.fx.inject("market", stop_then_market)
    desk.now[0] += HOLD * 60
    eng.reconcile()
    assert not attempts and [o["qty"] for o in stops(desk)] == [7]
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 40


def test_stale_zero_and_failed_history_keep_stop_until_fill_is_visible(desk):
    eng, cid = start_quote(desk)
    stale = desk.ex.get_order(DOGE, cid)
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("get_order", lambda fn, *a: stale, match=lambda s, c: c == cid)
    desk.fx.inject("user_trades", "unavailable", times=8)
    eng.poll_postonly()
    assert eng.st["intents"] and stops(desk)
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_flat_snapshot_does_not_assign_previous_manual_sale_to_v(desk, legacy):
    eng = desk.start()
    desk.now[0] -= 1
    desk.ex.market(DOGE, "BUY", 40, "human-buy")
    desk.now[0] += 1
    desk.ex.market(DOGE, "SELL", 40, "human-sell", reduce_only=True)
    eng.execute([quote(eng)])
    journal, cid = pending(eng)
    if legacy:
        eng.st["intents"][journal].pop("v_flat_trade_id", None)
    desk.ex.fill_limit(cid, 7)
    eng.poll_postonly()
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 0


@pytest.mark.parametrize("already_stopped", [False, True])
def test_terminal_without_quantity_and_delayed_evidence_blocks_anchor(desk, already_stopped):
    eng, cid = start_quote(desk)
    flat = desk.ex.positions((DOGE,))[DOGE]
    def cancel(fn, s, order):
        desk.ex.fill_limit(cid, 7)
        if already_stopped:
            desk.ex.set_price(DOGE, ".140")
        return fn(s, order)
    desk.fx.inject("cancel", cancel, match=lambda s, o: o["client_id"] == cid)
    def sparse(fn, s, c):
        o = fn(s, c)
        return dict(o, executed_qty=None) if o["status"] == "CANCELED" else o
    desk.fx.inject("get_order", sparse, times=20, match=lambda s, c: c == cid)
    desk.fx.inject("user_trades", lambda fn, *args, **kw: [], times=25)
    desk.fx.inject("positions", lambda fn, syms: dict(fn(syms), **{DOGE: flat}), times=25)
    eng.withdraw_v_orders("quote_changed")
    assert eng.st["intents"] and UNKNOWN_ORDER in eng.blocks
    if not already_stopped:
        assert stops(desk)
    desk.now[0] += 60
    eng = desk.start()
    eng.execute([quote(eng)])
    assert sum(n == "limit_postonly" for n, _ in desk.fx.calls) == 1
    desk.fx.clear()
    eng.poll_postonly()
    eng.reconcile()
    assert eng.meta["v_filled"][DOGE] == BASE-2
    if not already_stopped:
        desk.ex.set_price(DOGE, ".140")
        assert amount(desk) == 0


@pytest.mark.parametrize("reads_before_loss", [0, 1])
def test_sizing_balance_is_checked_before_gtx(desk, reads_before_loss):
    desk.ex.wallet = D(90)
    eng = desk.start(daily_loss_halt=.1, daily_halt_flatten=False, daily_halt_s=0)
    if reads_before_loss:
        desk.fx.inject("account", lambda fn: fn())
    desk.fx.inject("account", lambda fn: dict(fn(), equity=D(81), wallet=D(81)), times=4)
    eng.execute([quote(eng)])
    assert eng.meta.get("daily_halt") and not desk.ex.open_orders(DOGE)


def test_429_account_event_trips_halt_before_fill(desk):
    desk.ex.wallet = D(90)
    eng, cid = start_quote(desk, daily_loss_halt=.1, daily_halt_flatten=False)
    desk.ex.clock, desk.ex.backoff_until = eng.clock, eng.clock() + 70
    desk.now[0] += 5
    eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "a": {"m": "ORDER",
        "B": [{"a": "USDT", "wb": "81", "cw": "81", "bc": "0"}], "P": []}}, eng.now_ms()))
    assert eng.meta.get("daily_halt") and desk.ex.orders[cid]["status"] == "CANCELED"


@pytest.mark.parametrize("legacy_journal", [False, True])
def test_delayed_pre_midnight_withdrawal_not_adjusted_again(desk, legacy_journal):
    desk.ex.wallet = D(90)
    eng = desk.start(daily_loss_halt=.1, daily_halt_flatten=False, daily_day_offset_s=9*3600)
    midnight = eng._day_start_ms(eng.now_ms()) + 86_400_000
    desk.now[0] = midnight/1000 + 1
    desk.ex.wallet = D(80)
    eng.reconcile()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    if legacy_journal:
        eng.meta.pop("dl_base_ms")
        eng.save()
    desk.ex.incomes.append(dict(type="TRANSFER", amount=D(-10), time=midnight-1000, tran_id="withdraw", symbol=""))
    desk.ex.wallet = D(72)
    eng.reconcile()
    assert D(eng.meta["dl_base"]) == 80 and eng.meta.get("daily_halt")
    assert desk.ex.orders[cid]["status"] == "CANCELED"


def test_unsent_gtx_is_retired_after_identified_manual_round_trip(desk):
    eng = desk.start()
    desk.fx.inject("limit_postonly", "kill_before")
    with pytest.raises(fakes.ProcessKilled):
        eng.execute([quote(eng)])
    desk.ex.market(DOGE, "BUY", 40, "human-buy")
    desk.ex.market(DOGE, "SELL", 40, "human-sell", reduce_only=True)
    eng = desk.start(0)
    for delay in (90, 90, 3*86400):
        desk.now[0] += delay
        eng.poll_postonly()
    assert not eng.st["intents"] and UNKNOWN_ORDER not in eng.blocks and not own_exits(desk)


def test_shutdown_sends_acknowledged_cancel_even_when_status_read_fails(desk):
    eng, cid = start_quote(desk)
    desk.fx.inject("get_order", "unavailable", times=20, match=lambda s, c: c == cid)
    eng.shutdown_v_orders()
    assert desk.ex.orders[cid]["status"] == "CANCELED"
    assert eng.st["intents"] and stops(desk)  # cancel ACK alone cannot prove zero final fills


def test_v_on_leaves_unowned_manual_position_to_owner_after_five_minutes(desk):
    eng = desk.start()
    desk.ex.open_position_raw(DOGE, 40)
    desk.fx.inject("stop", "reject", times=20)
    eng.reconcile()
    desk.now[0] += 301
    eng.reconcile()
    assert amount(desk) == 40 and not own_exits(desk)
    assert not any(n in ("stop", "market") for n, _ in desk.fx.calls)


@pytest.mark.parametrize("side", [1, -1])
def test_active_touch_at_limit_exhausts_anchor_across_restart(desk, side):
    params = {} if side == 1 else dict(side=-1, entry=.151, sl=.155, tp=.143)
    eng = desk.start()
    eng.execute([quote(eng, **params)])
    _, cid = pending(eng)
    price = float(desk.ex.orders[cid]["price"])
    bar = dict(open_time=BASE*60_000, high=price if side < 0 else .153,
               low=price if side > 0 else .148, close=price)
    desk.now[0] += 60
    eng.on_event(Kline(DOGE, "1m", bar, True, eng.now_ms()))
    eng.execute([quote(eng, **params)])
    assert not eng.st["intents"] and desk.ex.orders[cid]["status"] == "CANCELED"
    eng = desk.start()
    desk.now[0] += 60
    eng.execute([quote(eng, **params)])
    assert not desk.ex.open_orders(DOGE) and not eng.st["pos"]


def test_rest_candle_recovers_touch_after_unfilled_gtx_withdrawal_and_restart(desk):
    from .test_avwap_v_orders import DogeTape
    tape = DogeTape(scale=.0015)
    eng = desk.start(market=tape)
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    tape.bars[BASE].update(l=.149, h=.16)
    eng.shutdown_v_orders()
    assert desk.ex.orders[cid]["status"] == "CANCELED"
    desk.now[0] += 60
    eng = desk.start(market=tape)
    eng.on_bar_close()
    assert eng.meta.get("v_filled", {}).get(DOGE) == BASE-2
    eng.execute([quote(eng)])
    assert not eng.st["intents"]


def test_429_partial_position_updates_preserve_unchanged_symbol_pnl(desk):
    desk.ex.wallet = D(90)
    eng, cid = start_quote(desk, daily_loss_halt=.1, daily_halt_flatten=False)
    eng._check_v_account(dict(wallet=D(90), equity=D(87), position_upnl={"SOLUSDT": D(3), "ETHUSDT": D(-6)}))
    desk.ex.clock, desk.ex.backoff_until = eng.clock, eng.clock() + 70
    desk.now[0] += 1
    def event(up, ms):
        eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "T": ms, "a": {"m": "ORDER", "B": [],
            "P": [{"s": "SOLUSDT", "ps": "BOTH", "up": str(up)}]}}, ms))
    event(2, eng.now_ms())
    event(2, eng.now_ms())
    event(20, eng.now_ms()-1)
    assert D(eng.meta["equity"]) == 86 and not eng.meta.get("daily_halt")
    event(-3, eng.now_ms()+1)
    assert eng.meta.get("daily_halt") and desk.ex.orders[cid]["status"] == "CANCELED"


def test_stop_event_with_unreadable_gtx_status_uses_live_order_before_refill(desk):
    eng, cid = start_quote(desk)
    desk.fx.inject("cancel", "unavailable", times=20, match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    stop, = stops(desk)
    desk.ex.set_price(DOGE, ".144")
    desk.fx.inject("get_order", "unavailable", times=20, match=lambda s, c: c == cid)
    stop_event(eng, stop, "FINISHED")
    desk.ex.set_price(DOGE, ".149")
    desk.ex.fill_limit(cid, 3)
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 0


def test_account_position_update_retires_mixed_exits_during_429(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    manual_add(desk)
    desk.ex.clock, desk.ex.backoff_until = eng.clock, eng.clock() + 70
    row = desk.ex.pos[DOGE]
    eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "a": {"m": "ORDER", "P": [
        {"s": DOGE, "pa": str(row["amt"]), "ep": str(row["entry"]), "ps": "BOTH", "up": "0"}]}}, eng.now_ms()))
    assert [o["qty"] for o in own_exits(desk)] == [7] and stops(desk)


@pytest.mark.parametrize("target_state", ["canceled", "filled", "unreadable"])
def test_account_reports_mixed_before_rest_position_updates_with_live_gtx(desk, target_state):
    eng, cid = start_quote(desk)
    desk.fx.inject("cancel", "unavailable", times=12, match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    stale = desk.ex.positions((DOGE,))
    manual_add(desk)
    tp, = [o for o in own_exits(desk) if o["type"] == "LIMIT"]
    if target_state == "filled":
        def fill_then_cancel(cancel, sym, order):
            desk.ex.fill_limit(tp["client_id"], 7)
            return cancel(sym, order)
        desk.fx.inject("cancel", fill_then_cancel, match=lambda s, o: o["client_id"] == tp["client_id"])
    elif target_state == "unreadable":
        desk.fx.inject("get_order", "unavailable", times=12, match=lambda s, c: c == tp["client_id"])
    desk.fx.inject("positions", lambda fn, *a: stale, times=12)
    row = desk.ex.pos[DOGE]
    eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "a": {"P": [
        {"s": DOGE, "pa": str(row["amt"]), "ep": str(row["entry"])}]}}, eng.now_ms()))
    if target_state == "canceled":
        assert [o["qty"] for o in own_exits(desk)] == [7] and stops(desk)
    else:
        assert not own_exits(desk)  # the TP has consumed or could have consumed every V unit
        desk.fx.clear()
        eng.tick(force_reconcile=True)
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 40


def test_confirmed_fill_caps_existing_stop_during_trade_history_outage(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("user_trades", "unavailable", times=12)
    trade(eng, cid)
    assert desk.ex.orders[cid]["status"] == "CANCELED"
    assert [o["qty"] for o in stops(desk)] == [7] and eng.st["intents"]
    desk.ex.set_price(DOGE, ".140")
    assert amount(desk) == 40


def test_ambiguous_close_lookup_error_resets_absence_count(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    desk.fx.inject("market", "unavailable")
    desk.now[0] += HOLD * 60
    eng.reconcile()
    client = eng.st["pos"][DOGE]["v_close_pending"]
    for _ in range(2):
        eng.reconcile()
    desk.fx.inject("get_order", "unavailable", match=lambda s, c: c == client)
    eng.reconcile()
    for _ in range(2):
        eng.reconcile()
        assert amount(desk) == 7 and [o["qty"] for o in stops(desk)] == [7]
    eng.reconcile()
    assert amount(desk) == 0 and desk.ex.accepted[client] == 1


def test_legacy_unsent_mixed_close_restores_one_stop_after_absence(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    j = eng.st["pos"][DOGE]
    desk.ex.cancel(DOGE, stops(desk)[0])
    j.update(exit_seq=1, v_close_pending=j["cid"]+"x0", closing=True, close_reason="bundle_time")
    eng.save()
    eng = desk.start(0)
    for _ in range(3):
        eng.reconcile()
    assert amount(desk) == 47 and [o["qty"] for o in own_exits(desk)] == [7]
    assert not any(n == "market" for n, _ in desk.fx.calls)
    desk.ex.set_price(DOGE, ".140")
    eng.reconcile()
    assert amount(desk) == 40 and not own_exits(desk)


@pytest.mark.parametrize("qty", [0, 7])
def test_shutdown_uses_authenticated_cancel_body_when_single_order_query_is_down(desk, qty):
    eng, cid = start_quote(desk)
    if qty:
        desk.ex.fill_limit(cid, qty)
    def reply(cancel, sym, order):
        cancel(sym, order)
        return desk.ex.get_order(sym, cid)
    desk.fx.inject("get_order", "unavailable", times=20, match=lambda s, c: c == cid)
    desk.fx.inject("cancel", reply, match=lambda s, o: o["client_id"] == cid)
    eng.shutdown_v_orders()
    assert not eng.st["intents"] and desk.ex.orders[cid]["status"] == "CANCELED"
    assert [o["qty"] for o in stops(desk)] == ([qty] if qty else [])


def test_429_midnight_waits_for_current_day_equity(desk):
    desk.ex.wallet = D(90)
    eng = desk.start(daily_loss_halt=.1, daily_halt_flatten=False, daily_day_offset_s=9*3600)
    midnight = eng._day_start_ms(eng.now_ms()) + 86_400_000
    desk.now[0] = midnight/1000-1
    desk.ex.clock, desk.ex.backoff_until = eng.clock, eng.clock()+70
    desk.ex.wallet = D(80)
    desk.ex.incomes.append(dict(type="TRANSFER", amount=D(-10), time=midnight-1000, tran_id="transfer", symbol=""))
    desk.now[0] += 2
    eng.tick(force_reconcile=False)
    eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "a": {"B": [{"a": "USDT", "wb": "80"}]}}, eng.now_ms()))
    assert D(eng.meta["dl_base"]) == 80 and not eng.meta.get("daily_halt")


def test_delayed_new_day_balance_uses_its_exchange_time_for_transfer_cutoff(desk):
    desk.ex.wallet = D(90)
    eng = desk.start(daily_loss_halt=.1, daily_halt_flatten=False, daily_day_offset_s=9*3600)
    midnight = eng._day_start_ms(eng.now_ms()) + 86_400_000
    desk.now[0] = midnight/1000 + 4
    for offset, wallet in ((1000, "90"), (3000, "80")):
        if offset == 3000:
            desk.ex.incomes.append(dict(type="TRANSFER", amount=D(-10), time=midnight+2000,
                                        tran_id="new-day-withdrawal", symbol=""))
        eng.on_event(AccountUpdate({"e": "ACCOUNT_UPDATE", "T": midnight + offset,
                                    "a": {"B": [{"a": "USDT", "wb": wallet}]}}, eng.now_ms()))
    assert D(eng.meta["dl_base"]) == 90 and not eng.meta.get("daily_halt")
    assert eng._daily_equity()[0] == 90


def test_terminal_zero_after_sparse_reply_cannot_disown_a_triggered_prearm(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    desk.ex.set_price(DOGE, ".14")
    desk.ex.cancel(DOGE, {"id": desk.ex.orders[cid]["id"], "kind": "std", "client_id": cid})
    for qty in (None, D(0)):
        desk.fx.inject("get_order", lambda fn, *a: dict(fn(*a), executed_qty=qty), match=lambda s, c: c == cid)
        desk.fx.inject("user_trades", lambda fn, *a, **kw: [], times=2)
        eng.poll_postonly()
        assert eng.st["intents"] and UNKNOWN_ORDER in eng.blocks
    desk.fx.clear()
    eng.poll_postonly()
    eng.reconcile()
    assert eng.meta["v_filled"][DOGE] == BASE-2 and amount(desk) == 0
