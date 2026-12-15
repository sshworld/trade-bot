"""Order timing and Telegram delivery using an in-memory venue and a local HTTP sender."""
import logging
import time
from types import SimpleNamespace

import pytest

from live_v6.notify import Notifier
from live_v6.strategies.bundle_v5 import BundleV5, Market

from .conftest import Backend
from .fakes import FakeExchange
from .test_avwap_v import BASE, config
from .test_avwap_v_orders import DOGE, desk, pending, quote
from .test_notify import Clock, MockPost
from .test_telegram_redesign import payloads, sender


@pytest.mark.parametrize("cold_start", [False, True])
def test_slow_post_places_same_quotes_in_same_minute_as_instant_post(tmp_path, cold_start):
    def run(label, slow):
        clock = Clock(BASE * 60 + 58)
        backend = Backend("offline", FakeExchange(), tmp=tmp_path / label)
        cfg = config()
        cfg.v_dedicated_account = True
        eng = backend.engine(clock=clock, strategy=BundleV5(market=Market(), cfg=cfg), take_profit=True)
        if not cold_start:
            eng.startup()
        intents = [quote(eng), quote(eng, sym="SOLUSDT", entry=149., sl=145., tp=159., atr=15., qty=1.25)]
        events = []
        def post(url, data, timeout):
            events.append(data["text"].split()[0])
            if slow:
                time.sleep(0.005)
                clock.t += 5  # advance the exchange clock across the minute boundary on the first POST
        eng.tg = Notifier("test", "local", post=post, mode="live")
        eng.on_bar_close = lambda: eng.execute(intents, BASE * 60_000)
        eng.bar_guard = lambda: events.append("guard")
        eng.tick()  # a heartbeat is also due before on_bar_close
        expected = ["guard", "▶️", "💓", "📌", "📌"] if cold_start else ["guard", "💓", "📌", "📌"]
        assert events == expected
        return [(o["symbol"], o["client_id"], o["price"], o["orig_qty"]) for o in backend.inner.orders.values()
                if o.get("time_in_force") == "GTX"]

    instant = run("instant", False)
    assert [o[0] for o in instant] == [DOGE, "SOLUSDT"]
    assert run("slow", True) == instant


def test_flush_exception_is_isolated_after_last_guard_and_deadman(desk, monkeypatch, caplog):
    eng = desk.start()
    events = []
    monkeypatch.setattr(eng, "reports", lambda: events.append("reports"))
    monkeypatch.setattr(eng, "on_bar_close", lambda: events.append("decision"))
    monkeypatch.setattr(eng, "bar_guard", lambda: events.append("guard"))
    eng.deadman = SimpleNamespace(maybe_ping=lambda ok: events.append("deadman"))
    def broken_flush():
        events.append("flush")
        raise RuntimeError("delivery unavailable")
    monkeypatch.setattr(eng.v_notices, "flush", broken_flush)
    eng.tick()
    assert events == ["reports", "decision", "guard", "deadman", "flush"]
    assert "delivery failed after tick" in caplog.text


def test_placement_has_no_save_or_send_and_stopless_ack_is_cancelled(desk, monkeypatch):
    eng = desk.start()
    post = sender(eng)
    def lose_stop(send, sym, *args):
        order = send(sym, *args)
        stop, = desk.backend.stops(sym)
        desk.ex.cancel(sym, stop)
        return order
    desk.fx.inject("limit_postonly", lose_stop)
    eng.execute([quote(eng)])
    eng.v_notices.flush()
    assert not eng.st["intents"] and not desk.ex.open_orders(DOGE) and not payloads(post, "📌")

    desk.now[0] += 60
    original = eng.v_notices.placed
    def placed(it):
        with monkeypatch.context() as m:
            m.setattr(eng, "save", lambda: pytest.fail("placement added a state save"))
            original(it)
    monkeypatch.setattr(eng.v_notices, "placed", placed)
    eng.execute([quote(eng)])
    eng.save()
    assert not post.calls and eng.store.load()["meta"]["v_notice"][f"{DOGE}:{BASE-2}"]["state"] == "open"
    eng.v_notices.flush()
    assert len(payloads(post, "📌")) == 1


@pytest.mark.parametrize(("stage", "reason"), [("engine_skip", "margin"), ("book_skip", "min_order"),
                                                ("engine_skip", "filter_read_failed"), ("book_skip", "new_engine_skip")])
def test_nonterminal_skip_keeps_placement_pair_open(desk, stage, reason):
    eng = desk.start()
    post = sender(eng)
    eng.execute([quote(eng)])
    desk.now[0] += 60
    minute = eng.now_ms() // 60_000
    check = dict(comp="V", sym=DOGE, side=1, confirmed=BASE-2, signal=True, why="")
    eng.bundle_decision("minute_complete", minute=minute, checks=[check])
    eng.bundle_decision(stage, minute=minute, cid=f"V-{DOGE}-{minute}", component="V", sym=DOGE, reason=reason)
    eng.execute([], minute * 60_000)
    assert not eng.st["intents"]
    eng.v_notices.flush()
    assert not payloads(post, "📭")
    desk.now[0] += 60
    eng.bundle_decision("minute_complete", minute=minute+1, checks=[dict(check, signal=False, why=reason)])
    desk.now[0] += 60
    eng.strategy.drv.notes.append(dict(check, i=minute+2))  # the driver's candidate for the re-placement
    eng.execute([quote(eng)])
    eng.v_notices.flush()
    assert len(payloads(post, "📌")) == 1 and not payloads(post, "📭")


@pytest.mark.parametrize("status", ["EXPIRED", "EXPIRED_IN_MATCH", "CANCELED"])
def test_venue_terminal_zero_ends_setup_and_allows_later_placement(desk, status):
    eng = desk.start()
    post = sender(eng)
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.orders[cid]["status"] = status
    eng.poll_postonly()
    eng.v_notices.flush()
    ended, = payloads(post, "📭")
    assert "체결 없이 만료" in ended["text"] and not eng.st["intents"]
    assert eng.meta["v_notice"][f"{DOGE}:{BASE-2}"]["state"] == "ended"
    desk.now[0] += 30 * 60
    eng.execute([quote(eng)])
    eng.v_notices.flush()
    assert len(payloads(post, "📌")) == 2 and len(payloads(post, "📭")) == 1


@pytest.mark.parametrize("succeeds", [True, False])
def test_notice_retries_on_separate_flushes_and_logs_final_failure(desk, succeeds, caplog):
    eng = desk.start()
    post = sender(eng)
    post.fail = True
    eng.execute([quote(eng)])
    eng.v_notices.flush()
    eng.poll_postonly()  # a second observation of the same order cannot enqueue another pin
    eng.save()
    assert eng.tg.failed == 1 and len(eng.v_notices.outbox) == 1
    eng.v_notices.flush()
    assert eng.tg.failed == 2 and len(eng.v_notices.outbox) == 1
    post.fail = not succeeds
    with caplog.at_level(logging.ERROR, logger="live_v6.v_notice"):
        eng.v_notices.flush()
        eng.v_notices.flush()
    assert not eng.v_notices.outbox and len(eng.tg.records) == 3
    assert len(payloads(post, "📌")) == int(succeeds)
    assert ("3 failed attempts" in caplog.text) == (not succeeds)


def test_failed_start_preserves_last_announced_sizing_through_restart(desk):
    desk.start(pct=3)
    def restart(pct, fail):
        eng = desk.backend.engine(strategy=BundleV5(market=Market(), cfg=config(pct)), clock=lambda: desk.now[0])
        eng.tg = Notifier("test", "local", post=MockPost(fail=fail), mode="live")
        eng.startup()
        assert eng.started
        return eng
    failed = restart(4, True)
    assert failed.tg.failed == 1 and "V 위험 3% → 4%" in failed.tg.sent[-1]
    failed.save()
    announced = restart(5, False)
    assert len(announced.tg.sent) == 1 and "V 위험 3% → 5%" in announced.tg.sent[0]
    assert "설정 변경" not in restart(5, False).tg.sent[0]


def test_sparse_skip_observations_leave_current_driver_decision_intact(desk):
    eng = desk.start()
    note = dict(comp="V", sym=DOGE, why="crossing", side=1, confirmed=BASE-2)
    eng.bundle_decision("minute_complete", minute=BASE, checks=[note])
    for fields in ({"sym": DOGE}, {"reason": "margin"}, {}):
        eng.bundle_decision("engine_skip", minute=BASE, cid="V-test", **fields)
        eng.bundle_decision("book_skip", minute=BASE, component="V", **fields)
    assert eng.v_notices.signals[DOGE]["why"] == "crossing" and "skip" not in eng.v_notices.signals[DOGE]


def test_deploy_import_check_sees_bar_close_in_tick():
    import inspect
    from live_v6 import engine as e
    assert 'self.on_bar_close()' in inspect.getsource(e.V6Engine.tick)   # ci_deploy.sh refuses the deploy otherwise
