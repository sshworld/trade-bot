"""Bundle LINE sleeve. The engine thread alone owns selection, reservations, orders and the journal."""
from __future__ import annotations

import logging
import math
import time
import uuid

from ..events import AccountUpdate, Kline, Mark, OrderUpdate, StreamStatus, Trade
from ..exchange import ExchangeError
from ..rules import D
from .config import SOURCE, SYMBOLS
from .dispatch import Call, Completion, Dispatch, RateNotice
from .orders import Orders, leg_record, net, recoverable, terminal
from .risk import day_check, day_start, has_midnight_base, reconstruct_midnight, size_order
from .timing import measure, summary

log = logging.getLogger("live_v6.line")


def transfers(ex, now):
    rows = ex.income(None, "TRANSFER", day_start(now), require_complete=True)
    if len(rows) >= 1000:
        raise ExchangeError("incomplete KST transfer history")
    return sum((D(r["amount"]) for r in rows if r["time"] <= now), D(0))


def preflight(ex, symbols, sym, start, now):
    positions = ex.positions(symbols)
    if sym in positions and (ex.leverage(sym) != positions[sym]["leverage"]
                             or ex.margin_type(sym) != positions[sym]["margin_type"]):
        raise ExchangeError("LINE symbol configuration disagrees with positionRisk")
    info, book = ex.exchange_info(), ex.book(sym)
    prior = ex.line_trades(sym, start-60_000, None)
    account = ex.account()
    if not account.get("equity_confirmed", True):
        raise ExchangeError("LINE account equity unavailable")
    return (info, account, positions, ex.mark_price(sym), book, ex.brackets(sym), ex.open_orders(sym),
            transfers(ex, now), [f"{f['order_id']}:{f['trade_id']}" for f in prior])


class LineRuntime:
    def __init__(self, ctx, policy, *, feed=None, immediate=False, network=None):
        self.ctx, self.policy = ctx, policy
        self.network = network or getattr(ctx.ex, "base_url", "offline")
        saved = ctx.st.setdefault("line_v1", {})
        self.state = saved if isinstance(saved, dict) else {}
        self.state.setdefault("version", 1)
        self.state.setdefault("network", self.network)
        self.state.setdefault("instance", uuid.uuid4().hex[:12])
        self.state.setdefault("source", SOURCE)
        for key in ("trades", "selection", "used", "day"):
            self.state.setdefault(key, {})
        self.frozen = (self.state is not saved or self.state["version"] != 1
                       or self.state["network"] != self.network or self.state["source"] != SOURCE
                       or not all(isinstance(self.state[k], dict) for k in ("trades", "selection", "used", "day")))
        self.trades = self.state["trades"] if isinstance(self.state["trades"], dict) else {}
        self.invalid = set() if self.frozen else {
            sym for sym, j in self.trades.items()
            if sym not in SYMBOLS or not recoverable(j, sym, self.state["instance"], self.network)}
        self.io = Dispatch(immediate=immediate)
        self.local_queue = self.io.queue
        self.feed = feed
        self.config_error = None
        self.protection_only = False
        try:
            from .history import HistoryFeed
        except ImportError as exc:
            self.protection_only = True
            self.history_error = str(exc)
        else:
            if feed is None and hasattr(ctx.store, "path"):
                self.feed = HistoryFeed(str(ctx.store.path.with_suffix(".line.sqlite")), ctx.ex)
        self.orders = Orders(self)
        self.onboard = {}
        self.watches, self.last_trade, self.claims, self.replacements = {}, {}, {}, {}
        self.bars, self.views, self.published, self.retry = {}, {}, {}, {}
        self.rechecks = {}
        self.disconnected = set()
        self.restoring = set() if self.frozen else set(self.trades)
        self.stopping = False
        self.last_account_ms = self.last_poll_ms = -10**12
        self.clock_sync = {}
        self.valuation = None
        self.account_epoch = 0
        self.market_stream = None

    @property
    def symbols(self):
        return tuple(dict.fromkeys((*SYMBOLS, *self.ctx.cfg.symbols)))

    def start(self):
        if self.config_error:
            self.ctx.alert("LINE 신규 설정 오류 · 저장된 거래 복구", self.config_error)
        if self.protection_only:
            self.ctx.alert("LINE NumPy 계산 불가 · 거래소 보호 주문 대조", self.history_error)
        if self.frozen:
            self.ctx.block("line_journal", "unknown schema or network", "LINE 저널 확인 필요")
            return
        self.expire_day()
        if self.policy.entry == "T":
            for state in self.state["selection"].values():
                state.pop("selected", None)
                state.pop("hour", None)
        for sym, j in list(self.trades.items()):
            if sym in self.invalid:
                self.ctx.alert(f"LINE {sym} 복구 저널 불완전 · 거래소 보호 주문 유지", "거래 ID와 주문 기록 확인 필요")
                continue
            j["restarted"] = True
            if not isinstance(j.get("valid_until"), int):
                self.ctx.alert(f"LINE {sym} 진입 유효시각 누락 · 대기 진입 취소", j["id"])
                j["valid_until"] = self.ctx.now_ms()
            if j["valid_until"] <= self.ctx.now_ms():
                j.setdefault("invalid_after", j["valid_until"])
            if (self.protection_only or not has_midnight_base(self.state["day"], day_start(self.ctx.now_ms()))
                    or self.state["day"].get("halted") or self.ctx.meta.get("daily_halt")
                    or j["policy"] != self.policy.record() or j["valid_until"] <= self.ctx.now_ms()
                    or j["entry"]["status"] == "PLANNED"):
                j["cancel_entry"] = True
            if str(self.ctx.meta.get("halted", "")).startswith("emergency:"):
                self.orders.abort(j, self.ctx.meta["halted"])
            self.kick(sym)
        self.ctx.save()

    def kick(self, sym):
        if self.frozen or sym in self.invalid or sym not in self.trades:
            return
        async def run():
            if sym in self.trades:
                await self.orders.manage(self.trades[sym])
        self.io.run(("orders", sym), run, again=True)
        j = self.trades.get(sym)
        if (j and not j.get("closing") and net(j) > 0 and "deadline" in j
                and not any(leg["role"] == "sl" for leg in j["legs"])):
            self.orders.first_stop(j)

    def owns(self, sym):
        return (self.frozen and sym in SYMBOLS) or sym in self.trades or sym in self.claims

    def expire_day(self):
        day = self.state["day"]
        start = day_start(self.ctx.now_ms())
        if day and day.get("start") != start:
            day.clear()
            day.update(start=start, halted=False)
            self.valuation = None
            self.ctx.save()

    def retire_if_idle(self):
        if self.policy.risk or self.trades or self.frozen or self.io.tasks:
            return
        # The last recovery write is durable and no result can still be in flight.
        from ..exchange import BinanceREST
        inner = getattr(self.ctx.ex, "inner", self.ctx.ex)
        if isinstance(inner, BinanceREST):
            inner.line = None
        if hasattr(inner, "on_rate_limit"):
            inner.on_rate_limit = self.ctx._on_rate_limit
        if self.market_stream is not None:
            self.market_stream.line = None
            self.io.queue.restore_fifo()
        port = getattr(self.ctx.strategy, "port", None)
        if getattr(port, "line", None) is self:
            port.line = None
        self.ctx.line = None
        self.io.close()

    def occupied_elsewhere(self, sym):
        ctx = self.ctx
        if sym in ctx.st["pos"] or sym in ctx.st["unknown"] or sym in ctx.meta.get("cleanup_due", {}) or ctx.in_manual(sym):
            return True
        if any(o.get("sym") == sym for o in ctx.st["intents"].values()):
            return True
        driver = getattr(ctx.strategy, "drv", None)
        return bool(driver and any(s["c"].sym == sym for _, s in driver.book.positions()))

    def available(self, *, existing=None):
        return (self.policy.risk > 0 and not self.protection_only and not self.frozen and not self.stopping and not self.disconnected
                and self.ctx.started and self.ctx.entries_allowed() and not self.ctx.meta.get("daily_halt")
                and not self.ctx.rate_backoff() and not self.state["day"].get("halted")
                and has_midnight_base(self.state["day"], day_start(self.ctx.now_ms()))
                and (not self.restoring or self.restoring == {existing}))

    def account_check(self, equity, cashflow, *, midnight=None):
        before = dict(self.state["day"])
        safe = day_check(self.state["day"], self.ctx.now_ms(), equity, cashflow, midnight=midnight)
        if before != self.state["day"]:
            self.ctx.save()
        if not safe:
            self.suspend("daily_halt" if self.state["day"].get("halted") else "midnight_missing")
        return safe

    def refresh_account(self):
        async def read():
            now = self.ctx.now_ms()
            epoch = self.account_epoch
            try:
                account = await Call(self.ctx.ex.account, ())
                if not account.get("equity_confirmed", True):
                    raise ExchangeError("LINE account equity unavailable")
                observed = self.ctx.now_ms()
                start = day_start(now)
                cashflow = await Call(transfers, (self.ctx.ex, observed))
                midnight = None
                if not has_midnight_base(self.state["day"], start):
                    if now == observed == start:
                        midnight = (D(account["equity"]), cashflow, "snapshot")
                    elif day_start(observed) == start:
                        restored = await Call(reconstruct_midnight, (self.ctx.ex, account, observed))
                        if restored and restored[1] == cashflow:
                            midnight = (restored[0], D(0), "income")
            except (ExchangeError, KeyError, ValueError, TypeError, ArithmeticError):
                self.suspend("account_unavailable")
                return
            if day_start(now) == day_start(self.ctx.now_ms()) and epoch == self.account_epoch:
                self.account_check(D(account["equity"]), cashflow, midnight=midnight)
                self.valuation = (observed, D(account["equity"]), cashflow, account.get("mark_exposure", {}), {})
            server_time = getattr(self.ctx.ex, "server_time", None)
            if self.policy.entry == "T" and server_time and now-self.clock_sync.get("at", 0) >= 60_000:
                begin = self.ctx.now_ms()
                try:
                    remote = await Call(server_time, ())
                except ExchangeError:
                    self.clock_sync.clear()
                else:
                    end = self.ctx.now_ms()
                    self.clock_sync = dict(at=end, clock_offset_ms=remote-(begin+end)/2, uncertainty_ms=(end-begin)/2)
        self.last_account_ms = self.ctx.now_ms()
        self.io.run(("account", ""), read)

    def cancel_pending(self, sym, reason):
        if self.frozen or sym in self.invalid:
            return
        watch = self.watches.pop(sym, None)
        if watch and reason in ("tick_sequence", "history_gap", "stream_down"):
            state = self.state["selection"][sym]
            identity = [watch[0].key, watch[0].side]
            if identity not in state["waiting"]:
                state["waiting"].append(identity)
            state.update(selected=None, reset_minute=self.ctx.now_ms()//60_000)
            self.ctx.save()
        self.claims.pop(sym, None)
        if reason != "plan_changed":
            self.replacements.pop(sym, None)
        j = self.trades.get(sym)
        if j and not terminal(j["entry"]):
            if gate := self.orders.gates.get(j["entry"]["cid"]):
                gate.set()
            invalid = reason in ("boundary_expired", "history_gap", "no_candidate", "plan_changed")
            if not j.get("cancel_entry") or (invalid and "invalid_after" not in j):
                j.update(cancel_entry=True, cancel_reason=reason)
                if invalid:
                    j.setdefault("invalid_after", min(self.ctx.now_ms(), j["valid_until"]))
                self.ctx.save()
            self.kick(sym)

    def suspend(self, reason):
        for sym in set(self.watches) | set(self.claims) | set(self.trades):
            self.cancel_pending(sym, reason)

    def emergency_flatten(self, reason):
        if self.frozen:
            return
        owned = [j for sym, j in self.trades.items() if sym not in self.invalid]
        for j in owned:
            self.orders.mark_closing(j, f"emergency: {reason}")
        self.ctx.save()  # every symbol's decision is durable before the first cancellation or reduction
        self.suspend("emergency")
        for j in owned:
            if self.trades.get(j["sym"]) is j:
                self.orders.cancel_resting_entry(j)
                if net(j) > 0:
                    self.orders.start_flatten(j)
                self.kick(j["sym"])

    def send_allowed(self, j):
        now = self.ctx.now_ms()
        return (self.available(existing=j["sym"]) and not self.occupied_elsewhere(j["sym"]) and not j.get("cancel_entry")
                and now < j["valid_until"] and self.ctx.cfg.trade_from_ms <= now < self.ctx.cfg.trade_until_ms
                and (j["policy"]["entry"] == "L" or 0 <= now-j["times"]["trade_ms"] <= j["policy"]["age_ms"]))

    def budget(self, sym, snapshot, plan, *, requested_ms):
        info, acct, positions, mark, book, tiers, opened, cashflow, _ = snapshot
        if day_start(requested_ms) != day_start(self.ctx.now_ms()):
            return None
        if not self.account_check(D(acct["equity"]), cashflow):
            return None
        room = self.portfolio(sym, positions, acct)
        if room is None:
            return None
        used, reserved_margin, slots = room
        if not self.has_slot(slots, plan.side):
            return None
        return size_order(sym, plan, self.policy, info, acct, positions[sym], mark, book, tiers, used, reserved_margin)

    def has_slot(self, slots, side):
        return (len(slots) < self.ctx.cfg.max_positions and (not self.ctx.cfg.max_same_side
                or list(slots.values()).count(side) < self.ctx.cfg.max_same_side))

    def allows_bundle(self, sym, side, sized, account, positions, *, exclude_intent=None):
        if not self.trades:
            return True
        room = self.portfolio(sym, positions, account, exclude_intent=exclude_intent)
        if room is None:
            return False
        used, margin, slots = room
        cap = min((D(j["policy"]["cap"]) for j in self.trades.values()), default=self.policy.cap)
        return (self.has_slot(slots, side) and used+sized.risk_usdt <= account["equity"]*cap/100
                and margin+sized.margin <= account["available"])

    def portfolio(self, sym, positions, acct, *, exclude_intent=None):
        if self.frozen or self.invalid or not acct.get("equity_confirmed", True) or not acct.get("exposure_confirmed", True):
            return None
        if set(self.symbols) - positions.keys() or any(not isinstance(p, dict) or p.get("amt") is None for p in positions.values()):
            return None
        if set(acct.get("mark_exposure", ())) - positions.keys():
            # The account has an open USDT position outside our attributed stop-risk snapshot.
            return None
        used = pending = acknowledged = D(0)
        slots = {}
        for s, row in positions.items():
            if row["amt"]:
                slots[s] = 1 if row["amt"] > 0 else -1
                if s not in self.trades and s not in self.ctx.st["pos"]:
                    return None  # cannot price the account-wide stop risk of an unowned position
        for s, j in self.trades.items():
            if s == sym:
                continue
            e = j["entry"]
            if j.get("quarantine") or j.get("closing"):
                return None
            slots[s] = j["side"]
            q = net(j)
            if q:
                if (positions[s]["amt"] != j["side"]*q or D(j.get("protected_qty", 0)) < q
                        or not j.get("confirmed_stop") or j.get("deadline")):
                    return None
                used += q * max(D(0), j["side"]*(D(e["avg"])-D(j["confirmed_stop"])))
            if not terminal(e):
                left = D(j["qty"]) - D(e["filled"])
                fraction = left/D(j["qty"])
                used += D(j["risk"])*fraction
                reserve = D(j["margin_reserved"])*fraction
                if e["status"] in ("NEW", "PARTIALLY_FILLED"):
                    reflected = D(acct.get("order_margin_by_symbol", {}).get(s, 0))
                    acknowledged += max(D(0), reserve-reflected)
                else:
                    pending += reserve
        for s, j in self.ctx.st["pos"].items():
            obs = self.ctx.protection_snapshot.get(s, {})
            if obs.get("cid") != j["cid"] or not obs.get("stop") or positions.get(s, {}).get("amt") is None:
                return None
            slots[s] = int(j.get("side", 1))
            used += abs(positions[s]["amt"]) * max(D(0), slots[s]*(D(j["entry_px"])-D(obs["stop"])))
        for cid, it in self.ctx.st["intents"].items():
            if cid == exclude_intent:
                continue
            if not all(it.get(k) for k in ("qty", "ref", "stop_dist", "lev")):
                return None
            s = it["sym"]
            slots[s] = int(it.get("side", 1))
            order = it.get("pending") or {}
            left = max(D(0), D(it["qty"]) - D(order.get("filled", 0)))
            px = D(order.get("price") or it["ref"])
            stop = D(it["stop_abs"]) if it.get("stop_abs") else D(it["ref"]) - slots[s]*D(it["stop_dist"])
            used += left * abs(px - stop)
            pending += max(D(0), left*px/D(it["lev"]) - D(acct.get("order_margin_by_symbol", {}).get(s, 0)))
        return used, pending + acknowledged, slots

    async def recheck(self, j):
        from .selection import decode
        now = self.ctx.now_ms()
        try:
            snap = await Call(preflight, (self.ctx.ex, self.symbols, j["sym"], j["created"], now), j["id"])
        except ExchangeError:
            return False
        pre = j["legs"][0]
        if (set(snap[8]) - set(j["prior_fills"]) or len(snap[6]) != 1
                or not self.orders.valid(j, pre, {o["client_id"]: o for o in snap[6]})):
            return False
        checked = self.budget(j["sym"], snap, decode(j["plan"]), requested_ms=now)
        qty = D(j["qty"])
        if (not checked or D(checked["qty"]) < qty or checked["step"] != j["step"]
                or checked["tick"] != j["tick"] or not self.send_allowed(j)):
            return False
        j.update(ref=checked["ref"], risk=str(qty * abs(D(checked["ref"]) - D(j["initial_stop"]))),
                 margin_reserved=str(qty * D(checked["margin_reserved"]) / D(checked["qty"])))
        return True

    def request(self, sym, plan, minute, timing):
        if self.owns(sym) or self.occupied_elsewhere(sym) or not self.available():
            return
        from .selection import encode
        token = object()
        self.claims[sym] = token
        async def reserve():
            try:
                now = self.ctx.now_ms()
                snap = await Call(preflight, (self.ctx.ex, self.symbols, sym, now, now))
                if snap[6] or self.occupied_elsewhere(sym):
                    return
                sizing = self.budget(sym, snap, plan, requested_ms=now)
                if self.claims.get(sym) is not token or not sizing or not self.available():
                    return
                self.state["seq"] = self.state.get("seq", 0)+1
                cid = f"ln{self.state['instance']}-{self.state['seq']:x}"
                j = dict(sizing, version=1, id=cid, instance=self.state["instance"], network=self.network, sleeve="LINE",
                         sym=sym, side=plan.side, key=plan.key, plan=encode(plan),
                         pivots=sorted(plan.pivots), initial_stop=str(plan.stop), stop=str(plan.stop), tp=str(plan.tp),
                         exit=self.policy.exit, policy=self.policy.record(), legs=[], fills={}, prior_fills=snap[8],
                         created=now, valid_until=(minute//60+1)*3600_000, times=timing)
                j["entry"] = leg_record(j, "entry", j["qty"], plan.entry)
                if self.send_allowed(j):
                    self.trades[sym] = j
                    self.claims.pop(sym, None)
                    self.ctx.save()
                    self.kick(sym)
            except (ExchangeError, KeyError, ValueError) as exc:
                log.warning("LINE %s preflight: %s", sym, exc)
            finally:
                if self.claims.get(sym) is token:
                    self.claims.pop(sym)
        self.io.run(("reserve", sym), reserve, again=True)

    def review(self, j, view):
        from .signals import trailing_stop, update_target
        if not j.get("first_ms"):
            return
        s, snap = j["side"], view.snapshot
        if view.minute-1 > j["first_ms"]//60_000:
            extreme = max if s == 1 else min
            j["extreme"] = str(extreme(D(j["extreme"]), D(view.high if s == 1 else view.low)))
        changed = False
        tick = float(j["tick"])
        for boundary, high, low in view.reviews or ((snap, view.high, view.low),):
            if (boundary.time*60_000 <= j["first_ms"] or boundary.time <= j.get("review", -1)
                    or not math.isfinite(boundary.market.atr)):
                continue
            extreme = (max if s == 1 else min)(float(j.get("boundary_extreme", j["entry"]["avg"])),
                                                high if s == 1 else low)
            j.update(review=boundary.time, boundary_extreme=str(extreme))
            if j.get("be"):
                if boundary.time*60_000 >= j.get("be_ms", 0):
                    j["stop"] = str(trailing_stop(float(j["stop"]), s, extreme, boundary.market.atr, tick))
            else:
                target = update_target(float(j["tp"]), boundary.zones, s, boundary.market.price, float(j["entry"]["avg"]),
                                       boundary.market.atr, j["policy"]["score"], tick)
                if D(target) != D(j["tp"]):
                    j["desired_tp"] = str(target)
                else:
                    j.pop("desired_tp", None)
            changed = True
        if changed:
            self.ctx.save()
            self.kick(j["sym"])

    def publish(self, view):
        sym, t = view.sym, view.minute
        if self.protection_only or self.frozen or sym in self.invalid or t != self.ctx.now_ms()//60_000 or view.snapshot.time != t-t%240:
            return
        from .selection import encode, select
        j = self.trades.get(sym)
        held = j is not None and D(j["entry"]["filled"]) > 0
        if held:
            self.review(j, view)
        self.published[sym] = t
        if not self.policy.risk or not self.available() or self.occupied_elsewhere(sym):
            self.cancel_pending(sym, "not_eligible")
            return
        state = self.state["selection"].setdefault(sym, {})
        if self.policy.entry == "T" and t <= state.get("reset_minute", -1):
            return
        p = select(state, view, self.policy, float(self.ctx.rules[sym].tick_size),
                   set(self.state["used"].get(sym, ())), held)
        self.ctx.save()
        if held:
            return
        if j:
            if p and (j["key"], j["side"], D(j["entry"]["px"]), D(j["initial_stop"])) == (p.key,p.side,D(p.entry),D(p.stop)):
                j.update(valid_until=(t//60+1)*3600_000, tp=str(p.tp), plan=encode(p), pivots=sorted(p.pivots))
                self.ctx.save()
                return
            if p and self.policy.entry == "L":
                self.replacements[sym] = view
            self.cancel_pending(sym, "plan_changed" if p else "no_candidate")
            return
        if p is None:
            self.cancel_pending(sym, "no_candidate")
        elif self.policy.entry == "L":
            self.request(sym, p, t, {})
        else:
            last = self.last_trade.get(sym)
            prior = self.watches.get(sym)
            if prior and prior[0] == p and t//60 == prior[1]//60:
                return
            # A tick already inside before publication cannot trigger a retroactive entry.
            prev = last[2] if last and last[1] >= t*60_000 else D(view.bar[3])
            self.watches[sym] = (p, t, prev, self.ctx.now_ms())

    def tick_trade(self, ev):
        if ev.sym not in SYMBOLS or self.policy.entry != "T":
            return
        sym, now = ev.sym, self.ctx.now_ms()
        last = self.last_trade.get(sym)
        agg_id = getattr(ev, "agg_id", None)
        fresh = (agg_id is not None and 0 <= now-ev.t <= self.policy.age_ms and
                 0 <= now-ev.event_ms <= self.policy.age_ms and not self.disconnected)
        sequential = last and agg_id == last[0]+1 and ev.t >= last[1]
        if not fresh or (last and not sequential):
            if sym in self.watches:
                counter = self.state.setdefault("missed_ticks", {})
                counter[sym] = counter.get(sym, 0)+1
                self.ctx.save()
            self.cancel_pending(sym, "tick_sequence")
            self.last_trade.pop(sym, None)
            return
        self.last_trade[sym] = (ev.agg_id, ev.t, ev.price)
        watch = self.watches.get(sym)
        if not watch:
            return
        p,t,previous,armed = watch
        if self.occupied_elsewhere(sym) or now//3600_000 != t//60 or not self.available():
            self.watches.pop(sym, None)
            return
        if ev.t < armed:
            self.watches.pop(sym, None)
            return
        self.watches[sym] = (p,t,ev.price,armed)
        if sequential and p.side*(previous-D(p.entry)) > 0 >= p.side*(ev.price-D(p.entry)):
            self.watches.pop(sym)
            self.request(sym,p,t,dict(trade_ms=ev.t, event_ms=ev.event_ms, aggregate_id=ev.agg_id,
                                      receive_ns=ev.receive_ns, receive_ms=ev.receive_ms, dequeue_ns=time.monotonic_ns(),
                                      **self.clock_sync))

    def on_event(self, ev):
        if isinstance(ev, Completion):
            self.io.complete(ev)
            return
        if isinstance(ev, RateNotice):
            self.ctx._on_rate_limit(ev.status, ev.seconds)
            return
        if self.frozen or (not self.policy.risk and not self.trades):
            return
        if isinstance(ev, StreamStatus):
            if ev.up:
                self.disconnected.discard(ev.name)
            else:
                self.disconnected.add(ev.name)
                self.last_trade.clear()
                self.views.clear()
                self.suspend("stream_down")
            for s in tuple(self.trades):
                self.kick(s)
        elif isinstance(ev, Trade) and not self.protection_only:
            self.tick_trade(ev)
        elif isinstance(ev, Kline) and not self.protection_only and ev.sym in SYMBOLS and ev.interval == "1m" and ev.closed:
            prior = self.bars.get(ev.sym)
            stamp = ev.bar["open_time"]
            if prior and prior != ev.bar and stamp != prior["open_time"]+60_000:
                self.cancel_pending(ev.sym, "history_gap")
                self.last_trade.pop(ev.sym, None)
                self.views.pop(ev.sym, None)
                self.published.pop(ev.sym, None)
                self.rechecks[ev.sym] = min(stamp, prior["open_time"]+60_000)//60_000
            if not prior or stamp > prior["open_time"]:
                self.bars[ev.sym] = ev.bar
        elif isinstance(ev, OrderUpdate) and ev.sym in self.trades and ev.sym not in self.invalid:
            self.valuation = None
            self.account_epoch += 1
            j, raw = self.trades[ev.sym], ev.raw
            if raw.get("c") == j["entry"]["cid"] and str(raw.get("i")) not in ("", "None"):
                self.orders.record(j, j["entry"], {"id": str(raw["i"]), "status": raw.get("X"),
                                   "executed_qty": raw.get("z", 0), "avg_price": raw.get("ap", 0)}, raw.get("T") or ev.t)
                self.ctx.save()
            self.kick(ev.sym)
        elif isinstance(ev, AccountUpdate):
            self.valuation = None
            self.account_epoch += 1
            if not self.protection_only:
                self.refresh_account()
            for s in tuple(self.trades):
                self.kick(s)
        elif isinstance(ev, Mark) and not self.protection_only:
            if self.valuation:
                at, equity, transfers_seen, exposure, changed = self.valuation
                if ev.sym in exposure and at <= ev.t <= self.ctx.now_ms() and day_start(at) == day_start(self.ctx.now_ms()):
                    qty, entry, upnl = exposure[ev.sym]
                    changed[ev.sym] = (ev.price-entry)*qty-upnl
                    self.account_check(equity+sum(changed.values()), transfers_seen)
            if self.ctx.now_ms()-self.last_account_ms >= 1000:
                self.refresh_account()

    def fetch(self, sym, minute):
        async def load():
            try:
                j = self.trades.get(sym, {})
                since = max(j.get("first_ms", 0)//60_000+1, j.get("extreme_cursor", 0)) if "first_ms" in j else None
                review = max(j["first_ms"]//60_000+1, j.get("review", 0)) if since is not None else None
                recheck = self.rechecks.get(sym)
                v = await Call(self.feed.fetch, (sym, minute, self.onboard[sym], self.bars.get(sym), since, review, recheck))
                if v is not None and recheck == self.rechecks.get(sym) and v.minute == self.ctx.now_ms()//60_000:
                    self.rechecks.pop(sym, None)
                    self.state.get("data_errors", {}).pop(sym, None)
                    self.views[sym] = v
            except (ValueError, ExchangeError, OSError) as exc:
                self.cancel_pending(sym, "history_gap")
                self.views.pop(sym, None)
                self.retry[sym] = self.ctx.now_ms()+5000
                self.state.setdefault("data_errors", {})[sym] = str(exc)
                self.ctx.save()
                log.warning("LINE %s history: %s", sym, exc)
        self.io.run(("history", sym), load)

    def tick(self):
        while not self.local_queue.empty():
            self.on_event(self.local_queue.get_nowait())
        if self.frozen:
            return
        now = self.ctx.now_ms()
        self.expire_day()
        if not self.policy.risk and not self.trades:
            return
        minute = now//60_000
        if not self.protection_only and now-self.last_account_ms >= 1000 and not self.ctx.rate_backoff():
            self.refresh_account()
        for s, v in list(self.views.items()):
            if v.minute != minute:
                self.views.pop(s)
                continue
            if int(self.ctx.meta.get("last_bar_close", 0)) >= minute*60_000:
                self.publish(self.views.pop(s))
                j = self.trades.get(s)
                if j and "first_ms" in j:
                    j["extreme_cursor"] = minute
        if not self.available() and not self.restoring:
            self.suspend("entries_blocked")
        for s, j in list(self.trades.items()):
            if s in self.invalid:
                continue
            if self.orders.overdue(j):
                self.orders.abort(j, "protection_deadline")
                self.orders.start_flatten(j)
            if s in self.published and minute > self.published[s]+1:
                self.cancel_pending(s, "history_gap")
            if not terminal(j["entry"]) and now >= j["valid_until"]:
                self.cancel_pending(s, "boundary_expired")
            if (self.orders.overdue(j) or now >= j.get("expires", 2**63) or
                    now-self.last_poll_ms >= self.ctx.cfg.reconcile_s*1000):
                self.kick(s)
        if now-self.last_poll_ms >= self.ctx.cfg.reconcile_s*1000:
            self.last_poll_ms = now
        for s, watch in list(self.watches.items()):
            if watch[1]//60 != minute//60 or self.occupied_elsewhere(s):
                self.cancel_pending(s, "watch_expired")
        if self.feed and not self.protection_only and not self.stopping and not self.ctx.rate_backoff():
            if getattr(self.ctx.ex, "weight_now", lambda: 0)() >= self.ctx.cfg.pace_weight:
                return
            for s in SYMBOLS if self.policy.risk else tuple(self.trades):
                if (s in self.onboard and self.published.get(s) != minute and s not in self.views and now >= self.retry.get(s,0)):
                    self.fetch(s, minute)

    def protection_timeout(self, timeout):
        if self.frozen:
            return timeout
        deadlines = [j["deadline"] for sym, j in self.trades.items() if sym not in self.invalid
                     and "deadline" in j and not j.get("closing") and net(j) > 0]
        if deadlines:
            return min(timeout, max(0, min(deadlines) - self.ctx.now_ms()) / 1000)
        return timeout

    def finish(self, j):
        sym = j["sym"]
        if self.trades.get(sym) is j:
            self.restoring.discard(sym)
            j["closed_ms"] = self.ctx.now_ms()
            j["actual_risk"] = str(abs(D(j["entry"]["avg"])-D(j["initial_stop"]))*D(j["entry"]["filled"]))
            samples = self.state.setdefault("latency_samples", {}).setdefault(sym, [])
            sample = measure(j)
            if D(j["entry"]["filled"]):
                sample["entry_slip_bp"] = float((D(j["entry"]["avg"])/D(j["entry"]["px"])-1)*10000*j["side"])
            samples.append(sample)
            del samples[:-256]
            j["latencies"] = summary(samples)
            self.ctx._emit("trades", lambda: dict(j, event="line_closed"))
            self.state.setdefault("last_closed", {})[sym] = j
            self.orders.gates.pop(j["entry"]["cid"], None)
            del self.trades[sym]
            self.ctx.save()
            replacement = self.replacements.pop(sym, None)
            if replacement and not D(j["entry"]["filled"]):
                self.publish(replacement)

    def shutdown(self):
        self.stopping = True
        if self.frozen:
            return
        self.suspend("shutdown")
        for sym in tuple(self.trades):
            self.kick(sym)

    def draining(self):
        writes = ("orders", "reserve", "entry", "cancel", "protect", "stop", "first_sl", "flatten")
        return not self.frozen and (any(k[0] in writes for k in self.io.tasks) or any(
            not terminal(j["entry"]) or j.get("cleanup_due") or j.get("closing") or j.get("deadline")
            for sym, j in self.trades.items() if sym not in self.invalid))

    def drain_tick(self):
        if self.ctx.now_ms()-self.last_poll_ms >= 500:
            self.last_poll_ms = self.ctx.now_ms()
            for sym in tuple(self.trades):
                self.kick(sym)
