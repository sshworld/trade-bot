"""Telegram payloads and read-only views, using only a local sender and the exchange fixture."""
from datetime import datetime
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from live_v6 import runner, tgcmd, tgtext
from live_v6.events import Mark, OrderUpdate
from live_v6.exchange import BinanceREST, ExchangeUnavailable
from live_v6.notify import Notifier, NullNotifier
from live_v6.strategies.bundle_v5 import BundleV5, Market
from live_v6.strategies.bundle_v5_avwap import EXIT_POLICY, HOLD

from .test_avwap_v import BASE, config
from .test_avwap_v_orders import DOGE, desk, pending, quote
from .test_live_log import attach, lines
from .test_notify import Clock, MockPost, eng_with


def ms(local):
    return int(datetime.fromisoformat(local).replace(tzinfo=tgtext.KST).timestamp() * 1000)


def row(local, sym, net, r, side=1):
    return dict(closed_ms=ms(local), sym=sym + "USDT", reason="bundle_time", net=net, R=r, side=side)


def sender(eng):
    post = MockPost()
    eng.tg = Notifier("test-only", "local-chat", post=post, mode="live")
    return post


def payloads(post, icon):
    return [data for _, data in post.calls if data["text"].startswith(icon)]


def test_heartbeat_status_and_equity_fallback():
    now = ms("2026-12-15 13:00")
    post = MockPost()
    eng, _ = eng_with(post, Clock(now / 1000))
    eng.meta.update(wallet="90.66", equity="91.10", settled_day="2026-12-15", day_start_wallet="91.63",
                    trades=[row("2026-12-14 23:59", "ETH", "-0.98", "-1.09")])
    eng.st["pos"][DOGE] = dict(qty="433", entry_px="0.04755", stop_px="0.04547", side=1,
                                entry_fill_ms=now - 3600_000, h_exit=dict(name=EXIT_POLICY, tp_px="0.05071"))
    eng.on_event(Mark(DOGE, D("0.04790"), now))
    eng.reports()
    hb, = payloads(post, "💓")
    assert hb["disable_notification"] == "true"
    assert hb["text"].startswith("💓 4시간 상태 · 12-15 13:00 KST")
    eng.strategy.decision_interval_ms = 60_000
    eng.meta["last_bar_close"] = now
    eng.blocks["market_data_stale"] = "internal detail"
    status = tgcmd.reply_for(eng, "/status")
    for msg in (hb["text"], status):
        assert "평가 91.10 USDT (지갑 90.66 · 미실현 +0.44)" in msg
        assert "오늘 +0.00 USDT (0건) · 이번 주 -0.98 USDT (1건) · 이번 달 -0.98 USDT (1건)" in msg
        assert "DOGE 롱 433 @ 0.04755 · 현재 0.04790 (미실현 +0.15 USDT, +0.17R)" in msg
        assert "지갑 변화 -0.97 USDT (00시 이후, 수수료·펀딩 포함)" in msg
    assert "기한까지 71시간" in status and "마지막 판단 12-15 13:00 KST (1분마다)" in status
    assert "손절 0.04547 (현재가 대비 -5.1%)" in status and "익절 0.05071 (현재가 대비 +5.9%)" in status
    assert "시장 데이터 지연" in status and "market_data_stale" not in status and "돌파까지" not in status
    del eng.meta["equity"]
    assert tgcmd.reply_for(eng, "/pnl").splitlines()[1] == "평가 90.81 USDT (지갑 90.66 · 미실현 +0.15)"
    eng.meta["equity"] = 0
    assert "평가 0.00 USDT (지갑 90.66 · 미실현 -90.66)" in tgcmd.reply_for(eng, "/today")


def test_settlement_uses_kst_day_week_month_and_groups_skips_by_price():
    now = ms("2026-12-15 00:00")
    post = MockPost()
    eng, _ = eng_with(post, Clock(now / 1000))
    historic = row("2026-12-14 23:59:59", "XRP", "+0.20", ".22")
    del historic["side"]
    historic.update(entry_px=".150", init_stop_px=".145")
    eng.meta.update(wallet="91.63", equity="91.63", day_start_wallet="90.23", settled_day="2026-12-14", trades=[
        row("2026-11-30 23:59:59", "BTC", "+10", "9"), row("2026-12-01 00:00", "SOL", "+2", "2.1", -1),
        row("2026-12-13 23:59:59", "DOGE", "-1.01", "-1"), row("2026-12-14 00:00", "ETH", "1.19", "1.36"),
        historic, row("2026-12-15 00:00", "BTC", "-.98", "-1.09", -1)])
    eng.meta["skip_log"] = [
        [ms("2026-12-14 15:40"), "SOLUSDT", "postonly_rejected", "41 @ 58.750: BUY GTX"],
        [ms("2026-12-14 09:12"), "SOLUSDT", "postonly_rejected", "43 @ 58.750: BUY GTX"],
        [ms("2026-12-14 10:00"), "SOLUSDT", "postonly_rejected", "43 @ 58.83: BUY GTX"],
        [now, "BTCUSDT", "quote_withdrawn", ""],
        *[[ms("2026-12-14 16:00"), s, "margin", ""] for s in ("A", "B", "C", "D", "E")]]
    eng.reports()
    data, = payloads(post, "📊")
    msg = data["text"]
    assert "disable_notification" not in data
    assert "시작 대비" not in msg and "postonly_rejected" not in msg
    assert "지갑 변화 +1.40 USDT" in msg and "거래 순손익 +1.39 USDT" in msg
    assert "ETH 롱 보유 기한 만료 +1.19 USDT (+1.36R)" in msg and "XRP 롱 보유 기한 만료" in msg
    assert "이번 주 +1.39 USDT (2건)" in msg and "이번 달 +2.38 USDT (4건, 이익 3 / 손실 1, 승률 75%, 평균 +0.67R)" in msg
    assert "SOL 롱 58.750 — 현재가가 지정가보다 낮아 대기 주문 불가 · 09:12~15:40 · 2회" in msg
    assert "SOL 롱 58.83" in msg and "외 2건" in msg and "BTC" not in msg
    pnl = tgcmd.reply_for(eng, "/pnl")
    assert "이번 주 +0.41 USDT (3건" in pnl and "이번 달 +1.40 USDT (5건" in pnl
    assert "12-15 -0.98 USDT (1건)" in pnl and "12-09 +0.00 USDT (0건)" in pnl
    assert len(pnl.split("최근 7일\n")[1].splitlines()) == 7
    today = tgcmd.reply_for(eng, "/today")
    assert "진행 중" in today and "거래 순손익 -0.98 USDT" in today and "지갑 변화 +0.00 USDT" in today


def test_recent_ten_and_read_only_commands_with_empty_meta(desk):
    eng = desk.start()
    eng.meta.clear()
    before = len(desk.fx.calls)
    for cmd in (*tgcmd.COMMANDS, "/more"):
        msg = tgcmd.reply_for(eng, cmd)
        assert any("가" <= c <= "힣" for c in msg) and "실패" not in msg
    assert eng.meta == {} and len(desk.fx.calls) == before
    assert tgcmd.reply_for(eng, "/help") == tgcmd.reply_for(eng, "/more@TradeBot")
    assert all(cmd in tgcmd.more_text() for cmd in tgcmd.COMMANDS)
    eng.meta["trades"] = [row(f"2026-12-{day:02d} 07:33", "DOGE", "-.98", "-1.09") | {"reason": "stop_loss"}
                          for day in reversed(range(1, 16))]
    msg = tgcmd.reply_for(eng, "/trades")
    assert "12-15 07:33 DOGE 롱 손절 -0.98 USDT (-1.09R)" in msg and msg.count("손절") == 10
    assert "12-05" not in msg and "합계 -9.80 USDT (10건)" in msg


def test_final_fill_precedes_booking_across_kst_day_week_month(desk):
    eng = desk.start()
    desk.now[0] = ms("2026-06-01 00:00:03") / 1000
    trade = row("2026-06-01 00:00:02", "DOGE", "5", "1")
    trade["exit_legs"] = [{"time": ms("2026-05-31 23:59:59")}, {"time": ms("2026-05-30 12:00")}]
    legacy = row("2026-06-01 00:00:01", "SOL", "-2", "-.5")
    eng.meta["trades"] = [legacy, trade]
    may = eng.daily_summary("2026-05-31")
    assert "청산 1건" in may and "DOGE 롱" in may and "이번 달 +5.00 USDT (1건" in may
    june = tgcmd.reply_for(eng, "/pnl")
    for period in ("오늘", "이번 주", "이번 달", "06-01"):
        assert f"{period} -2.00 USDT (1건" in june
    assert "05-31 +5.00 USDT (1건)" in june
    trades = tgcmd.reply_for(eng, "/trades")
    assert trades.index("06-01 00:00 SOL") < trades.index("05-31 23:59 DOGE")
    assert trade["closed_ms"] == ms("2026-06-01 00:00:02")


@pytest.mark.parametrize("missing_equity", [True, False])
def test_unrealized_uses_newest_observed_mark_and_requires_marks_for_all_positions(desk, missing_equity):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 100)
    eng.poll_postonly()
    stream_ms = eng.now_ms()
    eng.on_event(Mark(DOGE, D(".157"), stream_ms))
    desk.now[0] += 2
    desk.ex.price[DOGE] = D(".151")
    eng.reconcile()
    eng.meta["wallet"] = "100"
    if missing_equity:
        eng.meta.pop("equity")
    else:
        eng.meta["equity"] = "100"
    def assert_mark(px, upnl):
        expected = f"평가 {100 + upnl:.2f} USDT (지갑 100.00 · 미실현 {upnl:+.2f})"
        status = tgcmd.reply_for(eng, "/status")
        assert expected in status and f"현재 {px} (미실현 {upnl:+.2f} USDT" in status
        assert all(expected in tgcmd.reply_for(eng, cmd) for cmd in ("/today", "/pnl", "/trades"))
        assert expected in tgtext.heartbeat(eng)
    assert_mark("0.151", D(".20"))
    eng.on_event(Mark(DOGE, D(".155"), eng.now_ms() + 1))
    eng.on_event(Mark(DOGE, D(".156"), stream_ms))  # a delayed packet cannot overwrite the newest display price
    assert_mark("0.155", D(".60"))
    # A REST response can also arrive late. Use the same raw response shape and adapter as the venue.
    rest = object.__new__(BinanceREST)
    rest._req = lambda *a, **kw: [dict(symbol=DOGE, markPrice=".152", time=stream_ms)]
    def delayed_rest():
        result = rest.mark_prices()
        desk.ex.mark_price_times = rest.mark_price_times
        return result
    desk.ex.mark_prices = delayed_rest
    desk.now[0] += 1
    eng.x("mark_prices")
    assert_mark("0.155", D(".60"))
    eng.st["unknown"]["OTHERUSDT"] = dict(amt="-2", entry_px="10")
    assert "미실현 확인 불가" in tgcmd.reply_for(eng, "/pnl")
    eng.on_event(Mark("OTHERUSDT", D(9), eng.now_ms()))
    assert "평가 102.60 USDT (지갑 100.00 · 미실현 +2.60)" in tgcmd.reply_for(eng, "/pnl")


def test_failed_booking_account_read_omits_balance_and_preserves_trading_state(monkeypatch):
    post = MockPost()
    eng, _ = eng_with(post)
    assert eng.enter(DOGE, D(".0045"), eng.now_ms())
    eng.ex.set_price(DOGE, ".16")
    reads = []
    def unavailable():
        reads.append(True)
        raise ExchangeUnavailable("account unavailable")
    monkeypatch.setattr(eng.ex, "account", unavailable)
    assert eng.close(DOGE, "bundle_time")
    closed, = payloads(post, "🔵")
    assert reads == [] and "지갑" not in closed["text"] and "미실현" not in closed["text"]   # no REST read at booking
    assert "보유 기한 만료" in closed["text"] and len(eng.meta["trades"]) == 1 and eng.entries_allowed()


def test_owned_fill_distances_and_booking_wallet_without_withdrawal(desk, tmp_path):
    desk.ex.wallet = D("90.66")
    desk.ex.price[DOGE] = D(".04900")
    eng = desk.start(pct=4)
    attach(eng, tmp_path)
    post = sender(eng)
    eng.execute([quote(eng, entry=.04755, sl=.04547, tp=.05071)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 433)
    eng.poll_postonly()
    eng.v_notices.flush()
    data, = payloads(post, "🟢")
    j = eng.st["pos"][DOGE]
    assert "disable_notification" not in data
    assert f"🟢 진입 DOGE 롱 · 433 @ {j['entry_px']} (V 지정가)" in data["text"]
    assert "손절 0.04547 (-4.4%, -0.90 USDT = 1.00R)" in data["text"]
    assert "익절 0.05071 (+6.6%, +1.37 USDT = 1.52R)" in data["text"]
    assert f"위험 지갑의 1.0% · 보유 기한 {tgtext.stamp(j['entry_fill_ms'] + HOLD * 60_000)} KST" in data["text"]
    assert not payloads(post, "📭")
    desk.now[0] += HOLD * 60
    eng.reconcile()
    closed, = payloads(post, "🔵")
    rec = eng.meta["trades"][-1]
    w = desk.ex.wallet
    assert D(eng.meta["wallet"]) != w
    assert rec["reason"] == rec["outcome"] == lines(tmp_path, "trades")[-1]["outcome"] == "bundle_time"
    assert "보유 기한 만료 · 72시간 보유" in closed["text"] and rec["reason"] not in closed["text"]
    assert "지갑" not in closed["text"] and f"순손익 {D(rec['net']):+.2f} USDT" in closed["text"]
    for command in ("/today", "/trades"):
        assert "보유 기한 만료" in tgcmd.reply_for(eng, command) and "bundle_time" not in tgcmd.reply_for(eng, command)
    assert f"순손익 {D(rec['net']):+.2f} USDT ({D(rec['R']):+.2f}R)" in closed["text"]
    assert "disable_notification" not in closed and not payloads(post, "📭")


def test_later_partial_fill_reports_updated_total_average_and_risk_once(desk):
    eng = desk.start()
    post = sender(eng)
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 700)
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    eng.poll_postonly()
    eng.v_notices.flush()
    initial, = payloads(post, "🟢")
    assert "700 @ 0.149" in initial["text"] and "-2.80 USDT = 1.00R" in initial["text"]
    for cmd in ("/status", "/signals"):
        assert "부분 체결 700/1250" in tgcmd.reply_for(eng, cmd)
    desk.now[0] += 5
    filled_ms = eng.now_ms()
    order = desk.ex.orders[cid]
    order["price"] = D(".148")  # the remaining execution gets price improvement
    desk.ex.fill_limit(cid, 300)
    order["price"] = D(".149")  # the original limit stays the same
    desk.now[0] += 2
    eng.poll_postonly()
    eng.reconcile()
    eng.v_notices.flush()
    extra, = payloads(post, "🟢 추가 체결")
    assert "총 1000 @ 평균 0.1487" in extra["text"]
    assert "-3.70 USDT = 1.00R" in extra["text"] and "위험 지갑의 0.4%" in extra["text"]
    assert "disable_notification" not in extra and len(payloads(post, "🟢")) == 2
    record, = [r for r in eng.tg.records if r["text"] == extra["text"]]
    assert datetime.fromisoformat(record["event_ts"]).timestamp() == filled_ms / 1000
    restored = desk.start()
    restored_post = sender(restored)
    restored.reconcile()
    restored.v_notices.flush()
    assert not payloads(restored_post, "🟢")


@pytest.mark.parametrize("qty", [7, 1250])
def test_entry_awaiting_fill_ledger_is_not_a_resting_limit(desk, qty):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, qty)
    desk.fx.inject("user_trades", lambda *a, **kw: [], times=10)
    eng.poll_postonly()
    assert eng.st["intents"] and not eng.st["pos"]
    assert "대기 지정가 없음" in tgcmd.reply_for(eng, "/status")
    assert "DOGE · 대기 지정가" not in tgcmd.reply_for(eng, "/signals")
    assert "대기 지정가 1개" not in tgtext.heartbeat(eng)


def test_stream_fill_invalidates_previous_partial_while_rest_is_unavailable(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 7)
    desk.fx.inject("cancel", "unavailable", match=lambda s, o: o["client_id"] == cid)
    eng.poll_postonly()
    assert "부분 체결 7/1250" in tgcmd.reply_for(eng, "/status")
    desk.ex.clock, desk.ex.ban_until = eng.clock, eng.clock() + 60
    desk.ex.fill_limit(cid, 1243)
    eng.on_event(OrderUpdate(DOGE, {"c": cid, "x": "TRADE"}, eng.now_ms()))
    assert "대기 지정가 없음" in tgcmd.reply_for(eng, "/status")


def test_tp_plan_subtracts_current_order_executions(desk):
    eng = desk.start()
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 100)
    eng.poll_postonly()
    tp, = [o for o in desk.ex.open_orders(DOGE) if o["type"] == "LIMIT"]
    desk.ex.fill_limit(tp["client_id"], 40)
    eng.reconcile()
    msg = tgcmd.reply_for(eng, "/status")
    assert "1차 익절 60 @ 0.159" in msg and "불일치" not in msg
    eng.protection_snapshot[DOGE]["legs"]["t1"]["qty"] = "59"
    assert "계획 60 @ 0.159 · 불일치" in tgcmd.reply_for(eng, "/status")


def test_limits_pair_once_across_renewal_reprice_and_cooldown(desk):
    eng = desk.start()
    post = sender(eng)
    for px in (.149, .149, .148):
        eng.execute([quote(eng, entry=px)])
        desk.now[0] += 60
    eng.v_notices.flush()
    pin, = payloads(post, "📌")
    assert "지정가 대기 DOGE 롱 @ 0.149" in pin["text"] and "현재 0.15, -0.7%" in pin["text"]
    assert "손절 0.145" in pin["text"] and "+6.7%, 2.50R" in pin["text"] and "위험 지갑의 0.5%" in pin["text"]
    assert not payloads(post, "📭")
    eng.execute([], eng.now_ms() // 60_000 * 60_000)
    eng.v_notices.flush()
    out, = payloads(post, "📭")
    assert "DOGE 롱 @ 0.148" in out["text"] and "진입 신호 종료" in out["text"]
    assert pin["disable_notification"] == out["disable_notification"] == "true"
    eng.execute([quote(eng)])
    eng.withdraw_v_orders("first_touch")
    eng.v_notices.flush()
    assert len(payloads(post, "📌")) == len(payloads(post, "📭")) == 1
    desk.now[0] += 30 * 60
    eng.execute([quote(eng)])
    eng.v_notices.flush()
    assert len(payloads(post, "📌")) == 2
    eng.shutdown_v_orders()
    eng.v_notices.flush()
    assert len(payloads(post, "📭")) == 1


@pytest.mark.parametrize("reason", ["daily_halt", "peak_dd", "out_of_range", "quote_expired", "first_touch"])
def test_terminal_withdrawal_after_ack_only(desk, reason):
    eng = desk.start()
    sender(eng)
    eng.execute([quote(eng)])
    if reason in ("daily_halt", "peak_dd"):
        eng.meta[reason] = {"active": True}
    eng.withdraw_v_orders(reason)
    eng.v_notices.flush()
    outs = [r for r in eng.tg.records if r["type"] == "limit_withdrawn"]
    assert len(outs) == 1 and outs[0]["silent"] and tgtext.SKIP_KO[reason] in outs[0]["text"]


def test_cancel_racing_fill_sends_only_entry(desk):
    eng = desk.start()
    sender(eng)
    eng.execute([quote(eng)])
    _, cid = pending(eng)

    def fill_then_cancel(cancel, sym, order):
        desk.ex.fill_limit(cid, 7)
        return cancel(sym, order)

    desk.fx.inject("cancel", fill_then_cancel, match=lambda s, order: order["client_id"] == cid)
    eng.withdraw_v_orders("quote_withdrawn")
    eng.v_notices.flush()
    assert any(m.startswith("🟢") for m in eng.tg.sent)
    assert not any(m.startswith("📭") for m in eng.tg.sent)


def test_restart_merges_real_diff_and_ignores_only_the_legacy_label(desk):
    eng = desk.start(pct=3)
    st = eng.st["strategy"]["drv"]
    st["sizing"] = st["sizing"].replace("V 위험 3%", "V 평균 단가선 3.0%")
    eng.save()

    def restart(pct):
        strat = BundleV5(market=Market(), cfg=config(pct))
        restored = desk.backend.engine(strategy=strat, clock=lambda: desk.now[0])
        post = sender(restored)
        restored.startup()
        return [d["text"] for _, d in post.calls]

    start = "▶️ 봇 시작 · 메인넷 · 포지션 0개 · 대기 지정가 0개 · 진입 가능"
    assert restart(3) == [start]
    assert restart(4) == [start + "\n설정 변경: V 위험 3% → 4%"]
    assert restart(4) == [start]


def test_crossing_requires_consecutive_committed_minutes_and_survives_restart(desk, monkeypatch):
    eng = desk.start()
    post = sender(eng)
    d = eng.strategy._driver(eng)
    conf = BASE - 2
    monkeypatch.setattr(d.v.market, "bar", lambda *a, **k: {"o": .14})
    def signal(sym, i, filled):
        if sym != DOGE:
            return None, ""
        return {"sd": 1, "e": .149, "info": {"confirmed": conf}}, ""
    monkeypatch.setattr(d.v, "signal", signal)
    writes = []
    commit = eng.save
    monkeypatch.setattr(eng, "save", lambda: writes.append(1))

    def observe(i):
        desk.now[0] = i * 60 + 5
        assert d.signals(i) == []
        d.port.handle([], i, d)
        commit()  # the normal committed-minute checkpoint
        eng.v_notices.flush()

    for i in range(BASE, BASE + 29):
        observe(i)
    observe(i)  # retry of the same minute
    assert not payloads(post, "⏸")
    for i in range(BASE + 30, BASE + 59):  # a missing decision breaks the streak
        observe(i)
    assert not payloads(post, "⏸")
    observe(BASE + 59)
    observe(BASE + 60)
    (pause,) = payloads(post, "⏸")
    assert pause["disable_notification"] == "true"
    assert "DOGE 롱 신호 대기" in pause["text"] and "선 0.149가 현재가 0.14보다 높아" in pause["text"]
    assert "신호 대기(걸 수 없음:" in tgcmd.reply_for(eng, "/signals")
    assert writes == []
    restored = desk.start()
    sender(restored)
    for i in range(BASE + 61, BASE + 95):
        desk.now[0] = i * 60 + 5
        restored.bundle_decision("minute_complete", minute=i, checks=[dict(
            comp="V", sym=DOGE, why="crossing", side=1, confirmed=conf, entry=.149, current=.14)])
        restored.save()
        restored.v_notices.flush()
    assert not any(m.startswith("⏸") for m in restored.tg.sent)
    for n in range(60):
        restored.bundle_decision("minute_complete", minute=i+n, checks=[dict(
            comp="V", sym=DOGE, why="", side=1, confirmed=i+n-1)])
    assert len(restored.meta["v_notice"]) == 50


@pytest.mark.parametrize(("trend", "pivot", "target"), [(1, 110, 90), (-1, 90, 110)])
def test_signals_distance_uses_closed_candle_without_market_calls(desk, trend, pivot, target):
    eng = desk.start()
    d = eng.strategy._driver(eng)
    eng.marks[DOGE] = D("75")
    eng.meta["v_filled"] = {DOGE: BASE-2}
    leg = "high" if trend > 0 else "low"
    d.v.states[DOGE] = dict(next=BASE, swing=dict(trend=trend, confirmed=BASE-2, **{leg: {"pivot": pivot}}))
    d.v.last_close[DOGE] = BASE-1, 100
    d.v.daily[DOGE] = BASE, {BASE: 10}
    eng.bundle_decision("minute_complete", minute=BASE, enabled=["V"], checks=[])
    before = len(desk.fx.calls)
    msg = tgcmd.reply_for(eng, "/signals")
    assert f"DOGE · 선 사용 완료 · 다음 꺾임 확정까지 약 {abs(target-100):.1f}%" in msg
    assert len(msg.splitlines()) == len(eng.cfg.symbols) + 1 and len(desk.fx.calls) == before
    desk.now[0] += 5 * 60
    assert "DOGE · 데이터 대기" in tgcmd.reply_for(eng, "/signals")  # both caches still agree with each other
    current = eng.now_ms() // 60_000
    d.v.states[DOGE]["next"] = current
    d.v.last_close[DOGE] = (current-1, 100)
    assert "DOGE · 데이터 대기" in tgcmd.reply_for(eng, "/signals")  # no committed decision for this minute
    eng.bundle_decision("minute_complete", minute=current, checks=[dict(comp="V", sym=DOGE, why="data_not_ready")])
    waiting = tgcmd.reply_for(eng, "/signals")
    assert "DOGE · 데이터 대기" in waiting and "꺾임 확정까지" not in waiting
    eng.strategy._driver = lambda ctx: 1/0
    assert "DOGE · 확인 실패" in tgcmd.reply_for(eng, "/signals")


def test_shutdown_payload_is_silent_with_all_runner_io_mocked(desk, monkeypatch):
    eng = desk.start()
    post = sender(eng)
    monkeypatch.delenv("LIVE_V6_PAPER", raising=False)
    monkeypatch.setenv("LIVE_V6_STALL_METER", "0")
    monkeypatch.setattr(runner, "build", lambda network: (SimpleNamespace(base_url=runner.TESTNET_URL), eng))
    monkeypatch.setattr(runner, "setup_logging", lambda: None)
    stream = SimpleNamespace(name_="mock", start=lambda: None, stop=lambda: None)
    monkeypatch.setattr(runner, "MarketStream", lambda *a, **kw: stream)
    monkeypatch.setattr(runner, "UserStream", lambda *a, **kw: stream)
    monkeypatch.setattr(runner.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runner, "serve", lambda *args, **kw: None)
    runner.run("testnet")
    stop, = payloads(post, "⏹")
    assert stop["disable_notification"] == "true"
    eng.startup()
    start, = payloads(post, "▶️")
    assert [data for _, data in post.calls] == [stop, start] and "disable_notification" not in start
    null = NullNotifier()
    null.send(stop["text"], silent=True)
    assert null.records[-1]["silent"] is True and not null.records[-1]["sent"]


def test_crossing_between_resting_orders_notifies_only_on_terminal_signal(desk):
    eng = desk.start()
    sender(eng)
    eng.execute([quote(eng)])
    assert "DOGE · 대기 지정가 @ 0.149" in tgcmd.reply_for(eng, "/signals")
    desk.now[0] += 60
    minute = eng.now_ms() // 60_000
    eng.bundle_decision("minute_complete", minute=minute, checks=[
        dict(comp="V", sym=DOGE, confirmed=BASE-2, side=1, why="crossing", entry=.149, current=.14)])
    eng.execute([], minute * 60_000)
    eng.v_notices.flush()
    assert not eng.st["intents"]
    assert not any(m.startswith("📭") for m in eng.tg.sent)
    desk.now[0] += 60
    eng.bundle_decision("minute_complete", minute=minute+1, checks=[dict(comp="V", sym=DOGE, why="out_of_range")])
    eng.save()
    eng.v_notices.flush()
    msg, = [m for m in eng.tg.sent if m.startswith("📭")]
    assert "DOGE 롱 @ 0.149" in msg and "진입 대기 범위 밖" in msg


def test_replaced_confirmation_gets_its_own_pair(desk):
    eng = desk.start()
    sender(eng)
    eng.execute([quote(eng)])
    desk.now[0] += 60
    eng.execute([quote(eng, conf=BASE, entry=.148)])
    eng.v_notices.flush()
    assert [m[0] for m in eng.tg.sent if m.startswith(("📌", "📭"))] == ["📌", "📭", "📌"]
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 7)
    eng.poll_postonly()
    eng.v_notices.flush()
    assert "DOGE · 보유 중" in tgcmd.reply_for(eng, "/signals")
    assert sum(m.startswith("📭") for m in eng.tg.sent) == 1


def test_formatting_failure_still_protects_and_books_fill(desk, monkeypatch, caplog):
    eng = desk.start()
    sender(eng)
    def broken(*args):
        raise ValueError("invalid display price")
    monkeypatch.setattr(tgtext, "distance", broken)
    eng.execute([quote(eng)])
    _, cid = pending(eng)
    desk.ex.fill_limit(cid, 7)
    eng.poll_postonly()
    eng.v_notices.flush()
    assert any(m.startswith("🟢 진입 체결 · 상세 정보 확인 지연") for m in eng.tg.sent)
    orders = {o["type"]: o for o in desk.ex.open_orders(DOGE)}
    assert orders["STOP_MARKET"]["qty"] == orders["LIMIT"]["qty"] == 7
    desk.ex.fill_limit(orders["LIMIT"]["client_id"], 7)
    eng.reconcile()
    assert DOGE not in eng.st["pos"] and len(eng.meta["trades"]) == 1
    assert "Telegram formatting failed (fill)" in caplog.text


def test_close_hold_clock_and_cadence_survive_restart(desk):
    eng = desk.start()
    j = eng.st["pos"][DOGE] = {"cid": "held"}
    eng._hold_close(DOGE, j, D(2), D(1), "stop_loss")
    since = j["close_hold_since_ms"]
    desk.now[0] += 59
    restored = desk.backend.engine(clock=lambda: desk.now[0])
    j = restored.st["pos"][DOGE]
    assert j["close_hold_since_ms"] == since
    restored._hold_close(DOGE, j, D(2), D(1), "stop_loss")
    assert not restored.tg.sent and j["close_hold_n"] == 2
    desk.now[0] += 1
    restored._hold_close(DOGE, j, D(2), D(1), "stop_loss")
    assert len(restored.tg.sent) == 1 and "체결 수량 미확정" in restored.tg.sent[0]
    again = desk.backend.engine(clock=lambda: desk.now[0])
    again._hold_close(DOGE, again.st["pos"][DOGE], D(2), D(1), "stop_loss")
    assert not again.tg.sent


def test_signals_explains_weak_leg_volume(desk):
    eng = desk.start()
    eng.bundle_decision("minute_complete", minute=eng.now_ms() // 60_000,
                        checks=[dict(comp="V", sym=DOGE, why="weak_leg_volume")])
    assert "꺾임 구간 거래대금이 평소보다 약해 건너뜀" in tgcmd.reply_for(eng, "/signals")
