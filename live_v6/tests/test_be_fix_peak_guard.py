# TA 2026-11-03: (1) BE stop after TP1 = entry +/- 0.15 % (tick-rounded away from entry), (2) trade-close records /
# alerts carry the WHOLE trade (a closing leg userTrades has not returned yet comes from the stream fill; the exit
# reason comes from the order that closed it, not a "stop_loss" default) with net + R first, then each leg,
# (3) peak-drawdown entry guard: equity (incl. uPnL) < 80 % of the persisted WALLET peak (TA 2026-11-04: uPnL never raises the peak) -> new entries blocked, one alert,
# open orders untouched, survives restarts, cleared only by the team with tools/clear_peak_halt.py (not `resume`). (4) daily reconciliation tool. Offline only.
import json
from decimal import Decimal

from live_v6.events import OrderUpdate
from live_v6.runner import live_settings
from live_v6.tradelog import EventLog

from .conftest import unique_T
from .test_qrmtf import legacy_engine as exit_engine, open_pos   # pre-E exits (TP2 / plain BE)
from .test_ptp_short import _fill, _journal

SOL, DOGE = "SOLUSDT", "DOGEUSDT"


def D(x):
    return Decimal(str(x))


def test_live_be_offset_is_015pct():
    assert live_settings("qrmtf").be_offset == 0.0015


def _be_after_tp1(b, side):
    eng = exit_engine(b)
    j = open_pos(b, eng, side=side)
    e = D(j["entry_px"])
    b.inner.set_price(DOGE, D(j["tp"]["tp1"]))
    eng.reconcile()
    eng.reconcile()
    j = eng.st["pos"][DOGE]
    return eng, j, e


def test_be_stop_short_at_entry_minus_015pct_rounded_down(offline):
    eng, j, e = _be_after_tp1(offline, -1)
    assert j["tp1_done"] and j["be_done"]
    tgt = eng.rules[DOGE].price(e * (1 - D("0.0015")), "down")
    assert D(j["stop_px"]) == tgt and (e - tgt) / e >= D("0.0015")


def test_be_stop_long_at_entry_plus_015pct_rounded_up(offline):
    eng, j, e = _be_after_tp1(offline, 1)
    assert j["tp1_done"] and j["be_done"]
    tgt = eng.rules[DOGE].price(e * (1 + D("0.0015")), "up")
    assert D(j["stop_px"]) == tgt and (tgt - e) / e >= D("0.0015")


def _ou(sym, cid, oid, side, px, qty, fee, rp, t, ot):
    return OrderUpdate(sym, {"x": "TRADE", "S": side, "i": oid, "c": cid, "o": "MARKET", "ot": ot, "X": "FILLED",
                             "T": t, "l": qty, "L": px, "n": fee, "rp": rp, "t": t}, t)


def _close(b, tmp_path, sym, j, fills, funding, stream=(), reason="stop_loss"):
    eng = exit_engine(b)
    eng.events = EventLog(str(tmp_path), "t", commit="c0ffee123456")
    b.fx.inject("user_trades", lambda fn, *a: fills, times=99)
    b.fx.inject("income", lambda fn, *a: [{"amount": D(funding), "time": j["opened_ms"], "symbol": sym}], times=9)
    eng.st["pos"][sym] = j
    for ev in stream:
        eng._note_exit_order(ev)
    have = {str(o.get("id")) for o in j.get("exit_orders") or []}
    eid = str(j.get("entry_order_id") or "")
    extra = [{"id": str(f["order_id"]), "client_id": ""}
             for f in fills if str(f["order_id"]) not in have and str(f["order_id"]) != eid]
    if extra:
        j["exit_orders"] = list(j.get("exit_orders") or []) + extra
    n = len(eng.tg.sent)
    eng.record_close(sym, reason)
    (line,) = [json.loads(x) for x in (tmp_path / "t_trades.jsonl").read_text().splitlines()]
    return eng.meta["trades"][-1], line, eng.tg.sent[n:]


def test_sol_1103_tp2_leg_missing_from_user_trades_taken_from_stream(offline, tmp_path):
    # live 2026-11-03 00:26 KST: short 3.39 @94.29, TP1 1.69 @93.21, TP2 1.70 @92.14; userTrades had only the TP1 leg at
    # the close -> recorded +1.6025 "stop_loss" (alert said 손절); actual whole trade +5.1792, closed by TP2
    t0, cid = 1793633163679, "v6SOL1793633163"
    j = _journal(cid, -1, "1.70", "94.2900", "94.19", "95.37", "1.69", t0, entry_qty="3.39")
    fills = [_fill("E1", "SELL", "94.29", "3.39", "0.15982155", "0", t0),
             _fill("254824457044", "BUY", "93.21", "1.69", "0.07876245", "1.8252", 1793635101103, str(1793635101103))]
    stream = [_ou(SOL, cid + "t1", 254824457044, "BUY", "93.21", "1.69", "0.07876245", "1.8252", 1793635101103,
                  "TAKE_PROFIT_MARKET"),
              _ou(SOL, cid + "t2", 254851315186, "BUY", "92.14", "1.70", "0.078319", "3.655", 1793641526295,
                  "TAKE_PROFIT_MARKET")]
    rec, line, sent = _close(offline, tmp_path, SOL, j, fills, "0.01589558", stream)
    assert D(rec["net"]) == D("5.17919258")
    assert rec["reason"] == "take_profit" and line["exit_reason_raw"] == "take_profit"
    assert [(x["price"], x["qty"]) for x in rec["exit_legs"]] == [("93.21", "1.69"), ("92.14", "1.7")]
    assert rec["R"] == "1.415" and not rec.get("fills_incomplete")
    msg = sent[-1].splitlines()
    assert "익절" in msg[0] and "순손익 +5.18 USDT" in msg[1] and "+1.42R" in msg[1]
    assert "수수료 0.32 USDT" in msg[1] and "펀딩 수령 0.02 USDT" in msg[1]


def test_sol_1102_be_leg_reason_be_stop_and_whole_trade_first(offline, tmp_path):
    # live 2026-11-02 11:55 KST: short 3.33 @94.87, TP1 1.66 @93.84, BE stop 94.77 filled 1.67 @94.85 (4 fills)
    t0, cid = 1793588104281, "v6SOL1793588103"
    j = _journal(cid, -1, "1.67", "94.8700", "94.77", "95.91", "1.66", t0, entry_qty="3.33",
                 exit_orders=[{"id": "254757526603", "client_id": cid + "t1"}, {"id": "254785178715", "client_id": cid + "s0"}])
    fills = [_fill("E1", "SELL", "94.87", "3.33", "0.15795855", "0", t0),
             _fill("254757526603", "BUY", "93.84", "1.66", "0.0778872", "1.7098", 1793618257729)]
    fills += [_fill("254785178715", "BUY", "94.85", q, f, rp, 1793626700082, tid)
              for tid, q, f, rp in (
                  ("3623091255", "0.07", "0.00331975", "0.0014"),
                  ("3623091256", "0.07", "0.00331975", "0.0014"),
                  ("3623091257", "0.07", "0.00331975", "0.0014"),
                  ("3623091258", "1.46", "0.0692405", "0.02919999"))]
    rec, line, sent = _close(offline, tmp_path, SOL, j, fills, "0.0313823")
    assert D(rec["net"]) == D("1.45953679") and rec["R"] == "0.421" and rec["reason"] == "be_stop"
    msg = sent[-1].splitlines()
    assert msg[0].startswith("🔵") and "1차 익절 후 본절" in msg[0] and "손절" not in msg[0]
    assert rec["outcome"] == "1차 익절 후 본절" and line["outcome"] == "1차 익절 후 본절"
    assert "순손익 +1.46 USDT" in msg[1] and "+0.42R" in msg[1]
    assert [(x["qty"], x["price"]) for x in rec["exit_legs"]] == [("1.66", "93.84"), ("1.67", "94.85")]
    assert "수수료 0.32 USDT" in msg[1] and "펀딩 수령 0.03 USDT" in msg[1]


def test_be_leg_without_stream_cid_still_be_stop(offline, tmp_path):
    # testnet drill 2026-11-03: no user stream, the BE algo stop's fill order id is not in exit_orders → was "stop_loss"
    t0, cid = 1793588104281, "v6SOL1793588103"
    j = _journal(cid, -1, "1.67", "94.8700", "94.77", "95.91", "1.66", t0, entry_qty="3.33",
                 exit_orders=[{"id": "254757526603", "client_id": cid + "t1"}])
    fills = [_fill("E1", "SELL", "94.87", "3.33", "0.15795855", "0", t0),
             _fill("254757526603", "BUY", "93.84", "1.66", "0.0778872", "1.7098", 1793618257729),
             _fill("999", "BUY", "94.85", "1.67", "0.07919975", "0.0334", 1793626700082)]
    rec, line, sent = _close(offline, tmp_path, SOL, j, fills, "0.0313823")
    assert rec["reason"] == "be_stop" and rec["outcome"] == "1차 익절 후 본절" and "1차 익절 후 본절" in sent[-1].splitlines()[0]


def test_record_still_short_is_not_closed(offline, tmp_path, monkeypatch):
    # only the TP1 leg is back: the trade stays open (no closed row, no trades jsonl) and one warning is sent
    t0, cid = 1793633163679, "v6SOL1793633163"
    j = _journal(cid, -1, "1.70", "94.2900", "94.19", "95.37", "1.69", t0, entry_qty="3.39")
    fills = [_fill("E1", "SELL", "94.29", "3.39", "0.15982155", "0", t0),
             _fill("254824457044", "BUY", "93.21", "1.69", "0.07876245", "1.8252", 1793635101103)]
    eng = exit_engine(offline)
    eng.events = EventLog(str(tmp_path), "t", commit="c0ffee123456")
    offline.fx.inject("user_trades", lambda fn, *a: fills, times=9)
    offline.fx.inject("income", lambda fn, *a: [{"amount": D("0"), "time": j["opened_ms"], "symbol": SOL}], times=9)
    eng.st["pos"][SOL] = j
    eng.record_close(SOL, "stop_loss")
    assert SOL in eng.st["pos"] and not eng.meta.get("trades")
    assert not any("청산 기록 보류" in m for m in eng.tg.sent)
    first_hold = j["close_hold_since_ms"]
    monkeypatch.setattr(eng, "now_ms", lambda: first_hold + 60_000)
    eng.record_close(SOL, "stop_loss")
    assert any("청산 기록 보류" in m for m in eng.tg.sent)
    assert not (tmp_path / "t_trades.jsonl").exists()


# ───────────────────────── peak-drawdown entry guard ─────────────────────────
def _guard_engine(b, **kw):
    return exit_engine(b, peak_dd_guard=0.80, peak_dd_init=132.88, daily_loss_halt=None, **kw)   # isolate from the daily halt


def test_peak_init_is_max_of_current_and_floor(offline):
    offline.inner.wallet = D("100")
    eng = _guard_engine(offline)
    eng.reconcile()
    assert D(eng.meta["peak_equity"]) == D("132.88")
    offline.inner.wallet = D("150")
    eng.reconcile()
    assert D(eng.meta["peak_equity"]) == D("150")
    offline.inner.wallet = D("140")
    eng.reconcile()
    assert D(eng.meta["peak_equity"]) == D("150")      # a peak only ratchets up


def test_peak_is_wallet_only_unrealized_profit_never_raises_it(offline):
    # TA 2026-11-04: peak = max(stored peak, WALLET) -- an open position in profit does not raise the peak
    offline.inner.wallet = D("200")
    eng = _guard_engine(offline)
    j = open_pos(offline, eng, side=1)
    eng.reconcile()
    p0 = D(eng.meta["peak_equity"])
    assert p0 == D("200")                                     # wallet at start (entry fee since)
    offline.inner.set_price(DOGE, D(offline.inner.price[DOGE]) * D("1.004"))
    eng.reconcile()
    assert D(eng.meta["equity"]) > D(eng.meta["wallet"])      # in profit
    assert D(eng.meta["peak_equity"]) == p0                   # peak unchanged by uPnL
    offline.inner.wallet += D("5")                            # realised gain raises it
    eng.reconcile()
    assert D(eng.meta["peak_equity"]) == D(eng.meta["wallet"]) > p0


def test_peak_trigger_still_on_equity_including_unrealized_loss(offline):
    # trigger unchanged: EQUITY (wallet + uPnL) < peak x 0.80 -> wallet above the line, equity below -> blocked
    offline.inner.wallet = D("134.294")
    eng = _guard_engine(offline)
    eng.reconcile()
    assert D(eng.meta["peak_equity"]) == D("134.294")
    offline.inner.wallet = D("110")                           # wallet above the 107.4352 line
    eng.reconcile()
    assert not eng.meta.get("peak_dd")
    eng.meta["equity"] = "107.40"                              # equity below the line (uPnL loss)
    eng._peak_guard()
    pd = eng.meta["peak_dd"]
    assert D(pd["peak"]) == D("134.294") and D(pd["line"]) == D("134.294") * D("0.80") and D(pd["equity"]) == D("107.40")


def test_set_peak_survives_restart(offline):
    # deploy step: stored peak corrected to 134.294 with the service stopped -> after a restart it stays 134.294
    offline.inner.wallet = D("118.38331243")
    eng = _guard_engine(offline)
    eng.meta["peak_equity"] = "138.86412490"
    eng.save()
    st = json.load(open(offline.store_path))
    st["meta"]["peak_equity"] = "134.294"
    json.dump(st, open(offline.store_path, "w"))
    eng2 = _guard_engine(offline)
    eng2.reconcile()
    eng2.reconcile()
    assert D(eng2.meta["peak_equity"]) == D("134.294") and not eng2.meta.get("peak_dd")
    assert D(eng2.meta["peak_equity"]) * D("0.80") == D("107.4352")


def test_peak_dd_blocks_new_entries_only_one_alert_orders_untouched_survives_restart(offline, tmp_path):
    offline.inner.wallet = D("200")
    eng = _guard_engine(offline)
    eng.events = EventLog(str(tmp_path), "t", commit="c0ffee123456")
    j = open_pos(offline, eng, side=1)
    eng.reconcile()
    pk = D(eng.meta["peak_equity"])
    orders_before = sorted(o["client_id"] for o in offline.inner.open_orders(DOGE))
    n_alert, n_calls = len(eng.tg.sent), len(offline.fx.calls)
    offline.inner.wallet -= pk * D("0.21")              # equity now < 80 % of the peak
    eng.reconcile()
    eng.reconcile()
    eng.reconcile()
    pd = eng.meta["peak_dd"]
    assert D(pd["peak"]) == pk and D(pd["equity"]) < pk * D("0.8")
    new = eng.tg.sent[n_alert:]
    assert sum("고점 대비" in m for m in new) == 1            # one 🚨 on the transition, not every reconcile
    assert DOGE in eng.st["pos"] and offline.amt(DOGE) != 0   # open position kept
    assert sorted(o["client_id"] for o in offline.inner.open_orders(DOGE)) == orders_before
    assert not [c for c in offline.fx.calls[n_calls:] if c[0] in ("cancel", "cancel_algo", "stop", "take_profit",
                                                                    "submit_market", "market")]
    assert not eng._enter(SOL, D(offline.inner.price[SOL]) * D("0.008"), unique_T())
    assert eng.meta["skip_log"][-1][2] == "peak_dd"
    assert not [m for m in eng.tg.sent[n_alert:] if "고점 대비" not in m]   # skip is quiet: no alert per refused entry
    rs = [r for r in getattr(eng.strategy, "records", []) if r.get("kind") == "skipped"]
    assert rs and rs[-1]["reason"] == "peak_dd"                # qrmtf signal log: kind=skipped reason=peak_dd
    sk = [json.loads(x) for x in (tmp_path / "t_skips.jsonl").read_text().splitlines()]
    assert sk[-1]["reason"] == "peak_dd"
    eng2 = _guard_engine(offline)                             # restart: halt + peak come back from the state file
    assert eng2.meta.get("peak_dd") and D(eng2.meta["peak_equity"]) == pk
    eng2.reconcile()
    assert not eng2._enter(SOL, D(offline.inner.price[SOL]) * D("0.008"), unique_T())
    assert not any(m.startswith("🚨") and "고점 대비" in m for m in eng2.tg.sent)
    assert any(m.startswith("▶️") and "진입 보류 · 고점 대비 손실 한도 도달" in m for m in eng2.tg.sent)


def _halted_engine(offline, tmp_path):
    from live_v6.store import JsonStore
    offline.inner.wallet = D("200")
    eng = _guard_engine(offline)
    eng.store = JsonStore(tmp_path / "mainnet.json")
    eng.reconcile()
    offline.inner.wallet = D("150")
    eng.reconcile()
    assert eng.meta.get("peak_dd")
    return eng


def test_resume_does_not_clear_peak_dd(offline, tmp_path):
    eng = _halted_engine(offline, tmp_path)
    eng.resume()
    assert eng.meta.get("peak_dd") and not eng.entries_allowed()


def test_clear_peak_halt_tool_reset_peak_audit_and_restart(offline, tmp_path, monkeypatch, capsys):
    from live_v6.tools import clear_peak_halt as cph
    eng = _halted_engine(offline, tmp_path)
    st = str(tmp_path / "mainnet.json")
    os_mode = 0o640
    import os
    os.chmod(st, os_mode)
    monkeypatch.setenv("SUDO_USER", "ops")
    monkeypatch.setattr(cph, "unit_active", lambda u: u == "live_v6-live")
    assert cph.main(["--state", st, "--by", "Developer"]) == 2                 # refuses while the service runs
    assert json.load(open(st))["meta"].get("peak_dd")
    assert cph.main(["--state", st, "--by", "Developer", "--unit", "", "--dry-run"]) == 0
    assert json.load(open(st))["meta"].get("peak_dd")
    assert cph.main(["--state", st, "--by", "Developer (TA ok)", "--unit", "", "--reset-peak"]) == 0
    m = json.load(open(st))["meta"]
    assert "peak_dd" not in m and D(m["peak_equity"]) == D(m["wallet"]) == D("150")
    (a,) = m["peak_dd_clears"]
    assert a["by"] == "Developer (TA ok)" and a["sudo_user"] == "ops" and a["t_ms"] > 0 and D(a["peak_after"]) == D("150")
    assert json.loads((tmp_path / "peak_dd_clears.jsonl").read_text())["by"] == "Developer (TA ok)"
    assert list(tmp_path.glob("mainnet.json.bak-peakclear-*")) and os.stat(st).st_mode & 0o777 == os_mode
    assert cph.main(["--state", st, "--by", "x", "--unit", ""]) == 0 and "nothing to clear" in capsys.readouterr().out
    from live_v6.store import JsonStore
    eng2 = _guard_engine(offline)                                               # restart on the cleared file
    eng2.store = JsonStore(st)
    eng2.st = eng2.store.load()
    eng2.reconcile()
    assert not eng2.meta.get("peak_dd") and eng2.entries_allowed()


def test_clear_without_reset_halts_again_if_still_below(offline, tmp_path):
    from live_v6.tools import clear_peak_halt as cph
    from live_v6.store import JsonStore
    _halted_engine(offline, tmp_path)
    st = str(tmp_path / "mainnet.json")
    assert cph.main(["--state", st, "--by", "Developer", "--unit", ""]) == 0
    eng2 = _guard_engine(offline)
    n = len(eng2.tg.sent)
    eng2.store = JsonStore(st)
    eng2.st = eng2.store.load()
    eng2.reconcile()
    assert eng2.meta.get("peak_dd") and sum("고점 대비" in m for m in eng2.tg.sent[n:]) == 1


def test_reconcile_daily_gap_and_timing_split():
    from live_v6.tools.reconcile_daily import reconcile
    d0 = 1793577600000                                            # 2026-11-02 00:00 UTC
    recs = [{"trade_id": "A", "sym": "XRPUSDT", "entry": d0 - 3600_000, "exit": d0 + 7200_000, "net": D("1.05792244"), "src": "log"},
            {"trade_id": "B", "sym": "SOLUSDT", "entry": d0 + 10_000_000, "exit": d0 + 50_000_000, "net": D("1.45953655"), "src": "override"},
            {"trade_id": "C", "sym": "SOLUSDT", "entry": d0 - 99_000_000, "exit": d0 - 50_000_000, "net": D("9"), "src": "log"}]

    def row(t, sym, typ, x):
        return {"time": t, "symbol": sym, "incomeType": typ, "income": x, "tranId": t}
    inc = [row(d0 - 3600_000, "XRPUSDT", "COMMISSION", "-0.150553"),
           row(d0, "XRPUSDT", "FUNDING_FEE", "0.06013931"),
           row(d0 + 7200_000, "XRPUSDT", "REALIZED_PNL", "1.29824"), row(d0 + 7200_000, "XRPUSDT", "COMMISSION", "-0.14990387"),
           row(d0 + 10_000_000, "SOLUSDT", "COMMISSION", "-0.15795855"), row(d0 + 20_000_000, "SOLUSDT", "FUNDING_FEE", "0.0313823"),
           row(d0 + 50_000_000, "SOLUSDT", "REALIZED_PNL", "1.7432"), row(d0 + 50_000_000, "SOLUSDT", "COMMISSION", "-0.1570872"),
           row(d0 + 60_000_000, "XRPUSDT", "COMMISSION", "-0.15"),                       # entry of a trade still open
           row(d0 + 70_000_000, "", "TRANSFER", "50")]
    r = reconcile(recs, inc, d0)
    assert r["n_trades"] == 2 and D(r["recorded_closed_trades"]) == D("2.51745899") and D(r["transfers"]) == 50
    assert D(r["ledger_wallet_change_ex_transfer"]) == D("2.51745899") - D("-0.150553") - D("0.15")
    assert D(r["timing_ledger_rows_of_trades_not_closed_today"]) == D("-0.15")
    assert D(r["timing_pre_day_rows_of_trades_closed_today"]) == D("-0.150553")
    assert D(r["residual_unexplained"]) == 0
    assert D(r["per_trade"]["A"]["gap"]) == 0 and D(r["per_trade"]["B"]["gap"]) == 0


def test_existing_live_be_stop_kept_no_duplicate_after_upgrade(offline):
    # a position whose BE stop the old build (entry + 0.10 %) already placed: the new build (0.15 %) leaves it as-is
    from .test_qrmtf import legacy_engine as ee   # pre-E build upgrade (E adoption: test_chandelier_e)
    from decimal import Decimal as Dec
    eng = ee(offline, be_offset=0.001)
    open_pos(offline, eng)
    j = eng.st["pos"][DOGE]
    offline.inner.set_price(DOGE, Dec(j["tp"]["tp1"]))
    eng.reconcile()
    j = eng.st["pos"][DOGE]
    old = Dec(j["stop_px"])
    assert j["be_done"] and abs(old / Dec(j["entry_px"]) - 1) <= Dec("0.0011")
    eng2 = ee(offline)                                       # restart on the new build (be_offset 0.0015)
    assert eng2.cfg.be_offset == 0.0015 and eng2.st["pos"][DOGE]["be_done"]
    n = len(offline.fx.calls)
    eng2.reconcile()
    eng2.reconcile()
    assert not [c for c in offline.fx.calls[n:] if c[0] in ("stop", "cancel", "cancel_algo")]
    stops = [o for o in offline.inner.open_orders(DOGE) if o["type"] == "STOP_MARKET"]
    assert len(stops) == 1 and stops[0]["stop_price"] == old


def test_guard_off_by_default(offline):
    from live_v6.engine import Settings
    assert Settings().peak_dd_guard is None
    assert live_settings("qrmtf").peak_dd_guard == 0.80 and live_settings("qrmtf").peak_dd_init == 132.88


def test_long_tp1_fill_places_exactly_one_be_stop_sell_mark_reduceonly_old_cancelled(offline):
    # TA conditional PASS 2026-11-03: long, TP1 fills -> exactly ONE stop at entry x 1.0015 (tick-rounded up = safe side),
    # SELL, MARK_PRICE, reduceOnly qty = remaining position (one closePosition per side), old SL cancelled, no duplicate.
    from live_v6.exchange import BinanceREST
    eng = exit_engine(offline)
    j = open_pos(offline, eng, side=1)
    e = D(j["entry_px"])
    (old,) = [o for o in offline.inner.open_orders(DOGE) if o["type"] == "STOP_MARKET"]
    assert old["close_position"] and old["side"] == "SELL"
    old_cid, q0 = old["client_id"], offline.amt(DOGE)
    n = len(offline.fx.calls)
    offline.inner.set_price(DOGE, D(j["tp"]["tp1"]))
    for _ in range(3):                                        # repeated reconcile loops must not add a second stop
        eng.reconcile()
    j = eng.st["pos"][DOGE]
    tgt = eng.rules[DOGE].price(e * D("1.0015"), "up")
    assert tgt >= e * D("1.0015") and tgt - e * D("1.0015") < eng.rules[DOGE].tick_size
    amt = offline.amt(DOGE)
    assert 0 < amt < q0 and amt == q0 - D(j["tp"]["q1"])      # TP1 really filled; remainder open
    stops = [o for o in offline.inner.open_orders(DOGE) if o["type"] == "STOP_MARKET"]
    assert len(stops) == 1, stops
    (s,) = stops
    assert s["stop_price"] == tgt and D(j["stop_px"]) == tgt and s["client_id"] == j["stop_cid"] != old_cid
    assert s["side"] == "SELL" and s["working_type"] == "MARK_PRICE"
    assert s["reduce_only"] and not s["close_position"] and s["qty"] == amt
    placed = [c for c in offline.fx.calls[n:] if c[0] == "stop"]
    assert len(placed) == 1 and placed[0][1][1] == "SELL"
    assert offline.inner.algo_order(DOGE, old_cid)["status"] == "CANCELED"
    assert offline.inner.accepted[j["stop_cid"]] == 1
    # the real REST client builds exactly these params for that call
    rest, sent = object.__new__(BinanceREST), []
    rest._req = lambda m, path, p, critical=False: sent.append((m, path, p, critical)) or {"algoId": 1, "clientAlgoId": p["clientAlgoId"]}
    rest.stop(DOGE, "SELL", tgt, j["stop_cid"], qty=amt)
    ((m, path, p, crit),) = sent
    assert (m, path, crit) == ("POST", "/fapi/v1/algoOrder", True)
    assert p["side"] == "SELL" and p["type"] == "STOP_MARKET" and p["workingType"] == "MARK_PRICE"
    assert p["reduceOnly"] == "true" and "closePosition" not in p and D(p["triggerPrice"]) == tgt and D(p["quantity"]) == amt


# ───────────────────────── user 2026-11-13: peak_dd clears itself after 24 h ─────────────────────────
def _released_engine(offline, tmp_path, t0):
    from live_v6.store import JsonStore
    offline.inner.wallet = D("200")
    eng = _guard_engine(offline, peak_dd_release_s=24 * 3600)
    eng.clock = lambda: t0
    eng.store = JsonStore(tmp_path / "mainnet.json")
    eng.reconcile()
    offline.inner.wallet = D("150")
    eng.reconcile()
    assert eng.meta.get("peak_dd") and not eng.entries_allowed()
    return eng


def test_peak_dd_stays_blocked_before_24h(offline, tmp_path):
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    eng.clock = lambda: t0 + 24 * 3600 - 1
    eng.reconcile()
    assert eng.meta.get("peak_dd") and not eng.entries_allowed()
    assert D(eng.meta["peak_equity"]) == D("200")


def test_peak_dd_clears_after_24h_peak_rebased_to_wallet_one_notice_audited(offline, tmp_path):
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    n = len(eng.tg.sent)
    eng.clock = lambda: t0 + 24 * 3600
    eng.reconcile()
    eng.reconcile()
    assert not eng.meta.get("peak_dd") and eng.entries_allowed()
    assert D(eng.meta["peak_equity"]) == D(eng.meta["wallet"]) == D("150")
    new = eng.tg.sent[n:]
    assert sum("고점 차단 해제" in m for m in new) == 1 and not [m for m in new if "고점 대비" in m]
    (a,) = eng.meta["peak_dd_clears"]
    assert a["by"] == "auto 24h" and a["reset_peak"] and D(a["peak_before"]) == D("200") and D(a["peak_after"]) == D("150")
    eng2 = _guard_engine(offline, peak_dd_release_s=24 * 3600)   # restart on the saved file keeps the cleared state
    eng2.store = eng.store
    eng2.st = eng2.store.load()
    assert not eng2.meta.get("peak_dd") and D(eng2.meta["peak_equity"]) == D("150")


def test_peak_dd_set_by_an_older_build_clears_on_first_reconcile(offline, tmp_path):
    # deploy onto the live state: peak_dd set days ago with no release → cleared at the first reconcile
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    eng.meta["peak_dd"]["t_ms"] = int((t0 - 7 * 86400) * 1000)
    eng.save()
    eng.reconcile()
    assert not eng.meta.get("peak_dd") and eng.entries_allowed()


def test_peak_dd_triggers_again_after_release_if_equity_drops_20pct_from_new_peak(offline, tmp_path):
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    eng.clock = lambda: t0 + 24 * 3600
    eng.reconcile()
    assert eng.entries_allowed()
    offline.inner.wallet = D("119")                       # < 0.80 × 150
    eng.reconcile()
    assert eng.meta.get("peak_dd") and not eng.entries_allowed() and D(eng.meta["peak_dd"]["peak"]) == D("150")


def test_live_qrmtf_releases_after_24h_default_off():
    from live_v6.engine import Settings
    assert live_settings("qrmtf").peak_dd_release_s == 24 * 3600
    assert Settings().peak_dd_release_s == 0


def test_peak_dd_not_released_while_equity_still_20pct_under_wallet(offline, tmp_path):
    # open positions in deep loss at the 24 h mark: no release (no 재개 + 🚨 pair), released once equity recovers
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    n = len(eng.tg.sent)
    eng.clock = lambda: t0 + 24 * 3600
    eng.meta["equity"] = "110"                          # wallet 150, equity < 0.80 × 150
    eng._peak_guard()
    assert eng.meta.get("peak_dd") and D(eng.meta["peak_equity"]) == D("200")
    assert not [m for m in eng.tg.sent[n:] if "고점" in m]
    eng.meta["equity"] = "150"
    eng._peak_guard()
    assert not eng.meta.get("peak_dd") and D(eng.meta["peak_equity"]) == D("150")


def test_unreadable_trigger_time_restarts_the_24h_and_daily_check_still_runs(offline, tmp_path):
    t0 = 1_800_000_000.0
    for bad in (None, "x"):
        eng = _released_engine(offline, tmp_path, t0)
        eng.meta["peak_dd"]["t_ms"] = bad
        called = []
        eng.check_daily_halt = lambda: called.append(1)
        eng.check_halts()
        assert called and eng.meta["peak_dd"]["t_ms"] == int(t0 * 1000) and eng.meta.get("peak_dd")
        eng.clock = lambda: t0 + 24 * 3600
        eng._peak_guard()
        assert not eng.meta.get("peak_dd")
        offline.inner.wallet = D("200")
    eng = _released_engine(offline, tmp_path, t0)
    del eng.meta["peak_dd"]["t_ms"]
    eng._peak_guard()
    assert eng.meta["peak_dd"]["t_ms"] == int(t0 * 1000)


def test_release_notice_says_entries_still_blocked_when_another_halt_is_on(offline, tmp_path):
    t0 = 1_800_000_000.0
    eng = _released_engine(offline, tmp_path, t0)
    eng.meta["halted"] = "daily_loss test"
    n = len(eng.tg.sent)
    eng.clock = lambda: t0 + 24 * 3600
    eng._peak_guard()
    (m,) = [x for x in eng.tg.sent[n:] if "고점 차단 해제" in x]
    assert "아직 막힘" in m and "신규 진입 재개" not in m and not eng.entries_allowed()
