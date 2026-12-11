"""Bundle v2 + V5 regime risk + E3 full trailing exit — the account book, ported from the research engine.

Source (read-only): lab/p179_exit_decision/engine.py `run(...)` (= p177 v5_fixed.py + p179 exit variants), called by
p179 run.py as run(meta, tape, lo, hi, fee, W, -1, 6., True, REG, 1.25, .75, True, variant=3, None). Only the
variant=3 (E3: full position trailed, no take-profit) path is ported; the other variants' branches are dropped.
The arithmetic below is a line-by-line transcription (same operation order → same IEEE doubles). Do not "improve" it:
`tests/test_bundle_v5_match.py` replays the original candidate tape and requires the original trades.

Components (g): 0 M macro (BTC/ETH, 72 h), 1 D delist short (24 h / settlement − 30 min), 2 R 4h-range retest (48 h),
3 H 52-week-high breakout (7 d). Slots: at most 7 positions; per component M 2 / D 1 / R 2 / H 1; one per symbol.
4 B 72 h-low breakdown short (BTC/ETH, 72 h, at most 2) is NOT part of the research engine: it is added from
research/tradebot/short_retro/breakdown_design (bd.py entry B, gate G1) and is off unless Book.b_risk_pct > 0. With it
off no line below computes anything different.

Per-minute data row `a` of a candidate (12 floats, the research tape layout):
  a[0..3] contract open/high/low/close   a[4..7] mark open/high/low/close   a[8] funding rate stamped in this minute
  a[9] component ATR (M 1h Wilder, D 1m SMA14, R 4h Wilder, H 1d Wilder; B 1h Wilder of the hour closing with this minute)
  a[10] D: quote volume of the previous minute   a[11] D entry minute: max mark high of the 20 minutes before

The research loop does, per minute i: funding of held positions (mark open) → owner guards → entries (minute-open
values only) → stop / time exits and trailing on the completed bar → mark-close equity. `open_minute(i)` is the first
half (everything that only needs minute-open data), `close_minute(i)` the second half; calling them back to back
for every minute is exactly the research loop. Live: open_minute(i) at the minute open, close_minute(i) after it.

Minute index i = epoch minute (ms // 60000). The research index is i − T0 with T0 = 2024-01-01 00:00 KST; every
modulo it uses (5-minute trailing cadence) is invariant under that shift (T0 % 5 == 0). KST day starts are i % 1440 == 900.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from decimal import Decimal

from . import bundle_v5_avwap as V

KST_DAY_OFFSET = 900            # 00:00 KST = 15:00 UTC = minute 900 of the UTC day
GN = ("M", "D", "R", "H", "B", "V")   # B and V have their own fixed fractions
H_EXIT_V2 = "h_exit_v2"
H_EXIT_V2_TERMS = {"name": H_EXIT_V2, "tp1_r": 1.0, "tp1_frac": .25, "tp2_r": 5.0}
# R longs (2026-11-25, push_1pct/r2_sizing): p179 E3 keeps the whole qty on the 2.5 ATR trail - its edge is the >5R tail
# (TP1 at 1R for 50 % cut R longs from +0.33R to +0.12R/trade). One far whole-qty TP at +15R keeps "no position without a TP".
R_EXIT_V1 = "r_exit_v1"
R_EXIT_V1_TERMS = {"name": R_EXIT_V1, "tp1_r": 15.0, "tp1_frac": 1.0, "tp2_r": None}
R_EXIT_V2 = "r_exit_v2"
R_EXIT_V2_TERMS = {"name": R_EXIT_V2, "tp1_r": 2.0, "tp1_frac": 1.0, "tp2_r": None}
R_EXIT_TERMS = {R_EXIT_V1: R_EXIT_V1_TERMS, R_EXIT_V2: R_EXIT_V2_TERMS}
# M shorts (2026-12-03, short_retro/select/m-short-only): the +1R half TP with its breakeven move erased the edge of the
# macro shorts; the whole qty stays on the 3 ATR trail / 72 h exit. One far whole-qty TP keeps "no position without a TP".
M_EXIT_V1 = "m_exit_v1"
M_EXIT_V1_TERMS = {"name": M_EXIT_V1, "tp1_r": 15.0, "tp1_frac": 1.0, "tp2_r": None}
M_EXIT_TERMS = {M_EXIT_V1: M_EXIT_V1_TERMS}
# B shorts (2026-12-04, short_retro/breakdown_design entry B / gate G1): no fixed-price target - the 3 ATR trail and
# the 72 h limit are the exits. One far whole-qty TP keeps "no position without a TP" (as m_exit_v1).
B_EXIT_V1 = "b_exit_v1"
B_EXIT_V1_TERMS = {"name": B_EXIT_V1, "tp1_r": 15.0, "tp1_frac": 1.0, "tp2_r": None}
B_EXIT_TERMS = {B_EXIT_V1: B_EXIT_V1_TERMS}
EXIT_TERMS = {H_EXIT_V2: H_EXIT_V2_TERMS, **R_EXIT_TERMS, **M_EXIT_TERMS, **B_EXIT_TERMS}
SLOTS = 7
RISK_MULT = float(os.getenv("LIVE_V6_BUNDLE_RISK_MULT", "6.0"))   # p116 L6 risk multiplier; env lowers it for a first live run
if not (math.isfinite(RISK_MULT) and RISK_MULT > 0):   # nan / inf / <= 0 would only fail (or size nothing) at the first entry
    raise ValueError(f"LIVE_V6_BUNDLE_RISK_MULT must be a finite number > 0: {RISK_MULT!r}")
BASE_RISK = (.03, .02, .01, .05)   # per-trade base risk coefficient of M, D, R, H in the sizing formulas below
FIXED_RISK_MULT = 6.0              # the research multiplier those coefficients were defined with


def fixed_fraction_weights(risk_pct) -> tuple:
    """Constant weights for the fixed-fraction sizing (lab k2_fixed_fraction): component g risks risk_pct[g] % of
    the wallet per trade (before the V5 side factor, caps and lot rounding), 0 = component off.
    w_g = (r_g / 100) / (BASE_RISK_g * 6) with the book run at risk multiplier 6 makes `capital`, `eqcap` and
    `totalcap` below read "wallet x r_g" without touching the formulas. Not normalised on purpose."""
    r = tuple(float(x) for x in risk_pct)
    if len(r) != 4 or any(not math.isfinite(x) or x < 0 for x in r):
        raise ValueError(f"risk_pct must be four finite numbers >= 0 (M, D, R, H): {risk_pct!r}")
    return tuple((x / 100) / (b * FIXED_RISK_MULT) for x, b in zip(r, BASE_RISK))
EXIT_REASON = {1: "stop", 2: "take_profit", 3: "time", 4: "period_end"}
HOLD_MIN = {0: 4320, 2: 2880, 3: 10080, 4: 4320, 5: V.HOLD}   # D: until meta `last`


def _floor(x):
    return float(math.floor(x))


def _ceil(x):
    return float(math.ceil(x))


@dataclass
class Cand:
    """One raw signal (research `meta` row). e/sl are the research pre-computed entry/stop (D recomputes both at entry);
    tp holds D's ATR at the signal (meta[c,7]); L = contract leverage; last = last minute it may be held (D)."""
    cid: str
    g: int
    sym: str
    i: int
    sd: float
    e: float
    sl: float
    tp: float
    L: float
    step: float
    minq: float
    minn: float
    tick: float
    last: int
    info: dict = field(default_factory=dict)

    def to_dict(self):
        return dict(cid=self.cid, g=self.g, sym=self.sym, i=self.i, sd=self.sd, e=self.e, sl=self.sl, tp=self.tp, L=self.L,
                    step=self.step, minq=self.minq, minn=self.minn, tick=self.tick, last=self.last, info=self.info)

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


def _slot():
    return dict(c=None, q=0.0, ep=0.0, sl=0.0, best=0.0, dist=0.0, pnl=0.0, fees=0.0, fundp=0.0, protected=False, iq=0.0)


class Book:
    """The shared research account (wallet 106 USDT in research) with the owner guards:
    KST-00 equity −10 % → no new entries until the next KST 00; realised-wallet peak −20 % → no new entries for 1440 min,
    then the peak is reset to the wallet."""

    def __init__(self, fee=1.0, capital=106.0, weights=None, regime=None, state=None, end=None,
                 margin="sleeve", risk_mult=None, h_exit_policy=None, exchange_exits=False,
                 r_exit_policy=None, r_long_only=False, r_notional_cap=None, m_short_only=False, m_exit_policy=None,
                 b_risk_pct=0.0, b_notional_cap=None, b_exit_policy=None, v_risk_pct=0.0, v_floor_pct=0.0):
        self.fee = float(fee)
        self.weights = weights            # i → (wM, wD, wR, wH)
        self.regime = regime              # i → V5 score (−5 … +5)
        self.end = end                    # research `hi` (exclusive); None = open-ended (live)
        if margin not in ("sleeve", "pooled"):
            raise ValueError(f"margin must be 'sleeve' or 'pooled': {margin!r}")
        self.margin = margin              # sleeve: per-component budget wallet·w[g]; pooled: account free margin
        self.h_exit_policy = h_exit_policy
        self.r_exit_policy = r_exit_policy
        self.r_long_only = bool(r_long_only)       # R shorts lost in every replay window (p179 E3: −0.15R/−0.44R)
        self.r_notional_cap = None if r_notional_cap is None else float(r_notional_cap)   # × wallet, R only
        self.m_short_only = bool(m_short_only)     # M longs were negative in the one-wallet replay (54 trades, −0.088R)
        self.m_exit_policy = m_exit_policy
        self.b_risk_pct = float(b_risk_pct)        # % of the wallet a B short risks to its planned stop; 0 = B off
        self.b_notional_cap = None if b_notional_cap is None else float(b_notional_cap)   # × wallet, per symbol
        self.b_exit_policy = b_exit_policy
        self.v_risk_pct = v_risk_pct
        self.v_floor_pct = v_floor_pct
        self.exchange_exits = exchange_exits
        self.risk_mult = RISK_MULT if risk_mult is None else float(risk_mult)
        if state:
            self.__dict__.update(_load(state))
            return
        self.capital = float(capital)
        self.wallet = float(capital)
        self.peak = float(capital)
        self.until = -1
        self.base = float(capital)
        self.halt = False
        self.lo = None                    # first minute processed
        self.prev_eq = float(capital)     # curve[i-1]
        self.slots = [_slot() for _ in range(SLOTS)]
        self.lastclose: dict = {}         # "g:sym" → minute of the last close
        self.realized = [0.0, 0.0, 0.0, 0.0]
        self.audit = {"entries": 0, "exits": 0, "peak_halts": 0, "peak_resets": 0, "daily_halts": 0}
        self.skips = {}
        self.open_i = None                # minute whose open half ran last
        self.closed_i = None              # minute whose close half ran last
        self.eventeq = float(capital)

    # ── persistence ──
    def state(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()
             if k not in ("weights", "regime", "fee", "end", "margin", "risk_mult", "h_exit_policy", "exchange_exits",
                          "r_exit_policy", "r_long_only", "r_notional_cap", "m_short_only", "m_exit_policy",
                          "b_risk_pct", "b_notional_cap", "b_exit_policy", "v_risk_pct", "v_floor_pct")}
        d["slots"] = [dict(s, c=s["c"].to_dict() if s["c"] is not None else None) for s in self.slots]
        return d

    # ── helpers ──
    def _guard(self, i):
        if self.until < 0 and self.wallet <= self.peak * .8:
            self.until = i + 1440
            self.audit["peak_halts"] += 1
            return True
        return False

    def _skip(self, g, why):
        k = f"{GN[g]}:{why}"
        self.skips[k] = self.skips.get(k, 0) + 1

    def _realize(self, g, pnl):
        while len(self.realized) <= g:    # B (g = 4) gets its cell at its first close: a book without B keeps four
            self.realized.append(0.0)
        self.realized[g] += pnl

    def positions(self):
        return [(k, s) for k, s in enumerate(self.slots) if s["c"] is not None]

    def fill_v(self, c, minute, qty, price):
        """Book actual cumulative maker fills. A quote reserves capacity without booking a position or fee."""
        filled = self.__dict__.setdefault("v_filled", {})
        filled[c.sym] = max(c.info["confirmed"], filled.get(c.sym, -1))
        for _, s in self.positions():
            if s["c"].cid == c.cid:
                if qty > s["iq"]:
                    s.update(q=s["q"] + qty - s["iq"], iq=qty, ep=price, dist=abs(price - c.sl))
                return
        if any(s["c"].sym == c.sym for _, s in self.positions()):
            return  # live journal owns protection; retry model synchronization after the conflicting slot is freed
        slot = next((s for s in reversed(self.slots) if s["c"] is None), None)
        if slot is None:
            return
        c.i, c.last = minute, minute + V.HOLD
        fee = 0. if self.exchange_exits else qty * price * .0002 * self.fee
        self.wallet -= fee
        slot.update(c=c, q=qty, iq=qty, ep=price, sl=c.sl, best=price, dist=abs(price - c.sl),
                    pnl=-fee, fees=fee, protected=True, h_exit={"name": V.EXIT_POLICY, "tp_px": c.tp})
        self.audit["entries"] += 1

    # ── first half of minute i: funding, owner guards, entries (minute-open data only) ──
    def open_minute(self, i, rows, cands):
        """rows(cand, i) → 12-float row (only a[0], a[4], a[8], a[10], a[11] are read here).
        cands: this minute's raw signals, already in research order (component, then symbol order). Returns actions."""
        assert self.closed_i is None or i == self.closed_i + 1, (i, self.closed_i)
        acts = []
        if self.lo is None:
            self.lo = i
        w = self.weights(i)
        if i == self.lo or i % 1440 == KST_DAY_OFFSET:
            self.base = self.capital if i == self.lo else self.prev_eq
            self.halt = False
        if self.until >= 0 and i >= self.until:
            self.until = -1
            self.peak = self.wallet
            self.audit["peak_resets"] += 1
            acts.append(dict(type="peak_release", i=i, wallet=self.wallet))
        for k in range(SLOTS):
            s = self.slots[k]
            c = s["c"]
            if c is None:
                continue
            a = rows(c, i)
            sd = c.sd
            if i > c.i:
                cash = -sd * s["q"] * a[4] * a[8]
                self.wallet += cash
                s["pnl"] += cash
                s["fundp"] += cash
                if cash != 0:
                    acts.append(dict(type="funding", i=i, cand=c, cash=cash, rate=a[8]))
                self.peak = max(self.peak, self.wallet)
                if self._guard(i):
                    acts.append(dict(type="peak_halt", i=i, wallet=self.wallet, peak=self.peak))
        self.peak = max(self.peak, self.wallet)
        if self._guard(i):
            acts.append(dict(type="peak_halt", i=i, wallet=self.wallet, peak=self.peak))
        eventeq = self.wallet
        for k in range(SLOTS):
            s = self.slots[k]
            c = s["c"]
            if c is not None:
                a = rows(c, i)
                eventeq += c.sd * s["q"] * (a[4] - s["ep"])
        if eventeq <= self.base * .9:
            if not self.halt:
                self.audit["daily_halts"] += 1
                acts.append(dict(type="daily_halt", i=i, equity=eventeq, base=self.base))
            self.halt = True
        fee = self.fee
        v_reservations = []
        for c in cands:
            assert c.i == i, (c.cid, c.i, i)
            g = c.g
            sym = c.sym
            sd = c.sd
            L = c.L
            step = c.step
            tick = c.tick
            wg = w[g] if g < 4 else 0.     # B has no weight: Book.b_risk_pct sizes it
            if (self.v_risk_pct if g == 5 else self.b_risk_pct if g == 4 else wg) == 0:
                self._skip(g, "disabled")
                acts.append(dict(type="skip", i=i, cand=c, reason="disabled"))
                continue
            if g == 2 and sd < 0 and self.r_long_only:
                self._skip(g, "r_short_off")
                acts.append(dict(type="skip", i=i, cand=c, reason="r_short_off"))
                continue
            if g == 0 and sd > 0 and self.m_short_only:
                self._skip(g, "m_long_off")
                acts.append(dict(type="skip", i=i, cand=c, reason="m_long_off"))
                continue
            if self.halt or self.until >= 0:
                self._skip(g, "halt")
                acts.append(dict(type="skip", i=i, cand=c, reason="owner_halt"))
                continue
            count = sum(side == sd for side, _ in v_reservations) if g == 5 else 0
            used = sum(margin for _, margin in v_reservations)
            sused = 0.
            gross = 0.
            slot = -1
            conflict = False
            for k in range(SLOTS):
                s = self.slots[k]
                old = s["c"]
                if old is None:
                    slot = k
                    continue
                used += s["q"] * s["ep"] / old.L
                if old.sym == sym:
                    conflict = True
                if (old.sd == sd if g == 5 else old.g == g):
                    count += 1
                if old.g == g:
                    sused += s["q"] * s["ep"] / L
                    gross += s["q"] * rows(old, i)[4]
            cap = None if g == 5 else 1 if g in (1, 3) else 2
            full = slot < 0 or (v_reservations and len(self.positions()) + len(v_reservations) >= SLOTS)
            if conflict or (cap is not None and count >= cap) or full or (g == 2 and i - self.lastclose.get(f"{g}:{sym}", -10000000) < 60):
                self._skip(g, "slot")
                acts.append(dict(type="skip", i=i, cand=c, reason="conflict" if conflict else "cooldown" if (
                    g == 2 and count < cap and slot >= 0) else "slots"))
                continue
            a = rows(c, i) if g != 5 or not self.exchange_exits else None
            sleeve_capital = self.wallet * wg
            capital = sleeve_capital * self.risk_mult
            eqcap = eventeq * wg * self.risk_mult
            avail = max(0., min(self.wallet, eventeq) - used)
            sav = avail if self.margin == "pooled" or g == 4 else max(0., min(self.wallet, eventeq) * wg - sused)
            reg = self.regime(i) if g != 5 else 0.
            side_factor = 1. + .25 * sd * reg / 5. if g < 4 else 1.
            totalcap = self.risk_mult * max(0., min(self.wallet, eventeq)) * (.06 * w[0] + .02 * w[1] + .02 * w[2] + .05 * w[3])
            heldrisk = 0.
            for k in range(SLOTS):
                s = self.slots[k]
                if s["c"] is not None and s["c"].g < 4:
                    heldrisk += s["q"] * s["dist"]
            remaining = max(0., totalcap - heldrisk)
            e = c.e
            st = c.sl
            if g == 5:
                d = sd * (e - st)
                lp = e * (1 - sd / L) / (1 - sd * .005)
                buffer = sd * (e - lp) / (2 * d) if d > 0 else 0.
                # Decimal lot flooring here and again against the live wallet and executable quote in the engine.
                unit = Decimal(str(step))
                distance = int(sd) * (Decimal(str(e)) - Decimal(str(st)))
                risk = Decimal(str(self.wallet)) * Decimal(str(self.v_risk_pct)) / 100
                quantity = float((risk / distance // unit) * unit) if distance > 0 else 0.
                if distance > 0:
                    quantity = float(V.v_floor_qty(Decimal(str(quantity)), Decimal(str(e)), distance, unit,
                                                 Decimal(str(c.minq)), Decimal(str(c.minn)),
                                                 Decimal(str(self.wallet)), Decimal(str(self.v_floor_pct))))
                remaining = math.inf
            elif g == 4:
                # breakdown_design PLAN 3 (combo.py W2.size): quantity fixed when the market order is sent, on the close
                # of the confirming minute `ref`: min(wallet × risk ÷ (stop − ref), cap × wallet ÷ ref), each symbol its
                # own cap. Liquidation buffer as M (same leverage and maintenance model).
                ref = c.info["ref"]
                d = st - e
                ld = (1 / L - .005) / (1 - sd * .005)
                lp = e * (1 - sd * ld)
                buffer = ld / (2 * (d / e + .0002 + .0005 * fee)) if d > 0 else 0.
                want = self.wallet * self.b_risk_pct / 100 / (st - ref) if st > ref else 0.
                if self.b_notional_cap is not None:
                    want = min(want, self.b_notional_cap * max(0., min(self.wallet, eventeq)) / ref)
                quantity = _floor(max(0., want) / step + 1e-9) * step
                remaining = math.inf
            elif g == 1:
                e = a[0] * (1 - .0023)
                st = _ceil(max(a[11], e + 3 * c.tp) / tick - 1e-9) * tick
                d = st - e
                quantity = _floor(min(capital * .02 * side_factor / d, capital * .8 * L / e, a[10] * .01 / e) / step + 1e-9) * step
                e = a[0] * (1 - .0022 - min(.01, .01 * quantity * a[0] / a[10]))
                st = _ceil(max(a[11], e + 3 * c.tp) / tick - 1e-9) * tick
                d = st - e
                quantity = min(quantity, _floor(capital * .02 * side_factor / d / step + 1e-9) * step)
                e = a[0] * (1 - .0022 - min(.01, .01 * quantity * a[0] / a[10]))
                st = _ceil(max(a[11], e + 3 * c.tp) / tick - 1e-9) * tick
                d = st - e
                lp = e * (1 + 1 / L) / (1 + .02 + .0005 * fee)
                buffer = (lp - e) / (2 * d)
            else:
                d = abs(e - st)
                if g == 0:
                    ld = (1 / L - .005) / (1 - sd * .005)
                    lp = e * (1 - sd * ld)
                    buffer = ld / (2 * (d / e + .0002 + .0005 * fee))
                    target = eqcap * .06 / 2 * side_factor / (d / e + .001 * fee + .0004)
                    notional = min(target, .4 * L * eqcap, max(0., .8 * L * eqcap - gross), min(avail, sav) * .9 / (1 / L + .001))
                else:
                    mm = .01 if g == 2 else .006
                    lp = e * (1 - sd / L) / (1 - sd * mm)
                    buffer = sd * (e - lp) / (2 * d + (e * .001 * fee if g == 2 else 0.))
                    if g == 3:
                        lp = e * (1 - sd * (1 / L - .006))
                        buffer = sd * (e - lp) / (2 * d)
                    notional = (min(capital * .01 * side_factor / (d / e), capital * L * .4) if g == 2
                                else min(capital * .05 * side_factor / (d / e), capital * 5))
                    if g == 2 and self.r_notional_cap is not None:
                        # all open R positions together (up to 2 slots) stay within cap × wallet
                        notional = min(notional, max(0., self.r_notional_cap * min(self.wallet, eventeq) - gross))
                quantity = _floor(notional / (a[0] if g == 3 else e) / step + 1e-9) * step
            if quantity * d > remaining:
                quantity = min(quantity, _floor(remaining / max(d, 1e-30) / step + 1e-9) * step)
                if g == 1:
                    e = a[0] * (1 - .0022 - min(.01, .01 * quantity * a[0] / a[10]))
                    st = _ceil(max(a[11], e + 3 * c.tp) / tick - 1e-9) * tick
                    d = st - e
                    lp = e * (1 + 1 / L) / (1 + .02 + .0005 * fee)
                    buffer = (lp - e) / (2 * d)
            if quantity * d > remaining + 1e-8:
                self._skip(g, "risk_cap")
                acts.append(dict(type="skip", i=i, cand=c, reason="risk_cap"))
                continue
            if buffer < 1 or d <= 0:
                self._skip(g, "liq_buffer")
                acts.append(dict(type="skip", i=i, cand=c, reason="liq_buffer"))
                continue
            if g == 5:
                exact = Decimal(str(quantity))
                below = exact < Decimal(str(c.minq)) or exact * Decimal(str(e)) < Decimal(str(c.minn))
            else:
                below = quantity < c.minq or quantity * (a[0] * .98) < c.minn
            if below:
                self._skip(g, "min_order")
                acts.append(dict(type="skip", i=i, cand=c, reason="min_order", qty=quantity))
                continue
            margin_need = (quantity * e / L + quantity * e * .0005 * fee if g == 1
                           else quantity * (a[0] if g in (0, 2, 4) else e) * (1 / L + (.0005 * fee if g == 3 else .001)))
            if margin_need > min(avail, sav) * .9:
                self._skip(g, "margin")
                acts.append(dict(type="skip", i=i, cand=c, reason="margin"))
                continue
            if g == 5:
                if not self.exchange_exits:
                    if sd * (a[0] - e) <= 0:
                        acts.append(dict(type="skip", i=i, cand=c, reason="postonly_rejected"))
                        continue
                    self.__dict__.setdefault("v_pending", {})[sym] = (c.to_dict(), quantity)
                v_reservations.append((sd, margin_need))
                acts.append(dict(type="v_quote", i=i, cand=c, qty=quantity, entry=e, stop=st, lev=L,
                                 h_exit={"name": V.EXIT_POLICY, "tp_px": c.tp}))
                continue
            s = self.slots[slot]
            if g == 3 and self.h_exit_policy == H_EXIT_V2:
                s["h_exit"] = dict(H_EXIT_V2_TERMS)
            elif g == 2 and sd > 0 and self.r_exit_policy in R_EXIT_TERMS:
                s["h_exit"] = dict(R_EXIT_TERMS[self.r_exit_policy])    # persist the selected terms at entry
            elif g == 0 and sd < 0 and self.m_exit_policy in M_EXIT_TERMS:
                s["h_exit"] = dict(M_EXIT_TERMS[self.m_exit_policy])
            elif g == 4 and self.b_exit_policy in B_EXIT_TERMS:
                s["h_exit"] = dict(B_EXIT_TERMS[self.b_exit_policy])
            # B: lowest contract low since the entry starts at the entry minute's open (the modelled fill is 2 bp under it)
            s.update(c=c, q=quantity, iq=quantity, ep=e, sl=st, dist=d, best=a[4] if g in (0, 1) else a[0] if g == 4 else e)
            cost = quantity * e * .0005 * fee
            self.wallet -= cost
            s.update(pnl=-cost, fees=cost, fundp=0., protected=True)
            self.audit["entries"] += 1
            acts.append(dict(type="enter", i=i, cand=c, qty=quantity, entry=e, stop=st, dist=d, lev=L, liq=lp, fee=cost,
                             slot=slot, wallet=self.wallet, side_factor=side_factor, regime=reg))
            if "h_exit" in s:
                acts[-1]["h_exit"] = dict(s["h_exit"])
            self.peak = max(self.peak, self.wallet)
            if self._guard(i):
                acts.append(dict(type="peak_halt", i=i, wallet=self.wallet, peak=self.peak))
            eq = self.wallet
            for z in range(SLOTS):
                cc = self.slots[z]["c"]
                if cc is not None:
                    eq += cc.sd * self.slots[z]["q"] * (rows(cc, i)[4] - self.slots[z]["ep"])
            eventeq = eq
            if eq <= self.base * .9:
                if not self.halt:
                    self.audit["daily_halts"] += 1
                    acts.append(dict(type="daily_halt", i=i, equity=eq, base=self.base))
                self.halt = True
        self.eventeq = eventeq
        self.open_i = i
        return acts

    def _paper_h_tps(self, slot, bar, i, acts):
        """Prearmed contract-price TPs; MARK stops have priority in an ambiguous minute.

        Returns the raw level if the position is closed. The entry minute's high
        belongs to the simulated market entry at its open. The BE stop applies
        from the next minute, just like the completed-bar strategy trail.
        """
        c = slot["c"]
        if c.sd < 0:
            return self._paper_short_tps(slot, bar, i, acts)
        plan = slot["h_exit"]
        entry, original = slot["ep"], slot["iq"]
        q1 = _floor(original * plan["tp1_frac"] / c.step + 1e-9) * c.step
        if q1 < c.minq - c.step * 1e-8 or original - q1 < c.minq - c.step * 1e-8:
            q1 = original
        for leg, multiple, planned_qty in (("tp1", plan["tp1_r"], q1), ("tp2", plan["tp2_r"], original - q1)):
            if not multiple or slot.get(leg + "_done") or planned_qty <= 0:
                continue
            target = _ceil((entry + slot["dist"] * multiple) / c.tick - 1e-9) * c.tick
            if bar[1] < target - 1e-6 * c.tick:
                break
            qty = min(planned_qty, slot["q"])
            fill = target * (1 - .0002)
            fee = qty * fill * .0005 * self.fee
            cash = qty * (fill - entry) - fee
            self.wallet += cash
            slot["pnl"] += cash
            slot["fees"] += fee
            slot["q"] -= qty
            slot[leg + "_done"] = True
            if slot["q"] <= c.step * 1e-8:
                slot["q"] = 0.
            acts.append(dict(type="partial_tp", i=i, cand=c, leg=leg, qty=qty, price=fill, remaining=slot["q"]))
            if not slot["q"]:
                return target
            be = _ceil(entry * 1.0005 / .9995 * 1.0015 / c.tick - 1e-9) * c.tick
            slot["sl"] = max(slot["sl"], be)
        return None

    def _paper_short_tps(self, slot, bar, i, acts):
        """_paper_h_tps mirrored for a short: target below the entry (never closer than k·R, never under one tick),
        reached by the contract low, bought back 2 bp worse. A partial leg pulls the stop down to the fee breakeven."""
        c = slot["c"]
        plan = slot["h_exit"]
        entry, original = slot["ep"], slot["iq"]
        q1 = _floor(original * plan["tp1_frac"] / c.step + 1e-9) * c.step
        if q1 < c.minq - c.step * 1e-8 or original - q1 < c.minq - c.step * 1e-8:
            q1 = original
        for leg, multiple, planned_qty in (("tp1", plan["tp1_r"], q1), ("tp2", plan["tp2_r"], original - q1)):
            if not multiple or slot.get(leg + "_done") or planned_qty <= 0:
                continue
            target = max(_floor((entry - slot["dist"] * multiple) / c.tick + 1e-9) * c.tick, c.tick)
            if bar[2] > target + 1e-6 * c.tick:
                break
            qty = min(planned_qty, slot["q"])
            fill = target * (1 + .0002)
            fee = qty * fill * .0005 * self.fee
            cash = qty * (entry - fill) - fee
            self.wallet += cash
            slot["pnl"] += cash
            slot["fees"] += fee
            slot["q"] -= qty
            slot[leg + "_done"] = True
            if slot["q"] <= c.step * 1e-8:
                slot["q"] = 0.
            acts.append(dict(type="partial_tp", i=i, cand=c, leg=leg, qty=qty, price=fill, remaining=slot["q"]))
            if not slot["q"]:
                return target
            be = _floor(entry * .9995 / 1.0005 * .9985 / c.tick + 1e-9) * c.tick
            slot["sl"] = min(slot["sl"], be)
        return None

    # ── second half of minute i: stop / time exits, trailing on the completed bar, mark-close equity ──
    def close_minute(self, i, rows):
        assert self.open_i == i, (self.open_i, i)
        acts = []
        fee = self.fee
        hi = self.end
        for raw_c, qty in self.__dict__.pop("v_pending", {}).values():
            c = Cand.from_dict(raw_c)
            if not self.v_risk_pct or c.i != i:
                continue
            a = rows(c, i)
            through = c.e - a[2] if c.sd > 0 else a[1] - c.e
            if through >= max(c.tick, c.e * .0001) - c.tick * 1e-8:
                self.fill_v(c, i, qty, c.e)
                acts.append(dict(type="enter", i=i, cand=c, qty=qty, entry=c.e, stop=c.sl, lev=c.L,
                                 fee=qty * c.e * .0002 * fee, wallet=self.wallet, regime=0., side_factor=1.,
                                 liq=c.e * (1 - c.sd / c.L) / (1 - c.sd * .005)))
            elif through >= 0:
                consumed = self.__dict__.setdefault("v_filled", {})
                consumed[c.sym] = max(consumed.get(c.sym, -1), c.info["confirmed"])
        for k in range(SLOTS):
            s = self.slots[k]
            c = s["c"]
            if c is None:
                continue
            opened = c.i
            g = c.g
            if g == 5 and self.exchange_exits:
                continue  # exchange stop, limit TP and the engine's fill-timestamp deadline own live exits
            sd = c.sd
            L = c.L
            tick = c.tick
            a = rows(c, i)
            reason = 0
            raw = 0.
            mm = .005 if g in (0, 4, 5) else .02 + .0005 * fee if g == 1 else .01 if g == 2 else .006
            collateral = s["ep"] / L
            lp = (s["ep"] - sd * collateral) / (1 - sd * mm)
            if g == 3:
                lp = s["ep"] * (1 - sd * (1 / L - .006))
            last_minute = hi is not None and i == hi - 1
            # B (bd.py): the 72 h limit closes at the open of its minute, before that minute's stop is looked at
            b_timed = g == 4 and i - opened >= 4320
            if not b_timed and (a[6] <= s["sl"] if sd > 0 else a[5] >= s["sl"]):
                raw = min(s["sl"], a[0]) if sd > 0 else max(s["sl"], a[0])
                reason = 1
            elif ((g in (0, 4) and i - opened >= 4320) or (g == 2 and i - opened >= 2880) or (g == 1 and i >= c.last)
                  or (g == 3 and i - opened >= 10080)):
                raw = a[3] if last_minute else a[0]
                reason = 3
            elif last_minute and g != 5:
                raw = a[3]
                reason = 4
            old = s["sl"]  # report the effective stop change even when TP1 alone raises it
            if not reason and not self.exchange_exits and g == 5:
                if i > opened and (a[1] >= c.tp if sd > 0 else a[2] <= c.tp):
                    raw, reason = c.tp, 2
            elif not reason and not self.exchange_exits and "h_exit" in s:
                target = self._paper_h_tps(s, a, i, acts)
                if target is not None:
                    raw, reason = target, 2
            exit_i = i
            if g == 5 and not reason:
                # The driver sends close_minute(i)'s actions at the OPEN of i+1. Honour intrabar
                # protection for the entire final held minute, then send the time exit at 72h.
                if i + 1 >= c.last:
                    raw, reason, exit_i = a[3], 3, i + 1
                elif last_minute:
                    raw, reason = a[3], 4
            if reason == 0 and g != 5:
                am = 3. if g != 2 else 2.5
                if g == 0:
                    s["best"] = max(s["best"], a[5]) if sd > 0 else min(s["best"], a[6])
                    new = s["best"] - sd * am * a[9]
                    new = (_floor(new / tick + 1e-9) if sd > 0 else _ceil(new / tick - 1e-9)) * tick
                    s["sl"] = max(s["sl"], new) if sd > 0 else min(s["sl"], new)
                elif g == 1:
                    s["best"] = min(s["best"], a[6])
                    new = _ceil((s["best"] + am * a[9]) / tick - 1e-9) * tick
                    s["sl"] = min(s["sl"], new)
                elif g == 4:
                    # bd.py: on the hour, stop = min(stop, lowest contract low since the entry + 3 × ATR of the 1h bar
                    # that just closed); a[9] is that ATR in the hh:59 row only
                    s["best"] = min(s["best"], a[2])
                    if (i + 1) % 60 == 0 and a[9] == a[9]:
                        new = _ceil((s["best"] + am * a[9]) / tick - 1e-9) * tick
                        s["sl"] = min(s["sl"], new)
                elif g == 2:
                    s["best"] = max(s["best"], a[1]) if sd > 0 else min(s["best"], a[2])
                    if (i + 1) % 5 == 0 and sd * (s["best"] - s["ep"]) >= s["dist"]:
                        new = s["best"] - sd * am * a[9]
                        new = (_floor(new / tick + 1e-9) if sd > 0 else _ceil(new / tick - 1e-9)) * tick
                        s["sl"] = max(s["sl"], new) if sd > 0 else min(s["sl"], new)
                else:
                    s["best"] = max(s["best"], a[1]) if sd > 0 else min(s["best"], a[2])
                    new = s["best"] - sd * am * a[9]
                    new = (_floor(new / tick + 1e-9) if sd > 0 else _ceil(new / tick - 1e-9)) * tick
                    s["sl"] = max(s["sl"], new) if sd > 0 else min(s["sl"], new)
                # New stop takes effect only next minute; never fill from this completed bar.
                if s["sl"] != old:
                    acts.append(dict(type="stop", i=i, cand=c, stop=s["sl"], old=old, best=s["best"], atr=a[9]))
            if reason:
                xp = raw if g == 5 and reason == 2 else raw * (1 - sd * .0002)
                if g == 1:
                    xp = raw * (1 + .0022 + (.01 if a[10] <= 0 else min(.01, .01 * s["q"] * raw / a[10])))
                if s["q"] > 0:
                    cost = s["q"] * xp * .0005 * fee
                    cash = sd * s["q"] * (xp - s["ep"]) - cost
                    self.wallet += cash
                    s["pnl"] += cash
                    s["fees"] += cost
                trade = dict(cand=c, g=g, entry_i=opened, exit_i=exit_i, side=sd, entry=s["ep"], qty=s["iq"], risk_distance=s["dist"],
                             net_pnl=s["pnl"], net_R=s["pnl"] / (s["iq"] * s["dist"]), fees=s["fees"], funding=s["fundp"],
                             exit_reason=reason, exit_price=xp, final_stop=s["sl"], liquidation_price=lp,
                             initial_margin=s["iq"] * s["ep"] / L, raw_exit=raw)
                self._realize(g, s["pnl"])
                if g == 4:                # kept so that `unclose` can take this close back (the 12 h wait hangs on it)
                    undo = self.__dict__.setdefault("b_undo", {}).setdefault(c.sym, [])
                    undo.append([c.cid, self.lastclose.get(f"{g}:{c.sym}"), s["pnl"]])
                    del undo[:-8]
                self.lastclose[f"{g}:{c.sym}"] = exit_i
                self.slots[k] = _slot()
                self.audit["exits"] += 1
                acts.append(dict(type="exit", i=exit_i, cand=c, reason=EXIT_REASON[reason], price=xp, trade=trade, wallet=self.wallet))
                self.peak = max(self.peak, self.wallet)
                if self._guard(i):
                    acts.append(dict(type="peak_halt", i=i, wallet=self.wallet, peak=self.peak))
        self.peak = max(self.peak, self.wallet)
        if self._guard(i):
            acts.append(dict(type="peak_halt", i=i, wallet=self.wallet, peak=self.peak))
        eq = self.wallet
        for k in range(SLOTS):
            s = self.slots[k]
            c = s["c"]
            if c is None:
                continue
            a = rows(c, i)
            eq += c.sd * s["q"] * (a[7] - s["ep"])
        if eq <= self.base * .9:
            if not self.halt:
                self.audit["daily_halts"] += 1
                acts.append(dict(type="daily_halt", i=i, equity=eq, base=self.base))
            self.halt = True
        self.prev_eq = eq
        self.closed_i = i
        return acts

    def equity(self):
        return self.prev_eq

    def live_closed(self, sym, i, price, reason="exchange"):
        """LIVE mode only: the exchange closed `sym` (stop fired / safety close) → drop the slot at `price` (no fee
        model: the engine journal holds the real fill). Returns the trade dict or None."""
        for k, s in enumerate(self.slots):
            c = s["c"]
            if c is not None and c.sym == sym:
                cash = c.sd * s["q"] * (price - s["ep"])
                self.wallet += cash
                s["pnl"] += cash
                self._realize(c.g, s["pnl"])
                self.lastclose[f"{c.g}:{sym}"] = i
                self.__dict__.get("b_undo", {}).pop(sym, None)     # a real close is never taken back
                self.slots[k] = _slot()
                return dict(cand=c, exit_i=i, exit_price=price, reason=reason)
        return None

    def drop(self, cid):
        """LIVE mode only: the engine did not open this entry (refused / post-only unfilled) → free the slot, give the
        modelled entry fee back. Returns the candidate or None."""
        for k, s in enumerate(self.slots):
            c = s["c"]
            if c is not None and c.cid == cid:
                self.wallet += s["fees"]
                self.slots[k] = _slot()
                return c
        return None

    def unclose(self, cid) -> bool:
        """LIVE mode only, B: the engine never sent entry `cid`, but the book had already closed it by itself
        (minutes caught up after a pause: entered and stopped out in the book before the engine saw the intent, which
        it then refused as late). No position ever existed, so that close must not start the 12 h wait: put the
        symbol's last close back to what it was before this trade and take the modelled result out of the component
        sum. The wallet is not touched (live it is the exchange's, synced every minute). Several such trades of one
        symbol are undone one by one in any order. True when something was undone."""
        for sym, undo in self.__dict__.get("b_undo", {}).items():
            for k, (ucid, prev, pnl) in enumerate(undo):
                if ucid != cid:
                    continue
                if k + 1 < len(undo):
                    undo[k + 1][1] = prev             # a later close of the symbol now follows what this one followed
                elif prev is None:
                    self.lastclose.pop(f"4:{sym}", None)
                else:
                    self.lastclose[f"4:{sym}"] = prev
                self.realized[4] -= pnl
                del undo[k]
                return True
        return False

    def sync_wallet(self, wallet):
        """LIVE mode only: realised wallet from the exchange replaces the book's (sizing uses the real account)."""
        self.wallet = float(wallet)
        if self.v_risk_pct and self.exchange_exits and self.lo is None:
            self.capital = self.peak = self.base = self.prev_eq = self.eventeq = self.wallet


def _load(st: dict) -> dict:
    d = dict(st)
    d["slots"] = [dict(s, c=Cand.from_dict(s["c"]) if s.get("c") else None) for s in st["slots"]]
    return d
