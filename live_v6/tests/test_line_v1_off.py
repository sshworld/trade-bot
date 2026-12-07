"""Offline differential oracles from origin/main 0334383. Line numbers refer to that revision."""
import json
import runpy
import sys
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from live_v6.events import Trade, parse_market
from live_v6.exchange import BinanceREST
from live_v6.strategies.base import Strategy
from live_v6.strategies.bundle_v5_core import H_EXIT_V2_TERMS
from . import fakes

DOGE = "DOGEUSDT"


class Bundle(Strategy):
    name = "bundle_v5"


@pytest.fixture(params=[None, "0"], ids=["unset", "zero"])
def disabled(request, monkeypatch):
    if request.param is None:
        monkeypatch.delenv("LIVE_V6_LINE_RISK_PCT", raising=False)
    else:
        monkeypatch.setenv("LIVE_V6_LINE_RISK_PCT", request.param)


@pytest.fixture
def boot(disabled, offline, monkeypatch):
    clock = SimpleNamespace(t=1_796_569_200)
    monkeypatch.setattr(fakes, "time", SimpleNamespace(time=lambda: clock.t))

    def restart(**settings):
        eng = offline.engine(strategy=Bundle(), clock=lambda: clock.t, symbols=(DOGE,),
                             take_profit=True, startup_leverage=5, manual_release_s=60, **settings)
        eng.tick()
        assert eng.started and getattr(eng, "line", None) is None and "line_v1" not in eng.st
        return eng
    return restart, clock


def enter_h(eng):
    return eng.enter(DOGE, D(".02"), eng.now_ms(), fixed={
        "qty": 100, "stop_px": ".13", "lev": 5, "h_exit": dict(H_EXIT_V2_TERMS)}, bundle_cid=f"H-{DOGE}-100")


def test_restart_lost_h_stop_alongside_manual_limit(boot, offline):
    restart, _ = boot
    eng = restart()
    assert enter_h(eng)
    # engine.py:1424-1452 persists the original H journal without a bundle_cid.
    assert "bundle_cid" not in eng.store.load()["pos"][DOGE]
    stop, = offline.stops(DOGE)
    offline.inner.cancel(DOGE, stop)
    offline.inner.limit_postonly(DOGE, "BUY", D(20), D(".10"), "manual-order")
    offline.fx.calls.clear()
    eng = restart()
    # engine.py:3430-3446 and 2137: restore the stop, then confirm its tighter replacement.
    assert offline.stops(DOGE)[0]["stop_price"] == D(".13")
    assert eng.move_stop(DOGE, D(".14")) == "ok"
    assert [o["stop_price"] for o in offline.stops(DOGE)] == [D(".14")]
    assert len([o for o in offline.inner.open_orders(DOGE) if o["type"] == "TAKE_PROFIT_MARKET"]) == 2
    assert [a[2] for m, a in offline.fx.calls if m == "stop"] == [D(".13"), D(".14")]
    assert [m for m, _ in offline.fx.calls if m in ("take_profit", "market")] == ["take_profit", "take_profit"]
    assert any("손절 주문 없음" in msg for msg in eng.tg.sent)
    assert any("예상 밖 주문 LIMIT manual-order" in msg for msg in eng.tg.sent)
    eng.emergency_flatten_all("review")
    assert offline.amt(DOGE) == 0 and DOGE not in eng.st["pos"]
    assert offline.inner.get_order(DOGE, "manual-order")["status"] == "NEW"


def test_unknown_position_has_emergency_stop_alert_and_risk(boot, offline):
    restart, _ = boot
    offline.inner.open_position_raw(DOGE, 1000)
    eng = restart()
    # engine.py:3637-3710 registers the unknown, places the 3% fallback, and logs its risk.
    u = eng.st["unknown"][DOGE]
    stop, = offline.stops(DOGE)
    assert (u["qty"], u["side"], u["stop_cid"]) == ("1000", 1, stop["client_id"])
    assert (stop["stop_price"], stop["side"], stop["close_position"]) == (D(".1455"), "SELL", True)
    assert u["risk_frac"] > 0 and eng._open_book(eng.x("positions", (DOGE,)))[0]["risk_frac"] == u["risk_frac"]
    assert sum("기록 없는 포지션 발견" in msg for msg in eng.tg.sent) == 1
    assert [m for m, _ in offline.fx.calls if m in ("stop", "market", "cancel")] == ["stop"]


def test_flat_orphan_prearm_removed_before_next_entry(boot, offline):
    restart, _ = boot
    orphan = "v6tDOGE1700000000p"
    offline.inner.stop(DOGE, "SELL", D(".01"), orphan, D(100))
    eng = restart()
    # engine.py:2411-2449 and 3488-3509 remove own reduce-only remnants on a confirmed flat row.
    assert [a[1]["client_id"] for m, a in offline.fx.calls if m == "cancel"] == [orphan]
    assert not offline.inner.open_orders(DOGE) and not eng.meta["cleanup_due"]
    assert enter_h(eng) and offline.amt(DOGE) == 100


def test_manual_tick_cleans_books_and_releases_after_restart(boot, offline):
    restart, clock = boot
    eng = restart()
    assert enter_h(eng)
    old_ids = {o["client_id"] for o in offline.inner.open_orders(DOGE)}
    offline.fx.inject("cancel", "kill_before")
    with pytest.raises(fakes.ProcessKilled):
        eng._manual_takeover(DOGE, "review")
    offline.fx.calls.clear()
    eng = restart()
    # engine.py:2557-2579 saves manual mode before cancellation. 2683-2710 retries booking
    # and cancellation on each eligible manual tick and releases after continuous flat time.
    assert eng.in_manual(DOGE) and not offline.inner.open_orders(DOGE)
    assert {a[1]["client_id"] for m, a in offline.fx.calls if m == "cancel"} == old_ids
    assert eng.meta["manual"][DOGE]["book_n"] > 0
    offline.inner.market(DOGE, "SELL", D(100), "manual-close", True)
    clock.t += 15
    eng.tick()
    assert eng.meta["manual"][DOGE]["booked"] and eng.meta["trades"][-1]["reason"] == "manual_close"
    clock.t += eng.cfg.manual_release_s
    eng.tick()
    assert not eng.in_manual(DOGE) and any("수동 모드 해제" in msg for msg in eng.tg.sent)


def test_user_reduce_only_survives_startup_and_does_not_block_entry(boot, offline):
    restart, _ = boot
    offline.inner.mt[DOGE] = "ISOLATED"
    foreign = offline.inner.stop(DOGE, "SELL", D(".01"), "web-reduce", D(1))
    eng = restart()
    # engine.py:416-425, 440-467 still configure the flat coin. 1142-1149 rejects only
    # opening orders, 2407-2420 cleans only the bot prefix, 2452-2470 alerts once.
    assert offline.inner.mt[DOGE] == "ISOLATED" and offline.inner.lev[DOGE] == 5
    assert sum("봇이 걸지 않은 주문 있음" in msg for msg in eng.tg.sent) == 1
    assert enter_h(eng) and offline.amt(DOGE) == 100
    assert foreign in offline.inner.open_orders(DOGE)
    assert all(a[1]["client_id"] != "web-reduce" for m, a in offline.fx.calls if m == "cancel")


def test_flat_with_user_order_still_attempts_margin_configuration(boot, offline):
    restart, _ = boot
    offline.inner.stop(DOGE, "SELL", D(".01"), "web-reduce", D(1))
    eng = restart()
    # engine.py:416-425 calls ensure_isolated even when the venue rejects the margin change.
    assert ("set_margin_type", (DOGE, "ISOLATED")) in offline.fx.calls
    assert any("마진 모드 ISOLATED 설정 실패" in msg for msg in eng.tg.sent)


def test_preexisting_postonly_can_be_cancelled_after_restart(boot, offline):
    restart, clock = boot
    eng = restart(entry_mode="postonly_timeout", postonly_timeout_s=10)
    assert enter_h(eng)
    ocid = next(iter(eng.st["intents"].values()))["pending"]["ocid"]
    clock.t += 11
    eng = restart(entry_mode="postonly_timeout", postonly_timeout_s=10)
    # engine.py:2003-2078 polls the persisted GTX and cancels its unfilled remainder.
    assert offline.inner.get_order(DOGE, ocid)["status"] == "CANCELED"
    assert not eng.st["intents"] and not offline.inner.open_orders(DOGE)


@pytest.mark.parametrize("extra", [{"a": None}, {"a": "bad", "E": []}, {"a": 521, "E": 10}])
def test_legacy_aggtrade(disabled, extra):
    # events.py:61-62 uses only s, p, q and T, including on the H7T subscription.
    msg = dict(e="aggTrade", s=DOGE, p=".15", q="2", T=9, **extra)
    trade = parse_market({"data": msg})
    assert trade == Trade(DOGE, D(".15"), D(2), 9)
    assert vars(trade) == dict(sym=DOGE, price=D(".15"), qty=D(2), t=9)


def test_account_ignores_incomplete_position_rows(disabled):
    ex = object.__new__(BinanceREST)
    ex._req = lambda *a, **kw: {"assets": [{"asset": "USDT", "walletBalance": "20", "availableBalance": "18"}],
                                  "positions": [{"openOrderInitialMargin": "0.00000"}, None]}
    # exchange.py:242-250 reads only the USDT asset row and falls back to walletBalance.
    assert ex.account() == dict(wallet=D(20), available=D(18), equity=D(20), margin_used=D(0))


def test_legacy_position_trade_id_and_algo_child_parsers(disabled):
    ex = object.__new__(BinanceREST)
    answers = iter([
        [dict(symbol=DOGE, positionAmt="1", entryPrice=".15", leverage="5", marginType="cross", markPrice="bad")],
        [dict(orderId=9, id=0, side="BUY", price=".15", qty="1", commission="0", time=10)],
        dict(algoStatus="FINISHED", actualOrderId=9, quantity="bad"),
        dict(status="FILLED", executedQty="1", avgPrice=".14"),
    ])
    ex._req = lambda *args, **kwargs: next(answers)
    # exchange.py:252-268, 311-317 and 399-420. Optional mark / algo fields and a missing
    # child orderId do not invalidate the original adapter's confirmed fill.
    assert ex.positions([DOGE]) == {DOGE: dict(amt=D(1), entry=D(".15"), leverage=5, margin_type="CROSSED")}
    assert ex.user_trades(DOGE, 0)[0]["trade_id"] == ""
    assert ex.algo_order(DOGE, "v6t-stop") == dict(status="FINISHED", order_id="9", executed_qty=D(1),
                                                  avg_price=D(".14"), order_status="FILLED")


def test_bundle_intents_keep_original_shape_and_cli_is_read_only(boot, offline, monkeypatch, capsys):
    from live_v6 import runner
    from live_v6.strategies.bundle_v5 import EnginePort
    restart, _ = boot
    eng = restart()
    port = EnginePort()
    candidate = SimpleNamespace(sym=DOGE)
    port.handle([dict(type="stop", cand=candidate, stop=.14), dict(type="exit", cand=candidate, reason="time")],
                42, SimpleNamespace(notes=[]))
    # bundle_v5.py:1009-1013 and __main__.py:16-28 are the original public payloads.
    assert port.take() == [dict(type="stop", sym=DOGE, stop_px=.14), dict(type="exit", sym=DOGE, reason="bundle_time")]
    offline.inner.base_url = "offline"
    before = offline.store_path.read_bytes()
    monkeypatch.setattr(runner, "build", lambda: (offline.inner, eng))
    for command, expected in (("status", dict(halted=None, positions={}, skips={})),
                              ("check", dict(network="offline", wallet="1000", available="1000", positions={DOGE: "0"}))):
        monkeypatch.setattr(sys, "argv", ["live_v6", command])
        runpy.run_module("live_v6.__main__", run_name="__main__")
        assert json.loads(capsys.readouterr().out) == expected
        assert offline.store_path.read_bytes() == before
