"""B: gated 72 h-low breakdown short (2026-12-04, research/tradebot/short_retro/breakdown_design, entry B / gate G1).

BTC / ETH only. Armed on the hour when BTC's daily close < its 50-day mean and the symbol's 4h close < its 4h EMA50 and the
hour closed above the lowest low of the last 72 completed 1h bars. The first 1m close below that line → market short at
the next minute's open, stop = line + 1 × 1h ATR placed with the entry. Exits: the stop, the hourly 3 ATR trail from the
lowest low, the 72 h limit; one far whole-qty TP (+15R) only. 12 h without a new arming after a close. Off unless
LIVE_V6_BUNDLE_RISK_PCT has B > 0. Offline only."""
import logging
import math
from decimal import Decimal as D

import numpy as np
import pandas as pd
import pytest

from live_v6.strategies import bundle_v5_signals as SG
from live_v6.strategies.bundle_v5 import BundleConfig, BundleDriver, EnginePort, Market, sizing_from_env
from live_v6.strategies.bundle_v5_core import (B_EXIT_V1, B_EXIT_V1_TERMS, EXIT_TERMS, FIXED_RISK_MULT, GN,
                                               M_EXIT_V1_TERMS, Book, Cand, fixed_fraction_weights)
from .test_bundle_tp import TP, _stops, _tps
from .test_bundle_v5 import _bundle_eng, _intent
from .test_bundle_v5_sizing import _Tripwire, _book, _cand, _enter
from .test_faults import DOGE

BTC, ETH = "BTCUSDT", "ETHUSDT"
TH = 20000 * 1440 + 600                 # an hour boundary (10:00 UTC)
ON = {"LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:2", "LIVE_V6_BUNDLE_MARGIN": "pooled",
      "LIVE_V6_BUNDLE_B_EXIT_POLICY": B_EXIT_V1, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "1"}
TP = dict(TP, enable_short=True)        # as live_settings("bundle_v5")


class BMarket(Market):
    """Flat at 100.5 above a 72 h low of 100.0 with a 1h ATR of exactly 1.0; both gates open. Tests overwrite single
    1m bars (`m1`), hide them (`missing`) or flip a gate."""

    def __init__(self):
        self.m1 = {}                    # (sym, minute) → bar fields
        self.missing = set()            # (sym, minute) not published yet
        self.daily_down = True          # BTC daily close under its 50-day mean
        self.h4_down = {BTC: True, ETH: True}
        self.h1_last = {}               # (sym, hour boundary) → fields of the hour bar closing there
        self.h1_late = set()            # hour boundaries whose 1h bar is not published yet
        self.h4_late = False
        self.no_daily = False
        self.gap = None                 # (interval, k): the bar k places before the last one is missing
        self.short = {}                 # interval → only this many of the latest bars are returned
        self.mark_missing = set()
        self.reads = []

    def bar(self, sym, i, forming=False):
        self.reads.append(("bar", sym, i))
        if (sym, i) in self.missing:
            return None
        return dict(dict(t=i, o=100.5, h=100.5, l=100.5, c=100.5, qv=1e6, ok=True), **self.m1.get((sym, i), {}))

    def mark(self, sym, i, forming=False):
        return None if (sym, i) in self.mark_missing else self.bar(sym, i, forming)

    def funding(self, sym, i):
        return 0.0

    def klines(self, sym, interval, end_i, n):
        self.reads.append(("klines", sym, interval, end_i))
        out = self._klines(sym, interval, end_i - end_i % interval)
        if self.gap and self.gap[0] == interval:
            k = len(out) - 1 - self.gap[1]
            out = out[:k] + out[k + 1:]
        return out[-self.short[interval]:] if interval in self.short else out

    def _klines(self, sym, interval, end):
        if interval == 1440:
            assert sym == BTC
            cs = [200.0 - k if self.daily_down else 100.0 + k for k in range(60 if not self.no_daily else 59)]
            return [dict(t=end - (60 - k) * 1440, o=c, h=c, l=c, c=c) for k, c in enumerate(cs)]
        if interval == 240:
            m = 150 if not self.h4_late else 149
            cs = [200.0 - k if self.h4_down[sym] else 100.0 + k for k in range(m)]
            return [dict(t=end - (150 - k) * 240, o=c, h=c, l=c, c=c) for k, c in enumerate(cs)]
        assert interval == 60
        out = [dict(t=end - (100 - k) * 60, o=100.5, h=101.0, l=100.0, c=100.5) for k in range(100)]
        out[-1].update(self.h1_last.get((sym, end), {}))
        return out[:-1] if end in self.h1_late else out

    def filters(self, sym):
        return (0.001, 0.001, 5.0, 0.01)

    def perpetuals(self):
        return {}

    def brk(self, sym, i, px=99.9):
        """Minute i closes at px; the next minute opens there."""
        self.m1[(sym, i)] = dict(l=px, c=px)
        self.m1.setdefault((sym, i + 1), {}).update(o=px, h=max(px, 100.5))


class Port(EnginePort):
    def __init__(self):
        super().__init__()
        self.acts, self.seen, self.events = [], [], []
        self.observe = lambda stage, **kw: self.events.append(dict(stage=stage, **kw))

    def handle(self, acts, i, drv):
        self.acts += acts
        self.seen += list(drv.notes)
        super().handle(acts, i, drv)


def bcfg(risk=2.0, cap=1.0, atomic=True, core=(0, 0, 0, 0), capital=1000.0):
    return BundleConfig(atomic=atomic, capital=capital, risk_pct=core, margin="pooled", b_risk_pct=risk,
                        b_notional_cap=cap if risk > 0 else None, b_exit_policy=B_EXIT_V1 if risk > 0 else None)


def bdrv(market=None, **kw):
    m = market or BMarket()
    port = Port()
    return BundleDriver(m, port, bcfg(**kw), regime=lambda i: 0.0), m, port


def run(drv, a, b):
    for i in range(a, b + 1):
        assert drv.process(i), i


def enters(port):
    return [a for a in port.acts if a["type"] == "enter"]


def whys(port, sym=BTC):
    return [n["why"] for n in port.seen if n["comp"] == "B" and n["sym"] == sym]


# ───────────────────────── signal ─────────────────────────
def test_first_close_below_the_72h_low_enters_short_at_the_next_open_with_the_stop():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 5)
    assert not enters(port) and whys(port) == ["armed"]            # the break minute is still forming
    run(drv, TH + 6, TH + 6)
    [a] = enters(port)
    c = a["cand"]
    assert (c.cid, c.g, c.sym, c.sd, c.i, c.L) == (f"B-{BTC}-{TH + 6}", 4, BTC, -1.0, TH + 6, 20.0)
    assert a["stop"] == 101.0 and a["entry"] == pytest.approx(99.9 * .9998)      # line 100 + 1 ATR; open, 2 bp worse
    assert a["h_exit"] == B_EXIT_V1_TERMS and c.info == dict(level=100.0, atr=1.0, ref=99.9)
    [it] = port.take()
    assert (it["type"], it["sym"], it["side"], it["cid"]) == ("enter", BTC, -1, f"B-{BTC}-{TH + 6}")
    assert it["fixed"] == {"qty": a["qty"], "stop_px": 101.0, "lev": 20, "h_exit": B_EXIT_V1_TERMS}
    assert [(e["component"], e["side"]) for e in port.events if e["stage"] == "intent"] == [("B", -1)]
    assert whys(port)[-1] == "" and [n for n in port.seen if n.get("signal")][0]["cid"] == c.cid
    assert not [x for x in port.acts if x["cand"].sym == ETH]      # ETH did not break


def test_only_btc_and_eth():
    assert SG.B_SYMS == (BTC, ETH)
    drv, m, port = bdrv()
    for s in SG.S:
        m.brk(s, TH + 5)
    run(drv, TH + 1, TH + 6)
    assert sorted(a["cand"].sym for a in enters(port)) == [BTC, ETH]
    assert [a["cand"].sym for a in enters(port)] == [BTC, ETH]     # research symbol order


@pytest.mark.parametrize("gate,why", [("daily", "gate_btc_daily"), ("h4", "gate_4h")])
def test_each_gate_alone_blocks_the_signal(gate, why):
    drv, m, port = bdrv()
    if gate == "daily":
        m.daily_down = False
    else:
        m.h4_down[BTC] = False
    m.brk(BTC, TH + 5)
    m.brk(ETH, TH + 5)
    run(drv, TH + 1, TH + 6)
    assert whys(port) == [why] and not [a for a in enters(port) if a["cand"].sym == BTC]
    # the 4h gate is the symbol's own: ETH still enters; the BTC daily gate closes both
    assert [a["cand"].sym for a in enters(port)] == ([] if gate == "daily" else [ETH])


def test_gate_definitions():
    falling, rising = [200.0 - k for k in range(60)], [100.0 + k for k in range(60)]
    assert SG.b_gate_daily(falling) and not SG.b_gate_daily(rising)
    assert not SG.b_gate_daily(falling[:49])                        # 50 completed days are needed
    assert not SG.b_gate_daily([100.0] * 50)                        # equal to the mean is not below it
    bars = lambda cs: [dict(c=c) for c in cs]                       # noqa: E731
    down, up = [300.0 - k for k in range(150)], [100.0 + k for k in range(150)]
    assert SG.b_gate_4h(bars(down)) and not SG.b_gate_4h(bars(up))
    assert not SG.b_gate_4h(bars(down[:100])) and SG.b_gate_4h(bars(down[:101]))   # EMA warm-up: 100 bars
    ema = pd.Series(down).ewm(span=50, adjust=False).mean().iloc[-1]
    assert SG.ewm_mean(down, 2 / 51)[-1] == pytest.approx(ema, rel=1e-12)
    arm = SG.b_arm([dict(o=100.5, h=101.0, l=100.0, c=100.5)] * 80, falling, bars(down))
    assert arm == dict(armed=True, why="", level=100.0, atr=1.0)
    assert SG.b_arm([], rising, bars(down))["why"] == "gate_btc_daily"
    assert SG.b_arm([], falling, bars(up))["why"] == "gate_4h"


# ───────────────────────── the 72 h low ─────────────────────────
def test_line_is_the_low_of_the_last_72_completed_hours():
    h1 = [dict(o=100.5, h=101.0, l=100.0, c=100.5) for _ in range(80)]
    h1[-73]["l"] = 90.0                                             # 73 hours back: outside
    assert SG.b_line(h1)["level"] == 100.0
    h1[-72]["l"] = 95.0                                             # the 72nd bar back is the oldest one inside
    assert SG.b_line(h1)["level"] == 95.0
    h1[-1].update(l=94.0, c=94.5)                                   # the hour that just closed is inside
    assert SG.b_line(h1)["level"] == 94.0 and SG.b_line(h1)["armed"]
    h1[-1]["c"] = 94.0                                              # closed on the line: not above it → not armed
    assert (SG.b_line(h1)["armed"], SG.b_line(h1)["why"]) == (False, "closed_on_line")
    assert SG.b_line(h1[:71])["why"] == "short_history"


def test_current_hour_is_not_in_the_line_and_a_close_on_the_line_is_no_break():
    drv, m, port = bdrv()
    m.m1[(BTC, TH + 2)] = dict(l=99.0)                              # a wick of the forming hour: the line stays 100
    m.m1[(BTC, TH + 3)] = dict(l=100.0, c=100.0)                    # equal to the line
    run(drv, TH + 1, TH + 10)
    assert not enters(port)
    m.brk(BTC, TH + 10, px=99.99)
    run(drv, TH + 11, TH + 11)
    [a] = enters(port)
    assert a["cand"].info["level"] == 100.0 and a["cand"].i == TH + 11


def test_only_the_first_break_of_an_hour_and_a_new_line_every_hour():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5, px=101.2)                                    # next open 101.2 ≥ stop 101: bd.py skips the hour
    m.m1[(BTC, TH + 5)] = dict(l=99.9, c=99.9)
    for k in (TH + 20, TH + 21):
        m.m1[(BTC, k)] = dict(l=99.8, c=99.8)                       # below the line again in the same hour
    run(drv, TH + 1, TH + 60)
    assert not enters(port) and "open_above_stop" in whys(port)
    # next hour: its own arming. The hour closed at 99.5 above a new low of 99.0 → line 99.0, then a break of it
    m.h1_last[(BTC, TH + 60)] = dict(l=99.0, c=99.5)
    m.brk(BTC, TH + 70, px=98.9)
    run(drv, TH + 61, TH + 71)
    [a] = enters(port)
    assert a["cand"].info["level"] == 99.0 and a["stop"] == pytest.approx(99.0 + 1 + 1 / 14, abs=.011)   # TR 2 → ATR
    assert a["cand"].i == TH + 71


def test_break_in_the_last_minute_of_the_hour_enters_at_the_first_minute_of_the_next():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 59)
    run(drv, TH + 1, TH + 60)
    [a] = enters(port)
    assert a["cand"].i == TH + 60 and a["cand"].info["level"] == 100.0


# ───────────────────────── sizing ─────────────────────────
def test_quantity_is_risk_over_the_planned_stop_distance_capped_at_the_wallet_per_symbol():
    drv, m, port = bdrv(risk=2.0, cap=5.0)
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    [a] = enters(port)
    assert a["qty"] == pytest.approx(math.floor(.02 * 1000 / (101.0 - 99.9) / .001 + 1e-9) * .001)   # 18.181
    drv, m, port = bdrv(risk=2.0, cap=1.0)
    m.brk(BTC, TH + 5)
    m.brk(ETH, TH + 5)
    run(drv, TH + 1, TH + 6)
    b, e = enters(port)
    assert b["qty"] == pytest.approx(10.01) and b["qty"] * 99.9 <= 1000 < (b["qty"] + .001) * 99.9
    # each symbol has its own 1 × wallet: ETH is sized on the wallet after BTC's fee and open loss, not on what is left
    assert e["qty"] == pytest.approx(b["qty"], abs=.01) and e["qty"] * 99.9 > .999 * e["wallet"]
    assert b["side_factor"] == 1.0


def test_too_small_an_order_is_refused_with_its_reason():
    drv, m, port = bdrv(capital=4.0)
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    assert [(a["type"], a["reason"]) for a in port.acts] == [("skip", "min_order")] and not port.take()
    assert drv.book.skips == {"B:min_order": 1}


def bcand(sym=BTC, i=900, ref=99.9, sl=101.0, o=100.0):
    return Cand(cid=f"B-{sym}-{i}", g=4, sym=sym, i=i, sd=-1.0, e=o * .9998, sl=sl, tp=0., L=20., step=0.001, minq=0.001,
                minn=5.0, tick=0.01, last=i + 4320, info=dict(level=sl - 1.0, atr=1.0, ref=ref))


def bbook(core=(2, 0, 8, 22), risk=2.0, cap=1.0, policy=B_EXIT_V1, capital=1000.0):
    b = _book(core, capital=capital)
    b.b_risk_pct, b.b_notional_cap, b.b_exit_policy = risk, cap, policy
    return b


def bar(o=100.0, hi=100.0, lo=100.0, c=100.0, atr=float("nan"), mark_hi=None):
    return [o, hi, lo, c, o, hi if mark_hi is None else mark_hi, lo, c, 0.0, atr, 1e9, 100.0]


def test_other_sleeves_position_on_the_symbol_blocks_b_and_the_reason_is_logged(caplog):
    b = bbook()
    [r] = _enter(b, [_cand(2, BTC, 900, 99.0)])
    assert r["type"] == "enter"
    acts = _enter(b, [bcand(i=901)], i=901)
    assert [(a["type"], a["reason"]) for a in acts] == [("skip", "conflict")] and b.skips["B:slot"] == 1
    port = EnginePort()
    with caplog.at_level(logging.INFO, logger="live_v6.bundle_v5"):
        port.handle(acts, 901, type("Drv", (), {"notes": []})())
    assert not port.take() and f"B {BTC} (conflict)" in caplog.text
    # and the other way round: a B short on the symbol blocks the R long (one position per symbol)
    b = bbook()
    [s] = _enter(b, [bcand()])
    assert s["type"] == "enter"
    [r] = _enter(b, [_cand(2, BTC, 901, 99.0)], i=901)
    assert (r["type"], r["reason"]) == ("skip", "conflict")


def test_b_risk_is_outside_the_total_of_the_other_components():
    small, huge = bbook(), bbook()
    for b in (small, huge):
        _enter(b, [bcand(sym=ETH)])
    huge.positions()[0][1]["dist"] = 1e6                            # counted, this would leave no risk room at all
    h = _cand(3, DOGE, 901, 80.0, L=2.0)
    [a] = _enter(small, [h], i=901)
    [b] = _enter(huge, [h], i=901)
    assert a["type"] == "enter" and a == b
    counted = bbook()
    _enter(counted, [_cand(0, ETH, 900, 99.0, L=20.0)])
    counted.positions()[0][1]["dist"] = 1e6                         # the same held by M does block the next entry
    [c] = _enter(counted, [h], i=901)
    assert c["type"] == "skip" and c["reason"] in ("risk_cap", "min_order")


def test_no_free_margin_and_a_stop_beyond_the_liquidation_buffer_are_refused():
    b = bbook(cap=5.0)
    [h] = _enter(b, [_cand(3, DOGE, 900, 80.0, L=2.0)])
    assert h["type"] == "enter"
    b.positions()[0][1]["q"] *= 8.5                                 # the account's margin is all but used
    [a] = _enter(b, [bcand(i=901)], i=901)
    assert (a["type"], a["reason"]) == ("skip", "margin") and b.skips["B:margin"] == 1
    [ok] = _enter(bbook(cap=5.0), [bcand(i=901)], i=901)            # the same candidate with free margin enters
    assert ok["type"] == "enter"
    [a] = _enter(bbook(), [bcand(sl=103.0)])                        # stop 3 % away at 20x: closer to liquidation than 2 stops
    assert (a["type"], a["reason"]) == ("skip", "liq_buffer")


def test_owner_halt_blocks_b_as_any_other_entry():
    b = bbook()
    b.lo, b.halt = 899, True
    [a] = [x for x in b.open_minute(901, lambda c, k: bar(), [bcand(i=901)]) if x["type"] == "skip"]
    assert a["reason"] == "owner_halt"


# ───────────────────────── exits ─────────────────────────
def held(b=None, i=900):
    b = b or bbook()
    [a] = _enter(b, [bcand(i=i)], i=i)
    assert a["type"] == "enter" and a["h_exit"] == B_EXIT_V1_TERMS
    return b, a


def step(b, i, row):
    acts = b.close_minute(i, lambda c, k: row)
    if b.positions():
        b.open_minute(i + 1, lambda c, k: row, [])
    return acts


def test_initial_stop_is_the_line_plus_one_atr_and_fires_on_the_entry_bar_too():
    b, a = held()
    assert a["stop"] == 101.0 and a["dist"] == pytest.approx(101.0 - 100.0 * .9998)
    [x] = step(b, 900, bar(hi=101.0))
    assert (x["type"], x["reason"]) == ("exit", "stop") and x["trade"]["raw_exit"] == 101.0 and not b.positions()
    assert b.lastclose == {f"4:{BTC}": 900} and b.realized[4] == pytest.approx(x["trade"]["net_pnl"])


def test_trail_is_lowest_low_plus_3_atr_and_moves_on_the_hour_only():
    b, a = held(i=900)                                             # 900 % 60 == 0: the hour ends with minute 959
    for i in range(900, 959):
        assert not step(b, i, bar(o=98.0, hi=98.0, lo=97.0, c=98.0))        # a new low, but not on the hour
    [(_, s)] = b.positions()
    assert s["best"] == 97.0 and s["sl"] == 101.0
    [x] = step(b, 959, bar(o=98.0, hi=98.0, lo=96.5, c=98.0, atr=1.2))     # ATR of the hour that just closed
    assert x["type"] == "stop" and x["old"] == 101.0 and x["stop"] == pytest.approx(96.5 + 3 * 1.2)
    assert not step(b, 960, bar(o=98.0, hi=100.0, lo=98.0, c=98.0))        # under the trailed stop 100.1
    acts = step(b, 961, bar(o=98.0, hi=100.2, lo=98.0, c=98.0))
    assert [(x["type"], x.get("reason")) for x in acts] == [("exit", "stop")] and acts[0]["trade"]["raw_exit"] == pytest.approx(100.1)
    # never looser: a higher low + a wider ATR leaves the stop where it is
    b, a = held(i=900)
    for i in range(900, 959):
        step(b, i, bar(o=99.0, hi=99.0, lo=99.0, c=99.0))
    assert not step(b, 959, bar(o=99.0, hi=99.0, lo=99.0, c=99.0, atr=2.0))
    assert b.positions()[0][1]["sl"] == 101.0


def test_no_fixed_target_before_15r_then_one_whole_quantity_take_profit():
    b, a = held()
    e, d, q = a["entry"], a["dist"], a["qty"]
    assert not step(b, 900, bar(lo=e - 5 * d))                     # +5R: nothing taken, nothing moved
    assert b.positions()[0][1]["q"] == q and b.positions()[0][1]["sl"] == 101.0
    acts = step(b, 901, bar(lo=e - 15 * d - .5))
    assert [x["type"] for x in acts] == ["partial_tp", "exit"] and acts[0]["qty"] == q and acts[1]["reason"] == "take_profit"
    live, a = held(bbook())
    live.exchange_exits = True                                     # live: the exchange TP order does this, not the book
    assert not step(live, 900, bar(lo=a["entry"] - 16 * a["dist"]))


def test_72h_limit_closes_at_the_open_of_its_minute():
    b, a = held(i=900)
    for i in range(900, 900 + 4320):
        assert not step(b, i, bar()), i
    [x] = step(b, 900 + 4320, bar(o=100.3, hi=102.0))              # that minute's high is past the stop: still "time"
    assert (x["type"], x["reason"]) == ("exit", "time") and x["trade"]["raw_exit"] == 100.3
    assert not b.positions() and b.lastclose[f"4:{BTC}"] == 900 + 4320
    assert a["cand"].last == 900 + SG.B_HOLD_MIN == 900 + 4320


def test_no_new_arming_for_12_hours_after_a_close():
    for gap, entered in ((SG.B_COOL_MIN - 1, False), (SG.B_COOL_MIN, True)):
        drv, m, port = bdrv()
        drv.book.lastclose[f"4:{BTC}"] = TH - gap                   # the armed hour must start ≥ 720 min after the close
        m.brk(BTC, TH + 5)
        run(drv, TH + 1, TH + 6)
        assert bool(enters(port)) is entered and whys(port)[0] == ("armed" if entered else "cooldown")
    drv, m, port = bdrv()
    drv.book.lastclose[f"4:{ETH}"] = TH - 1                         # the wait is per symbol
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    assert [a["cand"].sym for a in enters(port)] == [BTC]


def test_while_b_holds_the_symbol_no_new_signal_is_made():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    m.h1_last[(BTC, TH + 60)] = dict(l=99.0, c=99.5)
    m.brk(BTC, TH + 70, px=98.9)
    run(drv, TH + 7, TH + 71)
    assert len(enters(port)) == 1 and whys(port)[-1] == "holding"
    assert not [a for a in port.acts if a["type"] == "skip"]


def test_driver_trails_with_the_atr_of_the_hour_that_just_closed():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    for k in range(TH + 6, TH + 60):
        m.m1[(BTC, k)] = dict(o=99.9, h=99.9, l=97.0, c=99.0)
    m.h1_last[(BTC, TH + 60)] = dict(h=100.5, l=97.0, c=99.0)       # TR 3.5 → ATR = 1 + 2.5 / 14
    run(drv, TH + 1, TH + 59)
    assert not [a for a in port.acts if a["type"] == "stop"]
    port.take()
    run(drv, TH + 60, TH + 60)
    [s] = [a for a in port.acts if a["type"] == "stop"]
    atr = 1 + 2.5 / 14
    assert s["i"] == TH + 59 and s["atr"] == pytest.approx(atr) and s["stop"] == pytest.approx(97.0 + 3 * atr, abs=.011)
    assert s["stop"] >= 97.0 + 3 * atr                              # a short's stop is rounded away from the price
    assert [it for it in port.take() if it["type"] == "stop"] == [{"type": "stop", "sym": BTC, "stop_px": s["stop"]}]


# ───────────────────────── off = nothing ─────────────────────────
def test_b_off_reads_no_data_and_changes_nothing():
    off = BundleDriver(_Tripwire(), port=None, cfg=BundleConfig(risk_pct=(0, 0, 0, 0), margin="pooled"))
    for i in (TH, TH + 1, TH + 59, TH + 60):
        assert off.signals(i) == [] and off.enabled == []
    with pytest.raises(AssertionError, match="data read: klines"):
        BundleDriver(_Tripwire(), port=None, cfg=bcfg()).signals(TH + 1)
    cfg = BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled")
    assert (cfg.b_risk_pct, cfg.b_notional_cap, cfg.b_exit_policy) == (0.0, None, None)
    drv = BundleDriver(Market(), EnginePort(), cfg, regime=lambda i: 0.0)
    assert drv.sizing == "고정 비율 M 2% D 0% R 8% H 22% · 증거금 pooled"      # the stored line of a run without B
    assert drv.book.b_risk_pct == 0 and drv.book.realized == [0.0] * 4
    assert not {"b_risk_pct", "b_notional_cap", "b_exit_policy"} & set(drv.book.state())
    b = _book((2, 0, 8, 22))
    [a] = _enter(b, [bcand()])
    assert (a["type"], a["reason"]) == ("skip", "disabled") and not b.positions()


def test_switching_b_on_does_not_change_what_the_other_sleeves_enter():
    """The same R / H candidates give the same actions with B configured and without (B off = the research engine is
    proven by the replay fixtures of test_bundle_v5.py / test_bundle_v5_sizing.py, which this change leaves untouched)."""
    cands = lambda: [_cand(2, DOGE, 900, 99.0), _cand(3, "XRPUSDT", 900, 80.0, L=2.0)]   # noqa: E731
    assert _enter(_book((2, 0, 8, 22)), cands()) == _enter(bbook(), cands())


def test_exit_terms():
    assert B_EXIT_V1_TERMS == {"name": "b_exit_v1", "tp1_r": 15.0, "tp1_frac": 1.0, "tp2_r": None}
    assert EXIT_TERMS[B_EXIT_V1] == B_EXIT_V1_TERMS and B_EXIT_V1_TERMS != M_EXIT_V1_TERMS and GN[4] == "B"


# ───────────────────────── configuration ─────────────────────────
def test_env_parsing():
    cfg = BundleConfig(**sizing_from_env(ON))
    assert (cfg.risk_pct, cfg.b_risk_pct, cfg.b_notional_cap, cfg.b_exit_policy) == ((2, 0, 8, 22), 2.0, 1.0, B_EXIT_V1)
    off = BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22", "LIVE_V6_BUNDLE_MARGIN": "pooled"}))
    assert off.b_risk_pct == 0 and off.risk_pct == (2, 0, 8, 22)
    zero = BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_RISK_PCT": " b:0 , M:2,D:0,R:8,H:22", "LIVE_V6_BUNDLE_MARGIN": "pooled"}))
    assert zero.b_risk_pct == 0 and zero.risk_pct == (2, 0, 8, 22)
    assert BundleConfig(**sizing_from_env({})).b_risk_pct == 0
    # a cap alone (B still off) is accepted, as R's cap is
    assert BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "1"})).b_notional_cap == 1.0


@pytest.mark.parametrize("bad", [
    {k: v for k, v in ON.items() if k != "LIVE_V6_BUNDLE_B_EXIT_POLICY"},        # would get the default +1R half TP
    {k: v for k, v in ON.items() if k != "LIVE_V6_BUNDLE_B_NOTIONAL_CAP"},
    {k: v for k, v in ON.items() if k != "LIVE_V6_BUNDLE_MARGIN"},               # sleeve margin: B has no sleeve
    {**ON, "LIVE_V6_BUNDLE_MARGIN": "sleeve"},
    {**ON, "LIVE_V6_BUNDLE_B_EXIT_POLICY": "nope"}, {**ON, "LIVE_V6_BUNDLE_B_EXIT_POLICY": ""},
    {**ON, "LIVE_V6_BUNDLE_B_EXIT_POLICY": "m_exit_v1"},
    {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "0"}, {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "6"},
    {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "-1"}, {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "one"},
    {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": ""}, {**ON, "LIVE_V6_BUNDLE_B_NOTIONAL_CAP": "nan"},
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:-1"}, {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:x"},
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:"}, {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:inf"},
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:2,B:2"}, {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,C:2"},
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,B:2"},                        # B never replaces one of the four
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22,B:0"},                   # a recipe for a sleeve that is off
    {**ON, "LIVE_V6_BUNDLE_RISK_PCT": "M:2,D:0,R:8,H:22"},
])
def test_bad_or_incomplete_settings_refuse_to_start(bad):
    with pytest.raises(ValueError):
        BundleConfig(**sizing_from_env(bad))


def test_direct_config_is_validated_too():
    for kw in (dict(b_risk_pct=2.0), dict(b_risk_pct=2.0, risk_pct=(2, 0, 8, 22), margin="pooled"),
               dict(b_risk_pct=2.0, risk_pct=(2, 0, 8, 22), margin="pooled", b_exit_policy=B_EXIT_V1),
               dict(b_risk_pct=2.0, risk_pct=(2, 0, 8, 22), b_exit_policy=B_EXIT_V1, b_notional_cap=1.0),
               dict(b_risk_pct=float("nan")), dict(b_risk_pct=-1.0), dict(b_risk_pct="2")):
        with pytest.raises(ValueError):
            BundleConfig(**kw)


def test_sizing_line_shows_b_and_the_start_log_says_when_it_is_off(caplog):
    with caplog.at_level(logging.INFO, logger="live_v6.bundle_v5"):
        on = BundleDriver(Market(), EnginePort(), BundleConfig(**sizing_from_env(ON)), regime=lambda i: 0.0)
    assert on.sizing.endswith(" · B 저점이탈 숏 2% 명목≤1배(종목별) 청산 b_exit_v1") and on.sizing in caplog.text
    assert "B 꺼짐" not in caplog.text
    assert (on.book.b_risk_pct, on.book.b_notional_cap, on.book.b_exit_policy) == (2.0, 1.0, B_EXIT_V1)
    again = BundleDriver(Market(), EnginePort(), BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled"),
                         state=on.state_dict(), regime=lambda i: 0.0)
    assert again.book.b_risk_pct == 0 and again.sizing_was == on.sizing != again.sizing      # config, not state
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="live_v6.bundle_v5"):
        BundleDriver(Market(), EnginePort(), BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled"), regime=lambda i: 0.0)
    assert "bundle sizing: 고정 비율 M 2% D 0% R 8% H 22% · 증거금 pooled · B 꺼짐" in caplog.text


# ───────────────────────── data not there yet = retry, never "no signal" ─────────────────────────
def retried(drv, port, i):
    n = len(port.events)
    assert not drv.process(i) and drv.next_i != i + 1
    assert [e["stage"] for e in port.events[n:]] in (["minute_retry"], [])       # reported once per (minute, reason)
    assert not port.acts and not port.take()
    return True


def test_missing_closed_minute_bar_is_retried_and_the_signal_still_comes():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 5)
    m.missing.add((BTC, TH + 5))                                   # the confirming bar is not published yet
    assert retried(drv, port, TH + 6) and retried(drv, port, TH + 6)
    assert port.events[-1] == dict(stage="minute_retry", minute=TH + 6, reason="data_not_ready")
    m.missing.clear()
    assert drv.process(TH + 6)
    assert [a["cand"].cid for a in enters(port)] == [f"B-{BTC}-{TH + 6}"]


def test_missing_forming_bar_of_the_entry_minute_is_retried():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 5)
    m.missing.add((BTC, TH + 6))
    assert retried(drv, port, TH + 6)
    m.missing.clear()
    assert drv.process(TH + 6) and len(enters(port)) == 1


@pytest.mark.parametrize("late", ["h1", "h4", "daily"])
def test_late_hourly_4h_or_daily_bars_are_retried(late):
    drv, m, port = bdrv()
    assert late != "daily" or TH % 1440 != 0
    if late == "h1":
        m.h1_late.add(TH)
    elif late == "h4":
        m.h4_late = True
    else:
        m.no_daily = True
    m.brk(BTC, TH + 1)
    assert retried(drv, port, TH + 1)
    m.h1_late.clear()
    m.h4_late = m.no_daily = False
    run(drv, TH + 1, TH + 2)
    assert [a["cand"].i for a in enters(port)] == [TH + 2] and whys(port)[0] == "armed"


def test_late_hour_bar_for_the_trail_is_retried_too():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 59)
    port.acts.clear()
    port.take()
    m.h1_late.add(TH + 60)                                         # the hour bar closing at TH+60 is not out yet
    assert retried(drv, port, TH + 60)
    m.h1_late.clear()
    assert drv.process(TH + 60)


@pytest.mark.parametrize("atomic", [True, False])
def test_real_gap_before_the_first_break_ends_the_hour(atomic):
    """What the gap minute closed at is unknown: a later close under the line is not known to be the first break."""
    drv, m, port = bdrv(atomic=atomic)
    m.brk(BTC, TH + 5)
    m.m1[(BTC, TH + 5)]["ok"] = False                              # the ok=False filler of a real gap
    m.m1[(BTC, TH + 8)] = dict(l=99.9, c=99.9)
    run(drv, TH + 1, TH + 60)
    assert not enters(port) and whys(port) == ["armed", "invalid_minutes"]
    m.brk(BTC, TH + 65)                                            # the next hour is armed afresh
    run(drv, TH + 61, TH + 66)
    assert [a["cand"].i for a in enters(port)] == [TH + 66]


def test_missing_bar_in_replay_is_a_gap_too():
    drv, m, port = bdrv(atomic=False)
    m.missing.add((BTC, TH + 3))
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 10)
    assert not enters(port) and "invalid_minutes" in whys(port)


def test_confirming_close_that_no_longer_stands_is_not_traded():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 5)
    m.missing.add((BTC, TH + 6))
    assert retried(drv, port, TH + 6)                              # the break was seen, the entry minute was not there
    m.missing.clear()
    m.m1[(BTC, TH + 5)] = dict(l=100.5, c=100.5)                   # ... and the bar now reads above the line
    drv.process(TH + 6)
    run(drv, drv.next_i, TH + 10)
    assert not enters(port) and not port.take()


@pytest.mark.parametrize("interval,back", [(60, 71), (60, 1), (240, 100), (1440, 49), (1440, 10)])
def test_hole_inside_the_bars_a_value_is_made_of_never_arms_and_is_named_every_hour(interval, back):
    """72 1h bars make the line, 101 4h bars the EMA gate (research warm-up 100), 50 daily closes the mean."""
    drv, m, port = bdrv()
    m.gap = (interval, back)
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 61)
    assert not enters(port) and whys(port) == ["bar_gap", "bar_gap"]


@pytest.mark.parametrize("interval,back", [(60, 72), (60, 95), (240, 101), (240, 140), (1440, 50), (1440, 58)])
def test_hole_older_than_the_bars_a_value_is_made_of_does_not_block(interval, back):
    """Review 2026-12-04: one 1h bar missing 995 hours back kept B unarmed for 41 days (4h: 166 days; a daily bar
    that is not even in the 50-day mean: 100 days). Only the unbroken run after the hole is used."""
    drv, m, port = bdrv()
    m.gap = (interval, back)
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    [a] = enters(port)
    assert whys(port)[0] == "armed" and a["cand"].info == dict(level=100.0, atr=1.0, ref=99.9) and a["stop"] == 101.0


def test_bars_before_a_hole_never_enter_a_value():
    bars = [dict(t=60 * k, o=100.5, h=101.0, l=100.0, c=100.5) for k in range(200)]
    assert SG.b_tail(bars, 60) is not bars and SG.b_tail(bars, 60) == bars and SG.b_tail([], 60) == []
    assert SG.b_tail(bars[:1], 60) == bars[:1]
    bars[99].update(l=1.0, h=500.0)                                 # a wild bar just before the hole
    holed = bars[:100] + bars[101:]
    assert SG.b_tail(holed, 60) == bars[101:] and len(SG.b_tail(holed, 60)) == 99
    assert SG.b_tail(bars[:150] + bars[151:199] + bars[199:], 60) == bars[151:]       # the LAST hole counts
    m = BMarket()
    m._klines = lambda sym, interval, end: holed if interval == 60 else BMarket._klines(m, sym, interval, end)
    drv = BundleDriver(m, Port(), bcfg(), regime=lambda i: 0.0)
    assert drv._b_bars(BTC, 60, 200 * 60, 1000) == bars[101:]
    assert SG.b_line(drv._b_bars(BTC, 60, 200 * 60, 1000)) == dict(armed=True, why="", level=100.0, atr=1.0)
    assert SG.B_NEED == {1440: 50, 240: 101, 60: 72}


@pytest.mark.parametrize("atomic", [True, False])
@pytest.mark.parametrize("interval,n", [(1440, 49), (240, 100), (60, 71)])
def test_history_too_short_for_the_calculation_is_named_and_read_again_the_next_hour(interval, n, atomic):
    """Review 2026-12-04: a reply whose last bar is right but that is too short was logged as gate_btc_daily /
    gate_4h - a closed gate (the daily one kept for the whole UTC day) that the data never showed. It is not
    DataNotReady either: the live market replays its cached reply to every retry, and a minute that cannot complete
    holds up every sleeve's stop updates."""
    drv, m, port = bdrv(atomic=atomic)
    m.short[interval] = n
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 60)                                      # the minutes go through, nothing is entered
    assert not enters(port) and whys(port) == ["short_history"]
    m.short[interval] = n + 1                                      # exactly enough the next hour
    m.brk(BTC, TH + 65)
    run(drv, TH + 61, TH + 66)
    assert [a["cand"].i for a in enters(port)] == [TH + 66] and whys(port)[1] == "armed"


def test_missing_mark_minute_of_a_held_short_is_retried_not_read_as_the_contract_bar():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    port.acts.clear()
    port.take()
    m.m1[(BTC, TH + 7)] = dict(h=102.0)                            # a contract wick over the stop 101
    m.mark_missing.add((BTC, TH + 7))                              # its mark minute is not published yet
    # the forming minute (only its open is read: funding / equity, no order) does not wait for the mark bar - a few
    # seconds into a minute REST often has none yet, and waiting would push every sleeve's minute to the next tick
    assert drv.process(TH + 7) and drv.book.positions() and not port.take()
    assert retried(drv, port, TH + 8) and drv.book.positions()     # the COMPLETED minute decides the exit: it waits
    m.mark_missing.clear()
    m.mark = lambda sym, i, forming=False: dict(t=i, o=99.9, h=99.9, l=99.9, c=99.9, ok=True)   # mark never got there
    run(drv, TH + 8, TH + 10)
    assert drv.book.positions() and not [a for a in port.acts if a["type"] == "exit"]


# ───────────────────────── exchange orders (FakeExchange) ─────────────────────────
def b_short(eng, stop="0.152", plan=B_EXIT_V1_TERMS, cid=f"B-{DOGE}-1", side=-1):
    it = _intent(eng, side=side, stop=stop, cid=cid)
    it["stop_dist"] = abs(.15 - float(stop))
    if plan is not None:
        it["fixed"]["h_exit"] = dict(plan)
    eng.execute([it])
    return eng.st["pos"].get(DOGE)


def test_stop_is_on_the_exchange_before_the_market_sell_and_stays_with_the_fill(offline, monkeypatch):
    eng = _bundle_eng(offline, **TP)
    seen = []
    orig = offline.inner.market

    def market(s, side, qty, cid, reduce_only=False, **k):
        if not reduce_only:
            seen.append((side, [dict(o) for o in offline.inner.open_orders(s) if (o["type"] or "").startswith("STOP")]))
        return orig(s, side, qty, cid, reduce_only, **k)
    monkeypatch.setattr(offline.inner, "market", market)
    j = b_short(eng)
    [(side, pre)] = seen
    assert side == "SELL" and len(pre) == 1 and pre[0]["side"] == "BUY" and pre[0]["reduce_only"]
    assert D(pre[0]["stop_price"]) == D("0.152")                    # armed before the entry order went out
    assert offline.amt(DOGE) == -100 and int(j["side"]) == -1 and j["h_exit"] == B_EXIT_V1_TERMS
    [s] = _stops(offline)
    assert s["side"] == "BUY" and s["close_position"] and D(s["stop_price"]) == D("0.152")
    e, r = D(j["entry_px"]), D(j["stop_px_entry"]) - D(j["entry_px"])
    [t] = _tps(offline)                                            # the only take-profit: whole quantity, 15R away
    assert t["side"] == "BUY" and t["reduce_only"] and D(t["qty"]) == 100 and j["tp"]["tp2"] is None
    assert D(t["stop_price"]) == eng.rules[DOGE].price(e - 15 * r, "down") < e
    eng.reconcile()
    assert len(_tps(offline)) == 1 and len(_stops(offline)) == 1 and not eng.in_manual(DOGE)


def test_no_partial_take_profit_and_no_breakeven_move_on_the_way_down(offline):
    eng = _bundle_eng(offline, **TP)
    j = b_short(eng)
    e, r = D(j["entry_px"]), D(j["stop_px_entry"]) - D(j["entry_px"])
    for mult in ("1", "3"):
        offline.inner.set_price(DOGE, e - D(mult) * r - D("0.00010"))
        eng.reconcile()
        eng.reconcile()
        j = eng.st["pos"][DOGE]
        assert offline.amt(DOGE) == -100 and not j.get("tp1_done") and not j.get("be_done")
        assert [D(s["stop_price"]) for s in _stops(offline)] == [D("0.152")] and len(_tps(offline)) == 1
    assert eng.move_stop(DOGE, e - r) == "ok"                       # the book's trail tightens the exchange stop
    assert [D(s["stop_price"]) for s in _stops(offline)] == [e - r] and len(_tps(offline)) == 1


def _flat_and_clean(offline, eng):
    return (offline.amt(DOGE) == 0 and offline.inner.open_orders(DOGE) == [] and DOGE not in eng.st["pos"]
            and not any(o["symbol"] == DOGE for o in offline.inner.algos.values()))


def test_stop_out_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    b_short(eng)
    offline.inner.set_price(DOGE, D("0.1521"))
    eng.reconcile()
    eng.reconcile()
    assert _flat_and_clean(offline, eng) and not eng.in_manual(DOGE)


def test_trailed_stop_out_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    b_short(eng)
    offline.inner.set_price(DOGE, D("0.145"))
    eng.execute([{"type": "stop", "sym": DOGE, "stop_px": 0.149}])
    assert [D(s["stop_price"]) for s in _stops(offline)] == [D("0.149")]
    offline.inner.set_price(DOGE, D("0.1491"))
    eng.reconcile()
    eng.reconcile()
    assert _flat_and_clean(offline, eng)


def test_time_limit_exit_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    b_short(eng)
    eng.execute([{"type": "exit", "sym": DOGE, "reason": "bundle_time"}])
    eng.reconcile()
    assert _flat_and_clean(offline, eng)


def test_far_take_profit_leaves_no_order(offline):
    eng = _bundle_eng(offline, **TP)
    b_short(eng)
    [t] = _tps(offline)
    offline.inner.set_price(DOGE, D(t["stop_price"]) - D("0.00010"))
    eng.reconcile()
    eng.reconcile()
    assert _flat_and_clean(offline, eng) and not eng.in_manual(DOGE)


def test_restart_does_not_duplicate_the_orders(offline):
    eng = _bundle_eng(offline, **TP)
    j = b_short(eng)
    eng2 = _bundle_eng(offline, **TP)
    eng2.reconcile()
    eng2.reconcile()
    assert [o["client_id"] for o in _tps(offline)] == [j["cid"] + "t1"] and len(_stops(offline)) == 1
    assert eng2.st["pos"][DOGE]["h_exit"] == B_EXIT_V1_TERMS


def test_live_strategy_refuses_b_with_a_resting_entry_mode(monkeypatch):
    from live_v6.strategies.bundle_v5 import BundleV5
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "postonly_timeout")
    with pytest.raises(ValueError, match="LIVE_V6_ENTRY_MODE=market"):
        BundleV5(market=Market(), cfg=bcfg())
    assert BundleV5(market=Market(), cfg=BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled")).cfg.b_risk_pct == 0
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "market")
    assert BundleV5(market=Market(), cfg=bcfg()).cfg.b_risk_pct == 2
    monkeypatch.delenv("LIVE_V6_ENTRY_MODE")
    assert BundleV5(market=Market(), cfg=bcfg()).cfg.b_risk_pct == 2


def test_b_short_without_its_recipe_is_refused_by_the_engine(offline):
    eng = _bundle_eng(offline, **TP)
    b_short(eng, plan=None)                                         # would get the +1R half take-profit
    assert offline.amt(DOGE) == 0 and not offline.inner.open_orders(DOGE)
    assert eng.meta["skip_log"][-1][2] == "h_exit_scope" and eng.strategy.failed[-1][1] == f"B-{DOGE}-1"


@pytest.mark.parametrize("cid,plan,side", [
    (f"B-{DOGE}-1", B_EXIT_V1_TERMS, 1),              # the recipe is for shorts
    (f"M-{DOGE}-1", B_EXIT_V1_TERMS, -1), (f"R-{DOGE}-1", B_EXIT_V1_TERMS, -1),
    (f"B-{DOGE}-1", M_EXIT_V1_TERMS, -1),
    (f"B-{DOGE}-1", dict(B_EXIT_V1_TERMS, tp1_r=1.0), -1)])
def test_recipe_scope_refused(offline, cid, plan, side):
    eng = _bundle_eng(offline, **TP)
    b_short(eng, stop="0.152" if side < 0 else "0.148", plan=plan, cid=cid, side=side)
    assert offline.amt(DOGE) == 0 and not offline.inner.open_orders(DOGE)
    assert eng.meta["skip_log"][-1][2] == "h_exit_scope"


def test_position_already_on_the_symbol_refuses_the_entry_and_touches_nothing(offline):
    eng = _bundle_eng(offline, **TP)
    eng.execute([_intent(eng, cid=f"R-{DOGE}-1")])                  # another sleeve's long
    assert offline.amt(DOGE) == 100
    orders = sorted(o["client_id"] for o in offline.inner.open_orders(DOGE))
    b_short(eng, cid=f"B-{DOGE}-2")
    assert offline.amt(DOGE) == 100                                 # not netted, not averaged
    assert sorted(o["client_id"] for o in offline.inner.open_orders(DOGE)) == orders
    assert int(eng.st["pos"][DOGE]["side"]) == 1 and D(eng.st["pos"][DOGE]["qty"]) == 100


# ───────────────────────── the research replay (bd.py entry B) on synthetic minutes ─────────────────────────
class TapeMarket(Market):
    """1m contract bars from arrays (minute 0 of the tape = M0); 1h bars are their aggregates; both gates open."""

    def __init__(self, m0, o, h, l, c):
        self.m0, self.o, self.h, self.l, self.c = m0, o, h, l, c
        self._h1 = {}

    def bar(self, sym, i, forming=False):
        k = i - self.m0
        if not 0 <= k < len(self.o):
            return None
        return dict(t=i, o=self.o[k], h=self.h[k], l=self.l[k], c=self.c[k], qv=1e9, ok=True)

    mark = bar

    def funding(self, sym, i):
        return 0.0

    def hour(self, end):
        if end not in self._h1:
            a = end - 60 - self.m0
            self._h1[end] = dict(t=end - 60, o=self.o[a], h=self.h[a:a + 60].max(), l=self.l[a:a + 60].min(), c=self.c[a + 59])
        return self._h1[end]

    def klines(self, sym, interval, end_i, n):
        end = end_i - end_i % interval
        if interval >= 240:                                         # falling 4h and daily closes: gate G1 open
            return [dict(t=end - (150 - k) * interval, o=1.0, h=1.0, l=1.0, c=300.0 - k) for k in range(150)]
        first = self.m0 + 60
        return [self.hour(e) for e in range(max(first, end - n * 60 + 60), end + 1, 60)]

    def filters(self, sym):
        return (1e-6, 1e-6, 1e-3, 1e-6)


def _bd_confirm(m0, mo, mh, ml, mc):
    """bd.py raw_trades(mode "B") and gcommon.hour_frame (atr, ll72), gate always open - transcribed, not imported."""
    n = len(mo)
    nh = n // 60
    T = m0 + 60 * (np.arange(nh) + 1)
    hh, hl, hc = mh[:nh * 60].reshape(nh, 60).max(1), ml[:nh * 60].reshape(nh, 60).min(1), mc[59:nh * 60:60]
    pc = np.r_[np.nan, hc[:-1]]
    tr = np.nanmax(np.c_[hh - hl, np.abs(hh - pc), np.abs(hl - pc)], axis=1)
    atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
    ll = pd.Series(hl).rolling(72).min().to_numpy()
    atr_at = dict(zip(T.tolist(), atr.tolist()))
    out, free_from, i = [], -1, 0
    while i < nh:
        t = int(T[i])
        x0 = t - m0
        if x0 >= n:
            break
        level = ll[i]
        if t < free_from or not np.isfinite(level) or not np.isfinite(atr[i]) or not hc[i] > level:
            i += 1
            continue
        stop0 = level + 1.0 * atr[i]
        hit = np.flatnonzero(mc[x0:x0 + 60] < level)
        if not len(hit) or x0 + int(hit[0]) + 1 >= n:
            i += 1
            continue
        xc = x0 + int(hit[0])
        xf = xc + 1
        raw = mo[xf]
        if raw >= stop0:
            i += 1
            continue
        stop, lowest, reason, x = stop0, ml[xf], None, xf + 1
        if mh[xf] >= stop:
            xr, xx, reason = stop, xf, "same_bar_stop"
        while reason is None:
            if x >= n:
                xx, xr, reason = n - 1, mc[n - 1], "data_end"
                break
            if (x + m0) % 60 == 0:
                a = atr_at.get(x + m0)
                if a is not None and np.isfinite(a):
                    stop = min(stop, lowest + 3.0 * a)
            if x >= xf + 4320:
                xx, xr, reason = x, mo[x], "time"
                break
            lim = min(((x + m0) // 60 + 1) * 60 - m0, xf + 4320, n)
            j = np.flatnonzero(mh[x:lim] >= stop)
            if len(j):
                xx = x + int(j[0])
                xr = max(stop, mo[xx])
                reason = "stop" if stop == stop0 else "trail"
                break
            lowest = min(lowest, ml[x:lim].min())
            x = lim
        out.append(dict(t_in=xf + m0, level=float(level), raw=float(raw), ref=float(mc[xc]), stop0=float(stop0),
                        t_out=xx + m0, xraw=float(xr), reason=reason, final_stop=float(stop)))
        free_from = xx + m0 + 720
        while i < nh and T[i] <= xx + m0:
            i += 1
    return out


@pytest.mark.parametrize("seed,drift,kinds", [(7, -2.0e-6, {"stop", "trail"}), (11, -6.0e-6, {"trail"}), (23, 0.0, {"stop"})])
def test_driver_and_book_replay_the_research_entry_b_trade_for_trade(seed, drift, kinds):
    """Entries (minute, line, stop, reference close), exits (minute, raw price, kind) and the final stop of the live code
    equal bd.py's on a random walk: 80 h of history, then 12 days. Stops differ by the tick rounding (1e-6) only."""
    rng = np.random.default_rng(seed)
    m0, n = TH - 80 * 60, (80 + 12 * 24) * 60
    c = 100.0 * np.exp(np.cumsum(rng.normal(drift, 4e-4, n)))
    o = np.r_[100.0, c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 1.5e-4, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 1.5e-4, n)))
    want = [t for t in _bd_confirm(m0, o, h, l, c) if t["reason"] != "data_end"]
    assert len(want) >= 4 and kinds <= {t["reason"] for t in want}

    acts = []
    port = type("Rec", (), {"handle": lambda self, a, i, drv: (acts.extend(a), drv.notes.clear())})()
    cfg = BundleConfig(atomic=False, capital=1e6, risk_pct=(0, 0, 0, 0), margin="pooled", b_risk_pct=.1, b_notional_cap=1.0,
                       b_exit_policy=B_EXIT_V1)
    drv = BundleDriver(TapeMarket(m0, o, h, l, c), port, cfg, regime=lambda i: 0.0)
    drv.book.exchange_exits = True                                  # the far TP is the exchange's; bd.py has none
    for i in range(TH, m0 + n):
        assert drv.process(i)
    assert not [a for a in acts if a["type"] == "skip"]
    for sym in (BTC, ETH):                                          # both symbols read the same tape
        _same_trades(sym, acts, want, _bd_confirm(m0, o, h, l, c))


def _same_trades(sym, acts, want, every):
    got_in = [a for a in acts if a["type"] == "enter" and a["cand"].sym == sym]
    got_out = [a for a in acts if a["type"] == "exit" and a["cand"].sym == sym]
    want_in = [t for t in every if t["t_in"] >= TH]
    assert [a["cand"].i for a in got_in] == [t["t_in"] for t in want_in]
    for a, t in zip(got_in, want_in):
        assert a["cand"].info["level"] == pytest.approx(t["level"], rel=1e-12)
        assert a["cand"].info["ref"] == t["ref"] and a["entry"] == pytest.approx(t["raw"] * .9998, rel=1e-12)
        assert 0 <= a["stop"] - t["stop0"] < 1.001e-6
    want_out = [t for t in want if t["t_in"] >= TH]
    assert len(got_out) == len(want_out) >= 4
    kind = {"same_bar_stop": "stop", "stop": "stop", "trail": "stop", "time": "time"}
    for a, t in zip(got_out, want_out):
        assert (a["i"], a["reason"]) == (t["t_out"], kind[t["reason"]])
        assert a["trade"]["raw_exit"] == pytest.approx(t["xraw"], abs=1.001e-6)
        assert 0 <= a["trade"]["final_stop"] - t["final_stop"] < 1.001e-6


# ───────────────────────── review 2026-12-04 ─────────────────────────
class Ctx:
    """What BundleV5 reads of the engine: the wallet, the position journals and the notifications."""

    def __init__(self):
        self.meta, self.st, self.protection_snapshot, self.marks = {}, {"pos": {}}, {}, {}

    def in_manual(self, sym):
        return False

    def now_ms(self):
        return 0


def live(m=None, state=None, ctx=None, **kw):
    from live_v6.strategies.bundle_v5 import BundleV5
    m = m or BMarket()
    s = BundleV5(state=state, market=m, cfg=bcfg(**kw))
    ctx = ctx or Ctx()
    s.on_start(ctx)
    s.drv._regime_fn = lambda i: 0.0                               # no BTC daily closes in BMarket
    return s, m, ctx


def bars_to(s, ctx, a, b):
    """One engine decision per minute a … b; returns every intent."""
    out = []
    for i in range(a, b + 1):
        out += s.on_bar_close(i * 60_000, ctx)
    return out


def test_entry_the_engine_refused_while_another_journal_is_on_the_symbol_frees_the_model_slot(offline):
    """The book closed the R long and opened the B short in one tick; the engine still carries the R journal (close
    not recorded yet). The refused B entry used to stay in the book as a position that does not exist: the symbol was
    blocked until the book's own stop / 72 h limit, then 12 h more."""
    eng = _bundle_eng(offline, **TP)
    eng.execute([_intent(eng, cid=f"R-{DOGE}-1")])
    assert offline.amt(DOGE) == 100
    eng.st["pos"][DOGE]["closing"] = True                            # the R close is under way / not recorded yet
    orders = sorted(o["client_id"] for o in offline.inner.open_orders(DOGE))
    it = _intent(eng, side=-1, stop="0.152", cid=f"B-{DOGE}-2")
    it["T"] = it["model_id"] = it["T"] + 1
    it["fixed"]["h_exit"] = dict(B_EXIT_V1_TERMS)
    eng.execute([it])
    assert offline.amt(DOGE) == 100 and sorted(o["client_id"] for o in offline.inner.open_orders(DOGE)) == orders
    assert eng.strategy.failed == [(DOGE, f"B-{DOGE}-2", "not_entered")]
    assert eng.meta["skip_log"][-1][1:3] == [DOGE, "position_exists"]          # and the reason is on record


def test_failed_step_of_the_very_entry_that_is_journaled_keeps_its_model_slot(offline):
    eng = _bundle_eng(offline, **TP)
    it = _intent(eng, side=-1, stop="0.152", cid=f"B-{DOGE}-1")
    it["fixed"]["h_exit"] = dict(B_EXIT_V1_TERMS)
    eng.execute([it])
    assert offline.amt(DOGE) == -100
    eng._entry_failed(DOGE, {"bundle_cid": f"B-{DOGE}-1", "model_id": eng.st["pos"][DOGE]["model_entry_open"]}, "x")
    eng._entry_failed(DOGE, {"bundle_cid": None}, "x")               # not a bundle entry: as before
    assert eng.strategy.failed == []
    eng.execute([it])                                                # the same intent again: refused, slot kept
    assert offline.amt(DOGE) == -100 and eng.strategy.failed == []


def test_strategy_frees_the_refused_slot_and_the_symbol_is_armed_again_the_next_hour():
    s, m, ctx = live()
    m.brk(BTC, TH + 5)
    [it] = [x for x in bars_to(s, ctx, TH + 1, TH + 6) if x["type"] == "enter"]
    assert s.drv.book.positions() and s.holds_entry(BTC, it["cid"], ctx)
    s.on_entry_failed(BTC, it["cid"], "not_entered", ctx)
    assert not s.drv.book.positions() and not s.drv.book.lastclose and not s.state["drv"]["book"]["lastclose"]
    m.brk(BTC, TH + 65)
    got = bars_to(s, ctx, TH + 7, TH + 66)
    assert [(x["type"], x["cid"]) for x in got] == [("enter", f"B-{BTC}-{TH + 66}")]


def test_trade_the_book_made_alone_while_catching_up_starts_no_12h_wait():
    """Paused for 9 minutes: the book enters at TH+6 and is stopped out at TH+8 by itself, the engine refuses the
    6-minute-old entry as late. No order ever existed - the next hour must be armed, not 'cooldown'."""
    s, m, ctx = live()
    bars_to(s, ctx, TH + 1, TH + 1)
    m.brk(BTC, TH + 5)
    m.m1[(BTC, TH + 8)] = dict(h=101.5)
    got = s.on_bar_close((TH + 10) * 60_000, ctx)                   # one tick catches up TH+2 … TH+10
    assert [x["type"] for x in got] == ["enter", "exit"]
    book = s.drv.book
    assert not book.positions() and book.lastclose == {f"4:{BTC}": TH + 8} and book.realized[4] < 0
    wallet = book.wallet
    # "not_entered" can be an entry that was filled and closed at once (stop rejected after the fill): a real close
    s.on_entry_failed(BTC, got[0]["cid"], "not_entered", ctx)
    assert book.lastclose == {f"4:{BTC}": TH + 8} and book.realized[4] < 0
    s.on_entry_failed(BTC, got[0]["cid"], "late", ctx)              # what engine.execute does with the old intent
    assert book.lastclose == {} and book.realized[4] == 0
    assert book.wallet == wallet                                    # the wallet is the exchange's (synced every minute)
    assert s.state["drv"]["book"]["lastclose"] == {}                # persisted
    s.on_entry_failed(BTC, got[0]["cid"], "late", ctx)              # a second call undoes nothing more
    assert book.realized[4] == 0
    m.brk(BTC, TH + 65)
    got = bars_to(s, ctx, TH + 11, TH + 66)
    assert [(x["type"], x["cid"]) for x in got] == [("enter", f"B-{BTC}-{TH + 66}")]


def test_undo_restores_an_earlier_real_close_and_a_real_close_is_never_undone():
    b = bbook()
    b.lastclose[f"4:{BTC}"] = 100                                   # an earlier, real close
    held(b, i=900)
    step(b, 900, bar(hi=101.0))                                     # the book's own stop-out
    assert b.lastclose[f"4:{BTC}"] == 900 and not b.unclose("B-ETHUSDT-900")
    assert b.unclose(f"B-{BTC}-900") and b.lastclose[f"4:{BTC}"] == 100 and not b.unclose(f"B-{BTC}-900")
    b, a = held()
    assert b.live_closed(BTC, 905, 101.0) and b.lastclose[f"4:{BTC}"] == 905
    assert not b.unclose(a["cand"].cid) and b.lastclose[f"4:{BTC}"] == 905
    b = bbook()
    held(b, i=900)
    step(b, 900, bar(hi=101.0))                                     # closed by the book alone (could be undone) ...
    held(b, i=901)
    assert b.live_closed(BTC, 905, 101.0)                           # ... then a later entry really closed
    assert not b.unclose(f"B-{BTC}-900") and b.lastclose[f"4:{BTC}"] == 905
    assert "b_undo" not in _book((2, 0, 8, 22)).state()             # a book without B: the stored state is what it was


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 0, 2), (1, 2, 0)])
def test_several_trades_the_book_made_alone_are_undone_in_any_order(order):
    b = bbook()
    b.lastclose[f"4:{BTC}"] = 100                                   # an earlier, real close
    cids = []
    for i in (900, 901, 902):                                       # a long catch-up: three book-only trades
        cids.append(held(b, i=i)[1]["cand"].cid)
        step(b, i, bar(hi=101.0))
        if i < 902:
            b.open_minute(i + 1, lambda c, k: bar(), [])
    assert b.lastclose[f"4:{BTC}"] == 902 and b.realized[4] < 0
    for n, k in enumerate(order):
        assert b.unclose(cids[k])
        left = [900 + j for j in sorted(set(order[n + 1:]))]
        assert b.lastclose[f"4:{BTC}"] == (left[-1] if left else 100)
    assert b.realized[4] == pytest.approx(0, abs=1e-12) and b.state()["b_undo"] == {BTC: []}
    assert Book(state=b.state(), weights=b.weights, regime=b.regime).lastclose == {f"4:{BTC}": 100}


def test_confirmed_unfilled_entry_is_undone_too_and_state_round_trips():
    b = bbook()
    held(b, i=900)
    step(b, 900, bar(hi=101.0))
    again = Book(state=__import__("json").loads(__import__("json").dumps(b.state())), weights=b.weights, regime=b.regime)
    assert again.unclose(f"B-{BTC}-900") and again.lastclose == {}


def test_exchange_close_starts_the_12h_wait():
    s, m, ctx = live()
    m.brk(BTC, TH + 5)
    [it] = [x for x in bars_to(s, ctx, TH + 1, TH + 6) if x["type"] == "enter"]
    assert s.on_live_closed(BTC, it["model_id"], "stop_loss", (TH + 20) * 60_000, ctx)
    assert not s.drv.book.positions() and s.drv.book.lastclose == {f"4:{BTC}": TH + 20}
    for h in (60, 720):                                             # armed hours TH+60 … TH+720 start < 720 min later
        m.brk(BTC, TH + h + 5)
    got = bars_to(s, ctx, TH + 21, TH + 726)
    assert not got and whys_live(s) == []                           # (notes are drained by the port)
    m.brk(BTC, TH + 785)                                            # the hour starting at TH+780 ≥ close + 720
    assert [x["cid"] for x in bars_to(s, ctx, TH + 727, TH + 786)] == [f"B-{BTC}-{TH + 786}"]


def whys_live(s):
    return list(s.drv.notes)


def test_stop_move_the_exchange_did_not_take_is_asked_for_again_every_minute():
    """The book moves a B stop once an hour and reports a move only when the value changes. A move the engine could
    not confirm stayed undone for the rest of the trade (and over a restart)."""
    s, m, ctx = live()
    m.brk(BTC, TH + 5)
    for k in range(TH + 6, TH + 60):
        m.m1[(BTC, k)] = dict(o=99.9, h=99.9, l=97.0, c=99.0)
    m.h1_last[(BTC, TH + 60)] = dict(h=100.5, l=97.0, c=99.0)
    [it] = bars_to(s, ctx, TH + 1, TH + 6)
    j = ctx.st["pos"][BTC] = {"model_entry_open": it["model_id"], "stop_px": str(it["fixed"]["stop_px"])}
    assert not bars_to(s, ctx, TH + 7, TH + 59)                     # exchange stop = book stop: nothing to ask
    [mv] = bars_to(s, ctx, TH + 60, TH + 60)                        # the hourly trail
    sl = s.drv.book.positions()[0][1]["sl"]
    assert mv == {"type": "stop", "sym": BTC, "stop_px": sl} and sl < 101.0
    # the engine could not place it: the journal keeps 101.0 → asked again 1, 5 and 15 minutes later, then no more
    # (a request that was accepted but not read back leaves one more stop order each time)
    asked = {i: bars_to(s, ctx, i, i) for i in range(TH + 61, TH + 90)}
    assert {i: v for i, v in asked.items() if v} == {TH + 61: [mv], TH + 65: [mv], TH + 75: [mv]}
    # a restart forgets the count: asked again (the exchange stop is still the loose one)
    s2, _, _ = live(m, state=s.state, ctx=ctx)
    t0 = s2.drv.next_i
    asked = {i: bars_to(s2, ctx, i, i) for i in range(t0, t0 + 3)}
    assert t0 == TH + 90 and asked == {t0: [], t0 + 1: [mv], t0 + 2: []}
    for n, flag in enumerate(("closing", "close_held")):            # the engine is closing it: nothing is asked
        j[flag] = True
        assert not bars_to(s2, ctx, t0 + 3 + 2 * n, t0 + 4 + 2 * n)
        del j[flag]
    j["model_entry_open"] += 60_000                                 # a journal of another entry on the symbol
    assert not bars_to(s2, ctx, t0 + 7, t0 + 8)
    j["model_entry_open"] -= 60_000
    assert bars_to(s2, ctx, t0 + 9, t0 + 10) == [mv]                # ... seen loose again: asked 1 minute later
    j["stop_px"] = str(sl)                                          # placed: quiet
    assert not bars_to(s2, ctx, t0 + 11, t0 + 25) and s2._b_resync == {}
    del ctx.st["pos"][BTC]                                          # no journal: nothing to move
    assert not bars_to(s2, ctx, t0 + 26, t0 + 26) and s2.drv.book.positions()


def test_next_hourly_move_starts_the_requests_again_for_the_new_target():
    s, m, ctx = live()
    m.brk(BTC, TH + 5)
    for k in range(TH + 6, TH + 60):
        m.m1[(BTC, k)] = dict(o=99.9, h=99.9, l=97.0, c=99.0)
    for k in range(TH + 60, TH + 150):
        m.m1[(BTC, k)] = dict(o=97.0, h=97.0, l=95.0, c=96.0)
    m.h1_last[(BTC, TH + 60)] = dict(h=100.5, l=97.0, c=99.0)
    m.h1_last[(BTC, TH + 120)] = dict(h=97.0, l=95.0, c=96.0)
    [it] = bars_to(s, ctx, TH + 1, TH + 6)
    ctx.st["pos"][BTC] = {"model_entry_open": it["model_id"], "stop_px": "101.0"}
    got = bars_to(s, ctx, TH + 7, TH + 119)
    assert len(got) == 4 and len({x["stop_px"] for x in got}) == 1  # the move + three requests, all used up
    got = {i: bars_to(s, ctx, i, i) for i in range(TH + 120, TH + 140)}
    new = s.drv.book.positions()[0][1]["sl"]
    assert new < 100.0
    assert sorted(i for i, v in got.items() if v) == [TH + 120, TH + 121, TH + 125, TH + 135]
    assert {x["stop_px"] for v in got.values() for x in v} == {new}


def test_trail_uses_the_same_unbroken_bars_as_the_arming():
    bars = [dict(t=60 * k, o=100.5, h=101.0, l=100.0, c=100.5) for k in range(200)]
    bars[99].update(h=500.0, l=1.0, c=250.0)                        # a wild bar, then a hole
    holed = bars[:100] + bars[101:]
    m = BMarket()
    m._klines = lambda sym, interval, end: holed
    drv = BundleDriver(m, Port(), bcfg(), regime=lambda i: 0.0)
    assert drv._b_atr(BTC, 200 * 60) == SG.b_line(drv._b_bars(BTC, 60, 200 * 60, 1000))["atr"] == 1.0
    assert drv.atr1h(BTC, 200 * 60) > 1.0                           # all bars (M's ATR): the wild bar is still in it
    m._klines = lambda sym, interval, end: bars[:150] + bars[151:]  # a run of 49 after the hole: the trail goes on
    drv = BundleDriver(m, Port(), bcfg(), regime=lambda i: 0.0)
    assert drv._b_atr(BTC, 200 * 60) == drv.atr1h(BTC, 200 * 60) and drv._b_bars(BTC, 60, 200 * 60, 1000) == "bar_gap"
    m._klines = lambda sym, interval, end: bars[:-1]                # the hour bar is late: retried
    with pytest.raises(Exception, match="1h bars"):
        BundleDriver(m, Port(), bcfg(), regime=lambda i: 0.0)._b_atr(BTC, 200 * 60)


def test_resync_is_for_b_only():
    from live_v6.strategies.bundle_v5 import BundleV5
    b = bbook()
    [r] = _enter(b, [_cand(2, BTC, 900, 99.0)])
    ctx = Ctx()
    ctx.st["pos"][BTC] = {"model_entry_open": 900 * 60_000, "stop_px": "150"}    # "looser" than the book's 99
    intents = []
    s = BundleV5(market=Market(), cfg=bcfg())
    for i in range(901, 920):
        s._resync_b_stops(b, ctx, intents, i)
    assert r["type"] == "enter" and intents == []


def test_paper_refuses_b_with_a_resting_entry_mode(tmp_path, monkeypatch):
    """Review 2026-12-04: only the live strategy checked it; the paper loop put its post-only overlay next to B."""
    from live_v6.bundle_paper import build_paper
    for k, v in ON.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LIVE_V6_PAPER_DIR", str(tmp_path))
    monkeypatch.delenv("LIVE_V6_BUNDLE_SCHEDULE", raising=False)
    tg = type("TG", (), {"send": lambda self, text, kind=None: None})()
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "postonly_timeout")
    with pytest.raises(ValueError, match="LIVE_V6_ENTRY_MODE=market"):
        build_paper(rest=object(), notifier=tg)
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "market")
    drv, _, port, _ = build_paper(rest=object(), notifier=tg)
    assert drv.cfg.b_risk_pct == 2 and port.entry_mode == "market"
    monkeypatch.setenv("LIVE_V6_ENTRY_MODE", "postonly_timeout")    # B off: the overlay is allowed as before
    monkeypatch.setenv("LIVE_V6_BUNDLE_RISK_PCT", "M:2,D:0,R:8,H:22")
    monkeypatch.delenv("LIVE_V6_BUNDLE_B_EXIT_POLICY")
    assert build_paper(rest=object(), notifier=tg)[2].entry_mode == "postonly_timeout"


def test_held_b_margin_counts_in_the_pooled_account_and_can_skip_a_long_at_the_margin_limit():
    """Known and measured, not a defect: one account, so a B short's margin (notional ÷ 20 ≈ 5 % of the wallet per
    symbol at cap 1) is not free for the next entry, and the book skips an entry it cannot fund instead of shrinking
    it. Only a long already within ~5 % (two symbols ~10 %) of the limit is hit: H at leverage 1 with a stop about a
    quarter away. breakdown_design combo (cap 1, risk 2 %): missed H longs 0, R 3 / 1."""
    h = lambda: _cand(3, DOGE, 901, 75.0, L=1.0)                    # noqa: E731  22 % risk, stop 25 % away: 88 % margin
    [a] = _enter(bbook(), [h()], i=901)
    assert a["type"] == "enter"
    b = bbook()
    _enter(b, [bcand(sym=ETH)])
    [a] = _enter(b, [h()], i=901)
    assert (a["type"], a["reason"]) == ("skip", "margin")
    b = bbook()
    _enter(b, [bcand(sym=ETH)])
    [a] = _enter(b, [_cand(3, DOGE, 901, 70.0, L=1.0)], i=901)      # stop 30 % away (73 % margin): room enough
    assert a["type"] == "enter"


# ── lines a one-line change used to survive (mutation check of the review) ──
def test_notional_cap_is_on_the_smaller_of_wallet_and_equity():
    b = bbook(cap=1.0)
    [r] = _enter(b, [_cand(2, ETH, 900, 99.0)])
    assert r["type"] == "enter"
    eq = b.wallet + r["qty"] * (99.0 - 100.0)                       # the R long is 1 under water at the mark
    rows = lambda c, k: _row_mark(99.0) if c.g == 2 else bar()      # noqa: E731
    [a] = [x for x in b.open_minute(901, rows, [bcand(i=901)]) if x["type"] == "enter"]
    assert eq < .95 * b.wallet
    assert a["qty"] == pytest.approx(math.floor(eq / 99.9 / .001 + 1e-9) * .001) and a["qty"] * 99.9 <= eq


def _row_mark(mark, px=100.0):
    return [px, px, px, px, mark, mark, mark, mark, 0.0, 1.0, 1e9, px]


def test_v5_regime_factor_is_not_applied_to_b():
    out = {}
    for reg in (-5.0, 0.0, 5.0):
        b = bbook(cap=5.0)
        b.regime = lambda i, reg=reg: reg
        [out[reg]] = _enter(b, [bcand()])
        assert out[reg]["side_factor"] == 1.0 and out[reg]["regime"] == reg
        other = bbook(core=(2, 0, 2, 22))
        other.regime = b.regime
        [r] = _enter(other, [_cand(2, ETH, 900, 99.0)])
        assert r["side_factor"] == 1.0 + .25 * reg / 5              # the other sleeves do carry it
    assert out[-5.0]["qty"] == out[0.0]["qty"] == out[5.0]["qty"]


def test_lowest_low_starts_at_the_entry_bar_not_at_the_modelled_fill():
    """bd.py: lowest = low of the entry minute. The fill is modelled 2 bp under the open; a bar whose low is above
    that must not trail from the fill."""
    b, a = held(i=959)                                              # the entry minute closes the hour
    assert a["entry"] == pytest.approx(99.98)
    [x] = step(b, 959, bar(o=100.0, hi=100.0, lo=99.99, c=100.0, atr=.2))
    assert x["type"] == "stop" and x["best"] == 99.99 and x["stop"] == pytest.approx(99.99 + .6)


def test_margin_is_checked_on_the_entry_minutes_open():
    import copy
    base = bbook(cap=5.0)
    [h] = _enter(base, [_cand(3, DOGE, 900, 80.0, L=2.0)])
    probe = copy.deepcopy(base)
    probe.regime = base.regime
    probe.weights = base.weights
    [p] = _enter(probe, [bcand(i=901)], i=901)
    q = p["qty"]
    need = q * 100.0 * (1 / 20 + .001)                              # on the open 100.0, not on the fill 99.98
    slot = base.positions()[0][1]
    for avail9, kind in ((need * 1.00001, "enter"), (need * .9999, "skip")):
        b = copy.deepcopy(base)
        b.regime, b.weights = base.regime, base.weights
        s = b.positions()[0][1]
        s["q"] = (b.wallet - avail9 / .9) * 2.0 / s["ep"]           # used margin = wallet − avail
        [a] = _enter(b, [bcand(i=901)], i=901)
        assert a["type"] == kind and (kind == "enter" or a["reason"] == "margin"), (kind, a)
    assert slot["q"] == h["qty"]


def test_reported_liquidation_price_uses_the_btc_eth_maintenance_rate():
    b, a = held()
    [x] = step(b, 900, bar(hi=101.0))
    assert x["trade"]["liquidation_price"] == pytest.approx(a["entry"] * (1 + 1 / 20) / 1.005, rel=1e-12)
    assert a["liq"] == pytest.approx(a["entry"] * (1 + (1 / 20 - .005) / 1.005), rel=1e-12)


def test_enabled_list_names_b_and_b_candidates_sort_in_symbol_order():
    drv, m, port = bdrv()
    run(drv, TH + 1, TH + 1)
    assert drv.enabled == ["B"] and [e["enabled"] for e in port.events if e["stage"] == "minute_complete"] == [["B"]]
    drv = BundleDriver(BMarket(), Port(), BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled", **{
        k: v for k, v in sizing_from_env(ON).items() if k.startswith("b_")}), regime=lambda i: 0.0)
    drv.signals(TH + 1)
    assert drv.enabled == ["M", "R", "H", "B"]
    x = lambda g, sym: dict(i=1, g=g, sym=sym)                      # noqa: E731
    got = SG.research_order([x(4, ETH), x(4, BTC), x(3, "ZZZUSDT"), x(4, "SOLUSDT"), x(0, ETH)])
    assert [(c["g"], c["sym"]) for c in got] == [(0, ETH), (3, "ZZZUSDT"), (4, BTC), (4, ETH), (4, "SOLUSDT")]


def test_b_never_uses_a_sleeve_margin_budget():
    w = fixed_fraction_weights((2, 0, 8, 22))
    b = Book(fee=1.0, capital=1000.0, weights=lambda i: w, regime=lambda i: 0.0, margin="sleeve",
             risk_mult=FIXED_RISK_MULT, b_risk_pct=2.0, b_notional_cap=1.0, b_exit_policy=B_EXIT_V1)
    [a] = _enter(b, [bcand()])
    assert a["type"] == "enter" and a["qty"] == pytest.approx(10.01)


# ── settings ──
@pytest.mark.parametrize("kw", [dict(b_risk_pct=True), dict(b_risk_pct=False),
                                dict(b_risk_pct=2.0, risk_pct=(2, 0, 8, 22), margin="pooled", b_exit_policy=B_EXIT_V1,
                                     b_notional_cap=True)])
def test_a_bool_is_not_a_number_here(kw):
    with pytest.raises(ValueError):
        BundleConfig(**kw)


def test_cap_beyond_the_adopted_one_wallet_is_said_at_the_start(caplog):
    """Allowed (the research grid went to 5 × wallet) but never silent; the adopted cap of 1 says nothing."""
    with caplog.at_level(logging.WARNING, logger="live_v6.bundle_v5"):
        BundleDriver(Market(), EnginePort(), bcfg(cap=1.0), regime=lambda i: 0.0)
    assert not caplog.records
    with caplog.at_level(logging.WARNING, logger="live_v6.bundle_v5"):
        BundleDriver(Market(), EnginePort(), bcfg(cap=5.0), regime=lambda i: 0.0)
    assert "채택안" in caplog.text and "지갑 10배" in caplog.text and "과다 베팅" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="live_v6.bundle_v5"):   # B off: a cap that is only written down
        BundleDriver(Market(), EnginePort(), BundleConfig(risk_pct=(2, 0, 8, 22), margin="pooled", b_notional_cap=5.0),
                     regime=lambda i: 0.0)
    assert not caplog.records


# ── switching B off with a position open ──
def test_b_switched_off_keeps_managing_the_open_short_and_takes_no_new_one():
    drv, m, port = bdrv()
    m.brk(BTC, TH + 5)
    run(drv, TH + 1, TH + 6)
    assert len(enters(port)) == 1
    off_port = Port()
    off = BundleDriver(m, off_port, BundleConfig(atomic=True, capital=1000.0, risk_pct=(0, 0, 0, 0), margin="pooled"),
                       state=drv.state_dict(), regime=lambda i: 0.0)
    assert off.cfg.b_risk_pct == 0 and off.book.positions()
    m.brk(ETH, TH + 8)                                              # a new break: B is off, nothing is read or entered
    m.m1[(BTC, TH + 12)] = dict(h=101.5)                            # the open short's stop
    run(off, TH + 7, TH + 13)
    assert off.enabled == [] and not enters(off_port) and not whys(off_port, ETH)
    [x] = [a for a in off_port.acts if a["type"] == "exit"]
    assert (x["reason"], x["cand"].cid) == ("stop", f"B-{BTC}-{TH + 6}") and not off.book.positions()
    assert len(off.book.realized) == 5 and off.book.realized[4] < 0
    assert [it["type"] for it in off_port.take()] == ["exit"]
