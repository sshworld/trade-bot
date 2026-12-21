"""bundle_v5 — bundle v2 (M/D/R/H) + V5 regime risk + E3 full trailing exit, as a live_v6 strategy.

Research source (read-only): lab/p179_exit_decision (E3), lab/p172 (V5), lab/p177 (same-minute equity fix),
lab/p102/p116 (bundle v2, IV weights), components p49 (M), p00d (D), p14 R2_H4_range (R), p98 H52-E20 (H).

Layers:
  bundle_v5_signals.py  raw signals from completed bars (pure)
  bundle_v5_core.py     the research account book: owner guards, sizing, stops, trailing, exits (pure, exact port)
  BundleDriver          per minute i: book.close_minute(i−1) on the completed bar, then the raw signals of minute i,
                        then book.open_minute(i) on minute-open data. Data comes from a `Market` (live REST / replay).
  PaperPort / EnginePort  what the book's actions turn into:
      PaperPort   → JSONL ledger + Telegram (virtual fills = the research fill rules); NO exchange order call exists
                    on this path (the paper market data client has no write method at all).
      EnginePort  → V6Engine intents: enter (fixed qty / absolute stop / leverage; pre-armed exchange stop, closePosition
                    stop after the fill), stop (new stop confirmed THEN old cancelled), exit (reduceOnly market).
                    The engine owns conditional take profits and reads back their actual fills.

Choose with LIVE_V6_STRATEGY=bundle_v5; LIVE_V6_PAPER=1 runs the paper loop (live_v6/bundle_paper.py).
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from ..events import Kline
from ..exchange import MAINNET_URL
from ..tgtext import balance_line, sizing_diff
from .base import DataNotReady, Strategy
from . import bundle_v5_signals as SG
from . import bundle_v5_avwap as V
from .bundle_v5_core import (B_EXIT_TERMS, FIXED_RISK_MULT, GN, H_EXIT_V2, M_EXIT_TERMS, R_EXIT_TERMS, Book, Cand,
                             fixed_fraction_weights)

log = logging.getLogger("live_v6.bundle_v5")
CORE = GN[:4]                       # M, D, R, H: the components of LIVE_V6_BUNDLE_RISK_PCT that must all be written
NO_FILL = ("late", "confirmed_unfilled")   # engine reasons that prove an entry order was never sent / never filled
B_RESYNC_AFTER = (1, 5, 15)         # minutes after a B stop is seen looser on the exchange than in the book: ask again
KST = timezone(timedelta(hours=9))
NAN = float("nan")


V_MINUTE_RETRY_MS = 6_500   # retry an unpublished minute until T+6.5 s; resting quotes expire at T+8 s (engine)


def kst(i_min) -> str:
    return datetime.fromtimestamp(int(i_min) * 60, KST).strftime("%Y-%m-%d %H:%M")


@dataclass
class BundleConfig:
    fee_mult: float = 1.0           # research fee1 = taker 0.05 % (fee2 stress = 2.0)
    capital: float = 106.0          # paper starting wallet (research 106 USDT)
    schedule_path: str | None = None
    d_enabled: bool = True
    delay_s: float = 3.0            # act this long after a minute boundary (bars settle)
    atomic: bool = True             # roll the minute back on DataNotReady (live); replay sets False (speed)
    end: int | None = None          # replay only: research period end (exclusive) → period_end exits
    risk_pct: tuple | None = None   # fixed-fraction sizing: % of the wallet risked per trade by (M, D, R, H); 0 = off.
    #                                 None = legacy IV weights x LIVE_V6_BUNDLE_RISK_MULT
    margin: str = "sleeve"          # "pooled": no per-component margin budget, only the account's free margin
    h_exit_policy: str | None = None
    r_exit_policy: str | None = None   # one whole-qty TP on new R longs: v1 +15R, v2 +2R
    r_long_only: bool = False          # R shorts skipped (r_short_off)
    r_notional_cap: float | None = None   # R notional ≤ cap × wallet (the r2_sizing grid used 2)
    m_short_only: bool = False         # M longs skipped (m_long_off)
    m_exit_policy: str | None = None   # one far whole-qty TP (+15R) on new M shorts instead of the +1R half
    b_risk_pct: float = 0.0            # B (72 h-low breakdown short, BTC/ETH): % of the wallet risked per trade; 0 = off
    b_notional_cap: float | None = None   # B notional per symbol ≤ cap × wallet (breakdown_design used 1)
    b_exit_policy: str | None = None   # one far whole-qty TP (+15R) on B shorts: the trail / 72 h limit are the exits
    v_risk_pct: float = 0.0
    v_exit_policy: str | None = None
    v_dedicated_account: bool = False  # operator confirms manual/external orders use another account
    v_floor_pct: float = 0.0           # V under the exchange minimum is raised to it while its stop loss ≤ this % of the wallet
    v_qvol_min: float = V.QVOL_MIN

    def __post_init__(self):
        if self.h_exit_policy not in (None, H_EXIT_V2):
            raise ValueError(f"unknown LIVE_V6_BUNDLE_H_EXIT_POLICY: {self.h_exit_policy!r}")
        if self.r_exit_policy is not None and self.r_exit_policy not in R_EXIT_TERMS:
            raise ValueError(f"unknown LIVE_V6_BUNDLE_R_EXIT_POLICY: {self.r_exit_policy!r}")
        if self.r_exit_policy and not self.r_long_only:
            raise ValueError("LIVE_V6_BUNDLE_R_EXIT_POLICY needs LIVE_V6_BUNDLE_R_LONG_ONLY=1 (the recipe is long only)")
        if self.m_exit_policy is not None and self.m_exit_policy not in M_EXIT_TERMS:
            raise ValueError(f"unknown LIVE_V6_BUNDLE_M_EXIT_POLICY: {self.m_exit_policy!r}")
        if self.m_exit_policy and not self.m_short_only:
            raise ValueError("LIVE_V6_BUNDLE_M_EXIT_POLICY needs LIVE_V6_BUNDLE_M_SHORT_ONLY=1 (the recipe is short only)")
        if self.m_exit_policy and self.risk_pct is not None and not self.risk_pct[0] > 0:
            raise ValueError("LIVE_V6_BUNDLE_M_EXIT_POLICY needs M > 0 in LIVE_V6_BUNDLE_RISK_PCT (M is off)")
        if self.r_notional_cap is not None and not 0 < self.r_notional_cap <= 5:
            raise ValueError(f"LIVE_V6_BUNDLE_R_NOTIONAL_CAP must be in (0, 5]: {self.r_notional_cap!r}")
        if not (isinstance(self.b_risk_pct, (int, float)) and not isinstance(self.b_risk_pct, bool)
                and math.isfinite(self.b_risk_pct) and self.b_risk_pct >= 0):
            raise ValueError(f"B in LIVE_V6_BUNDLE_RISK_PCT must be a finite number >= 0: {self.b_risk_pct!r}")
        if self.b_exit_policy is not None and self.b_exit_policy not in B_EXIT_TERMS:
            raise ValueError(f"unknown LIVE_V6_BUNDLE_B_EXIT_POLICY: {self.b_exit_policy!r}")
        if self.b_notional_cap is not None and (isinstance(self.b_notional_cap, bool)
                                                or not 0 < self.b_notional_cap <= 5):
            raise ValueError(f"LIVE_V6_BUNDLE_B_NOTIONAL_CAP must be in (0, 5]: {self.b_notional_cap!r}")
        if self.b_exit_policy and not self.b_risk_pct > 0:
            raise ValueError("LIVE_V6_BUNDLE_B_EXIT_POLICY needs B > 0 in LIVE_V6_BUNDLE_RISK_PCT (B is off)")
        if self.b_risk_pct > 0:
            if self.risk_pct is None or self.margin != "pooled":
                raise ValueError("B > 0 needs LIVE_V6_BUNDLE_RISK_PCT with M, D, R, H and LIVE_V6_BUNDLE_MARGIN=pooled "
                                 "(B has no IV weight and no sleeve budget)")
            if not self.b_exit_policy:
                raise ValueError("B > 0 needs LIVE_V6_BUNDLE_B_EXIT_POLICY=b_exit_v1 (without it the engine would place "
                                 "the default +1R half take-profit)")
            if self.b_notional_cap is None:
                raise ValueError("B > 0 needs LIVE_V6_BUNDLE_B_NOTIONAL_CAP (notional per symbol, × wallet)")
        if (not isinstance(self.v_risk_pct, (int, float)) or isinstance(self.v_risk_pct, bool)
                or not math.isfinite(self.v_risk_pct) or self.v_risk_pct < 0):
            raise ValueError("V in LIVE_V6_BUNDLE_RISK_PCT must be a finite number >= 0")
        if self.v_exit_policy not in (None, V.EXIT_POLICY):
            raise ValueError(f"unknown LIVE_V6_BUNDLE_V_EXIT_POLICY: {self.v_exit_policy!r}")
        if (not isinstance(self.v_floor_pct, (int, float)) or isinstance(self.v_floor_pct, bool)
                or not math.isfinite(self.v_floor_pct) or self.v_floor_pct < 0):
            raise ValueError("LIVE_V6_BUNDLE_V_FLOOR_PCT must be a finite number >= 0")
        if (not isinstance(self.v_qvol_min, (int, float)) or isinstance(self.v_qvol_min, bool)
                or not math.isfinite(self.v_qvol_min) or self.v_qvol_min < 0):
            raise ValueError("LIVE_V6_V_QVOL_MIN must be a finite number >= 0")
        if self.v_risk_pct:
            if self.risk_pct is None or self.margin != "pooled" or self.v_exit_policy != V.EXIT_POLICY:
                raise ValueError("V > 0 needs fixed RISK_PCT, MARGIN=pooled and V_EXIT_POLICY=v_exit_v1")


def sizing_from_env(env=None) -> dict:
    """BundleConfig kwargs from the environment. Ratios only - no USDT amount is configured anywhere.

      LIVE_V6_BUNDLE_RISK_PCT="M:2,D:0,R:0,H:9"   % of the wallet risked per trade, all four required, 0 = component off
      LIVE_V6_BUNDLE_MARGIN=pooled|sleeve          default sleeve (legacy); pooled only together with RISK_PCT
      LIVE_V6_BUNDLE_H_EXIT_POLICY=h_exit_v2       optional exit recipe for newly opened H longs
      LIVE_V6_BUNDLE_R_EXIT_POLICY=r_exit_v1|r_exit_v2   optional exit recipe for newly opened R longs (needs R_LONG_ONLY=1)
      LIVE_V6_BUNDLE_R_LONG_ONLY=1|0               skip R shorts
      LIVE_V6_BUNDLE_R_NOTIONAL_CAP=2              R notional at most this multiple of the wallet
      LIVE_V6_BUNDLE_M_SHORT_ONLY=1|0              skip M longs
      LIVE_V6_BUNDLE_M_EXIT_POLICY=m_exit_v1       optional exit recipe for newly opened M shorts (needs M_SHORT_ONLY=1, M > 0)
      LIVE_V6_BUNDLE_RISK_PCT="...,B:2"            optional fifth entry: the B breakdown short (BTC/ETH), default 0 = off.
                                                   B > 0 needs the two lines below, MARGIN=pooled and (live) a market
                                                   LIVE_V6_ENTRY_MODE
      LIVE_V6_BUNDLE_B_EXIT_POLICY=b_exit_v1       exit recipe of B shorts (one far whole-qty TP; needs B > 0)
      LIVE_V6_BUNDLE_B_NOTIONAL_CAP=1              B notional per symbol at most this multiple of the wallet
      LIVE_V6_BUNDLE_RISK_PCT="...,V:0.5"          V maker entries at AVWAP, default 0; requires pooled margin,
                                                   global market mode and LIVE_V6_BUNDLE_V_EXIT_POLICY=v_exit_v1
      LIVE_V6_V_QVOL_MIN                          minimum leg / prior 30-day quote-volume rate, 0 disables

    Anything malformed refuses to start - a variable that is set but empty included: a sizing the operator did not
    write down must never be picked silently.

    RISK_PCT takes precedence over the legacy LIVE_V6_BUNDLE_RISK_MULT: with RISK_PCT set the multiplier is NOT applied
    (the book runs at the research multiplier 6 the fractions are defined for). RISK_MULT stays in the unit on
    purpose: the automatic rollback switches the code only, and a release from before this option ignores RISK_PCT -
    it must then find its old multiplier instead of the default 6."""
    env = os.environ if env is None else env
    out = {}
    if "LIVE_V6_BUNDLE_H_EXIT_POLICY" in env:
        out["h_exit_policy"] = env["LIVE_V6_BUNDLE_H_EXIT_POLICY"]
    if "LIVE_V6_BUNDLE_R_EXIT_POLICY" in env:
        out["r_exit_policy"] = env["LIVE_V6_BUNDLE_R_EXIT_POLICY"]
    if "LIVE_V6_BUNDLE_M_EXIT_POLICY" in env:
        out["m_exit_policy"] = env["LIVE_V6_BUNDLE_M_EXIT_POLICY"]
    if "LIVE_V6_BUNDLE_B_EXIT_POLICY" in env:
        out["b_exit_policy"] = env["LIVE_V6_BUNDLE_B_EXIT_POLICY"]
    if "LIVE_V6_BUNDLE_V_EXIT_POLICY" in env:
        out["v_exit_policy"] = env["LIVE_V6_BUNDLE_V_EXIT_POLICY"]
    for name, key in (("LIVE_V6_BUNDLE_R_LONG_ONLY", "r_long_only"), ("LIVE_V6_BUNDLE_M_SHORT_ONLY", "m_short_only")):
        if name in env:
            v = env[name].strip()
            if v not in ("0", "1"):
                raise ValueError(f"{name} must be 0 or 1: {v!r}")
            out[key] = v == "1"
    for name, key in (("LIVE_V6_BUNDLE_R_NOTIONAL_CAP", "r_notional_cap"), ("LIVE_V6_BUNDLE_B_NOTIONAL_CAP", "b_notional_cap")):
        if name in env:
            try:
                out[key] = float(env[name])
            except ValueError:
                raise ValueError(f"{name} must be a number: {env[name]!r}")
    margin = env.get("LIVE_V6_BUNDLE_MARGIN")
    if margin is not None:
        margin = margin.strip().lower()
        if margin not in ("sleeve", "pooled"):
            raise ValueError(f"LIVE_V6_BUNDLE_MARGIN must be sleeve or pooled: {margin!r}")
    out["margin"] = margin or "sleeve"
    raw = env.get("LIVE_V6_BUNDLE_RISK_PCT")
    if raw is None:
        if out["margin"] == "pooled":
            raise ValueError("LIVE_V6_BUNDLE_MARGIN=pooled needs LIVE_V6_BUNDLE_RISK_PCT (pooled is validated with "
                             "fixed fractions only)")
        return out
    got = {}
    for part in raw.split(","):
        k, sep, v = part.partition(":")
        k = k.strip().upper()
        if not sep or k not in GN or k in got:
            raise ValueError(f"LIVE_V6_BUNDLE_RISK_PCT: bad or repeated component in {part!r} (need M, D, R, H once each; "
                             "B and V optional)")
        try:
            x = float(v)
        except ValueError:
            raise ValueError(f"LIVE_V6_BUNDLE_RISK_PCT: {part!r} is not a number") from None
        if not math.isfinite(x) or x < 0:
            raise ValueError(f"LIVE_V6_BUNDLE_RISK_PCT: {part!r} must be a finite number >= 0")
        got[k] = x
    if not set(CORE) <= set(got):
        raise ValueError(f"LIVE_V6_BUNDLE_RISK_PCT needs all of M, D, R, H: {raw!r}")
    out["risk_pct"] = tuple(got[k] for k in CORE)
    if "B" in got:
        out["b_risk_pct"] = got["B"]
    if "V" in got:
        out["v_risk_pct"] = got["V"]
        if got["V"] > 0 and "LIVE_V6_BUNDLE_V_DEDICATED_ACCOUNT" in env:
            out["v_dedicated_account"] = env["LIVE_V6_BUNDLE_V_DEDICATED_ACCOUNT"].strip() == "1"
        if got["V"] > 0 and "LIVE_V6_BUNDLE_V_FLOOR_PCT" in env:
            try:
                out["v_floor_pct"] = float(env["LIVE_V6_BUNDLE_V_FLOOR_PCT"])
            except ValueError:
                raise ValueError("LIVE_V6_BUNDLE_V_FLOOR_PCT is not a number") from None
        if got["V"] > 0 and "LIVE_V6_V_QVOL_MIN" in env:
            try:
                out["v_qvol_min"] = float(env["LIVE_V6_V_QVOL_MIN"])
            except ValueError:
                raise ValueError("LIVE_V6_V_QVOL_MIN is not a number") from None
        if got["V"] > 0 and env.get("LIVE_V6_ENTRY_MODE", "market") != "market":
            raise ValueError("V > 0 needs LIVE_V6_ENTRY_MODE=market")
    return out


WARM_PER_MINUTE = 60     # symbols of daily history built per idle minute after a (re)start (≈ 600 request weight)
WARM_BUDGET_S = 5.0      # ... and at most this long: the slice runs on the engine's loop


class Market:
    """Data interface of the driver. Minute index = epoch minute; bars {t, o, h, l, c, qv}."""

    def bar(self, sym, i, forming=False): raise NotImplementedError        # contract 1m (forming: open known)
    def opening(self, sym, i): return self.bar(sym, i, forming=True)        # contract 1m of minute i, only its open used
    def stream_open(self, sym, i, o): pass                                  # live 1m kline stream: minute i opened at o
    def mark(self, sym, i, forming=False): raise NotImplementedError       # mark-price 1m
    def funding(self, sym, i): raise NotImplementedError                   # Σ funding rates stamped in minute i
    def qvol_rows(self, sym, interval, start, end): raise NotImplementedError
    def klines(self, sym, interval, end_i, n): raise NotImplementedError   # closed contract bars, close ≤ end_i (5/60/240/1440)
    def filters(self, sym): raise NotImplementedError                      # (step, minQty, minNotional, tick) | None
    def perpetuals(self): raise NotImplementedError                        # {sym: {"onboardDate": ms}}
    def daily_history(self, until_day): raise NotImplementedError          # {sym: [daily bars ≤ until_day]}
    def daily_day(self, day): raise NotImplementedError                    # {sym: bar of UTC day `day`}
    def prev_funding(self, sym, before_ms): raise NotImplementedError      # (rate, interval h) | None
    def announcements(self, now_ms): return []                              # new parsed announcements
    def book(self, sym): return None                                        # {"bid", "ask"} now (paper post-only)
    def btc_closes(self, until_day): raise NotImplementedError              # BTCUSDT daily closes, day ≤ until_day


class BundleDriver:
    def __init__(self, market: Market, port, cfg: BundleConfig | None = None, state: dict | None = None,
                 weights=None, regime=None, macro=None):
        self.m = market
        self.port = port
        self.cfg = cfg or BundleConfig()
        if weights is None and self.cfg.risk_pct is not None:      # fixed fraction of the wallet per component
            fixed = fixed_fraction_weights(self.cfg.risk_pct)
            weights = lambda i: fixed                              # noqa: E731
        self._weights = weights or (lambda i: SG.IV_FIXED)
        # fixed-fraction weights are defined for the research multiplier 6 (legacy: LIVE_V6_BUNDLE_RISK_MULT)
        self._book_kw = dict(margin=self.cfg.margin, h_exit_policy=self.cfg.h_exit_policy,
                             r_exit_policy=self.cfg.r_exit_policy, r_long_only=self.cfg.r_long_only,
                             r_notional_cap=self.cfg.r_notional_cap,
                             m_short_only=self.cfg.m_short_only, m_exit_policy=self.cfg.m_exit_policy,
                             b_risk_pct=self.cfg.b_risk_pct, b_notional_cap=self.cfg.b_notional_cap,
                             b_exit_policy=self.cfg.b_exit_policy,
                             v_risk_pct=self.cfg.v_risk_pct, v_floor_pct=self.cfg.v_floor_pct,
                             exchange_exits=isinstance(port, EnginePort),
                             risk_mult=FIXED_RISK_MULT if self.cfg.risk_pct is not None else None)
        self._regime_fn = regime                       # replay may inject; default: V5 from BTC daily closes
        self._v5 = {}                                  # decision day → score
        self.macro = macro if macro is not None else (
            SG.load_macro_schedule(self.cfg.schedule_path) if self.cfg.schedule_path and os.path.exists(self.cfg.schedule_path) else [])
        self.macro_status = "loaded" if self.macro else (
            "empty" if macro is not None or (self.cfg.schedule_path and os.path.isfile(self.cfg.schedule_path))
            else "missing" if self.cfg.schedule_path else "not_configured")
        self._last_macro_minute = max((t + 15 for t, _, _ in self.macro), default=None)
        self._macro_at = {}
        for t, kind, eid in self.macro:
            self._macro_at.setdefault(t + 15, []).append((t, kind, eid))
        st = state or {}
        self.v = V.Sleeve(market, st.get("v"), qvol_min=self.cfg.v_qvol_min) if self.cfg.v_risk_pct else None
        self.book = Book(fee=self.cfg.fee_mult, capital=self.cfg.capital, weights=self._weights, regime=self.regime,
                         state=st.get("book"), end=self.cfg.end, **self._book_kw)
        self.retest = {s: SG.RetestState(d) for s, d in (st.get("retest") or {}).items()}
        self.next_i = st.get("next_i")
        self.d = st.get("d") or {"seen": [], "lifecycle": [], "pending": []}
        self.daily: dict = {}                          # sym → SG.DailySeries (rebuilt from the exchange at start)
        self.daily_upto = None
        self._lev = {}
        self._atr1h = {}
        self._b_day = {}                               # B: UTC day → BTC daily gate
        self._b_armed = {}                             # B: (sym, hour boundary) → SG.b_arm result
        self._b_scan = {}                              # B: sym → [hour boundary, next minute to read, first break]
        self.notes: list = []
        self._warm = None                              # daily store being built ahead of the evaluation (warm_daily)
        self._warm_i = None                            # minute of its last slice
        # what sizes the entries, in words: logged at every start, kept in the state so that a start with a DIFFERENT
        # sizing than the previous run is reported to the owner (BundleV5.on_start) instead of passing unnoticed
        self.sizing = (f"고정 비율 {' '.join(f'{n} {r:g}%' for n, r in zip(GN, self.cfg.risk_pct))} · 증거금 {self.cfg.margin}"
                       if self.cfg.risk_pct is not None else
                       f"기존 IV 가중치 × 위험배수 {self.book.risk_mult:g} · 증거금 {self.cfg.margin}")
        if self.cfg.r_long_only or self.cfg.r_exit_policy or self.cfg.r_notional_cap is not None:
            self.sizing += (f" · R {'롱만' if self.cfg.r_long_only else '양방향'}"
                            + (f" 명목≤{self.cfg.r_notional_cap:g}배" if self.cfg.r_notional_cap is not None else "")
                            + (f" 청산 {self.cfg.r_exit_policy}" if self.cfg.r_exit_policy else ""))
        if self.cfg.m_short_only or self.cfg.m_exit_policy:
            self.sizing += (f" · M {'숏만' if self.cfg.m_short_only else '양방향'}"
                            + (f" 청산 {self.cfg.m_exit_policy}" if self.cfg.m_exit_policy else ""))
        if self.cfg.b_risk_pct > 0:                    # off: the line stays what it was (a changed line is reported)
            self.sizing += (f" · B 저점이탈 숏 {self.cfg.b_risk_pct:g}% 명목≤{self.cfg.b_notional_cap:g}배(종목별)"
                            f" 청산 {self.cfg.b_exit_policy}")
        if self.v is not None:
            self.sizing += f" · V 위험 {self.cfg.v_risk_pct:g}% 청산 {self.cfg.v_exit_policy}"
            if self.cfg.v_floor_pct:
                self.sizing += f" 최소주문 올림≤{self.cfg.v_floor_pct:g}%"
        self.sizing_was = st.get("sizing")             # None: a state from before this field
        if self.cfg.b_risk_pct > 0 and self.cfg.b_notional_cap > 1:
            # the adopted design is 1 × wallet per symbol; a larger cap is allowed (the research grid went to 5) but said
            log.warning("B 명목 상한 %g배는 채택안(종목별 지갑 1배) 밖입니다: 두 종목 합계 명목 ≤ 지갑 %g배. breakdown_design "
                        "결합 재생에서 한도 5배·위험 5%%부터 과다 베팅 구간(최대낙폭 84.9→86.6%% / 스트레스 88.1→94.1%%, "
                        "하루 −10%% 이하 37→57일)", self.cfg.b_notional_cap, 2 * self.cfg.b_notional_cap)
        log.info("bundle sizing: %s%s%s", self.sizing, "" if self.cfg.b_risk_pct > 0 else " · B 꺼짐",
                 " (LIVE_V6_BUNDLE_RISK_MULT is set but not applied in this mode)"
                 if self.cfg.risk_pct is not None and os.getenv("LIVE_V6_BUNDLE_RISK_MULT") else "")

    # ── persistence ──
    def state_dict(self) -> dict:
        return {"book": self.book.state(), "retest": {s: r.to_dict() for s, r in self.retest.items()},
                "next_i": self.next_i, "d": self.d, "sizing": self.sizing,
                **({"v": self.v.states} if self.v is not None else {})}

    def _restore(self, snap):
        self.book = Book(fee=self.cfg.fee_mult, capital=self.cfg.capital, weights=self._weights, regime=self.regime,
                         state=snap["book"], end=self.cfg.end, **self._book_kw)
        self.retest = {s: SG.RetestState(d) for s, d in snap["retest"].items()}
        self.next_i, self.d = snap["next_i"], snap["d"]
        if self.v is not None:
            self.v.states = snap["v"]

    # ── V5 regime: score of the last completed UTC day, applied from the next 00:00 UTC ──
    def regime(self, i):
        if self._regime_fn is not None:
            return self._regime_fn(i)
        day = (i // 1440 - 1) * 1440
        if day not in self._v5:
            closes = self.m.btc_closes(day)
            if not closes:
                raise DataNotReady("BTC daily closes for the V5 regime")
            self._v5[day] = SG.v5_score(closes)
            for k in [k for k in self._v5 if k < day - 3 * 1440]:
                del self._v5[k]
        return self._v5[day]

    # ── scheduling ──
    def due(self, now_ms) -> int | None:
        cur = int((now_ms - self.cfg.delay_s * 1000) // 60000)        # minute whose open we may act on
        if self.next_i is None:
            self.next_i = cur
        return self.next_i if self.next_i <= cur else None

    def sync_v_fill(self, journal):
        minute = journal["model_entry_open"] // 60_000
        if self.next_i is not None and self.next_i <= minute:
            return  # catch-up still needs the book as it stood before the exchange fill
        self.book.fill_v(Cand.from_dict(journal["v_quote"]), minute,
                         float(journal["entry_qty"]), float(journal["entry_px"]))

    def tick(self, now_ms, limit=None, *, v_journals=()) -> int:
        """Process every due minute (catch-up after a pause). Returns minutes processed."""
        n = 0
        while (limit is None or n < limit) and self.due(now_ms) is not None:
            for journal in v_journals:
                self.sync_v_fill(journal)
            if not self.process(self.next_i):
                break
            n += 1
        for journal in v_journals:
            self.sync_v_fill(journal)  # also expose fills during the last processed minute
        return n

    def process(self, i) -> bool:
        snap = copy.deepcopy(self.state_dict()) if self.cfg.atomic else None
        notes_before = len(self.notes)
        try:
            acts = []
            if self.book.open_i == i - 1 and self.book.closed_i != i - 1:
                acts += self.book.close_minute(i - 1, lambda c, k: self.row(c, k, False))
            cands = self.signals(i)
            acts += self.book.open_minute(i, lambda c, k: self.row(c, k, True), cands)
        except Exception as e:  # noqa: BLE001  the minute is rolled back and retried (live); replay re-raises
            if snap is None:
                raise
            self._restore(snap)
            del self.notes[notes_before:]                  # a rolled-back attempt must not report committed signals
            if isinstance(self.port, EnginePort):
                self.port.waiting(i, "data_not_ready" if isinstance(e, DataNotReady) else type(e).__name__)
            if isinstance(e, DataNotReady):
                log.info("minute %s not ready: %s", kst(i), e)
            else:
                log.warning("minute %s failed (%r) → retried", kst(i), e)
            return False
        self.next_i = i + 1
        self.port.handle(acts, i, self)
        return True

    # ── per-minute data row (research tape layout, see bundle_v5_core) ──
    def row(self, c: Cand, i, forming):
        b = self.m.bar(c.sym, i, forming)
        if b is None:
            raise DataNotReady(f"{c.sym} 1m bar {kst(i)}")
        mk = self.m.mark(c.sym, i, forming)
        g = c.g
        if (mk is None or (g == 5 and not mk.get("ok", True))) and g in (4, 5) and self.cfg.atomic and not forming:
            # B live: a COMPLETED mark minute that is not published yet must not be read as the contract bar - a
            # contract wick over the stop would send a real market exit while the exchange stop (mark price) has not
            # fired. The forming minute is different: the open half reads only its open (funding / equity, no order),
            # and a few seconds into a minute REST often has no forming mark bar yet - waiting for it would push the
            # whole minute (every sleeve's stop update and entry) to the next tick for as long as B holds.
            raise DataNotReady(f"{c.sym} 1m mark {kst(i)}")
        mk = mk or b                                       # research astra: a missing mark minute is the contract bar
        if g == 5:
            a9 = NAN  # fixed V protection
        elif g == 0:
            a9 = self.atr1h(c.sym, i)
        elif g == 4:                                   # trail on the hour: ATR of the 1h bar closing with minute i
            a9 = self._b_atr(c.sym, i + 1) if (i + 1) % 60 == 0 and not forming else NAN
        elif g == 2:
            a9 = self.lev(c.sym, (i // 5 + 1) * 5)[1][1] if (i + 1) % 5 == 0 else NAN
        elif g == 3:
            day = (i // 1440 - 1) * 1440
            self._ensure_daily(day)                    # after a restart the daily store is rebuilt here too
            s = self.daily.get(c.sym)
            a9 = s.atr[s.t.index(day)] if s is not None and day in s.t else NAN
            if a9 != a9:
                raise DataNotReady(f"{c.sym} daily ATR for {kst(day)}")
        else:
            a9 = SG.d_atr(self._d_bars(c.sym, i - 14, i, forming), i) if not forming else NAN
        a10 = a11 = 0.0
        if g == 1:
            p = self.m.bar(c.sym, i - 1)
            a10 = p.get("qv", 0.0) if p else 0.0
            if forming and i == c.i:
                hs = [(self.m.mark(c.sym, k) or self.m.bar(c.sym, k) or {}).get("h") for k in range(i - 20, i)]
                if any(h is None for h in hs):
                    raise DataNotReady(f"{c.sym} marks before the D entry")
                a11 = max(hs)
        return [b["o"], b["h"], b["l"], b["c"], mk["o"], mk["h"], mk["l"], mk["c"], self.m.funding(c.sym, i), a9, a10, a11]

    def _d_bars(self, sym, a, b, forming=False):
        out = {}
        for k in range(a - 1, b + 1):
            x = self.m.bar(sym, k, forming and k == b)
            if x is not None:
                out[k] = x
        return out

    def atr1h(self, sym, i):
        hr = (i // 60) * 60                                # ATR of the hour bar that closed at hr
        if (sym, hr) not in self._atr1h:
            bars = self.m.klines(sym, 60, hr, 1000)
            if not bars or bars[-1]["t"] + 60 != hr:
                raise DataNotReady(f"{sym} 1h bars up to {kst(hr)}")
            self._atr1h = {k: v for k, v in self._atr1h.items() if k[1] >= hr - 120}
            self._atr1h[(sym, hr)] = SG.wilder_atr(bars)[-1]
        return self._atr1h[(sym, hr)]

    def _b_atr(self, sym, hr):
        """B trail: ATR of the 1h bar that closed at `hr`, on the bars the arming uses (the unbroken run that ends
        there). A run shorter than the arming needs must not stop the trail: then all bars, as atr1h."""
        key = (sym, hr, "B")
        if key not in self._atr1h:
            bars = self.m.klines(sym, 60, hr, 1000)
            if not bars or bars[-1]["t"] + 60 != hr:
                raise DataNotReady(f"{sym} 1h bars up to {kst(hr)}")
            tail = SG.b_tail(bars, 60)
            self._atr1h = {k: v for k, v in self._atr1h.items() if k[1] >= hr - 120}
            self._atr1h[key] = SG.wilder_atr(tail if len(tail) >= SG.B_NEED[60] else bars)[-1]
        return self._atr1h[key]

    def lev(self, sym, T):
        """(j, (close, atr, hi, lo, bt)) of the last 4h bar closed at or before minute T."""
        c4 = (T // 240) * 240
        if (sym, c4) not in self._lev:
            bars = self.m.klines(sym, 240, c4, 1000)
            if not bars or bars[-1]["t"] + 240 != c4:
                raise DataNotReady(f"{sym} 4h bars up to {kst(c4)}")
            rows = SG.htf_levels(bars)
            done = getattr(self.m, "complete_upto", None)
            if done is not None and c4 > done():           # 4h bar still forming (open half of hh:59): use, don't keep
                return (c4, rows[-1])
            self._lev = {k: v for k, v in self._lev.items() if k[1] >= c4 - 480}
            self._lev[(sym, c4)] = (c4, rows[-1])
        return self._lev[(sym, c4)]

    # ── raw signals of minute i (research order) ──
    def signals(self, i):
        # A component whose weight is 0 is off: none of its data is read, so a gap in data nobody uses cannot hold the
        # minute up (the minute is atomic - a DataNotReady here also postpones every stop update of open positions).
        w = self._weights(i)
        self.enabled = [g for g, weight in zip(GN, w) if weight > 0 and (g != "D" or self.cfg.d_enabled)]
        if self.cfg.b_risk_pct > 0:
            self.enabled.append("B")
        raw = []
        for t, kind, eid in (self._macro_at.get(i, []) if w[0] > 0 else []):
            for sym in SG.M_SYMS:
                full = {k: self.m.bar(sym, k, k == i) for k in range(t, i + 1)}
                if self.cfg.atomic and full.get(i) is None:
                    # as R below (live 2026-11-30): the forming bar of minute i not published yet is "not yet", not the
                    # research gap - roll the minute back and retry instead of dropping the release as invalid_minutes.
                    raise DataNotReady(f"{sym} forming 1m bar {kst(i)}")
                bars = {k: v for k, v in full.items() if v is not None and v.get("ok", True)}   # research `valid`
                marks = {k: (self.m.mark(sym, k) or full.get(k)) for k in range(t, i)}   # astra: missing mark = contract
                f = self.m.filters(sym)
                at = self.atr1h(sym, i) if full.get(i) is not None else NAN
                sig, why = SG.m_signal(sym, t, bars, marks, at, f[3])
                reason = "missing_atr" if why == "below_threshold" and not at > 0 else why
                self._note(i, "M", sym, sig, reason, dict(event=kind, event_id=eid))
                if sig:
                    raw.append(sig)
        if i % 5 == 0 and w[2] > 0:
            for sym in SG.S:
                feat = self._retest_step(sym, i)
                if feat is None:
                    if isinstance(self.port, EnginePort):
                        self._note(i, "R", sym, None, "no_setup", {})
                    continue
                b = self.m.bar(sym, i, True)
                mk = self.m.mark(sym, i, True)
                if self.cfg.atomic and (b is None or mk is None):
                    # live 2026-11-30: a few seconds into minute i REST often has not published the forming contract /
                    # mark bar yet - that is "not yet", not the research gap (`valid` False). Roll the minute back and
                    # retry; once minute i+1 exists a real gap comes back as the ok=False filler and is R_invalid.
                    raise DataNotReady(f"{sym} forming 1m {'bar' if b is None else 'mark'} {kst(i)}")
                f = self.m.filters(sym)
                ok = b is not None and b.get("ok", True) and mk is not None and mk.get("ok", True)   # p14 `valid`
                sig, why = SG.r_candidate(sym, i, feat, b["o"] if b else NAN, f[3], valid=ok)
                self._note(i, "R", sym, sig, why, dict(feat=list(feat)))
                if sig:
                    raw.append(sig)
        if i % 1440 == 0 and w[3] > 0:
            sig = self._h_signal(i)
            if sig:
                raw.append(sig)
        # D off still follows the notices while a D position is open: a later futures-delisting notice shortens its hold
        if self.cfg.d_enabled and (w[1] > 0 or any(s["c"].g == 1 for _, s in self.book.positions())):
            raw += self._d_signals(i)
        if self.cfg.b_risk_pct > 0:
            raw += self._b_signals(i)
        if self.v is not None:
            self.enabled.append("V")
            v_signals = []
            for sym in SG.S:
                before = copy.deepcopy(self.v.states.get(sym))
                crossing = {}
                try:
                    sig, why = self.v.signal(sym, i, getattr(self.book, "v_filled", {}).get(sym))
                    opening = self.v.market.opening(sym, i) if sig else None
                    if sig and sig["sd"] * (opening["o"] - sig["e"]) <= 0:
                        crossing = dict(confirmed=(sig.get("info") or {}).get("confirmed"),
                                        side=sig["sd"], entry=sig["e"], current=opening["o"])
                        sig, why = None, "crossing"   # a GTX there would take liquidity: no quote, no margin held
                except V.FormingMinuteNotPublished:
                    if getattr(self, "retry_minute", lambda: False)():
                        self.retrying = True   # one verdict per attempt: the commit check must not flip it
                        raise   # judged when the read fails: a slow read past the window degrades, not retries
                    if before is None:
                        self.v.states.pop(sym, None)
                    else:
                        self.v.states[sym] = before
                    self.v.samples.pop(sym, None)
                    sig, why = None, "data_not_ready"
                except (DataNotReady, httpx.RequestError):
                    # A missing V bar withdraws this symbol's quote. Other sleeves still get their minute.
                    if before is None:
                        self.v.states.pop(sym, None)
                    else:
                        self.v.states[sym] = before
                    self.v.samples.pop(sym, None)
                    sig, why = None, "data_not_ready"
                if sig or why:
                    self._note(i, "V", sym, sig, why, sig["info"] if sig else crossing)
                if sig:
                    v_signals.append(sig)
            raw.extend(sorted(v_signals, key=lambda x: (x["info"]["confirmed"], x["sym"])))
        out = []
        for x in SG.research_order(raw):
            f = x["filters"] if x["g"] == 5 else self.m.filters(x["sym"])
            if f is None:
                self._note(i, GN[x["g"]], x["sym"], None, "no_filters", {})
                continue
            cid = f"{GN[x['g']]}-{x['sym']}-{x['i']}"
            out.append(Cand(cid=cid, g=x["g"], sym=x["sym"], i=x["i"], sd=x["sd"], e=x["e"], sl=x["sl"], tp=x["tp"], L=x["L"],
                            step=f[0], minq=f[1], minn=f[2], tick=f[3], last=x["last"], info=x.get("info") or {}))
        return out

    # ── B: gated 72 h-low breakdown short (research/tradebot/short_retro/breakdown_design, entry B / gate G1) ──
    def _b_arm(self, sym, th):
        """Arming of the hour that starts at the boundary `th` (SG.b_arm), read once per hour and symbol. Missing or
        late bars are "not yet": DataNotReady, never "no signal"."""
        key = (sym, th)
        if key not in self._b_armed:
            off = lambda why: dict(armed=False, why=why, level=NAN, atr=NAN)   # noqa: E731
            day = (th // 1440) * 1440                  # the last completed UTC day closes here (≤ th)
            gate = self._b_day.get(day)
            if gate is None:
                gate = self._b_bars(SG.B_SYMS[0], 1440, day, 2 * SG.B_SMA_DAYS)
                if not isinstance(gate, str):          # bar_gap / short_history is not kept: read again next hour
                    gate = SG.b_gate_daily([b["c"] for b in gate])
                    self._b_day = {day: gate}
            if isinstance(gate, str):
                arm = off(gate)                        # never armed on it, and said every hour
            elif not gate:
                arm = off("gate_btc_daily")
            else:
                h4 = self._b_bars(sym, 240, (th // 240) * 240, 1000)
                if isinstance(h4, str):
                    arm = off(h4)
                elif not SG.b_gate_4h(h4):
                    arm = off("gate_4h")
                else:
                    h1 = self._b_bars(sym, 60, th, 1000)
                    arm = off(h1) if isinstance(h1, str) else SG.b_line(h1)
            self._b_armed = {k: v for k, v in self._b_armed.items() if k[1] >= th - 60}
            self._b_armed[key] = arm
        return self._b_armed[key]

    def _b_bars(self, sym, interval, end, n):
        """The completed `interval` bars B computes on, the last one closing at `end` - or the reason there are none.
        A late last bar is "not yet" (DataNotReady). A hole in the reply: only the unbroken run after it is used, as if
        the history began there, and only once it is as long as the research warm-up (SG.B_NEED: 50 daily closes,
        101 4h bars, 72 1h bars); until then "bar_gap". Bars before a hole never enter a value. A reply without a
        hole that is too short is "short_history": named for what it is (not a closed gate) and read again the next
        hour - not DataNotReady, because the live market replays a cached reply to every retry of the minute (the
        daily one for the whole UTC day), which would hold up every sleeve's stop updates for data B alone wants."""
        bars = self.m.klines(sym, interval, end, n)
        if not bars or bars[-1]["t"] + interval != end:
            raise DataNotReady(f"{sym} {interval}m bars up to {kst(end)}")
        tail = SG.b_tail(bars, interval)
        if len(tail) >= SG.B_NEED[interval]:
            return tail
        return "bar_gap" if len(tail) < len(bars) else "short_history"

    def _b_first_break(self, sym, th, i, level):
        """(minute of the first completed 1m bar in [th, i) that closed below the line or None, minute of a gap or
        None). Each bar is read once; a restart or another hour starts again from th. A bar that is not there yet is
        DataNotReady (live). A real gap (the ok=False filler; a missing bar in replay) before the first break ends the
        hour: what that minute closed at is unknown, so a later close would not be known to be the FIRST break."""
        st = self._b_scan.get(sym)
        if st is None or st[0] != th or st[1] > i:
            st = self._b_scan[sym] = [th, th, None, None]
        while st[2] is None and st[3] is None and st[1] < i:
            b = self.m.bar(sym, st[1])
            if b is None and self.cfg.atomic:
                raise DataNotReady(f"{sym} 1m bar {kst(st[1])}")
            if b is None or not b.get("ok", True):
                st[3] = st[1]
            elif b["c"] < level:
                st[2] = st[1]
            st[1] += 1
        return st[2], st[3]

    def _b_signals(self, i):
        th = ((i - 1) // 60) * 60                      # the confirming bar i−1 belongs to the hour armed at th
        out = []
        for sym in SG.B_SYMS:
            hourly = i == th + 1                       # one line per hour and symbol says why B is (not) waiting
            lc = self.book.lastclose.get(f"4:{sym}")
            if any(s["c"].g == 4 and s["c"].sym == sym for _, s in self.book.positions()):
                why, arm = "holding", None
            elif lc is not None and th < lc + SG.B_COOL_MIN:
                why, arm = "cooldown", None
            else:
                arm = self._b_arm(sym, th)
                why = "armed" if arm["armed"] else arm["why"]
            if arm is None or not arm["armed"]:
                if hourly:
                    self._note(i, "B", sym, None, why, {})
                continue
            if hourly:
                self._note(i, "B", sym, None, why, dict(level=arm["level"], atr=arm["atr"]))
            hit, gap = self._b_first_break(sym, th, i, arm["level"])
            if gap == i - 1:
                self._note(i, "B", sym, None, "invalid_minutes", dict(level=arm["level"]))
            if hit != i - 1:
                continue                               # no close under the line yet, or the hour's break is behind us
            ref = (self.m.bar(sym, i - 1) or {}).get("c", NAN)
            if not ref < arm["level"]:                 # read again at the decision: the confirming close must stand
                self._b_scan.pop(sym, None)            # scan the hour again on the retry
                if self.cfg.atomic:
                    raise DataNotReady(f"{sym} 1m bar {kst(i - 1)} changed")
                continue
            b = self.m.bar(sym, i, True)
            if b is None and self.cfg.atomic:
                raise DataNotReady(f"{sym} forming 1m bar {kst(i)}")
            f = self.m.filters(sym)
            if f is None:
                self._note(i, "B", sym, None, "no_filters", {})
                continue
            sig, why = SG.b_candidate(sym, i, arm, ref, b["o"] if b is not None and b.get("ok", True) else NAN, f[3])
            self._note(i, "B", sym, sig, why, dict(level=arm["level"], atr=arm["atr"], ref=ref))
            if sig:
                out.append(sig)
        return out

    def _note(self, i, comp, sym, sig, why, extra):
        if sig is not None or why != "below_threshold" or isinstance(self.port, EnginePort):
            note = dict(i=i, comp=comp, sym=sym, signal=sig is not None, why=why, **extra)
            if sig is not None and isinstance(self.port, EnginePort):
                note.update(cid=f"{comp}-{sym}-{i}", side=int(sig["sd"]))
            self.notes.append(note)

    def _retest_step(self, sym, i):
        """Feed the 5m bar closing at i; warm the state machine from the last 4h boundary on first use / after a gap."""
        st = self.retest.get(sym)
        if st is None or st.last_t < 0 or i - 5 - st.last_t > 5 * 1000:
            st = self.retest[sym] = SG.RetestState()
            start = (i // 240) * 240 - 5 if i % 240 else i - 5     # bar that closes on the latest 4h boundary ≤ i
        else:
            start = st.last_t + 5
        feat = None
        if start < i - 5:
            bars = self.m.klines(sym, 5, i - 5, (i - 5 - start) // 5 + 1)
            for b in bars:
                if start <= b["t"] < i - 5:
                    st.step(b, self.lev(sym, b["t"] + 5))
        bars = self.m.klines(sym, 5, i, 1)
        if not bars or bars[-1]["t"] != i - 5:
            raise DataNotReady(f"{sym} 5m bar closing {kst(i)}")
        feat = st.step(bars[-1], self.lev(sym, i))
        return feat

    def _ensure_daily(self, day):
        """Daily store (p98 universe) up to the UTC day `day` (one call per new day; full history on first use)."""
        if self.daily_upto is None:
            hist = self.m.daily_history(day)
            if not hist:
                raise DataNotReady("daily history")
            self.daily = {}
            for sym, bars in hist.items():
                s = self.daily[sym] = SG.DailySeries()
                for b in bars:
                    s.add(b["t"], b["h"], b["l"], b["c"], b["qv"])
            self.daily_upto = day
        elif self.daily_upto < day:
            t0 = time.monotonic()
            rows = self.m.daily_day(day)
            if rows is None:
                raise DataNotReady(f"daily bars {kst(day)}")
            for sym, b in rows.items():
                self.daily.setdefault(sym, SG.DailySeries()).add(b["t"], b["h"], b["l"], b["c"], b["qv"])
            self.daily_upto = day
            # this runs inside the 00:00 UTC evaluation: an entry older than 90 s is refused by the engine
            log.info("daily store: %s added for %d symbols in %.1f s", kst(day)[:10], len(rows), time.monotonic() - t0)

    def warm_daily(self, n=WARM_PER_MINUTE, budget_s=WARM_BUDGET_S, clock=time.monotonic):
        """H after a (re)start. The first build of the daily store (≈540 symbols since 2023: three minutes of requests
        paced under the weight limit) used to happen AT the 00:00 UTC evaluation. That made the minute's entry intent
        older than the engine's 90 s limit, so the breakout of the first day after every restart was refused as late,
        and every stop update waited those minutes too. Build the store ahead of time instead: at most `n` symbols
        and `budget_s` seconds per call, one call per minute (the live strategy calls this in minutes that produced
        no order; the market refuses a read when the minute's request weight is already high). Only a head start:
        it never raises, and an unfinished build leaves the blocking load of _ensure_daily in place."""
        if self.daily_upto is not None or self.next_i is None:
            self._warm = None
            return
        i = self.next_i - 1                              # the minute just processed
        symbols, bars_of = getattr(self.m, "daily_symbols", None), getattr(self.m, "daily_bars", None)
        if symbols is None or bars_of is None or self._weights(i)[3] <= 0 or i == self._warm_i:
            return
        self._warm_i = i                                 # one slice per minute, however often the caller comes by
        day = (i // 1440 - 1) * 1440                     # last completed UTC day
        try:
            st = self._warm
            if st is None or st["day"] != day:           # first call, or the UTC day rolled over: start again
                st = self._warm = {"day": day, "todo": list(symbols()), "series": {}}
                log.info("daily store warm-up: %d symbols up to %s", len(st["todo"]), kst(day))
            t0 = clock()
            for _ in range(n):
                if not st["todo"] or clock() - t0 > budget_s:
                    break
                sym = st["todo"][0]
                bars = bars_of(sym, day)                 # raises → this symbol is retried at the next call
                if bars:
                    s = st["series"][sym] = SG.DailySeries()
                    for b in bars:
                        s.add(b["t"], b["h"], b["l"], b["c"], b["qv"])
                st["todo"].pop(0)
            if not st["todo"]:
                self._warm = None
                if st["series"] and self.daily_upto is None:     # an empty result is never published as "loaded"
                    self.daily, self.daily_upto = st["series"], day
                    log.info("daily store warm-up done: %d symbols up to %s", len(self.daily), kst(day))
        except Exception as e:  # noqa: BLE001
            log.info("daily store warm-up paused: %r", e)

    def _h_signal(self, i):
        day = i - 1440
        self._ensure_daily(day)
        pick, universe = SG.h_select(self.daily, day)
        if pick is None:
            reason = ("insufficient_universe" if len(universe) < 50 and isinstance(self.port, EnginePort)
                      else "no_breakout_in_top10")
            self.notes.append(dict(i=i, comp="H", sym=None, signal=False, why=reason, top=universe[:10]))
            return None
        sym, atr, ratio = pick
        b = self.m.bar(sym, i, True)
        f = self.m.filters(sym)
        if b is None or f is None:
            self.notes.append(dict(i=i, comp="H", sym=sym, signal=False, why="no_data"))
            return None
        sig, why = SG.h_candidate(sym, i, b["o"], atr, f[3])
        self._note(i, "H", sym, sig, why, dict(ratio=ratio, atr=atr))
        return sig

    def _d_signals(self, i):
        for a in self.m.announcements(i * 60000):
            if a["code"] in self.d["seen"]:
                continue
            self.d["seen"].append(a["code"])
            del self.d["seen"][:-500]
            life = SG.lifecycle_of(a)
            self.d["lifecycle"] += life
            for z in life:                               # later futures-delist notice shortens an open D hold
                for k, s in self.book.positions():
                    c = s["c"]
                    if c.g == 1 and c.sym == z["symbol"] and z["settlement"] // 60000 - 30 >= i and \
                            math.ceil(z["announced"] / 60000) <= z["settlement"] // 60000 - 30:
                        c.last = min(c.last, z["settlement"] // 60000 - 30)
            for sym in SG.d_event_symbols(a, self.m.perpetuals()):
                tm = SG.d_entry_minute(a["t"])
                self.d["pending"].append([tm, sym, a["code"]])
                self.notes.append(dict(i=i, comp="D", sym=sym, signal=False, why="announcement", code=a["code"],
                                       title=a["title"], entry_minute=tm))
        out = []
        keep = []
        for tm, sym, code in self.d["pending"]:
            if tm > i:
                keep.append([tm, sym, code])
                continue
            if tm < i:
                self.notes.append(dict(i=i, comp="D", sym=sym, signal=False, why="late_detect", code=code, entry_minute=tm))
                continue
            f = self.m.filters(sym)
            bars = self._d_bars(sym, i - 21, i, forming=True)
            marks = {k: self.m.mark(sym, k) for k in range(i - 21, i)}
            sig, why = SG.d_candidate(sym, i, bars, {k: v for k, v in marks.items() if v is not None},
                                      self.m.prev_funding(sym, i * 60000), self.d["lifecycle"], f[3] if f else 0, code)
            self._note(i, "D", sym, sig, why, dict(code=code))
            if sig:
                out.append(sig)
        self.d["pending"] = keep
        return out


# ───────────────────────── order ports (the only PAPER / LIVE branch) ─────────────────────────
def _fmt(x, nd=6):
    return f"{x:.{nd}g}" if isinstance(x, float) else str(x)


class PaperPort:
    """Virtual execution: every book action is written to `path` (JSONL); Telegram gets a short line on entry / exit
    and one summary per KST day. Nothing here can reach an order endpoint.

    entry_mode "postonly_timeout" (measurement overlay, user 2026-11-16): the BOOK still enters at the research fill
    (so sizing / slots / guards stay the research ones); next to it a virtual post-only limit is put at the entry-side
    best quote read at decision time (long = bid, short = ask). It counts as filled only when a later trade goes at
    least ONE TICK through it (1m contract bar low ≤ limit − tick for a long, high ≥ limit + tick for a short; touching
    is not a fill), within timeout_s. Filled → the trade is re-priced at the limit with a maker fee (same exits);
    missed → the signal is logged as missed, and its would-be outcome (the book trade) is logged when it closes."""

    MAKER = .0002

    def __init__(self, path, notifier=None, clock=time.time, entry_mode="market", timeout_s=300.0):
        self.path = path
        self.tg = notifier
        self.clock = clock
        self.entry_mode = entry_mode
        self.timeout_s = float(timeout_s)
        self.po: dict = {}                               # cid → virtual post-only order / overlay trade
        self.day = self._zero()

    @staticmethod
    def _zero():
        return {"entries": 0, "exits": 0, "pnl": 0.0, "fees": 0.0, "funding": 0.0,
                "po_placed": 0, "po_filled": 0, "po_missed": 0, "po_pnl": 0.0, "po_missed_pnl": 0.0}

    def state(self):
        return {"po": self.po, "day": self.day, "prev_base": getattr(self, "_prev_base", None)}

    def load(self, st):
        if st:
            self.po = st.get("po") or {}
            self.day = dict(self._zero(), **(st.get("day") or {}))
            if st.get("prev_base") is not None:
                self._prev_base = st["prev_base"]

    def write(self, rec):
        rec = dict(rec, ts=datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="seconds"))
        if self.path:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str, separators=(",", ":")) + "\n")

    def send(self, text, kind):
        if self.tg is not None:
            try:
                self.tg.send(text, kind=kind)
            except Exception:  # noqa: BLE001  a notification never stops the paper book
                log.exception("paper telegram failed")

    # ── post-only overlay ──
    def _po_place(self, a, c, drv):
        q = None
        try:
            q = drv.m.book(c.sym)
        except Exception:  # noqa: BLE001
            q = None
        if q:
            px, src = (float(q["bid"]) if c.sd > 0 else float(q["ask"])), "book"
        else:                                            # no quote (replay / read failure): the minute's open
            b = drv.m.bar(c.sym, a["i"], True)
            px, src = float(b["o"]), "open_fallback"
        last = a["i"] + max(1, math.ceil(self.timeout_s / 60)) - 1     # minutes i … i+⌈timeout/60⌉−1
        o = dict(cid=c.cid, sym=c.sym, sd=int(c.sd), limit=px, tick=c.tick, qty=a["qty"], book_entry=a["entry"],
                 book_fee=a["fee"], placed=a["i"], last=last, next=a["i"], state="working", src=src)
        if "h_exit" in a:
            o["h_exit"] = dict(a["h_exit"])
        self.po[c.cid] = o
        self.day["po_placed"] += 1
        self.write(dict(kind="po_place", minute=a["i"], kst=kst(a["i"]), cid=c.cid, sym=c.sym, side=int(c.sd), limit=px,
                        quote=src, book_entry=a["entry"], qty=a["qty"], deadline_kst=kst(last + 1)))

    def _po_scan(self, i, drv):
        """Decide working orders on the completed bars < i."""
        for o in list(self.po.values()):
            if o["state"] != "working":
                continue
            while o["next"] < i and o["next"] <= o["last"]:
                b = drv.m.bar(o["sym"], o["next"])
                if b is None:
                    return
                k = o["next"]
                o["next"] += 1
                if (b["l"] <= o["limit"] - o["tick"] * (1 - 1e-9)) if o["sd"] > 0 else (b["h"] >= o["limit"] + o["tick"] * (1 - 1e-9)):
                    o.update(state="filled", fill_i=k)
                    self.day["po_filled"] += 1
                    self.write(dict(kind="po_fill", minute=k, kst=kst(k), cid=o["cid"], sym=o["sym"], limit=o["limit"],
                                    wait_min=k - o["placed"]))
                    self.send(f"🟢 [모의] 지정가 체결 {o['sym']} {'롱' if o['sd'] > 0 else '숏'} @ {_fmt(o['limit'])} "
                              f"({k - o['placed'] + 1}분째)", "entry")
                    break
            if o["state"] == "working" and o["next"] > o["last"]:
                self._po_miss(o, "timeout")

    def _po_miss(self, o, why):
        o.update(state="missed", why=why)
        self.day["po_missed"] += 1
        self.write(dict(kind="po_miss", minute=o["next"], kst=kst(o["next"]), cid=o["cid"], sym=o["sym"], limit=o["limit"],
                        reason=why))
        self.send(f"⚪ [모의] 지정가 미체결 {o['sym']} · {why} → 신호 포기 (사후 성과는 청산 때 기록)", "skip")

    def _po_exit(self, a, tr):
        o = self.po.pop(tr["cand"].cid, None)
        if o is None:
            return
        if o["state"] == "working":
            self._po_miss(o, "exit_before_fill")
        if o["state"] == "filled":
            q, sd = tr["qty"], o["sd"]
            maker = q * o["limit"] * self.MAKER * (o["book_fee"] / (q * o["book_entry"] * .0005) if o["book_entry"] else 1.0)
            net = tr["net_pnl"] + sd * q * (tr["entry"] - o["limit"]) + (o["book_fee"] - maker) - o.get("pre_fund", 0.0)
            self.day["po_pnl"] += net
            self.write(dict(kind="po_trade", minute=a["i"], kst=kst(a["i"]), cid=o["cid"], sym=o["sym"], entry=o["limit"],
                            book_entry=tr["entry"], exit=tr["exit_price"], qty=q, net_pnl=net, book_net_pnl=tr["net_pnl"],
                            reason=a["reason"],
                            **({"h_exit": o["h_exit"], "pnl_model": "maker_entry_repriced_market_exits"}
                               if "h_exit" in o else {})))
        else:
            self.day["po_missed_pnl"] += tr["net_pnl"]
            self.write(dict(kind="po_missed_outcome", minute=a["i"], kst=kst(a["i"]), cid=o["cid"], sym=o["sym"],
                            reason=o.get("why"), would_net_pnl=tr["net_pnl"], would_net_R=tr["net_R"], exit_reason=a["reason"]))

    def handle(self, acts, i, drv):
        for n in drv.notes:
            self.write(dict(kind="signal" if n.get("signal") else "note", minute=n["i"], kst=kst(n["i"]),
                            **{k: v for k, v in n.items() if k != "i"}))
        drv.notes.clear()
        bk = drv.book
        if self.po:
            self._po_scan(i, drv)
        if i % 1440 == 900:                              # 00:00 KST: yesterday's summary (base was just reset)
            self.daily(i, drv)
        for a in acts:
            c = a.get("cand")
            base = dict(minute=a["i"], kst=kst(a["i"]), type=a["type"])
            if c is not None:
                base.update(cid=c.cid, comp=GN[c.g], sym=c.sym, side=int(c.sd))
            t = a["type"]
            if t == "enter":
                self.day["entries"] += 1
                self.write(dict(base, kind="enter", qty=a["qty"], entry=a["entry"], stop=a["stop"], lev=a["lev"],
                                fee=a["fee"], wallet=a["wallet"], regime=a["regime"], side_factor=a["side_factor"],
                                liq=a["liq"], signal_e=c.e, signal_sl=c.sl,
                                **({"h_exit": a["h_exit"]} if "h_exit" in a else {})))
                self.send(f"🟢 [모의] 진입 {c.sym} {'롱' if c.sd > 0 else '숏'} · {GN[c.g]} · 가상가 {_fmt(a['entry'])} · "
                          f"손절 {_fmt(a['stop'])} · 수량 {_fmt(a['qty'])} · {int(a['lev'])}x · 가상잔고 {a['wallet']:.2f}", "entry")
                if self.entry_mode == "postonly_timeout":
                    self._po_place(a, c, drv)
            elif t == "stop":
                self.write(dict(base, kind="stop", stop=a["stop"], old=a["old"], best=a["best"], atr=a["atr"]))
            elif t == "exit":
                tr = a["trade"]
                self.day["exits"] += 1
                self.day["pnl"] += tr["net_pnl"]
                self.day["fees"] += tr["fees"]
                self.day["funding"] += tr["funding"]
                self.write(dict(base, kind="exit", reason=a["reason"], price=a["price"], entry=tr["entry"], qty=tr["qty"],
                                net_pnl=tr["net_pnl"], net_R=tr["net_R"], fees=tr["fees"], funding=tr["funding"],
                                final_stop=tr["final_stop"], hold_min=tr["exit_i"] - tr["entry_i"], wallet=a["wallet"]))
                self.send(f"{'🔵' if tr['net_pnl'] >= 0 else '🔴'} [모의] 청산 {c.sym} · {GN[c.g]} · {a['reason']} · "
                          f"손익 {tr['net_pnl']:+.4f} USDT ({tr['net_R']:+.2f}R) · 가상잔고 {a['wallet']:.2f}", "exit")
                if self.entry_mode == "postonly_timeout":
                    self._po_exit(a, tr)
            elif t == "funding":
                self.write(dict(base, kind="funding", cash=a["cash"], rate=a["rate"]))
                o = self.po.get(c.cid) if c is not None else None
                if o is not None and o["state"] != "filled":     # settled before the virtual limit filled
                    o["pre_fund"] = o.get("pre_fund", 0.0) + a["cash"]
            elif t == "skip":
                self.write(dict(base, kind="skip", reason=a["reason"]))
            else:
                self.write(dict(base, kind=t, **{k: v for k, v in a.items() if k not in ("i", "type", "cand")}))
                if t in ("daily_halt", "peak_halt"):
                    self.send(f"⚠️ [모의] {'일일 −10%' if t == 'daily_halt' else '고점 −20%'} 신규 진입 중단 · "
                              f"가상잔고 {bk.wallet:.2f}", "review")

    def daily(self, i, drv):
        bk = drv.book
        prev_base = getattr(self, "_prev_base", None) or bk.capital
        eq = bk.prev_eq
        ret = (eq / prev_base - 1) * 100 if prev_base else 0.0
        pos = [f"{s['c'].sym}({GN[s['c'].g]})" for _, s in bk.positions()]
        rec = dict(kind="daily", minute=i, kst=kst(i), equity=eq, wallet=bk.wallet, day_return_pct=ret,
                   since_start_pct=(eq / bk.capital - 1) * 100, positions=pos, skips=dict(bk.skips), entry_mode=self.entry_mode,
                   **self.day)
        if self.entry_mode == "postonly_timeout":
            done = self.day["po_filled"] + self.day["po_missed"]
            rec["po_fill_rate"] = self.day["po_filled"] / done if done else None
        self.write(rec)
        po = ""
        if self.entry_mode == "postonly_timeout":
            po = (f" · 지정가 {self.day['po_filled']}/{self.day['po_filled'] + self.day['po_missed']} 체결"
                  f" (놓친 신호 사후 {self.day['po_missed_pnl']:+.2f})")
        try:
            balance = balance_line({"equity": eq, "wallet": bk.wallet})
            held = ", ".join(s["c"].sym.removesuffix("USDT") for _, s in bk.positions()) or "없음"
            text = (f"📊 [모의] 일일 요약 {kst(i - 1440)[:10]} · {balance} · 일간 수익률 {ret:+.2f}% · "
                    f"진입 {self.day['entries']}건 · 청산 {self.day['exits']}건 · 보유 {held}{po}")
        except Exception:
            log.exception("paper daily notification formatting failed")
            text = "📊 [모의] 일일 요약 · 상세 집계 확인 지연"
        self.send(text, "daily")
        self._prev_base = eq
        self.day = self._zero()


class EnginePort:
    """LIVE: book actions → V6Engine intents (executed by engine.execute right after on_bar_close)."""

    def __init__(self):
        self.intents: list = []
        self.line = None
        self.v_enabled = False
        self.observe = None
        self._wait = None

    def waiting(self, minute, reason):
        if self.observe and self._wait != (minute, reason):
            self.observe("minute_retry", minute=minute, reason=reason)
            self._wait = (minute, reason)

    def handle(self, acts, i, drv):
        self._wait = None
        if self.observe:
            schedule = drv.macro_status
            if drv._last_macro_minute is not None and i > drv._last_macro_minute:
                schedule = "exhausted"
            checks = [{k: n[k] for k in ("comp", "sym", "signal", "why", "event_id", "code", "cid", "side")
                       if k in n} for n in drv.notes]
            for check, note in zip(checks, drv.notes):
                if check["comp"] == "V":
                    check.update({k: note[k] for k in ("confirmed", "entry", "current") if k in note})
            polled = getattr(drv.m, "ann_at", None)
            d_poll = ("unknown" if not polled else
                      "failed" if getattr(drv.m, "ann_fail", 0) else
                      "incomplete" if getattr(drv.m, "ann_incomplete", False) else "succeeded")
            self.observe("minute_complete", minute=i, enabled=drv.enabled,
                         schedule=schedule, macro_due=len(drv._macro_at.get(i, [])) if "M" in drv.enabled else 0,
                         d_last_poll=d_poll if "D" in drv.enabled else "disabled", checks=checks)
        for n in drv.notes:
            if n["why"] in ("below_threshold", "no_setup"):
                continue
            log.info("bundle %s %s", kst(n["i"]), json.dumps({k: v for k, v in n.items() if k != "i"}, default=str))
        drv.notes.clear()
        for a in acts:
            c = a.get("cand")
            t = a["type"]
            if self.observe and t in ("enter", "v_quote", "skip") and c is not None:
                self.observe("book_skip" if t == "skip" else "intent", minute=i,
                             cid=c.cid, component=GN[c.g], sym=c.sym, side=int(c.sd),
                             reason=a.get("reason"), side_factor=a.get("side_factor"),
                             **({"h_exit": a["h_exit"]} if "h_exit" in a else {}))
            if t in ("enter", "v_quote"):
                fixed = {"qty": a["qty"], "stop_px": a["stop"], "lev": int(a["lev"])}
                if "h_exit" in a:
                    fixed["h_exit"] = a["h_exit"]
                if c.g == 5:
                    fixed["v_risk_pct"] = drv.cfg.v_risk_pct
                    fixed["v_floor_pct"] = drv.cfg.v_floor_pct
                    fixed["v_quote"] = c.to_dict()
                self.intents.append({"type": "enter", "sym": c.sym, "side": int(c.sd), "T": i * 60000, "model_id": i * 60000,
                                     "stop_dist": abs(a["entry"] - a["stop"]), "signal_px": a["entry"],
                                     "fixed": fixed, "cid": c.cid,
                                     "max_age_s": 59.999 if c.g == 5 else 90})
            elif t == "stop":
                self.intents.append({"type": "stop", "sym": c.sym, "stop_px": a["stop"], **self.owner(c)})
            elif t == "exit":
                self.intents.append({"type": "exit", "sym": c.sym, "reason": f"bundle_{a['reason']}", **self.owner(c)})
            elif t == "skip":           # live: leave a trace of every signal the book did not take, and why
                log.info("bundle skip %s %s %s (%s)", kst(i), GN[c.g], c.sym, a["reason"])

    def owner(self, candidate):
        if self.line is not None or self.v_enabled or getattr(candidate, "g", None) == 5:
            return {"owner": candidate.cid, "owner_time": candidate.i * 60_000}
        return {}

    def take(self):
        out, self.intents = self.intents, []
        return out


class BundleV5(Strategy):
    """LIVE (real orders) plug-in for V6Engine. One decision per minute (decision_interval_ms = 60 s)."""
    name = "bundle_v5"
    decision_interval_ms = 60_000
    stream_intervals = ("1m",)

    def __init__(self, state=None, market: Market | None = None, cfg: BundleConfig | None = None, **_kw):
        super().__init__(state)
        self.market = market
        self.cfg = cfg or BundleConfig(schedule_path=os.getenv("LIVE_V6_BUNDLE_SCHEDULE"),
                                       d_enabled=os.getenv("LIVE_V6_BUNDLE_D", "1") != "0", **sizing_from_env())
        if self.cfg.b_risk_pct > 0 and os.getenv("LIVE_V6_ENTRY_MODE", "market") != "market":
            raise ValueError("B > 0 needs LIVE_V6_ENTRY_MODE=market (a breakdown short is a market order with its stop, "
                             "never a resting limit)")
        if self.cfg.v_risk_pct and os.getenv("LIVE_V6_ENTRY_MODE", "market") != "market":
            raise ValueError("V > 0 needs LIVE_V6_ENTRY_MODE=market")
        self.port = EnginePort()
        self.port.v_enabled = bool(self.cfg.v_risk_pct)
        self.drv = None
        self._b_resync = {}                # B cid → [book stop, minute first seen looser on the exchange, requests]

    def _driver(self, ctx):
        self.port.observe = getattr(ctx, "bundle_decision", None)
        self.port.line = getattr(ctx, "line", None)
        self.port.v_enabled = bool(self.cfg.v_risk_pct or (getattr(ctx, "meta", None) or {}).get("v_ever_enabled"))
        if self.drv is None:
            if self.market is None:
                from ..bundle_paper import PublicREST, RestMarket
                self.market = RestMarket(PublicREST())
            self.drv = BundleDriver(self.market, self.port, self.cfg, state=self.state.get("drv"))
        return self.drv

    def on_start(self, ctx):
        if self.cfg.v_risk_pct and getattr(getattr(ctx, "cfg", None), "entry_mode", "market") != "market":
            raise ValueError("V > 0 needs LIVE_V6_ENTRY_MODE=market")
        d = self._driver(ctx)
        meta = getattr(ctx, "meta", {})
        previous = meta.get("pending_sizing_from", d.sizing_was)
        diff = sizing_diff(previous, d.sizing)
        if diff:
            meta["pending_sizing_from"] = previous   # retained across ordinary saves until ▶️ succeeds
            log.info("bundle sizing changed: %s -> %s", previous, d.sizing)
        else:
            meta.pop("pending_sizing_from", None)
        self.state.setdefault("drv", {})["sizing"] = d.sizing
        d.sizing_was = d.sizing
        syms = [s["c"].sym for _, s in d.book.positions()]
        if syms and hasattr(ctx, "track_symbols"):
            ctx.track_symbols(syms)
        return diff

    @staticmethod
    def _sync_h_quantity(book, ctx):
        """Release only confirmed quantity from the model's margin and original-distance risk reserve."""
        for _, slot in book.positions():
            if "h_exit" not in slot:
                continue
            c = slot["c"]
            pos = ctx.st["pos"].get(c.sym, {})
            obs = ctx.protection_snapshot.get(c.sym, {})
            if (pos.get("model_entry_open") != c.i * 60_000 or pos.get("h_exit") != slot["h_exit"]
                    or not pos.get("tp") or pos.get("closing") or ctx.in_manual(c.sym)
                    or obs.get("cid") != pos["cid"] or not obs.get("stop")
                    or not 0 <= ctx.now_ms() - obs["time"] <= 90_000):
                continue
            qty = float(pos["qty"])
            if c.g == 5 and qty > 0 and qty == float(obs["qty"]):
                # V re-sizes at the executable quote. Carry the confirmed fill into pooled margin and PnL.
                slot.update(q=qty, iq=float(pos["entry_qty"]), ep=float(pos["entry_px"]),
                            dist=abs(float(pos["entry_px"]) - slot["sl"]))
            elif 0 < qty <= slot["q"] and qty == float(obs["qty"]):
                slot["q"] = qty

    def _resync_b_stops(self, book, ctx, intents, i):
        """B only. The book tightens a B stop once an hour and sends the move only when the value changes, so a move
        the exchange did not confirm (rejected / read-back failed / restart in between) would stay undone until the
        next change - possibly for the rest of the trade. While the engine's journal of that very entry still carries
        a looser stop than the book, ask for the move again: 1, 5 and 15 minutes after it is first seen (the engine
        moves a stop only tighter, places the new one before cancelling the old one and refuses in manual mode / while
        closing). Three requests per target, not one per minute: a request whose order was accepted but could not be
        read back leaves one more stop order on the exchange each time. `i` = the minute just processed."""
        busy = {it["sym"] for it in intents}
        seen = {}
        for _, s in book.positions():
            c = s["c"]
            if c.g != 4:
                continue
            pos = getattr(ctx, "st", {}).get("pos", {}).get(c.sym)
            if not pos or pos.get("model_entry_open") != c.i * 60_000 or pos.get("closing") or pos.get("close_held"):
                continue
            try:
                loose = float(pos["stop_px"]) - s["sl"] > c.tick * .5
            except (KeyError, TypeError, ValueError):
                continue
            if not loose:
                continue
            st = self._b_resync.get(c.cid)
            if st is None or st[0] != s["sl"]:         # first seen, or the book moved the stop again
                st = [s["sl"], i, 0]
            seen[c.cid] = st
            if c.sym in busy or st[2] >= len(B_RESYNC_AFTER) or i < st[1] + B_RESYNC_AFTER[st[2]]:
                continue
            st[2] += 1
            last = st[2] == len(B_RESYNC_AFTER)
            log.log(logging.WARNING if last else logging.INFO, "bundle B %s stop resync %d/%d: exchange %s, book %s%s",
                    c.sym, st[2], len(B_RESYNC_AFTER), pos["stop_px"], s["sl"],
                    " - last request for this stop; the book still closes at market when the mark passes it" if last else "")
            intents.append({"type": "stop", "sym": c.sym, "stop_px": s["sl"], **self.port.owner(c)})
        self._b_resync = seen

    def on_event(self, ev, ctx):
        if (isinstance(ev, Kline) and ev.interval == "1m" and not ev.closed and self.port.v_enabled
                and hasattr(self.market, "stream_open")
                and getattr(getattr(ctx, "ex", None), "base_url", None) == MAINNET_URL):
            self.market.stream_open(ev.sym, ev.bar["open_time"] // 60_000, ev.bar["open"])
        return []

    def on_bar_close(self, T, ctx, force=False):
        d = self._driver(ctx)
        clock = getattr(ctx, "now_ms", None)
        d.retry_minute = (lambda: clock() < T + V_MINUTE_RETRY_MS) if callable(clock) else (lambda: False)
        d.retrying = False                                 # set when a read in this attempt chose to retry
        pending_bars = set()
        if d.v is not None and (getattr(ctx, "meta", None) or {}).get("v_working"):
            pending_bars = ctx.v_closed_minutes(d.m, T // 60_000)
        for sym, confirmed in (getattr(ctx, "meta", None) or {}).get("v_filled", {}).items():
            filled = d.book.__dict__.setdefault("v_filled", {})
            filled[sym] = max(filled.get(sym, -1), confirmed)
        v_journals = [j for j in getattr(ctx, "st", {}).get("pos", {}).values() if j.get("v_quote")]
        try:
            w = (ctx.meta or {}).get("wallet")
            if w is not None:
                d.book.sync_wallet(float(w))               # LIVE: the real wallet sizes the next entries
        except Exception:  # noqa: BLE001
            pass
        if d.next_i == T // 60_000:
            self._sync_h_quantity(d.book, ctx)
        now_ms = T + int(d.cfg.delay_s * 1000) + 1
        if v_journals:
            d.tick(now_ms, v_journals=v_journals)
        else:
            d.tick(now_ms)
        queued_orders = any(not (it.get("fixed") or {}).get("v_quote") for it in self.port.intents)
        if not queued_orders and (d.retrying or d.retry_minute()) and d.next_i is not None and d.next_i <= T // 60_000:
            raise DataNotReady(f"minute {kst(T // 60_000)} not committed")   # resting quotes stay; same T again
        intents = self.port.take()
        intents = [it for it in intents if not (it.get("fixed") or {}).get("v_quote") or it["T"] == T]
        if pending_bars:
            intents = [it for it in intents if not (q := (it.get("fixed") or {}).get("v_quote"))
                       or (it["sym"], q["info"]["confirmed"]) not in pending_bars]
        if d.book.halt or d.book.until >= 0:
            intents = [it for it in intents if not (it.get("fixed") or {}).get("v_quote")]
        if d.next_i is not None:
            self._resync_b_stops(d.book, ctx, intents, d.next_i - 1)
        if not intents:                                    # no order waits behind this: use the idle minute
            d.warm_daily()
        new = sorted({it["sym"] for it in intents if it["type"] == "enter"})
        if new and hasattr(ctx, "track_symbols"):
            ctx.track_symbols(new)
        self.state = {"drv": d.state_dict()}
        return intents

    def on_v_fill(self, j, ctx):
        d = self._driver(ctx)
        d.sync_v_fill(j)
        self.state = {"drv": d.state_dict()}

    def on_live_closed(self, sym, model_entry_open, reason, t_ms, ctx) -> bool:
        d = self._driver(ctx)
        px = None
        try:
            px = float(ctx.marks.get(sym)) if getattr(ctx, "marks", None) and ctx.marks.get(sym) is not None else None
        except Exception:  # noqa: BLE001
            px = None
        for _, s in d.book.positions():
            if s["c"].sym != sym:
                continue
            # a close of a position opened at t never refers to a slot opened after t (R expiry + new M on the same
            # symbol in one tick: the R close must not drop the new M slot - Codex 2026-11-25)
            if model_entry_open is not None and s["c"].i * 60_000 > model_entry_open:
                continue
            if "h_exit" not in s or model_entry_open == s["c"].i * 60_000:
                d.book.live_closed(sym, int(t_ms // 60000), px if px is not None else s["sl"], reason)
                self.state = {"drv": d.state_dict()}
                return True
        return False

    def holds_entry(self, sym, cid, ctx):
        return any(slot["c"].sym == sym and slot["c"].cid == cid for _, slot in self._driver(ctx).book.positions())

    def on_entry_failed(self, sym, cid, reason, ctx):
        """The engine did not open the book's entry (filters / margin / post-only unfilled): drop that slot so the book
        does not trail or exit a position that does not exist."""
        d = self._driver(ctx)
        c = d.book.drop(cid) if cid else None
        # B: the book had already closed it by itself. Taken back only on proof that no order was filled: "not_entered"
        # can also be an entry that was filled and closed at once (stop rejected after the fill) - a real close.
        undone = c is None and bool(cid) and reason in NO_FILL and d.book.unclose(cid)
        log.info("bundle entry %s %s not opened (%s) → slot freed: %s%s", sym, cid, reason, c is not None,
                 " · the book's own close of it is taken back (no 12 h wait)" if undone else "")
        self.state = {"drv": d.state_dict()}

    def bar_decisions(self, T, ctx, before, intents):
        return {}
