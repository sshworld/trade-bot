"""V review regressions, through the live engine with an offline exchange and clock."""
from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import pytest

from live_v6 import runner
from live_v6.engine import UNKNOWN_ORDER
from live_v6.events import OrderUpdate
from live_v6.exchange import BinanceREST, ExchangeError
from live_v6.strategies.bundle_v5 import BundleDriver, EnginePort
from live_v6.strategies.bundle_v5_avwap import HOLD
from live_v6.strategies.bundle_v5_core import B_EXIT_TERMS, Cand
from . import fakes
from .test_avwap_v import BASE, Tape, config
from .test_avwap_v_orders import DOGE, DogeTape, desk, pending, protections, quote


def trade(eng, cid, **fields):
    eng.on_event(OrderUpdate(DOGE, dict(c=cid, x="TRADE", **fields), eng.now_ms()))


def own_exits(desk):
    return [o for o in desk.ex.open_orders(DOGE) if o["reduce_only"] or o["close_position"]]


def assert_sized_stop(desk, client_id, owned):
    entry = desk.ex.get_order(DOGE, client_id)
    left = entry["orig_qty"] - entry["executed_qty"] if entry["status"] in ("NEW", "PARTIALLY_FILLED") else 0
    stop, = [o for o in own_exits(desk) if o["type"] == "STOP_MARKET"]
    assert not stop["close_position"] and stop["reduce_only"] and stop["working_type"] == "MARK_PRICE"
    assert owned <= stop["qty"] <= owned + left


def start_quote(desk, **kw):
    eng = desk.start(**kw)
    eng.execute([quote(eng)])
    return eng, pending(eng)[1]


def test_stop_then_late_gtx_fill_rechecks_stop_and_resizes_tp_in_reconcile(desk):
    eng, cid = start_quote(desk)
    desk.fx.inject("cancel", "unavailable", times=2, match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    assert_sized_stop(desk, cid, 7)
    desk.ex.set_price(DOGE, ".144")  # stop fired, GTX cancel still unconfirmed
    desk.ex.set_price(DOGE, ".149")
    desk.ex.fill_limit(cid, 3)
    eng.reconcile()  # no stream message for the extra fill
    assert_sized_stop(desk, cid, 3)
    assert [o["qty"] - o["executed_qty"] for o in own_exits(desk) if o["type"] == "LIMIT"] == [3]
    eng.poll_postonly()
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    desk.ex.set_price(DOGE, ".144")
    eng.reconcile()
    assert not eng.st["pos"] and not desk.ex.open_orders(DOGE)


@pytest.mark.parametrize("fills", [0, 7])
def test_manual_first_drops_oversized_prearm_even_when_remaining_cancel_fails(desk, fills):
    eng, cid = start_quote(desk)
    desk.now[0] += 1
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.now[0] += 1
    if fills:
        desk.ex.fill_limit(cid, fills)
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    trade(eng, cid if fills else "human")
    stops = [o for o in own_exits(desk) if o["type"] == "STOP_MARKET"]
    assert all(not o["close_position"] for o in stops)
    assert [o["qty"] for o in stops] == ([D(fills)] if fills else [])
    assert any(DOGE in m and "🚨" in m for m in eng.tg.sent)
    eng.poll_postonly()
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    if fills:
        eng = desk.start(0)
        desk.ex.set_price(DOGE, ".144")
        assert desk.ex.pos[DOGE]["amt"] == 40
        eng.reconcile()
        assert desk.ex.pos[DOGE]["amt"] == 40


def test_missing_executed_qty_on_terminal_order_uses_real_fill_history(desk):
    eng, cid = start_quote(desk)
    rest = object.__new__(BinanceREST)
    def cancel_after_fill(fn, s, o):
        desk.ex.fill_limit(cid, 7)
        return fn(s, o)
    def read(fn, s, client):
        o = fn(s, client)
        if client != cid or o["status"] != "CANCELED":
            return o
        return rest._order(dict(orderId=o["id"], clientOrderId=client, status=o["status"], symbol=s,
                                type="LIMIT", side="BUY", timeInForce="GTX", reduceOnly=False,
                                origQty=str(o["orig_qty"]), price=str(o["price"])))
    desk.fx.inject("cancel", cancel_after_fill, match=lambda s, o: o["client_id"] == cid)
    desk.fx.inject("get_order", read, times=20)
    desk.now[0] += 60
    eng.execute([], eng.now_ms())
    assert read(desk.ex.get_order, DOGE, cid)["executed_qty"] is None
    assert not eng.st["intents"] and D(eng.st["pos"][DOGE]["entry_qty"]) == 7
    assert_sized_stop(desk, cid, 7)
    assert protections(desk)["LIMIT"]["qty"] == 7


@pytest.mark.parametrize("action", ["exit", "stop"])
def test_b_owner_is_checked_after_v_zero_restart(desk, action):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    eng = desk.start(0)
    j = eng.st["pos"][DOGE]
    i = j["model_entry_open"] // 60_000
    b = Cand(f"B-{DOGE}-{i}", 4, DOGE, i, -1, .151, .155, .14, 5, 1, 1, 5, .00001, i+72*60, {})
    drv = eng.strategy._driver(eng)
    drv.enabled = ["B"]
    eng.strategy.port.handle([dict(type=action, cand=b, stop=.148, reason="stop_loss")], i, drv)
    intents = eng.strategy.port.take()
    eng.execute(intents)
    assert intents[0].get("owner") == b.cid
    assert desk.ex.pos[DOGE]["amt"] == 7 and protections(desk)["STOP_MARKET"]["stop_price"] == D(".145")


def test_unsubmitted_b_slot_released_despite_pending_v_on_symbol(desk, monkeypatch):
    eng, cid = start_quote(desk)
    i = BASE + 1
    desk.now[0] += 60
    b = dict(type="enter", sym=DOGE, side=-1, T=i*60_000, model_id=i*60_000,
             cid=f"B-{DOGE}-{i}", stop_dist=.01, signal_px=.15,
             fixed=dict(qty=100, stop_px=.16, lev=5, h_exit=B_EXIT_TERMS["b_exit_v1"]))
    desk.fx.inject("cancel", "unavailable", times=10, match=lambda s, o: o["client_id"] == cid)
    failed = []
    monkeypatch.setattr(eng.strategy, "on_entry_failed", lambda s, c, why, ctx: failed.append(c))
    eng.execute([b], i*60_000)
    assert failed == [b["cid"]] and not eng.st["pos"]


@pytest.mark.parametrize("entry_point", ["tick", "reconcile"])
def test_daily_loss_with_unreadable_other_symbol(desk, monkeypatch, entry_point):
    desk.ex.wallet = D(90)
    eng, cid = start_quote(desk, daily_loss_halt=.1, daily_halt_flatten=False, daily_halt_s=0)
    desk.ex.wallet = D(81)
    desk.fx.inject("open_orders", "unavailable", times=10, match=lambda s: s == "SOLUSDT")
    monkeypatch.setattr(eng, "on_bar_close", lambda: None)
    if entry_point == "tick":
        eng._last_reconcile = eng.clock()  # no scheduled balance reconciliation due
        eng._dirty = False
        eng.tick(force_reconcile=False)
    else:
        with pytest.raises(ExchangeError, match="SOLUSDT"):
            eng.reconcile()
    assert eng.meta.get("daily_halt") and desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    assert not desk.ex.open_orders(DOGE)


def test_rest_fallback_for_gtx_is_at_most_once_in_thirty_seconds(desk):
    eng, cid = start_quote(desk)
    eng.poll_postonly(scheduled=True)
    desk.fx.calls.clear()
    for _ in range(29):
        desk.now[0] += 1
        eng.poll_postonly(scheduled=True)
    assert not desk.fx.calls
    desk.now[0] += 1
    eng.poll_postonly(scheduled=True)
    assert sum(n == "get_order" and a == (DOGE, cid) for n, a in desk.fx.calls) == 1


def test_stream_fill_during_429_cancels_gtx_and_installs_tp(desk):
    eng, cid = start_quote(desk)
    desk.ex.clock = eng.clock
    desk.ex.backoff_until = eng.clock() + 70
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    assert_sized_stop(desk, cid, 7)
    assert protections(desk)["LIMIT"]["qty"] == 7


def test_three_absence_confirmations_spanning_three_minutes_release_only_unsent(desk):
    eng = desk.start()
    desk.fx.inject("limit_postonly", "kill_before")
    with pytest.raises(fakes.ProcessKilled):
        eng.execute([quote(eng)])
    restored = desk.start(0)  # definitive absence #1
    assert UNKNOWN_ORDER in restored.blocks and len(own_exits(desk)) == 1
    desk.now[0] += 179
    restored.poll_postonly()
    restored.poll_postonly()
    assert restored.st["intents"] and own_exits(desk)
    desk.now[0] += 1
    restored.poll_postonly()
    restored.reconcile()
    assert not restored.st["intents"] and UNKNOWN_ORDER not in restored.blocks and not desk.ex.open_orders(DOGE)
    assert not restored.meta.get("v_filled")


@pytest.mark.parametrize("qty", [0, 7])
def test_runner_sigterm_withdraws_gtx_and_preserves_filled_protection(desk, monkeypatch, qty):
    eng, cid = start_quote(desk)
    if qty:
        desk.ex.fill_limit(cid, qty)
    handlers = {}
    def serve(engine, q, done, hooks):
        handlers[runner.signal.SIGTERM]()
        assert done()
    monkeypatch.setattr(runner, "build", lambda _: (SimpleNamespace(base_url="offline"), eng))
    monkeypatch.setattr(runner, "ws_base_for", lambda _: "offline")
    def stream(*args, **kwargs):
        return SimpleNamespace(name_="mock", start=lambda: None, stop=lambda: None)
    monkeypatch.setattr(runner, "MarketStream", stream)
    monkeypatch.setattr(runner, "UserStream", stream)
    monkeypatch.setattr(runner.signal, "signal", lambda s, f: handlers.update({s: f}))
    monkeypatch.setattr(runner, "serve", serve)
    monkeypatch.setattr("live_v6.tgcmd.maybe_start", lambda *a: None)
    monkeypatch.setenv("LIVE_V6_STALL_METER", "0")
    monkeypatch.delenv("LIVE_V6_PAPER", raising=False)
    runner.run("testnet")
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED" and not eng.st["intents"]
    if qty:
        assert_sized_stop(desk, cid, qty)
        assert protections(desk)["LIMIT"]["qty"] == qty
    else:
        assert not desk.ex.open_orders(DOGE)


def test_keep_compares_exchange_order_qty_against_next_plan(desk):
    desk.ex.wallet = D("90.40")
    eng = desk.start()
    def plan():
        it = quote(eng)
        it["fixed"]["qty"] = 112
        return it
    eng.execute([plan()])
    old = pending(eng)[1]
    assert desk.ex.get_order(DOGE, old)["orig_qty"] == 113
    desk.now[0] += 60
    desk.ex.wallet = D(90)
    eng.execute([plan()])
    assert desk.ex.get_order(DOGE, old)["status"] == "CANCELED"
    assert desk.ex.get_order(DOGE, pending(eng)[1])["orig_qty"] == 112


def test_complete_trade_pages_at_same_millisecond_for_72h_close(desk, monkeypatch):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    eng.poll_postonly()
    first_fill = desk.ex.fills[0]
    rest = object.__new__(BinanceREST)
    rest.clock = eng.clock
    calls = []
    def req(method, path, p, **kwargs):
        assert path == "/fapi/v1/userTrades"
        calls.append((p, kwargs))
        # The first page is historical activity before V, all in the same millisecond.
        rows = [dict(orderId="old", id=n+1, side="BUY", price="1", qty="1", commission="0",
                     time=first_fill["time"]-1) for n in range(1000)]
        rows += [dict(orderId=r["order_id"], id=1001+k, side=r["side"], price=str(r["price"]),
                      qty=str(r["qty"]), commission=str(r["commission"]), time=r["time"])
                 for k, r in enumerate(desk.ex.fills)]
        return [r for r in rows if r["id"] >= p.get("fromId", 0) and r["time"] >= p.get("startTime", 0)][:1000]
    rest._req = req
    monkeypatch.setattr(desk.ex, "user_trades", rest.user_trades)
    desk.now[0] += HOLD*60
    eng.reconcile()
    assert not desk.ex.pos and not eng.st["pos"] and not desk.ex.open_orders(DOGE)
    assert any(p.get("fromId") == 1001 and "startTime" not in p for p, _ in calls)
    assert all(kw.get("critical") for _, kw in calls)


def test_v_public_timeout_preserves_m_signals():
    from .test_bundle_v5 import EVENT, SynthMarket
    def run(pct):
        market = SynthMarket()
        cfg = config(pct)
        cfg.risk_pct = (2, 0, 0, 0)
        drv = BundleDriver(market, EnginePort(), cfg, macro=[(EVENT, "release", "id")], regime=lambda _: 0)
        if drv.v:
            read = market.klines
            def daily_unavailable(sym, interval, end, n):
                if interval == 1440:
                    raise httpx.ReadTimeout("daily history")
                return read(sym, interval, end, n)
            market.klines = daily_unavailable
        for i in range(EVENT, EVENT+35):
            assert drv.process(i)
        return [(it["cid"], it["side"]) for it in drv.port.take() if it["type"] == "enter"]
    expected = run(0)
    assert expected and run(.5) == expected


def test_fresh_v_book_uses_real_wallet_for_day_and_peak(desk):
    desk.ex.wallet = D(90)
    eng = desk.start(market=DogeTape(scale=.0015), daily_loss_halt=.1)
    desk.ex.price[DOGE] = D(".165")
    for n in range(1, 4):
        desk.now[0] = (BASE+n)*60+5
        eng.on_bar_close()
    book = eng.strategy.drv.book
    assert book.base == 90 and book.peak == 90 and not book.halt and pending(eng)
    desk.ex.wallet = D(85)
    restored = desk.start(0)
    assert restored.strategy.drv.book.base == 90


@pytest.mark.parametrize("cold", [False, True])
def test_gap_skips_minute_and_resumes_same_anchor_with_rebuilt_quantile(cold):
    market = Tape()
    market.bars[BASE+3].update(ok=False, h=10000, l=0, v=999, qv=0)
    from live_v6.strategies.bundle_v5_avwap import Sleeve
    sleeve = Sleeve(market)
    if not cold:
        for n in range(1, 5):
            sleeve.signal(DOGE, BASE+n)
    result, _ = sleeve.signal(DOGE, BASE+5)
    assert result and (result["info"]["anchor"], result["e"], result["sl"], result["info"]["extreme"]) == (
        BASE, 101, 98, 115)


@pytest.mark.parametrize("old_observe", [False, True])
def test_v_enabled_observes_unknown_even_after_upgrade(desk, old_observe):
    eng = desk.start()
    desk.ex.open_position_raw(DOGE, 40)
    if old_observe:
        eng.st["unknown"][DOGE] = dict(side=1, observe_only=True, detected_ms=eng.now_ms())
    eng.reconcile()
    assert not desk.ex.open_orders(DOGE)
    assert eng.st["unknown"][DOGE]["observe_only"]


@pytest.mark.parametrize("has_position", [False, True])
def test_previous_process_bot_residuals_cleaned_and_human_stop_preserved(desk, has_position):
    eng = desk.start()
    if has_position:
        desk.ex.open_position_raw(DOGE, 40)
    desk.ex.stop(DOGE, "SELL", D(".13"), "v6tDOGE123p", qty=100)
    human = desk.ex.stop(DOGE, "SELL", D(".12"), "manual-stop", qty=40)
    eng.reconcile()
    assert [o["client_id"] for o in desk.ex.open_orders(DOGE)] == [human["client_id"]]


def test_stop_fires_while_gtx_cancel_unavailable_rearms_flat_residual(desk):
    eng, cid = start_quote(desk)
    desk.fx.inject("cancel", "unavailable", times=2, match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    desk.ex.set_price(DOGE, ".144")
    desk.ex.set_price(DOGE, ".149")
    eng.reconcile()
    order = desk.ex.get_order(DOGE, cid)
    assert order["status"] == "PARTIALLY_FILLED"
    stop, = [o for o in own_exits(desk) if o["type"] == "STOP_MARKET"]
    assert stop["qty"] == order["orig_qty"] - 7 and stop["working_type"] == "MARK_PRICE"
    assert not [o for o in own_exits(desk) if o["type"] == "LIMIT"]
    desk.ex.fill_limit(cid, 3)
    desk.ex.set_price(DOGE, ".144")
    assert not desk.ex.pos
    eng.poll_postonly()
    eng.reconcile()
    assert not desk.ex.open_orders(DOGE) and not eng.st["pos"]


def test_backoff_fill_event_precedes_lagging_rest_status(desk):
    eng, cid = start_quote(desk)
    original = desk.ex.get_order(DOGE, cid)
    desk.ex.clock = eng.clock
    desk.ex.backoff_until = eng.clock() + 70
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("get_order", lambda fn, *args: original, times=5, match=lambda s, c: c == cid)
    fill = desk.ex.fills[-1]
    trade(eng, cid, s=DOGE, i=original["id"], S="BUY", o="LIMIT", f="GTX", q="1250", p=".149",
          X="PARTIALLY_FILLED", R=False, z="7", ap=".149", l="7", L=".149", t=fill["trade_id"], T=fill["time"])
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    assert_sized_stop(desk, cid, 7)
    assert protections(desk)["LIMIT"]["qty"] == 7


def test_external_add_to_open_v_during_backoff_caps_stop_and_tp(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    desk.now[0] += 2
    desk.ex.limit_postonly(DOGE, "BUY", D(40), D(".149"), "human-add")
    desk.ex.fill_limit("human-add", 40)
    desk.ex.clock = eng.clock
    desk.ex.backoff_until = eng.clock() + 70
    trade(eng, "human-add")
    stop = protections(desk)["STOP_MARKET"]
    assert not stop["close_position"] and stop["qty"] == 7
    assert own_exits(desk) == [stop]  # the TP and SL cannot both consume the human remainder
    desk.ex.set_price(DOGE, ".144")
    assert desk.ex.pos[DOGE]["amt"] == 40


def test_mixed_position_time_exit_leaves_one_sized_stop(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "manual")
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    desk.now[0] += HOLD * 60
    eng.reconcile()
    assert desk.ex.pos[DOGE]["amt"] == 47 and eng.st["pos"][DOGE]["v_close_deferred"]
    stop, = own_exits(desk)
    assert stop["type"] == "STOP_MARKET" and stop["qty"] == 7
    desk.ex.set_price(DOGE, ".140")
    eng.reconcile()
    assert desk.ex.pos[DOGE]["amt"] == 40


def test_absence_streak_resets_on_failed_read_and_never_retires_acknowledged_gtx(desk):
    eng = desk.start()
    desk.fx.inject("limit_postonly", "kill_before")
    with pytest.raises(fakes.ProcessKilled):
        eng.execute([quote(eng)])
    eng = desk.start(0)
    desk.now[0] += 100
    desk.fx.inject("get_order", "unavailable")
    eng.poll_postonly()
    for delay in (1, 99, 79):
        desk.now[0] += delay
        eng.poll_postonly()
        assert eng.st["intents"]
    desk.now[0] += 2
    eng.poll_postonly()
    assert not eng.st["intents"]
    desk.now[0] += 60
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.fx.inject("get_order", lambda fn, *a: None, times=5, match=lambda s, c: c == cid)
    for _ in range(4):
        desk.now[0] += 180
        eng.poll_postonly()
    assert eng.st["intents"] and desk.ex.get_order(DOGE, cid)["status"] == "NEW"


def test_tp_omitted_executed_qty_is_recovered_without_churning_partially_filled_order(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 12)
    trade(eng, cid)
    tp = protections(desk)["LIMIT"]
    desk.ex.fill_limit(tp["client_id"], 3)
    rest = object.__new__(BinanceREST)
    def req(method, path, params, **kwargs):
        if path.endswith("openAlgoOrders"):
            return []
        return [dict(orderId=tp["id"], clientOrderId=tp["client_id"], type="LIMIT", symbol=DOGE,
                     side="SELL", timeInForce="GTC", reduceOnly=True, price=".159", origQty="12")]
    rest._req = req
    seen = rest.open_orders(DOGE)[0]
    assert seen["executed_qty"] is None
    def partial(fn, sym):
        return [seen if o["client_id"] == tp["client_id"] else o for o in fn(sym)]
    desk.fx.inject("open_orders", partial, times=10, match=lambda s: s == DOGE)
    eng.reconcile()
    order = desk.ex.get_order(DOGE, tp["client_id"])
    assert order["status"] == "PARTIALLY_FILLED" and order["orig_qty"] - order["executed_qty"] == 9


def test_mixed_stop_fires_during_time_exit_never_sells_manual_balance(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "manual")
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    def triggered(fn, sym):
        desk.ex.set_price(sym, ".144")
        return fn(sym)
    desk.fx.inject("open_orders", triggered, match=lambda s: s == DOGE)
    desk.now[0] += HOLD * 60
    eng.reconcile()
    assert desk.ex.pos[DOGE]["amt"] == 40
    assert not [o for o in desk.ex.orders.values() if o.get("reduce_only") and o.get("status") == "FILLED"]
    assert not own_exits(desk)


def test_429_retries_failed_fill_cancel_without_polling_an_idle_entry(desk):
    eng, cid = start_quote(desk)
    eng.execute([quote(eng, sym="XRPUSDT", entry=.595, sl=.585, tp=.62, atr=.05), quote(eng)])
    _, other = pending(eng, "XRPUSDT")
    desk.ex.clock = eng.clock
    desk.ex.backoff_until = eng.clock() + 70
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    assert_sized_stop(desk, cid, 7)
    desk.fx.calls.clear()
    desk.now[0] += 5
    eng.tick(force_reconcile=False)
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED" and protections(desk)["LIMIT"]["qty"] == 7
    assert ("get_order", ("XRPUSDT", other)) not in desk.fx.calls


def test_persisted_v_switch_tags_owners_even_without_a_trade(desk):
    desk.start()
    eng = desk.start(0)
    owner = eng.strategy.port.owner(SimpleNamespace(g=4, cid="B-ETHUSDT-1", i=1))
    assert owner == dict(owner="B-ETHUSDT-1", owner_time=60_000)


@pytest.mark.parametrize("change", ["manual", "wrong_trigger"])
def test_confirm_flat_and_exact_prearm_before_gtx_post(desk, change):
    eng = desk.start()
    def altered(fn, *args, **kw):
        stop = fn(*args, **kw)
        if change == "manual":
            desk.ex.market(DOGE, "BUY", 40, "human")
        else:
            desk.ex.algos[stop["id"]]["working_type"] = "CONTRACT_PRICE"
        return stop
    desk.fx.inject("stop", altered)
    eng.execute([quote(eng)])
    assert not [n for n, _ in desk.fx.calls if n == "limit_postonly"]
    assert not eng.st["intents"] and not desk.ex.open_orders(DOGE)


def test_stale_new_for_an_indexed_fill_cannot_remove_its_only_stop(desk):
    eng, cid = start_quote(desk)
    stale = desk.ex.get_order(DOGE, cid)
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("get_order", lambda fn, *args: stale, times=2, match=lambda s, c: c == cid)
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    eng.reconcile()
    assert_sized_stop(desk, cid, 7)
    assert protections(desk)["LIMIT"]["qty"] == 7
    eng.poll_postonly()
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"


def test_manual_overlap_with_temporarily_unavailable_history_retries_safe_protection(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("user_trades", "unavailable", times=4)
    trade(eng, cid)
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    assert not any(o["close_position"] or o["qty"] > 7 for o in own_exits(desk))
    assert eng.st["intents"] and any("🚨" in m and DOGE in m for m in eng.tg.sent)
    desk.fx.clear()
    eng.poll_postonly()
    assert [o["qty"] for o in own_exits(desk)] == [7]


def test_history_ending_in_a_confirmed_missing_minute_keeps_checkpoint():
    from live_v6.strategies.bundle_v5_avwap import Sleeve
    market = Tape()
    market.bars[BASE+3] = {"t": BASE+3, "ok": False}
    read = market.klines
    market.klines = lambda *args: [b for b in read(*args) if b.get("ok", True)]
    result, _ = Sleeve(market).signal(DOGE, BASE+5)
    assert result and (result["info"]["anchor"], result["e"], result["sl"]) == (BASE, 101, 98)


def test_open_v_removes_full_stop_when_external_add_is_visible_but_fill_history_is_down(desk):
    eng, cid = start_quote(desk)
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    assert not eng.st["intents"]
    assert_sized_stop(desk, cid, 7)
    desk.ex.limit_postonly(DOGE, "BUY", D(40), D(".149"), "human")
    desk.ex.fill_limit("human", 40)
    desk.fx.inject("user_trades", "unavailable", times=8)
    trade(eng, "human")
    assert not any(o["close_position"] or o["type"] == "LIMIT" or o["qty"] > 7 for o in own_exits(desk))
    assert eng.st["pos"][DOGE].get("v_mixed")
    desk.fx.clear()
    eng.reconcile()
    assert [o["qty"] for o in own_exits(desk)] == [7]
    desk.ex.set_price(DOGE, ".144")
    assert desk.ex.pos[DOGE]["amt"] == 40


def test_daily_halt_cancels_verified_gtx_when_its_position_read_is_unavailable(desk):
    desk.ex.wallet = D(90)
    eng, cid = start_quote(desk, daily_loss_halt=.1, daily_halt_flatten=False, daily_halt_s=0)
    desk.ex.wallet = D(81)
    desk.fx.inject("positions", "unavailable", times=10)
    eng.tick(force_reconcile=False)
    assert eng.meta.get("daily_halt") and desk.ex.get_order(DOGE, cid)["status"] == "CANCELED"
    assert not desk.ex.open_orders(DOGE)


def test_manual_only_fill_with_failed_ledger_and_cancel_removes_oversized_prearm(desk):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.fx.inject("user_trades", "unavailable", times=6)
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    trade(eng, "human")
    assert not own_exits(desk) and eng.st["intents"]
    desk.fx.clear()
    eng.poll_postonly()
    assert desk.ex.get_order(DOGE, cid)["status"] == "CANCELED" and desk.ex.pos[DOGE]["amt"] == 40


@pytest.mark.parametrize("missing", [("executed_qty",), ("executed_qty", "orig_qty")])
def test_mixed_time_exit_with_missing_executed_qty_is_confirmed_by_order_fills(desk, missing):
    eng, cid = start_quote(desk)
    desk.ex.market(DOGE, "BUY", 40, "human")
    desk.ex.fill_limit(cid, 7)
    trade(eng, cid)
    exit_id = eng.st["pos"][DOGE]["cid"] + "x0"
    def sparse(fn, *args):
        order = fn(*args)
        return dict(order, **dict.fromkeys(missing)) if order else None
    desk.fx.inject("get_order", sparse, times=20, match=lambda s, c: c == exit_id)
    # Recover a mixed close sent by an older process. Only the authenticated fill may retire its CID.
    eng.st["pos"][DOGE].update(v_close_pending=exit_id, exit_seq=1, closing=True, close_reason="bundle_time")
    eng.save()
    desk.ex.market(DOGE, "SELL", 7, exit_id, reduce_only=True)
    desk.now[0] += HOLD * 60
    eng.reconcile()
    assert desk.ex.pos[DOGE]["amt"] == 40 and desk.ex.accepted[exit_id] == 1
    assert DOGE not in eng.st["pos"] and not own_exits(desk)
