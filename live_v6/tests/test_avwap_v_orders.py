"""Exercise V through bundle intents, the real engine journal and an offline exchange."""
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from live_v6.bundle_paper import RestMarket
from live_v6.events import Kline, OrderUpdate
from live_v6.exchange import MAINNET_URL, TESTNET_URL
from live_v6.strategies.bundle_v5 import BundleV5, Market
from live_v6.strategies.bundle_v5_core import B_EXIT_TERMS, Cand
from live_v6.strategies.bundle_v5_avwap import EXIT_POLICY, HOLD
from . import fakes
from .test_avwap_v import BASE, Tape, config

DOGE = "DOGEUSDT"


class DogeTape(Tape):
    def klines(self, sym, *args):
        return super().klines(sym, *args) if sym == DOGE else []


class DogeLotTape(DogeTape):
    def filters(self, sym):                           # the exchange DOGE lot rules, so the planner floors too
        return 1., 1., 5., self.tick


@pytest.fixture
def desk(offline, monkeypatch):
    now = [BASE * 60 + 5.]
    clock = lambda: now[0]
    monkeypatch.setattr(fakes, "time", SimpleNamespace(time=clock))
    def start(pct=.5, market=None, *, dedicated=True, floor=0., **kw):
        cfg = config(pct)
        cfg.v_floor_pct = floor
        strategy = BundleV5(market=market or Market(), cfg=cfg)
        strategy.cfg.v_dedicated_account = dedicated
        eng = offline.engine(clock=clock, strategy=strategy, take_profit=True, enable_short=True, **kw)
        eng.startup()
        assert eng.started
        return eng
    return SimpleNamespace(start=start, now=now, ex=offline.inner, fx=offline.fx, backend=offline)


def quote(eng, *, sym=DOGE, side=1, entry=.149, sl=.145, tp=.159, atr=.015, conf=BASE-2, qty=1250.):
    i = eng.now_ms() // 60_000
    c = Cand(f"V-{sym}-{i}", 5, sym, i, side, entry, sl, tp, 5, 1, 1, 5, .00001, i+HOLD,
             dict(anchor=conf-3, confirmed=conf, avwap=entry, q=sl, extreme=tp, atr=atr))
    drv = eng.strategy._driver(eng)
    drv.enabled = ["V"]
    eng.strategy.port.handle([dict(type="v_quote", i=i, cand=c, qty=qty, entry=entry, stop=sl, lev=5,
                                  h_exit={"name": EXIT_POLICY, "tp_px": tp})], i, drv)
    return eng.strategy.port.take()[0]


def pending(eng, sym=DOGE):
    it = eng.st["intents"][eng._pending_postonly(sym)]
    return it["cid"], it["pending"]["ocid"]


def protections(desk, sym=DOGE):
    return {o["type"]: o for o in desk.ex.open_orders(sym)}


def test_end_to_end_from_closed_minutes_to_gtx_and_first_fill(desk):
    eng = desk.start(market=DogeTape(scale=.0015))
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        eng.on_bar_close()
    _, cid = pending(eng)
    order = desk.ex.orders[cid]
    assert order["type"] == "LIMIT" and order["price"] == D(".15150")
    assert order["orig_qty"] == D("1111")  # 1000 × 0.5% / (0.15150 − 0.14700)
    assert not eng.strategy.drv.book.positions() and not eng.st["pos"]
    desk.ex.fill_limit(cid, 30)
    eng.on_event(OrderUpdate(DOGE, {"c": cid, "x": "TRADE"}, eng.now_ms()))
    p = protections(desk)
    assert p["STOP_MARKET"]["stop_price"] == D(".147") and p["STOP_MARKET"]["working_type"] == "MARK_PRICE"
    assert p["LIMIT"]["reduce_only"] and p["LIMIT"]["price"] == D(".1704") and p["LIMIT"]["qty"] == 30
    assert desk.ex.orders[cid]["status"] == "CANCELED" and not eng.st["intents"]
    assert len(eng.strategy.drv.book.positions()) == 1
    desk.ex.fill_limit(p["LIMIT"]["client_id"], 30)
    eng.reconcile()
    assert desk.ex.open_orders(DOGE) == [] and not eng.st["pos"] and not eng.strategy.drv.book.positions()
    desk.now[0] += 60
    eng.on_bar_close()
    assert not eng.st["intents"] and not any(name == "market" for name, _ in desk.fx.calls)


def test_catchup_values_a_recovered_position_only_after_its_first_fill(desk, monkeypatch):
    eng = desk.start(market=DogeTape(scale=.0015))
    drv = eng.strategy._driver(eng)
    drv.next_i = BASE
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.now[0] = (BASE + 3) * 60 + 5
    desk.ex.fill_limit(cid, 30)
    eng.on_event(OrderUpdate(DOGE, {"c": cid, "x": "TRADE"}, eng.now_ms()))
    assert protections(desk)["LIMIT"]["qty"] == 30 and not drv.book.positions()

    observed = {}
    process = drv.process
    def observe(i):
        observed[i - BASE] = [s["q"] for _, s in drv.book.positions()]
        return process(i)
    monkeypatch.setattr(drv, "process", observe)
    desk.now[0] += 120
    eng.strategy.on_bar_close((BASE + 5) * 60_000, eng)
    assert observed == {0: [], 1: [], 2: [], 3: [], 4: [30], 5: [30]}
    assert drv.book.audit["entries"] == 1


def test_keep_queue_replace_changed_terms_and_cancel_with_no_orphan(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    first, old = pending(eng)
    assert desk.ex.orders[old]["price"] == D(".149") and desk.ex.orders[old]["orig_qty"] == 1250
    assert protections(desk)["STOP_MARKET"]["qty"] == 1250
    desk.now[0] += 60
    eng.execute([quote(eng)])
    assert pending(eng) == (first, old)
    desk.now[0] += 60
    eng.execute([quote(eng, entry=.148)])
    _, new = pending(eng)
    assert old != new and desk.ex.orders[old]["status"] == "CANCELED"
    assert desk.ex.orders[new]["price"] == D(".148")
    assert {o["client_id"] for o in desk.ex.open_orders(DOGE)} == {new, pending(eng)[0]+"p"}
    desk.now[0] += 60
    eng.execute([], eng.now_ms() // 60_000 * 60_000)
    assert not eng.st["intents"] and desk.ex.open_orders(DOGE) == []
    assert not eng.meta.get("v_filled") and not eng.strategy.drv.book.positions()


@pytest.mark.parametrize("response", ["reject", "expired"])
def test_would_take_waits_until_next_minute_without_consuming_setup(desk, response):
    eng = desk.start()
    if response == "reject":
        desk.ex.gtx_reject = 1
    else:
        def expire(fn, *args):
            o = fn(*args)
            desk.ex.orders[o["client_id"]]["status"] = "EXPIRED"
            return dict(o, status="EXPIRED")
        desk.fx.inject("limit_postonly", expire)
    eng.execute([quote(eng)])
    eng.execute([quote(eng)])
    assert sum(n == "limit_postonly" for n, _ in desk.fx.calls) == 1
    assert not eng.st["intents"] and not eng.meta.get("v_filled") and not desk.ex.open_orders(DOGE)
    desk.now[0] += 60
    eng.execute([quote(eng)])
    assert pending(eng) and not any(n == "market" for n, _ in desk.fx.calls)


@pytest.mark.parametrize("race", ["partial", "full"])
def test_fill_during_reprice_is_protected_no_replacement(desk, race):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, old = pending(eng)
    qty = D(7) if race == "partial" else desk.ex.orders[old]["orig_qty"]
    def fill_before_cancel(cancel, sym, order):
        desk.ex.fill_limit(old, qty)
        return cancel(sym, order)
    desk.fx.inject("cancel", fill_before_cancel, match=lambda s, o: o["client_id"] == old)
    desk.now[0] += 60
    eng.execute([quote(eng, entry=.148, sl=.144, tp=.161)])
    assert not eng.st["intents"]
    exits = protections(desk)
    assert exits["LIMIT"]["price"] == D(".159") and exits["LIMIT"]["qty"] == qty
    assert exits["STOP_MARKET"]["stop_price"] == D(".145") and exits["STOP_MARKET"]["qty"] == qty
    assert not exits["STOP_MARKET"]["close_position"] and exits["STOP_MARKET"]["reduce_only"]
    assert sum(n == "limit_postonly" for n, _ in desk.fx.calls) == 1
    desk.ex.fill_limit(exits["LIMIT"]["client_id"], qty)
    eng.reconcile()
    desk.now[0] += 60
    eng.execute([quote(eng)])
    assert not desk.ex.open_orders(DOGE) and not eng.st["pos"] and eng.meta["v_filled"][DOGE] == BASE-2


@pytest.mark.parametrize("cause", ["range", "halt", "disabled", "stale"])
def test_withdrawals_keep_setup_armed(desk, cause):
    eng = desk.start(daily_loss_halt=.1, daily_halt_flatten=False, daily_halt_s=0)
    eng.execute([quote(eng)])
    if cause == "range":
        desk.ex.price[DOGE] = D(".17")
    elif cause == "halt":
        eng.meta["equity"] = str(D(eng.meta["dl_base"])*D(".90"))
        eng.check_daily_halt()
        assert eng.meta["daily_halt"] and not eng.st["intents"]
    elif cause == "disabled":
        eng.strategy.cfg.v_risk_pct = 0
    else:
        desk.now[0] += 120
    eng.poll_postonly()
    assert not eng.st["intents"] and not eng.meta.get("v_filled") and desk.ex.open_orders(DOGE) == []


@pytest.mark.parametrize("pct,qty", [(0., 0), (.5, 0), (0., 12), (.5, 12)])
def test_restart_recovers_journalled_gtx_even_if_v_disabled(desk, pct, qty):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    if qty:
        desk.ex.fill_limit(cid, qty)
    restored = desk.start(pct)
    assert not restored.st["intents"] and desk.ex.orders[cid]["status"] == "CANCELED"
    if qty:
        exits = protections(desk)
        assert exits["LIMIT"]["qty"] == exits["STOP_MARKET"]["qty"] == qty
        desk.ex.fill_limit(exits["LIMIT"]["client_id"], qty)
        restored.reconcile()
        assert restored.meta["v_filled"][DOGE] == BASE-2
    assert desk.ex.open_orders(DOGE) == [] and not restored.st["pos"]


def test_unknown_order_identity_on_restart_never_cancels_by_unverified_id(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.fx.inject("get_order", lambda fn, *a: dict(fn(*a), id="different"))
    restored = desk.start()
    assert restored.st["intents"] and desk.ex.orders[cid]["status"] == "NEW" and len(desk.ex.open_orders(DOGE)) == 2
    restored.poll_postonly()
    assert not restored.st["intents"] and not desk.ex.open_orders(DOGE)


def test_cancel_failure_then_fill_and_retry_covers_final_quantity(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 7)
    def unavailable(_, sym, order):
        # The partially filled quantity has both exits before waiting on the residual cancel.
        assert any(o["reduce_only"] and o["type"] == "LIMIT" and o["qty"] == 7 for o in desk.ex.open_orders(sym))
        raise fakes.ExchangeUnavailable("cancel response unavailable")
    desk.fx.inject("cancel", unavailable, match=lambda s, o: o["client_id"] == cid)
    eng.poll_postonly()
    assert pending(eng) and protections(desk)["LIMIT"]["qty"] == 7
    desk.ex.fill_limit(cid, 3)
    eng.poll_postonly()
    eng.reconcile()
    assert not eng.st["intents"] and protections(desk)["LIMIT"]["qty"] == 10
    assert desk.ex.orders[cid]["status"] == "CANCELED" and D(eng.st["pos"][DOGE]["entry_qty"]) == 10


def test_short_72h_from_fill_and_whole_tp_until_deadline(desk):
    eng = desk.start()
    eng.execute([quote(eng, side=-1, entry=.151, sl=.155, tp=.143)])
    _, cid = pending(eng)
    desk.now[0] += 40
    desk.ex.fill_limit(cid, 70)
    eng.poll_postonly()
    j = eng.st["pos"][DOGE]
    assert j["entry_fill_ms"] == eng.now_ms() and not j.get("be_done")
    exits = protections(desk)
    assert exits["LIMIT"]["qty"] == 70 and exits["LIMIT"]["price"] == D(".143")
    assert exits["STOP_MARKET"]["side"] == exits["LIMIT"]["side"] == "BUY"
    desk.now[0] += HOLD*60-1
    eng.reconcile()
    assert DOGE in eng.st["pos"]
    desk.now[0] += 1
    eng.reconcile()
    assert not desk.ex.open_orders(DOGE) and not eng.st["pos"]
    assert eng.meta["trades"][-1]["reason"] == "bundle_time"
    assert all(o["reduce_only"] for o in desk.ex.orders.values() if o.get("type") != "LIMIT")


@pytest.mark.parametrize("wallet", ["1", "10"])
def test_live_minimum_quantity_and_notional_skip_without_risk_floor(desk, wallet):
    desk.ex.wallet = D(wallet)
    eng = desk.start()
    # Under 1 lot for wallet=1 and under minimum notional for wallet=10.
    eng.execute([quote(eng, sl=.139)])
    assert not desk.ex.open_orders(DOGE) and not eng.st["intents"] and not eng.meta.get("v_filled")
    assert not any(name in ("limit_postonly", "market") for name, _ in desk.fx.calls)


def test_same_side_v_limits_have_no_count_cap(desk):
    eng = desk.start()
    eng.execute([quote(eng), quote(eng, sym="XRPUSDT", entry=.595, sl=.585, tp=.62, atr=.05),
                 quote(eng, sym="SOLUSDT", entry=149., sl=146., tp=156., atr=10.)])
    assert {it["sym"] for it in eng.st["intents"].values()} == {DOGE, "XRPUSDT", "SOLUSDT"}
    assert not any(reason == "dir_cap" for _, _, reason, *_ in eng.meta.get("skip_log", []))


def test_manual_symbol_is_untouched_next_to_pending_v_limits(desk):
    eng = desk.start()
    eng.execute([quote(eng), quote(eng, sym="XRPUSDT", entry=.595, sl=.585, tp=.62, atr=.05)])
    assert {it["sym"] for it in eng.st["intents"].values()} == {DOGE, "XRPUSDT"}
    desk.ex.market("SOLUSDT", "BUY", D(1), "human-position")
    desk.ex.stop("SOLUSDT", "SELL", D(120), "human-stop")
    eng.reconcile()
    assert eng.st["unknown"]["SOLUSDT"]["stop_cid"] == "human-stop"
    eng.execute([], eng.now_ms())
    eng.execute([quote(eng, sym="SOLUSDT", entry=149., sl=146., tp=156., atr=10.)])
    assert [o["client_id"] for o in desk.ex.open_orders("SOLUSDT")] == ["human-stop"]
    assert desk.ex.pos["SOLUSDT"]["amt"] == 1


def test_b_still_uses_market_with_v_enabled(desk):
    eng = desk.start()
    i = eng.now_ms() // 60_000
    it = dict(type="enter", sym=DOGE, side=-1, T=i*60_000, model_id=i*60_000,
              cid=f"B-{DOGE}-{i}", stop_dist=.01, signal_px=.15,
              fixed=dict(qty=100, stop_px=.16, lev=5, h_exit=B_EXIT_TERMS["b_exit_v1"]))
    eng.execute([it])
    assert eng.st["pos"][DOGE]["side"] == -1
    assert any(name == "market" for name, _ in desk.fx.calls) and not any(name == "limit_postonly" for name, _ in desk.fx.calls)


@pytest.mark.parametrize("call", ["stop", "limit_postonly"])
def test_process_loss_after_exchange_acceptance_recovers_only_own_orders(desk, call):
    eng = desk.start()
    desk.fx.inject(call, "kill_after")
    with pytest.raises(fakes.ProcessKilled):
        eng.execute([quote(eng)])
    desk.ex.stop(DOGE, "SELL", D(".11"), "v6tDOGE847p", qty=20)  # prior bot process
    human = desk.ex.stop(DOGE, "SELL", D(".12"), "other-botp", qty=10)
    restored = desk.start()
    assert not restored.st["intents"] and not restored.st["pos"]
    assert [o["client_id"] for o in desk.ex.open_orders(DOGE)] == [human["client_id"]]


def test_rejected_entry_with_failed_prearm_cancel_is_retried_before_requote(desk):
    eng = desk.start()
    desk.ex.gtx_reject = 1
    desk.fx.inject("cancel", "unavailable")
    eng.execute([quote(eng)])
    assert eng.st["intents"] and len(desk.ex.open_orders(DOGE)) == 1
    eng.poll_postonly()
    assert not eng.st["intents"] and not desk.ex.open_orders(DOGE)
    assert sum(name == "limit_postonly" for name, _ in desk.fx.calls) == 1


def test_restart_after_prearm_already_closed_the_fill(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 12)
    desk.ex.set_price(DOGE, ".144")
    restored = desk.start()
    assert not restored.st["pos"] and not restored.st["intents"] and not desk.ex.open_orders(DOGE)
    assert restored.meta["v_filled"][DOGE] == BASE-2 and len(restored.meta["trades"]) == 1
    assert not any(name == "limit_gtc" for name, _ in desk.fx.calls)


def test_same_size_same_price_manual_reopen_before_restart_is_left_to_owner(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 60)
    eng.poll_postonly()
    desk.now[0] += 5
    desk.ex.price[DOGE] = D(".149")
    desk.ex.market(DOGE, "SELL", D(60), "human-exit", True)
    desk.ex.market(DOGE, "BUY", D(60), "human-reopen")
    desk.ex.stop(DOGE, "SELL", D(".135"), "human-stop")
    restored = desk.start()
    assert restored.in_manual(DOGE) and DOGE not in restored.st["pos"] and desk.ex.pos[DOGE]["amt"] == 60
    assert [o["client_id"] for o in desk.ex.open_orders(DOGE)] == ["human-stop"]


def test_recovery_disabled_with_external_position_and_only_unfilled_v(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    desk.ex.market(DOGE, "BUY", D(50), "human-open")
    restored = desk.start(0)
    stop, = desk.ex.open_orders(DOGE)
    assert restored.st["unknown"][DOGE]["stop_cid"] == stop["client_id"] and not restored.st["intents"]
    assert stop["close_position"] and desk.ex.pos[DOGE]["amt"] == 50


def test_production_order_parameters_without_transport():
    from live_v6.exchange import BinanceREST
    rest = object.__new__(BinanceREST)
    calls = []
    def reply(method, path, params, **kwargs):
        calls.append((path, params, kwargs))
        return dict(params, orderId=23, status="NEW", origQty=params["quantity"],
                    clientOrderId=params.get("newClientOrderId"))
    rest._req = reply
    got = rest.limit_postonly(DOGE, "BUY", D(33), D(".149"), "v6tDOGE7vL0")
    rest.limit_gtc(DOGE, "SELL", D(33), D(".159"), "v6tDOGE7vt1", reduce_only=True)
    rest.stop(DOGE, "SELL", D(".145"), "v6tDOGE7vp", qty=D(33))
    assert got["time_in_force"] == "GTX" and got["price"] == D(".149") and got["side"] == "BUY"
    assert [(p, v["type"]) for p, v, _ in calls] == [
        ("/fapi/v1/order", "LIMIT"), ("/fapi/v1/order", "LIMIT"), ("/fapi/v1/algoOrder", "STOP_MARKET")]
    assert calls[1][1]["timeInForce"] == "GTC" and calls[1][1]["reduceOnly"] == "true"
    assert calls[2][1]["workingType"] == "MARK_PRICE" and calls[2][1]["reduceOnly"] == "true"


@pytest.mark.parametrize("floor, qty", [(0., None), (3., None), (3.06, D("34")), (3.1, D("34"))])
def test_floor_raises_v_to_exchange_minimum_only_within_its_loss_cap(desk, floor, qty):
    desk.ex.wallet = D("5")
    eng = desk.start(market=DogeLotTape(scale=.0015), floor=floor)
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        eng.on_bar_close()
    # 5 × 0.5% / 0.0045 = 5 lots (0.76 USDT < 5). The minimum is 34 lots: 34 × 0.0045 = 0.153 = 3.06% of the wallet.
    orders = [o for o in desk.ex.orders.values() if o["type"] == "LIMIT"]
    if qty is None:
        assert not orders and not eng.st["intents"]
    else:
        assert [(o["price"], o["orig_qty"], o["status"]) for o in orders] == [(D(".15150"), qty, "NEW")]
        cid = orders[0]["client_id"]
        desk.ex.fill_limit(cid, int(qty))
        eng.on_event(OrderUpdate(DOGE, {"c": cid, "x": "TRADE"}, eng.now_ms()))
        p = protections(desk)
        assert p["STOP_MARKET"]["stop_price"] == D(".147") and p["LIMIT"]["qty"] == qty and p["LIMIT"]["reduce_only"]
        assert p["LIMIT"]["price"] == D(".1704") and p["STOP_MARKET"]["qty"] == qty and p["STOP_MARKET"]["reduce_only"]


def test_raised_gtx_is_withdrawn_when_the_wallet_falls_below_its_cap(desk):
    desk.ex.wallet = D("5")
    eng = desk.start(floor=7)
    # 5 × 0.5% / 0.01 = 2 lots; the minimum is 34 lots losing 0.34 = 6.8% of 5.
    eng.execute([quote(eng, sl=.139, tp=.169, qty=34.)])
    _, first = pending(eng)
    assert desk.ex.orders[first]["orig_qty"] == 34
    # Same terms next minute from a planner that still sees 5 USDT; the live wallet is 4.8 (cap 0.336 < 0.34).
    desk.ex.wallet = D("4.8")
    desk.now[0] += 60
    eng.execute([quote(eng, sl=.139, tp=.169, qty=34.)])
    assert desk.ex.orders[first]["status"] == "CANCELED"
    assert not [o for o in desk.ex.open_orders(DOGE) if o["type"] == "LIMIT"]


def test_renewal_resizes_from_the_live_wallet_and_survives_bad_account_rows(desk, monkeypatch):
    eng = desk.start()
    eng.execute([quote(eng, sl=.139, tp=.169, qty=500.)])      # 1000 × 0.5% / 0.01
    _, first = pending(eng)
    assert desk.ex.orders[first]["orig_qty"] == 500
    desk.ex.wallet = D("500")                                   # a withdrawal: a fresh entry would size 250
    desk.now[0] += 60
    eng.execute([quote(eng, sl=.139, tp=.169, qty=500.)])
    assert desk.ex.orders[first]["status"] == "CANCELED"
    _, second = pending(eng)
    assert desk.ex.orders[second]["orig_qty"] == 250
    def broken():                                              # exchange.py: a USDT row without walletBalance
        raise KeyError("walletBalance")
    monkeypatch.setattr(desk.ex, "account", broken)
    desk.now[0] += 60
    eng.execute([quote(eng, sl=.139, tp=.169, qty=250.)])
    assert desk.ex.orders[second]["status"] == "CANCELED"


def test_floor_helper_uses_lots_and_notional_with_decimal_ceiling():
    from live_v6.strategies.bundle_v5_avwap import v_floor_qty
    def lift(qty, px, dist, step, minq, minn, wallet, pct):
        return v_floor_qty(*(D(str(x)) for x in (qty, px, dist, step, minq, minn, wallet, pct)))
    # BTC at the 12/10 line: 0.001 BTC is under 50 USDT, so two lots lose 4.887 USDT.
    assert lift(0, 46741.5, 2443.5, .001, .001, 50, 90.25, 6) == D("0.002")
    assert lift(0, 46741.5, 2443.5, .001, .001, 50, 90.25, 5) == 0
    assert lift(".009", 1427.12, 45.25, .001, .001, 20, 90.25, 6) == D("0.015")
    assert lift(".019", 1427.12, 45.25, .001, .001, 20, 90.25, 6) == D(".019")
    assert lift(0, 46741.5, 2443.5, .001, .001, 50, 90.25, 0) == 0
    assert lift(0, 100, 1, 1, 1, 100, 1000, 10) == 1      # exactly the minimum notional needs no extra lot
    assert lift(0, ".1515", ".0045", 2, 1, 5, 1000, 10) == 35   # minQty 1 + 2n: 33 lots are short, 35 is valid
    assert lift(0, ".58", ".01", 1, 1, 29, 1000, 10) == 50      # 50 × 0.58 is exactly 29 in Decimal


def test_unpublished_minute_keeps_the_resting_quote_and_retries_that_minute(desk):
    tape = DogeTape(scale=.0015)
    tape.bars[BASE+3]["l"] = 101.1 * .0015            # the resting limit stays untouched
    eng = desk.start(market=tape)
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        eng.on_bar_close()
    _, ocid = pending(eng)
    hidden = tape.bars.pop(BASE+4)                    # REST has not published the new minute yet
    desk.now[0] = (BASE+4)*60+4
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000
    assert desk.ex.orders[ocid]["status"] == "NEW"
    assert not any(it.get("withdraw") for it in eng.st["intents"].values())
    tape.bars[BASE+4] = hidden
    desk.now[0] += 2
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+4)*60_000
    reasons = [r for _, _, r, *_ in eng.meta.get("skip_log", [])]
    assert "quote_changed" in reasons and "quote_withdrawn" not in reasons   # replaced for the new AVWAP, never dropped


def test_quote_the_book_already_crossed_is_skipped_before_any_order(desk):
    eng = desk.start()
    desk.ex.books = {DOGE: {"bid": D(".1479"), "ask": D(".148")}}   # long limit .149 is above the ask
    eng.execute([quote(eng)])
    assert not desk.ex.open_orders(DOGE) and not eng.st["intents"]
    assert not any(name in ("limit_postonly", "stop") for name, _ in desk.fx.calls)
    assert eng.meta["skip_log"][-1][1:3] == [DOGE, "v_crossing"]


def test_peak_halt_withdraws_resting_quotes_at_once_and_status_lists_them(desk):
    from live_v6.tgcmd import status_text
    eng = desk.start(peak_dd_guard=.8, peak_dd_init=0.)
    eng.execute([quote(eng)])
    _, ocid = pending(eng)
    text = status_text(eng)
    assert "대기 지정가 1개" in text and "DOGE 롱 " in text and "@ 0.149" in text
    eng.meta.update(peak_equity="1000", wallet="790", equity="790")
    eng._peak_guard()
    assert eng.meta["peak_dd"]
    assert desk.ex.orders[ocid]["status"] == "CANCELED"
    assert not any(it.get("pending") and not it.get("withdraw") for it in eng.st["intents"].values())


def test_minute_still_unpublished_after_the_retry_window_commits_without_that_symbol(desk):
    tape = DogeTape(scale=.0015)
    tape.bars[BASE+3]["l"] = 101.1 * .0015
    eng = desk.start(market=tape)
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        eng.on_bar_close()
    tape.bars.pop(BASE+4)                             # never published
    desk.now[0] = (BASE+4)*60+4
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000
    desk.now[0] = (BASE+4)*60+7                       # past the retry window: the minute must not stall every symbol
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+4)*60_000
    assert eng.strategy.drv.next_i == BASE+5


def test_retry_verdict_holds_through_the_commit_check_at_the_window_edge(desk, monkeypatch):
    tape = DogeTape(scale=.0015)
    tape.bars[BASE+3]["l"] = 101.1 * .0015
    eng = desk.start(market=tape)
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        eng.on_bar_close()
    _, ocid = pending(eng)
    tape.bars.pop(BASE+4)
    desk.now[0] = (BASE+4)*60+6.499                   # the failing read decides "retry" just inside the window,
    drv = eng.strategy._driver(eng)
    process = drv.process
    def late(i):                                      # the commit check runs just after it closes
        done = process(i)
        desk.now[0] = (BASE+4)*60+6.501
        return done
    monkeypatch.setattr(drv, "process", late)
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000 and desk.ex.orders[ocid]["status"] == "NEW"


class StreamTape(DogeTape):
    """REST has not published the forming minutes in `unpublished`; the kline stream may have."""
    stream_open, opening = RestMarket.stream_open, RestMarket.opening

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._ws_open, self._ws_checked, self.unpublished = {}, {}, set()

    def bar(self, sym, i, forming=False):
        if forming and i in self.unpublished:
            self.calls.append(("bar", i, forming))
            return None
        return super().bar(sym, i, forming)

    def mark(self, sym, i, forming=False):
        return None if forming and i in self.unpublished else super().mark(sym, i, forming)


def kline(i, o, sym=DOGE, at=250):
    return Kline(sym, "1m", {"open_time": i*60_000, "open": o, "high": o*1.05, "low": o*.85, "close": o*.9,
                             "close_time": i*60_000 + 59_999}, False, i*60_000 + at)


def run_to_first_quote(desk, tape, events=(), base_url=MAINNET_URL):
    desk.ex.base_url = base_url
    eng = desk.start(market=tape)
    desk.ex.price[DOGE] = D(".165")
    desk.ex.books = {DOGE: {"bid": D(".16499"), "ask": D(".16501")}}
    for minute in range(1, 4):
        desk.now[0] = (BASE+minute)*60+5
        for ev in events:
            if ev.bar["open_time"] == (BASE+minute)*60_000:
                eng.on_event(ev)
        eng.on_bar_close()
    return eng


def test_stream_open_of_the_minute_quotes_like_rest_without_reading_rest(desk):
    tape = StreamTape(scale=.0015)
    tape.unpublished = {BASE+1, BASE+2, BASE+3}
    eng = run_to_first_quote(desk, tape, [kline(BASE+m, tape.bars[BASE+m]["o"]) for m in range(1, 4)])
    _, cid = pending(eng)
    order = desk.ex.orders[cid]
    assert (order["price"], order["orig_qty"]) == (D(".15150"), D("1111"))   # as the REST end-to-end test
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000
    assert not [c for c in tape.calls if c[0] == "bar" and c[2]]


def test_testnet_stream_open_is_not_used_and_the_minute_retries(desk):
    tape = StreamTape(scale=.0015)
    tape.unpublished = {BASE+1, BASE+2, BASE+3}
    eng = run_to_first_quote(desk, tape, [kline(BASE+m, tape.bars[BASE+m]["o"]) for m in range(1, 4)],
                             base_url=TESTNET_URL)
    assert eng.st["intents"] == {} and tape._ws_open == {}
    assert eng.meta["last_bar_close"] == (BASE+2)*60_000 and ("bar", BASE+3, True) in tape.calls


def test_stream_open_of_another_minute_is_not_used_and_the_minute_retries(desk):
    tape = StreamTape(scale=.0015)
    tape.bars[BASE+3]["l"] = 101.1 * .0015
    eng = run_to_first_quote(desk, tape)
    tape.unpublished = {BASE+4}
    eng.on_event(kline(BASE+3, tape.bars[BASE+4]["o"]))
    eng.on_event(kline(BASE+5, tape.bars[BASE+4]["o"]))
    desk.now[0] = (BASE+4)*60+4
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000
    assert ("bar", BASE+4, True) in tape.calls


def test_held_v_position_still_waits_for_the_rest_forming_bar_after_the_stream_open(desk):
    tape = StreamTape(scale=.0015)
    eng = run_to_first_quote(desk, tape)
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 30)
    eng.on_event(OrderUpdate(DOGE, {"c": cid, "x": "TRADE"}, eng.now_ms()))
    tape.unpublished = {BASE+4}
    desk.now[0] = (BASE+4)*60+4
    eng.on_event(kline(BASE+4, tape.bars[BASE+4]["o"]))
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+3)*60_000
    tape.unpublished = set()
    eng.on_bar_close()
    assert eng.meta["last_bar_close"] == (BASE+4)*60_000
    assert len(eng.strategy.drv.book.positions()) == 1


class Feed:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def get(self, path, params):
        self.calls.append(path)
        return self.rows


def kline_row(i, o):
    return [i*60000, str(o), str(o*1.1), str(o*.9), str(o*1.05), "5", i*60000+59999, "5.5"]


def test_rest_market_opening_prefers_the_same_minute_stream_open_then_rest():
    i = 29_000_000
    feed = Feed([kline_row(i-1, 1.0), kline_row(i, 1.1)])
    market = RestMarket(feed, clock=lambda: i*60 + 3)
    market.stream_open("DOGEUSDT", i, 1.1)
    market.stream_open("DOGEUSDT", i, 1.15)            # later updates of the same minute keep its first open
    assert market.opening("DOGEUSDT", i) == dict(t=i, o=1.1, ok=True, forming=True)
    assert not feed.calls
    assert market.opening("ETHUSDT", i)["o"] == 1.1 and feed.calls == ["/fapi/v1/klines"]
    market.stream_open("XRPUSDT", i-1, 9.9)
    assert market.opening("XRPUSDT", i)["o"] == 1.1 and len(feed.calls) == 2


@pytest.mark.parametrize("stream_first", [True, False])
def test_rest_market_keeps_the_stream_open_after_loading_the_previous_minute(stream_first):
    i = 29_000_000
    feed = Feed([kline_row(i-1, 1.0), kline_row(i, 1.0)])
    market = RestMarket(feed, clock=lambda: i*60 + 3)
    if stream_first:
        market.stream_open("DOGEUSDT", i, 1.08)
    assert market.bar("DOGEUSDT", i-1)["o"] == 1.0
    if not stream_first:
        market.stream_open("DOGEUSDT", i, 1.08)
    assert market.opening("DOGEUSDT", i)["o"] == 1.08 and feed.calls == ["/fapi/v1/klines"]


def test_rest_market_keeps_the_stream_open_after_a_mark_price_load():
    i = 29_000_000
    feed = Feed([kline_row(i-1, 1.0), kline_row(i, 1.0)])
    market = RestMarket(feed, clock=lambda: i*60 + 3)
    market.stream_open("DOGEUSDT", i, 1.08)
    assert market.mark("DOGEUSDT", i-1)["o"] == 1.0
    assert market.opening("DOGEUSDT", i)["o"] == 1.08 and feed.calls == ["/fapi/v1/markPriceKlines"]


def test_rest_market_keeps_a_minute_whose_stream_open_arrives_after_the_next_minute():
    i = 29_000_000
    feed = Feed([])
    market = RestMarket(feed, clock=lambda: i*60 + 63)
    market.stream_open("DOGEUSDT", i+1, 1.2)
    market.stream_open("DOGEUSDT", i, 1.1)
    market.stream_open("DOGEUSDT", i, 1.15)
    assert market.opening("DOGEUSDT", i)["o"] == 1.1 and market.opening("DOGEUSDT", i+1)["o"] == 1.2
    assert not feed.calls


def strategy_on(market, pct=.5):
    return BundleV5(market=market, cfg=config(pct))


def test_kline_event_stores_the_open_of_its_own_minute_even_when_it_arrives_in_the_next():
    i = 29_000_000
    feed = Feed([])
    market = RestMarket(feed, clock=lambda: i*60 + 61)
    ctx = SimpleNamespace(ex=SimpleNamespace(base_url=MAINNET_URL))
    strategy_on(market).on_event(kline(i, 1.1, at=60_500), ctx)
    assert market.opening("DOGEUSDT", i) == dict(t=i, o=1.1, ok=True, forming=True)
    assert market.opening("DOGEUSDT", i+1) is None and feed.calls == ["/fapi/v1/klines"]


@pytest.mark.parametrize("pct, base_url", [(0, MAINNET_URL), (.5, TESTNET_URL), (.5, None)])
def test_kline_event_is_ignored_when_v_is_off_or_the_stream_is_another_market(pct, base_url):
    market = RestMarket(Feed([]))
    ctx = SimpleNamespace(ex=SimpleNamespace(base_url=base_url))
    strategy_on(market, pct).on_event(kline(29_000_000, 1.1), ctx)
    assert market._ws_open == {}


def test_kline_event_is_ignored_by_a_market_without_a_stream():
    ctx = SimpleNamespace(ex=SimpleNamespace(base_url=MAINNET_URL))
    assert strategy_on(object()).on_event(kline(29_000_000, 1.1), ctx) == []


def test_rest_market_warns_once_when_the_closed_rest_open_differs_from_the_stream(caplog):
    i = 29_000_000
    now = [i*60 + 3]
    feed = Feed([kline_row(i, 1.2)])
    market = RestMarket(feed, clock=lambda: now[0])
    market.stream_open("DOGEUSDT", i, 1.2)
    market.bar("DOGEUSDT", i, forming=True)
    now[0] = i*60 + 61
    feed.rows = [kline_row(i, 1.1)]
    market.bar("DOGEUSDT", i)
    market.stream_open("DOGEUSDT", i, 1.2)
    market._load("DOGEUSDT", False, i)
    assert caplog.text.count("stream 1.2 != REST 1.1") == 1
    assert market.opening("DOGEUSDT", i)["o"] == 1.2


def test_rest_market_does_not_warn_when_the_closed_rest_open_matches_the_stream(caplog):
    i = 29_000_000
    market = RestMarket(Feed([kline_row(i, 1.2)]), clock=lambda: i*60 + 61)
    market.stream_open("DOGEUSDT", i, 1.2)
    market.bar("DOGEUSDT", i)
    assert "stream" not in caplog.text


def test_deploy_pause_withdraws_blocks_entries_and_resumes(desk, monkeypatch):
    from unittest.mock import Mock

    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    pause = eng.store.path.with_name("DEPLOY_PAUSE")
    pause.touch()
    withdraw = Mock(wraps=eng.withdraw_v_orders)
    monkeypatch.setattr(eng, "withdraw_v_orders", withdraw)
    monkeypatch.setattr(eng, "on_bar_close", lambda: eng.execute([quote(eng)]))
    desk.now[0] += 60
    eng.tick()
    withdraw.assert_called_once_with("deploy_pause")
    assert desk.ex.orders[cid]["status"] == "CANCELED"
    assert not eng.st["intents"] and not eng.entries_allowed()
    assert eng.meta["skip_log"][-1][2] == "deploy_pause"
    assert not eng.enter(DOGE, D(".005"), eng.now_ms())
    assert eng.meta["skip_log"][-1][2] == "deploy_pause"
    desk.now[0] += 60
    eng.tick()
    assert not eng.st["intents"] and not eng.st["pos"]
    pause.unlink()
    desk.now[0] += 60
    eng.tick()
    assert desk.ex.orders[pending(eng)[1]]["status"] == "NEW"
    assert [(r["text"], r["silent"]) for r in eng.tg.records if "배포 준비" in r["text"]] == [
        ("⏸ 배포 준비 · 대기 지정가 잠시 내림", True), ("▶️ 배포 준비 해제", True)]


def test_deploy_pause_protects_partial_fill_and_allows_exit(desk, tmp_path, monkeypatch):
    pause = tmp_path / "custom-pause"
    monkeypatch.setenv("LIVE_V6_PAUSE_FILE", str(pause))
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 30)
    pause.touch()
    monkeypatch.setattr(eng, "on_bar_close", lambda: None)
    eng.tick()
    assert not eng.st["intents"] and desk.ex.orders[cid]["status"] == "CANCELED"
    assert not eng.entries_allowed()
    assert desk.backend.amt(DOGE) == 30
    assert protections(desk)["STOP_MARKET"]["stop_price"] == D(".145")
    assert protections(desk)["LIMIT"]["reduce_only"]
    eng.execute([{"type": "exit", "sym": DOGE, "reason": "signal_exit"}])
    assert desk.backend.amt(DOGE) == 0


@pytest.mark.parametrize("maker", [True, False])
def test_deploy_pause_during_prearm_cleans_up_without_sending(desk, monkeypatch, maker):
    eng = desk.start()
    prearm = eng._prearm

    def pause_after_prearm(*args):
        stop = prearm(*args)
        eng.store.path.with_name("DEPLOY_PAUSE").touch()
        return stop

    monkeypatch.setattr(eng, "_prearm", pause_after_prearm)
    if maker:
        eng.execute([quote(eng)])
    else:
        eng.enter(DOGE, D(".005"), eng.now_ms())
    assert eng.meta["skip_log"][-1][2] == "deploy_pause"
    assert not eng.st["intents"] and not desk.ex.open_orders(DOGE)
    assert not any(name in ("market", "limit_postonly") for name, _ in desk.fx.calls)


def test_deploy_pause_notices_survive_restart(desk):
    eng = desk.start()
    pause = eng.store.path.with_name("DEPLOY_PAUSE")
    pause.touch()
    eng.tick()
    restored = desk.start()
    restored.tick()
    pause.unlink()
    restored.tick()
    assert [text for bot in (eng, restored) for text in bot.tg.sent if "배포 준비" in text] == [
        "⏸ 배포 준비 · 대기 지정가 잠시 내림", "▶️ 배포 준비 해제"]


def test_stale_deploy_pause_file_is_ignored_with_one_alert(tmp_path):
    import os
    from live_v6.engine import V6Engine
    f = tmp_path / "DEPLOY_PAUSE"
    f.write_text("")
    class E:
        PAUSE_MAX_S = V6Engine.PAUSE_MAX_S
        _pause_requested = V6Engine._pause_requested
        def __init__(self):
            self.pause_file, self.meta, self.alerts = str(f), {}, []
        def clock(self):
            return os.path.getmtime(f) + self.now
        def alert(self, *a):
            self.alerts.append(a)
    e = E()
    e.now = 60
    assert e._pause_requested() and not e.alerts
    e.now = 46 * 60
    assert not e._pause_requested() and not e._pause_requested()
    assert len(e.alerts) == 1
    f.unlink()
    assert not e._pause_requested()
