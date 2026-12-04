"""M shorts only (2026-12-03, research/tradebot/short_retro/select/m-short-only): M longs are skipped (m_long_off) and a
new M short keeps its whole quantity on the 3 ATR trail / 72 h time exit with ONE far whole-qty exchange TP (+15R), so
the +1R half take-profit and its breakeven move never touch it. Offline only."""
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_v6.strategies.bundle_v5 import BundleConfig, BundleDriver, BundleV5, EnginePort, Market, sizing_from_env
from live_v6.strategies.bundle_v5_core import H_EXIT_V2_TERMS, M_EXIT_V1, M_EXIT_V1_TERMS, R_EXIT_V1_TERMS
from .test_bundle_tp import TP, _stops, _tps
from .test_bundle_v5 import _bundle_eng, _intent
from .test_bundle_v5_sizing import _book, _cand, _enter
from .test_faults import DOGE

BTC = "BTCUSDT"
ON = {"LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22", "LIVE_V6_BUNDLE_MARGIN": "pooled",
      "LIVE_V6_BUNDLE_M_SHORT_ONLY": "1", "LIVE_V6_BUNDLE_M_EXIT_POLICY": M_EXIT_V1}


def mbook(short_only=True, policy=M_EXIT_V1, exchange=False):
    b = _book((2, 0, 8, 22))
    b.m_short_only, b.m_exit_policy, b.exchange_exits = short_only, policy, exchange
    return b


def mcand(sd=-1.0, stop=101.0, sym=BTC, i=900):
    c = _cand(0, sym, i, stop, L=20.0)
    c.sd = sd
    c.cid = f"M-{sym}-{i}"
    return c


def bar(lo=100.0, hi=100.0, mark_hi=100.0, mark_lo=100.0):
    return [100.0, hi, lo, 100.0, 100.0, mark_hi, mark_lo, 100.0, 0.0, 1.0, 1e9, 100.0]


# ── (e) configuration ──
def test_terms_are_one_far_whole_quantity_take_profit():
    assert M_EXIT_V1_TERMS == {"name": "m_exit_v1", "tp1_r": 15.0, "tp1_frac": 1.0, "tp2_r": None}


def test_env_parsing_and_guards():
    cfg = BundleConfig(**sizing_from_env(ON))
    assert (cfg.risk_pct, cfg.m_short_only, cfg.m_exit_policy) == ((2, 0, 8, 22), True, M_EXIT_V1)
    off = BundleConfig(**sizing_from_env({}))
    assert (off.m_short_only, off.m_exit_policy) == (False, None)
    assert BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_M_SHORT_ONLY": "0"})).m_short_only is False
    assert BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_M_SHORT_ONLY": "1"})).m_exit_policy is None
    for bad in ({"LIVE_V6_BUNDLE_M_SHORT_ONLY": "yes"}, {"LIVE_V6_BUNDLE_M_SHORT_ONLY": ""},
                {**ON, "LIVE_V6_BUNDLE_M_EXIT_POLICY": "nope"}, {**ON, "LIVE_V6_BUNDLE_M_EXIT_POLICY": ""},
                {**ON, "LIVE_V6_BUNDLE_M_EXIT_POLICY": "r_exit_v1"},
                {k: v for k, v in ON.items() if k != "LIVE_V6_BUNDLE_M_SHORT_ONLY"},       # the recipe is short only
                {**ON, "LIVE_V6_BUNDLE_M_SHORT_ONLY": "0"},
                {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:0,D:0,R:8,H:22"}):                    # a recipe for a component that is off
        with pytest.raises(ValueError):
            BundleConfig(**sizing_from_env(bad))


def test_driver_hands_the_settings_to_the_book_and_names_them_in_the_sizing_line():
    drv = BundleDriver(Market(), EnginePort(), BundleConfig(**sizing_from_env(ON)), regime=lambda i: 0.0)
    assert drv.book.m_short_only and drv.book.m_exit_policy == M_EXIT_V1
    assert "M 숏만" in drv.sizing and "청산 m_exit_v1" in drv.sizing
    assert BundleDriver(Market(), EnginePort(), BundleConfig(**sizing_from_env(ON)),
                        state={"book": drv.book.state()}, regime=lambda i: 0.0).book.m_short_only   # config, not state
    plain = BundleDriver(Market(), EnginePort(), BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled"), regime=lambda i: 0.0)
    assert not plain.book.m_short_only and plain.book.m_exit_policy is None and "M " not in plain.sizing.split("·", 2)[-1]


# ── (a) direction filter ──
def test_m_long_is_skipped_short_is_entered_with_the_recipe():
    b = mbook()
    [a] = _enter(b, [mcand(sd=1.0, stop=99.0)])
    assert (a["type"], a["reason"]) == ("skip", "m_long_off") and b.skips == {"M:m_long_off": 1} and not b.positions()
    [a] = _enter(b, [mcand()])
    assert a["type"] == "enter" and a["cand"].sd == -1 and a["h_exit"] == M_EXIT_V1_TERMS
    assert a["qty"] * a["dist"] == pytest.approx(.02 * 1000 * 1.0 / (1.0 + .0014 * 100), rel=.01)   # 2 % of the wallet


def test_long_filter_comes_after_disabled_and_does_not_touch_other_components():
    off = _book((0, 0, 8, 22))
    off.m_short_only = True
    [a] = _enter(off, [mcand(sd=1.0, stop=99.0)])
    assert a["reason"] == "disabled"
    for g, stop, L in ((2, 99.0, 10.0), (3, 80.0, 2.0)):
        c = _cand(g, DOGE, 900, stop, L=L)
        a, = _enter(_book((2, 0, 8, 22)), [c])
        b, = _enter(mbook(), [c])
        assert a == b and "h_exit" not in b


# ── (d) nothing configured: exactly as before ──
def test_defaults_keep_both_m_directions_and_no_recipe():
    for sd, stop in ((1.0, 99.0), (-1.0, 101.0)):
        [a] = _enter(_book((2, 0, 8, 22)), [mcand(sd=sd, stop=stop)])
        assert a["type"] == "enter" and "h_exit" not in a
        [f] = _enter(mbook(short_only=False, policy=None), [mcand(sd=sd, stop=stop)])
        assert f == a
    [short] = _enter(mbook(), [mcand()])
    [plain] = _enter(_book((2, 0, 8, 22)), [mcand()])
    assert {k: v for k, v in short.items() if k != "h_exit"} == plain      # same entry, stop, quantity, leverage


def test_short_only_without_the_exit_policy_keeps_the_default_take_profit():
    [a] = _enter(mbook(policy=None), [mcand()])
    assert a["type"] == "enter" and "h_exit" not in a


# ── paper / replay book: no +1R partial, no breakeven, far TP only ──
def test_paper_short_ignores_plus_1r_and_closes_whole_at_15r():
    b = mbook()
    [a] = _enter(b, [mcand()])
    e, d, q = a["entry"], a["dist"], a["qty"]
    acts = b.close_minute(900, lambda c, k: bar(lo=e - 1.5 * d))            # +1.5R: nothing is taken, stop not moved
    assert not [x for x in acts if x["type"] in ("partial_tp", "exit", "stop")]
    [(_, s)] = b.positions()
    assert s["q"] == q and s["sl"] == a["stop"]
    tick = s["c"].tick
    b.open_minute(901, lambda c, k: bar(), [])
    acts = b.close_minute(901, lambda c, k: bar(lo=e - 15 * d - .5))
    kinds = [x["type"] for x in acts]
    assert kinds == ["partial_tp", "exit"] and acts[0]["qty"] == q and acts[0]["remaining"] == 0
    assert acts[1]["reason"] == "take_profit" and not b.positions()
    assert acts[1]["trade"]["net_R"] == pytest.approx(14.89, abs=.01)   # 15R less the 2 bp and the round-trip fee
    target = int((e - 15 * d) / tick + 1e-9) * tick                    # floored to the tick: never closer than 15R
    assert e - 15 * d - tick < target <= e - 15 * d + 1e-9
    assert acts[0]["price"] == pytest.approx(target * 1.0002, abs=tick * 1e-3)      # bought back 2 bp worse, both sides


def test_paper_short_stop_has_priority_over_the_take_profit_in_one_minute():
    b = mbook()
    [a] = _enter(b, [mcand()])
    acts = b.close_minute(900, lambda c, k: bar(lo=a["entry"] - 16 * a["dist"], mark_hi=a["stop"] + 1))
    [x] = [x for x in acts if x["type"] == "exit"]
    assert x["reason"] == "stop" and not [y for y in acts if y["type"] == "partial_tp"]


def test_paper_short_target_never_at_or_below_zero():
    b = mbook()
    c = mcand(stop=102.0)
    [a] = _enter(b, [c])
    b.slots[a["slot"]]["dist"] = 50.0                                       # 15R would be far below zero
    acts = b.close_minute(900, lambda c, k: bar(lo=c.tick))
    [p] = [x for x in acts if x["type"] == "partial_tp"]
    assert p["price"] == pytest.approx(c.tick * 1.0002)


def test_time_exit_and_trail_are_the_core_rules():
    plain, short = _book((2, 0, 8, 22)), mbook(exchange=True)
    for b in (plain, short):
        _enter(b, [mcand()])
    for i in range(900, 900 + 4321):
        rows = lambda c, k: bar(mark_lo=97.5 if k == 905 else 100.0)        # noqa: E731  3 ATR trail from the low
        pa, sa = plain.close_minute(i, rows), short.close_minute(i, rows)
        assert [(x["type"], x.get("stop"), x.get("reason")) for x in pa] == [(x["type"], x.get("stop"), x.get("reason")) for x in sa]
        if i == 905:
            assert [x["type"] for x in sa] == ["stop"] and sa[0]["stop"] == 100.5
        if not short.positions():
            break
        plain.open_minute(i + 1, rows, [])
        short.open_minute(i + 1, rows, [])
    assert i == 900 + 4320 and sa[-1]["type"] == "exit" and sa[-1]["reason"] == "time"


# ── (b) exchange orders of a new M short ──
TP = dict(TP, enable_short=True)                                       # as live_settings("bundle_v5")


def m_short(eng, stop="0.152", plan=M_EXIT_V1_TERMS, cid=f"M-{DOGE}-1", side=-1):
    it = _intent(eng, side=side, stop=stop, cid=cid)
    it["stop_dist"] = abs(.15 - float(stop))
    if plan is not None:
        it["fixed"]["h_exit"] = dict(plan)
    eng.execute([it])
    return eng.st["pos"].get(DOGE)


def test_exchange_gets_one_stop_and_one_whole_qty_tp_at_minus_15r(offline):
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng)
    assert offline.amt(DOGE) == -100 and j["h_exit"] == M_EXIT_V1_TERMS and int(j["side"]) == -1
    e, r = D(j["entry_px"]), D(j["stop_px_entry"]) - D(j["entry_px"])
    assert r > 0
    [t] = _tps(offline)
    assert t["side"] == "BUY" and t["reduce_only"] and D(t["qty"]) == 100
    assert D(t["stop_price"]) == eng.rules[DOGE].price(e - 15 * r, "down") < e and j["tp"]["tp2"] is None
    [s] = _stops(offline)
    assert s["side"] == "BUY" and D(s["stop_price"]) == D("0.152")
    eng.reconcile()
    assert len(_tps(offline)) == 1 and len(_stops(offline)) == 1 and not eng.in_manual(DOGE)


def test_plus_1r_takes_nothing_and_never_moves_the_stop_to_breakeven(offline):
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng)
    e, r = D(j["entry_px"]), D(j["stop_px_entry"]) - D(j["entry_px"])
    for mult in ("1", "1.5", "3"):
        offline.inner.set_price(DOGE, e - D(mult) * r - D("0.00010"))
        eng.reconcile()
        eng.reconcile()
        j = eng.st["pos"][DOGE]
        assert offline.amt(DOGE) == -100 and D(j["qty"]) == 100
        assert not j.get("tp1_done") and not j.get("be_done")
        assert [D(s["stop_price"]) for s in _stops(offline)] == [D("0.152")] and len(_tps(offline)) == 1
    assert not any("본절" in m for m in offline.notifiers[-1].sent)
    trail = e - r                                                      # the strategy trail still tightens (downwards)
    assert eng.move_stop(DOGE, trail) == "ok"
    assert [D(s["stop_price"]) for s in _stops(offline)] == [trail] and len(_tps(offline)) == 1


def test_default_m_short_still_gets_the_half_tp_and_breakeven(offline):
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng, plan=None)
    assert "h_exit" not in j
    e, r = D(j["entry_px"]), D(j["stop_px_entry"]) - D(j["entry_px"])
    [t] = _tps(offline)
    assert t["side"] == "BUY" and D(t["qty"]) == 50 and D(t["stop_price"]) == eng.rules[DOGE].price(e - r, "down")
    offline.inner.set_price(DOGE, e - r - D("0.00010"))
    eng.reconcile()
    eng.reconcile()
    j = eng.st["pos"][DOGE]
    assert offline.amt(DOGE) == -50 and j["tp1_done"] and j.get("be_done")
    assert D(_stops(offline)[0]["stop_price"]) == eng._be_target(DOGE, j) < e


# ── (c) no orphan after any close ──
def _flat_and_clean(offline, eng):
    return offline.amt(DOGE) == 0 and offline.inner.open_orders(DOGE) == [] and DOGE not in eng.st["pos"]


def test_stop_out_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    m_short(eng)
    offline.inner.set_price(DOGE, D("0.1521"))
    eng.reconcile()
    eng.reconcile()
    assert _flat_and_clean(offline, eng) and not eng.in_manual(DOGE)


def test_time_exit_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    m_short(eng)
    eng.execute([{"type": "exit", "sym": DOGE, "reason": "bundle_time"}])
    eng.reconcile()
    assert _flat_and_clean(offline, eng)
    assert not any(o["symbol"] == DOGE for o in offline.inner.algos.values())


def test_take_profit_leaves_no_order_and_is_reported_as_take_profit(offline):
    eng = _bundle_eng(offline, **TP)
    m_short(eng)
    [t] = _tps(offline)
    offline.inner.set_price(DOGE, D(t["stop_price"]) - D("0.00010"))
    eng.reconcile()
    eng.reconcile()
    assert _flat_and_clean(offline, eng) and not eng.in_manual(DOGE)
    assert any("청산" in s and "익절" in s for s in offline.notifiers[-1].sent)


def test_restart_does_not_duplicate_the_orders(offline):
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng)
    eng2 = _bundle_eng(offline, **TP)
    eng2.reconcile()
    eng2.reconcile()
    assert [o["client_id"] for o in _tps(offline)] == [j["cid"] + "t1"] and len(_stops(offline)) == 1
    assert eng2.st["pos"][DOGE]["h_exit"] == M_EXIT_V1_TERMS


def test_take_profit_price_is_never_below_one_tick(offline):
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng, stop="0.165")                                     # R = 0.015: 15R is below zero
    tick = eng.rules[DOGE].tick_size
    [t] = _tps(offline)
    assert D(t["stop_price"]) == tick and D(t["qty"]) == 100 and D(j["tp"]["tp1"]) == tick
    eng.reconcile()
    assert len(_tps(offline)) == 1 and len(_stops(offline)) == 1


@pytest.mark.parametrize("cid,plan,side", [
    (f"M-{DOGE}-1", M_EXIT_V1_TERMS, 1),              # the recipe is for shorts
    (f"R-{DOGE}-1", M_EXIT_V1_TERMS, -1), (f"H-{DOGE}-1", M_EXIT_V1_TERMS, -1),
    (f"M-{DOGE}-1", R_EXIT_V1_TERMS, -1), (f"M-{DOGE}-1", H_EXIT_V2_TERMS, -1),
    (f"M-{DOGE}-1", dict(M_EXIT_V1_TERMS, tp1_r=1.0), -1)])
def test_recipe_scope_refused(offline, cid, plan, side):
    eng = _bundle_eng(offline, **TP)
    m_short(eng, stop="0.152" if side < 0 else "0.148", plan=plan, cid=cid, side=side)
    assert offline.amt(DOGE) == 0 and not offline.inner.open_orders(DOGE)
    assert eng.meta["skip_log"][-1][2] == "h_exit_scope"


# ── (f) the release profile ──
def test_release_profile_is_m_2pct_short_only_with_the_far_tp(monkeypatch):
    profile = Path(__file__).resolve().parents[1] / "deploy" / "ssanggeuli-live.env"
    settings = dict(line.split("=", 1) for line in profile.read_text().splitlines())
    assert settings["LIVE_V6_BUNDLE_RISK_PCT"] == "M:2,D:0,R:0,H:22,B:2"
    assert settings["LIVE_V6_BUNDLE_M_SHORT_ONLY"] == "1" and settings["LIVE_V6_BUNDLE_M_EXIT_POLICY"] == M_EXIT_V1
    monkeypatch.setenv("LIVE_V6_BUNDLE_MARGIN", "pooled")
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "market")
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    strategy = BundleV5(market=Market())
    strategy.on_start(SimpleNamespace())
    assert strategy.cfg.risk_pct == (2, 0, 0, 22) and strategy.cfg.m_short_only and strategy.cfg.m_exit_policy == M_EXIT_V1
    b = strategy.drv.book
    b.regime = lambda _: 0
    assert b.exchange_exits and b.m_short_only and b.m_exit_policy == M_EXIT_V1
    long_, short = _enter(b, [mcand(sd=1.0, stop=99.0, sym="ETHUSDT"), mcand()])
    assert (long_["type"], long_["reason"]) == ("skip", "m_long_off")
    assert short["type"] == "enter" and short["h_exit"] == M_EXIT_V1_TERMS
    assert short["qty"] * short["dist"] <= .02 * b.capital
    assert short["qty"] * short["dist"] == pytest.approx(.02 * b.capital / 1.14, rel=.02)
    seen = []
    port = EnginePort()
    port.observe = lambda kind, **kw: seen.append((kind, kw))
    port.handle([long_, short], 900, SimpleNamespace(notes=[], macro_status="loaded", _last_macro_minute=None,
                                                     enabled=["M"], _macro_at={}, m=None))
    intent, = port.take()
    assert intent["side"] == -1 and intent["fixed"]["h_exit"] == M_EXIT_V1_TERMS and intent["cid"] == f"M-{BTC}-900"
    assert ("book_skip", "m_long_off") in [(k, kw.get("reason")) for k, kw in seen]


# ── review 2026-12-03 ──
def test_partly_filled_far_tp_seen_with_a_stale_flat_read_does_not_arm_breakeven(offline):
    """Codex #5: the whole-qty TP is only partly filled and one position read says flat by mistake. That is not TP1 done -
    with it marked done, the still-open remainder got its stop moved to breakeven, the very thing m_exit_v1 removes."""
    eng = _bundle_eng(offline, **TP)
    j = m_short(eng)
    ex = offline.inner
    [t] = _tps(offline)
    ex.algos.pop(t["id"])
    ex._algo_end(t, "FINISHED", "9001", D(30), D(t["stop_price"]))       # the triggered market child filled 30 of 100
    ex._fill(DOGE, D(30), D(t["stop_price"]), "9001")
    ex.price[DOGE] = D(t["stop_price"])

    def flat_once(read, symbols):
        rows = read(symbols)
        rows[DOGE] = dict(rows[DOGE], amt=D(0))
        return rows
    offline.fx.inject("positions", flat_once, 1, match=lambda symbols: DOGE in symbols)
    eng.reconcile()
    eng.reconcile()
    j = eng.st["pos"][DOGE]
    assert offline.amt(DOGE) == -70
    assert not j.get("tp1_done") and not j.get("be_done")
    assert [D(s["stop_price"]) for s in _stops(offline)] == [D("0.152")]
    assert not any("본절" in m for m in offline.notifiers[-1].sent)


@pytest.mark.parametrize("risk", [(2, 0, 0, 0), (2, 0, 8, 22)])
def test_m_forming_bar_not_yet_published_is_retried_not_invalid(risk, monkeypatch):
    """Codex #8b: a few seconds into minute t+15 REST has not published the forming 1m bar yet (as R on 2026-11-30). M
    took that for the research gap, reported invalid_minutes and committed the minute - the release was lost. Missing
    now = retry the minute; a real gap (the ok=False filler) stays invalid_minutes."""
    from .test_bundle_v5 import EVENT, SynthMarket
    records = []
    port, market = EnginePort(), SynthMarket()
    port.observe = lambda stage, **kw: records.append(dict(stage=stage, **kw))
    cfg = BundleConfig(atomic=True, risk_pct=risk, margin="pooled", m_short_only=True, m_exit_policy=M_EXIT_V1)
    driver = BundleDriver(market, port, cfg, macro=[(EVENT, "NFP", "nfp")], regime=lambda i: 0.0)
    i = EVENT + 15
    market.now = i
    monkeypatch.setattr(driver, "_retest_step", lambda sym, k: None)
    monkeypatch.setattr(driver, "_h_signal", lambda k: None)
    full = market.bar
    state = {"bar": None}                                              # None: not published · "gap": ok=False filler

    def bar_(s, k, forming=False):
        if k != i or state["bar"] == "ok":
            return full(s, k, forming)
        return None if state["bar"] is None else dict(full(s, k, forming), ok=False)
    monkeypatch.setattr(market, "bar", bar_)

    def m_checks():
        done = [r for r in records if r["stage"] == "minute_complete"]
        return [c["why"] for c in done[-1]["checks"] if c["comp"] == "M"] if done else []
    assert not driver.process(i) and driver.next_i != i + 1 and not m_checks()   # retried, nothing reported
    assert [r["stage"] for r in records].count("minute_retry") >= 1 and not port.take()
    state["bar"] = "ok"
    assert driver.process(i) and driver.next_i == i + 1
    assert "invalid_minutes" not in m_checks() and len(m_checks()) == 2
    driver2 = BundleDriver(market, port, cfg, macro=[(EVENT, "NFP", "nfp")], regime=lambda i: 0.0)
    monkeypatch.setattr(driver2, "_retest_step", lambda sym, k: None)
    monkeypatch.setattr(driver2, "_h_signal", lambda k: None)
    state["bar"] = "gap"
    assert driver2.process(i)
    assert m_checks() == ["invalid_minutes"] * 2                       # a real gap: unchanged research behaviour


def test_adverse_short_entry_slippage_is_recorded_as_positive(offline):
    """Codex #13: a short filled BELOW the signal price is worse, a long filled above it is worse - both positive bp."""
    eng = _bundle_eng(offline, **TP)
    it = _intent(eng, side=-1, stop="0.152", cid=f"M-{DOGE}-1")
    it["signal_px"] = 0.1515                                           # model sold at 0.1515, the fill is 0.15
    eng.execute([it])
    j = eng.st["pos"][DOGE]
    want = float((D("0.1515") - D(j["entry_px"])) / D("0.1515") * 10000)
    assert want > 0 and j["slip_bp"] == pytest.approx(want, abs=.01)
    assert eng.meta["slip_bp"][-1] == pytest.approx(want, abs=.01)
