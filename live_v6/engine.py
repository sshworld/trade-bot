"""V6Engine — live engine for the TA-approved v6 H7 row (spec v4 base + H7, 6-coin portfolio, live sizing §8a).

Invariants (ported from the verified live_v1 safety layer, spec v1 §8-10 / v2 §8-9 / TA rules 2026-10-20):
  * The exchange is authoritative for balance, positions, orders, fills, fees, funding. The journal is a cache;
    local never overwrites the exchange. Sizing uses a fresh exchange balance right before each entry.
  * Every open position has a live exchange-side STOP_MARKET (closePosition, MARK_PRICE) or it is closed.
    Protective stops and exits are never limit orders and are never "cancel and give up": exits are reduceOnly
    MARKET for the WHOLE remaining qty (one order, no dust) and are retried until the exchange shows flat (+ 🚨).
  * One position per symbol, never adding (no averaging). Every order intent has a deterministic client id;
    an unknown outcome is resolved by querying that id. Entries are never re-sent after an unknown outcome.
  * Stop rejected / stop missing and not re-armable / stop breach → flatten ALL positions + halt + 🚨.
  * Any reconcile mismatch, API-error burst, unknown order, ledger gap or margin-mode failure blocks NEW entries;
    existing stops are never touched by a block.
  * strategy equity ≤ halt_fraction (0.75) × start capital (transfers excluded) → flatten all + halt (§8e-2). PF < 0.8 after 30 trades = review alert only.
  * qrmtf (user 2026-10-30): that −25 % total halt is OFF (halt_fraction None); instead daily_loss_halt 0.10 → equity (wallet + uPnL,
    transfers excluded) ≤ 0.90 × equity at 00:00 UTC (09:00 KST) → close all bot positions, 0 bot orders, no new entries for 24 h, auto-resume.
  * TA R4 (unknown positions): a position on the exchange that is NOT in the state file is never market-closed — not
    by the strategy (model_sync), not by a breach / stop-failure close, not by flatten-all. It is kept in
    st["unknown"]: 🚨 once (Telegram on mainnet only), new entries blocked for THAT coin, its risk counted in the
    portfolio risk, and if it has no exchange stop a closePosition MARK_PRICE stop is placed at the model's exit
    line (20-bar channel low for a long / high for a short; 1×ATR(14, 4h) from the mark if price is already beyond
    the line; 3 % from the mark if channel/ATR data is missing). Existing stops are never moved or cancelled.
    Resolution is manual (close by hand, or `python -m live_v6.tools.adopt_position`). Only exception (protection
    beats ownership): the exchange keeps REJECTING the stop and none is confirmed within 5 min of detection →
    reduceOnly MARKET close of that position + 🚨.
"""
from __future__ import annotations

import copy
import logging
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import strategy as S
from .events import MARKET_EVENTS, AccountUpdate, Kline, Mark, OrderUpdate, StreamStatus, Trade
from .strategies.base import DataNotReady
from .strategies.bundle_v5_avwap import EXIT_POLICY as V_EXIT_POLICY, HOLD as V_HOLD, LIFE as V_LIFE, v_floor_qty
from .strategies.bundle_v5_signals import S as BUNDLE_SYMBOLS
from .exchange import BinanceREST, ExchangeError, ExchangeUnavailable, OrderRejected, RateLimited, WouldTrigger, rules_from_info
from .notify import Notifier
from .rules import D, SymbolRules, stop_price
from .sizing import TAKER_FEE, Sized, SizingParams, precheck_order, size_entry
from .tradelog import kst

log = logging.getLogger("live_v6.engine")

SIX = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT")
# FROZEN (TA review 57b0888 item 1): processing order of simultaneous bar-close entry signals. It is the order the
# research portfolio used at its first full 6-coin tie (2023-01-14 00:00 UTC); see README "Simultaneous-signal tie
# order" for why research itself has no fixed order. The only live setting — never change without a TA review.
ENTRY_ORDER = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "DOGEUSDT", "XRPUSDT", "SOLUSDT")
H4 = S.H4_MS
KST = timezone(timedelta(hours=9))

QUIET_SKIPS = ("max_positions", "dir_cap", "risk_cap_portfolio", "total_risk_cap", "peak_dd")   # full book: log only, never an alert
MODEL_EXITS = ("signal_exit", "model_sync", "time_exit")   # strategy-driven exits: the model is already flat
REASON_KO = {"stop_loss": "손절", "signal_exit": "M20 채널 청산", "model_sync": "모델 동기화 청산", "stop_breach": "손절 미작동 정리",
             "sl_failed": "손절 등록 실패 정리", "stop_lost_breach": "손절 주문 소실 후 손절가 돌파 정리", "emergency": "비상 전체 정리", "dust_entry": "소액 부분 체결 정리",
             "time_exit": "24시간 보유 청산", "take_profit": "익절", "be_stop": "1차 익절 후 본절", "be_stop_breach": "본절 손절가 돌파 정리",
             "trail_stop": "추적 손절", "trail_stop_breach": "추적 손절가 돌파 정리",
             "daily_loss_halt": "일일 손실 한도 전체 정리", "manual_close": "수동 개입 정리"}

# entry-blocking reasons (transient; cleared automatically when the condition clears)
UNKNOWN_POS = "unknown_position"                    # per-coin entry block (st["unknown"]), never a global block
STARTUP, MISMATCH, API_ERRORS, UNKNOWN_ORDER, LEDGER, MARGIN, WS_STALE, MARKET_STALE, BAR_STALE, RATE_LIMIT = (
    "startup", "reconcile_mismatch", "api_errors", "order_status_unknown", "ledger_vs_exchange", "margin_mode",
    "stream_stale", "market_data_stale", "bar_close_stale", "rate_limited")


@dataclass
class Settings:
    symbols: tuple = SIX
    entry_order: tuple = ENTRY_ORDER    # FROZEN tie order of simultaneous signals (README); live refuses anything else
    regime_symbol: str = "BTCUSDT"
    sizing: SizingParams = field(default_factory=SizingParams)
    params: S.Params = field(default_factory=S.Params)
    max_positions: int = 6              # v6 H7 has no extra cap (one per symbol); enforced at placement anyway
    max_same_side: int | None = None    # TA PASS 2026-11-03: at most N open positions on one side (live 2); None/0 = off.
                                        # Counted from the fresh exchange positions read (restart-safe); quiet skip dir_cap
    cid_prefix: str = "v6"
    act_window_s: float = 900           # entries only within 15 min after the bar close
    bar_delay_s: float = 3              # wait this long after a bar close before acting
    kline_fetch: int = 100
    bootstrap_bars: int = 1500
    daily_fetch: int = 400
    funding_lookback_ms: int = 100 * S.DAY_MS
    funding_wait_s: float = 600         # max wait for the settlement stamp at T before skipping (`funding_data`)
    breach_grace_s: float = 2.0
    query_retries: int = 3
    query_delay_s: float = 1.0
    stop_attempts: int = 3              # §8c L1: re-place a missing/rejected stop up to 3× within 10 s
    stop_retry_delay_s: float = 3.0
    exit_attempts: int = 5
    exit_retry_delay_s: float = 1.0
    exit_alert_every: int = 12          # while an exit keeps failing: 🚨 every N reconcile retries (~1 min)
    api_recover_n: int = 3              # §8c L0: entries paused on any transient error until 3 calls succeed
    transient_alert_s: float = 60       # §8c L0: alert only when a transient fault lasts longer than this
    api_dead_s: float = 300             # §8c L3(c): API unresponsive this long + unprotected position → flatten all
    capital_fraction: float = 1.0       # §8e-2: trading capital C0 = capital_fraction × S0 (S0 = wallet at live start)
    halt_fraction: float | None = 0.75  # §8e-2 / §8c L3(a): flatten all + halt when strategy equity ≤ halt_fraction × C0 (None = off)
    daily_loss_halt: float | None = None  # qrmtf (user 2026-10-30): equity (incl. unrealised, transfers excluded) ≤ (1 − x) ×
                                          # equity at 00:00 UTC → flatten all + cancel orders + no new entries for daily_halt_s
    daily_halt_s: float = 24 * 3600.0     # daily-loss halt length from the trigger time, then auto-resume (persisted);
                                          # 0 = until the next day start (user 2026-11-13)
    daily_day_offset_s: int = 0           # day start = 00:00 UTC + this offset back (9 h → 00:00 KST, user 2026-11-13)
    daily_halt_flatten: bool = True       # False: the daily halt only blocks NEW entries, open positions keep SL / TP
    pf_review: float = 0.8
    pf_review_after: int = 30
    ledger_tol_pct: float = 0.5
    income_interval_s: float = 60
    fallback_stop_pct: float = 3.0      # TA R4: unknown position, no channel/ATR data → stop this % from the mark
    unknown_stop_deadline_s: float = 300.0   # TA R4 last resort: stop REJECTED and none confirmed this long after
                                             # detection → reduceOnly MARKET close of that position + 🚨
    use_streams: bool = False           # runner sets True; then stale/down streams block entries
    pace_weight: int = 1000             # startup pacing: used weight ≥ this (≈42 % of 2400) → wait for the next minute
    bar_stale_s: float = 300.0          # TA: bar decision (meta.last_bar_close + every model's last_open) not advanced
                                        # within this long after a decision boundary → block entries + 🚨; ✅ on catch-up
    market_stale_s: float = 60.0        # TA: no mark / kline / aggTrade (per feed) for > 60 s → block entries + alert
    stream_stale_s: float = 15.0        # no market event for this long → entries blocked (markPrice@1s)
    reconcile_s: float = 5.0            # REST safety net cadence (always on)
    residual_alert_n: int = 3           # TA R3: flat coin, bot-order cancel failed this many reconciles in a row → one 🚨
    heartbeat_s: float = 4 * 3600       # 💓 Telegram heartbeat cadence
    slip_review_n: int = 30             # §8d entry-slippage review over the first N entries (alert only)
    slip_assumed_bp: float = 2.0        # model: entry = trigger (level + 1 tick) + 2 bp
    slip_alert_bp: float = 10.0
    trade_from_ms: int = 0              # replay harness: no orders before this bar close
    trade_until_ms: int = 1 << 62
    # qrmtf (PM 2026-10-30): exchange-side TP1/TP2 + breakeven after TP1 + time exit. Off by default (legacy H7-T tests);
    # runner.live_settings() turns them on for the live strategy.
    enable_short: bool = False
    take_profit: bool = False           # TP1 = +tp1_r·R for tp1_frac of the qty, TP2 = +tp2_r·R for the rest (reduceOnly)
    tp1_r: float = 1.0
    tp1_frac: float = 0.5
    tp2_r: float | None = 2.0           # None/0 → no TP2 order (E chandelier, TA 2026-11-04): the trailing SL exits the rest
    be_offset: float = 0.001            # after TP1: SL → be ± be_offset (live 0.15 %, TA 2026-11-03), safe-side tick
    be_fee: float | None = None         # None: be = entry; f: be = fee-inclusive breakeven entry·(1±f)/(1∓f) (E: f = 0.0005)
    tp_whole_if_unsplit: bool = False   # bundle_v5 (user 2026-11-23: no position without a TP): qty too small to split →
                                        # TP1 for the whole qty (False: no TP1, TP2 only for the whole qty / none)
    # E chandelier (TA 2026-11-04, replay variant E): from entry, SL = tighter(SL, best ∓ trail_atr_k·ATR14) where ATR14 =
    # Wilder ATR of the last CLOSED 1h bar and best = the 1m high (long) / low (short) extreme since entry, evaluated once
    # per closed minute (effective from the next candle); never looser. Replace = new reduceOnly STOP first, read back,
    # then the old stop cancelled. 0 = off.
    trail_atr_k: float = 0.0
    # peak-drawdown entry guard (TA 2026-11-03/04): equity (wallet + uPnL) < peak × peak_dd_guard → NEW entries blocked;
    # the peak (meta.peak_equity, name kept for state compatibility) ratchets on the WALLET only — uPnL never raises it;
    # one 🚨, open positions / SL / TP untouched; peak + halt persisted; cleared only by the team with
    # live_v6/tools/clear_peak_halt.py (service stopped; audit-logged; optional peak reset to the current wallet)
    peak_dd_guard: float | None = None
    peak_dd_init: float = 0.0           # peak floor at first run (live: real max seen, 132.88 USDT wallet 11/02)
    # user 2026-11-13: > 0 → a peak_dd halt clears itself this long after the trigger, the peak rebased to the wallet then
    # (same audit entry as tools/clear_peak_halt.py --reset-peak, by "auto"); 0 = team-only clear (old behaviour)
    peak_dd_release_s: float = 0.0
    max_hold_s: float = 0               # > 0: reduceOnly market close after this long (24 h live)
    entry_mode: str = "market"          # "market" | "postonly_timeout" (bundle_v5 option, user 2026-11-16): post-only
    postonly_timeout_s: float = 300     # LIMIT GTX at the entry-side best quote; unfilled rest cancelled after this
    # live 2026-10-30 15:07 KST SOLUSDT: set 10x echoed, symbolConfig still 20x right after → entry skipped; re-read
    # symbolConfig up to lev_confirm_reads times (lev_confirm_wait_s apart) while it shows the wrong value
    lev_confirm_reads: int = 5
    lev_confirm_wait_s: float = 1.0
    # live 2026-11-16 06:37 UTC ADAUSDT: positionRisk read CROSSED right after POST marginType, ISOLATED ~3 s later.
    # ENTRY pre-check only (a once-a-day H signal is lost if dropped): after this entry's own margin change, read
    # symbolConfig up to margin_confirm_reads times (margin_confirm_wait_s apart), then take the entry snapshot again.
    # The final gate reads symbolConfig once, without waiting, and only while positionRisk still reads the old
    # CROSSED. Startup / reconcile keep the positionRisk-only check (the next 5 s reconcile reads again; no waits in
    # the safety loop). 0 = positionRisk only everywhere.
    margin_confirm_reads: int = 5
    margin_confirm_wait_s: float = 1.0
    startup_leverage: int | None = None  # set this leverage at startup on every flat coin (qrmtf live: 10)
    # user 2026-11-13 (manual trade on a bot coin → the bot sold against it): a fill that no order of the open trade
    # made, or a position the journal cannot explain (other side / bigger / back after flat) → that coin goes to
    # MANUAL MODE (meta.manual, survives restarts): journal booked from the exchange fills (bot + manual) and closed,
    # the bot's SL/TP on that coin cancelled, no bot order of any kind on it. Released once the exchange position
    # has read 0 for manual_release_s in a row.
    manual_release_s: float = 1800.0
    # a flat journal held on a fill gap (close_held / reconcile_pending) is re-read with exponential backoff
    # (reconcile_s × 2^n, at most this long), not every 5 s reconcile; a user-stream fill on that coin re-reads at once
    hold_backoff_max_s: float = 300.0


LOG_INTENT_KEYS = ("signal_px", "path", "risk_pct_used", "order_ms", "prearm_ms", "open_risk_after", "same_side_open")
EARLYCUT_MS = 4 * 3600_000                                  # record-only early-cut flag window (TA 2026-11-02)
EXIT_KIND = {"stop_loss": "exchange_close", "be_stop": "exchange_close", "trail_stop": "exchange_close", "take_profit": "exchange_close", "signal_exit": "exit_rule", "model_sync": "exit_rule", "daily_loss_halt": "halt"}   # live log exit_reason
# Flat journal whose own exit fills are still short of the opened qty: re-read on later reconciles (one poll
# each after the first, no query_retries sleep). Every CLOSE_HOLD_MAX short reads (12 × the 5s REST reconcile
# ≈ 1 minute) the "still unconfirmed" alert fires again. The journal stays open and the symbol stays blocked.
# A close is never committed on this timer.
CLOSE_HOLD_MAX = 12
MANUAL_BOOK_TRIES = 6       # manual-mode booking: re-reads (backoff) while closing fills are short of the opened qty


def _tick_near(px: Decimal, tick: Decimal) -> Decimal:
    """Nearest tick multiple (bundle_v5 prices are already tick-rounded floats, e.g. 0.044320000000000005)."""
    return (px / tick).to_integral_value() * tick


def _v_exit(j):
    return (j.get("h_exit") or {}).get("name") == V_EXIT_POLICY


@dataclass
class VFillHistory:
    first_ms: int
    average: Decimal
    before: Decimal  # signed exchange quantity on V's side before the first GTX execution
    rows: list
    balanced_prior: bool  # the full lookup also contains the other side of a round trip at the flat boundary


TERMINAL_ORDER = frozenset({"FILLED", "EXPIRED", "EXPIRED_IN_MATCH", "CANCELED", "REJECTED"})


class V6Engine:
    def __init__(self, ex, settings: Settings | None = None, store=None, notifier: Notifier | None = None,
                 clock=None, sleep=None, strategy=None):
        from .store import MemoryStore
        self.ex = ex
        self.cfg = settings or Settings()
        self._static_symbols = frozenset(self.cfg.symbols)
        self.store = store or MemoryStore()
        self.tg = notifier or Notifier()
        self.clock = clock or time.time
        self.sleep = sleep or time.sleep
        self.st = self.store.load() or {}
        for k in ("strategy", "pos", "intents", "meta", "unknown"):
            self.st.setdefault(k, {})
        if strategy is None:
            from .strategies.v6_h7 import V6H7
            c = self.cfg
            strategy = V6H7(params=c.params, kline_fetch=c.kline_fetch, bootstrap_bars=c.bootstrap_bars,
                            daily_fetch=c.daily_fetch, funding_lookback_ms=c.funding_lookback_ms)
        strategy.state = self.st["strategy"] or strategy.state
        self.strategy = strategy
        self.marks: dict = {}
        self._stream_up: dict = {}
        self._breach_seen: dict = {}
        self._last_ok_reconcile = -1e18
        self.deadman = None                                 # runner attaches deadman.DeadMan (HEARTBEAT_URL)
        self.events = None                                  # runner attaches tradelog.EventLog (live log v1); None = off
        self._sig_side = 1
        self._bundle_signal_id = None
        self._sig = None                                    # live log: (sym, signal_px, signal_ms) of the entry in progress
        self._last_market_ev = self.clock()
        self._feed_last: dict = {}                          # feed ("mark" / "kline" / "trade") → last event (clock s)
        self._dirty = False
        self._last_reconcile = 0.0
        self._v_poll_at = {}
        self._v_upnl = {}
        self._v_account_ms = 0
        self.blocks: dict[str, str] = {STARTUP: "startup"}
        self.rules: dict = {}
        self.brackets: dict = {}
        self.started = False
        self._fault_since: float | None = None   # first transient API error of the current streak
        self._close_try: dict[str, float] = {}   # sym → clock of the last close() attempt (check_unprotected_age pacing)
        self._block_since: dict = {}
        self._block_alerted: set = set()
        self._ok_streak = 0
        self._consistent = 0
        self._last_income = 0.0
        self._ledger_strikes = 0
        self._bar_first_try: dict[int, float] = {}
        self._cache: dict = {}
        self._trail_try: dict = {}           # sym → last closed 1m bar tried (E trailing: one try per minute)
        self._own_cancels: dict[str, float] = {}           # client ids WE cancelled → not a "stop lost" event
        self._queued: dict[str, str] = {}                  # 418 ban: sym → "stop" | "close", sent the moment it ends
        self._r3_fail: dict[str, int] = {}                 # TA R3: flat coin → reconciles in a row with a failed bot cancel
        self._r3_alerted: set = set()                      # flat coins whose residual 🚨 is out (cleared by one ✅)
        self.protection_snapshot: dict = {}               # latest exchange observation, for the read-only /status
        self._logged_protection: dict = {}                # last successful observation per symbol and kind in this process
        self._foreign_seen: set = set()                    # (sym, order id) of non-bot orders on a flat coin already 🚨'd
        self._flat_confirmed: set = set()                  # symbols whose position read in THIS process returned 0.
                                                           # empty after a restart until reconcile confirms again
        inner = getattr(ex, "inner", ex)
        if hasattr(inner, "on_rate_limit"):
            inner.on_rate_limit = self._on_rate_limit
        self.bundle = getattr(strategy, "name", "") == "bundle_v5"
        # Migrate journals written before the explicit marker, even if V is disabled now.
        if self.bundle and (self.v_enabled or "v" in (strategy.state.get("drv") or {})
                            or "v_attempt" in self.meta or "v_filled" in self.meta
                            or any(r.get("v_quote") for r in (*self.st["pos"].values(), *self.st["intents"].values()))):
            self.meta["v_ever_enabled"] = True
        self._external_symbols = set()
        self._bundle_sent = {}
        self.line = None
        saved_line = self.st.get("line_v1")
        if self.bundle or (isinstance(saved_line, dict) and saved_line.get("trades")):
            from .line_v1.config import configure
            self.line = configure(self, os.environ)
        if isinstance(inner, BinanceREST):
            inner.line = self.line
            inner.v_account_events = bool(self._v_daily_guard_active())

    # ───────────────────────── infra ─────────────────────────
    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    @property
    def meta(self) -> dict:
        return self.st["meta"]

    @property
    def v_enabled(self):
        return self.bundle and bool(getattr(getattr(self.strategy, "cfg", None), "v_risk_pct", 0))

    def save(self):
        self.store.save(self.st)

    def alert(self, title, detail="", event_ms=None):
        log.critical("🚨 %s | %s", title, detail)
        self.tg.alert(title, detail, event_ms=event_ms, decision_ms=self.now_ms())
        self._day_count("incidents")

    def notify(self, text, kind=None, event_ms=None):
        """Every Telegram message goes through here (event time vs decision time → alerts log, §TA timeliness)."""
        self.tg.send(text, kind=kind, event_ms=event_ms, decision_ms=self.now_ms())

    def x(self, name, *a, **kw):
        """Exchange call with §8c L0 accounting: a transient error (timeout / 5xx / 429 / 418 / network) pauses NEW
        entries only — never closes anything; 3 successful calls clear it; alert only if it lasts > 60 s."""
        if self.line is not None and a and name in ("stop", "take_profit", "market", "limit_gtc", "limit_postonly", "set_margin_type", "set_leverage"):
            sym = a[0]
            if sym in self._external_symbols or self.line.owns(sym):
                raise ExchangeError(f"{sym} ownership unresolved")
            if name in ("stop", "take_profit", "market", "limit_gtc", "limit_postonly"):
                cid = a[4] if name in ("limit_gtc", "limit_postonly") else a[3]
                self._bundle_sent.setdefault(sym, set()).add(cid)
        if name == "cancel" and len(a) > 1 and isinstance(a[1], dict):
            if self.line is not None and a[1].get("client_id") not in self._bundle_order_ids(a[0]):
                raise ExchangeError(f"{a[0]} cancellation without a journalled order ID")
            now = self.clock()
            self._own_cancels[str(a[1].get("client_id"))] = now      # our cancel → its CANCELED event is expected
            for k in [k for k, t in self._own_cancels.items() if now - t > 3600]:
                self._own_cancels.pop(k, None)
        try:
            r = getattr(self.ex, name)(*a, **kw)
        except ExchangeUnavailable as e:
            self._ok_streak = 0
            if self._fault_since is None:
                self._fault_since = self.clock()
            self.block(API_ERRORS, f"{name}: {str(e)[:80]}")
            raise
        self._ok_streak += 1
        if self.line is not None and name == "open_orders" and a[0] in self.st["pos"]:
            own = self._bundle_order_ids(a[0])
            if any(o["client_id"] not in own for o in r):
                self._external_symbols.add(a[0])
                r = [o for o in r if o["client_id"] in own]
            else:
                self._external_symbols.discard(a[0])
        elif name == "open_orders" and (self.st["pos"].get(a[0]) or {}).get("v_quote"):
            own = self._bundle_order_ids(a[0])
            r = [o for o in r if o["client_id"] in own]
        if self._ok_streak >= self.cfg.api_recover_n:
            self._fault_since = None
            if API_ERRORS in self.blocks:
                self.unblock(API_ERRORS)
        return r

    def _bundle_order_ids(self, sym):
        ids = set(self._bundle_sent.get(sym, ()))
        ids.update(self.meta.get("cleanup_due", {}).get(sym, ()))
        for cid, it in self.st["intents"].items():
            if it["sym"] == sym:
                ids.update((cid, cid+"p", (it.get("pending") or {}).get("ocid")))
                if it.get("v_quote"):
                    ids.update(f"{cid}s{i}" for i in range(int(it.get("stop_seq", 0))))
        j = self.st["pos"].get(sym) or self.meta.get("manual", {}).get(sym, {}).get("journal")
        if j:
            cid = j["cid"]
            ids.update((cid, cid+"p"))
            if j.get("v_quote"):
                ids.add(cid + "L0")
            for leg in ("t1", "t2"):
                rev = int(j.get("tp_revisions", {}).get(leg, {}).get("rev", 0))
                ids.update(self._tp_cid(j, leg, i) for i in range(rev+1))
            for suffix, count in (("s", "stop_seq"), ("x", "exit_seq")):
                ids.update(f"{cid}{suffix}{i}" for i in range(int(j.get(count, 0))))
        ids.discard(None)
        return ids

    TRANSIENT = (API_ERRORS, WS_STALE, RATE_LIMIT)

    def block(self, reason, detail="", alert=None):
        """Pause NEW entries. Transient reasons (§8c L0) alert only once they last > transient_alert_s."""
        new = reason not in self.blocks
        self.blocks[reason] = detail
        if new:
            self._block_since[reason] = self.clock()
            if alert and reason not in self.TRANSIENT:
                self.alert(alert, detail)
                self._block_alerted.add(reason)
        return new

    def unblock(self, reason):
        if self.blocks.pop(reason, None) is not None:
            self._block_since.pop(reason, None)
            if reason in self._block_alerted and self.entries_allowed():
                self.notify(f"✅ 신규 진입 재개 — {reason} 해제")
            self._block_alerted.discard(reason)

    def check_transient(self):
        now = self.clock()
        for r in self.TRANSIENT:
            if r in self.blocks and r not in self._block_alerted and now - self._block_since.get(r, now) > self.cfg.transient_alert_s:
                self._block_alerted.add(r)
                self.alert(f"일시 장애 {self.cfg.transient_alert_s:.0f}초 넘게 지속 — 신규 진입 보류 (정리 안 함)",
                           f"{r}: {self.blocks[r]} · 거래소 손절 유지",
                           event_ms=int(self._block_since.get(r, now) * 1000))

    def entries_allowed(self) -> bool:
        return not self.blocks and not self.meta.get("halted") and not self.meta.get("peak_dd")

    def halt(self, reason):
        if not self.meta.get("halted"):
            self.meta["halted"] = reason
            self.save()
            self.alert(f"매매 중단 (halt): {reason}", "신규 진입 중단 · 확인 후 `python -m live_v6 resume`")

    def resume(self):
        self.meta.pop("halted", None)
        self.meta.pop("daily_halt", None)       # peak_dd is NOT cleared here: team-only, live_v6/tools/clear_peak_halt.py
        self.save()

    def _peak_guard(self):
        g = self.cfg.peak_dd_guard
        if not g or self.meta.get("equity") is None:
            return
        eq = D(self.meta["equity"])                  # trigger: equity (wallet + uPnL) < peak × guard
        w = D(self.meta.get("wallet") or self.meta["equity"])
        pd = self.meta.get("peak_dd")
        rel = self.cfg.peak_dd_release_s
        if pd and rel:                                   # user 2026-11-13: auto-clear 24 h after the trigger
            try:
                t0 = int(pd["t_ms"])
            except (KeyError, TypeError, ValueError):    # unreadable trigger time: restart the 24 h, never crash the
                pd["t_ms"] = t0 = self.now_ms()          # halt checks (the daily −10 % check runs after this one)
                self.save()
            # still ≥ 20 % under the wallet (open positions in deep loss): stay blocked until that recovers
            if self.now_ms() - t0 >= rel * 1000 and eq >= w * D(str(g)):
                ent = {"t_ms": self.now_ms(), "by": f"auto {rel / 3600:g}h", "cleared": pd, "equity": str(eq),
                       "peak_before": self.meta.get("peak_equity"), "reset_peak": True, "peak_after": str(w)}
                self.meta.pop("peak_dd")
                self.meta["peak_equity"] = str(w)
                self.meta.setdefault("peak_dd_clears", []).append(ent)
                del self.meta["peak_dd_clears"][:-50]
                self.save()
                go = "신규 진입 재개" if self.entries_allowed() else "다른 중단이 남아 있어 진입은 아직 막힘"
                self.notify(f"✅ 고점 차단 해제 — {rel / 3600:g}시간 경과 · 새 고점 {w:.2f} · {go} "
                            f"(차단 시각 {kst(t0)})", kind="resume")
        pk = max(D(self.meta.get("peak_equity") or str(self.cfg.peak_dd_init)), w)   # TA 2026-11-04: peak = WALLET only
        if self.meta.get("peak_equity") is None or pk != D(self.meta["peak_equity"]):
            self.meta["peak_equity"] = str(pk)
            self.save()
        line = pk * D(str(g))
        if eq < line and not self.meta.get("peak_dd"):
            self.meta["peak_dd"] = {"t_ms": self.now_ms(), "equity": str(eq), "peak": str(pk), "line": str(line)}
            self.save()
            self.alert(f"고점 대비 -{(1 - D(str(g))) * 100:.0f}% 도달: 자산 {eq:.2f} < {line:.2f} (고점 {pk:.2f} × {g})",
                       "신규 진입 중단 · 보유 포지션 손절/익절 유지 · "
                       + (f"{self.cfg.peak_dd_release_s / 3600:g}시간 뒤 자동 해제" if self.cfg.peak_dd_release_s
                          else "해제는 팀(TA 판단 후 Developer): live_v6/tools/clear_peak_halt.py"))

    def skip(self, sym, reason, detail="", signal_px=None, signal_ms=None):
        day = datetime.fromtimestamp(self.now_ms() / 1000, KST).strftime("%Y-%m-%d")
        sk = self.meta.setdefault("skips", {})
        for d in sorted(sk)[:-14]:
            sk.pop(d, None)
        sk.setdefault(day, {})
        sk[day][reason] = sk[day].get(reason, 0) + 1
        self.meta.setdefault("skip_log", []).append([self.now_ms(), sym, reason, detail[:160]])
        del self.meta["skip_log"][:-2000]
        self.save()
        log.warning("skip %s %s: %s", sym, reason, detail)
        self._log_skip(sym, reason, detail, signal_px, signal_ms, t=self.meta["skip_log"][-1][0])
        if reason in QUIET_SKIPS and hasattr(self.strategy, "on_entry_skip"):   # no alert: scores to the signal log
            try:
                self.strategy.on_entry_skip(sym, self._sig_side, reason, detail, self.meta["skip_log"][-1][0])
            except Exception as e:  # noqa: BLE001  a log write never blocks trading
                log.error("entry skip log failed: %r", e)

    def cid(self, sym, t_ms) -> str:
        return f"{self.cfg.cid_prefix}{sym.removesuffix('USDT')}{t_ms // 1000}"

    # ───────────────────────── startup ─────────────────────────
    def startup(self):
        self.blocks[STARTUP] = "startup"
        for m in (self.meta.get("manual") or {}).values():
            m["flat_since_ms"] = None                       # downtime is not "continuously flat": timer restarts
        try:
            # Dynamic bundle symbols can disappear from the strategy book before the live order is resolved.
            active = [*self.st["pos"], *self.st["unknown"], *(it["sym"] for it in self.st["intents"].values())]
            self.cfg.symbols = tuple(dict.fromkeys((*self.cfg.symbols, *active)))
            self.load_rules()
            if self.line is not None:
                self.line.start()
                self.line.retire_if_idle()
            self.withdraw_v_orders("restart")
            self.resolve_intents()
            self.reconcile()
            for s in self.cfg.symbols:
                if self.v_enabled and s not in self._flat_confirmed:
                    continue
                if self.line is not None and self._skip_startup_config(s):
                    continue
                if s not in self.st["pos"] and s not in self.st["unknown"] and not self.in_manual(s):
                    self.pace()
                    self.ensure_isolated(s)
            self.startup_leverage()
            if "start_wallet" not in self.meta:
                a = self.x("account")
                self.meta.update(start_wallet=str(a["wallet"]), capital0=str(D(a["wallet"]) * D(self.cfg.capital_fraction)),
                                 start_ms=self.now_ms(), ledger_balance=str(a["wallet"]),
                                 income_cursor=self.now_ms(), income_seen=[], net_transfers="0")
            self.strategy.on_start(self)
            self.st["strategy"] = self.strategy.state
            self.save()
            self.blocks.pop(STARTUP, None)
            self.started = True
            self.notify(f"▶️ live_v6 시작 · {self.ex!r} · 포지션 {self._open_position_count()}개"
                         + (f" · 기록 없는 포지션 {','.join(self.st['unknown'])}" if self.st["unknown"] else "")
                         + (f" · 수동 모드 {','.join(self.meta['manual'])}" if self.meta.get("manual") else "") + " · "
                         f"{'중단 상태: ' + self.meta['halted'] if self.meta.get('halted') else '진입 가능' if self.entries_allowed() else '진입 차단: ' + ','.join(self.blocks)}")
        except ExchangeError as e:
            log.error("startup failed, entries stay blocked: %s", e)

    def _skip_startup_config(self, sym):
        return (sym in self._external_symbols or sym not in self._flat_confirmed
                or self.line.owns(sym) or sym in self.line.symbols)

    def startup_leverage(self):
        """Idempotent config write: every coin without a position gets cfg.startup_leverage (so the first entry does not
        depend on an immediate read-back of a fresh change). Logged per coin; failures only logged (the entry path
        still sets + confirms leverage itself)."""
        lev = self.cfg.startup_leverage
        if not lev:
            return
        try:
            pos = self.x("positions", self.cfg.symbols)
        except ExchangeError as e:
            log.warning("startup leverage: positions read failed: %s", e)
            return
        for s in self.cfg.symbols:
            row = pos.get(s)
            if self.line is not None and self._skip_startup_config(s):
                continue
            if (row is None or self._row_amt(pos, s) != 0 or s in self.st["pos"] or s in self.st["unknown"]
                    or self.in_manual(s)):
                log.info("startup leverage %s: position open or unknown, left at %sx", s, None if row is None else row.get("leverage"))
                continue
            was = pos.get(s, {}).get("leverage")
            try:
                if was == lev:
                    log.info("startup leverage %s: already %sx", s, lev)
                    continue
                echoed = self.x("set_leverage", s, lev)
                cfg_lev = self.x("leverage", s)
                log.info("startup leverage %s: %sx -> set response %sx, symbolConfig %sx", s, was, echoed, cfg_lev)
            except ExchangeError as e:
                log.warning("startup leverage %s: %sx -> set %sx failed: %s", s, was, lev, str(e)[:80])

    def load_rules(self):
        info = self.x("exchange_info")
        if self.line is not None:
            self.line.onboard = {}
            for row in info["symbols"]:
                if row.get("symbol") and row.get("onboardDate"):
                    try:
                        self.line.onboard[row["symbol"]] = int(row["onboardDate"])
                    except (TypeError, ValueError, OverflowError):
                        continue
        self.rules = rules_from_info(info, self.cfg.symbols)
        for s in self.cfg.symbols:
            try:
                self.brackets[s] = self.x("brackets", s)
            except ExchangeError as e:
                log.warning("leverageBracket %s unavailable → MMR fallback: %s", s, e)
                self.brackets.setdefault(s, [])

    def resolve_intents(self):
        """An entry intent survives a crash between 'order sent' and 'position journaled': resolve it by client id."""
        for cid, it in list(self.st["intents"].items()):
            if it.get("pending"):                           # post-only entry: poll_postonly resolves it (cancel at timeout)
                continue
            if it.get("v_quote"):
                # No GTX can be sent until its pending client ID has been saved.
                self._postonly_abandon(it["sym"], cid, it, "prearm_only", "no journalled GTX submission")
                continue
            try:
                o = self.x("get_order", it["sym"], cid)
            except ExchangeError:                           # a failed query never proves rejection
                self._hold_order(it, "status_unavailable")
                continue
            if it.get("bundle_cid"):
                try:
                    why = self._bundle_entry_hold_reason(it, o)
                    if why:
                        self._hold_order(it, why)
                        continue
                except ExchangeError:
                    self._hold_order(it, "recovery_read_unavailable")
                    continue
            elif o and o["executed_qty"] > 0 and it["sym"] not in self.st["pos"]:
                self._journal_entry(it["sym"], it, o)
            self.st["intents"].pop(cid, None)
            self.save()

    def _hold_order(self, it, why):
        self.block(UNKNOWN_ORDER, it["cid"], "주문 상태 확인 불가 — 신규 진입 중단")
        if it.get("bundle_cid") and it.get("hold_reason") != why:
            it["hold_reason"] = why
            self._bundle_order_event("order_unknown", it, reason=why)
            self.save()

    def _bundle_entry_hold_reason(self, it, order):
        """Reconcile a journaled market intent by ID. Preserve ambiguous or working entries, including the pre-arm."""
        cid, sym = it["cid"], it["sym"]
        if order is None:
            return "order_not_found"  # both the order index and the position snapshot can lag an accepted POST
        if order.get("client_id") != cid:
            return "order_id_mismatch"
        if order.get("status") not in TERMINAL_ORDER:
            return "order_not_terminal"
        journal = self.st["pos"].get(sym)
        if journal is not None:
            return None if journal.get("cid") == cid else "different_journal"
        positions = self.x("positions", self.cfg.symbols)
        amt = self._row_amt(positions, sym)
        filled = order["executed_qty"]
        if amt is None:
            return "position_unknown"
        if order["status"] == "FILLED" and not filled:
            return "missing_fill_qty"
        if not filled and amt == 0:
            try:
                hook = getattr(self.strategy, "on_entry_failed", None)
                if hook:
                    hook(sym, it["bundle_cid"], "confirmed_unfilled", self)
                    self.st["strategy"] = self.strategy.state
            except Exception:
                log.exception("%s release of unfilled bundle slot failed; keeping intent", sym)
                return "model_slot_not_released"
            self._bundle_order_event("no_fill_observed", it, reason=order["status"])
            return None   # caller removes intent and persists slot and intent together; flat cleanup owns the pre-arm
        if not filled or self.in_manual(sym):
            return "position_ownership_unconfirmed"
        side = int(it.get("side", 1))
        # A matching amount is insufficient: a human could close and reopen exactly the same quantity.
        # Require every entry fill, a complete history page and no later competing trades before adopting.
        rows = self.x("user_trades", sym, int(it.get("order_ms") or it["T"]) - 60_000)
        if len(rows) >= 1000:
            return "fills_truncated"
        rows = self._dedupe_trade_ids(rows)
        own = [r for r in rows if str(r["order_id"]) == str(order["id"])]
        side_name = "BUY" if side > 0 else "SELL"
        if not own or any(r["side"] != side_name for r in own) or sum(r["qty"] for r in own) != filled:
            return "fills_incomplete"
        first_fill = min(f["time"] for f in own)
        after = [r for r in rows if r["time"] >= first_fill]
        if amt == 0 and sum((r["qty"] if r["side"] == "BUY" else -r["qty"]) for r in after) == 0:
            # Confirmed flat even in the fill ledger. Clear only this exact model slot; a later candidate is untouched.
            holds = getattr(self.strategy, "holds_entry", None)
            try:
                if holds and holds(sym, it["bundle_cid"], self):
                    self.strategy.on_live_closed(sym, it.get("model_id"), "closed_before_recovery", self.now_ms(), self)
                    self.st["strategy"] = self.strategy.state
            except Exception:
                log.exception("%s closure of recovered model position failed; keeping intent", sym)
                return "model_close_not_confirmed"
            self._bundle_order_event("fill", it, fill_qty=str(filled), reason="closed_before_recovery")
            return None
        if amt != side * filled or len(after) != len(own):
            return "position_ownership_unconfirmed"
        avg = sum(r["qty"] * r["price"] for r in own) / filled
        entry = D(positions[sym].get("entry") or 0)
        if entry <= 0 or abs(entry - avg) >= self.rules[sym].tick_size:
            return "position_entry_mismatch"
        holds = getattr(self.strategy, "holds_entry", None)
        try:
            if holds and not holds(sym, it["bundle_cid"], self):
                return "model_slot_missing"
        except Exception:
            log.exception("%s recovered model ownership not established", sym)
            return "model_slot_unknown"
        # Ownership is established by the fills, not the presence of a stop. Journal first so this same
        # reconciliation can restore a missing stop (or protect/close under the existing failure policy).
        self._journal_entry(sym, it, dict(order, avg_price=avg))
        return None

    def _confirm_isolated(self, sym, pr_mt, reads: int) -> str:
        """'' = ISOLATED confirmed, else the skip/block reason. Call it only right after THIS engine's own margin
        change: positionRisk can lag that change, so GET /fapi/v1/symbolConfig is read up to `reads` times
        (margin_confirm_wait_s apart). A failed read is not retried (no hammering on 429/418); never raises."""
        if pr_mt == "ISOLATED":
            return ""
        n, cfg_mt, result = 0, None, "symbolConfig not read"
        try:
            while n < reads:
                if n:
                    self.sleep(self.cfg.margin_confirm_wait_s)
                n += 1
                cfg_mt = self.x("margin_type", sym)
                result = f"symbolConfig {cfg_mt}"
                if cfg_mt == "ISOLATED":
                    break
        except ExchangeError as e:
            cfg_mt, result = None, f"symbolConfig failed: {str(e)[:70]}"
        except Exception as e:  # noqa: BLE001  a malformed response must not escape into execute()
            log.exception("%s symbolConfig read failed", sym)
            cfg_mt, result = None, f"symbolConfig failed: {type(e).__name__}"
        log.warning("%s margin mode ISOLATED: positionRisk %s, %s (reads %d)", sym, pr_mt, result, n)
        return "" if cfg_mt == "ISOLATED" else f"read-back {pr_mt}, {result}"

    def ensure_isolated(self, sym, confirm_reads: int = 0) -> bool:
        """POST marginType ISOLATED, then read it back. confirm_reads 0 (startup / reconcile): positionRisk only, as
        before (a lagging read keeps the block until the next 5 s reconcile). The entry pre-check passes
        margin_confirm_reads: a lagging positionRisk is then confirmed through symbolConfig (_confirm_isolated)."""
        return self._isolated(sym, confirm_reads)[0]

    def _isolated(self, sym, confirm_reads: int) -> tuple[bool, bool]:
        """ensure_isolated, also returning `lagged`: positionRisk still read the old CROSSED right after the change
        and symbolConfig confirmed ISOLATED. Only that read can be lag: a missing row, a blank or unknown mode, or a
        rejected change blocks at once, as before."""
        rejected, lagged = None, False
        try:
            try:
                self.x("set_margin_type", sym, "ISOLATED")
            except OrderRejected as e:
                rejected = e
            row = self.x("positions", self.cfg.symbols).get(sym) or {}
            mt = row.get("margin_type")
            if mt == "ISOLATED":
                reason = ""
            elif mt == "CROSSED" and rejected is None and confirm_reads > 0:
                reason = self._confirm_isolated(sym, mt, confirm_reads)
                lagged = not reason
            else:
                reason = f"read-back {mt}" + (f", set rejected: {str(rejected)[:80]}" if rejected is not None else "")
        except ExchangeError as e:
            reason = f"read failed: {str(e)[:80]}"          # never empty: '' means confirmed
        key = f"{MARGIN}:{sym}"
        if reason:
            self.block(key, f"{sym} {reason}", "마진 모드 ISOLATED 설정 실패 — 신규 진입 중단")
            return False, False
        if key in self.blocks:
            self.unblock(key)
        return True, lagged

    def pace(self):
        """Startup / bootstrap pacing (TA rate-limit rule: stay < 50 % of 2400/min): if this minute's used weight
        is already ≥ pace_weight, sleep to the next minute boundary. No-op for clients without weight tracking."""
        ex = getattr(self.ex, "inner", self.ex)
        fn = getattr(ex, "weight_now", None)
        w = fn() if callable(fn) else 0
        if w >= self.cfg.pace_weight:
            wait = 61 - (time.time() % 60)
            log.warning("startup pacing: used weight %s ≥ %s → waiting %.0fs", w, self.cfg.pace_weight, wait)
            self.sleep(wait)

    # ───────────────────────── data for strategies (ctx) ─────────────────────────
    def live_positions(self) -> dict:
        return copy.deepcopy(self.st["pos"])

    def closed_bars(self, sym, interval, limit):
        now = self.now_ms()
        return [b for b in self.x("klines", sym, interval, limit) if b.get("close_time", b["open_time"] + H4 - 1) < now]

    def daily(self, limit):
        key = ("daily", self.now_ms() // 60_000)
        if key not in self._cache:
            now = self.now_ms()
            self._cache = {k: v for k, v in self._cache.items() if k[0] != "daily"}
            self._cache[key] = [(b["open_time"], b["close"]) for b in self.x("klines", self.cfg.regime_symbol, "1d", limit)
                                if b.get("close_time", b["open_time"] + S.DAY_MS - 1) < now]
        return self._cache[key]

    def funding(self, sym, start_ms):
        key = ("fund", sym, start_ms)
        c = self._cache.get(key)
        if c and len(c) >= 2 and c[-1][0] + (c[-1][0] - c[-2][0]) <= self.now_ms():
            del self._cache[key]                            # a newer settlement is due → refetch
        if key not in self._cache:
            self._cache = {k: v for k, v in self._cache.items() if not (k[0] == "fund" and k[1] == sym)}
            self._cache[key] = S.normalise_funding(self.x("funding", sym, start_ms))
        return self._cache[key]

    # ───────────────────────── bar close ─────────────────────────
    def due_bar(self) -> int | None:
        iv = self.strategy.decision_interval_ms
        if not iv:
            return None
        T = (self.now_ms() - int(self.cfg.bar_delay_s * 1000)) // iv * iv
        return T if T > int(self.meta.get("last_bar_close", 0)) else None

    def on_bar_close(self):
        """Scheduled decision of the strategy plug-in (REST-confirmed bars; also the fallback if a kline-close
        event was missed)."""
        T = self.due_bar()
        if T is None:
            return
        self._bar_first_try.setdefault(T, self.clock())
        force = self.clock() - self._bar_first_try[T] >= self.cfg.funding_wait_s
        try:
            self.reconcile()
            before = copy.deepcopy(self.strategy.state)
            try:
                intents = self.strategy.on_bar_close(T, self, force)
            except BaseException:
                self.strategy.state = before                # never half-commit a model step
                raise
        except DataNotReady as e:
            log.info("bar %s not ready: %s", T, e)
            return
        except ExchangeError as e:
            log.error("bar %s: data fetch failed (retry next tick): %s", T, e)
            return
        self.st["strategy"] = self.strategy.state
        self.meta["last_bar_close"] = T
        self._bar_first_try.pop(T, None)
        self.save()
        self._log_bar_close(T, before, intents)
        self.execute(intents, T)

    def _log_bar_close(self, T, before, intents):
        """One INFO line per completed 4h bar per model: bar open (KST), then symbol=decision (no keys / account data)."""
        if not callable(getattr(self.strategy, "bar_decisions", None)):
            return
        try:
            dec = self.strategy.bar_decisions(T, self, before, intents)
            t_open = datetime.fromtimestamp((T - (self.strategy.decision_interval_ms or H4)) / 1000, KST).strftime("%Y-%m-%d %H:%M")
            log.info("bar_close model=%s bar_open=%s KST %s", self.strategy.name, t_open,
                     " ".join(f"{s}={dec.get(s, 'no_signal')}" for s in self.cfg.symbols))
        except Exception:  # noqa: BLE001  logging must never break the trading loop
            log.exception("bar_close log failed")

    def execute(self, intents, T=None):
        """Run strategy intents. Exits always; entries only inside the act window and trading period."""
        if T is not None or any((it.get("fixed") or {}).get("v_quote") for it in intents):
            intents = self._refresh_v_quotes(intents, T)
        for it in intents:
            sym = it["sym"]
            if (it.get("owner") and it["type"] in ("stop", "exit")
                    and (self.line is not None or self.meta.get("v_ever_enabled") or it["owner"].startswith("V-"))):
                journal = self.st["pos"].get(sym, {})
                if journal.get("bundle_cid") != it["owner"] and not (
                        not journal.get("bundle_cid") and journal.get("model_entry_open") == it.get("owner_time")):
                    continue
            if it["type"] == "exit":
                j = self.st["pos"].get(sym)
                if j and not j.get("closing"):
                    self.close(sym, it["reason"])
            elif it["type"] == "skip":
                self.skip(sym, it["reason"], it.get("detail", ""))
                if it.get("alert"):
                    self.alert(f"{sym} 진입 건너뜀 ({it['reason']})", it.get("detail", ""))
            elif it["type"] == "enter":
                t = it["T"]
                if not (self.cfg.trade_from_ms <= t < self.cfg.trade_until_ms):
                    if it.get("cid"):
                        self.bundle_decision("engine_skip", minute=t // 60000, cid=it["cid"], sym=sym,
                                             side=it.get("side", 1), reason="outside_trading_period")
                    continue
                max_age = min(self.cfg.act_window_s, it.get("max_age_s", self.cfg.act_window_s))
                if self.now_ms() - t > max_age * 1000:
                    if it.get("cid"):
                        self.bundle_decision("engine_skip", minute=t // 60000, cid=it["cid"], sym=sym,
                                             side=it.get("side", 1), reason="late")
                    self.skip(sym, "late", f"signal {(self.now_ms() - t) / 1000:.1f}s old > {max_age}s",
                              signal_px=it.get("signal_px"), signal_ms=it.get("model_id") or t)
                    if it.get("fixed") is not None:
                        self._entry_failed(sym, {"bundle_cid": it.get("cid"), "model_id": it.get("model_id")}, "late")
                    continue
                self._ef_done = False
                ok = self.enter(sym, it["stop_dist"], t, model_id=it.get("model_id"), signal_px=it.get("signal_px"),
                                side=int(it.get("side", 1)), fixed=it.get("fixed"), bundle_cid=it.get("cid"))
                if not ok and it.get("fixed") is not None and not self._ef_done:
                    pending = any(x.get("sym") == sym and ((x.get("pending") and not self.meta.get("v_ever_enabled")) or x.get("bundle_cid") == it.get("cid"))
                                  for x in self.st["intents"].values())
                    if not pending:
                        self._entry_failed(sym, {"bundle_cid": it.get("cid"), "model_id": it.get("model_id")},
                                           "not_entered")
            elif it["type"] == "stop":                      # bundle_v5: strategy-owned trailing stop (tighten only)
                self.move_stop(sym, D(str(it["stop_px"])))

    # ───────────────────────── stream events ─────────────────────────
    def on_event(self, ev):
        """Websocket event → fast safety reactions + strategy. REST stays the source of truth."""
        now = self.clock()
        if self.line is not None:
            from .line_v1.dispatch import Completion, RateNotice
            self.line.on_event(ev)
            self.line.retire_if_idle()
            if isinstance(ev, (Completion, RateNotice)):
                return
        if isinstance(ev, StreamStatus):
            self._stream_up[ev.name] = ev.up
            if not ev.up:
                self.block(WS_STALE, f"{ev.name} stream down: {ev.detail}", f"웹소켓 끊김 ({ev.name}) — 신규 진입 중단")
            else:
                self._last_market_ev = now if ev.name == "market" else self._last_market_ev
                self._dirty = True                          # resubscribed → immediate REST reconcile
            return
        if isinstance(ev, MARKET_EVENTS):
            self._last_market_ev = now
            self._feed_last[self._feed_of(ev)] = now
            if isinstance(ev, Kline) and ev.interval == "1m" and ev.closed and self.meta.get("v_working"):
                self._v_closed_bar(ev.sym, int(ev.bar["open_time"]) // 60_000, ev.bar["low"], ev.bar["high"])
            if isinstance(ev, Mark):
                self.marks[ev.sym] = ev.price
                self._track_mark(ev)
                j = self.st["pos"].get(ev.sym)
                sd_ = int(j.get("side", 1)) if j else 1
                thru = (lambda px: ev.price <= px) if sd_ > 0 else (lambda px: ev.price >= px)
                if j and j.get("stop_lost") and not j.get("closing") and thru(D(j["stop_lost"]["px"])):
                    self.lost_stop_breach(ev.sym, ev.price)  # no exchange stop + price through it → reduceOnly close
                elif self.ban_left() > 0:
                    pass                                    # 418: no REST at all; the exchange stop protects
                elif (j and not j.get("closing") and not j.get("close_held") and thru(D(j["stop_px"]))
                        and now - self._breach_seen.get(ev.sym, -1e18) >= self.cfg.reconcile_s):
                    self._breach_seen[ev.sym] = now                 # at most one REST check per symbol per 5 s
                    self.breach_check(ev.sym, ev.price, "mark stream")
        elif isinstance(ev, (OrderUpdate, AccountUpdate)):
            if isinstance(ev, AccountUpdate) and ev.raw.get("e") == "ACCOUNT_UPDATE":
                if self._v_daily_guard_active():
                    self._v_account_event(ev)
                self._v_account_positions(ev)
            v_stop = self._v_stop_event(ev)
            if isinstance(ev, OrderUpdate) and ev.raw.get("x") == "TRADE":
                if not v_stop:
                    self._on_v_trade(ev)
                jh = self.st["pos"].get(ev.sym)
                if jh and jh.get("hold_next_ms"):
                    jh["hold_next_ms"] = 0                  # D: a new fill on a held coin → re-read at once
            if not v_stop:
                self.stop_monitor(ev)
            self._note_exit_order(ev)
            self._dirty = True                              # fills / position change → reconcile from REST now
        if self.started:
            intents = self.strategy.on_event(ev, self)
            if intents:
                self.save()                                 # strategy flags (e.g. one entry per bar) before acting
                self.execute(intents)

    def _on_v_trade(self, ev):
        sym, raw = ev.sym, ev.raw
        cid = self._pending_postonly(sym)
        it = self.st["intents"].get(cid)
        j = self.st["pos"].get(sym)
        if not ((it and it.get("v_quote")) or (j and j.get("v_quote"))):
            return
        try:
            if it and it.get("v_quote"):
                pd = it["pending"]
                if raw.get("c") == pd["ocid"]:
                    it.update(withdraw="first_fill", v_trade_seen=True)
                    self.save()
                    if self.ban_left():
                        return
                    # Binance ORDER_TRADE_UPDATE carries the same cumulative execution as GET order.
                    # A full, authenticated event can lead a lagging REST replica.
                    try:
                        order = dict(id=str(raw["i"]), client_id=raw["c"], status=raw["X"], symbol=raw["s"],
                                     type=raw["o"], side=raw["S"], time_in_force=raw["f"],
                                     reduce_only={"true": True, "false": False}.get(str(raw["R"]).lower()),
                                     orig_qty=D(raw["q"]), price=D(raw["p"]), executed_qty=D(raw["z"]))
                    except (KeyError, ArithmeticError, TypeError, ValueError):
                        order = None
                    if self._v_order_matches(it, order) and order["executed_qty"] > 0:
                        self._poll_one(cid, it, order=order)
                        return
                elif raw.get("c") and raw["c"] not in self._bundle_order_ids(sym):
                    it.update(v_external_trade=True, withdraw="external_trade")
                    self.save()
                if not self.ban_left():
                    self.poll_postonly(only=cid)
            elif not self.ban_left():
                row = self.x("positions", (sym,)).get(sym)
                if row and self._row_amt({sym: row}, sym):
                    self._reconcile_open_v(sym, j, row, self.x("open_orders", sym))
        except ExchangeError as e:
            self._dirty = True
            log.warning("%s V stream execution awaiting reconciliation: %s", sym, e)

    def _v_stop_event(self, ev):
        raw = ev.raw if isinstance(ev, OrderUpdate) else ev.raw.get("o") if ev.raw.get("e") == "ALGO_UPDATE" else None
        if not isinstance(raw, dict):
            return False
        sym = raw.get("s") or getattr(ev, "sym", None)
        stop = raw.get("caid") or raw.get("c")
        pc = self._pending_postonly(sym)
        it = self.st["intents"].get(pc)
        j = self.st["pos"].get(sym)
        record = it if it and it.get("v_quote") else j
        if not record or not record.get("v_quote") or not stop:
            return False
        cid = record["cid"]
        if stop not in self._bundle_order_ids(sym) or not (stop == cid+"p" or stop.startswith(cid+"s")):
            return False
        status = raw.get("X")
        if status not in (*self.STOP_GONE, "TRIGGERING", "TRIGGERED", "FINISHED", "FILLED", "EXPIRED_IN_MATCH") and raw.get("x") != "TRADE":
            return False
        if not it and status in self.STOP_GONE and self._own_cancels.pop(stop, None) is not None:
            return True
        if it:
            it.update(withdraw="stop_gone", v_stop_gone=True)
        if j:
            j["v_stop_retry"] = True
        self.save()
        if self.ban_left():
            return True
        try:
            if it:
                self._withdraw_v(pc, it, "stop_gone")
            elif j:
                row = self.x("positions", (sym,)).get(sym)
                if row and row.get("amt"):
                    self._reconcile_open_v(sym, j, row, self.x("open_orders", sym))
        except ExchangeError as e:
            self.alert(f"{sym} V 손절 이벤트 후 보호 재시도", str(e))
        return True

    def _v_account_positions(self, ev):
        for p in (ev.raw.get("a") or {}).get("P", []):
            sym = p.get("s")
            pc = self._pending_postonly(sym)
            it = self.st["intents"].get(pc)
            j = self.st["pos"].get(sym)
            record = it or j
            if not record or not record.get("v_quote") or p.get("ps", "BOTH") != "BOTH":
                continue
            try:
                amt = D(p["pa"])
                row = dict(amt=amt, entry=D(p["ep"]))
                if not amt.is_finite() or not row["entry"].is_finite():
                    continue
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            try:
                if it and amt:
                    it["withdraw"] = "position_changed"
                    self.save()
                    if not self.ban_left():
                        self.poll_postonly(only=pc)
                    j = self.st["pos"].get(sym)
                if j and (amt * j["side"] < 0 or amt * j["side"] > D(j["qty"])):
                    if not self._pending_postonly(sym):
                        self._v_mixed_alert(sym, j, amt, D(j["qty"]))
                    if not self.ban_left():
                        self._reconcile_open_v(sym, j, row, self.x("open_orders", sym), from_stream=True)
            except ExchangeError as e:
                self.alert(f"{sym} V 계좌 이벤트 수량 대조 재시도", str(e))

    @staticmethod
    def _feed_of(ev):
        return "mark" if isinstance(ev, Mark) else "kline" if isinstance(ev, Kline) else "trade" if isinstance(ev, Trade) else "other"

    def expected_feeds(self) -> tuple:
        s = self.strategy
        return ("mark",) + (("kline",) if getattr(s, "stream_intervals", ()) else ()) + (("trade",) if getattr(s, "wants_trades", False) else ())

    def market_data_guard(self):
        """TA staleness guard: any expected market feed silent > market_stale_s → block NEW entries + 🚨 (positions and
        their exchange stops untouched, no closes — §8c L0); fresh data on every feed → unblock + recovery notice."""
        if not self.cfg.use_streams:
            return
        now = self.clock()
        for f in self.expected_feeds():
            self._feed_last.setdefault(f, now)              # grace from start
        stale = {f: now - t for f, t in self._feed_last.items() if f in self.expected_feeds() and now - t > self.cfg.market_stale_s}
        if stale:
            detail = ", ".join(f"{f} {age:.0f}s" for f, age in sorted(stale.items()))
            if MARKET_STALE not in self.blocks:
                self.block(MARKET_STALE, detail)
                self._block_alerted.add(MARKET_STALE)
                self._block_alerted.add(WS_STALE)           # one alert for the same outage
                since = min(self._feed_last[f] for f in stale)
                self.alert(f"시장 데이터 {self.cfg.market_stale_s:.0f}초 넘게 수신 없음 — 신규 진입 차단 (포지션·손절 유지, 정리 안 함)",
                           detail, event_ms=int(since * 1000))
            else:
                self.blocks[MARKET_STALE] = detail
        elif MARKET_STALE in self.blocks:
            self.blocks.pop(MARKET_STALE, None)
            self._block_since.pop(MARKET_STALE, None)
            self._block_alerted.discard(MARKET_STALE)
            self.notify(f"✅ 시장 데이터 수신 재개 — {'신규 진입 재개' if self.entries_allowed() else '다른 차단 사유 남음: ' + ','.join(self.blocks)}",
                        kind="recovery")

    def stream_health(self):
        """Entries are blocked while any stream is down or the market stream is silent; REST reconcile carries on."""
        stale = (self.clock() - self._last_market_ev > self.cfg.stream_stale_s) if self.cfg.use_streams else False
        down = [k for k, v in self._stream_up.items() if not v]
        if stale or down:
            self.block(WS_STALE, f"stale={stale} down={down}", "웹소켓 지연/끊김 — 신규 진입 중단 (REST 대조 유지)")
        elif WS_STALE in self.blocks:
            self.unblock(WS_STALE)

    # ───────────────────────── protection monitor (TA 2026-10-21) ─────────────────────────
    STOP_GONE = ("CANCELED", "EXPIRED", "REJECTED")

    def _on_rate_limit(self, status, retry_after):
        if status == 418:
            self.alert(f"IP 차단 (HTTP 418) — {retry_after:.0f}초 동안 REST 요청 전면 중단",
                       "신규 진입 중단 · 거래소 손절만 보호 · 손절 소실/돌파 시 조치는 차단 해제 즉시 실행 · 자동 정리 안 함")

    def ban_left(self) -> float:
        """Seconds left of a 418 IP ban (0 if none / fake exchange)."""
        ex = getattr(self.ex, "inner", self.ex)
        until = getattr(ex, "ban_until", 0) or 0
        clk = getattr(ex, "clock", None)
        left = until - (clk() if callable(clk) else time.time())
        return left if left > 0 else 0.0

    def stop_monitor(self, ev):
        """User data stream: the protective stop of an open position went CANCELED / EXPIRED (std ORDER_TRADE_UPDATE or
        ALGO_UPDATE — Binance conditional orders live in the algo service) and it was not our own cancel →
        🚨 + one replacement stop at once (critical call; during a 418 ban it is queued for the moment the ban ends)."""
        raw = ev.raw if isinstance(ev, OrderUpdate) else (ev.raw.get("o") if ev.raw.get("e") == "ALGO_UPDATE" else None)
        if not isinstance(raw, dict):
            return
        sym, status = raw.get("s"), str(raw.get("X") or "")
        cid = str(raw.get("caid") or raw.get("c") or "")
        j = self.st["pos"].get(sym)
        if (status not in self.STOP_GONE or not j or j.get("closing") or j.get("close_held")
                or not cid.startswith(j["cid"])):
            return                                          # close_held: the bot read this coin flat → not its position
        if cid[len(j["cid"]):][:1] not in ("p", "s"):        # p = pre-arm, s<n> = protective stop; x<n> = exits
            return
        if self._own_cancels.pop(cid, None) is not None:
            return
        cp = raw.get("cp")
        j["stop_lost"] = {"cid": cid, "status": status, "t": self.now_ms(), "px": j["stop_px"],
                          "cp": cp is True or str(cp).lower() == "true"}
        self.save()
        self.alert(f"손절 주문 {status} 감지 — {sym} 즉시 재등록" + (" (IP 차단 중: 해제 즉시 전송)" if self.ban_left() else ""),
                   f"{cid} · 손절 {j['stop_px']} · 수량 {j['qty']}", event_ms=ev.t or None)
        self.replace_lost_stop(sym)

    def replace_lost_stop(self, sym) -> bool:
        j = self.st["pos"].get(sym)
        if not j or not j.get("stop_lost"):
            return True
        if self.ban_left() > 0:
            self._queued.setdefault(sym, "stop")
            return False
        lost = j["stop_lost"]
        if j.get("close_held"):                             # read flat already: whatever is there is not the bot's
            return False
        if j.get("v_quote"):
            try:
                pos = self.x("positions", (sym,))
                if self._row_amt(pos, sym):
                    pc = self._pending_postonly(sym)
                    if pc:
                        self.poll_postonly(only=pc)
                    else:
                        self._reconcile_open_v(sym, j, pos[sym], self.x("open_orders", sym))
                self._dirty = True
                return not j.get("stop_lost")
            except ExchangeError:
                self._dirty = True
                return False
        # no REST read before the replacement (TA: replace at once). A hand close + reopen racing this event gets the
        # stop for a moment; the reconcile this event triggers sees the new entry price → manual mode cancels it.
        seq = int(j.get("stop_seq", 0))
        j["stop_seq"] = seq + 1
        self.save()
        try:                                                # one closePosition per side → a lost qty stop is
            self.x("stop", sym, self._cs(j), D(lost["px"]), f"{j['cid']}s{seq}",       # replaced by a qty stop
                   **({} if lost.get("cp") else {"qty": D(j["qty"])}))
        except WouldTrigger:
            self.lost_stop_breach(sym, self.marks.get(sym))
            return False
        except ExchangeError as e:
            if self.ban_left() > 0:
                self._queued.setdefault(sym, "stop")
                return False
            lost["failed"] = str(e)[:120]
            self.save()
            self.alert(f"손절 재등록 실패 — {sym} 시장가가 원래 손절가 {lost['px']} 도달 시 즉시 시장가 정리",
                       f"{str(e)[:100]} · 대조 루프가 계속 재시도")
            return False
        j.pop("stop_lost", None)
        self.save()
        self.notify(f"✅ 손절 재등록 완료 — {sym} 손절 {lost['px']}", kind="recovery")
        return True

    def lost_stop_breach(self, sym, mark):
        """No exchange stop (lost, replacement failed / pending) and mark through the original stop → reduceOnly MARKET
        close of THIS position at once (no grace: there is no exchange stop to wait for). 418 → queued for unban."""
        j = self.st["pos"].get(sym)
        if not j or j.get("closing"):
            return
        self.alert("손절 주문 없음 + 손절가 돌파 — 이 포지션 시장가 정리" + (" (IP 차단 중: 해제 즉시 전송)" if self.ban_left() else ""),
                   f"{sym} mark {mark} vs 손절 {j['stop_lost']['px']} · 다른 포지션 유지")
        self.close(sym, "stop_lost_breach")

    def flush_queued(self):
        """First tick after a 418 ban: send the queued protective actions before anything else."""
        for sym, kind in list(self._queued.items()):
            self._queued.pop(sym, None)
            j = self.st["pos"].get(sym)
            if not j:
                continue
            if kind == "close" or j.get("closing"):
                self.close(sym, j.get("close_reason") or "stop_lost_breach")
            else:
                self.replace_lost_stop(sym)

    def breach_check(self, sym, mark, source):
        if self.st["pos"].get(sym) is None or self.in_manual(sym):
            return
        self.sleep(self.cfg.breach_grace_s)                 # give the exchange stop a moment to fire
        try:
            amt_now = self._row_amt(self.x("positions", self.cfg.symbols), sym)
            if amt_now is None:
                return                                      # missing row is not a confirmed flat
            if amt_now == 0:
                self._dirty = True
                return
        except ExchangeError:
            return                                          # REST reconcile retries in ≤5 s
        j = self.st["pos"].get(sym)
        if j is None or (not j.get("v_quote") and self._foreign_guard(sym, j, amt_now)):
            return                                          # C: not this journal's position → never market-closed
        self.alert("손절가 돌파인데 거래소 손절 미작동 — 이 포지션만 정리",
                   f"{sym} mark {mark} vs 손절 {self.st['pos'][sym]['stop_px']} ({source}) · 다른 포지션 유지")
        self.close(sym, "stop_breach")                      # §8c L1: only THAT position (reduceOnly MARKET)

    # ───────────────────────── entry ─────────────────────────
    def _snapshot_missing(self, pos) -> list[str]:
        """Requested symbols with no row. An incomplete book is not a book the entry limits can trust."""
        if not isinstance(pos, dict):
            return list(self.cfg.symbols)
        return [s for s in self.cfg.symbols if self._row_amt(pos, s) is None]

    def _entry_reread(self, sym, pos, lev, echoed, *, after_set: bool):
        """'' when this re-read is a complete book and leverage checks out. A missing row is a skip reason, not a KeyError.
        `after_set` is the path that just called set_leverage: a missing echo is not a confirmed change."""
        missing = self._snapshot_missing(pos)
        if missing:
            return "snapshot missing " + ",".join(missing)
        row = pos.get(sym) if isinstance(pos, dict) else None
        if not isinstance(row, dict):
            return f"{sym} missing from positions"
        got = row.get("leverage")
        if after_set:
            return self._confirm_leverage(sym, lev, echoed, got)
        return "" if got == lev else f"read-back {got}x"

    def _open_book(self, positions) -> list[dict]:
        out = []
        for s, p in positions.items():
            if isinstance(p, dict) and p.get("amt") not in (None, 0):
                j = self.st["pos"].get(s) or self.st["unknown"].get(s) or {}   # TA R4: unknown positions count too
                out.append({"sym": s, "side": 1 if p["amt"] > 0 else -1,
                            "risk_frac": float(j.get("risk_frac", self.cfg.sizing.risk_pct / 100 * 2))})  # not yet seen → 1%
        occupied = {b["sym"] for b in out}
        for it in self.st["intents"].values():
            if it.get("v_quote") and it["sym"] not in occupied:
                out.append({"sym": it["sym"], "side": it["side"], "risk_frac": it["risk_frac"]})
        return out

    def _dir_capped(self, sym, book, side) -> bool:
        cap = self.cfg.max_same_side
        n = sum(1 for b in book if b["side"] == side)
        if cap and n >= cap:
            self.skip(sym, "dir_cap", f"{n} {'long' if side > 0 else 'short'} open (cap {cap})")
            return True
        return False

    def _confirm_leverage(self, sym, lev: int, echoed, pr_lev) -> str:
        """After POST /fapi/v1/leverage: the new leverage counts only when the set response AND GET /fapi/v1/symbolConfig
        both equal the requested value (positionRisk can lag a successful change: live 2026-10-22 01:39 KST BNBUSDT,
        set 10x OK, positionRisk 20x, symbolConfig 10x). '' = confirmed, else the skip reason. Fail-safe: a failed
        symbolConfig read (timeout / 5xx / 429 / 418 / backoff / rejected / malformed body) = NOT confirmed — this
        method never raises, so the entry flow (and the other coins of the same bar) is not interrupted."""
        cfg_lev, cfg_err = None, ""
        reads = 0
        while echoed == lev and reads < max(1, self.cfg.lev_confirm_reads):
            if reads:
                self.sleep(self.cfg.lev_confirm_wait_s)
            reads += 1
            try:                                        # a FAILED read is not retried (no hammering on 429/418)
                cfg_lev = self.x("leverage", sym)
            except ExchangeError as e:
                cfg_err = f"symbolConfig failed: {str(e)[:70]}"
                break
            except Exception as e:  # noqa: BLE001  malformed response must not escape into execute()
                log.exception("%s symbolConfig read failed", sym)
                cfg_err = f"symbolConfig failed: {type(e).__name__}"
                break
            if cfg_lev == lev:
                break
        cfg_txt = cfg_err or (f"symbolConfig {cfg_lev}x" if cfg_lev is not None else "symbolConfig not read")
        log.warning("%s leverage %sx: set response %sx, positionRisk %sx, %s (reads %d)", sym, lev, echoed, pr_lev, cfg_txt,
                    reads)
        if echoed == lev and cfg_lev == lev:
            return ""
        return f"read-back {pr_lev}x, {cfg_txt} (set response {echoed}x)"

    @staticmethod
    def _cs(j) -> str:
        """Closing side of a journaled position."""
        return "SELL" if int(j.get("side", 1)) > 0 else "BUY"

    def _size_fresh(self, sym, stop_dist: Decimal, book: list, fixed_lev: int | None = None, side: int = 1):
        """Read EVERYTHING the order depends on right now (exchangeInfo filters, leverage bracket, book, mark price,
        wallet/available) and size from it. Nothing is taken from the startup cache or an earlier pass. Any failed
        read → skip `filter_read_failed`, no order. Returns (Sized, account, ref) or None (skip already recorded)."""
        try:
            rules = SymbolRules.from_exchange_info(self.x("exchange_info"), sym)
            brk = self.x("brackets", sym)
            bk = self.x("book", sym)
            ref, bid = (D(bk["ask"]), D(bk["bid"])) if side > 0 else (D(bk["bid"]), D(bk["ask"]))   # short: sells at the bid
            mark = D(self.x("mark_price", sym)) if rules.pct_up is not None else None
            acct = self.x("account")
        except (ExchangeError, KeyError, ArithmeticError, TypeError, ValueError, AttributeError) as e:
            self.skip(sym, "filter_read_failed", f"{type(e).__name__}: {str(e)[:100]}")
            return None
        self.rules[sym], self.brackets[sym] = rules, brk
        # §8e-2 capital: sizing on C0 + realised PnL since start (= the full wallet when capital_fraction = 1, transfers
        # excluded); margin guard: margin in use + new margin never exceeds strategy equity (incl. unrealised)
        cap = self.strategy_equity(acct["wallet"])
        room = self.strategy_equity(acct.get("equity", acct["wallet"])) - D(acct.get("margin_used", 0))
        sz = size_entry(rules, brk, cap, min(D(acct["available"]), room), ref, stop_dist, side, book, self.cfg.sizing,
                        bid=bid, mark=mark, fixed_lev=fixed_lev)
        if sz.skip:
            self.skip(sym, sz.skip, sz.detail)
            if sz.skip == "margin":
                self.alert("증거금 부족으로 진입 건너뜀 — 잔고/계산 점검 필요", f"{sym} {sz.detail}")
            return None
        return sz, acct, ref

    def enter(self, sym, stop_dist: Decimal, T: int, model_id=None, signal_px=None, side: int = 1, fixed=None,
              bundle_cid=None) -> bool:
        """Entry flow (`_enter`); remembers the signal so a skip on the way is logged with its signal price.
        fixed (bundle_v5): {"qty", "stop_px", "lev"} decided by the strategy's own book — the engine does not size,
        only validates the order against the exchange filters (precheck_order) and executes it with the same
        pre-arm → fill → closePosition stop → manual-mode / direction / backoff machinery as every other entry."""
        self._bundle_signal_id = bundle_cid
        self._sig = (sym, signal_px, model_id or T)
        self._sig_side = side
        try:
            return self._enter(sym, stop_dist, T, model_id=model_id, signal_px=signal_px, side=side, fixed=fixed,
                               bundle_cid=bundle_cid)
        finally:
            self._sig, self._sig_side, self._bundle_signal_id = None, 1, None

    def _size(self, sym, stop_dist, book, side, fixed, fixed_lev=None):
        if fixed is None:
            return self._size_fresh(sym, stop_dist, book, fixed_lev=fixed_lev, side=side)
        return self._size_fixed(sym, fixed, side)

    def _size_fixed(self, sym, fixed: dict, side: int):
        """bundle_v5: quantity / absolute stop / leverage come from the strategy; read the exchange NOW and refuse an
        order the exchange would reject (step, minQty/minNotional, PERCENT_PRICE, stop side, bracket, margin)."""
        try:
            rules = SymbolRules.from_exchange_info(self.x("exchange_info"), sym)
            brk = self.x("brackets", sym)
            bk = self.x("book", sym)
            ref, bid = (D(bk["ask"]), D(bk["bid"])) if side > 0 else (D(bk["bid"]), D(bk["ask"]))
            mark = D(self.x("mark_price", sym)) if rules.pct_up is not None else None
            acct = self.x("account")
        except (ExchangeError, KeyError, ArithmeticError, TypeError, ValueError, AttributeError) as e:
            self.skip(sym, "filter_read_failed", f"{type(e).__name__}: {str(e)[:100]}")
            return None
        self.rules[sym], self.brackets[sym] = rules, brk
        qty = (D(str(fixed["qty"])) // rules.order_step) * rules.order_step
        stop_px = _tick_near(D(str(fixed["stop_px"])), rules.tick_size)   # model stop is tick-rounded in float
        sizing = self.cfg.sizing
        if self._v_daily_guard_active():
            self._check_v_account(acct)
            if self.meta.get("daily_halt"):
                return None
        if _v_exit(fixed):
            quote = fixed["v_quote"]
            ref = D(quote["e"])
            target = D(fixed["h_exit"]["tp_px"])
            if any(px % rules.tick_size for px in (ref, target, D(str(fixed["stop_px"])))):
                self.skip(sym, "tick", "V quote uses obsolete tick size")
                return None
            midpoint = (D(bk["bid"]) + D(bk["ask"])) / 2
            if abs(midpoint - D(quote["info"]["avwap"])) > D(quote["info"]["atr"]):
                self.skip(sym, "out_of_range", "V quote more than one daily ATR from the book")
                return None
            distance = side * (ref - stop_px)
            if distance < D(".012") * ref or side * (target - ref) < D("1.5") * distance:
                self.skip(sym, "outside_protection", "V limit outside the fixed stop and target")
                return None
            budget = D(acct["wallet"]) * D(fixed["v_risk_pct"]) / 100
            qty = (budget / distance // rules.order_step) * rules.order_step
            qty = v_floor_qty(qty, ref, distance, rules.order_step, rules.order_min_qty, rules.min_notional,
                              D(acct["wallet"]), D(str(fixed.get("v_floor_pct", 0))))
            sizing = replace(sizing, price_buffer=0.)  # maker limit has an exact price
        lev = int(fixed["lev"])
        why, detail = precheck_order(rules, brk, qty, ref, lev, stop_px, D(acct["available"]), side, bid=bid, mark=mark,
                                     p=sizing)
        if why:
            self.skip(sym, why, detail)
            return None
        risk = abs(ref - stop_px) * qty
        wallet = D(acct["wallet"])
        planned_pct = float(100 * risk / wallet) if wallet > 0 else 0.0
        return Sized(None, qty=qty, notional=qty * ref, lev=lev, mmr=0.0, stop_px=stop_px, risk_usdt=risk,
                     risk_frac=0.0, risk_pct_used=planned_pct, margin=qty * ref / lev, path="bundle", q0=qty, cap_frac=1.0,
                     cap_label="bundle"), acct, ref

    def _entry_snapshot(self, sym):
        """Entry pre-check snapshot: positions (no holes; sym flat and not in the journal = no averaging) and sym's
        open orders (no entry order; our own leftover stops are cancelled). None = refused (logged / blocked)."""
        pos = self.x("positions", self.cfg.symbols)
        missing = self._snapshot_missing(pos)
        if missing:                                         # any hole: refuse every new entry this tick
            self.skip(sym, "positions_incomplete", f"snapshot missing {','.join(missing)}")
            return None
        amt0 = self._row_amt(pos, sym)
        if amt0 is None or amt0 != 0 or sym in self.st["pos"]:
            log.warning("entry %s refused: position %s (no averaging)", sym, "unknown" if amt0 is None else amt0)
            if self._bundle_signal_id:                      # a bundle signal that was not taken leaves its reason
                self.skip(sym, "position_exists", f"position {'unknown' if amt0 is None else amt0}, journal "
                          f"{'present' if sym in self.st['pos'] else 'none'} (one position per symbol, no averaging)")
            return None
        oo = self.x("open_orders", sym)
        if (self.line is not None or (self._bundle_signal_id or "").startswith("V-")) and any(
                o["client_id"] not in self.meta.get("cleanup_due", {}).get(sym, ()) for o in oo):
            self.skip(sym, "unowned_order")
            return None
        if any(not (o["close_position"] or o["reduce_only"]) for o in oo):
            self.block(MISMATCH, f"{sym} open entry order before entry", "대조 불일치 — 신규 진입 중단")
            return None
        failed = self._clean_reducing(sym, oo)
        if failed or any(it.get("sym") == sym for it in self.st["intents"].values()):
            self.skip(sym, "residual_unconfirmed", "previous order or its cancellation still unresolved")
            return None
        return pos

    def _enter(self, sym, stop_dist: Decimal, T: int, model_id=None, signal_px=None, side: int = 1, fixed=None,
               bundle_cid=None) -> bool:
        if self.line is not None and self.line.owns(sym):
            self.skip(sym, "line_occupied")
            return False
        plan = fixed.get("h_exit") if fixed else None
        if plan is None and (bundle_cid or "").startswith(("B-", "V-")):
            self.skip(sym, "h_exit_scope", "this sleeve needs its exit recipe")
            return False
        v_quote = (fixed or {}).get("v_quote")
        if v_quote is not None or (bundle_cid or "").startswith("V-") or (isinstance(plan, dict) and plan.get("name") == V_EXIT_POLICY):
            try:
                px, pct = D(plan["tp_px"]), D(fixed["v_risk_pct"])
                valid = (plan["name"] == V_EXIT_POLICY and set(plan) == {"name", "tp_px"}
                         and self.v_enabled and px.is_finite() and px > 0 and pct == D(self.strategy.cfg.v_risk_pct)
                         and D(str(fixed.get("v_floor_pct", 0))) == D(str(self.strategy.cfg.v_floor_pct))
                         and v_quote["g"] == 5 and v_quote["sym"] == sym and sym in BUNDLE_SYMBOLS
                         and v_quote["cid"] == bundle_cid and v_quote["sd"] == side
                         and v_quote["i"] == T // 60_000 and v_quote["info"]["confirmed"] < v_quote["i"]
                         and D(v_quote["info"]["atr"]) > 0 and D(v_quote["e"]) > 0
                         and D(v_quote["tp"]) == px and D(v_quote["sl"]) == D(fixed["stop_px"])
                         and (bundle_cid or "").startswith(f"V-{sym}-") and side in (-1, 1)
                         and fixed["lev"] == 5 and self.cfg.entry_mode == "market" and self.cfg.take_profit)
            except (KeyError, TypeError, ArithmeticError, ValueError):
                valid = False
            if not valid:
                self.skip(sym, "h_exit_scope", "V needs an enabled AVWAP GTX quote and its frozen exit recipe")
                return False
            if self.strategy.cfg.v_dedicated_account is not True:
                self.skip(sym, "v_shared_account", "V 전용 계좌 확인 전 선행 손절·GTX 제출 보류")
                return False
            if (v_quote["info"]["confirmed"] <= self.meta.get("v_filled", {}).get(sym, -1)
                    or T // 60_000 <= self.meta.get("v_attempt", {}).get(sym, -1)):
                return False
        elif plan is not None:
            from .strategies.bundle_v5_core import B_EXIT_TERMS, H_EXIT_V2_TERMS, M_EXIT_TERMS, R_EXIT_TERMS
            comp = ("H" if plan == H_EXIT_V2_TERMS else "R" if plan in R_EXIT_TERMS.values()
                    else "M" if plan in M_EXIT_TERMS.values() else "B" if plan in B_EXIT_TERMS.values() else None)
            if (comp is None or side != (-1 if comp in ("M", "B") else 1)
                    or not (bundle_cid or "").startswith(f"{comp}-{sym}-")):
                self.skip(sym, "h_exit_scope", "exit policy requires a recognized recipe and a new H/R long or M/B short")
                return False
        if side < 0 and not self.cfg.enable_short:
            self.skip(sym, "short_disabled", "short entries are off (enable_short=False)")
            return False
        if not self.entries_allowed():
            if self.meta.get("peak_dd") and not self.meta.get("halted") and not self.blocks:
                self.skip(sym, "peak_dd", str(self.meta["peak_dd"]))
            else:
                self.skip(sym, "safety_block", str(self.meta.get("halted") or self.blocks))
            return False
        if self.in_manual(sym):                             # manual mode: no bot entry on this coin
            self.skip(sym, "manual_mode", str(self.meta["manual"][sym].get("why")))
            return False
        if self._pending_postonly(sym):                     # a resting post-only entry on this coin is still working
            self.skip(sym, "entry_pending", "post-only entry order still working")
            return False
        if sym in self.st["unknown"]:                       # TA R4: entries blocked for THIS coin only
            self.skip(sym, UNKNOWN_POS, f"exchange position {self.st['unknown'][sym].get('amt')} not in the state file")
            return False
        if not (stop_dist > 0):
            self.skip(sym, "risk_cap", f"stop distance {stop_dist}")
            return False
        try:
            pos = self._entry_snapshot(sym)
            if pos is None:
                return False
            margin_lag = False
            if (pos.get(sym) or {}).get("margin_type") != "ISOLATED":
                ok, lagged = self._isolated(sym, self.cfg.margin_confirm_reads)
                if not ok:
                    self.skip(sym, "margin_mode", self.blocks[f"{MARGIN}:{sym}"])
                    return False
                # the change and its read-back (symbolConfig waits while positionRisk lags) took time: take the
                # snapshot again, so a position or order placed meanwhile (e.g. by hand) is seen before any leverage call
                pos = self._entry_snapshot(sym)
                if pos is None:
                    return False
                # positionRisk lagged right after the change and still reads the old CROSSED
                margin_lag = lagged and (pos.get(sym) or {}).get("margin_type") == "CROSSED"
        except ExchangeError as e:
            log.error("entry %s pre-check failed: %s", sym, e)
            return False
        book = self._open_book(pos)
        if len(book) >= self.cfg.max_positions:             # ptp-short: gate order max_positions -> dir_cap -> risk caps -> margin
            self.skip(sym, "max_positions", f"{len(book)} open")
            return False
        if self._dir_capped(sym, book, side):
            return False
        got = self._size(sym, stop_dist, book, side, fixed)
        if got is None:
            return False
        sz, acct, ref = got
        if self.line is not None and not self.line.allows_bundle(sym, side, sz, acct, pos):
            self.skip(sym, "line_reserved", "account risk, margin or slot reserved by an open trade")
            return False
        # leverage set + read-back; the same fresh positions read is the FINAL gate right before the order:
        # no averaging, ISOLATED, max positions, total open risk ≤ 2.5% (TA: enforced at order placement)
        try:
            row = pos.get(sym) if isinstance(pos, dict) else None
            lev_now = row.get("leverage") if isinstance(row, dict) else None
            if v_quote:
                v_flat_ms = self.now_ms()
            if lev_now is None:
                err, pos = f"{sym} missing from positions", None
            elif lev_now != sz.lev:                         # skip the call when already set (entry latency)
                echoed = self.x("set_leverage", sym, sz.lev)
                pos = self.x("positions", self.cfg.symbols)
                err = self._entry_reread(sym, pos, sz.lev, echoed, after_set=True)
            else:
                pos = self.x("positions", self.cfg.symbols)
                err = self._entry_reread(sym, pos, sz.lev, None, after_set=False)
        except ExchangeError as e:
            err, pos = str(e)[:80], None
        if err:
            reason = "positions_incomplete" if str(err).startswith("snapshot missing") else "leverage"
            self.skip(sym, reason, f"set {sz.lev}x failed: {err}" if reason == "leverage" else err)
            if reason == "leverage":
                self.alert(f"레버리지 {sz.lev}x 설정 실패 — 진입 건너뜀", f"{sym} {err}")
            return False
        book = self._open_book(pos) if pos else []
        placed = self._row_amt(pos, sym) if pos else None
        row = pos.get(sym) if isinstance(pos, dict) else None
        if pos is None or placed is None or placed != 0 or not isinstance(row, dict):
            log.warning("entry %s refused at placement: position %s", sym, "unknown" if placed is None else placed)
            return False
        mt = row.get("margin_type")
        if mt != "ISOLATED":
            # margin_lag: positionRisk has read the old CROSSED ever since this entry's own confirmed change, so ONE
            # symbolConfig read (no wait: nothing may go stale before the order) can confirm it. Any other read is a
            # real change (e.g. by hand) or a bad row: refuse as before. Skip this entry only (no global block).
            reason = (self._confirm_isolated(sym, mt, 1) if margin_lag and mt == "CROSSED"
                      else f"read-back {mt}")
            if reason:
                self.skip(sym, "margin_mode", reason)
                return False
        if len(book) >= self.cfg.max_positions:
            self.skip(sym, "max_positions", f"{len(book)} open")
            return False
        if self._dir_capped(sym, book, side):
            return False
        # SECOND PASS right before the order: price, ATR-based stop distance (as passed in), wallet, available balance,
        # exchangeInfo and brackets are read again and qty / minNotional / margin / bracket are recomputed with the
        # CONFIRMED leverage; nothing computed before the leverage call is reused.
        got = self._size(sym, stop_dist, book, side, fixed, fixed_lev=sz.lev)
        if got is None:
            return False
        sz, acct, ref = got
        if self.line is not None and not self.line.allows_bundle(sym, side, sz, acct, pos):
            self.skip(sym, "line_reserved", "final order exceeds shared account risk, margin or slots")
            return False
        if sum(b["risk_frac"] for b in book) + sz.risk_frac > sz.cap_frac + 1e-12:
            self.skip(sym, sz.cap_label, f"open {sum(b['risk_frac'] for b in book):.4%} + {sz.risk_frac:.4%}")
            return False
        cid = self.cid(sym, T)
        if v_quote:
            cid += "v"
        intent = {"sym": sym, "cid": cid, "T": T, "side": side, "model_id": model_id if model_id is not None else T,
                  "signal_px": str(signal_px) if signal_px is not None else None, "stop_dist": str(stop_dist), "ref": str(ref), "qty": str(sz.qty),
                  "lev": sz.lev, "mmr": sz.mmr, "risk_frac": sz.risk_frac, "risk_pct_used": sz.risk_pct_used,
                  "wallet": str(acct["wallet"]), "path": sz.path, "q0": str(sz.q0), "loss_frac": sz.loss_frac}
        if fixed is not None:
            intent["stop_abs"] = str(sz.stop_px)            # bundle_v5: absolute model stop, not fill − distance
            intent["bundle_cid"] = bundle_cid
            if plan is not None:
                intent["h_exit"] = dict(plan)
        # PRE-ARM: a reduceOnly STOP_MARKET for the planned qty is live on the exchange BEFORE the entry is sent, so
        # there is no instant between fill and stop without exchange-side protection (closePosition stops cannot be
        # placed without a position: -4509). Not confirmed → no entry.
        if v_quote:
            intent["v_quote"] = v_quote
            intent["v_flat_ms"] = v_flat_ms
            self.meta.setdefault("v_attempt", {})[sym] = T // 60_000
            self.st["intents"][cid] = intent
            self.save()  # ownership of the pre-arm survives a crash before the GTX exists
        pre = self._prearm(sym, sz.stop_px, sz.qty, cid, side)
        if pre is None:
            if v_quote:
                self._postonly_abandon(sym, cid, intent, "stop_prearm", "V pre-arm not confirmed")
                return False
            self.skip(sym, "stop_prearm", f"protective stop {sz.stop_px} not confirmed → entry not sent")
            return False
        intent["prearm"] = pre["id"]
        intent.update(prearm_ms=self.now_ms(), order_ms=self.now_ms(),       # live log only (sent right after the save)
                      open_risk_after=sum(b["risk_frac"] for b in book) + sz.risk_frac,
                      same_side_open=sum(1 for b in book if b["side"] == side))
        self.st["intents"][cid] = intent
        self.save()                                         # journal the intent BEFORE sending
        if v_quote or self.cfg.entry_mode == "postonly_timeout":
            return self._postonly_start(sym, side, sz, cid, intent, pre)
        try:
            o = self.submit_market(sym, "BUY" if side > 0 else "SELL", sz.qty, cid, reduce_only=False)
        except OrderRejected as e:                          # DEFINITIVE rejection: nothing was opened → undo everything
            self._bundle_order_event("order_rejected", intent, reason="entry_rejected")
            self.st["intents"].pop(cid, None)
            self.save()
            self._cancel_quiet(sym, pre)                    # pre-armed stop must not outlive the rejected entry
            self.skip(sym, "entry_rejected", f"{sz.qty} @ {ref}: {str(e)[:120]}")
            self.alert("진입 주문 거절 — 선행 손절 취소, 포지션·기록 없음", f"{sym} {sz.qty}: {str(e)[:100]}")
            return False
        except ExchangeError as e:
            self._bundle_order_event("order_unknown", intent, reason=type(e).__name__)
            if bundle_cid:
                self.block(UNKNOWN_ORDER, cid)
            self.alert("진입 주문 결과 불명", f"{cid} {sz.qty} {sym}: {str(e)[:100]} · 선행 손절 유지 · 대조 루프가 정리")
            return False
        if bundle_cid:
            if o is None:
                self._hold_order(intent, "order_not_found")
                return False
            if o.get("client_id") != cid or (o.get("status") == "FILLED" and not o.get("executed_qty")):
                self._hold_order(intent, "order_response_inconsistent")
                return False
            if o.get("status") not in TERMINAL_ORDER:
                self._bundle_order_event("order_ack", intent, exchange_status=o.get("status"))
                self._hold_order(intent, "order_not_terminal")
                return False
        if o is None or o["executed_qty"] <= 0:
            self._bundle_order_event("no_fill_observed", intent, reason=o.get("status") if o else "not_found")
            self.st["intents"].pop(cid, None)
            self.save()
            self._cancel_quiet(sym, pre)
            return False
        j = self._journal_entry(sym, intent, o)
        self.st["intents"].pop(cid, None)
        self.save()
        up = self._upgrade_stop(sym, j, pre)                # closePosition at the fill-based stop, THEN cancel pre-arm
        try:                                                 # late fills after a partial: exchange qty is the truth
            amt = self.x("positions", self.cfg.symbols)[sym]["amt"]
            if amt != 0 and abs(amt) != D(j["qty"]):
                j["qty"] = j["entry_qty"] = str(abs(amt))
                self.save()
        except ExchangeError:
            pass
        if up == "rejected":                                # filled, exchange stop rejected → flatten NOW, never hold it
            self.alert("진입 체결 후 손절 거절 — 전량 청산", f"{sym} {j['qty']} · 손절 {j['stop_px']} 거절/즉시발동 → reduceOnly 전량 청산")
            if not self.close(sym, "stop_rejected_after_fill"):
                log.error("%s flatten after rejected stop not complete — close() keeps retrying via reconcile", sym)
            return False
        if up != "ok":                                      # pre-arm kept: it must be CONFIRMED live, else protect/flatten
            amt_s = int(j.get("side", 1)) * D(j["qty"])     # SIGNED: find_stop/ensure_stop take the closing side from the sign
            try:
                shielded = self.find_stop(amt_s, self.x("open_orders", sym)) is not None
            except ExchangeError:
                shielded = False                            # verification unknown → NOT confirmed: bounded round below
            if not shielded:
                # BOUNDED: closePosition attempts (stop_attempts × stop_retry_delay_s) → pre-arm verification → ONE more
                # bounded round (protect/ensure_stop: stop_attempts × stop_retry_delay_s). Still no confirmed stop → flatten
                # this position in full + 🚨 (never wait for the api_dead_s flatten-all).
                if not self.protect(sym, amt_s, D(j["stop_px"]), j["cid"]):
                    cur = self.st["pos"].get(sym)
                    if cur is not None and not cur.get("closing"):
                        self.alert("진입 후 손절 미확인(재시도 한도 초과) — 전량 청산",
                                   f"{sym} {j['qty']} · 손절 {j['stop_px']} · 시도 {self.cfg.stop_attempts}회×2라운드, "
                                   f"간격 {self.cfg.stop_retry_delay_s:g}s")
                        self.close(sym, "stop_unconfirmed")
                return False
        # partial fill: the unfilled rest is NOT chased; a filled part below min notional is closed at once (no dust)
        if D(j["qty"]) * D(j["entry_px"]) < self.rules[sym].min_notional:
            self.notify(f"⚪ {sym} 부분 체결 {j['qty']} (최소 주문금액 미만) → 즉시 정리")
            self.close(sym, "dust_entry")
            return False
        part = f" (부분 체결 {o['executed_qty']}/{sz.qty}, 나머지 취소·추격 안 함)" if o["executed_qty"] < sz.qty else ""
        if sz.path == "qty_floor":
            fl = (f"qty_floor {sym}: q0 {sz.q0} < 거래소 최소 → 최소수량 {sz.qty} · 손절+수수료+슬리피지 위험 "
                  f"{sz.loss_frac:.2%} (지갑 대비, 한도 {self.cfg.sizing.min_order_loss_cap:.0%})")
            log.info(fl)
            part += f"\n⚠️ {fl}"
            fm = self.meta.setdefault("floor_log", [])
            fm.append([self.now_ms(), sym])
            del fm[:-200]
            self.save()
        # display only: ACTUAL risk = loss to the stop incl. fees/slippage (sizing.py loss model) ÷ wallet at entry.
        # Any failure → the configured label + one warning; the display never stops or delays the trade flow.
        try:
            qf, pf, wf = D(j["qty"]), D(j["entry_px"]), D(j["wallet_at_entry"])
            if not wf > 0:
                raise ValueError(f"wallet_at_entry {wf}")
            loss = side * (pf - D(j["stop_px"])) * qf + qf * pf * (2 * TAKER_FEE + D(self.cfg.sizing.entry_slippage)
                                                             + D(self.cfg.sizing.stop_slippage))
            act = f"{loss / wf * 100:.2f}"
        except Exception as e:  # noqa: BLE001  display only: must never stop or delay the entry
            act = f"{sz.risk_pct_used}"
            log.warning("entry alert %s: actual risk display failed (%r) → configured %s%%", sym, e, act)
        if self.cfg.take_profit:
            self._place_tps(sym, j)
        tp = j.get("tp") or {}
        if tp.get("tp1"):
            rest = (f" · TP2 {tp['tp2']} ({tp['q2']})" if tp.get("tp2")
                    else " · 이후 추적 손절" if D(tp.get("q2") or "0") > 0 else " · 전량")
            part += f"\n익절 TP1 {tp['tp1']} ({tp['q1']}){rest}"
        self.notify(f"🟢 진입 {sym} {'롱' if side > 0 else '숏'} · 수량 {j['qty']} · 체결가 {j['entry_px']}{part}\n"
                     f"손절 {j['stop_px']} · {sz.lev}x · 위험 {D(j['risk_usdt']):.4f} USDT ({act}%)",
                     kind="entry", event_ms=intent.get("model_id") or intent.get("T"))
        log.info("entered %s " + ("long" if side > 0 else "short") + " qty %s fill %s stop %s lev %sx risk %s USDT (%s%%)", sym, j["qty"], j["entry_px"], j["stop_px"],
                 sz.lev, f"{D(j['risk_usdt']):.4f}", sz.risk_pct_used)
        self._slippage_monitor(sym, j, intent)
        return True

    def _slippage_monitor(self, sym, j, intent):
        """§8d: mean entry slippage of the first 30 entries worse than the model assumption by > 10 bp → alert only."""
        sp = intent.get("signal_px")
        if not sp:
            return
        bp = float((D(j["entry_px"]) / D(sp) - 1) * 10000) * (1 if int(j.get("side", 1)) > 0 else -1)   # worse = positive
        j["slip_bp"] = round(bp, 2)
        sl = self.meta.setdefault("slip_bp", [])
        if len(sl) < self.cfg.slip_review_n:
            sl.append(bp)
            if len(sl) == self.cfg.slip_review_n:
                mean = sum(sl) / len(sl)
                if mean - self.cfg.slip_assumed_bp > self.cfg.slip_alert_bp:
                    self.alert("진입 슬리피지 가정보다 나쁨 (자동 정지 아님)",
                               f"첫 {len(sl)}건 평균 {mean:.1f}bp vs 가정 {self.cfg.slip_assumed_bp}bp (+{self.cfg.slip_alert_bp}bp 초과)")
                else:
                    self.notify(f"ℹ️ 첫 {len(sl)}건 진입 슬리피지 평균 {mean:.1f}bp (가정 {self.cfg.slip_assumed_bp}bp)")
        self.save()

    def _journal_entry(self, sym, intent, o) -> dict:
        sd = D(intent["stop_dist"])
        fill = o["avg_price"] if o["avg_price"] > 0 else D(intent["ref"])
        qty = o["executed_qty"]
        side = int(intent.get("side", 1))
        stp = stop_price(self.rules[sym], fill, side, sd)    # re-placed from the FILL at the same distance (TA)
        if intent.get("stop_abs"):                           # bundle_v5: the model's absolute stop price
            stp = D(intent["stop_abs"])
        j = {"cid": intent["cid"], "side": side, "qty": str(qty), "entry_qty": str(qty), "entry_px": str(fill), "stop_px": str(stp),
             "stop_dist": str(sd), "risk_usdt": str(abs(fill - stp) * qty), "risk_frac": intent["risk_frac"],
             "lev": intent["lev"], "mmr": intent["mmr"], "model_entry_open": intent.get("model_id", intent["T"]), "opened_ms": self.now_ms(),
             "entry_order_id": o["id"], "entry_ref": intent["ref"], "wallet_at_entry": intent["wallet"],
             "planned_qty": intent["qty"], "stop_seq": 0, "exit_seq": 0}
        j.update({k: intent.get(k) for k in LOG_INTENT_KEYS},                 # live log only: copied at entry
                 signal_ms=intent.get("model_id", intent["T"]), entry_fill_ms=o.get("update_time") or None)
        if (self.line is not None or self.meta.get("v_ever_enabled") or _v_exit(intent)) and intent.get("bundle_cid"):
            j["bundle_cid"] = intent["bundle_cid"]
        if "h_exit" in intent:
            j["h_exit"] = dict(intent["h_exit"])
            j["stop_px_entry"] = str(stp)  # a delayed entry recovery can adopt TPs after the first trail update
        if intent.get("v_quote"):
            first_ms = intent["v_fill_ms"]
            j.update(v_quote=intent["v_quote"], v_flat_ms=intent.get("v_flat_ms", intent["order_ms"]),
                     v_flat_trade_id=intent.get("v_flat_trade_id"), stop_seq=int(intent.get("stop_seq", 0)),
                     entry_mode="postonly", opened_ms=first_ms,
                     entry_fill_ms=first_ms, model_entry_open=first_ms // 60_000 * 60_000)
            if intent.get("v_mixed"):
                j["v_mixed"] = True
            filled = self.meta.setdefault("v_filled", {})
            filled[sym] = max(intent["v_quote"]["info"]["confirmed"], filled.get(sym, -1))
        self.st["pos"][sym] = j
        self.save()
        self._bundle_order_event("fill", intent, fill_qty=j["entry_qty"], price=j["entry_px"])
        return j

    def _wait_order(self, sym, cid):
        last = None
        for _ in range(self.cfg.query_retries):
            self.sleep(self.cfg.query_delay_s)
            try:
                return self.x("get_order", sym, cid)
            except ExchangeError as e:                      # a failed status QUERY never proves the ORDER was rejected:
                last = e                                    # only -2013 (→ None) is definitive; anything else = unknown
        raise ExchangeUnavailable(f"order {cid} status unknown") from last

    # Binance error-code docs: -1006 "… Execution status unknown." The market order may have executed, so it is resolved
    # by client id like a lost response. Only here: other endpoints keep it a rejection, so a stop placement stays on the
    # bounded rejected → flatten path instead of an endless "unavailable" retry (Codex review 2026-11-17).
    UNKNOWN_OUTCOME_CODES = (-1006,)

    def submit_market(self, sym, side, qty, cid, reduce_only) -> dict | None:
        """Idempotent market order: reuse an existing id (restart replay); unknown outcome → query, never double-send."""
        existing = self.x("get_order", sym, cid)
        if existing is not None:
            return existing
        try:
            if not reduce_only:
                self._bundle_order_event("submit_attempt", self.st["intents"].get(cid), order_id=cid, mode="market")
            return self.x("market", sym, side, qty, cid, reduce_only)
        except (ExchangeUnavailable, OrderRejected) as e:
            if isinstance(e, OrderRejected) and e.code not in self.UNKNOWN_OUTCOME_CODES:
                raise                                       # definitive rejection (WouldTrigger included)
            log.warning("order %s outcome unknown → query before any retry", cid)
            try:
                found = self._wait_order(sym, cid)
            except ExchangeUnavailable:
                self.block(UNKNOWN_ORDER, cid, "주문 상태 확인 불가 — 신규 진입 중단")
                raise
            if found is None and not reduce_only and not (self.st["intents"].get(cid) or {}).get("bundle_cid"):
                self.skip(sym, "order_absent", f"{cid} confirmed absent → NOT re-sent")
            return found

    # ───────────────────────── stops ─────────────────────────
    @staticmethod
    def find_stop(amt: Decimal, orders) -> dict | None:
        """Exchange stop that fully protects `amt`: STOP_MARKET closePosition, or reduceOnly with qty ≥ |amt|."""
        cs = "SELL" if amt > 0 else "BUY"
        ok = [o for o in orders if o["side"] == cs and (o["type"] or "").startswith("STOP")
              and (o["close_position"] or (o["reduce_only"] and D(o.get("qty") or 0) >= abs(amt)))]
        ok.sort(key=lambda o: not o["close_position"])       # closePosition preferred
        return ok[0] if ok else None

    def _is_orphan_prearm(self, o) -> bool:
        """Bot pre-arm reduceOnly stop (`<cid>p`) whose entry intent no longer exists (rejected / resolved) and that is not a journaled position's stop."""
        cid = str(o.get("client_id") or "")
        return (cid.startswith(self.cfg.cid_prefix) and cid.endswith("p") and bool(o.get("reduce_only"))
                and not o.get("close_position") and cid[:-1] not in self.st["intents"])

    def _cancel_quiet(self, sym, o):
        try:
            return self.x("cancel", sym, o)
        except ExchangeError as e:
            log.error("%s cancel %s failed (reconcile retries): %s", sym, o.get("client_id"), e)

    def _prearm(self, sym, stop_px, qty, cid, side: int = 1) -> dict | None:
        if sym not in self._static_symbols or self.v_enabled:
            self.meta.setdefault("cleanup_due", {})[sym] = [f"{cid}p"]
            self.save()                                     # crash before the entry intent: still inspect this symbol
        try:
            return self.x("stop", sym, "SELL" if side > 0 else "BUY", stop_px, f"{cid}p", qty=qty)
        except WouldTrigger:
            return None
        except ExchangeError as e:
            log.error("%s pre-arm stop failed: %s → read-back", sym, e)
        try:
            return next((o for o in self.x("open_orders", sym) if o["client_id"] == f"{cid}p"), None)
        except ExchangeError:
            return None                                     # unknown: no entry; reconcile cancels it when flat

    def _upgrade_stop(self, sym, j, pre):
        """After the fill: closePosition stop at the fill-based price; the pre-arm is cancelled only once the new stop
        is confirmed (new before old). If it cannot be placed the pre-arm (qty ≥ filled) stays as the stop."""
        amt = D(j["qty"])
        rejected = False
        for attempt in range(self.cfg.stop_attempts):
            seq = int(j.get("stop_seq", 0))
            j["stop_seq"] = seq + 1
            self.save()
            try:
                self.x("stop", sym, self._cs(j), D(j["stop_px"]), f"{j['cid']}s{seq}")
            except WouldTrigger:
                rejected = True
                break
            except OrderRejected as e:
                rejected = True
                log.error("%s closePosition stop attempt %d rejected: %s", sym, attempt + 1, e)
            except ExchangeError as e:
                log.error("%s closePosition stop attempt %d: %s", sym, attempt + 1, e)
            try:
                oo = self.x("open_orders", sym)
                if j.get("v_quote"):
                    oo = [o for o in oo if o["client_id"] in self._bundle_order_ids(sym)]
                side_amt = amt if int(j.get("side", 1)) > 0 else -amt
                cp = self.find_stop(side_amt, [o for o in oo if o["close_position"]])
                if cp:
                    j["stop_px"] = str(cp["stop_price"])
                    j.update(stop_confirmed_ms=self.now_ms(), stop_px_entry=j["stop_px"])   # live log only
                    self._cancel_quiet(sym, pre)
                    self.save()
                    return "ok"
            except ExchangeError:
                pass
            if attempt + 1 < self.cfg.stop_attempts:
                self.sleep(self.cfg.stop_retry_delay_s)
        if rejected:                                        # exchange stop DEFINITIVELY rejected: caller flattens (🚨)
            return "rejected"
        log.warning("%s keeps the pre-armed reduceOnly stop %s", sym, pre["stop_price"])
        j["stop_px"] = str(pre["stop_price"])
        j.update(stop_confirmed_ms=j.get("prearm_ms"), stop_px_entry=j["stop_px"])       # live log only
        self.save()
        self._dirty = True                                  # reconcile re-verifies (qty ≥ position) right away
        return "kept"

    # ───────────────────────── take profit / breakeven (qrmtf) ─────────────────────────
    def _tp_levels(self, sym, j):
        s, rules = int(j.get("side", 1)), self.rules[sym]
        if _v_exit(j):
            return _tick_near(D(j["h_exit"]["tp_px"]), rules.tick_size), D(j["qty"]), None, Decimal(0)
        e = D(j["entry_px"])
        r = abs(e - D(j.get("stop_px_entry") or j["stop_px"]))
        rnd = "up" if s > 0 else "down"                           # TP never closer than k·R
        qty = D(j["qty"])
        plan = j.get("h_exit", {})
        q1 = rules.floor_qty(qty * D(str(plan.get("tp1_frac", self.cfg.tp1_frac))))
        if q1 < rules.order_min_qty or q1 >= qty or (qty - q1) < rules.order_min_qty:
            # cannot split → TP2 only for the whole qty; bundle_v5: TP1 for the whole qty (never a position without a TP)
            q1 = qty if self.cfg.tp_whole_if_unsplit else Decimal(0)
        q2 = qty - q1
        tp2_r = plan.get("tp2_r", self.cfg.tp2_r)

        def level(k):                                             # a short's far target is never under one tick
            px = rules.price(e + s * r * D(str(k)), rnd)
            return max(px, rules.tick_size) if s < 0 else px
        return (level(plan.get("tp1_r", self.cfg.tp1_r)), q1, level(tp2_r) if tp2_r and q2 > 0 else None, q2)

    @staticmethod
    def _tp_cid(j, leg, revision=None):
        rev = (j.get("tp_revisions", {}).get(leg, {}).get("rev", 0) if revision is None else revision)
        return f"{j['cid']}{leg}" + (f"r{rev}" if rev else "")

    def _tp_status(self, sym, j, cid):
        if not _v_exit(j):
            return self.x("algo_order", sym, cid)
        order = self.x("get_order", sym, cid)
        if order and order.get("executed_qty") is None:
            if order.get("client_id") != cid or order.get("id") in (None, "", "None"):
                raise ExchangeError("V TP identity unconfirmed")
            rows = self._dedupe_trade_ids(self._journal_trades(sym, j))
            fills = [r for r in rows if str(r["order_id"]) == str(order["id"])]
            qty = sum((r["qty"] for r in fills), D(0))
            if (any(not self._fill_id(r) or r["side"] != self._cs(j) for r in fills)
                    or (not qty and order["status"] in ("FILLED", "PARTIALLY_FILLED"))):
                raise ExchangeError("V TP fills unconfirmed")
            order = dict(order, executed_qty=qty)
        return order

    def _place_tp(self, sym, j, which, px, qty, *, allow_market=True) -> bool:
        """reduceOnly TAKE_PROFIT_MARKET. Price already beyond it → reduceOnly market for that qty. TP1 and TP2 trigger
        on the last price (CONTRACT_PRICE, TA 2026-11-02: last-price klines reached 2R without a mark-price TP2 fill);
        every stop stays on MARK_PRICE. A live TP placed on MARK_PRICE before this change is left as-is (re-placed only
        when missing, by client id, so never duplicated)."""
        if which in j.get("tp_market_cids", {}):
            return False                                    # a through-price MARKET already sent; reconcile its id
        if _v_exit(j):
            try:
                self.x("limit_gtc", sym, self._cs(j), qty, px, self._tp_cid(j, which), reduce_only=True)
                return True
            except ExchangeError as e:
                log.error("%s V limit TP placement unresolved (%s), reconciling the journalled ID", sym, e)
                return False
        try:
            self.x("take_profit", sym, self._cs(j), px, self._tp_cid(j, which), qty, working_type="CONTRACT_PRICE")
            return True
        except WouldTrigger:
            if not allow_market:
                return False
            seq = int(j.get("exit_seq", 0))
            j["exit_seq"] = seq + 1
            market_cid = f"{j['cid']}x{seq}"
            j.setdefault("tp_market_cids", {})[which] = market_cid
            j.setdefault("tp_market_check", {})[which] = {"sent_ms": self.now_ms()}
            self.save()                                     # remember the one market fallback for this TP across restarts
            try:
                # This cid is allocated and saved exactly once. A subsequent lookup is read-only,
                # so even an accepted order with a lost response cannot sell the remainder twice.
                self.x("market", sym, self._cs(j), qty, market_cid, reduce_only=True)
            except OrderRejected as e:
                if e.code not in (*self.UNKNOWN_OUTCOME_CODES, -4116):
                    j["tp_market_cids"].pop(which, None)     # only the original POST can prove a rejection
                    self.save()
                log.error("%s %s market rejected (%s): %s", sym, which, market_cid, e)
            except ExchangeError as e:
                log.error("%s %s market status unresolved (%s): %s", sym, which, market_cid, e)
            self._dirty = True
            return False
        except ExchangeError as e:
            log.error("%s %s placement failed (reconcile retries): %s", sym, which, e)
            return False

    def _place_tps(self, sym, j):
        try:
            tp1, q1, tp2, q2 = self._tp_levels(sym, j)
        except Exception as e:  # noqa: BLE001  TPs are profit-taking only; the stop protects
            log.error("%s TP levels failed: %r", sym, e)
            return
        j["tp"] = {"tp1": str(tp1) if q1 > 0 else None, "q1": str(q1), "tp2": str(tp2) if tp2 else None, "q2": str(q2)}
        j["tp1_done"] = q1 <= 0                                    # E, cannot split: no TP at all, the trailing SL exits
        self.save()
        ok = self._place_tp(sym, j, "t1", tp1, q1) if q1 > 0 else None   # True: TP1 live on the exchange
        if tp2:
            self._place_tp(sym, j, "t2", tp2, q2)
        return ok

    def _whole_tp_reason(self, sym, j):
        """Flat at reconcile with a whole-qty TP1 still pending (bundle_v5 cannot-split) and no recorded reason: without a
        stream fill the close would default to stop_loss → the TP1 order status decides (read failure: unchanged)."""
        tp = j.get("tp") or {}
        if j.get("close_reason") or j.get("exit_fill") or j.get("tp1_done") or not tp.get("tp1") or D(tp.get("q2") or "0") > 0:
            return
        try:
            mcid = j.get("tp_market_cids", {}).get("t1")
            st = self.x("get_order", sym, mcid) if mcid else self._tp_status(sym, j, self._tp_cid(j, "t1"))
        except ExchangeError as e:
            log.error("%s whole TP1 status unreadable (%s) → reason from the exit legs", sym, e)
            return
        prior = D(j.get("tp_revisions", {}).get("t1", {}).get("filled", 0)) if _v_exit(j) else Decimal(0)
        if st and prior + st["executed_qty"] >= D(tp.get("q1") or "0") > 0:
            j.update(exit_fill="take_profit", tp1_done=True)
            self.save()

    def _tp1_lag(self, j, amt, ext) -> bool:
        """Our TP1 fired but the exchange still shows it open / NEW (no stream, status lags the fill; Codex review
        2026-11-23): the decrease is exactly TP1's qty, only closing-side fills, none worse than the TP1 price by more
        than 10 % of the entry → TP1 distance, the last one ≤ 2 min old → not a manual trade (yet). Past 2 min the normal
        manual-trade check decides."""
        tp = j.get("tp") or {}
        if not tp.get("tp1") or j.get("tp1_done"):
            return False
        q1, px1, s = D(tp.get("q1") or "0"), D(tp["tp1"]), 1 if int(j.get("side", 1)) > 0 else -1
        if q1 <= 0 or D(j["qty"]) - abs(amt) != q1 or any(f.get("side") != self._cs(j) for f in ext):
            return False
        if sum((D(f["qty"]) for f in ext), Decimal(0)) != q1:
            return False
        lim = px1 - s * abs(px1 - D(j["entry_px"])) * Decimal("0.1")   # a near-entry manual close is never TP1
        if any(s * (D(f["price"]) - lim) < 0 for f in ext):
            return False
        return self.now_ms() - max(int(f.get("time") or 0) for f in ext) <= 120_000

    def _adopt_tps(self, sym, j):
        """A journaled position without TPs while take_profit is on (opened before TP was switched on, user 2026-11-23:
        every position gets a TP) → the same levels as a new entry (entry_px / stop_px_entry, current qty), once."""
        ok = self._place_tps(sym, j)
        tp = j.get("tp") or {}
        if tp.get("tp1") and ok:
            rest = "전량" if D(tp.get("q2") or "0") <= 0 else "체결되면 남은 수량 손절을 본절로"
            self.notify(f"🎯 {sym} 익절 주문 추가 · TP1 {tp['tp1']} ({tp['q1']}) · {rest}", kind="exit")
            log.info("%s TP adopted: %s", sym, tp)
        elif tp.get("tp1"):                                  # already through → market (booked by reconcile) or
            log.error("%s adopted TP1 %s (%s) not live (market / rejected) → reconcile follows up", sym, tp["tp1"], tp["q1"])

    def _manage_tps(self, sym, j, amt, orders, mk):
        """Every reconcile: missing TP orders re-placed; after TP1 the stop is moved to breakeven (new first)."""
        tp, cids = j["tp"], {o["client_id"] for o in orders}
        for leg, key, qkey in (("t1", "tp1", "q1"), ("t2", "tp2", "q2")):
            cid = self._tp_cid(j, leg)
            if leg == "t2" and not j.get("h_exit", {}).get("tp2_r", self.cfg.tp2_r):
                # Some legacy journals cleared TP2 on the cancel ACK while it remained on the exchange.
                old = next((o for o in orders if o["client_id"] == cid and self._is_own_reducing(o)
                            and o["type"] == "TAKE_PROFIT_MARKET"), None)
                if old:
                    self._cancel_quiet(sym, old)             # clearing waits for a fresh snapshot without it
                elif tp.get(key):
                    tp[key] = None
                    self.save()
                continue
            if not tp.get(key) or j.get(key + "_done"):
                continue
            prior = D(j.get("tp_revisions", {}).get(leg, {}).get("filled", "0"))
            qty = min(abs(amt), D(tp[qkey]) - prior)
            if cid in cids:
                order = next(o for o in orders if o["client_id"] == cid)
                if _v_exit(j):
                    filled = D(order.get("executed_qty") or 0)
                    if (self._is_own_reducing(order) and (order["type"] != "LIMIT" or order["side"] != self._cs(j)
                            or D(order.get("price") or 0) != D(tp[key])
                            or D(order.get("qty") or 0) - filled != min(abs(amt), D(tp[qkey]) - prior - filled))):
                        self._cancel_quiet(sym, order)
                elif (self._is_own_reducing(order) and order["type"] == "TAKE_PROFIT_MARKET"
                        and (D(order["stop_price"]) != D(tp[key]) or D(order.get("qty") or 0) != qty
                             or order["side"] != self._cs(j))):
                    self._cancel_quiet(sym, order)            # never replace until found absent in a fresh snapshot
                continue
            if leg in j.get("tp_market_cids", {}):
                continue                                    # _exit_fills reconciles the durable market client id
            try:
                status = self._tp_status(sym, j, cid)
                # Legacy exits can restore an untriggered TP using the same conditional ID when two open
                # snapshots omit it but the history still says NEW. Never promote that conflict to a MARKET.
                conflict = bool(status and status.get("status") == "NEW" and not status["executed_qty"]
                                and j.get("path") != "bundle")
                if conflict and any(o["client_id"] == cid for o in self.x("open_orders", sym)):
                    continue
                expired_child = bool(status and status.get("status") == "FINISHED"
                                     and status.get("order_id") not in (None, "", "0", 0)
                                     and status.get("order_status") in ("EXPIRED", "EXPIRED_IN_MATCH")
                                     and status.get("executed_qty") == 0)
                if status is not None and not (conflict or expired_child) and (
                        status["executed_qty"] or status.get("status") not in self.STOP_GONE):
                    continue                                # open-order list and the position may both lag a trigger
                positions = self.x("positions", self.cfg.symbols)
                fresh = self._row_amt(positions, sym)
            except ExchangeError:
                continue                                    # unreadable is not proof that a TP can be replaced
            if fresh != amt:
                self._dirty = True
                return
            if expired_child or (_v_exit(j) and status and status["status"] in TERMINAL_ORDER):
                if not j.get("pos_entry") or D((positions.get(sym) or {}).get("entry") or 0) != D(j["pos_entry"]):
                    return                                  # position was reopened or its identity cannot be confirmed
                revisions = j.setdefault("tp_revisions", {})
                revisions[leg] = {"rev": revisions.get(leg, {}).get("rev", 0) + 1, "filled": str(prior)}
                self.save()                                 # the consumed conditional ID belongs to the expired child
            self._place_tp(sym, j, leg, D(tp[key]), qty, allow_market=not conflict)
        if j.get("tp1_done") and tp.get("tp1") and not j.get("be_done") and not _v_exit(j):
            self._move_stop_be(sym, j, amt, orders, mk)

    def _exit_fills(self, sym, j, amt, orders):
        """Fill detection from the exchange order status, not from position-qty diffs (TA 2026-10-30): our SL / BE stop /
        TP1 / TP2 missing from `orders` is looked up (algo status → resulting order executedQty). `amt` / `orders` may
        predate a fire (testnet: it fires between the position read and the open-orders read), so after a fill both
        are read again. Returns (amt, orders, filled kinds) | None (nothing missing, or status unreadable → legacy
        path) | False (a closing fill is not reflected in the position yet → skip this symbol, nothing re-placed)."""
        cid, open_ = j["cid"], {o["client_id"] for o in orders}
        cand = {}
        if not self.find_stop(amt, orders):
            cand.update({c: "stop" for c in [f"{cid}p"] + [f"{cid}s{i}" for i in range(int(j.get("stop_seq", 0)))]})
        if j.get("tp"):
            if j["tp"].get("tp1") and not j.get("tp1_done"):
                cand[self._tp_cid(j, "t1")] = "tp1"
            if j["tp"].get("tp2") and not j.get("tp2_done"):
                cand[self._tp_cid(j, "t2")] = "tp2"
        cand = {c: k for c, k in cand.items() if c not in open_}
        if not cand:
            return None
        filled, terminal = {}, set()
        for c, k in cand.items():
            leg = {"tp1": "t1", "tp2": "t2"}.get(k)
            market = j.get("tp_market_cids", {}).get(leg)
            check = j.setdefault("tp_market_check", {}).setdefault(leg, {"sent_ms": self.now_ms()}) if market else {}
            if self.now_ms() < check.get("next_ms", 0):
                continue
            try:
                st = (self.x("get_order", sym, market) if market else self._tp_status(sym, j, c) if leg
                      else self.x("algo_order", sym, c))
                if leg and st:
                    self._log_protection(sym, j, leg, dict(event="tp_lookup", leg=leg, client_id=market or c,
                        order_path="market" if market else "limit" if _v_exit(j) else "conditional", status=st.get("status"),
                        child_status=st.get("order_status"), order_id=st.get("id") if market or _v_exit(j) else st.get("order_id"),
                        executed_qty=str(st["executed_qty"])))
                if market and st and st.get("status") in self.STOP_GONE and st["executed_qty"] == 0:
                    j["tp_market_cids"].pop(leg)
                    self.save()
            except ExchangeError as e:
                log.error("%s order status %s unreadable (%s) → position-based fallback", sym, c, e)
                if not market:
                    continue
                st = None
            if market and not st:
                self._backoff(check, "attempts", "next_ms")
                if not check.get("alerted") and self.now_ms() - check["sent_ms"] >= 60_000:
                    check["alerted"] = True
                    self.alert(f"{sym} {k.upper()} 시장가 체결 미확인", f"{market} · 중복 주문 보류 · 거래소 주문/체결 확인 필요")
                self.save()
            if st and st["executed_qty"] > 0:
                prior = D(j.get("tp_revisions", {}).get(leg, {}).get("filled", "0"))
                filled[k] = filled.get(k, Decimal(0)) + prior + st["executed_qty"]
                child_state = st.get("order_status") or st.get("status")
                if child_state in (*self.STOP_GONE, "EXPIRED_IN_MATCH", "FILLED"):
                    terminal.add(k)
        if not filled:
            return None
        try:
            amt = self._row_amt(self.x("positions", self.cfg.symbols), sym)
            orders = self.x("open_orders", sym)
        except ExchangeError:
            return False
        if amt is None:
            return False                                    # missing row is not a confirmed flat fill
        log.info("%s exit fill from order status: %s → position %s", sym, filled, amt)
        tp = j.get("tp", {})
        before = D(tp.get("q1") or 0) + D(tp.get("q2") or 0)
        for key, leg, qkey in (("tp1", "t1", "q1"), ("tp2", "t2", "q2")):
            done = filled.get(key)
            if done is None:
                continue
            planned = D(tp[qkey])
            if abs(amt) > before - done:
                continue                                    # position snapshot still predates that fill
            if done >= planned:
                if not j.get(key + "_done"):
                    j[key + "_done"] = True
                    if key == "tp1":
                        j["qty"] = str(max(abs(amt), before - done))
                        self.notify(f"🔵 {sym} TP1 체결 {done} → 남은 수량 {abs(amt)}", kind="exit")
                    self.save()
            elif key in terminal:
                # The original child is terminal, its cumulative fill is on the position, and cannot increase.
                # Journal a NEW conditional client id and only the outstanding leg quantity before any submission.
                revisions = j.setdefault("tp_revisions", {})
                revisions[leg] = {"rev": revisions.get(leg, {}).get("rev", 0) + 1, "filled": str(done)}
                j.get("tp_market_cids", {}).pop(leg, None)
                self.save()
        if amt == 0:
            j["exit_fill"] = ("trail_stop" if j.get("trailed") else "be_stop" if j.get("be_done") else "stop_loss"
                             ) if "stop" in filled else "take_profit"
            self.save()
        elif "stop" in filled:
            # A partially executed, expired stop needs recovery for the remaining position.
            if "stop" not in terminal or filled["stop"] >= self._opened_qty(j, []):
                self._dirty = True                           # full/in-flight close and an older nonzero position
                return False
        return amt, orders, filled

    def _be_target(self, sym, j) -> Decimal:
        """After TP1: be ± be_offset (safe-side tick); be = entry, or with be_fee the fee-inclusive breakeven."""
        s, e = int(j.get("side", 1)), D(j["entry_px"])
        if self.cfg.be_fee is not None:
            f = D(str(self.cfg.be_fee))
            e = e * (1 + f) / (1 - f) if s > 0 else e * (1 - f) / (1 + f)
        return self.rules[sym].price(e * (1 + s * D(str(self.cfg.be_offset))), "up" if s > 0 else "down")

    def _move_stop_be(self, sym, j, amt, orders, mk=None):  # noqa: ARG002  (orders: kept for callers; read-back used)
        tgt = self._be_target(sym, j)
        if int(j.get("side", 1)) * (tgt - D(j["stop_px"])) <= 0:
            j["be_done"] = True                                   # stop already at/above breakeven
            self.save()
            return
        if self._replace_stop(sym, j, amt, tgt, mk, "be") == "ok":
            j["be_done"] = True
            self.save()
            self.notify(f"🛡️ {sym} 손절 본절 이동 {tgt} (진입 {j['entry_px']})", kind="exit")

    def _replace_stop(self, sym, j, amt, tgt, mk, why) -> str:
        """Move our stop to `tgt`: NEW reduceOnly STOP (qty = position) first, read back, THEN every other STOP of ours
        cancelled — never a moment without a stop; at most a short overlap of two (both reduceOnly, only one can fill
        the position). Mark already at/through tgt → reduceOnly market close. Returns 'ok' | 'closed' | 'pending'
        (not confirmed: the old stop stays, one 🚨, retried by reconcile)."""
        s, breach = int(j.get("side", 1)), ("be_stop_breach" if why == "be" else "trail_stop_breach")
        if mk is not None and s * (D(mk) - tgt) <= 0:             # a stop there would fire at once → close now
            log.warning("%s mark %s already beyond %s stop %s → close remainder", sym, mk, why, tgt)
            self.close(sym, breach)                               # (old stop stays until flat; _after_flat cleans up)
            return "closed"
        seq = int(j.get("stop_seq", 0))
        j["stop_seq"] = seq + 1
        self.save()
        cid = f"{j['cid']}s{seq}"
        try:                                                      # NEW stop first (qty: one closePosition per side)
            self.x("stop", sym, self._cs(j), tgt, cid, qty=abs(amt))
        except WouldTrigger:                                      # price already back through the level → close now
            self.close(sym, breach)
            return "closed"
        except ExchangeError as e:
            log.error("%s %s stop placement: %s → read-back", sym, why, e)
        try:
            oo = self.x("open_orders", sym)
            new = next((o for o in oo if o["client_id"] == cid), None)
        except ExchangeError:
            oo, new = [], None
        if new is None:
            try:                                                  # accepted but fired at once (instant fire)?
                flat = self._row_amt(self.x("positions", self.cfg.symbols), sym) == 0
            except ExchangeError:
                flat = False
            if flat:                                              # remainder already gone → cancel old stop + TPs, record
                self.close(sym, breach)
                return "closed"
            if not j.get(f"{why}_alerted"):                       # not confirmed → old stop stays, 🚨, retried
                j[f"{why}_alerted"] = True
                self.alert(f"{'본절' if why == 'be' else '추적'} 손절 이동 미확인 — 기존 손절 유지 ({sym})",
                           f"목표 {tgt} · 기존 {j['stop_px']} · 대조 루프가 재시도")
            self.save()
            return "pending"
        j.update(stop_px=str(tgt), stop_cid=cid)
        j.pop(f"{why}_alerted", None)
        if why == "trail":
            j["trailed"] = True
        self.save()
        for o in oo:                                              # THEN cancel the old stop(s) of ours (fresh read-back)
            if (o["client_id"] != cid and (o["type"] or "").startswith("STOP")
                    and str(o["client_id"]).startswith(self.cfg.cid_prefix)):
                self._cancel_quiet(sym, o)
        return "ok"

    # ───────────────────────── post-only entry (entry_mode = "postonly_timeout") ─────────────────────────
    # The reduceOnly pre-arm stop (planned qty) is live BEFORE the limit order is sent, so every partial fill is
    # protected from its first instant (reduceOnly: it closes at most what is filled). The first fill journals the
    # position and upgrades to a closePosition stop (covers whatever the filled qty grows to) — new stop confirmed,
    # then the pre-arm cancelled. Timeout → the rest is cancelled, the filled part is managed; nothing filled →
    # pre-arm and order cancelled (no orphan). GTX refusal → ONE resubmit at the fresh best quote, then given up.
    def _pending_postonly(self, sym):
        return next((cid for cid, it in self.st["intents"].items() if it.get("sym") == sym and it.get("pending")), None)

    def _postonly_px(self, sym, side):
        bk = self.x("book", sym)
        return D(bk["bid"]) if side > 0 else D(bk["ask"])

    def _withdraw_v(self, cid, it, reason):
        it["withdraw"] = reason
        self.save()  # a lost cancel ACK or restart must not make this quote eligible again
        if self.ban_left():
            return
        if reason == "stop_gone":
            final = self._send_v_cancel(cid, it)
            if self._v_order_matches(it, final) and final["status"] in TERMINAL_ORDER:
                self._poll_v_order(it["sym"], cid, it, final)
                return
        self.poll_postonly(only=cid)

    def _send_v_cancel(self, cid, it):
        """Cancel the journalled GTX by its exact client ID even if order queries are down."""
        if cid == self.cid(it["sym"], it["T"]) + "v" and it["pending"]["ocid"] == cid + "L0":
            return self._cancel_quiet(it["sym"], {"kind": "std", "id": None, "client_id": cid + "L0"})

    def _consume_v_setup(self, sym, confirmed):
        consumed = self.meta.setdefault("v_filled", {})
        consumed[sym] = max(consumed.get(sym, -1), confirmed)
        for cid, window in list(self.meta.get("v_working", {}).items()):
            if window["sym"] == sym and window["confirmed"] <= consumed[sym]:
                del self.meta["v_working"][cid]

    def _v_track_working(self, it, order):
        conf = it["v_quote"]["info"]["confirmed"]
        if conf <= self.meta.get("v_filled", {}).get(it["sym"], -1):
            return
        windows = self.meta.setdefault("v_working", {})
        cid = it["cid"]
        if cid not in windows:
            if order["status"] not in ("NEW", "PARTIALLY_FILLED", "CANCELED"):
                return  # an immediate post-only expiry was never executable
            windows[cid] = dict(sym=it["sym"], side=it["side"], confirmed=conf, price=it["pending"]["price"],
                                first=it["pending"]["placed_ms"] // 60_000)
            self.save()
        if order["status"] in TERMINAL_ORDER and "last" not in windows[cid]:
            windows[cid]["last"] = (order.get("update_time") or self.now_ms()) // 60_000
            if windows[cid]["last"] < windows[cid]["first"]:
                del windows[cid]
            self.save()

    def _v_closed_bar(self, sym, minute, low, high):
        for cid, w in list(self.meta.get("v_working", {}).items()):
            if w["sym"] != sym or not w["first"] <= minute <= w.get("last", minute):
                continue
            touched = D(low) <= D(w["price"]) if w["side"] > 0 else D(high) >= D(w["price"])
            if touched:
                self._consume_v_setup(sym, w["confirmed"])
                self.save()
                it = self.st["intents"].get(cid)
                if it:
                    self._withdraw_v(cid, it, "first_touch")
                return
            if w["first"] == minute:
                w["first"] += 1
                if w["first"] > w.get("last", w["first"]):
                    del self.meta["v_working"][cid]
                self.save()

    def v_closed_minutes(self, market, end):
        """Recover missed closed contract bars, including a GTX cancelled before its candle closed."""
        unresolved = set()
        for cid, w in list(self.meta.get("v_working", {}).items()):
            if w["confirmed"] + V_LIFE < end:
                self.meta["v_working"].pop(cid, None)
                self.save()
                continue
            while cid in self.meta["v_working"] and w["first"] < end:
                i = w["first"]
                try:
                    b = market.bar(w["sym"], i)
                    if not b or b.get("t") != i or b.get("forming") or not b.get("ok", True):
                        raise ValueError("incomplete closed contract bar")
                    self._v_closed_bar(w["sym"], i, b["l"], b["h"])
                except Exception as e:
                    log.warning("%s V active quote awaits minute %s: %s", w["sym"], i, e)
                    unresolved.add((w["sym"], w["confirmed"]))
                    break
        return unresolved

    def withdraw_v_orders(self, reason):
        """Withdraw journalled entry orders, including fills racing cancellation. Keep their exits."""
        pending = {cid: it for cid, it in self.st["intents"].items() if it.get("v_quote") and it.get("pending")}
        for cid, it in pending.items():
            self._withdraw_v(cid, it, reason)
        return [cid for cid in pending if cid in self.st["intents"]]

    def shutdown_v_orders(self):
        for attempt in range(max(1, self.cfg.query_retries)):
            remaining = self.withdraw_v_orders("shutdown")
            if not remaining:
                return
            if attempt + 1 < self.cfg.query_retries:
                self.sleep(self.cfg.query_delay_s)
        self.alert("V 종료 시 대기 주문 취소 미확인", ", ".join(remaining))
        self.save()

    def _refresh_v_quotes(self, intents, T):
        """Compare this minute's executable terms to each live GTX before admitting replacements."""
        desired = {it["sym"]: it for it in intents if (it.get("fixed") or {}).get("v_quote")
                   and (T is None or it["T"] == T)}
        retained = set()
        def sized_for_live_wallet(sym, order, fixed):
            """Renew only what a fresh entry would size from this account read, after the daily-loss check."""
            try:
                acct = self.x("account")
                if self._v_daily_guard_active():
                    self._check_v_account(acct)
                wallet = D(str(acct["wallet"]))
                q = fixed["v_quote"]
                ref, rules = D(str(q["e"])), self.rules[sym]
                distance = abs(ref - D(str(q["sl"])))
                budget = wallet * D(str(fixed["v_risk_pct"])) / 100
                want = (budget / distance // rules.order_step) * rules.order_step
                want = v_floor_qty(want, ref, distance, rules.order_step, rules.order_min_qty, rules.min_notional,
                                   wallet, D(str(fixed.get("v_floor_pct", 0))))
            except (ExchangeError, KeyError, TypeError, ArithmeticError):
                return False
            return self.entries_allowed() and order["orig_qty"] == want
        for cid, pending in list(self.st["intents"].items()):
            old = pending.get("v_quote")
            if not old or not pending.get("pending"):
                continue
            sym = pending["sym"]
            it = desired.get(sym)
            if (it and self.v_enabled and self.strategy.cfg.v_dedicated_account is True
                    and D(str(it["fixed"].get("v_floor_pct", 0))) == D(str(self.strategy.cfg.v_floor_pct))
                    and self.entries_allowed() and not pending.get("withdraw")
                    and old["info"]["confirmed"] > self.meta.get("v_filled", {}).get(sym, -1)
                    and it["T"] // 60_000 == self.now_ms() // 60_000):
                q = it["fixed"]["v_quote"]
                order = None
                if all(q[k] == old[k] for k in ("e", "sl", "tp", "sd")) and q["info"]["confirmed"] == old["info"]["confirmed"]:
                    try:
                        order = self.x("get_order", sym, pending["pending"]["ocid"])
                    except ExchangeError:
                        pass
                if (self._v_order_matches(pending, order) and order["status"] == "NEW"
                        and order.get("executed_qty") == 0 and order["orig_qty"] == D(it["fixed"]["qty"])
                        and sized_for_live_wallet(sym, order, it["fixed"])):
                    pending["renewed_ms"] = it["T"]
                    pending["v_quote"] = q | {"cid": old["cid"], "i": old["i"]}
                    retained.add(sym)
                    self.save()
                    continue
            self._withdraw_v(cid, pending, "quote_changed" if it else "quote_withdrawn")
        return [it for it in intents if not (it.get("fixed") or {}).get("v_quote")
                or (it is desired.get(it["sym"]) and it["sym"] not in retained)]

    def _postonly_start(self, sym, side, sz, cid, intent, pre) -> bool:
        quote = intent.get("v_quote")
        for attempt in range(1 if quote else 2):
            ocid = f"{cid}L{attempt}"
            try:
                px = D(quote["e"]) if quote else self._postonly_px(sym, side)
                if quote:
                    armed = self._v_prearmed(intent, self.x("open_orders", sym))
                    # Last indexed fill BEFORE the final flat snapshot. A round trip ending at this
                    # millisecond must not enter the ownership replay as an isolated sale.
                    since = self.now_ms()
                    fills = self.x("user_trades", sym, since - 60_000, complete=True)
                    intent["v_flat_trade_id"] = max((int(f["trade_id"]) for f in fills
                                                     if str(f.get("trade_id")).isdigit()), default=None)
                    intent["v_flat_ms"] = since
                    amt = self._row_amt(self.x("positions", (sym,)), sym)
                    if amt != 0 or not armed:
                        if amt is not None and amt:
                            self._v_mixed_alert(sym, intent, amt, D(0))
                        self._postonly_abandon(sym, cid, intent, "v_preflight", "position or pre-arm changed before GTX")
                        return False
                if self.line is not None and self.line.trades:
                    sized = replace(sz, risk_usdt=abs(px - sz.stop_px) * sz.qty, margin=px * sz.qty / sz.lev)
                    acct = self.x("account")
                    if quote and self._v_daily_guard_active():
                        self._check_v_account(acct)
                    if not self.line.allows_bundle(sym, side, sized, acct,
                                                   self.x("positions", self.line.symbols), exclude_intent=cid):
                        self._postonly_abandon(sym, cid, intent, "line_reserved", f"post-only price {px}")
                        return False
            except ExchangeError as e:
                self._postonly_abandon(sym, cid, intent, "postonly_quote_unavailable", str(e)[:120])
                return False
            if quote and (quote["i"] != self.now_ms() // 60_000 or not self.entries_allowed()):
                self._postonly_abandon(sym, cid, intent, "quote_expired", "GTX no longer admissible after pre-arm")
                return False
            intent["pending"] = {"ocid": ocid, "price": str(px), "placed_ms": self.now_ms(), "filled": "0",
                                 "timeout_s": self.cfg.postonly_timeout_s}
            self.save()                                     # journal the order id BEFORE sending
            self._bundle_order_event("submit_attempt", intent, order_id=ocid, mode="postonly")
            try:
                o = self.x("limit_postonly", sym, "BUY" if side > 0 else "SELL", sz.qty, px, ocid)
            except OrderRejected as e:
                if (e.code in self.UNKNOWN_OUTCOME_CODES or (quote and e.code == -4116)) and intent.get("bundle_cid"):
                    self._hold_order(intent, "postonly_submit_unknown")
                    return True
                if not quote and e.code == -5022 and attempt == 0:
                    log.info("%s post-only refused (would take) → one resubmit at the fresh quote", sym)
                    continue
                self._postonly_abandon(sym, cid, intent, "postonly_rejected" if e.code == -5022 else "entry_rejected",
                                       f"{sz.qty} @ {intent['pending'].get('price')}: {str(e)[:120]}")
                return False
            except ExchangeError as e:                      # unknown outcome: the order id is journaled → poll decides
                if intent.get("bundle_cid"):
                    self._hold_order(intent, type(e).__name__)
                log.error("%s post-only submit outcome unknown (%s) → resolved by order id", sym, e)
                return True
            if intent.get("bundle_cid") and (not o or o.get("client_id") != ocid or (quote and not self._v_order_matches(intent, o))):
                self._hold_order(intent, "postonly_response_inconsistent")
                return True
            if not quote and o.get("status") == "EXPIRED" and o["executed_qty"] <= 0:   # some venues expire instead of -5022
                if attempt == 0:
                    continue
                self._postonly_abandon(sym, cid, intent, "postonly_rejected", "GTX expired")
                return False
            self._bundle_order_event("order_ack", intent, order_id=ocid, exchange_status=o.get("status"))
            intent["pending"]["order_id"] = o["id"]
            self.save()
            log.info("%s post-only entry %s %s @ %s (timeout %ss)", sym, ocid, sz.qty, px, self.cfg.postonly_timeout_s)
            if quote:
                self._poll_one(cid, intent, order=o)
            else:
                self.poll_postonly(only=cid)
            return True
        return False

    def _postonly_abandon(self, sym, cid, intent, why, detail):
        """Nothing filled: cancel the pre-arm (and any order of this entry still open), drop the intent."""
        if intent.get("v_quote"):
            # Called only before send, after a definitive refusal, or after authenticated terminal zero.
            # Keep the journal until the exact pre-arm is confirmed gone, including on static symbols.
            intent["v_cleanup"] = why
            self.save()
            try:
                if not self._remove_v_stops(sym, cid, self.x("open_orders", sym)):
                    return
            except ExchangeError:
                return
            self._bundle_order_event("order_unfilled", intent, reason=why)
            self.st["intents"].pop(cid, None)
            if (self.blocks.get(UNKNOWN_ORDER) == cid or why == "v_not_sent") and not any(
                    not r.get("pending") or r.get("hold_reason") for r in self.st["intents"].values()):
                self.unblock(UNKNOWN_ORDER)
            self.save()
            self.skip(sym, why, detail)
            return
        if why != "postonly_quote_unavailable" or intent.get("pending"):
            self._bundle_order_event("order_unfilled", intent, reason=why)
        try:
            for o in self.x("open_orders", sym):
                c = str(o.get("client_id") or "")
                if c == f"{cid}p" or c.startswith(f"{cid}L"):
                    self._cancel_quiet(sym, o)
        except ExchangeError:
            if intent.get("prearm"):
                self._cancel_quiet(sym, {"kind": "algo", "id": intent["prearm"], "client_id": f"{cid}p"})
        self.st["intents"].pop(cid, None)
        self.save()
        self.skip(sym, why, detail)
        self._entry_failed(sym, intent, why)

    def _entry_failed(self, sym, intent, why):
        self._ef_done = True
        hook = getattr(self.strategy, "on_entry_failed", None)
        j = self.st["pos"].get(sym)
        # A journal on the symbol normally is this very entry (partly opened): its model slot must stay. A journal of
        # ANOTHER entry (the model closed that position in this tick and opened the next one, while the engine has not
        # finished closing / recording it) says nothing about this one, which was refused: free its slot, or the model
        # would manage a position that does not exist and block the symbol until its own stop / time limit.
        other = (j is not None and intent.get("bundle_cid") and intent.get("model_id") is not None
                 and (j.get("model_entry_open") != intent["model_id"]
                      or (j.get("v_quote") and j["bundle_cid"] != intent["bundle_cid"])))
        if hook is not None and (j is None or other):
            try:
                hook(sym, intent.get("bundle_cid"), why, self)
                self.st["strategy"] = self.strategy.state       # the freed slot survives a restart
                self.save()
            except Exception:  # noqa: BLE001
                log.exception("%s on_entry_failed", sym)

    def poll_postonly(self, only=None, *, scheduled=False):
        for cid, it in list(self.st["intents"].items()):
            if not it.get("pending") or (only is not None and cid != only):
                continue
            if scheduled and it.get("v_quote"):
                if it.get("v_mixed") or it.get("v_stop_gone") or it.get("v_exit_retry"):
                    interval = 0
                else:
                    interval = self.cfg.reconcile_s if it.get("withdraw") else 30
                if self.clock() - self._v_poll_at.get(it["sym"], -1e18) < interval:
                    continue
            try:
                self._poll_one(cid, it)
            except ExchangeError as e:
                log.error("%s post-only poll failed (%s) → next tick (pre-arm / stop stays)", it["sym"], e)
                if it.get("v_mixed") or it.get("v_stop_gone"):
                    self.alert(f"{it['sym']} V 잔여 주문 회수·보호 재시도", str(e))

    def _cancel_entry(self, sym, it):
        """Cancel the resting post-only entry order; True once the exchange shows it no longer working."""
        pd_ = it["pending"]
        try:
            ack = self.x("cancel", sym, {"kind": "std", "id": pd_.get("order_id"), "client_id": pd_["ocid"]})
            if it.get("v_quote") and self._v_order_matches(it, ack) and ack["status"] in TERMINAL_ORDER:
                return ack, True
        except ExchangeError as e:
            log.error("%s cancel of the post-only entry failed (%s) → retried", sym, e)
        o = self.x("get_order", sym, pd_["ocid"])
        if it.get("bundle_cid") and (o is None or o.get("status") not in TERMINAL_ORDER
                                     or o.get("client_id") != pd_["ocid"]
                                     or (o.get("status") == "FILLED" and not o.get("executed_qty"))):
            if o is None:
                self._hold_order(it, "cancel_status_not_found")
            elif o.get("client_id") != pd_["ocid"] or o.get("status") not in {"NEW", "PARTIALLY_FILLED"}:
                self._hold_order(it, "cancel_status_unconfirmed")
            return o, False
        return o, o is None or o["status"] not in ("NEW", "PARTIALLY_FILLED")

    @staticmethod
    def _v_prearmed(it, orders):
        return any(o.get("client_id") == it["cid"] + "p" and str(o.get("id")) == str(it["prearm"])
                   and o.get("type") == "STOP_MARKET" and o.get("side") == ("SELL" if it["side"] > 0 else "BUY")
                   and o.get("working_type") == "MARK_PRICE" and o.get("reduce_only") and not o.get("close_position")
                   and o.get("stop_price") == D(it["stop_abs"]) and o.get("qty") == D(it["qty"]) for o in orders)

    def _v_order_matches(self, it, o):
        pd = it["pending"]
        return (o is not None and it["cid"] == self.cid(it["sym"], it["T"]) + "v"
                and pd["ocid"] == it["cid"] + "L0" and o.get("client_id") == pd["ocid"]
                and o.get("id") not in (None, "", "None") and str(pd.get("order_id", o["id"])) == str(o["id"])
                and o.get("orig_qty") == D(it["qty"]) and o.get("price") == D(pd["price"])
                and o.get("symbol") == it["sym"] and o.get("side") == ("BUY" if it["side"] > 0 else "SELL")
                and o.get("reduce_only") is False and o.get("type") == "LIMIT" and o.get("time_in_force") == "GTX"
                and o.get("status") in TERMINAL_ORDER | {"NEW", "PARTIALLY_FILLED"})

    def _indexed_v_quantity(self, it, order):
        rows = self.x("user_trades", it["sym"], it["order_ms"] - 60_000, complete=True)
        fills = [r for r in self._dedupe_trade_ids(rows) if str(r["order_id"]) == str(order["id"])]
        if any(r["side"] != order["side"] or not self._fill_id(r) for r in fills):
            raise ExchangeError("V entry fill identity unconfirmed")
        return sum((r["qty"] for r in fills), D(0))

    def _v_execution(self, it, order):
        """Only authenticated exchange identity and cumulative executions can retire a V intent."""
        if not self._v_order_matches(it, order):
            self._hold_order(it, "v_order_identity")
            return None
        pd = it["pending"]
        pd["order_id"] = order["id"]
        qty = order.get("executed_qty")
        pd["orig_qty"] = str(order["orig_qty"])
        observed = max(D(pd["filled"]), D(pd.get("observed_qty", 0)))
        if qty is not None and (not D(qty).is_finite() or D(qty) < 0):
            self._hold_order(it, "v_cumulative_fill_unconfirmed")
            return None
        if qty is None:
            pd["qty_unknown"] = True
            self.save()
        disputed_zero = qty == 0 and pd.get("qty_unknown") and order["status"] in TERMINAL_ORDER
        if qty is None or qty < observed or (it.get("v_trade_seen") and not qty) or disputed_zero:
            qty = self._indexed_v_quantity(it, order)
            if not qty:
                pre = self.x("algo_order", it["sym"], it["cid"]+"p") if disputed_zero else None
                if (not disputed_zero or it.get("v_trade_seen") or observed or not pre
                        or pre.get("status") not in ("NEW", "CANCELED", "EXPIRED")
                        or pre.get("executed_qty") != 0 or self._row_amt(self.x("positions", (it["sym"],)), it["sym"]) != 0):
                    self._hold_order(it, "v_fill_ledger_incomplete")
                    return None
        qty = D(qty)
        if (not qty.is_finite() or not observed <= qty <= D(it["qty"]) or
                (order["status"] == "FILLED" and qty != D(it["qty"])) or
                (order["status"] == "PARTIALLY_FILLED" and qty == 0)):
            self._hold_order(it, "v_cumulative_fill_unconfirmed")
            return None
        if qty > observed:
            pd["observed_qty"] = str(qty)
            self._consume_v_setup(it["sym"], it["v_quote"]["info"]["confirmed"])
            self.save()
        return dict(order, executed_qty=qty)

    def _absent_v_order(self, cid, it):
        pd, sym = it["pending"], it["sym"]
        self._hold_order(it, "postonly_order_not_found")
        if (pd.get("order_id") or D(pd["filled"]) or it.get("v_fill_ms") or it.get("v_trade_seen")
                or self.st["pos"].get(sym) or cid != self.cid(sym, it["T"]) + "v" or pd["ocid"] != cid + "L0"):
            return
        flat = self._row_amt(self.x("positions", (sym,)), sym) == 0
        orders = self.x("open_orders", sym)
        if (not flat or any(o["client_id"] == pd["ocid"] for o in orders)
                or not self._v_absence_trades_explained(sym, cid, pd)):
            if pd.pop("absent", None):
                self.save()
            return
        now = self.now_ms()
        seen = pd.setdefault("absent", {"first": now, "last": None, "count": 0})
        if seen["last"] != now:
            seen.update(last=now, count=seen["count"] + 1)
            self.save()
        if seen["count"] >= 3 and now - seen["first"] >= 180_000:
            self._postonly_abandon(sym, cid, it, "v_not_sent", pd["ocid"] + " 미전송")

    def _v_absence_trades_explained(self, sym, cid, pd):
        rows = self.x("user_trades", sym, pd["placed_ms"], complete=True)
        for oid in {r.get("order_id") for r in rows}:
            if not oid:
                return False
            order = self.x("get_order_by_id", sym, oid)
            if (not order or str(order.get("id")) != str(oid) or not order.get("client_id")
                    or order["client_id"].startswith(cid)):
                return False
        if rows:
            pre = self.x("algo_order", sym, cid+"p")
            if not pre or pre.get("status") not in ("NEW", "CANCELED", "EXPIRED"):
                return False
        return True

    def _poll_v_order(self, sym, cid, it, order):
        if not self._v_order_matches(it, order):
            self._hold_order(it, "v_order_identity")
            return
        self._v_track_working(it, order)
        try:
            o = self._v_execution(it, order)
        except ExchangeError:
            o = None
            self._hold_order(it, "v_fill_history_unavailable")
        if o is None:
            # Unknown quantity cannot retire an intent. A verified working entry can still be withdrawn.
            if order["status"] not in TERMINAL_ORDER:
                it["withdraw"] = it.get("withdraw") or "v_unknown_execution"
                self.save()
                self._cancel_entry(sym, it)
            return
        live = o["status"] not in TERMINAL_ORDER
        if live:
            reason = it.get("withdraw")
            if o["executed_qty"]:
                reason = "first_fill"
            else:
                try:
                    amt = self._row_amt(self.x("positions", (sym,)), sym)
                except ExchangeError:
                    amt = None  # a verified live GTX can still be cancelled without a position snapshot
                if amt is None:
                    reason = reason or "position_unconfirmed"
                elif amt:
                    reason = "position_changed"
                    try:
                        indexed = self._indexed_v_quantity(it, o)
                        if 0 < indexed <= D(it["qty"]):
                            o = dict(o, executed_qty=indexed)  # order status lagged the trades and position
                        elif it.get("v_external_trade"):
                            self._remove_unsafe_v_exits(sym, it, amt, D(0))
                    except ExchangeError as e:
                        self._hold_order(it, "v_position_ownership_unconfirmed")
                        if it.get("v_external_trade"):
                            self._remove_unsafe_v_exits(sym, it, amt, o["executed_qty"])
                        log.warning("%s V entry attribution pending: %s", sym, e)
                elif (not self.v_enabled or self.strategy.cfg.v_dedicated_account is not True
                      or self.meta.get("halted") or self.meta.get("peak_dd") or self.in_manual(sym)):
                    reason = "entry_disabled"
                elif self.now_ms() >= self.cfg.trade_until_ms or self.now_ms() > (
                        it.get("renewed_ms", it["T"]) + 60_000 + 1000 * (self.cfg.bar_delay_s + self.cfg.reconcile_s)):
                    reason = "quote_expired"
                elif not reason:
                    bk = self.x("book", sym)
                    info = it["v_quote"]["info"]
                    if abs((D(bk["bid"]) + D(bk["ask"])) / 2 - D(info["avwap"])) > D(info["atr"]):
                        reason = "out_of_range"
                    elif not self._v_prearmed(it, self.x("open_orders", sym)):
                        reason = "prearm_missing"
            if not reason:
                return
            it["withdraw"] = reason
            self.save()
            if o["executed_qty"]:
                try:
                    self._protect_v_fill(sym, cid, it, o, terminal=False)
                except ExchangeError as e:
                    log.warning("%s V protection pending: %s", sym, e)
            final, _ = self._cancel_entry(sym, it)
            if final is None:
                return
            if self._v_order_matches(it, final):
                self._v_track_working(it, final)
            o = self._v_execution(it, final)
            if o is None:
                return
            live = o["status"] not in TERMINAL_ORDER

        if not o["executed_qty"]:
            if not live:
                self._postonly_abandon(sym, cid, it, it.get("withdraw", "postonly_unfilled"), it["pending"]["ocid"])
            elif it.get("v_stop_gone") and not it.get("v_mixed"):
                pos = self.x("positions", (sym,))
                if self._row_amt(pos, sym) == 0:
                    self._sync_v_stop(sym, it, self.x("open_orders", sym), o["orig_qty"], exclusive=False)
            return
        protected = self._protect_v_fill(sym, cid, it, o, terminal=not live)
        if live or not protected:
            if live and (it.get("v_mixed") or (self.st["pos"].get(sym) or {}).get("v_mixed")):
                it["v_mixed"] = True
                self.save()
                self.alert(f"{sym} 혼합 보유 GTX 취소 재시도", it["pending"]["ocid"])
            return
        self.st["intents"].pop(cid, None)
        self.save()
        self._dirty = True
        j = self.st["pos"].get(sym)
        if j and j["cid"] == cid and j.get("closing"):
            self.close(sym, j["close_reason"])

    def _v_fill_history(self, sym, order_id, start_ms, side, qty, flat_trade_id=None):
        rows = self._dedupe_trade_ids(self.x("user_trades", sym, start_ms - 60_000, complete=True))
        own = [r for r in rows if str(r["order_id"]) == str(order_id)]
        if (not own or sum(r["qty"] for r in own) != qty
                or any(not self._fill_id(r) or r["side"] != ("BUY" if side > 0 else "SELL") for r in own)):
            return None
        first_ms = min(r["time"] for r in own)
        entry_side = "BUY" if side > 0 else "SELL"
        earlier = sum((r["qty"] if r["side"] == entry_side else -r["qty"]
                       for r in rows if r["time"] < min(first_ms, start_ms)), D(0))
        rows = sorted((r for r in rows if r["time"] >= min(first_ms, start_ms)),
                      key=lambda r: (r["time"], int(r["trade_id"]) if str(r.get("trade_id")).isdigit() else -1))
        first = next(i for i, r in enumerate(rows) if str(r["order_id"]) == str(order_id))
        prior = (r for r in rows[:first] if flat_trade_id is None or not str(r.get("trade_id")).isdigit()
                 or int(r["trade_id"]) > flat_trade_id)
        before = sum((r["qty"] if r["side"] == entry_side else -r["qty"] for r in prior), D(0))
        return VFillHistory(first_ms, sum(r["price"] * r["qty"] for r in own) / qty, before, rows[first:],
                            flat_trade_id is None and before != 0 and before + earlier == 0)

    def _v_journal_history(self, sym, j):
        return self._v_fill_history(sym, j["entry_order_id"], j.get("v_flat_ms", j["opened_ms"]),
                                    j["side"], D(j["entry_qty"]), j.get("v_flat_trade_id"))

    def _v_exposure(self, sym, j, row, history):
        """Replay from flat. A closing fill consumes V's share first, even if a human later reopens."""
        entry_id = str(j["entry_order_id"])
        actual = row["amt"] * j["side"]
        entry_side = "BUY" if j["side"] > 0 else "SELL"
        owned, net = D(0), history.before
        if history.balanced_prior and actual == sum(
                (r["qty"] if r["side"] == entry_side else -r["qty"] for r in history.rows), D(0)):
            net = D(0)  # older journals lack the trade-ID watermark; both fills and the position confirm flat
        others = []
        for r in history.rows:
            change = r["qty"] if r["side"] == entry_side else -r["qty"]
            if str(r["order_id"]) == entry_id:
                owned += max(D(0), net + change) - max(D(0), net)
            else:
                others.append(r)
                if change < 0:
                    owned = max(D(0), owned + change)
            net += change
        # If a reduction hasn't been indexed yet it could have consumed our share.
        owned = max(D(0), min(actual, owned - max(D(0), net - actual)))
        exclusive = (net == owned == actual and (not actual or
                     abs(D(row.get("entry") or 0) - history.average) < self.rules[sym].tick_size))
        if exclusive and others:
            problems = []
            exits = self._own_exit_order_ids(sym, j, problems)
            exclusive = not problems and all(str(r["order_id"]) in exits for r in others)
        return owned, exclusive, net == actual

    def _verify_v_position(self, sym, j, row):
        history = self._v_journal_history(sym, j)
        return history is not None and self._v_exposure(sym, j, row, history)[1]

    def _v_mixed_alert(self, sym, record, amt, owned):
        if not record.get("v_mixed"):
            record.update(v_mixed=True, v_exit_retry=True)
            self.save()
            self.alert(f"{sym} V 포지션 소유 수량 불일치", f"거래소 {amt} · V 확인 수량 {owned} · V 전량 손절 회수")

    def _cancel_v_orders(self, sym, orders):
        if not orders:
            return True
        ids = {o["client_id"] for o in orders}
        for o in orders:
            self._cancel_quiet(sym, o)
        return not any(o["client_id"] in ids for o in self.x("open_orders", sym))

    def _remove_v_stops(self, sym, cid, orders, keep=None):
        known = self._bundle_order_ids(sym)
        stale = [o for o in orders if o["client_id"] in known and o["client_id"].startswith(cid)
                 and o["type"] == "STOP_MARKET" and o["client_id"] != keep]
        return self._cancel_v_orders(sym, stale)

    def _remove_unsafe_v_exits(self, sym, record, amt, max_owned, orders=None):
        """An exchange position beyond the last provable V quantity already contains outside exposure."""
        if amt is None or 0 <= amt * record["side"] <= max_owned:
            return
        self._v_mixed_alert(sym, record, amt, max_owned)
        if orders is None:
            orders = self.x("open_orders", sym)
        cap = max(D(0), min(max_owned, amt * record["side"]))
        self._sync_v_shared_exits(sym, record, orders, cap, install=False)

    def _sync_v_shared_exits(self, sym, j, orders, owned, *, install, stream_row=None):
        """Reserve the full remaining size of any TP whose cancellation hasn't been confirmed."""
        cid, known = j["cid"], self._bundle_order_ids(sym)
        def targets(rows):
            return [o for o in rows if o["client_id"] in known and o["client_id"].startswith(cid)
                    and self._is_own_reducing(o) and o["type"] != "STOP_MARKET"]
        tps = targets(orders)
        if tps:
            for o in tps:
                self._cancel_quiet(sym, o)
            orders = self.x("open_orders", sym)
            if install:
                # A target can fill during DELETE. Use the fresh position AND its execution ledger.
                try:
                    row = self.x("positions", (sym,)).get(sym)
                    history = self._v_journal_history(sym, j) if "entry_order_id" in j else None
                except ExchangeError:
                    row, history = None, None
                if row is None or row.get("amt") is None or history is None:
                    owned, install = D(0), False
                    j["v_exit_retry"] = True
                else:
                    fresh, _, accounted = self._v_exposure(sym, j, row, history)
                    if not accounted and stream_row is not None:
                        # REST can lag the account event. Only reuse its position if the trade ledger
                        # agrees AND cancelling targets did not execute any more units meanwhile.
                        for target in tps:
                            try:
                                detail = self.x("get_order", sym, target["client_id"])
                            except ExchangeError:
                                break
                            if (not detail or detail.get("client_id") != target["client_id"]
                                    or str(detail.get("id")) != str(target["id"])
                                    or target.get("executed_qty") is None
                                    or detail.get("executed_qty") != target["executed_qty"]):
                                break
                        else:
                            fresh, _, accounted = self._v_exposure(sym, j, stream_row, history)
                    owned = min(owned, fresh) if accounted else D(0)
                    install = accounted
        remaining = targets(orders)
        cap = owned
        for o in remaining:
            if o.get("qty") is None or o.get("executed_qty") is None or o.get("close_position"):
                cap = D(0)
                break
            cap = max(D(0), cap - max(D(0), o["qty"] - o["executed_qty"]))
        if install and cap > 0:
            safe_stop = self._sync_v_stop(sym, j, orders, cap, exclusive=False)
        else:
            stops = [o for o in orders if o["client_id"] in known and o["client_id"].startswith(cid)
                     and o["type"] == "STOP_MARKET"]
            keep = next((o for o in stops if not o["close_position"] and o["reduce_only"] and o["side"] == self._cs(j)
                         and o.get("working_type") == "MARK_PRICE" and o["stop_price"] == D(j["v_quote"]["sl"])
                         and o.get("qty") and o["qty"] <= cap), None)
            stale = [o for o in stops if o is not keep]
            safe_stop = self._cancel_v_orders(sym, stale)
        if remaining or not safe_stop or not install:
            j["v_exit_retry"] = True
            self.save()
            self.alert(f"{sym} V 혼합 보유 보호 주문 재시도", f"V 확인 한도 {owned} · TP 예약 후 SL 한도 {cap}")
            return False
        j.pop("v_exit_retry", None)
        return True

    def _sync_v_stop(self, sym, j, orders, qty, exclusive):
        """Verify price, trigger and coverage on the exchange, including after an earlier stop fired."""
        px, side, cid = D(j["v_quote"]["sl"]), self._cs(j), j["cid"]
        def matches(o):
            return (o["client_id"].startswith(cid) and o["client_id"] in self._bundle_order_ids(sym)
                    and o["type"] == "STOP_MARKET" and o["side"] == side
                    and o.get("working_type") == "MARK_PRICE" and o["stop_price"] == px
                    and not o["close_position"] and o["reduce_only"] and o["qty"] == qty)
        current = next((o for o in orders if matches(o)), None)
        if current:
            clean = self._remove_v_stops(sym, cid, orders, keep=current["client_id"])
            j["stop_px"] = str(px)
            j.pop("stop_lost", None)
            j.pop("v_stop_retry", None)
            return clean
        if not exclusive and not self._remove_v_stops(sym, cid, orders):
            return False  # retry the oversized stop before adding another reducing order
        seq = int(j.get("stop_seq", 0))
        j["stop_seq"] = seq + 1
        self.save()
        rejected = False
        try:
            self.x("stop", sym, side, px, f"{cid}s{seq}", qty=qty)
        except OrderRejected as e:
            log.error("%s V stop rejected: %s", sym, e)
            rejected = True
        except ExchangeError as e:
            log.error("%s V stop placement unresolved: %s", sym, e)
        fresh = self.x("open_orders", sym)
        current = next((o for o in fresh if matches(o)), None)
        if not current:
            j["v_stop_retry"] = True
            self.save()
            if rejected and exclusive and not j.get("closing"):
                j.update(closing=True, close_reason="stop_rejected_after_fill")
                self.alert(f"{sym} V 손절 거절", f"손절 {px} · 잔여 진입 취소 후 확인 수량 청산")
                self.save()
            return False
        clean = self._remove_v_stops(sym, cid, fresh, keep=current["client_id"])
        j.update(stop_px=str(px), stop_confirmed_ms=self.now_ms())
        j.pop("stop_lost", None)
        j.pop("v_stop_retry", None)
        self.save()
        return clean

    def _sync_v_tp(self, sym, j, orders, qty, row):
        """Size the outstanding reduce-only GTC to the current attributable position, including cancel races."""
        px = D(j["h_exit"]["tp_px"])
        tp = j.setdefault("tp", {"tp1": str(px), "q1": str(qty), "tp2": None, "q2": "0"})
        cid = self._tp_cid(j, "t1")
        order = next((o for o in orders if o["client_id"] == cid), None)
        prior = D(j.get("tp_revisions", {}).get("t1", {}).get("filled", 0))
        if order:
            if any(order.get(k) is None for k in ("executed_qty", "qty", "price")):
                detail = self._tp_status(sym, j, cid)
                if not detail or str(detail.get("id")) != str(order["id"]) or detail.get("orig_qty") is None:
                    return False
                order = dict(order, executed_qty=detail["executed_qty"], qty=detail["orig_qty"], price=detail.get("price"))
            done = order["executed_qty"]
            if (order["qty"] - done == qty and order["reduce_only"]
                    and order["side"] == self._cs(j) and order["type"] == "LIMIT" and order.get("price") == px):
                tp["q1"], j["tp1_done"] = str(prior + done + qty), False
                return True
            self._cancel_quiet(sym, order)
        status = self._tp_status(sym, j, cid)
        if status is not None:
            if status.get("client_id") != cid or status.get("status") not in TERMINAL_ORDER:
                return False
            prior += status["executed_qty"]
            rev = j.get("tp_revisions", {}).get("t1", {}).get("rev", 0)
            j.setdefault("tp_revisions", {})["t1"] = {"rev": rev + 1, "filled": str(prior)}
        elif order:
            return False  # an open order disappeared without a verifiable terminal status
        tp["q1"], j["tp1_done"] = str(prior + qty), False
        self.save()
        fresh = self.x("positions", (sym,)).get(sym)
        if not fresh or fresh.get("amt") != row["amt"] or fresh.get("entry") != row.get("entry"):
            return False
        return self._place_tp(sym, j, "t1", px, qty)

    @staticmethod
    def _v_working_remainder(it, orders):
        pd = it["pending"]
        order = next((o for o in orders if o["client_id"] == pd["ocid"]
                      and str(o.get("id")) == str(pd.get("order_id"))), None)
        if order is None or order.get("reduce_only") or order.get("type") != "LIMIT":
            return D(0)
        original = order.get("qty") or pd.get("orig_qty")
        done = max(D(pd.get("observed_qty", pd["filled"])), D(order.get("executed_qty") or 0))
        return max(D(0), D(original) - done) if original is not None else D(0)

    def _sync_v_position(self, sym, j, row, history, orders, *, terminal, from_stream=False):
        owned, exclusive, accounted = self._v_exposure(sym, j, row, history)
        if not accounted:
            # A stale position or incomplete history cannot prove that V's share disappeared.
            self._remove_unsafe_v_exits(sym, j, row["amt"], D(j["entry_qty"]), orders)
            return False
        if j.get("v_mixed"):
            exclusive = False
        if not exclusive:
            self._v_mixed_alert(sym, j, row["amt"], owned)
            j["qty"] = str(owned)
            safe = self._sync_v_shared_exits(sym, j, orders, owned, install=True,
                                             stream_row=row if from_stream else None)
            self.save()
            if not owned and terminal and safe and row["amt"] and not j.get("v_close_pending"):
                self._manual_takeover(sym, "V 보유분 소진 후 외부 포지션", f"거래소 {row['amt']}")
            return safe
        pending = self.st["intents"].get(j["cid"])
        left = self._v_working_remainder(pending, orders) if not terminal and pending else D(0)
        if not owned:
            j["qty"] = "0"
            if not terminal:
                for o in orders:
                    if o["client_id"] == self._tp_cid(j, "t1"):
                        self._cancel_quiet(sym, o)
                if left:
                    self._sync_v_stop(sym, j, orders, left, exclusive=False)
            return terminal
        j.update(qty=str(owned), pos_entry=str(row["entry"]))
        first_stop = not j.get("stop_confirmed_ms")
        stop = self._sync_v_stop(sym, j, orders, owned + left, exclusive)
        if stop:
            j.pop("unprotected", None)
            if first_stop:
                j["stop_confirmed_ms"] = self.now_ms()
                self.notify(f"🟢 {sym} V 지정가 체결 {owned} @ {j['entry_px']} · 손절 {j['stop_px']}", kind="entry")
        else:
            j.setdefault("unprotected", self.clock())
        if j.get("closing"):
            return stop or terminal  # a verified terminal GTX can hand a rejected SL to the protected close path
        target = self._sync_v_tp(sym, j, orders, owned, row)
        self.save()
        return stop and target

    def _reconcile_open_v(self, sym, j, row, orders, mark=None, *, from_stream=False):
        if j.get("v_close_pending"):
            self.close(sym, j["close_reason"])
            return
        try:
            history = self._v_journal_history(sym, j)
            if history is None:
                raise ExchangeError("V fill history incomplete")
        except ExchangeError:
            self._remove_unsafe_v_exits(sym, j, row["amt"], min(D(j["qty"]), D(j["entry_qty"])), orders)
            raise
        pending = self._pending_postonly(sym) if from_stream else None
        self._sync_v_position(sym, j, row, history, orders, terminal=not pending, from_stream=from_stream)
        if pending:
            if j.get("v_mixed"):
                self.st["intents"][pending]["v_mixed"] = True
                self.save()
            return
        if self.in_manual(sym):
            return
        if j.get("closing"):
            self.close(sym, j.get("close_reason", "retry"))
        elif self.now_ms() >= (j.get("entry_fill_ms") or j["opened_ms"]) + V_HOLD * 60_000:
            self.close(sym, "bundle_time")
        elif mark is not None and j["side"] * (mark - D(j["stop_px"])) <= 0:
            self.breach_check(sym, mark, "V reconcile")

    def _protect_v_fill(self, sym, cid, it, o, *, terminal):
        j = self.st["pos"].get(sym)
        if self.in_manual(sym):
            return terminal
        if j and j["cid"] != cid:
            self._hold_order(it, "v_different_journal")
            return False
        try:
            history = self._v_fill_history(sym, o["id"], it.get("v_flat_ms", it["order_ms"]), it["side"],
                                           o["executed_qty"], it.get("v_flat_trade_id"))
        except ExchangeError:
            history = None
        if history is None:
            self._hold_order(it, "v_fill_ledger_incomplete")
            self._protect_v_unindexed(sym, it, o["executed_qty"], terminal)
            return False
        it["v_fill_ms"] = history.first_ms
        j = self._record_postonly_fill(sym, it, dict(o, avg_price=history.average))
        row = self.x("positions", (sym,)).get(sym)
        if row is None or self._row_amt({sym: row}, sym) is None:
            self._hold_order(it, "v_position_unconfirmed")
            return False
        protected = self._sync_v_position(sym, j, row, history, self.x("open_orders", sym), terminal=terminal)
        if row["amt"] and not self.in_manual(sym) and hasattr(self.strategy, "on_v_fill"):
            self.strategy.on_v_fill(j, self)
            self.st["strategy"] = self.strategy.state
            self.save()
        return protected

    def _protect_v_unindexed(self, sym, it, executed, terminal):
        """An authenticated cumulative GTX fill can precede userTrades. Account for earlier exits by ID."""
        record = self.st["pos"].get(sym) or it
        amt = self._row_amt(self.x("positions", (sym,)), sym)
        if amt is None:
            return
        orders = self.x("open_orders", sym)
        cid = it["cid"]
        same_side = amt * it["side"]
        mixed = same_side > executed or same_side < 0 or record.get("v_mixed") or it.get("v_external_trade")
        if mixed:
            self._v_mixed_alert(sym, record, amt, executed)
            it["v_mixed"] = True
        if record.get("v_close_pending"):
            self._remove_unsafe_v_exits(sym, record, amt, executed, orders)
            return
        remaining = executed
        stop_ids = [cid+"p", *(f"{cid}s{n}" for n in range(int(record.get("stop_seq", 0))))]
        active = {o["client_id"] for o in orders if o.get("type") == "STOP_MARKET" and o.get("status") in (None, "NEW")}
        for client in stop_ids:
            if client in active:
                continue
            status = self.x("algo_order", sym, client)
            if (not status or status.get("status") not in ("CANCELED", "EXPIRED", "FINISHED", "REJECTED")
                    or status.get("executed_qty") is None or (status["status"] == "FINISHED" and not status["executed_qty"])):
                self._remove_unsafe_v_exits(sym, record, amt, executed, orders)
                return
            remaining -= status["executed_qty"]
        if record.get("tp"):
            status = self.x("get_order", sym, self._tp_cid(record, "t1"))
            if not status or status.get("executed_qty") is None:
                self._remove_unsafe_v_exits(sym, record, amt, executed, orders)
                return
            remaining -= D(record.get("tp_revisions", {}).get("t1", {}).get("filled", 0)) + status["executed_qty"]
        owned = max(D(0), min(remaining, same_side))
        if mixed:
            self._sync_v_shared_exits(sym, record, orders, owned, install=True)
        elif same_side == remaining:
            left = self._v_working_remainder(it, orders) if not terminal else D(0)
            if owned + left:
                self._sync_v_stop(sym, record, orders, owned + left, exclusive=True)

    def _protect_v_during_query_outage(self, cid, it):
        """A failed single-order GET does not invalidate a verified GTX in openOrders."""
        sym = it["sym"]
        orders = self.x("open_orders", sym)
        active = next((o for o in orders if o["client_id"] == it["pending"]["ocid"]), None)
        if active:
            qty = active.get("executed_qty")
            o = dict(active, orig_qty=active.get("qty"), status="PARTIALLY_FILLED" if qty else "NEW")
            if qty is None or not self._v_order_matches(it, o):
                self._hold_order(it, "stop_lost_entry_unconfirmed")
                return
            if qty:
                self._protect_v_fill(sym, cid, it, o, terminal=False)
            else:
                amt = self._row_amt(self.x("positions", (sym,)), sym)
                if it.get("v_mixed") or it.get("v_external_trade"):
                    self._remove_unsafe_v_exits(sym, it, amt, D(0), orders)
                elif amt == 0:
                    self._sync_v_stop(sym, it, orders, o["orig_qty"], exclusive=False)
        else:
            j = self.st["pos"].get(sym)
            if j and j["cid"] == cid:
                row = self.x("positions", (sym,)).get(sym)
                history = self._v_journal_history(sym, j)
                if row and row.get("amt") is not None and history is not None:
                    self._sync_v_position(sym, j, row, history, orders, terminal=False)

    def _poll_one(self, cid, it, order=None):
        sym, pd_ = it["sym"], it["pending"]
        if it.get("v_quote"):
            self._v_poll_at[sym] = self.clock()
        if it.get("v_cleanup"):
            self._postonly_abandon(sym, cid, it, it["v_cleanup"], "retry pre-arm cleanup")
            return
        if it.get("v_quote"):
            try:
                o = order if order is not None else self.x("get_order", sym, pd_["ocid"])
                if o is None:
                    if it.get("withdraw") and (pd_.get("order_id") or it["withdraw"] in ("shutdown", "stop_gone")):
                        final = self._send_v_cancel(cid, it)
                        if self._v_order_matches(it, final) and final["status"] in TERMINAL_ORDER:
                            self._poll_v_order(sym, cid, it, final)
                            return
                    self._absent_v_order(cid, it)
                    return
            except ExchangeError:
                if pd_.pop("absent", None):
                    self.save()
                if it.get("withdraw") and not self.ban_left():
                    final = self._send_v_cancel(cid, it)
                    if self._v_order_matches(it, final) and final["status"] in TERMINAL_ORDER:
                        self._poll_v_order(sym, cid, it, final)
                        return
                    if it.get("v_stop_gone") or it.get("v_mixed") or it.get("v_external_trade"):
                        self._protect_v_during_query_outage(cid, it)
                raise
            if pd_.pop("absent", None):
                self.save()
            self._poll_v_order(sym, cid, it, o)
            return
        o = order if order is not None else self.x("get_order", sym, pd_["ocid"])
        if o is None:
            if it.get("bundle_cid"):
                self._hold_order(it, "postonly_order_not_found")
                return
            if self.now_ms() - int(pd_["placed_ms"]) >= 5000:
                self._postonly_abandon(sym, cid, it, "order_absent", f"{pd_['ocid']} not found")
            return
        if it.get("bundle_cid") and (o.get("client_id") != pd_["ocid"]
                or (o.get("status") == "FILLED" and not o.get("executed_qty"))
                or o.get("status") not in TERMINAL_ORDER | {"NEW", "PARTIALLY_FILLED"}):
            self._hold_order(it, "postonly_status_unconfirmed")
            return
        self._postonly_fills(sym, cid, it, o)
        live = o["status"] in ("NEW", "PARTIALLY_FILLED")
        handover = None
        if live:
            # the position must still be exactly what this entry built: stopped out / reduced / reversed / taken over
            # by hand → stop adding at once and give the symbol back to reconcile (record_close, manual / foreign guards)
            j = self.st["pos"].get(sym)
            amt = self._row_amt(self.x("positions", self.cfg.symbols), sym)
            side = int(it.get("side", 1))
            if self.in_manual(sym):
                handover = "manual_mode"
            elif self.line is not None and self.now_ms() < (self.meta.get("daily_halt") or {}).get("until_ms", 0):
                handover = "daily_halt"
            elif j is not None and j.get("closing"):
                handover = "closing"
            elif amt is not None and (amt * side < 0 or (D(pd_["filled"]) > 0 and abs(amt) < D(pd_["filled"]))):
                handover = f"position {amt} < filled {pd_['filled']}"
            elif self.now_ms() - int(pd_["placed_ms"]) >= float(pd_.get("timeout_s") or self.cfg.postonly_timeout_s) * 1000:
                handover = "timeout"
            if handover is None:
                return
            o, done = self._cancel_entry(sym, it)
            if not done:
                return                                      # cancel not effective yet → next tick (stop stays)
            if o is not None:
                self._postonly_fills(sym, cid, it, o)
        if o is None or o["executed_qty"] <= 0:
            self._postonly_abandon(sym, cid, it, "postonly_timeout" if handover == "timeout" else "postonly_unfilled",
                                   f"{pd_['ocid']} {o['status'] if o else '?'} · 0 체결 · 선행 손절 취소")
            return
        j = self.st["pos"].get(sym)
        if not it.get("protected") and not (j is not None and j.get("closing")):
            return                                          # first-fill protection not confirmed yet → retried next tick
        self.st["intents"].pop(cid, None)                   # done: the filled part is a normal position from here
        self.save()
        if handover in (None, "timeout") and j is not None:  # mismatch / manual: reconcile judges, journal untouched
            try:
                amt = self._row_amt(self.x("positions", self.cfg.symbols), sym)
                if amt and amt * int(j.get("side", 1)) > 0 and abs(amt) != D(j["qty"]):
                    j["qty"] = j["entry_qty"] = str(abs(amt))
                    self.save()
            except ExchangeError:
                pass
        if j is not None and j.get("trail_target") and not j.get("closing"):
            self.move_stop(sym, D(j.pop("trail_target")))   # a trail asked for while the entry was working
        if j is not None and j.get("closing"):
            self.close(sym, j.get("close_reason") or "retry")
        log.info("%s post-only entry done %s (%s)", sym, o["executed_qty"], handover or o["status"])

    def _record_postonly_fill(self, sym, it, o):
        pd_ = it["pending"]
        ex = o["executed_qty"]
        j = self.st["pos"].get(sym)
        if ex > D(pd_["filled"]) or (it.get("v_quote") and j is None and ex > 0):
            if j is None:                                   # first fill: journal (stop = model stop) BEFORE anything else
                j = self._journal_entry(sym, it, o)
                j["entry_mode"] = "postonly"
            else:                                           # later fill: the closePosition stop covers it
                j["qty"] = j["entry_qty"] = str(ex)
                j["entry_px"] = str(o["avg_price"]) if o["avg_price"] > 0 else j["entry_px"]
                j["risk_usdt"] = str(abs(D(j["entry_px"]) - D(j["stop_px"])) * ex)
            pd_["filled"] = str(ex)
            self.save()
        return j

    def _postonly_fills(self, sym, cid, it, o):
        j = self._record_postonly_fill(sym, it, o)
        self._protect_postonly_stop(sym, cid, it, j)

    def _protect_postonly_stop(self, sym, cid, it, j):
        if j is None or it.get("protected"):
            return
        # first-fill protection (retried every poll until confirmed, also after a restart): closePosition stop at the
        # model stop, read back, THEN the pre-arm cancelled. Until then the pre-arm (planned qty ≥ any fill) protects.
        try:
            oo = self.x("open_orders", sym)
        except ExchangeError:
            return
        if any(x["close_position"] and x["side"] == self._cs(j) for x in oo):
            it["protected"] = True
            for x in oo:
                if str(x.get("client_id") or "") == f"{cid}p":
                    self._cancel_quiet(sym, x)
            self.save()
            return
        pre = next((x for x in oo if str(x.get("client_id") or "") == f"{cid}p"), None) or \
            {"kind": "algo", "id": it.get("prearm"), "client_id": f"{cid}p", "stop_price": D(j["stop_px"])}
        up = self._upgrade_stop(sym, j, pre)
        if up == "ok":
            it["protected"] = True
            self.save()
            self.notify(f"🟢 {sym} {'롱' if int(j.get('side', 1)) > 0 else '숏'} 지정가(post-only) 체결 {j['qty']} @ {j['entry_px']}"
                        f" · 손절 {j['stop_px']}", kind="entry")
            return
        if up == "rejected":
            self.alert("진입 체결 후 손절 거절 — 전량 청산", f"{sym} {j['qty']} · 손절 {j['stop_px']} 거절/즉시발동")
            j["closing"], j["close_reason"] = True, "stop_rejected_after_fill"
            self.save()
            return                                          # _poll_one cancels the entry order, then closes
        log.error("%s post-only first-fill closePosition stop not confirmed → pre-arm keeps protecting, retried", sym)

    def move_stop(self, sym, tgt: Decimal) -> str:
        """bundle_v5 trailing: the strategy computed a tighter stop on the completed bar → `_replace_stop` (new stop
        placed and read back BEFORE the old one is cancelled; mark already through → reduceOnly close). Never loosens;
        refused in manual mode / while closing / without a journal."""
        j = self.st["pos"].get(sym)
        if j is None or j.get("closing") or self.in_manual(sym):
            return "skipped"
        if self._pending_postonly(sym):                     # entry still filling: the closePosition stop must stay
            j["trail_target"] = str(tgt)                    # (a qty stop would not cover later fills) → applied after
            self.save()
            return "deferred"
        s = int(j.get("side", 1))
        if sym in self.rules:
            tgt = _tick_near(tgt, self.rules[sym].tick_size)
        if not s * (tgt - D(j["stop_px"])) > 0:
            return "not_tighter"
        try:
            amt = self._row_amt(self.x("positions", self.cfg.symbols), sym)
        except ExchangeError as e:
            log.error("%s trail: positions read failed (%s) → old stop kept, retried next minute", sym, e)
            return "pending"
        if not amt:
            return "flat"
        mk = self.marks.get(sym)
        if mk is None:
            try:
                mk = self.x("mark_price", sym)
            except ExchangeError:
                mk = None
        r = self._replace_stop(sym, j, abs(amt), tgt, mk, "trail")
        log.info("%s bundle trail stop %s → %s: %s", sym, j.get("stop_px"), tgt, r)
        return r

    def track_symbols(self, syms) -> list:
        """bundle_v5: the bundle trades symbols outside the static list (H 52-week-high / D delisting coins). Add them
        to cfg.symbols (positions / reconcile / orphan cleanup then cover them) and load their filters."""
        new = [s for s in syms if s not in self.cfg.symbols]
        if not new:
            return []
        self.cfg.symbols = tuple(self.cfg.symbols) + tuple(new)
        try:
            info = self.x("exchange_info")
            self.rules.update(rules_from_info(info, new))
            for s in new:
                self.brackets[s] = self.x("brackets", s)
        except ExchangeError as e:
            log.error("track_symbols %s: filters not loaded (%s) → the entry path reads them again", new, e)
        return new

    def _trail_atr(self, sym, j) -> Decimal | None:
        """ATR14 (Wilder) of the last CLOSED 1h bar, cached in the journal per hour (one 150-bar read per hour)."""
        h_last = self.now_ms() // 3_600_000 * 3_600_000 - 3_600_000
        if j.get("atr") and int(j.get("atr_h") or 0) >= h_last:
            return D(j["atr"])
        try:
            bars = self.closed_bars(sym, "1h", 150)
        except ExchangeError as e:
            log.error("%s 1h klines for ATR: %s (previous ATR kept)", sym, e)
            bars = []
        if len(bars) >= 15:
            from .strategies.qrmtf import atr14
            j.update(atr=str(D(str(atr14([{k: float(b[k]) for k in ("high", "low", "close")} for b in bars])))),
                     atr_h=int(bars[-1]["open_time"]))
            self.save()
        return D(j["atr"]) if j.get("atr") else None

    def _trail(self, sym, j, amt, mk):
        """E chandelier, once per closed 1m bar: best ← extreme of the closed 1m bars since entry (catch-up after a
        restart / adoption from j['trail_t']); SL → tighter(SL, best ∓ k·ATR14, after TP1 also the fee-BE floor)."""
        k = self.cfg.trail_atr_k
        if not k:
            return
        last = self.now_ms() // 60_000 * 60_000 - 60_000         # newest closed 1m bar
        if self._trail_try.get(sym) == last:                      # query-light: one try per symbol per minute
            return
        self._trail_try[sym] = last
        s = int(j.get("side", 1))
        o0 = int(j.get("opened_ms") or self.now_ms()) // 60_000 * 60_000
        done = int(j.get("trail_t") or (o0 - 60_000))
        best = D(j.get("best") or j["entry_px"])
        if done < last:
            try:
                bars = [b for b in self.closed_bars(sym, "1m", min(1500, (last - done) // 60_000 + 2))
                        if done < int(b["open_time"]) <= last and int(b["open_time"]) >= o0]
            except ExchangeError as e:
                log.error("%s 1m klines for trailing: %s (retried next minute)", sym, e)
                bars = []
            for b in bars:
                best = max(best, D(str(b["high"]))) if s > 0 else min(best, D(str(b["low"])))
            if bars:
                j.update(best=str(best), trail_t=int(bars[-1]["open_time"]))
                self.save()
        if j.get("best") is None:                                  # first try before any 1m bar since entry closed:
            j.update(best=str(best), trail_t=done)                # persist the seed so a restart restores the same best
            self.save()
        stop = D(j["stop_px"])
        cands = []
        atr = self._trail_atr(sym, j)
        if atr:
            cands.append(self.rules[sym].price(best - s * D(str(k)) * atr, "down" if s > 0 else "up"))
        if self.cfg.be_fee is not None and j.get("tp1_done") and (j.get("tp") or {}).get("tp1"):
            cands.append(self._be_target(sym, j))                 # adopted pre-E BE stop → tightened to the fee-BE floor
        tgt = stop
        for c in cands:
            tgt = max(tgt, c) if s > 0 else min(tgt, c)
        if s * (tgt - stop) > 0:
            r = self._replace_stop(sym, j, amt, tgt, mk, "trail")
            log.info("%s trail stop %s → %s (best %s, ATR %s): %s", sym, stop, tgt, best, atr, r)

    def ensure_stop(self, sym, amt: Decimal, stop_px: Decimal, cid_base: str) -> str:
        """§8c L1: make sure a protective stop is CONFIRMED on the exchange, re-placing up to stop_attempts times
        (within ~10 s). A replacement is placed BEFORE any old/insufficient stop of ours is cancelled.
        Returns 'ok' | 'rejected' | 'would_trigger' | 'unavailable'."""
        side = "SELL" if amt > 0 else "BUY"
        try:
            oo = self.x("open_orders", sym)
            if self.find_stop(amt, oo):
                return "ok"
        except ExchangeError:
            oo = None
        j = self.st["pos"].get(sym)
        status = "unavailable"
        for attempt in range(self.cfg.stop_attempts):
            seq = int((j or {}).get("stop_seq", 0))
            if j is not None:
                j["stop_seq"] = seq + 1
                self.save()
            has_cp = oo is None or any(o["close_position"] and o["side"] == side for o in oo)
            try:                                              # one closePosition per side → overlap with a qty stop
                self.x("stop", sym, side, stop_px, f"{cid_base}s{seq}", **({"qty": abs(amt)} if has_cp else {}))
            except WouldTrigger:
                log.error("%s stop %s would trigger immediately", sym, stop_px)
                return "would_trigger"
            except OrderRejected as e:
                status = "rejected"
                log.error("%s stop rejected (%s), attempt %d", sym, e, attempt + 1)
            except ExchangeUnavailable as e:
                log.error("%s stop placement unknown (%s) → read-back", sym, e)
            try:
                oo = self.x("open_orders", sym)
                prot = self.find_stop(amt, oo)
                if prot:
                    for o in oo:                              # now (and only now) drop our insufficient old stops
                        if (o["id"] != prot["id"] and str(o["client_id"]).startswith(self.cfg.cid_prefix)
                                and o["reduce_only"] and not o["close_position"]):
                            self._cancel_quiet(sym, o)
                    return "ok"
            except ExchangeError:
                oo = None
            if attempt + 1 < self.cfg.stop_attempts:
                self.sleep(self.cfg.stop_retry_delay_s)
        return status

    def protect(self, sym, amt, stop_px, cid_base) -> bool:
        """§8c L1 → L3(b). Stop re-placed (3 tries); rejected/would-trigger → close ONLY this position; if even that
        fails the position cannot be protected → flatten all + halt. Transient outage → keep retrying via reconcile
        (L3(c) after api_dead_s)."""
        j = self.st["pos"].get(sym)
        r = self.ensure_stop(sym, amt, stop_px, cid_base)
        if r == "ok":
            if j is not None and j.pop("unprotected", None):
                self.save()
            return True
        if j is not None:
            j["unprotected"] = j.get("unprotected") or self.clock()
            self.save()
        if r == "unavailable":
            log.error("%s stop not confirmed (exchange unavailable) — reconcile retries", sym)
            return False
        self.alert("손절 등록 실패 — 이 포지션만 정리", f"{sym} {amt} · 손절 {stop_px} · {r} · 다른 포지션 유지")
        if not self.close(sym, f"sl_failed ({r})") and not self.in_manual(sym) and sym in self.st["pos"]:
            self.emergency_flatten_all(f"unprotected {sym}")
        return False

    def check_unprotected_age(self):
        """§8c L1 bound for a stop whose placement stays UNKNOWN. protect() closes a position whose stop is rejected, but
        'unavailable' is only retried, and the L3(c) flatten needs the WHOLE API dead for api_dead_s: it never fires while
        other calls succeed. Runs every tick, whatever reconcile reached: an algo-order outage fails open_orders too
        (reconcile raises before its per-position checks), and a partly filled close can wait on user_trades before
        reconcile's closing retry. Our position without a confirmed stop for more than api_dead_s → close ONLY it,
        tried again at most every reconcile_s (also counting reconcile's own close attempts)."""
        if self.ban_left() > 0:                             # 418: nothing can be sent (queued actions run at unban)
            return
        now = self.clock()
        for sym, j in list(self.st["pos"].items()):
            t = j.get("unprotected")
            if (not t or self.in_manual(sym) or j.get("close_held") or j.get("reconcile_pending")
                    or now - float(t) <= self.cfg.api_dead_s or now - self._close_try.get(sym, 0.0) < self.cfg.reconcile_s):
                continue                                    # held journal: already read flat, its record is pending
            if not j.get("closing"):
                self.alert(f"손절 미확인 {self.cfg.api_dead_s / 60:g}분 지속 — 이 포지션만 정리",
                           f"{sym} {j['qty']} · 손절 {j['stop_px']} · 손절 등록·확인 계속 실패(시장가는 가능) · 다른 포지션 유지")
            self.close(sym, j.get("close_reason") or "stop_unconfirmed")

    # ───────────────────────── exits ─────────────────────────
    def close(self, sym, reason) -> bool:
        """Close the WHOLE position with reduceOnly MARKET orders until the exchange shows flat. The protective stop stays
        until flat is confirmed. A remainder (partial fill) is always closed in ONE order (no dust chunks)."""
        j = self.st["pos"].get(sym)
        if j is None or self.in_manual(sym):                # TA R4: never market-close a position the state file
            log.critical("close(%s, %s) refused: not in the state file (unknown positions are never closed by the bot)",
                         sym, reason)                       # does not hold — whatever the caller
            return False
        self._close_try[sym] = self.clock()
        if not j.get("closing"):
            j["closing"], j["close_reason"] = True, reason
            self.save()
        pc = self._pending_postonly(sym)
        if pc is not None:                                  # a resting post-only entry must not add after the close:
            it = self.st["intents"][pc]                     # it is cancelled FIRST; not confirmed → no close yet (the
            if it.get("v_quote"):
                self._withdraw_v(pc, it, "closing")
                return sym not in self.st["pos"]
            try:                                            # exchange stop stays), poll_postonly retries and closes
                o, done = self._cancel_entry(sym, it)
            except ExchangeError as e:
                log.error("%s close: post-only entry state unknown (%s) → close retried by poll", sym, e)
                return False
            if not done:
                return False
            if o is not None:
                self._postonly_fills(sym, pc, it, o)
            self.st["intents"].pop(pc, None)
            self.save()
        if self.ban_left() > 0:                             # 418: nothing can be sent → queued for the unban tick
            self._queued[sym] = "close"
            log.error("%s close (%s) queued: IP ban %.0fs left", sym, reason, self.ban_left())
            return False
        if j.get("v_quote"):
            try:
                return self._close_v(sym, j)
            except ExchangeError as e:
                self.alert(f"{sym} V 청산 확인 재시도", str(e))
                return False
        for attempt in range(self.cfg.exit_attempts):
            try:
                p0 = self.x("positions", self.cfg.symbols)
                amt = self._row_amt(p0, sym)
                if amt is None:
                    raise ExchangeError(f"{sym} missing from positions")
                if amt == 0:
                    self._after_flat(sym, j.get("close_reason", reason))
                    return True
                if not self._close_allowed(sym, j, amt, (p0.get(sym) or {}).get("entry")):
                    return False
                seq = int(j.get("exit_seq", 0))
                j["exit_seq"] = seq + 1
                if not j.get("exit_ref"):
                    try:
                        j["exit_ref"] = str(self.x("book", sym)["bid"])
                    except ExchangeError:
                        pass
                self.save()
                self.submit_market(sym, "SELL" if amt > 0 else "BUY", abs(amt), f"{j['cid']}x{seq}", reduce_only=True)
                p2 = self.x("positions", self.cfg.symbols)
                amt2 = self._row_amt(p2, sym)
                if amt2 is None:
                    raise ExchangeError(f"{sym} missing from positions")
                if amt2 == 0:
                    self._after_flat(sym, j.get("close_reason", reason))
                    return True
                if not self._close_allowed(sym, j, amt2, (p2.get(sym) or {}).get("entry")):
                    return False
                log.warning("%s exit left %s → closing the remainder in one order", sym, amt2)
            except ExchangeError as e:
                log.error("%s exit attempt %d failed: %s", sym, attempt + 1, e)
            self.sleep(self.cfg.exit_retry_delay_s)
        n = j.get("exit_fail_n", 0) + 1
        j["exit_fail_n"] = n
        self.save()
        if n == 1 or n % self.cfg.exit_alert_every == 0:
            self.alert(f"청산 미완료 — 계속 재시도 ({sym})", f"사유 {reason} · 거래소 손절 유지 · {n}회째")
        return False

    def _v_close_resolved(self, sym, j, history):
        """A pending market order may be retried only after three successful negative reads of its CID."""
        cid = j.get("v_close_pending")
        if not cid:
            return True
        try:
            order = self.x("get_order", sym, cid)
        except ExchangeError as e:
            j["v_close_absent"] = 0
            self.save()
            log.warning("%s V close %s lookup pending: %s", sym, cid, e)
            return False
        if order is None:
            j["v_close_absent"] = min(3, j.get("v_close_absent", 0) + 1)
            self.save()
            return j["v_close_absent"] >= 3 and not j.get("v_close_ack")
        j["v_close_absent"] = 0
        if (order.get("client_id") != cid or order.get("id") in (None, "", "None")
                or order.get("symbol") != sym or order.get("side") != self._cs(j)
                or order.get("reduce_only") is not True or order.get("type", "MARKET") != "MARKET"):
            self.save()
            return False
        j["v_close_ack"] = True
        self.save()
        if order.get("status") not in TERMINAL_ORDER:
            return False
        fills = [r for r in history.rows if str(r["order_id"]) == str(order["id"])]
        executed = sum((r["qty"] for r in fills), D(0))
        if (any(r["side"] != self._cs(j) or not self._fill_id(r) for r in fills)
                or order.get("executed_qty") not in (None, executed)
                or (not executed and order.get("executed_qty") is None)
                or (order["status"] == "FILLED" and (not executed or order.get("orig_qty") not in (None, executed)))):
            return False
        j.pop("v_close_pending")
        j.pop("v_close_ack", None)
        self.save()
        return True

    def _close_v(self, sym, j):
        """Persist each close CID, keep exchange protection, and attribute executions before any resend."""
        for submit in (True, False):
            row = self.x("positions", (sym,)).get(sym)
            if not row or row.get("amt") is None:
                return False
            history = self._v_journal_history(sym, j)
            if history is None:
                return False
            owned, exclusive, accounted = self._v_exposure(sym, j, row, history)
            orders = self.x("open_orders", sym)
            if not accounted:
                cap = D(0) if j.get("v_mixed") and j.get("v_close_pending") else D(j["qty"])
                self._remove_unsafe_v_exits(sym, j, row["amt"], cap, orders)
                return False
            resolved = self._v_close_resolved(sym, j, history)
            if not owned:
                if not self._sync_v_shared_exits(sym, j, orders, D(0), install=True) or not resolved:
                    return False
                j.pop("v_close_pending", None)
                self.save()
                if row["amt"] == 0:
                    self._after_flat(sym, j["close_reason"])
                else:
                    self._manual_takeover(sym, "V 보유분 소진 후 외부 포지션", f"거래소 {row['amt']}")
                return sym not in self.st["pos"]
            if not exclusive or j.get("v_mixed"):
                # A live SL and MARKET can both sell the manual remainder. An already in-flight
                # legacy close reserves its possible fill until its terminal state or proven absence.
                self._v_mixed_alert(sym, j, row["amt"], owned)
                reserved = D(0) if resolved else D(j.get("v_close_qty", j["entry_qty"]))
                self._sync_v_shared_exits(sym, j, orders, max(D(0), owned - reserved), install=True)
                if not j.get("v_close_deferred"):
                    j["v_close_deferred"] = True
                    self.save()
                    self.alert(f"{sym} 혼합 보유 시장가 청산 보류", f"V 수량 {owned} · 보호 주문 대조 · 수동 확인 필요")
                return False

            targets = [o for o in orders if o["client_id"] in self._bundle_order_ids(sym)
                       and o["type"] == "LIMIT" and o["reduce_only"]]
            if not self._cancel_v_orders(sym, targets):
                return False
            self._sync_v_stop(sym, j, orders, owned, exclusive=True)
            if not submit or not resolved:
                return False
            # A TP or SL may already have filled during the requests above.
            fresh = self.x("positions", (sym,)).get(sym)
            latest = self._v_journal_history(sym, j)
            if (not fresh or fresh.get("amt") is None or latest is None
                    or self._v_exposure(sym, j, fresh, latest) != (owned, True, True)):
                return False
            cid = j.get("v_close_pending")
            if not cid:
                seq = int(j.get("exit_seq", 0))
                cid = f"{j['cid']}x{seq}"
                j.update(exit_seq=seq + 1, v_close_pending=cid)
            j.update(v_close_absent=0, v_close_qty=str(owned))
            self.save()
            try:
                order = self.x("market", sym, self._cs(j), owned, cid, reduce_only=True)
            except OrderRejected as e:
                if e.code not in (*self.UNKNOWN_OUTCOME_CODES, -4116):
                    j.pop("v_close_pending", None)
                    self.save()
                raise
            if (order and order.get("client_id") == cid and order.get("id") not in (None, "", "None")
                    and order.get("symbol") == sym and order.get("side") == self._cs(j)
                    and order.get("reduce_only") is True):
                j["v_close_ack"] = True
                self.save()
        return False

    def _close_allowed(self, sym, j, amt, entry=None) -> bool:
        """C: a market close only for a position on the journal's side and no bigger than the journal qty. Other side
        → manual mode; bigger → only after reconcile judged it (foreign fill → manual mode, else qty updated)."""
        if j.get("v_quote") and not self._verify_v_position(sym, j, {"amt": amt, "entry": entry}):
            return False
        side = 1 if int(j.get("side", 1)) > 0 else -1
        moved = (entry is not None and D(entry) > 0 and j.get("pos_entry") is not None
                 and D(j["pos_entry"]) != D(entry))          # closed and reopened by hand between two reads
        if (amt > 0) == (side > 0) and abs(amt) <= D(j["qty"]) and not moved:
            return True
        log.critical("%s close refused: exchange %s @%s vs journal %s %s @%s", sym, amt, entry, side, j.get("qty"),
                     j.get("pos_entry"))
        self._foreign_guard(sym, j, amt, entry)
        self._dirty = True
        return False

    def _after_flat(self, sym, reason):
        """Cancel protective orders only after the freshest position read is still 0."""
        j = self.st["pos"].get(sym)
        if j is not None:
            verdict, _fresh = self.record_close(sym, reason)
            if verdict != "flat":
                return
        try:
            self._clean_reducing(sym, self.x("open_orders", sym))
        except ExchangeError as e:
            log.error("%s stale order query failed (reconcile retries): %s", sym, e)

    def _is_own_reducing(self, o):
        return (bool(self.cfg.cid_prefix) and str(o.get("client_id") or "").startswith(self.cfg.cid_prefix)
                and (o.get("reduce_only") or o.get("close_position")))

    def _clean_reducing(self, sym, orders):
        """Only a fresh exchange snapshot can release the cleanup hold. Never remove a pending entry's pre-arm."""
        pending = {f"{cid}p" for cid, it in self.st["intents"].items() if it.get("sym") == sym}
        def targets(rows):
            return [o for o in rows if self._is_own_reducing(o) and o["client_id"] not in pending]
        stale = targets(orders)
        watch = self.meta.setdefault("cleanup_due", {})
        if not stale:
            if sym in watch and not pending:
                del watch[sym]
                self.save()
            return []
        ids = [o["client_id"] for o in stale]
        if watch.get(sym) != ids:
            watch[sym] = ids
            self.save()                                       # dynamic symbol survives a crash after its journal closed
        try:
            fresh = self._row_amt(self.x("positions", (sym,)), sym)
        except ExchangeError as e:
            return [("positions", str(e)[:80])]
        if fresh != 0:
            return [("positions", "position no longer confirmed flat")]
        failed = []
        for o in stale:
            try:
                self.x("cancel", sym, o)
            except ExchangeError as e:
                failed.append((o["client_id"], str(e)[:80]))
        if not failed:
            try:
                left = targets(self.x("open_orders", sym))
                failed = [(o["client_id"], "exchange still lists the order") for o in left]
            except ExchangeError as e:
                failed = [("open_orders", str(e)[:80])]
        if not failed and not pending:
            watch.pop(sym, None)
            self.save()
        return failed

    def _residual_watch(self, sym, failed, foreign):
        """TA R3 alert (2026-10-29), flat coin only, alerts only: which orders get cancelled is unchanged. Counters live
        in memory (a restart starts a fresh count; at most one repeat per restart)."""
        if failed:
            n = self._r3_fail[sym] = self._r3_fail.get(sym, 0) + 1
            if n >= self.cfg.residual_alert_n and sym not in self._r3_alerted:
                self._r3_alerted.add(sym)
                self.alert(f"남은 주문 취소 실패 — {sym} 포지션 0 · 계속 재시도",
                           f"봇 주문 {', '.join(c for c, _ in failed)} · {n}회 연속 실패: {str(failed[0][1])[:80]}")
        else:
            self._r3_fail.pop(sym, None)
            if sym in self._r3_alerted:
                self._r3_alerted.discard(sym)
                self.notify(f"✅ 남은 주문 정리 완료 — {sym} 포지션 0 · 봇 주문 0", kind="recovery")
        live = {(sym, str(o["id"])) for o in foreign}
        self._foreign_seen = {k for k in self._foreign_seen if k[0] != sym or k in live}
        for o in foreign:
            if (sym, str(o["id"])) not in self._foreign_seen:
                self._foreign_seen.add((sym, str(o["id"])))
                self.alert(f"봇이 걸지 않은 주문 있음 — {sym} 포지션 0 · 자동 취소 안 함",
                           f"{o.get('type')} {o.get('side')} {o['client_id']} · 확인 후 직접 정리")

    # ───────────────────────── manual trades on a bot coin (user 2026-11-13) ─────────────────────────
    def in_manual(self, sym) -> bool:
        return sym in (self.meta.get("manual") or {})

    def _trade_t0(self, j, rows) -> int:
        """Earliest time a fill can belong to THIS trade: its entry order's first fill (rows of an earlier trade on the
        same coin are older), else the journal time."""
        eid = str(j.get("entry_order_id") or "")
        ts = [int(f.get("time") or 0) for f in rows if eid and str(f.get("order_id")) == eid]
        return min(ts) if ts else int(j.get("entry_fill_ms") or j.get("opened_ms") or 0)

    def _journal_trades(self, sym, j):
        start = int(j.get("opened_ms") or self.now_ms()) - 60_000
        if j.get("v_quote"):
            return self.x("user_trades", sym, start, complete=True)
        return self.x("user_trades", sym, start)

    def _foreign_rows(self, sym, j, *, closing: bool, with_own: bool = False):
        """Fills on `sym` since this trade's entry that no order of this trade made. closing=False: opening-side
        fills only (the bot's only opening order is the entry, so no own-id lookup). closing=True: every fill that is
        not the entry and not one of the trade's SL / TP / close orders. None = cannot tell (read failed, an own
        order id unresolved, or no entry order id to tell the entry apart) → the caller must not act on it."""
        none = (None, Decimal(0)) if with_own else None
        eid = str(j.get("entry_order_id") or "")
        if not eid:
            return none
        try:
            rows = self._dedupe_trade_ids(self._journal_trades(sym, j))
        except ExchangeError as e:
            log.error("%s foreign-fill check: user_trades failed: %s", sym, e)
            return none
        t0 = self._trade_t0(j, rows)
        rows = [f for f in rows if str(f.get("order_id")) != eid and int(f.get("time") or 0) >= t0]
        if not closing:
            return [f for f in rows if f.get("side") == ("BUY" if int(j.get("side", 1)) > 0 else "SELL")]
        problems: list = []
        own = self._own_exit_order_ids(sym, j, problems)
        if problems:
            log.error("%s foreign-fill check: own order ids unresolved (%s) → not judged", sym, problems[:3])
            return none
        ext = [f for f in rows if str(f.get("order_id")) not in own]
        if not with_own:
            return ext
        cs = self._cs(j)
        return ext, sum((D(f["qty"]) for f in rows if str(f.get("order_id")) in own and f.get("side") == cs), Decimal(0))

    def _foreign_guard(self, sym, j, amt, entry=None):
        """Nonzero exchange position on a journaled coin. None = it is this journal's position; 'manual' = taken
        over (manual mode); 'skip' = cannot tell this round → leave the coin alone (no close, no stop), retry.
        `entry` = the exchange position's entry price: it never changes on a reduction, so a different value than
        first seen means the position was closed and reopened (or added to) by an order the bot did not send."""
        side = 1 if int(j.get("side", 1)) > 0 else -1
        if (amt > 0) != (side > 0):                         # a reduceOnly bot order can never flip a position
            self._manual_takeover(sym, "거래소 포지션 방향이 봇 기록과 반대",
                                  f"기록 {'롱' if side > 0 else '숏'} {j.get('qty')} / 거래소 {amt}")
            return "manual"
        held = j.get("close_held") or j.get("reconcile_pending")
        moved = False
        if entry is not None and D(entry) > 0:
            if j.get("pos_entry") is None:
                j["pos_entry"] = str(entry)                 # first exchange read of this position
                self.save()
            elif D(j["pos_entry"]) != D(entry):
                moved = True
        if abs(amt) > D(j["qty"]) or held or moved:         # the bot never adds; a held journal was read flat
            if moved and not (abs(amt) > D(j["qty"]) or held) and self.now_ms() < int(j.get("mv_next_ms") or 0):
                return "skip"
            ext = self._foreign_rows(sym, j, closing=False)
            if ext is None:
                return "skip"
            if not ext and moved and not (abs(amt) > D(j["qty"]) or held):
                if int(j.get("mv_n") or 0) < 6:                 # fill not indexed yet? look again with backoff
                    self._backoff(j, "mv_n", "mv_next_ms")
                    self.save()
                    return "skip"
                log.warning("%s exchange entry %s != %s but no foreign fill after retries → accepted", sym, entry, j["pos_entry"])
                j["pos_entry"] = str(entry)
                j.pop("mv_n", None)
                j.pop("mv_next_ms", None)
                self.save()
            if ext:
                self._manual_takeover(sym, "봇 기록상 0이던 포지션이 다시 열림" if held else "봇 진입 주문이 아닌 체결로 포지션 변경",
                                      f"기록 {j.get('qty')} / 거래소 {amt} · " + self._rows_txt(ext))
                return "manual"
        return None

    @staticmethod
    def _rows_txt(rows) -> str:
        return "외부 체결 " + ", ".join(f"{f.get('side')} {D(f['qty']).normalize():f}@{D(f['price']).normalize():f}"
                                     for f in rows[:5]) + (f" 외 {len(rows) - 5}건" if len(rows) > 5 else "")

    def _manual_takeover(self, sym, why, detail="", *, flat=False):
        """The bot gives up `sym`: journal off st['pos'] at once (kept in meta.manual until booked), model told the
        trade is gone, bot SL / TP on the coin cancelled, one 🚨 (detected) + one 🔒 (locked). Idempotent."""
        man = self.meta.setdefault("manual", {})
        if sym in man:
            return
        now = self.now_ms()
        j = self.st["pos"].pop(sym, None)
        man[sym] = {"t_ms": now, "why": why, "detail": str(detail)[:300], "flat_since_ms": None,
                    "journal": j, "booked": j is None, "book_n": 0, "book_next_ms": 0}
        self._queued.pop(sym, None)
        self._breach_seen.pop(sym, None)
        self.st["unknown"].pop(sym, None)                   # manual mode replaces the unknown-position handling
        if j is not None:
            try:
                if self.strategy.on_live_closed(sym, j.get("model_entry_open"), "manual_close", now, self):
                    self.st["strategy"] = self.strategy.state
            except Exception as e:  # noqa: BLE001  the takeover itself must not fail on a model hook
                log.error("%s on_live_closed (manual) failed: %r", sym, e)
        self.save()
        log.critical("%s manual mode: %s | %s", sym, why, detail)
        self.alert(f"수동 거래 감지 — {sym} · {why}", detail or "-")
        n, failed = self._manual_cancel_bot_orders(sym)
        if flat:
            self._residual_watch(sym, failed, [])           # TA R3 count of a failing cancel on a flat coin
        mins = self.cfg.manual_release_s / 60
        self.notify(f"🔒 수동 모드 잠금 — {sym} · 봇은 이 코인에 진입·청산·손절·익절 주문을 내지 않음\n"
                    f"봇 보호주문 {n}개 취소" + (f" · 취소 실패 {len(failed)}개 (대조 루프가 재시도)" if failed else "")
                    + (" · 남은 포지션은 직접 관리" if j is not None else "")
                    + f"\n거래소 포지션 0이 {mins:g}분 이어지면 자동 해제", kind="manual")
        if j is not None:
            self._manual_book_safe(sym)

    def _manual_book_safe(self, sym):
        """_manual_book that never breaks the reconcile loop: an unexpected error is logged and retried with backoff."""
        try:
            self._manual_book(sym)
        except Exception:  # noqa: BLE001  accounting only; the lock and the cancels are already done
            log.exception("%s manual booking failed (retried with backoff)", sym)
            m = (self.meta.get("manual") or {}).get(sym)
            if m is None:
                return
            cid = (m.get("journal") or {}).get("cid")
            if cid and any(t.get("cid") == cid and t.get("reason") == "manual_close" for t in self.meta.get("trades", [])):
                m.update(booked=True, journal=None, booked_cid=cid)   # the record is in; only a later step failed
            else:
                self._backoff(m, "book_n", "book_next_ms")
            self.save()

    def _manual_cancel_bot_orders(self, sym, orders=None) -> tuple[int, list]:
        """Cancel the bot's own reducing orders (SL / TP / pre-arm) on a manual coin. Non-bot orders are never touched."""
        if orders is None:
            try:
                orders = self.x("open_orders", sym)
            except ExchangeError as e:
                log.error("%s manual mode: open orders read failed (retried by reconcile): %s", sym, e)
                return 0, [("open_orders", e)]
        pending = tuple(f"{c}p" for c in self.st["intents"])
        n, failed = 0, []
        for o in orders:
            c = str(o.get("client_id") or "")
            if self._is_own_reducing(o) and c not in pending:
                try:
                    self.x("cancel", sym, o)
                    n += 1
                except ExchangeError as e:
                    failed.append((c, e))
                    log.error("%s manual mode: cancel %s failed (retried): %s", sym, c, e)
        return n, failed

    def _manual_book(self, sym) -> bool:
        """Book the taken-over journal from the exchange fills: the closing-side fills since the entry (bot AND manual)
        in time order up to the opened qty. Read failure → retried with backoff while the coin stays manual."""
        m = (self.meta.get("manual") or {}).get(sym)
        if not m or m.get("booked") or not m.get("journal"):
            return True
        j = m["journal"]
        opened = int(j.get("opened_ms") or self.now_ms())
        try:
            rows = self._dedupe_trade_ids(self._journal_trades(sym, j))
            fund = self.x("income", sym, "FUNDING_FEE", opened)
        except ExchangeError as e:
            self._backoff(m, "book_n", "book_next_ms")
            self.save()
            log.error("%s manual booking: fill read failed (retried): %s", sym, e)
            return False
        eid = str(j.get("entry_order_id") or "")
        entry_fills = [self._as_fill(f) for f in self._entry_fills(j, rows, opened)]
        t0 = self._trade_t0(j, rows)
        cs = self._cs(j)
        want = self._opened_qty(j, entry_fills)
        stream = [f for f in j.get("stream_fills") or [] if f.get("side") in (None, cs)]
        cand = self._merge_exit_fills([f for f in rows if f.get("side") == cs and str(f.get("order_id")) != eid
                                       and int(f.get("time") or 0) >= t0], stream)
        cand = [f for f in cand if int(f.get("time") or 0) >= t0 and str(f.get("order_id")) != eid]
        cand.sort(key=lambda f: f["time"])
        exits, need = [], want
        for f in cand:                                      # up to the opened qty: a later manual round trip is not this trade
            if need <= 0:
                break
            if f["qty"] > need:
                k = need / f["qty"]
                f = dict(f, qty=need, commission=f["commission"] * k)   # flip fill: rp is the closed part already
            exits.append(f)
            need -= f["qty"]
        if need > 0 and int(m.get("book_n") or 0) < MANUAL_BOOK_TRIES:
            self._backoff(m, "book_n", "book_next_ms")      # closing fills short of the opened qty: maybe not indexed
            self.save()                                     # yet (or the rest is still his) → retry, then book as is
            log.warning("%s manual booking: exit fills %s < opened %s → retry", sym, want - need, want)
            return False
        own = self._own_exit_order_ids(sym, j)
        ext_q = sum((f["qty"] for f in exits if str(f["order_id"]) not in own), Decimal(0))
        self._book_close(sym, j, "manual_close", want, entry_fills, exits, fund, opened, model_hook=False,
                         extra={"external": True, "external_qty": f"{ext_q.normalize():f}", "manual_why": m.get("why"),
                                "exit_qty": f"{(want - need).normalize():f}", "qty_short": need > 0})
        m.update(booked=True, journal=None, booked_cid=j.get("cid"))
        self.save()
        return True

    def _backoff(self, d, n_key, next_key):
        n = int(d.get(n_key) or 0) + 1
        d[n_key] = n
        wait = min(self.cfg.reconcile_s * (2 ** min(n, 20)), max(self.cfg.hold_backoff_max_s, self.cfg.reconcile_s))
        d[next_key] = self.now_ms() + int(wait * 1000)
        return wait

    def _manual_tick(self, sym, amt, orders):
        """Reconcile step of a manual coin: no bot order except cancelling the bot's own leftovers, booking retried,
        release after manual_release_s of a 0 position."""
        m = self.meta["manual"][sym]
        if amt == 0:
            failed = self._clean_reducing(sym, orders)
            self._residual_watch(sym, failed, [])           # TA R3 (alerts only); the user's own orders: no alert
        else:
            self._manual_cancel_bot_orders(sym, orders)
        if not m.get("booked") and self.now_ms() >= int(m.get("book_next_ms") or 0):
            self._manual_book_safe(sym)
        if amt != 0:
            if m.get("flat_since_ms") is not None:
                m["flat_since_ms"] = None
                self.save()
            return
        if m.get("flat_since_ms") is None:
            m["flat_since_ms"] = self.now_ms()
            self.save()
        if failed or self.now_ms() - int(m["flat_since_ms"]) < self.cfg.manual_release_s * 1000:
            return
        self.meta["manual"].pop(sym, None)
        if not m.get("booked") and m.get("journal"):
            ub = self.meta.setdefault("manual_unbooked", [])
            ub.append({"sym": sym, "t_ms": self.now_ms(), "journal": m["journal"]})
            del ub[:-50]
        self.save()
        self.notify(f"✅ 수동 모드 해제 — {sym} 거래소 포지션 0이 {self.cfg.manual_release_s / 60:g}분 유지 · "
                    f"이 코인 봇 매매 재개" + (" · 수동 개입 거래 기록 미완료 (meta.manual_unbooked)"
                                          if not m.get("booked") and m.get("journal") else ""), kind="resume")

    def emergency_flatten_all(self, reason):
        """§8c L3 only: equity ≤ halt_fraction × C0 (−25 %), a position that stays unprotected after L1, or API dead > 5 min with an
        unprotected position → close ALL positions (reduceOnly MARKET) + halt."""
        self.halt(f"emergency: {reason}")
        self.alert("비상청산 — 전 포지션 정리 + 매매 중단", reason)
        for s in list(self.st["pos"]):                   # TA R4: only positions in the state file; unknown ones keep
            self.close(s, f"emergency ({reason})")          # their exchange stop and stay for manual handling
        if self.st["unknown"]:
            self.alert("비상청산 대상 아님 — 기록 없는 포지션은 그대로 둠 (손절 유지, 수동 처리)",
                       ", ".join(f"{s} {u.get('amt')} 손절 {u.get('stop_px')}" for s, u in self.st["unknown"].items()))

    # ───────────────────────── live log v1 (recording only; never raises, never sleeps, no REST) ─────────────────────────
    def bundle_decision(self, stage, *, minute, cid=None, **fields):
        """An observation, joined by strategy decision minute and candidate ID even on late exchange replies."""
        self._emit("decisions", lambda: dict(stage=stage, minute=minute, observed_ms=self.now_ms(), cid=cid,
                                              code_commit=self.events.commit, **fields))

    def _bundle_order_event(self, stage, intent, **fields):
        if intent and intent.get("bundle_cid"):
            self.bundle_decision(stage, minute=intent["T"] // 60000, cid=intent["bundle_cid"],
                                 sym=intent["sym"], side=intent.get("side", 1), order_group=intent["cid"], **fields)

    def _emit(self, kind, build) -> bool:
        """Build and append one log line. Any failure (unwritable path, disk full, writer bug, bad field) is caught here:
        journald error + daily `log_write_fail` count — trading code never sees it."""
        if self.events is None:
            return False
        try:
            self.events.write(kind, build())
            return True
        except Exception as e:  # noqa: BLE001  a log write must never block or delay trading
            log.error("%s log write failed (trading unaffected): %r", kind, e)
            self._day_count("log_write_fail")
            return False

    def _log_protection(self, sym, journal, key, observation, observed_ms=None):
        if self.events is None:
            return
        previous = self._logged_protection.setdefault(sym, {})
        row = dict(observation, trade_id=journal["cid"], coin=sym)
        if previous.get(key) != row and self._emit("protection", lambda: dict(
                row, observed_ms=self.now_ms() if observed_ms is None else observed_ms, code_commit=self.events.commit)):
            previous[key] = row

    def _day_count(self, key):
        """Per-UTC-day counters for the daily line (meta.log_day, last 3 days); persisted by the next state save."""
        if self.events is None:
            return
        try:
            day = datetime.fromtimestamp(self.now_ms() / 1000, timezone.utc).strftime("%Y-%m-%d")
            ld = self.meta.setdefault("log_day", {})
            for d in sorted(ld)[:-3]:
                ld.pop(d, None)
            c = ld.setdefault(day, {})
            c[key] = c.get(key, 0) + 1
        except Exception as e:  # noqa: BLE001
            log.error("log day count failed: %r", e)

    def _closed_flat_confirmed(self, sym, j) -> bool:
        """Drop a held journal from open risk only when this process has read the exchange position as 0.
        Nonzero, a failed read, or a restart (nothing confirmed yet) still counts. The row stays in st['pos'],
        so a new entry on that symbol is still refused."""
        return bool(isinstance(j, dict) and j.get("close_held") and sym in self._flat_confirmed)

    def _open_journals(self) -> list:
        return [j for sym, j in self.st["pos"].items()
                if isinstance(j, dict) and not self._closed_flat_confirmed(sym, j)]

    def _open_position_count(self) -> int:
        return len(self._open_journals()) + sum(1 for j in self.st["unknown"].values() if isinstance(j, dict))

    def _open_risk_pct(self) -> float:
        dflt = self.cfg.sizing.risk_pct / 100 * 2                    # same default as _open_book for unseen positions
        js = self._open_journals() + [j for j in self.st["unknown"].values() if isinstance(j, dict)]
        return sum(float(j.get("risk_frac", dflt)) for j in js) * 100

    def _log_skip(self, sym, reason, detail, signal_px=None, signal_ms=None, t=None):
        if self.events is None:
            return
        self._day_count("skips")
        sig = self._sig
        if self._bundle_signal_id and sig and sig[0] == sym:
            self.bundle_decision("engine_skip", minute=sig[2] // 60000, cid=self._bundle_signal_id, sym=sym,
                                 side=self._sig_side, reason=reason)
        if signal_px is None and sig and sig[0] == sym:
            signal_px, signal_ms = sig[1], sig[2]

        def build():
            now = self.now_ms() if t is None else t
            return {"time": now, "time_kst": kst(now), "coin": sym, "side": "short" if self._sig_side < 0 else "long",
                    "signal_price": None if signal_px is None else str(signal_px), "signal_time": signal_ms,
                    "reason": reason, "detail": str(detail)[:500],
                    "open_positions": self._open_position_count(), "open_risk_sum": round(self._open_risk_pct(), 6),
                    "code_commit": self.events.commit}
        self._emit("skips", build)

    def skip_note(self, sym, reason, detail="", signal_px=None):
        """Log-only skip (strategy-side reasons such as h7t `missed` / `bar_not_in_model`): skips file + daily count only —
        no skip_log, no KST skip counts, no alert, no state change."""
        log.info("log-only skip %s %s: %s", sym, reason, detail)
        self._log_skip(sym, reason, detail, signal_px)

    def _track_mark(self, ev):
        """MAE/MFE from the mark stream the bot already receives (in memory in the position journal; the regular state
        save persists it, so a restart resumes). A silence > stream_stale_s (incl. downtime) is recorded as a gap."""
        if self.events is None:
            return
        try:
            j = self.st["pos"].get(ev.sym)
            if not j:
                return
            t, last = int(ev.t), j.get("mk_last")
            if last is not None and t - int(last) > self.cfg.stream_stale_s * 1000:
                g = j.setdefault("mark_gaps", [])
                g.append([int(last), t])
                del g[:-50]
            if j.get("mk_lo") is None or ev.price < D(j["mk_lo"]):
                j["mk_lo"] = str(ev.price)
            if j.get("mk_hi") is None or ev.price > D(j["mk_hi"]):
                j["mk_hi"] = str(ev.price)
            j["mk_last"] = max(t, int(last or 0))
            self._track_earlycut(j, t, ev.price)
        except Exception as e:  # noqa: BLE001
            log.error("mark tracking failed: %r", e)

    def _track_earlycut(self, j, t, px):
        """Record-only 4 h early-cut flag (TA 2026-11-02; no trading effect, never touches orders): favourable mark extreme
        in the first 4 h after the entry fill, the first mark at/after the 4 h mark and whether TP1 had filled by then."""
        t_in = int(j.get("entry_fill_ms") or j.get("opened_ms") or 0)
        if not t_in or "earlycut_px_at_4h" in j:
            return
        if t - t_in < EARLYCUT_MS:
            f = j.get("earlycut_fav")
            if f is None or (px > D(f) if int(j.get("side", 1)) > 0 else px < D(f)):
                j["earlycut_fav"] = str(px)
        else:
            j.update(earlycut_px_at_4h=str(px), earlycut_t_4h=t,
                     earlycut_tp1_at_4h=bool(j.get("tp1_done") and (j.get("tp") or {}).get("tp1")))

    def _note_exit_order(self, ev):
        """Exit order type + raw order id from ORDER_TRADE_UPDATE fills the stream already delivers; the fill itself is
        kept too (record_close falls back to it when userTrades lags the close, live SOL 2026-11-02/03)."""
        if not isinstance(ev, OrderUpdate):
            return
        try:
            r, j = ev.raw, self.st["pos"].get(ev.sym)
            if j and r.get("x") == "TRADE" and r.get("S") == ("SELL" if int(j.get("side", 1)) > 0 else "BUY"):
                xs = j.setdefault("exit_orders", [])
                xs.append({"id": str(r.get("i")), "client_id": r.get("c"), "type": r.get("o"), "orig_type": r.get("ot"),
                           "status": r.get("X"), "time": r.get("T")})
                del xs[:-20]
                if D(r.get("l") or 0) > 0:
                    fs = j.setdefault("stream_fills", [])
                    fs.append({"order_id": str(r.get("i")), "trade_id": str(r.get("t")), "client_id": r.get("c"),
                               "side": r.get("S"), "price": str(r.get("L")), "qty": str(r.get("l")),
                               "commission": str(r.get("n") or 0), "realized_pnl": str(r.get("rp") or 0),
                               "time": int(r.get("T") or 0)})
                    del fs[:-40]
                # durable before the next reconcile: a restart must still see fills the stream already delivered
                self.save()
        except Exception as e:  # noqa: BLE001
            log.error("exit order note failed: %r", e)

    def _loss_to_stop(self, qty, fill, stop, side: int = 1):
        """Same loss model as sizing.py / the entry alert: stop distance + round-trip taker fees + both slippages."""
        sz = self.cfg.sizing
        return qty * side * (fill - stop) + qty * fill * (2 * TAKER_FEE + D(sz.entry_slippage) + D(sz.stop_slippage))

    def _trade_line(self, j, rec, entry_fills, exit_fills, t_x) -> dict:
        q = lambda x, e: None if x is None else str(x.quantize(Decimal(e)))   # noqa: E731
        s = int(j.get("side", 1))
        qty, fill = D(rec["entry_qty"]), D(j["entry_px"])        # ptp-short: the ENTRY qty, not the remainder
        stop0 = D(rec["init_stop_px"])
        sig = D(j["signal_px"]) if j.get("signal_px") is not None else None
        raw = rec["reason"].split(" ")[0]
        kind = EXIT_KIND.get(raw, "halt" if raw.startswith("emergency") else "other")
        # slippage of the LAST exit leg vs the trigger of the order that filled it: TP1/TP2 price for a TP, the stop
        # price live at the close (the BE stop after the move) for the stop, the book ref for our market exits.
        # Not the qty-weighted average of all legs vs the stop (that mixed the TP1 leg in).
        legs, tp = rec.get("exit_legs") or [], j.get("tp") or {}
        last = max(legs, key=lambda g: g["time"] or 0) if legs else None
        xpx = D(last["price"]) if last else D(rec["exit_px"])
        lcid = {str(x["id"]): str(x.get("client_id") or "") for x in j.get("exit_orders") or []}.get(
            str(last["order_id"]) if last else "", "")
        suf = lcid[len(j["cid"]):] if lcid.startswith(j["cid"]) else ""
        if suf in ("t1", "t2") and tp.get("tp" + suf[1]):
            ref = D(tp["tp" + suf[1]])
        elif suf == "p" or (suf[:1] == "s" and suf[1:].isdigit()) or (not suf and kind == "exchange_close"):
            ref = D(j["stop_px"])
        else:
            ref = D(j["exit_ref"]) if j.get("exit_ref") else None
        t_in = max((f["time"] for f in entry_fills), default=None) or j.get("entry_fill_ms")
        t_out = t_x if exit_fills else None
        xs = j.get("exit_orders") or []
        lo, hi = j.get("mk_lo"), j.get("mk_hi")
        adv, fav = (lo, hi) if s > 0 else (hi, lo)
        mae = s * (fill - D(adv)) / fill if adv is not None else None
        mfe = s * (D(fav) - fill) / fill if fav is not None else None
        per_r = abs(fill - stop0) / fill if stop0 != fill else None    # 1 R (= the record R unit) as a fraction of entry
        net = D(rec["net"])
        ef, e4 = j.get("earlycut_fav"), j.get("earlycut_px_at_4h")
        mfe4 = max(Decimal(0), s * (D(ef) - fill) / fill / per_r) if ef is not None and per_r else (Decimal(0) if per_r else None)
        fire = None if e4 is None or mfe4 is None else bool(
            not j.get("earlycut_tp1_at_4h") and mfe4 < Decimal("0.5") and s * (D(e4) - fill) < 0)
        return {
            "trade_id": j["cid"], "coin": rec["sym"], "side": "long" if s > 0 else "short",
            **({"h_exit": j["h_exit"]} if "h_exit" in j else {}),
            "path": {"q0": "normal"}.get(j.get("path"), j.get("path")),
            "signal_time": j.get("signal_ms"), "signal_time_kst": kst(j.get("signal_ms")),
            "signal_price": None if sig is None else str(sig),
            "entry_order_time": j.get("order_ms"), "entry_fill_time": t_in, "entry_fill_time_kst": kst(t_in),
            "entry_fill_price": str(fill), "entry_slip_bp": q(s * (fill - sig) / sig * 10000, "0.01") if sig else None,
            "qty": str(qty), "notional": str(qty * fill), "leverage": j.get("lev"), "wallet_at_entry": j.get("wallet_at_entry"),
            "stop_price": str(stop0), "stop_dist_frac": q(s * (fill - stop0) / fill, "0.000001"),
            "stop_confirmed_time": j.get("stop_confirmed_ms"), "stop_confirmed_time_kst": kst(j.get("stop_confirmed_ms")),
            "planned_risk_pct": j.get("risk_pct_used"),
            "actual_risk_pct": rec["actual_risk_pct"],                 # incl. round-trip fees + slippage model
            "price_risk_pct": q(qty * abs(fill - stop0) / D(j["wallet_at_entry"]) * 100, "0.0001")
            if j.get("wallet_at_entry") and D(j["wallet_at_entry"]) > 0 else None,   # qty x |entry - initial stop| only
            "open_risk_sum_after_entry": None if j.get("open_risk_after") is None else round(float(j["open_risk_after"]) * 100, 6),
            "same_side_open_count": j.get("same_side_open"),
            "exit_time": t_out, "exit_time_kst": kst(t_out), "exit_price": str(xpx),
            "exit_reason": kind, "exit_reason_raw": rec["reason"],
            "exit_order_type": (xs[-1].get("orig_type") or xs[-1].get("type")) if xs else None,
            "exit_order_ids": [x["id"] for x in xs],
            "exit_slip_bp": q(s * (ref - xpx) / ref * 10000, "0.01") if ref and xpx > 0 else None,
            "exit_slip_ref": None if ref is None else str(ref),
            "fee_entry": str(sum((f["commission"] for f in entry_fills), Decimal(0))),
            "fee_exit": str(sum((f["commission"] for f in exit_fills), Decimal(0))),
            "funding_sum": rec["funding"], "pnl_gross": rec["gross"], "pnl_net": rec["net"],
            "R_net": q(net / (qty * abs(fill - stop0)), "0.0001") if stop0 != fill and qty > 0 else None,   # = record R
            "entry_qty": rec["entry_qty"], "remaining_qty": rec["remaining_qty"], "tp1_qty": rec["tp1_qty"],
            "tp1_frac_actual": rec["tp1_frac_actual"], "exit_legs": rec["exit_legs"], "exit_price_avg": rec["exit_px_avg"],
            "hold_minutes": round(((t_out or rec["closed_ms"]) - (t_in or rec["opened_ms"])) / 60000, 2),
            "MFE_frac": q(mfe, "0.000001") if mfe is not None else None,
            "MAE_frac": q(mae, "0.000001") if mae is not None else None,
            "MFE_R": q(mfe / per_r, "0.0001") if mfe is not None and per_r else None,
            "MAE_R": q(mae / per_r, "0.0001") if mae is not None and per_r else None,
            "mae_mfe_source": "mark", "mark_gaps": j.get("mark_gaps", []),
            "earlycut_would_fire": fire, "earlycut_px_at_4h": e4, "earlycut_t_4h": j.get("earlycut_t_4h"),   # record-only
            "earlycut_tp1_at_4h": j.get("earlycut_tp1_at_4h"), "mfe_R_4h": q(mfe4, "0.0001") if mfe4 is not None else None,
            "fills_source": rec["source"], "code_commit": self.events.commit}

    def _daily_line(self):
        """One line per UTC day, written on the first tick after 00:00 UTC for the day that just ended (the 📊 summary
        stays on KST). Peak wallet is sampled from the reconciled wallet."""
        if self.events is None:
            return
        try:
            now = self.now_ms()
            day = datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d")
            w = self.meta.get("wallet")
            if w is not None and (self.meta.get("peak_wallet") is None or D(w) > D(self.meta["peak_wallet"])):
                self.meta["peak_wallet"] = str(w)
            last = self.meta.get("log_daily_utc")
            self.meta["log_daily_utc"] = day
            if last is None or last == day:
                return
        except Exception as e:  # noqa: BLE001
            log.error("daily log failed: %r", e)
            return
        self._emit("daily", lambda: self._daily_rec(last, now))

    def _daily_rec(self, day, now) -> dict:
        c = self.meta.get("log_day", {}).get(day, {})
        w, pk = self.meta.get("wallet"), self.meta.get("peak_wallet")
        try:
            if self.cfg.daily_loss_halt:                 # distance to the current day −10 % line (00:00 UTC baseline)
                eq, thr = self._daily_equity()
            else:
                _, eq, thr = self.drawdown_breached()
            dist = str(((eq - thr) / eq * 100).quantize(Decimal("0.01"))) if eq and thr is not None else None
        except Exception:  # noqa: BLE001
            eq, dist = self.meta.get("equity"), None
        ops = []
        for sym, j in list(self.st["pos"].items()) + list(self.st["unknown"].items()):
            if sym in self.st["pos"] and self._closed_flat_confirmed(sym, j):
                continue                                    # flat, waiting on fills: not an open position
            m, e, n = self.marks.get(sym), j.get("entry_px"), j.get("qty") or j.get("amt")
            u = (D(m) - D(e)) * D(n) * int(j.get("side", 1)) if m is not None and e and n else None
            ops.append({"coin": sym, "side": "long" if int(j.get("side", 1)) > 0 else "short", "qty": n,
                        "uPnL": None if u is None else str(u), "known": sym in self.st["pos"]})
        trades = sum(1 for r in self.meta.get("trades", [])
                     if datetime.fromtimestamp(int(r.get("closed_ms", 0)) / 1000, timezone.utc).strftime("%Y-%m-%d") == day)
        return {"date": day, "time": now, "time_kst": kst(now), "wallet": w, "equity": self.meta.get("equity"),
                "open_positions": ops, "open_risk_sum": round(self._open_risk_pct(), 6),
                "drawdown_from_peak": str(((D(pk) - D(w)) / D(pk) * 100).quantize(Decimal("0.01"))) if w and pk and D(pk) > 0 else None,
                "distance_to_halt": dist, "trades_today": trades, "skips_today": c.get("skips", 0),
                "incidents": c.get("incidents", 0), "log_write_fail": c.get("log_write_fail", 0),
                "code_commit": self.events.commit}

    @staticmethod
    def _opened_qty(j, entry_fills) -> Decimal:
        """Opened size the close must cover.

        ``entry_qty`` when the journal has it. Otherwise the opening-side fills: legacy rows from before that field
        keep only the post-TP1 remainder in ``j['qty']``, and using that remainder makes a complete close look
        over-filled. The journal qty is the last resort, when those entry fills are not in the read.
        """
        if j.get("entry_qty") not in (None, ""):
            return D(j["entry_qty"])
        got = sum((D(f["qty"]) for f in entry_fills), Decimal(0))
        return got if got else D(j["qty"])

    @staticmethod
    def _entry_fills(j, fills, opened) -> list:  # noqa: ARG004  opened kept so callers stay stable
        """Entry fills are the entry order's rows only. A time window would pull in a neighbor's trade."""
        eid = j.get("entry_order_id")
        if not eid:
            return []
        return [f for f in fills if str(f.get("order_id")) == str(eid)]

    def _own_exit_order_ids(self, sym, j, problems: list | None = None) -> set[str]:
        """Exchange order ids of THIS trade's SL / TP / close orders. Not a time window. `problems` (optional) collects
        lookups that failed or a filled conditional order whose resulting order id is not known yet: the id set is
        then incomplete, so a fill outside it is not proof of a foreign order."""
        ids = set()
        base = str(j.get("cid") or "")

        def _keep(oid, client) -> bool:
            if oid in (None, "", "None"):
                return False
            c = str(client or "")
            return (not c) or (bool(base) and c.startswith(base))

        for o in (j.get("exit_orders") or []) + (j.get("own_orders") or []):
            if _keep(o.get("id"), o.get("client_id")):
                ids.add(str(o["id"]))
        for f in j.get("stream_fills") or []:
            if _keep(f.get("order_id"), f.get("client_id")):
                ids.add(str(f["order_id"]))
        cid = str(j.get("cid") or "")
        if not cid:
            return ids
        tp = j.get("tp") or {}
        cids = [f"{cid}p"]
        for leg, key in (("t1", "tp1"), ("t2", "tp2")):
            rev = j.get("tp_revisions", {}).get(leg, {}).get("rev", 0)
            if tp.get(key) or rev:
                cids.extend(self._tp_cid(j, leg, i) for i in range(rev + 1))
        cids += [f"{cid}s{i}" for i in range(int(j.get("stop_seq") or 0))]
        cids += [f"{cid}x{i}" for i in range(int(j.get("exit_seq") or 0))]
        for c in cids:
            if _v_exit(j) and c.startswith(f"{cid}t"):
                try:
                    order = self.x("get_order", sym, c)
                    if order:
                        ids.add(str(order["id"]))
                    elif problems is not None and j.get("tp1_done") and c == self._tp_cid(j, "t1"):
                        problems.append(f"limit {c}: filled per journal, order not found")
                except ExchangeError as e:
                    if problems is not None:
                        problems.append(f"limit {c}: {str(e)[:60]}")
                continue
            try:
                st = self.x("algo_order", sym, c)
            except ExchangeError as e:
                st = None
                if problems is not None:
                    problems.append(f"algo {c}: {str(e)[:60]}")
            if isinstance(st, dict) and st.get("order_id") not in (None, "", "None", "0", 0):
                ids.add(str(st["order_id"]))
            elif problems is not None and isinstance(st, dict) and (
                    D(st.get("executed_qty") or 0) > 0 or str(st.get("status") or "") in ("TRIGGERED", "FINISHED", "TRIGGERING")):
                problems.append(f"algo {c}: fired, order id unknown")
            elif (problems is not None and st is None and c == self._tp_cid(j, "t1") and j.get("tp1_done")
                  and "t1" not in j.get("tp_market_cids", {})
                  and not any(str(o.get("client_id") or "") == c
                              for o in (j.get("exit_orders") or []) + (j.get("stream_fills") or []))):
                problems.append(f"algo {c}: TP1 filled per journal, order not found")   # its fill cannot be told apart
            try:
                od = self.x("get_order", sym, c)
            except ExchangeError as e:
                od = None
                if problems is not None:
                    problems.append(f"order {c}: {str(e)[:60]}")
            if isinstance(od, dict) and od.get("id") not in (None, "", "None"):
                ids.add(str(od["id"]))
        return ids

    @staticmethod
    def _row_amt(pos, sym):
        """Explicit amount from a positions snapshot, or None when `sym` is absent. Absence is unknown, not flat."""
        row = pos.get(sym) if isinstance(pos, dict) else None
        if not isinstance(row, dict) or row.get("amt") is None:
            return None
        return row["amt"]

    def _position_amt(self, sym):
        """(amount, ok). A failed read, or a symbol missing from the response, clears the flat confirmation so the
        journal counts in risk again. Only an explicit amount of 0 is flat."""
        try:
            syms = tuple(dict.fromkeys((*self.cfg.symbols, sym)))
            pos = self.x("positions", syms)
        except ExchangeError:
            self._flat_confirmed.discard(sym)
            return None, False
        amt = self._row_amt(pos, sym)
        if amt is None:
            self._flat_confirmed.discard(sym)
            return None, False
        if amt == 0:
            self._flat_confirmed.add(sym)
        else:
            self._flat_confirmed.discard(sym)
        return amt, True

    def _mark_pending(self, sym, j, reason, why):
        """Fills are not safe to book (missing trade id, or this trade's own orders over-filled). Stay open."""
        j["close_held"] = True
        j["reconcile_pending"] = True
        self._backoff(j, "hold_backoff_n", "hold_next_ms")
        j.setdefault("close_reason", reason)
        n = int(j.get("pending_n") or 0) + 1
        j["pending_n"] = n
        log.error("%s close reconcile pending: %s", sym, why)
        if n == 1 or n % CLOSE_HOLD_MAX == 0:
            self.alert(f"청산 대조 보류 — {sym}", f"{why} · {n}회 대조")
        self.save()

    @classmethod
    def _dedupe_trade_ids(cls, fills) -> list:
        """One REST row per trade id. A duplicated id would be counted as extra quantity."""
        seen = set()
        out = []
        for f in fills:
            tid = cls._fill_id(f)
            if tid:
                if tid in seen:
                    continue
                seen.add(tid)
            out.append(f)
        return out

    @staticmethod
    def _fill_id(f) -> str:
        tid = str(f.get("trade_id") or "")
        return "" if tid in ("", "None", "0") else tid

    @classmethod
    def _as_fill(cls, f) -> dict:
        return {"order_id": str(f["order_id"]), "trade_id": cls._fill_id(f), "side": f.get("side"),
                "price": D(f["price"]), "qty": D(f["qty"]), "commission": D(f.get("commission") or 0),
                "realized_pnl": D(f.get("realized_pnl") or 0), "time": int(f.get("time") or 0),
                "client_id": f.get("client_id")}

    @classmethod
    def _merge_exit_fills(cls, rest, stream) -> list:
        """Union userTrades with user-stream fills by trade id.

        A remainder often fills as several partials of one order (SOL 2026-11-02, order 254785178715, four trade ids).
        Dropping every stream fill whose order id is already in userTrades throws away the slices REST has not indexed
        yet. Trade ids make the union exact. Rows with no trade id keep the older rule: use the stream's fills for
        that order only when they cover strictly more quantity (a partial REST slice, the stream saw the whole order).
        """
        rest_f = [cls._as_fill(f) for f in rest]
        seen, stream_f = set(), []
        for f in stream or []:
            g = cls._as_fill(f)
            if g["trade_id"]:
                if g["trade_id"] in seen:
                    continue
                seen.add(g["trade_id"])
            stream_f.append(g)
        rest_ids = {f["trade_id"] for f in rest_f if f["trade_id"]}
        rest_by, stream_by = {}, {}
        for f in rest_f:
            rest_by.setdefault(f["order_id"], []).append(f)
        for f in stream_f:
            stream_by.setdefault(f["order_id"], []).append(f)
        out = list(rest_f)
        for oid, sfs in stream_by.items():
            rfs = rest_by.get(oid)
            if not rfs:
                out.extend(sfs)
                continue
            if any(f["trade_id"] for f in rfs):
                out.extend(f for f in sfs if f["trade_id"] and f["trade_id"] not in rest_ids)
                continue
            if sum((f["qty"] for f in sfs), Decimal(0)) > sum((f["qty"] for f in rfs), Decimal(0)):
                out = [f for f in out if f["order_id"] != oid]
                out.extend(sfs)
        return out

    def _hold_close(self, sym, j, opened_qty, closed_qty, reason, *, fetch_failed=False):
        """Leave the position journal open and warn once. The next reconcile reads again.

        An under-qty hold counts toward CLOSE_HOLD_MAX. A failed userTrades or income read does not: that gap must
        not commit on a timer with entry fees or funding missing.
        """
        j["close_held"] = True
        j.setdefault("close_reason", reason)                 # halt / signal / time_exit survive the next reconcile
        if not fetch_failed:                                 # D: a gap that persists → next re-read later and later
            self._backoff(j, "hold_backoff_n", "hold_next_ms")   # (a failed read is cheap and retried as before)
        if fetch_failed:
            log.error("%s close record held: fill read failed (exit %s, opened %s)", sym, closed_qty, opened_qty)
        else:
            n = int(j.get("close_hold_n") or 0) + 1
            j["close_hold_n"] = n
            log.error("%s close record held: exit qty %s != opened qty %s", sym, closed_qty, opened_qty)
            if n == 1 or n % CLOSE_HOLD_MAX == 0:
                self.alert(f"청산 기록 보류 — {sym} 체결 수량 미확정",
                           f"열린 {opened_qty.normalize():f} · 청산 체결 {closed_qty.normalize():f}"
                           f" · 종료로 기록하지 않음 · {n}회 대조")
        if fetch_failed and not j.get("close_incomplete_alerted"):
            j["close_incomplete_alerted"] = True
            self.alert(f"청산 기록 보류 — {sym} 체결 조회 실패",
                       f"열린 {opened_qty.normalize():f} · 청산 체결 {closed_qty.normalize():f}"
                       f" · 종료로 기록하지 않음 · 다음 대조에서 다시 조회")
        self.save()

    def record_close(self, sym, reason):
        """Book the close, or leave the journal open.

        Returns ``("flat", 0)`` only when the freshest position read is 0 (the caller may cancel protective
        orders), ``("open", amt)`` when that read is nonzero, or ``("unknown", None)`` when it failed. A later
        nonzero or a failed read is not a flat confirmation, and it must not be followed by a cancel.
        """
        j = self.st["pos"].get(sym)
        if not j:
            return "flat", Decimal(0)
        opened = int(j.get("opened_ms", self.now_ms()))
        amt, ok = self._position_amt(sym)
        if not ok:
            return "unknown", None
        if amt != 0:
            return "open", amt
        fund, entry_fills, raw_exit, fills = [], [], [], []
        problems: list = []
        own = self._own_exit_order_ids(sym, j, problems)
        stream = [f for f in (j.get("stream_fills") or []) if str(f.get("order_id")) in own]
        # the closing fill can lag userTrades (live SOL 2026-11-01). The first attempt re-reads query_retries times;
        # once the journal is already held, one poll per reconcile so other symbols are not stalled on the sleeps.
        retries = 1 if j.get("close_held") else self.cfg.query_retries
        try:
            for i in range(retries):
                if i:
                    self.sleep(self.cfg.query_delay_s)
                raw_rows = self._journal_trades(sym, j)
                # Before dedupe or the REST/stream merge: an own-order row with no trade id is not bookable,
                # even when another row of that same order already has an id (the merge would drop the id-less one).
                raw_own = [f for f in raw_rows if str(f.get("order_id")) in own]
                if any(not self._fill_id(f) for f in raw_own) or any(not self._fill_id(f) for f in stream):
                    self._mark_pending(sym, j, reason, "체결 id 없는 청산 체결 · 손익 기록 안 함")
                    return "flat", Decimal(0)
                fills = self._dedupe_trade_ids(raw_rows)
                entry_fills = self._entry_fills(j, fills, opened)
                raw_exit = [f for f in fills if str(f.get("order_id")) in own]
                want = self._opened_qty(j, entry_fills)
                got = self._merge_exit_fills(raw_exit, stream)
                if got and not any(not self._fill_id(f) for f in got) and sum((f["qty"] for f in got), Decimal(0)) == want:
                    break
            fund = self.x("income", sym, "FUNDING_FEE", opened)
        except ExchangeError as e:
            log.error("%s fills fetch failed, close record held: %s", sym, e)
            want = self._opened_qty(j, entry_fills)
            closed = sum((f["qty"] for f in self._merge_exit_fills(raw_exit, stream)), Decimal(0))
            self._hold_close(sym, j, want, closed, reason, fetch_failed=True)
            return "flat", Decimal(0)                         # the position read was 0; the fill read is what failed
        want = self._opened_qty(j, entry_fills)
        exit_fills = self._merge_exit_fills(raw_exit, stream)
        if any(not self._fill_id(f) for f in exit_fills):
            self._mark_pending(sym, j, reason, "체결 id 없는 청산 체결 · 손익 기록 안 함")
            return "flat", Decimal(0)
        closed_qty = sum((f["qty"] for f in exit_fills), Decimal(0))
        if closed_qty > want:
            self._mark_pending(sym, j, reason,
                               f"이 거래 주문 체결 {closed_qty.normalize():f} > 열린 {want.normalize():f} · 손익 기록 안 함")
            return "flat", Decimal(0)
        if closed_qty < want:
            # user 2026-11-13: the rest was closed by an order the bot did not send (a manual close) → manual mode,
            # booked from the exchange fills, instead of holding the journal open forever
            eid = str(j.get("entry_order_id") or "")
            if eid and not problems:
                t0 = self._trade_t0(j, fills)
                ext = [f for f in fills if str(f.get("order_id")) not in own and str(f.get("order_id")) != eid
                       and int(f.get("time") or 0) >= t0]
                if ext and self._tp1_lag(j, Decimal(0), ext):
                    # A whole-qty TP1 filled but its status still lags:
                    # keep the journal open and read again; once the TP shows its fill it is booked as take_profit
                    j["close_held"] = True
                    j.setdefault("close_reason", reason)
                    self._backoff(j, "hold_backoff_n", "hold_next_ms")
                    self.save()
                    log.warning("%s flat by fills matching our whole-qty TP1, TP status not updated yet → retried", sym)
                    return "flat", Decimal(0)
                if ext:
                    self._manual_takeover(sym, "봇 주문이 아닌 체결로 청산됨",
                                          f"열린 {want.normalize():f} · 봇 청산 {closed_qty.normalize():f} · " + self._rows_txt(ext),
                                          flat=True)
                    return "flat", Decimal(0)
            self._hold_close(sym, j, want, closed_qty, reason)   # stays open; the bound only re-alerts
            return "flat", Decimal(0)
        base = j["cid"]
        stops = [base + "p", *(f"{base}s{i}" for i in range(int(j.get("stop_seq", 0))))]
        self.meta.setdefault("cleanup_due", {})[sym] = stops + [self._tp_cid(j, "t1"), self._tp_cid(j, "t2")]
        self.st["pos"].pop(sym, None)
        self._book_close(sym, j, reason, want, entry_fills, exit_fills, fund, opened)
        return "flat", Decimal(0)

    def _book_close(self, sym, j, reason, want, entry_fills, exit_fills, fund, opened, *, model_hook=True, extra=None):
        """Trade record + 🔵/🔴 + trade log line of a closed journal (already off st['pos'])."""
        gross = sum((f["realized_pnl"] for f in exit_fills), Decimal(0))
        fees = sum((f["commission"] for f in entry_fills + exit_fills), Decimal(0))
        funding = sum((r["amount"] for r in fund), Decimal(0))
        xq = sum((f["qty"] for f in exit_fills), Decimal(0))
        xpx = sum((f["price"] * f["qty"] for f in exit_fills), Decimal(0)) / xq if xq else Decimal(0)
        net = gross - fees + funding
        # ptp-short: 1R = ENTRY qty x |entry - INITIAL stop| (TP1 shrinks j["qty"]; the BE move changes j["stop_px"]);
        # journals from before this change have no entry_qty -> the entry order fills, then the journal qty
        eq = want                                              # opened size (legacy: opening fills, not the post-TP1 remainder)
        e0, stop0 = D(j["entry_px"]), D(j.get("stop_px_entry") or j["stop_px"])
        risk = eq * abs(e0 - stop0)
        w0 = D(j.get("wallet_at_entry") or "0")
        tp1q = D(j["tp"]["q1"]) if j.get("tp1_done") and j.get("tp") else Decimal(0)
        legs = {}
        for f in exit_fills:                                     # one leg per exit order (TP1 / TP2 / stop / close)
            g = legs.setdefault(str(f["order_id"]), [Decimal(0), Decimal(0), f["time"]])
            g[0] += f["qty"]
            g[1] += f["price"] * f["qty"]
            g[2] = max(g[2], f["time"])
        nz = lambda x: f"{x.normalize():f}"                    # noqa: E731
        exit_legs = [{"order_id": k, "price": nz(g[1] / g[0]), "qty": nz(g[0]), "time": g[2]} for k, g in legs.items() if g[0]]
        # which exit order filled each leg (stream exit_orders / stream fills); a flat-at-reconcile close has no
        # close_reason / exit_fill and used to default to "stop_loss" even when TP2 or the BE stop closed it
        cids = {str(o.get("id")): o.get("client_id") or "" for o in (j.get("exit_orders") or []) + [
            {"id": f["order_id"], "client_id": f.get("client_id")} for f in j.get("stream_fills") or []]}
        suf = lambda k: cids.get(k, "")[len(j["cid"]):] if cids.get(k, "").startswith(j["cid"]) else ""   # noqa: E731
        # a held default of stop_loss must still be reclassified from the last leg; a real stored reason must not
        if (exit_legs and reason == "stop_loss" and not j.get("exit_fill")
                and j.get("close_reason") in (None, "", "stop_loss")):
            last_suf = suf(max(exit_legs, key=lambda g: g["time"] or 0)["order_id"])
            if last_suf.startswith("t"):
                reason = "take_profit"
            elif j.get("trailed") and (last_suf.startswith("s") or not last_suf):
                reason = "trail_stop"       # after a trailing move the only stop left is the trailed stop
            elif j.get("be_done") and (last_suf.startswith("s") or not last_suf):
                reason = "be_stop"          # after the BE move the only stop left is the BE stop (no stream: algo fill cid unknown)
        rec = {"sym": sym, "cid": j["cid"], "reason": reason, "qty": str(eq), "entry_px": j["entry_px"], "exit_px": str(xpx),
               "stop_px": j["stop_px"], "opened_ms": opened, "model_entry_open": j.get("model_entry_open"),
               "lev": j.get("lev"), "wallet_at_entry": j.get("wallet_at_entry"), "risk_frac": j.get("risk_frac"), "closed_ms": self.now_ms(), "gross": str(gross), "fees": str(fees),
               "funding": str(funding), "net": str(net), "planned_R": "-1",
               "R": str((net / risk).quantize(Decimal("0.001"))) if risk > 0 else None,
               "source": "exchange" if exit_fills else "estimate",
               # qty = entry_qty (the traded size); remaining_qty = journal qty at the close (after TP1)
               "entry_qty": str(eq), "remaining_qty": j["qty"], "tp1_qty": str(tp1q),
               "tp1_frac_actual": str((tp1q / eq).quantize(Decimal("0.0001"))) if eq > 0 else None,
               "init_stop_px": str(stop0), "risk_usdt_1R": str(risk),
               "actual_risk_pct": str((self._loss_to_stop(eq, e0, stop0, int(j.get("side", 1))) / w0 * 100)
                                      .quantize(Decimal("0.0001"))) if w0 > 0 else None,
               "exit_legs": exit_legs, "exit_px_avg": str(xpx)}       # exit_px = exit_px_avg (qty-weighted, kept for old readers)
        if extra:
            rec.update(extra)
            rec["source"] = "exchange+manual"
        rec["outcome"] = REASON_KO.get(reason.split(" ")[0], reason)   # TA: TP1 then the BE stop = "1차 익절 후 본절"
        t_x = max((f["time"] for f in exit_fills), default=self.now_ms())
        if (self.line is not None or _v_exit(j)) and j.get("bundle_cid") and hasattr(self.strategy, "holds_entry"):
            model_hook = model_hook and self.strategy.holds_entry(sym, j["bundle_cid"], self)
        if model_hook and reason.split(" ")[0] not in MODEL_EXITS:   # exchange stop / safety close, not a model exit
            if self.strategy.on_live_closed(sym, j.get("model_entry_open"), reason, t_x, self):
                rec["model_closed"] = "stop_out"
                self.st["strategy"] = self.strategy.state
        self.meta.setdefault("trades", []).append(rec)
        del self.meta["trades"][:-1000]
        self.save()
        lab = {"t1": "TP1", "t2": "TP2", "p": "손절"}
        leg_lines = []
        for x in sorted(exit_legs, key=lambda g: g["time"] or 0):
            k = x["order_id"]
            sx = suf(k)
            name = lab.get(sx) or ("추적손절" if sx.startswith("s") and j.get("trailed") else "본절" if sx.startswith("s") and j.get("be_done") else "손절" if sx.startswith("s") else "청산")
            fx = [f for f in exit_fills if str(f["order_id"]) == k]
            leg_lines.append(f"• {name} {x['qty']}@{x['price']} 손익 {sum((f['realized_pnl'] for f in fx), Decimal(0)):+.4f}"
                             f" · 수수료 {sum((f['commission'] for f in fx), Decimal(0)):.4f}")
        efee = sum((f["commission"] for f in entry_fills), Decimal(0))
        self.notify(f"{'🔴' if net < 0 else '🔵'} 청산 {sym} {'롱' if int(j.get('side', 1)) > 0 else '숏'} · {REASON_KO.get(reason.split(' ')[0], reason)}\n"
                     f"전체 순손익 {net:+.4f} USDT" + (f" · {rec['R']}R" if rec["R"] else "")
                     + f" (수수료 {fees:.4f} · 펀딩 {funding:+.4f})\n"
                     f"수량 {eq} · {j['entry_px']} → {'평균 ' if len(exit_legs) > 1 else ''}{xpx:.8g}"
                     + (" (" + " / ".join(f"{x['qty']}@{x['price']}" for x in exit_legs) + ")" if len(exit_legs) > 1 else "")
                     + f" · 손절 {j['stop_px']}\n"
                     + "\n".join(leg_lines + [f"• 진입 수수료 {efee:.4f}"]), kind="exit", event_ms=t_x)
        self._emit("trades", lambda: dict(self._trade_line(j, rec, entry_fills, exit_fills, t_x), outcome=rec["outcome"],
                                          **({"external": True, "external_qty": rec.get("external_qty")} if extra else {})))
        self.check_halts(daily=False)   # daily-loss check runs at the end of reconcile

    # ───────────────────────── reconcile (exchange → local) ─────────────────────────
    def _v_daily_guard_active(self):
        return self.cfg.daily_loss_halt and (
            self.v_enabled or any(it.get("v_quote") for it in self.st["intents"].values())
            or any(j.get("v_quote") for j in self.st["pos"].values()))

    def _check_v_account(self, acct, *, event_ms=None):
        if acct is not None:
            self._v_account_ms = self.now_ms() if event_ms is None else event_ms
            self.meta.update(wallet=str(acct["wallet"]), equity=str(acct.get("equity", acct["wallet"])))
            if "position_upnl" in acct:
                self._v_upnl = dict(acct["position_upnl"])
        if self._v_account_ms < self._day_start_ms(self.now_ms()):
            return  # a pre-midnight cached wallet cannot establish today's baseline
        self.check_daily_halt()

    def _v_account_event(self, ev):
        """ACCOUNT_UPDATE contains only changed balances and positions."""
        data = ev.raw.get("a") or {}
        event_ms = int(ev.raw.get("T") or ev.t)
        if event_ms < self._v_account_ms or "wallet" not in self.meta:
            return
        asset = next((b for b in data.get("B", []) if b.get("a") == "USDT"), {})
        try:
            wallet = D(asset.get("wb", self.meta["wallet"]))
            changes = {p["s"]: D(p["up"]) for p in data.get("P", [])
                       if p.get("s", "").endswith("USDT") and p.get("ps", "BOTH") == "BOTH"}
            if not wallet.is_finite() or not all(p.is_finite() for p in changes.values()):
                return
        except (KeyError, ArithmeticError, TypeError, ValueError):
            return
        if not asset and not changes:
            return
        upnl = D(self.meta["equity"]) - D(self.meta["wallet"])
        upnl += sum((v - self._v_upnl.get(s, D(0)) for s, v in changes.items()), D(0))
        self._v_upnl.update(changes)
        self._check_v_account(dict(wallet=wallet, equity=wallet + upnl), event_ms=event_ms)
        self.save()

    def reconcile(self, account=None):
        early_daily = self._v_daily_guard_active()
        if early_daily:
            if account is None:
                account = self.x("account")
            self._check_v_account(account)
        if self.st["intents"]:
            self.resolve_intents()                              # unknown entry outcomes first (by client id)
        acct = account if account is not None else self.x("account")
        watch_symbols = tuple(dict.fromkeys((*self.cfg.symbols, *self.meta.get("cleanup_due", {}),
                                            *self.meta.get("manual", {}), *self.st["unknown"])))
        try:
            pos = self.x("positions", watch_symbols)
        except ExchangeError:
            self._flat_confirmed.clear()                    # unknown size: keep every journal in the risk sum
            raise
        # Apply the whole snapshot before any per-symbol read. A later symbol must not keep a stale flat
        # flag when an earlier symbol's open_orders (or any other follow-up) raises. A symbol with no row
        # is unknown: drop any stale flat confirmation. Only an explicit amount of 0 is flat.
        for sym in watch_symbols:
            amt0 = self._row_amt(pos, sym)
            if amt0 == 0:
                self._flat_confirmed.add(sym)
            else:
                self._flat_confirmed.discard(sym)
        try:
            marks = self.x("mark_prices")
        except ExchangeError:
            marks = {}
        self.meta["wallet"] = str(acct["wallet"])
        self.meta["equity"] = str(acct.get("equity", acct["wallet"]))
        mismatch = []
        incomplete = []
        for sym in watch_symbols:
            amt = self._row_amt(pos, sym)
            if self.line is not None and self.line.owns(sym):
                continue
            if amt is None:
                continue                                 # unknown: keep the journal in risk, do not cancel SL/TP
            j = self.st["pos"].get(sym)
            pending = self._pending_postonly(sym)
            if pending:
                if self.st["intents"][pending].get("v_quote") and (amt or j):
                    self.poll_postonly(only=pending)
                continue
            try:
                orders = self.x("open_orders", sym)
            except RateLimited:
                raise
            except ExchangeError as e:
                incomplete.append(f"{sym} open_orders: {e}")
                continue                                  # preserve orders here, still protect the other symbols
            if self.line is not None and j is None and not any(i["sym"] == sym for i in self.st["intents"].values()):
                known = self.meta.get("cleanup_due", {}).get(sym, ())
                if amt or any(o["client_id"] not in known for o in orders):
                    self._external_symbols.add(sym)
                    for o in orders:
                        if o["client_id"] in known and self._is_own_reducing(o):
                            self._cancel_quiet(sym, o)
                    continue
                self._external_symbols.discard(sym)
            snap = None
            if j and amt != 0 and not self.in_manual(sym):
                stop = self.find_stop(amt, orders)
                identifiers = {self._tp_cid(j, leg): leg for leg in ("t1", "t2")}
                tp_type = "LIMIT" if _v_exit(j) else "TAKE_PROFIT_MARKET"
                legs = {identifiers[o["client_id"]]: {"qty": str(D(o.get("qty") or 0) - D(o.get("executed_qty") or 0))
                                                       if _v_exit(j) else str(o.get("qty") or 0),
                                                       "px": str(o["price"] if _v_exit(j) else o["stop_price"]),
                                                       "client_id": o["client_id"]}
                        for o in orders if o["client_id"] in identifiers
                        and self._is_own_reducing(o) and o["type"] == tp_type and o["side"] == self._cs(j)}
                snap = {"cid": j["cid"], "time": self.now_ms(), "qty": str(abs(amt)),
                        "stop": str(stop["stop_price"]) if stop else None, "legs": legs}
                self.protection_snapshot[sym] = snap
            if self.line is not None and j and sym in self._external_symbols:
                continue
            if self.in_manual(sym):                             # manual mode: no bot order on this coin at all
                self._manual_tick(sym, amt, orders)
                continue
            if amt != 0 and j is None and sym not in self.cfg.symbols and sym in self.meta.get("cleanup_due", {}):
                # A closed dynamic coin was reopened elsewhere during downtime. Only the old trade's known orders
                # belong to this cleanup; do not adopt, close or change the user's new position or its protection.
                prior = self.meta["cleanup_due"][sym]
                left = [o for o in orders if o["client_id"] in prior and self._is_own_reducing(o)]
                if left:
                    for o in left:
                        self._cancel_quiet(sym, o)
                else:
                    self.meta["cleanup_due"].pop(sym)
                    self.save()
                continue
            if j and j.get("v_quote") and (amt or j.get("v_close_pending")):
                try:
                    self._reconcile_open_v(sym, j, pos[sym], orders, marks.get(sym))
                except ExchangeError as e:
                    incomplete.append(f"{sym} V protection: {e}")
                continue
            if j and amt != 0:                                  # C: other side / bigger / back after flat → not ours
                g = self._foreign_guard(sym, j, amt, (pos.get(sym) or {}).get("entry"))
                if g:
                    continue
            filled = None
            if j and amt != 0:                                  # exit order missing → its exchange status decides
                r = self._exit_fills(sym, j, amt, orders)
                if r is False:
                    continue                                    # closing fill still being applied → next reconcile
                if r is not None:
                    amt, orders, filled = r
                    try:                                        # the mark predates the fill too → re-read
                        marks[sym] = self.x("mark_prices")[sym]
                    except (ExchangeError, KeyError):
                        marks.pop(sym, None)
            if amt == 0 and j:
                if ((j.get("close_held") or j.get("reconcile_pending"))
                        and self.now_ms() < int(j.get("hold_next_ms") or 0)):
                    # D: held journal (already read flat), backoff not over → no fill re-read this round; the flat
                    # branch below still retries cancelling the bot's leftover SL / TP from this snapshot
                    verdict, fresh = "flat", Decimal(0)
                else:
                    # record_close re-reads. A newer nonzero, or a failed read, replaces this snapshot: do not cancel.
                    self._whole_tp_reason(sym, j)               # whole-qty TP1 fired unseen by the stream → take_profit
                    verdict, fresh = self.record_close(sym, j.get("close_reason") or j.get("exit_fill") or "stop_loss")
                if self.in_manual(sym):
                    continue                                    # taken over by record_close (manual close)
                if verdict == "open":
                    amt = fresh
                    if self._foreign_guard(sym, j, amt):
                        continue
                elif verdict != "flat":
                    side = 1 if int(j.get("side", 1)) > 0 else -1
                    amt = D(j.get("qty") or 0) * side or Decimal(side)
            if amt == 0:
                if self.line is not None and not orders and not j:
                    self._bundle_sent.pop(sym, None)
                u = self.st["unknown"].pop(sym, None)
                if u is not None:                               # TA R4: resolved by hand (or its stop fired)
                    self.save()
                    self.notify(f"✅ 기록 없는 포지션 해소 — {sym} {u.get('amt')} 거래소에서 0 · 이 코인 신규 진입 재개", kind="recovery")
                self.protection_snapshot.pop(sym, None)
                self._logged_protection.pop(sym, None)
                failed = self._clean_reducing(sym, orders)
                foreign = []
                for o in orders:
                    if not (o["close_position"] or o["reduce_only"]) and str(o["client_id"]).startswith(self.cfg.cid_prefix):
                        mismatch.append(f"{sym} 예상 밖 진입 주문 {o['client_id']}")
                    elif not str(o["client_id"]).startswith(self.cfg.cid_prefix) and (o["close_position"] or o["reduce_only"]):
                        foreign.append(o)                            # TA R3/R4: alert only for reducing (SL/TP) orders; never cancelled
                self._residual_watch(sym, failed, foreign)
                if f"{MARGIN}:{sym}" in self.blocks:
                    self.ensure_isolated(sym)
                continue
            if j is None:
                if any(it.get("sym") == sym for it in self.st["intents"].values()):
                    mismatch.append(f"{sym} 진입 결과 확인 중 {amt}")     # our own unresolved entry (pre-arm protects it)
                    continue
                # TA condition 1 (2026-10-26): an orphan pre-arm (entry definitively rejected, its cancel failed, no intent) is the BOT's own
                # order protecting nothing. It must never count as protection of a position the bot does not own, and it is cancelled
                # right away (after _unknown_position, whether or not that position has a stop): left alive it could close the user's
                # position at the bot's price (R4: the bot never closes a position it did not open). The unprotected alert is separate.
                closed_ids = self.meta.get("cleanup_due", {}).get(sym, [])
                orphans = [o for o in orders if self._is_orphan_prearm(o) or
                           (self._is_own_reducing(o) and o["client_id"] in closed_ids)]
                self._unknown_position(sym, pos[sym], [o for o in orders if o not in orphans], marks.get(sym))   # TA R4: never closed
                for o in orphans:
                    self._cancel_quiet(sym, o)
                continue
            if sym in self.st["unknown"]:                    # adopted into the state file by ops meanwhile
                self.st["unknown"].pop(sym, None)
                self.save()
            if (amt > 0) != (int(j.get("side", 1)) > 0):
                mismatch.append(f"{sym} 방향 불일치 로컬 {j.get('side', 1)} / 거래소 {amt}")
            if (filled is None and j.get("path") != "bundle" and not j.get("tp_revisions") and not j.get("tp_market_cids") and j.get("tp")
                    and not j.get("tp1_done") and abs(amt) < D(j["qty"])) and not any(
                    o["client_id"] == f"{j['cid']}t1" for o in orders):   # fallback only: order status unreadable
                q1 = D((j.get("tp") or {}).get("q1") or 0)   # TP1 filled (partial close) — expected, not a mismatch
                j.update(tp1_done=True, qty=str(max(abs(amt), D(j["qty"]) - q1) if q1 > 0 else abs(amt)))
                self.save()
                self.notify(f"🔵 {sym} TP1 체결 → 남은 수량 {abs(amt)} · 손절을 본절로 이동", kind="exit")
            if abs(amt) < D(j["qty"]):                          # smaller, not our TP1: a manual partial close?
                if self.now_ms() < int(j.get("dec_next_ms") or 0):
                    continue                                    # judged inconclusive recently: retry later, qty kept
                ext, own_q = self._foreign_rows(sym, j, closing=True, with_own=True)
                if ext and self._tp1_lag(j, amt, ext):
                    self._backoff(j, "dec_n", "dec_next_ms")    # exchange stop kept; TP1 booked once its status shows
                    self.save()
                    log.warning("%s decrease %s → %s = our TP1 qty at its price, TP1 status not updated yet → retried",
                                sym, j["qty"], amt)
                    continue
                if ext:
                    self._manual_takeover(sym, "봇 주문이 아닌 체결로 포지션 감소",
                                          f"기록 {j['qty']} / 거래소 {amt} · " + self._rows_txt(ext))
                    continue
                need = self._opened_qty(j, []) - abs(amt)
                if ext is None or own_q < need:                 # not explained by the bot's own fills (yet): do not
                    self._backoff(j, "dec_n", "dec_next_ms")    # fold the gap into the journal, look again later
                    self.save()
                    log.error("%s position %s < journal %s, own exit fills %s < %s → not judged yet (exchange stop kept)",
                              sym, amt, j["qty"], own_q, need)
                    continue
                j.pop("dec_n", None)
                j.pop("dec_next_ms", None)
            # A same-side manual reduction is only known after the foreign-fill check above.
            # A different later position read cannot authenticate the size in the original open-order sample.
            if snap and D(snap["qty"]) == abs(amt):
                self._log_protection(sym, j, "snapshot", dict(event="open_orders", position_qty=str(amt),
                    covering_stop_px=snap["stop"], open_tp=snap["legs"], planned_tp=j.get("tp") and dict(j["tp"]),
                    journal_tp1_done=bool(j.get("tp1_done"))), snap["time"])
            if D(j["qty"]) != abs(amt):
                mismatch.append(f"{sym} 수량 불일치 로컬 {j['qty']} / 거래소 {amt}")
                j["qty"] = str(abs(amt))                       # exchange wins
                self.save()
            if j.get("closing"):
                self.close(sym, j.get("close_reason", "retry"))
                continue
            if _v_exit(j) and self.now_ms() >= (j.get("entry_fill_ms") or j["model_entry_open"]) + V_HOLD * 60_000:
                self.close(sym, "bundle_time")
                continue
            if (self.cfg.max_hold_s and not _v_exit(j) and not j.get("closing")
                    and self.now_ms() - int(j.get("opened_ms", self.now_ms())) >= self.cfg.max_hold_s * 1000):
                self.close(sym, "time_exit")                    # 24 h time exit (reduceOnly market)
                continue
            mk = marks.get(sym)
            stp = D(j["stop_px"])
            if mk is not None and ((amt > 0 and mk <= stp) or (amt < 0 and mk >= stp)):
                self.breach_check(sym, mk, "5s reconcile")
                if (self.meta.get("halted") or "").startswith("emergency"):
                    return
                continue
            if not self.find_stop(amt, orders):
                if not j.get("unprotected"):                    # once per episode: it was a 🚨 every reconcile (~5 s),
                    self.alert("손절 주문 없음 — 재등록 시도", f"{sym} {amt} · 손절 {stp}")   # each send ~1 s on the engine
                if not self.protect(sym, amt, stp, j["cid"]):
                    if self.meta.get("halted", "") and str(self.meta["halted"]).startswith("emergency"):
                        return
                    continue                                    # check_unprotected_age (every tick) bounds this
                orders = self.x("open_orders", sym)
            elif j.get("unprotected"):
                j.pop("unprotected", None)
                self.save()
            if j.get("stop_lost") and self.find_stop(amt, orders):
                j.pop("stop_lost", None)                    # REST confirms a protective stop again
                self.save()
            prot = self.find_stop(amt, orders)
            mine = next((o for o in orders if j.get("stop_cid") and o["client_id"] == j["stop_cid"]), None)
            if mine and self.find_stop(amt, [mine]):
                prot = mine                                     # the moved (BE) stop is the bot's stop, not an old one
            if prot and prot["stop_price"] > 0 and D(prot["stop_price"]) != stp:
                j["stop_px"] = str(prot["stop_price"])          # §8c L2: the live exchange stop is the truth
                self.save()
            for o in orders:
                if prot and o["id"] == prot["id"]:
                    continue
                if not (o["close_position"] or o["reduce_only"]):
                    mismatch.append(f"{sym} 예상 밖 주문 {o['type']} {o['client_id']}")
                elif (prot and (prot["close_position"] or prot is mine) and o["reduce_only"] and (o["type"] or "").startswith("STOP")
                      and (not o["close_position"] or prot is mine) and str(o["client_id"]).startswith(self.cfg.cid_prefix)):
                    self._cancel_quiet(sym, o)                   # leftover pre-arm / old stop, the bot's stop is live
            if prot and j.get("tp") and not j.get("closing"):
                self._manage_tps(sym, j, amt, orders, mk)
            elif prot and self.cfg.take_profit and "tp" not in j and j.get("path") == "bundle" and not j.get("closing"):
                self._adopt_tps(sym, j)                         # opened before TP was on (user 2026-11-23) → TP now
            if prot and self.cfg.trail_atr_k and not _v_exit(j) and sym in self.st["pos"] and not self.st["pos"][sym].get("closing"):
                self._trail(sym, self.st["pos"][sym], amt, mk)
        if incomplete:
            self._consistent = 0
            self.block(MISMATCH, "; ".join(incomplete), "보호 주문 대조 미완료 — 신규 진입 중단")
            self.save()
            raise ExchangeError("; ".join(incomplete))
        if mismatch:
            self._consistent = 0
            self.block(MISMATCH, "; ".join(mismatch), "대조 불일치 — 신규 진입 중단")
        else:
            self._consistent += 1
            if self._consistent >= 2:
                unresolved = any(not it.get("pending") or it.get("hold_reason") for it in self.st["intents"].values())
                for r in (MISMATCH, UNKNOWN_ORDER):
                    if r == UNKNOWN_ORDER and unresolved:
                        continue                            # an entry whose outcome is still unknown keeps entries paused,
                    if r in self.blocks:                    # also once its symbol reads flat (resolve_intents re-queries)
                        self.unblock(r)
        self.save()
        self.check_ledger()
        self.check_halts(daily=not early_daily)

    def _unknown_position(self, sym, p, orders, mark):
        """TA R4: exchange position that is NOT in the state file (opened by hand, or the state file was lost).
        Never market-closed by the bot. 🚨 once, entries blocked for this coin (st["unknown"]), risk counted in the
        portfolio risk; without an exchange stop → closePosition MARK_PRICE stop at the model's exit line (20-bar
        channel low / high), or 1×ATR(14, 4h) from the mark if price is already beyond it. An existing stop is never
        moved or cancelled. Resolution is manual (close by hand, or tools/adopt_position.py)."""
        amt = p["amt"]
        side = 1 if amt > 0 else -1
        u = self.st["unknown"].get(sym)
        first = u is None or int(u.get("side", 0)) != side
        if first:
            u = {"side": side, "detected_ms": self.now_ms(), "stop_seq": 0}
            self.st["unknown"][sym] = u
        u.update(amt=str(amt), qty=str(abs(amt)), entry_px=str(p["entry"]))
        if self.v_enabled:
            # A shared one-way position without a bot journal belongs to its operator.
            if not u.get("observe_only") or first:
                self.alert(f"{sym} 외부 포지션 발견 — V 진입 차단", f"거래소 수량 {amt}")
            u["observe_only"] = True
            u.pop("closing", None)
            prefix = f"{self.cfg.cid_prefix}{sym.removesuffix('USDT')}u{u['detected_ms'] // 1000}s"
            prior = {f"{prefix}{n}{suffix}" for n in range(int(u.get("stop_seq", 0))) for suffix in ("", "b")}
            for o in orders:
                if o["client_id"] in prior and self._is_own_reducing(o):
                    self._cancel_quiet(sym, o)
            existing = self.find_stop(amt, [o for o in orders if o["client_id"] not in prior])
            u.update(stop_px=str(existing["stop_price"]) if existing else None,
                     stop_cid=existing["client_id"] if existing else None)
            self._unknown_risk(u, mark if mark is not None else p["entry"])
            self.save()
            return
        u.pop("observe_only", None)  # migrate unknown positions from earlier V journals
        if u.get("closing"):                                # last-resort close already decided → retry until flat
            self._unknown_last_resort(sym, u, amt)
            return
        if mark is None:
            try:
                mark = self.x("mark_prices").get(sym)
            except ExchangeError:
                mark = None
        prot = self.find_stop(amt, orders)
        if prot is not None:
            if u.get("stop_cid") != prot.get("client_id"):
                u["stop_src"] = "exchange (existing, untouched)"
            u.update(stop_px=str(prot["stop_price"]), stop_cid=prot.get("client_id"))
            u.pop("unprotected", None)
            u.pop("stop_rejects", None)
        elif not self._unknown_stop(sym, u, amt, mark):
            age = self.now_ms() - int(u["detected_ms"])
            if int(u.get("stop_rejects", 0)) > 0 and age >= self.cfg.unknown_stop_deadline_s * 1000:
                u["closing"] = True                         # TA R4 last resort: protection beats ownership
                self.save()
                self.alert(f"기록 없는 포지션 손절이 {self.cfg.unknown_stop_deadline_s / 60:.0f}분 넘게 거부됨 — 최후 수단으로 {sym} 시장가 정리",
                           f"{sym} {amt} · 발견 {age / 1000:.0f}초 전 · 손절 거부 {u.get('stop_rejects')}회 · "
                           f"마지막 사유 {u.get('last_reject', '-')} · reduceOnly MARKET")
                self._unknown_last_resort(sym, u, amt)
                return
        self._unknown_risk(u, mark if mark is not None else p["entry"])
        self.save()
        if first:
            self.alert(f"기록 없는 포지션 발견 — {sym} 자동 청산 안 함 · 이 코인 신규 진입 차단 · 수동 처리 필요",
                       f"{sym} {'롱' if side > 0 else '숏'} {abs(amt)} @ {p['entry']} · "
                       f"손절 {u.get('stop_px') or '없음 (등록 재시도 중)'} ({u.get('stop_src', '-')}) · "
                       f"포트폴리오 위험에 포함 {u.get('risk_frac', 0):.2%} · 해결: 직접 청산 또는 ops가 adopt_position 으로 등록")

    def _unknown_stop(self, sym, u, amt, mark) -> bool:
        """Place the protective stop for an unknown position. True = placed (exchange accepted it). Rejections
        (OrderRejected / WouldTrigger) are counted for the 5-min last resort; transient errors are not."""
        side = 1 if amt > 0 else -1
        if mark is None:
            self._unknown_unprotected(sym, u, "mark 가격 없음 — 손절 계산 불가, 재시도")
            return False
        r = self.rules[sym]
        rnd = "down" if side > 0 else "up"                  # away from the price
        ref = self.strategy.exit_line(sym, side)            # (20-bar channel line, ATR14 4h) or None
        line = atr = None
        if ref is None:                                     # TA R4: no channel / ATR data yet → 3 % from the mark
            px, src = mark * (1 - side * D(self.cfg.fallback_stop_pct) / 100), f"fallback {self.cfg.fallback_stop_pct:g}% from mark (no channel/ATR data)"
        else:
            line, atr = D(ref[0]), D(ref[1])
            beyond = (mark <= line) if side > 0 else (mark >= line)
            px, src = (mark - side * atr, "1×ATR14 from mark (price beyond the 20-bar line)") if beyond else (line, "20-bar channel exit line")
        px = r.price(px, rnd)
        seq = int(u.get("stop_seq", 0))
        u["stop_seq"] = seq + 1
        self.save()
        cs = "SELL" if side > 0 else "BUY"
        cid = f"{self.cfg.cid_prefix}{sym.removesuffix('USDT')}u{int(u['detected_ms']) // 1000}s{seq}"
        try:
            try:
                o = self.x("stop", sym, cs, px, cid)          # closePosition=true, MARK_PRICE (reduce-only by nature)
            except WouldTrigger:
                if atr is None or src.startswith("1×ATR"):
                    raise
                px = r.price(mark - side * atr, rnd)
                src = "1×ATR14 from mark (line would trigger)"
                o = self.x("stop", sym, cs, px, f"{cid}b")
        except (OrderRejected, WouldTrigger) as e:
            u["stop_rejects"] = int(u.get("stop_rejects", 0)) + 1
            u["last_reject"] = str(e)[:80]
            self._unknown_unprotected(sym, u, f"손절 거부 {px}: {str(e)[:80]}")
            return False
        except ExchangeError as e:
            self._unknown_unprotected(sym, u, f"손절 등록 결과 불명 {px}: {str(e)[:80]} (재조회 후 재시도)")
            return False
        u.update(stop_px=str(o.get("stop_price") or px), stop_cid=o.get("client_id", cid), stop_src=src)
        if line is not None:
            u.update(stop_line=str(line), stop_atr=str(atr))
        u.pop("unprotected", None)
        u.pop("stop_rejects", None)
        log.warning("%s unknown position %s: stop %s placed (%s)", sym, amt, u["stop_px"], src)
        return True

    def _unknown_last_resort(self, sym, u, amt):
        """TA R4 last resort (only after 5 min of REJECTED stops): reduceOnly MARKET for the whole position, retried
        every reconcile until the exchange shows flat; then the unknown entry is cleared (reconcile flat branch)."""
        seq = int(u.get("exit_seq", 0))
        u["exit_seq"] = seq + 1
        self.save()
        cid = f"{self.cfg.cid_prefix}{sym.removesuffix('USDT')}u{int(u['detected_ms']) // 1000}x{seq}"
        try:
            self.submit_market(sym, "SELL" if amt > 0 else "BUY", abs(amt), cid, reduce_only=True)
            left = self._row_amt(self.x("positions", self.cfg.symbols), sym)
        except ExchangeError as e:
            log.error("%s unknown position last-resort close failed (retry next reconcile): %s", sym, e)
            return
        if left is None:
            return                                          # missing row is not a confirmed flat
        if left == 0:
            self.st["unknown"].pop(sym, None)
            self.save()
            self.alert(f"기록 없는 포지션 최후 수단 정리 완료 — {sym}", f"{amt} → 0 · 손절이 계속 거부되어 시장가로 정리함")
        else:
            log.warning("%s unknown position last-resort close left %s → retry next reconcile", sym, left)

    def _unknown_unprotected(self, sym, u, why):
        n = int(u.get("unprot_n", 0)) + 1
        u["unprot_n"] = n
        u["unprotected"] = u.get("unprotected") or self.clock()
        self.save()
        if n > 1 and n % self.cfg.exit_alert_every == 0:
            self.alert(f"기록 없는 포지션 손절 미확인 — {sym} 정리 안 함, 계속 재시도", why)
        log.error("%s unknown position without a confirmed stop: %s", sym, why)

    def _unknown_risk(self, u, ref_px):
        """Risk of the unknown position in the portfolio-risk sum: |ref − stop| × qty / capital (no stop → 10 % of
        notional as a placeholder), never below the old 'unknown → 2 × risk_pct' floor."""
        qty, ref = D(u["qty"]), D(ref_px)
        stp = D(u["stop_px"]) if u.get("stop_px") else None
        risk = abs(ref - stp) * qty if stp is not None else ref * qty / 10
        try:
            cap = self.strategy_equity() if "start_wallet" in self.meta else D(self.meta.get("wallet") or 0)
        except Exception:  # noqa: BLE001
            cap = D(self.meta.get("wallet") or 0)
        frac = float(risk / cap) if cap > 0 else 1.0
        u.update(risk_usdt=str(risk), risk_frac=max(frac, self.cfg.sizing.risk_pct / 100 * 2))

    # ───────────────────────── ledger / halts ─────────────────────────
    def check_ledger(self):
        if "start_wallet" not in self.meta or self.clock() - self._last_income < self.cfg.income_interval_s:
            return
        self._last_income = self.clock()
        cursor = int(self.meta.get("income_cursor", self.now_ms()))
        seen = set(self.meta.get("income_seen", []))
        try:
            rows = self.x("income", None, None, cursor)
        except ExchangeError:
            return
        ledger, tr = D(self.meta["ledger_balance"]), D(self.meta.get("net_transfers", "0"))
        for r in sorted(rows, key=lambda r: r["time"]):
            k = f"{r['type']}:{r['tran_id']}"
            if r["time"] < cursor or (r["time"] == cursor and k in seen):
                continue
            ledger += r["amount"]
            if r["type"] == "TRANSFER":
                tr += r["amount"]
                if self._v_daily_guard_active() and "dl_base_ms" in self.meta and r["time"] <= self.meta["dl_base_ms"]:
                    # The baseline snapshot already includes this transfer. Its income row arrived later.
                    self.meta["dl_tr"] = str(D(self.meta.get("dl_tr", "0")) + r["amount"])
            if r["time"] > cursor:
                cursor, seen = r["time"], set()
            seen.add(k)
        self.meta.update(ledger_balance=str(ledger), net_transfers=str(tr), income_cursor=cursor, income_seen=sorted(seen))
        wallet = D(self.meta.get("wallet", "0"))
        diff = wallet - ledger
        if wallet > 0 and abs(diff) / wallet * 100 >= D(self.cfg.ledger_tol_pct):
            self._ledger_strikes += 1
            if self._ledger_strikes >= 2:
                self.block(LEDGER, str(diff), f"장부-거래소 잔고 차이 {diff:+.4f} USDT — 신규 진입 중단")
        else:
            self._ledger_strikes = 0
            if LEDGER in self.blocks:
                self.unblock(LEDGER)
        self.save()

    # ───────────────────────── capital (§8e-2) ─────────────────────────
    def capital0(self) -> Decimal:
        return D(self.meta.get("capital0") or D(self.meta["start_wallet"]) * D(self.cfg.capital_fraction))

    def strategy_equity(self, value=None) -> Decimal:
        """C0 + PnL since start (transfers excluded). `value` = exchange wallet (realised) or equity (incl. unrealised)."""
        v = D(value if value is not None else (self.meta.get("equity") or self.meta.get("wallet") or self.meta["start_wallet"]))
        return self.capital0() + (v - D(self.meta["start_wallet"]) - D(self.meta.get("net_transfers", "0")))

    def drawdown_breached(self) -> tuple[bool, Decimal, Decimal]:
        """S0 = wallet at live start (persisted). Breached when strategy equity (incl. unrealised, deposits/withdrawals
        from income TRANSFER rows excluded) ≤ halt_fraction × C0. Single source of truth: Settings.halt_fraction."""
        c0 = self.capital0()
        eq = self.strategy_equity()
        if self.cfg.halt_fraction is None:               # qrmtf: replaced by the daily-loss halt
            return False, eq, None
        thr = c0 * D(self.cfg.halt_fraction)
        return c0 > 0 and eq <= thr, eq, thr

    # ── daily-loss halt (qrmtf, user 2026-10-30) ──
    def _daily_equity(self):
        # (equity incl. unrealised − transfers booked since the day baseline, the day line) or (None, None)
        b = self.meta.get("dl_base")
        if not b or self.meta.get("equity") is None:
            return None, None
        adj = D(self.meta["equity"]) - (D(self.meta.get("net_transfers", "0")) - D(self.meta.get("dl_tr", "0")))
        return adj, D(b) * (1 - D(str(self.cfg.daily_loss_halt)))

    def _day_start_ms(self, now) -> int:
        off = int(self.cfg.daily_day_offset_s) * 1000
        return (now + off) // 86_400_000 * 86_400_000 - off

    def _day_label(self) -> str:
        return "00:00 KST" if self.cfg.daily_day_offset_s == 9 * 3600 else "00:00 UTC"

    def check_daily_halt(self):
        # daily-loss halt (user 2026-10-30): equity ≤ (1 − daily_loss_halt) × equity at 00:00 UTC → close all, 24 h no entries
        if not self.cfg.daily_loss_halt or self.meta.get("equity") is None:
            return
        now = self.now_ms()
        dh = self.meta.get("daily_halt")
        if dh and now >= int(dh["until_ms"]):            # 24 h after the trigger → auto-resume (survives restarts)
            self.meta.pop("daily_halt")
            if str(self.meta.get("halted") or "").startswith("daily_loss"):
                self.meta.pop("halted")
            self.save()
            why = "24시간 경과" if self.cfg.daily_halt_s else f"새 날 {self._day_label()}"
            self.notify(f"✅ 일일 손실 중단 해제 — {why} · 신규 진입 재개 (중단 시각 {kst(int(dh['trigger_ms']))})",
                        kind="resume")
        d0 = self._day_start_ms(now)
        day = datetime.fromtimestamp((d0 + int(self.cfg.daily_day_offset_s) * 1000) / 1000, timezone.utc).strftime("%Y-%m-%d")
        if self.cfg.daily_day_offset_s:
            day += f"+{int(self.cfg.daily_day_offset_s) // 3600}h"   # a UTC-day key from an older build ≠ this → rebase once
        if self.meta.get("dl_day") != day:               # day start (00:00 UTC, or 00:00 KST): new baseline = equity now
            base = D(self.meta["equity"])
            if self.meta.get("dl_day") is None:          # first start mid-day: back out today's realised income (one
                try:                                     # income read; uPnL of positions open at 00:00 is not known)
                    base -= sum((r["amount"] for r in self.x("income", None, None, d0) if r["type"] != "TRANSFER"), D(0))
                except ExchangeError as e:
                    log.warning("daily halt: income read failed, baseline = equity now: %s", e)
            self.meta.update(dl_day=day, dl_base=str(base), dl_tr=self.meta.get("net_transfers", "0"))
            if self._v_daily_guard_active():
                self.meta["dl_base_ms"] = self._v_account_ms or now
            self.save()
            return
        if self._v_daily_guard_active() and "dl_base_ms" not in self.meta:
            # A legacy journal guarantees that its baseline includes transfers before this day started.
            self.meta["dl_base_ms"] = d0
            self.save()
        if self.meta.get("halted") or self.meta.get("daily_halt"):
            return
        adj, line = self._daily_equity()
        if adj is None or adj > line:
            return
        if "start_wallet" in self.meta:                  # fresh transfer sync: a withdrawal must not look like a loss
            self._last_income = -1e18
            self.check_ledger()
            adj, line = self._daily_equity()
            if adj > line:
                return
        self._daily_halt_trigger(now, adj, line)

    def _daily_halt_trigger(self, now, adj, line):
        base, pct = D(self.meta["dl_base"]), int(round(self.cfg.daily_loss_halt * 100))
        until = now + int(self.cfg.daily_halt_s * 1000) if self.cfg.daily_halt_s else self._day_start_ms(now) + 86_400_000
        reason = f"daily_loss: 자산 {adj:.2f} ≤ {line:.2f} ({self._day_label()} {base:.2f} −{pct}%)"
        upnl, marks = {}, dict(self.marks)
        if self.st["pos"] and not marks:
            try:
                marks = self.x("mark_prices")
            except ExchangeError:
                pass
        for sym, j in self.st["pos"].items():
            m, e = marks.get(sym), j.get("entry_px")
            if m is not None and e:
                upnl[sym] = (D(m) - D(e)) * D(j["qty"]) * int(j.get("side", 1))
        self.meta["halted"] = reason
        self.meta["daily_halt"] = {"trigger_ms": now, "until_ms": until, "day_start_equity": str(base),
                                   "equity_at_trigger": str(adj), "line": str(line)}
        self.save()
        if self.line is not None:
            self.line.suspend("daily_halt")
            self.poll_postonly()
        else:
            self.withdraw_v_orders("daily_halt")
        self._emit("daily", lambda: {"event": "halt", "halt_reason": "daily_loss", "detail": reason, "trigger_time": now,
                                     "trigger_time_kst": kst(now), "resume_time_kst": kst(until), "day_start_equity": str(base),
                                     "equity_at_trigger": str(adj), "line": str(line),
                                     "positions": sorted(self.st["pos"]), "code_commit": self.events.commit})
        if self.cfg.daily_halt_flatten:
            for sym in list(self.st["pos"]):             # state-file positions only (TA R4: unknown ones keep their stop)
                self.close(sym, "daily_loss_halt")       # reduceOnly MARKET; _after_flat cancels the bot orders → 0 residual
        what = "전 포지션 청산" if self.cfg.daily_halt_flatten else "보유 포지션 손절/익절 유지"
        till = "24시간" if self.cfg.daily_halt_s == 24 * 3600 else ("다음 " + self._day_label() + "까지" if not self.cfg.daily_halt_s
                                                                  else f"{self.cfg.daily_halt_s / 3600:g}시간")
        self.alert(f"일일 손실 −{pct}% — {what} · {till} 신규 진입 중단",
                   f"자산 {adj:.2f} ≤ {line:.2f} (오늘 시작 {base:.2f}) · 재개 {kst(until)}\n" + self._daily_halt_lines(now, upnl))

    def _daily_halt_lines(self, now, upnl) -> str:
        # one line per trade of the UTC day (incl. the ones just closed) + per position still open: coin, side, PnL, entry scores
        d0 = self._day_start_ms(now)
        fn = getattr(self.strategy, "entry_scores", None)
        def tside(t):    # trade recs carry no side (fixed schema): gross = side × (exit − entry) × qty
            mv = D(t["exit_px"]) - D(t["entry_px"])
            return 1 if mv == 0 or (D(t["gross"]) >= 0) == (mv > 0) else -1

        rows = [(t["sym"], tside(t), f"실현 {D(t['net']):+.2f}", int(t.get("opened_ms") or 0))
                for t in self.meta.get("trades", []) if int(t.get("closed_ms") or 0) >= d0]
        rows += [(s, int(j.get("side", 1)), f"미실현 {upnl[s]:+.2f}" if s in upnl else "미실현 ?", int(j.get("opened_ms") or 0))
                 for s, j in self.st["pos"].items()]
        out = []
        for sym, side, pnl, opened in rows[-12:]:
            sc = fn(sym, opened) if fn else None
            out.append(f"• {sym.removesuffix('USDT')} {'롱' if side > 0 else '숏'} {pnl}" + (f" · {sc}" if sc else ""))
        return "\n".join(out) or "오늘 거래 없음"

    def check_halts(self, daily=True):
        self._peak_guard()
        if daily:                                        # not from record_close: a close inside the reconcile loop must not
            self.check_daily_halt()                      # flatten other coins mid-loop (stale snapshot → false unknown)
        if "start_wallet" not in self.meta:
            return
        hit, adj, thr = self.drawdown_breached()
        if hit and not self.meta.get("halted"):
            self._last_income = -1e18                       # a fresh transfer sync first: a withdrawal not yet
            self.check_ledger()                             # booked must not look like a loss
            hit, adj, thr = self.drawdown_breached()
        if hit and not self.meta.get("halted"):
            self.emergency_flatten_all(f"자산 {adj:.2f} ≤ {thr:.2f} (시작 자본 {self.capital0():.2f} × "
                                       f"{self.cfg.halt_fraction}, 입출금 제외)")   # §8c L3(a) / §8e-2
        nets = [D(t["net"]) for t in self.meta.get("trades", []) if int(t["closed_ms"]) >= int(self.meta.get("start_ms", 0))]
        if len(nets) >= self.cfg.pf_review_after and not self.meta.get("pf_review"):
            g, l_ = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
            pf = float(g / l_) if l_ > 0 else float("inf")
            if pf < self.cfg.pf_review:
                self.meta["pf_review"] = f"{len(nets)}건 PF {pf:.2f}"
                self.save()
                self.notify(f"⚠️ 점검 필요: {len(nets)}건 PF {pf:.2f} < {self.cfg.pf_review} (자동 정지 아님)")

    # ───────────────────────── Telegram reports ─────────────────────────
    def reports(self):
        self._daily_line()
        now = self.now_ms()
        day = datetime.fromtimestamp(now / 1000, KST).strftime("%Y-%m-%d")
        last = self.meta.get("settled_day")
        if last is None:
            self.meta["settled_day"] = day
            self.meta["day_start_wallet"] = self.meta.get("wallet")
        elif last != day:
            self.notify(self.daily_summary(last))
            self.meta.update(settled_day=day, day_start_wallet=self.meta.get("wallet"))
            self.save()
        if self.clock() - self.meta.get("heartbeat_at", 0) >= self.cfg.heartbeat_s:
            self.meta["heartbeat_at"] = self.clock()
            held = [s for s, jj in self.st["pos"].items()
                    if isinstance(jj, dict) and (jj.get("close_held") or jj.get("reconcile_pending"))]
            self.notify(f"💓 작동 중 · 잔고 {D(self.meta.get('wallet', '0')):.2f} USDT · 포지션 {self._open_position_count()}개"
                         + (f" · 기록 없는 포지션 {','.join(self.st['unknown'])}" if self.st["unknown"] else "")
                         + (f" · 청산 미확정 {','.join(sorted(held))}" if held else "")
                         + (f" · 수동 모드 {','.join(sorted(self.meta['manual']))}" if self.meta.get("manual") else "")
                         + (f" · 진입 보류: {','.join(self.blocks)}" if self.blocks else "")
                         + (f" · 중단: {self.meta['halted']}" if self.meta.get("halted") else ""))
            self.save()

    def daily_summary(self, day: str) -> str:
        """일일 결산 (KST day): 잔고·손익·거래·skip 사유·보유 포지션·정지 상태."""
        trades = [t for t in self.meta.get("trades", [])
                  if datetime.fromtimestamp(int(t["closed_ms"]) / 1000, KST).strftime("%Y-%m-%d") == day]
        net = sum((D(t["net"]) for t in trades), Decimal(0))
        w, w0, sw = (D(self.meta.get(k) or self.meta.get("wallet") or "0") for k in ("wallet", "day_start_wallet", "start_wallet"))
        cum = (w - sw - D(self.meta.get("net_transfers", "0"))) / sw * 100 if sw > 0 else Decimal(0)
        wins = sum(1 for t in trades if D(t["net"]) > 0)
        sk = self.meta.get("skips", {}).get(day, {})
        lines = [f"📊 일일 결산 {day} (KST)",
                 f"잔고 {w:.2f} USDT (전일 대비 {w - w0:+.2f}) · 시작 대비 {cum:+.1f}%",
                 f"청산 {len(trades)}건 (이익 {wins} / 손실 {len(trades) - wins}) · 실현 순손익 {net:+.4f} USDT"]
        lines += [f"  {t['sym']} {REASON_KO.get(str(t['reason']).split(' ')[0], t['reason'])} {D(t['net']):+.4f}"
                  + (f" ({t['R']}R)" if t.get("R") else "") for t in trades]
        lines.append("보유: " + (", ".join(f"{s} {j['qty']} @ {j['entry_px']} 손절 {j['stop_px']}"
                                           for s, j in self.st["pos"].items() if not self._closed_flat_confirmed(s, j))
                                 or "없음"))
        if self.st["unknown"]:
            lines.append("⚠️ 기록 없는 포지션 (자동 청산 안 함): " + ", ".join(
                f"{s} {u.get('amt')} @ {u.get('entry_px')} 손절 {u.get('stop_px') or '없음'}" for s, u in self.st["unknown"].items()))
        if sk:
            lines.append("진입 건너뜀: " + ", ".join(f"{k} {v}" for k, v in sorted(sk.items())))
        if self.meta.get("halted"):
            lines.append(f"⛔ 매매 중단 상태: {self.meta['halted']}")
        return "\n".join(lines)

    def check_api_dead(self):
        """§8c L3(c): exchange unresponsive > api_dead_s AND a position without a confirmed stop → flatten all."""
        if self._fault_since is None or self.clock() - self._fault_since <= self.cfg.api_dead_s:
            return
        if self.ban_left() > 0:                             # 418: nothing can be sent; queued actions run at unban
            return
        bad = [s for s, j in self.st["pos"].items() if j.get("unprotected")]   # unknown positions never trigger a flatten
        if bad and not str(self.meta.get("halted") or "").startswith("emergency"):
            self.emergency_flatten_all(f"API 무응답 {self.clock() - self._fault_since:.0f}s + 손절 미확인 {bad}")

    # ───────────────────────── loop ─────────────────────────
    def tick(self, force_reconcile=True):
        """Main-loop step: REST reconcile (safety net, every `reconcile_s`, or at once after a user-stream event),
        stream health, scheduled strategy decision."""
        if not self.started:
            self.startup()
            if not self.started:
                return
        backoff = self.rate_backoff()
        account = None
        if self._v_daily_guard_active():
            try:
                if not backoff:
                    account = self.x("account")
                self._check_v_account(account)
            except ExchangeError as e:
                log.warning("V daily equity unavailable: %s", e)
                self._check_v_account(None)
                backoff = self.rate_backoff()
        if self._queued and not self.ban_left():
            self.flush_queued()                             # 418 over → queued stop / close go out first
        if backoff:                                         # 429/418: honour Retry-After — no polling (it extends a
            self.block(RATE_LIMIT, f"Retry-After {backoff:.0f}s")   # ban); exchange stops stay; protective calls
            self.check_api_dead()                           # (stop / cancel / close) still go out when triggered
        elif RATE_LIMIT in self.blocks:
            self.unblock(RATE_LIMIT)
            self._dirty = True
        if not self.ban_left():
            for sym, j in list(self.st["pos"].items()):
                if not (j.get("v_exit_retry") or j.get("v_stop_retry")) or self._pending_postonly(sym):
                    continue
                try:
                    row = self.x("positions", (sym,)).get(sym)
                    if row and row.get("amt") is not None:
                        self._reconcile_open_v(sym, j, row, self.x("open_orders", sym))
                except ExchangeError as e:
                    self.alert(f"{sym} V 보호 주문 대조 재시도", str(e))
        if not backoff and any(it.get("pending") for it in self.st["intents"].values()):
            self.poll_postonly(scheduled=True)
        elif backoff and not self.ban_left():
            for cid, it in list(self.st["intents"].items()):
                if it.get("v_quote") and it.get("pending") and it.get("withdraw"):
                    self.poll_postonly(only=cid, scheduled=True)  # outstanding protective cancels only
        if not backoff and (force_reconcile or self._dirty or self.clock() - self._last_reconcile >= self.cfg.reconcile_s):
            self._dirty = False
            self._last_reconcile = self.clock()
            try:
                if account is None:
                    self.reconcile()
                else:
                    self.reconcile(account=account)
                self._last_ok_reconcile = self.clock()
            except ExchangeError as e:
                log.error("reconcile failed: %s", e)
                self.check_api_dead()
        self.check_unprotected_age()
        self.stream_health()
        self.market_data_guard()
        self.check_transient()
        self.reports()
        try:
            if not backoff:
                self.on_bar_close()                         # scheduled strategy decision (4h close → models step)
        except Exception:  # noqa: BLE001  never skip the guards / dead-man below; bar_guard alerts if it persists
            log.exception("bar decision failed (retry next tick)")
        self.bar_guard()
        if self.line is not None:
            self.line.tick()
            self.line.retire_if_idle()
        ok = self.healthy()
        self.meta["health"] = {"t": self.now_ms(), "ok": ok, "blocks": sorted(self.blocks)}   # read by the external
        if self.deadman is not None:                                                     # pinger (heartbeat_ping.sh)
            self.deadman.maybe_ping(ok)

    def rate_backoff(self) -> float:
        """Seconds left of the REST client's 429/418 backoff (0 if none / fake exchange)."""
        ex = getattr(self.ex, "inner", self.ex)
        until = getattr(ex, "backoff_until", 0) or 0
        clk = getattr(ex, "clock", None)
        left = until - (clk() if callable(clk) else time.time())
        return left if left > 0 else 0.0

    def bar_lag(self) -> tuple[int | None, list]:
        """Latest decision boundary T and what has NOT been committed for it yet: [] when meta.last_bar_close ≥ T and
        every model stepped the bar that closed at T (last_open ≥ T − interval)."""
        iv = self.strategy.decision_interval_ms
        if not iv:
            return None, []
        T = self.now_ms() // iv * iv
        behind = []
        if int(self.meta.get("last_bar_close") or 0) < T:
            behind.append(f"last_bar_close {self.meta.get('last_bar_close')}")
        for s, m in (self.strategy.state.get("models") or {}).items():
            if int(m.get("last_open", -1)) < T - iv:
                behind.append(f"{s} last_open {m.get('last_open')}")
        return T, behind

    def bar_guard(self):
        """TA stale-bar guard: the bar decision for the latest boundary is not committed within bar_stale_s after it →
        block NEW entries + 🚨 (positions / exchange stops untouched); caught up → unblock + ✅."""
        T, behind = self.bar_lag()
        if T is None:
            return
        mins = self.strategy.decision_interval_ms // 60000
        tf = f"{mins // 60}시간" if mins >= 60 and mins % 60 == 0 else f"{mins}분"   # 4h → 4시간, qrmtf 1m → 1분
        lbc = int(self.meta.get("last_bar_close") or 0)
        due = min(T, lbc + self.strategy.decision_interval_ms) if lbc else T   # oldest uncommitted boundary (1m: T moves every minute)
        if behind and self.now_ms() - due > self.cfg.bar_stale_s * 1000:
            detail = f"봉 {datetime.fromtimestamp(T / 1000, KST):%m-%d %H:%M} KST 마감 미반영 · " + ", ".join(behind)[:300]
            if BAR_STALE not in self.blocks:
                self.block(BAR_STALE, detail)
                self._block_alerted.add(BAR_STALE)
                self.alert(f"{tf} 봉 마감 {self.cfg.bar_stale_s:.0f}초 넘게 미반영 — 신규 진입 차단 (포지션·손절 유지, 정리 안 함)",
                           detail, event_ms=due)
            else:
                self.blocks[BAR_STALE] = detail
        elif not behind and BAR_STALE in self.blocks:
            self.blocks.pop(BAR_STALE, None)
            self._block_since.pop(BAR_STALE, None)
            self._block_alerted.discard(BAR_STALE)
            self.notify(f"✅ {tf} 봉 마감 반영 완료 — {'신규 진입 재개' if self.entries_allowed() else '다른 차단 사유 남음: ' + ','.join(self.blocks)}",
                        kind="recovery")

    def healthy(self) -> bool:
        """Dead-man ping only while: started, not halted, last REST reconcile succeeded within 3× reconcile_s, no
        position flagged unprotected, bar decisions current (no stale-bar block)."""
        return (self.started and not self.meta.get("halted") and self.clock() - self._last_ok_reconcile <= 3 * self.cfg.reconcile_s
                and BAR_STALE not in self.blocks
                and not any(j.get("unprotected") for j in self.st["pos"].values())
                and not any(u.get("unprotected") for u in self.st["unknown"].values()))
