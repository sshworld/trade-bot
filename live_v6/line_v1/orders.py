"""Journalled order state machine. Every exchange write has a persisted, trade-specific identity."""
from __future__ import annotations

import time
from threading import Event

from ..exchange import ExchangeError, OrderRejected
from ..rules import D, ceil_to, floor_to
from .dispatch import Call

DONE = {"FILLED", "FINISHED", "CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "UNSENT", "ABSENT"}
WORKING = {"NEW", "PARTIALLY_FILLED"}
ALGO = {"pre", "sl", "tp"}


def send_entry(fn, args, revoked, clock, deadline):
    if revoked.is_set() or clock() >= deadline:
        raise OrderRejected(0, "LINE plan expired before transmission")
    stamp = time.monotonic_ns()
    return dict(fn(*args), sent_ns=stamp, received_ns=time.monotonic_ns())


def remaining(leg):
    return max(D(0), D(leg["qty"]) - D(leg["filled"]))


def net(j):
    return D(j["entry"]["filled"]) - sum((D(o["filled"]) for o in j["legs"]), D(0))


def exit_side(j):
    return "SELL" if j["side"] == 1 else "BUY"


def terminal(leg):
    if leg["role"] in ALGO and leg["status"] == "FINISHED" and not leg.get("child"):
        return False
    return leg["status"] in DONE and (not leg.get("child") or leg.get("child_status") in DONE)


def leg_record(j, role, qty, px=0):
    return {"cid": f"{j['id']}-{role}{len(j['legs'])}", "role": role, "qty": str(qty), "px": str(px),
            "filled": "0", "avg": "0", "status": "PLANNED"}


def recoverable(j, sym, instance, network):
    """Check the identities and persisted inputs used before issuing any recovery order."""
    try:
        policy = j["policy"]
        if (j["version"] != 1 or (j["sym"], j["instance"], j["network"], j["sleeve"]) != (sym, instance, network, "LINE")
                or not j["id"].startswith(f"ln{instance}-") or j["side"] not in (-1, 1)
                or policy["entry"] not in ("L", "T") or policy["exit"] not in ("E1", "E2")
                or j["exit"] not in ("E1", "E2") or not isinstance(policy["ack_ms"], int) or policy["ack_ms"] <= 0
                or not isinstance(j["created"], int) or not isinstance(j["legs"], list)
                or not isinstance(j["pivots"], list) or not isinstance(j["fills"], dict) or not isinstance(j["times"], dict)):
            return False
        for k in ("qty", "tick", "step", "min_qty", "initial_stop", "stop", "tp", "risk", "margin_reserved"):
            value = D(j[k])
            if not value.is_finite() or value <= 0:
                return False
        if not D(policy["cap"]).is_finite() or D(policy["cap"]) <= 0:
            return False
        if j["entry"]["role"] != "entry" or any(leg["role"] not in ALGO | {"close"} for leg in j["legs"]):
            return False
        indexed_legs = [(0, j["entry"]), *enumerate(j["legs"])]
        for index, leg in indexed_legs:
            role = leg["role"]
            if (leg["cid"] != f"{j['id']}-{role}{index}" or not isinstance(leg["status"], str)
                    or not 0 <= D(leg["filled"]) <= D(leg["qty"]) or not D(leg["px"]).is_finite()
                    or not D(leg["avg"]).is_finite()):
                return False
        if D(j["entry"]["filled"]) and not all(isinstance(j.get(k), int) for k in ("first_ms", "expires")):
            return False
        return all(isinstance(j[k], int) for k in ("deadline", "invalid_after", "expires", "first_ms") if k in j)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return False


def executions_and_position(ex, sym, start, cursor):
    fills = ex.line_trades(sym, start, cursor)
    return fills, ex.positions((sym,)).get(sym)


def observe_exchange(ex, sym, specs, start, cursor):
    """Run on an I/O worker with immutable identifiers. Fetch both order books and actual children."""
    opened = ex.open_orders(sym)
    rows = {}
    for cid, role, known_done in specs:
        if known_done:
            continue
        r = ex.algo_order(sym, cid) if role in ALGO else ex.get_order(sym, cid)
        if r is not None:
            if r.get("client_id", cid) != cid or r.get("symbol", sym) != sym:
                raise ExchangeError(f"{sym} order identity mismatch")
        rows[cid] = r   # None is an explicit CID miss. Failed reads raise and cannot authorize a retry.
    fills, pos = executions_and_position(ex, sym, start, cursor)
    return opened, rows, fills, pos


class Orders:
    def __init__(self, runtime):
        self.rt = runtime
        self.ctx = runtime.ctx
        self.ex = self.ctx.ex
        self.gates = {}
        self.sending = set()

    def record(self, j, leg, row, when=0):
        """Stream and REST report cumulative quantity. Never add a REST total to a stream fill."""
        qty = D(row.get("executed_qty", 0))
        if qty < 0 or qty > D(leg["qty"]):
            raise ExchangeError("LINE order quantity outside intent")
        if row.get("id") not in (None, "", "None", "0"):
            oid = str(row["id"])
            if leg.get("oid", oid) != oid:
                raise ExchangeError("LINE order ID changed")
            leg["oid"] = oid
        if row.get("order_id") not in (None, "", "0", "None"):
            leg["child"] = str(row["order_id"])
            leg["child_status"] = row.get("order_status") or leg.get("child_status")
        status = row.get("status")
        if status == "FILLED" and (qty <= 0 or qty != D(leg["qty"])):
            raise ExchangeError("incomplete LINE filled-order report")
        if status and (leg["status"] not in DONE or status in DONE):
            leg["status"] = status
        if qty > D(leg["filled"]):
            leg.update(filled=str(qty), avg=str(row.get("avg_price") or 0))
            if leg is j["entry"]:
                j.pop("flat_seen", None)
                first = "first_ms" not in j
                stamp = int(when or row.get("update_time") or self.ctx.now_ms())
                if first:
                    j.update(first_ms=stamp, expires=(stamp//60_000 + 10080)*60_000, extreme=leg["avg"])
                j["first_ms"] = min(j["first_ms"], stamp)
                j["expires"] = (j["first_ms"]//60_000 + 10080)*60_000
                j["deadline"] = min(j.get("deadline", 2**63), self.ctx.now_ms() + j["policy"]["ack_ms"])
                j["cancel_entry"] = True
                used = self.rt.state["used"].setdefault(j["sym"], [])
                used[:] = sorted(set(used) | set(j["pivots"]))
                if first and j["policy"]["exit"] == "E2":
                    half = floor_to(qty/2, D(j["step"]))
                    if min(half, qty-half) < D(j["min_qty"]):
                        j["exit"] = "E1"
                        j["fallback"] = "partial_below_minimum"
                j["times"].setdefault("first_seen_ns", time.monotonic_ns())
        elif qty and qty == D(leg["filled"]) and D(row.get("avg_price") or 0) > 0:
            leg["avg"] = str(row["avg_price"])

    async def issue(self, j, leg):
        if leg["status"] != "PLANNED":
            return
        sym, cid, role = j["sym"], leg["cid"], leg["role"]
        q, px = D(leg["qty"]), D(leg["px"])
        side = exit_side(j)
        if role == "entry":
            if not self.rt.send_allowed(j):
                leg["status"] = "UNSENT"
                self.ctx.save()
                return
            side = "BUY" if j["side"] == 1 else "SELL"
            fn, args = ((self.ex.limit_gtc, (sym, side, q, px, cid)) if j["policy"]["entry"] == "L"
                        else (self.ex.market, (sym, side, q, cid)))
            gate = self.gates.setdefault(cid, Event())
            deadline = j["valid_until"]
            if j["policy"]["entry"] == "T":
                deadline = min(deadline, j["times"]["trade_ms"]+j["policy"]["age_ms"]+1)
            fn, args = send_entry, (fn, args, gate, self.ctx.now_ms, deadline)
            j["times"]["send_ns"] = time.monotonic_ns()
        elif role == "close":
            fn, args = self.ex.market, (sym, side, q, cid, True)
        elif role == "tp":
            fn, args = self.ex.take_profit, (sym, side, px, cid, q, "CONTRACT_PRICE")
        else:
            fn, args = self.ex.stop, (sym, side, px, cid, q)
        leg["status"] = "SENDING"
        leg.pop("cid_missing", None)
        self.ctx.save()
        self.sending.add(cid)
        try:
            row = await Call(fn, args, cid)
        except OrderRejected as exc:
            if leg["status"] == "SENDING" and exc.code not in (-1006, -1007, -4116):
                # Timeouts and duplicate CID responses require an identity lookup.
                leg.update(status="REJECTED", error=str(exc))
        except ExchangeError as exc:
            leg["error"] = str(exc)
        else:
            if row.get("client_id") == cid and row.get("symbol", sym) == sym:
                self.record(j, leg, row)
                if role == "entry":
                    j["times"].update(send_ns=row["sent_ns"], reply_ns=row["received_ns"],
                                      exchange_order_ms=row.get("update_time"))
        finally:
            self.sending.discard(cid)
        self.ctx.save()

    def plan_leg(self, j, role, qty, px):
        for leg in j["legs"]:
            if (leg["status"] == "UNSENT" and leg["role"] == role
                    and D(leg["qty"]) == qty and D(leg["px"]) == D(px)):
                leg["status"] = "PLANNED"
                return leg
        leg = leg_record(j, role, qty, px)
        j["legs"].append(leg)
        return leg

    async def add(self, j, role, qty, px=0):
        leg = self.plan_leg(j, role, qty, px)
        await self.issue(j, leg)
        return leg

    def mark_closing(self, j, reason):
        j.setdefault("closing", reason)
        if gate := self.gates.get(j["entry"]["cid"]):
            gate.set()
        j["cancel_entry"] = True

    def cancel_resting_entry(self, j):
        entry = j["entry"]
        if entry.get("oid") and not terminal(entry):
            self.begin_cancel(j, entry, {"kind": "std", "symbol": j["sym"], "id": entry["oid"], "client_id": entry["cid"]})

    def abort(self, j, reason):
        first = not j.get("closing")
        self.mark_closing(j, reason)
        self.ctx.save()
        if first:
            self.cancel_resting_entry(j)
            self.ctx.alert(f"LINE {j['sym']} 진입 중단 및 잔량 대조", f"{j['id']} {reason}")

    def begin_cancel(self, j, leg, row):
        if row is not None:
            self.rt.io.run(("cancel", leg["cid"]), lambda: self.cancel(j, leg, row))

    def keep_existing_protection(self, j):
        halt = self.ctx.meta.get("halted")
        return (j.get("unmatched") or self.rt.stopping or self.rt.protection_only or self.rt.disconnected
                or self.ctx.blocks or self.ctx.meta.get("peak_dd") or self.ctx.rate_backoff()
                or (halt and not str(halt).startswith("daily_loss:")))

    async def cancel(self, j, leg, row, *, flat=False):
        if not row or row.get("symbol") != j["sym"]:
            return
        child = leg["role"] in ALGO and row["kind"] == "std"
        if not child and (row["client_id"] != leg["cid"] or (row["kind"] == "algo") != (leg["role"] in ALGO)):
            return
        if not row.get("id") or str(row["id"]) != leg.get("child" if child else "oid"):
            return
        if not flat and leg is not j["entry"] and net(j) > 0 and self.keep_existing_protection(j):
            return
        leg["cancel_due"] = True
        self.ctx.save()
        try:
            await Call(self.ex.cancel, (j["sym"], row), leg["cid"])
        except ExchangeError as exc:
            leg["cancel_error"] = str(exc)

    def absorb(self, j, opened, status, fills):
        legs = [j["entry"], *j["legs"]]
        known = {o["cid"]: o for o in legs}
        for cid, row in status.items():
            if row is not None:
                self.record(j, known[cid], row)
        by_order = {o.get("child") if o["role"] in ALGO else o.get("oid"): o for o in legs}
        foreign = False
        for row in opened:
            leg = known.get(row["client_id"])
            if leg is None:
                # Conditional children have a separate ordinary-order client ID.
                if row["kind"] == "std" and row["id"] in by_order:
                    continue
                foreign = True
                continue
            if row.get("symbol") != j["sym"] or (leg.get("oid") and str(row["id"]) != leg["oid"]):
                foreign = True
                continue
            if row.get("id"):
                leg["oid"] = str(row["id"])
        rows = dict(j.get("unmatched", {}))
        for f in fills:
            if not str(f.get("trade_id", "")).isdigit():
                raise ExchangeError("LINE execution without trade ID")
            key = f"{f['order_id']}:{f['trade_id']}"
            if key not in j["fills"] and key not in j.get("prior_fills", ()):
                rows[key] = {k: str(f[k]) for k in ("trade_id", "order_id", "qty", "price", "side", "commission", "time")}
                rows[key].update(maker=f.get("maker"), commission_asset=f.get("commission_asset"),
                                 realized_pnl=str(f.get("realized_pnl", 0)))
        for key, f in list(rows.items()):
            leg = by_order.get(f["order_id"])
            if not leg or f["side"] != (("BUY" if j["side"] == 1 else "SELL") if leg is j["entry"] else exit_side(j)):
                continue
            j["fills"][key] = dict(f, cid=leg["cid"])
            del rows[key]
        j["unmatched"] = rows
        if fills:
            j["from_id"] = max(j.get("from_id", 0), max(int(f["trade_id"]) for f in fills) + 1)
        # A final fill can lead the order-status endpoint. Sum unique fills as a separate observation.
        for leg in legs:
            leg_fills = [f for f in j["fills"].values() if f["cid"] == leg["cid"]]
            qty = sum((D(f["qty"]) for f in leg_fills), D(0))
            if qty:
                first_ms = min(int(f["time"]) for f in leg_fills)
                if leg is j["entry"] and first_ms < j.get("first_ms", first_ms):
                    j.update(first_ms=first_ms, expires=(first_ms//60_000+10080)*60_000)
                if qty >= D(leg["filled"]):
                    avg = sum(D(f["qty"])*D(f["price"]) for f in leg_fills) / qty
                    self.record(j, leg, {"executed_qty": qty, "avg_price": avg}, first_ms)
        # A GTC may fill again after its entire earlier quantity exited, all between two polls.
        balance = D(0)
        flat_after_fill = False
        for fill in sorted(j["fills"].values(), key=lambda f: (int(f["time"]), int(f["trade_id"]))):
            if fill["cid"] == j["entry"]["cid"]:
                if flat_after_fill:
                    j.setdefault("closing", "late_entry_after_exit")
                    j["cancel_entry"] = True
                balance += D(fill["qty"])
            else:
                balance -= D(fill["qty"])
                flat_after_fill |= balance == 0
        self.ctx.save()
        return foreign or bool(rows)

    @staticmethod
    def valid(j, leg, opened):
        row = opened.get(leg["cid"])
        return bool(row and leg["status"] == "NEW" and row.get("status", "NEW") == "NEW"
                    and row["kind"] == "algo" and row["symbol"] == j["sym"] and str(row["id"]) == leg.get("oid")
                    and row["side"] == exit_side(j) and row["reduce_only"] and not row["close_position"]
                    and D(row["qty"]) == D(leg["qty"]) and D(row["stop_price"]) == D(leg["px"])
                    and row["type"] == ("TAKE_PROFIT_MARKET" if leg["role"] == "tp" else "STOP_MARKET")
                    and row.get("working_type") == ("CONTRACT_PRICE" if leg["role"] == "tp" else "MARK_PRICE"))

    async def observe(self, j):
        legs = [j["entry"], *j["legs"]]
        uncertain = [leg for leg in legs if leg["status"] == "SENDING" and leg["cid"] not in self.sending]
        specs = tuple((o["cid"], o["role"], terminal(o) or o["status"] == "PLANNED") for o in legs)
        rows, states, fills, pos = await Call(observe_exchange, (self.ex, j["sym"], specs, j["created"]-60_000,
                                                                  j.get("from_id")), j["id"])
        foreign = self.absorb(j, rows, states, fills)
        opened = {o["client_id"]: o for o in rows}
        # Never race a POST in this process, or infer absence from just an empty open-order list.
        # Two complete CID/fill/position observations also cover a restart just before the POST.
        flat_cleanup = (pos and pos.get("amt") == 0 and j.get("flat_seen") is not None
                        and j.get("cancel_entry") and terminal(j["entry"]))
        if flat_cleanup or (not j["unmatched"] and pos and pos.get("amt") == net(j)*j["side"]):
            for leg in uncertain:
                cid = leg["cid"]
                if (leg["status"] != "SENDING" or cid in self.sending or cid in opened or states[cid] is not None
                        or leg.get("oid") or D(leg["filled"])):
                    leg.pop("cid_missing", None)
                    continue
                if leg.get("cid_missing"):
                    if flat_cleanup:
                        leg["status"] = "ABSENT"  # retired CID, never reuse it against this account
                    else:
                        leg["status"] = "PLANNED" if leg is j["entry"] and not j.get("cancel_entry") else "UNSENT"
                    leg.pop("cid_missing")
                    if leg["role"] == "sl":
                        j.pop("sl_attempt", None)
                else:
                    leg["cid_missing"] = True
            if uncertain:
                self.ctx.save()
        for leg in legs:
            if leg.get("child"):
                child = next((o for o in rows if o["kind"] == "std" and str(o["id"]) == leg["child"]), None)
                if child:
                    opened[leg["child"]] = child
        return opened, pos, foreign

    async def manage(self, j):
        # One round after each write verifies the new state. Slow/unknown responses yield until a fresh event/poll.
        for _ in range(12):
            try:
                opened, pos, foreign = await self.observe(j)
            except ExchangeError:
                j.pop("flat_seen", None)
                if self.overdue(j):
                    self.abort(j, "protection_deadline")
                    self.start_flatten(j)
                return
            entry = j["entry"]
            qty = net(j)
            if foreign:
                if not j.get("quarantine"):
                    self.ctx.alert(f"LINE {j['sym']} 소유권 대조 보류", j["id"])
                j["quarantine"] = "external order or unmatched execution"
            elif j.get("quarantine") and not j.get("unmatched"):
                # A delayed child order ID can explain the previously unjoined fill.
                if pos and pos["amt"] == qty*j["side"]:
                    j.pop("quarantine")
                    j["cancel_entry"] = True
            if j.get("quarantine"):
                # Withdraw the remaining entry. Resting foreign orders do not change the owned size.
                j["cancel_entry"] = True
                if gate := self.gates.get(entry["cid"]):
                    gate.set()
                if entry["status"] == "PLANNED":
                    entry["status"] = "UNSENT"
                self.begin_cancel(j, entry, opened.get(entry["cid"]))
                self.ctx.save()
            if pos is None or pos.get("amt") is None:
                j.pop("flat_seen", None)
                return
            if j.get("cancel_entry") and entry["status"] == "PLANNED":
                entry["status"] = "UNSENT"
            if self.overdue(j):
                self.abort(j, "protection_deadline")
            if pos["amt"] != qty*j["side"]:
                if pos["amt"] == 0 and qty > 0:
                    # The position row can lag the first fill. Stop further entry and require
                    # a second explicit flat after its terminal ACK before removing protection.
                    j["cancel_entry"] = True
                    self.begin_cancel(j, entry, opened.get(entry["cid"]))
                    if terminal(entry) and j.get("flat_seen") is not None:
                        if await self.cleanup(j, opened, external_qty=qty):
                            continue
                        return
                    j["flat_seen"] = self.ctx.now_ms()
                else:
                    j.pop("flat_seen", None)
                self.ctx.save()
                return
            j.pop("flat_seen", None)
            if qty and j.get("unmatched"):
                return
            if qty == 0 and (terminal(entry) or j.get("cancel_entry") or j.get("closing")):
                if D(entry["filled"]) > 0:
                    j["cleanup_due"] = True
                if await self.cleanup(j, opened):
                    continue
                return
            if qty == 0:
                if not await self.pending(j, opened):
                    return
                continue
            if D(entry["avg"]) <= 0 or j["side"]*(D(entry["avg"]) - D(j["initial_stop"])) <= 0:
                self.abort(j, "fill_outside_structure")
            if j.get("invalid_after") is not None and j["first_ms"] >= j["invalid_after"]:
                self.abort(j, "fill_after_invalid_plan")
            if j.get("cleanup_due") or any(o["role"] in ("pre", "sl") and D(o["filled"]) for o in j["legs"]):
                self.abort(j, "residual_after_exit")
            if self.ctx.now_ms() >= j["expires"]:
                self.abort(j, "seven_days")
            if j.get("closing"):
                self.start_flatten(j)
                return
            if not await self.protect(j, opened, qty):
                return
        self.ctx.save()

    def overdue(self, j):
        return "deadline" in j and self.ctx.now_ms() >= j["deadline"] and net(j) > 0

    async def pending(self, j, opened):
        entry = j["entry"]
        pre = next((o for o in j["legs"] if o["role"] == "pre" and o["status"] != "UNSENT"), None)
        if pre is None:
            if entry["status"] != "PLANNED" or not self.rt.send_allowed(j):
                self.abort(j, "entry_invalid")
                return True
            await self.add(j, "pre", D(j["qty"]), j["initial_stop"])
            return True
        if not self.valid(j, pre, opened):
            if pre["status"] == "SENDING" and not pre.get("oid"):
                return False
            self.abort(j, "pre_stop_unconfirmed")
            return True
        if entry["status"] == "PLANNED":
            if j["sym"] in self.rt.restoring and not self.ctx.started:
                return False
            j["times"]["pre_confirm_ns"] = time.monotonic_ns()
            # Re-read live ownership, account, execution quote and daily halt after the pre-stop round trip.
            if not await self.rt.recheck(j):
                j["cancel_entry"] = True
                self.ctx.save()
                return True
            # An authenticated fill can precede the HTTP acknowledgement of this very order.
            # Leave the symbol's manager free to protect it while the original POST is in flight.
            async def transmit():
                await self.issue(j, entry)
                if self.rt.trades.get(j["sym"]) is j:
                    self.rt.kick(j["sym"])
            self.rt.io.run(("entry", j["id"]), transmit)
            return False
        if entry["status"] in WORKING:
            self.rt.restoring.discard(j["sym"])
        return False

    async def cancel_owned(self, j, opened):
        attempted = False
        for leg in [j["entry"], *j["legs"]]:
            for key in (leg["cid"], leg.get("child")):
                row = opened.get(key)
                if row and row["symbol"] == j["sym"] and str(row["id"]) in (leg.get("oid"), leg.get("child")):
                    await self.cancel(j, leg, row, flat=True)
                    attempted = True
        return attempted

    async def cleanup(self, j, opened, *, external_qty=0):
        entry = j["entry"]
        if not terminal(entry):
            # A flat read while a GTC cancellation is in flight is not permission to remove the pre-stop.
            row = opened.get(entry["cid"])
            retry = row and not entry.get("cancel_due")
            self.begin_cancel(j, entry, row)
            return retry
        j["cleanup_due"] = True
        self.ctx.save()
        attempted = await self.cancel_owned(j, opened)
        if attempted:
            # Never infer absence from the cancel response. A fresh pair of order lists is required.
            retry = not j.get("cleanup_retry")
            j["cleanup_retry"] = True
            return retry
        legs = [j["entry"], *j["legs"]]
        if not all(terminal(o) or o["status"] == "PLANNED" for o in legs):
            return False
        for o in legs:
            matched = sum((D(f["qty"]) for f in j["fills"].values() if f["cid"] == o["cid"]), D(0))
            if matched != D(o["filled"]):
                return False
        if "first_ms" in j:
            try:
                funding = await Call(self.ex.income, (j["sym"], "FUNDING_FEE", j["first_ms"]), j["id"])
            except ExchangeError:
                return False
            if len(funding) >= 1000:
                return False
            j["funding"] = str(sum((D(f["amount"]) for f in funding), D(0)))
        if external_qty:
            j.update(closing="external_flat", external_close_qty=str(external_qty))
            self.ctx.alert(f"LINE {j['sym']} 외부 청산 확인", f"{j['id']} · 거래소 잔량 0 · 장부 차이 {external_qty}")
        self.rt.finish(j)
        return False

    async def owned_quantity(self, j):
        # This read has no dependency on the historical status of an unrelated or cancelled Algo.
        try:
            fills, pos = await Call(executions_and_position, (self.ex, j["sym"], j["created"]-60_000,
                                                              j.get("from_id")), j["id"])
        except ExchangeError:
            return None
        if self.rt.trades.get(j["sym"]) is not j:
            return None
        self.absorb(j, (), {}, fills)
        qty = net(j)
        if pos and pos.get("amt") == qty*j["side"] and not j["unmatched"] and qty > 0:
            return qty
        return None

    def first_stop(self, j):
        async def protect_fill():
            qty = await self.owned_quantity(j)
            if not qty or j.get("closing") or any(o["role"] == "sl" and not terminal(o) for o in j["legs"]):
                return
            if qty < D(j["min_qty"]):
                self.abort(j, "unprotectable_quantity")
                self.start_flatten(j)
                return
            leg = self.plan_leg(j, "sl", qty, j["stop"])
            self.send_protection(j, leg, reject_reason="stop_rejected")
        self.rt.io.run(("first_sl", j["id"]), protect_fill)

    def start_flatten(self, j):
        async def reduce():
            qty = await self.owned_quantity(j)
            if qty is None or any(o["role"] == "close" and not terminal(o) for o in j["legs"]):
                return
            close = await self.add(j, "close", qty)
            if close["status"] not in ("REJECTED", "SENDING"):
                self.rt.kick(j["sym"])
        self.rt.io.run(("flatten", j["id"]), reduce)

    def send_protection(self, j, leg, *, reject_reason=None):
        async def send():
            await self.issue(j, leg)
            if self.rt.trades.get(j["sym"]) is not j:
                return
            if leg["status"] == "REJECTED" and reject_reason:
                self.abort(j, reject_reason)
                if leg["role"] == "sl":
                    self.start_flatten(j)
            # Reconcile on acknowledgement. An inconclusive POST is resolved by the next
            # CID observation, without keeping the manager (and its deadline) behind it.
            if leg["status"] != "SENDING" or leg.get("oid"):
                self.rt.kick(j["sym"])

        self.rt.io.run(("stop" if leg["role"] == "sl" else "protect", leg["cid"]), send)

    async def protect(self, j, opened, qty):
        legs = j["legs"]
        entry = j["entry"]
        if not terminal(entry):
            self.begin_cancel(j, entry, opened.get(entry["cid"]))
        sl = [o for o in legs if o["role"] == "sl"]
        tp = [o for o in legs if o["role"] == "tp"]
        taken = sum((D(o["filled"]) for o in tp), D(0))
        needed = qty if j["exit"] == "E1" else max(D(0), floor_to(D(entry["filled"])/2, D(j["step"]))-taken)
        if qty < D(j["min_qty"]) or (needed and needed < D(j["min_qty"])):
            self.abort(j, "unprotectable_quantity")
            return True
        live_sl = [o for o in sl if self.valid(j, o, opened)]
        live_tp = [o for o in tp if self.valid(j, o, opened)]
        covered = sum((remaining(o) for o in live_tp), D(0))
        # A triggered child can still fill. Its remaining amount already belongs to this target.
        inflight = [o for o in tp if not terminal(o) and o not in live_tp]
        covered += sum((remaining(o) for o in inflight if o.get("child") and o.get("child_status") in WORKING), D(0))
        adequate = next((o for o in live_sl if D(o["qty"]) >= qty and D(o["px"]) == D(j["stop"])), None)
        backup = next((o for o in live_sl if D(o["qty"]) >= qty), None)
        if not backup or covered < needed:
            j.setdefault("deadline", self.ctx.now_ms()+j["policy"]["ack_ms"])
        revision = [j["stop"], j.get("review")]
        try_stop = not backup or j.get("sl_attempt") != revision
        if not adequate and try_stop and not any(not terminal(o) and o not in live_sl for o in sl):
            j["sl_attempt"] = revision
            new = self.plan_leg(j, "sl", qty, j["stop"])
            self.send_protection(j, new, reject_reason=None if backup else "stop_rejected")
            return False
        adequate = adequate or backup
        if not adequate:
            return False
        if covered < needed and not inflight:
            new = self.plan_leg(j, "tp", needed-covered, j["tp"])
            self.send_protection(j, new, reject_reason="initial_tp_rejected")
            return False
        if covered < needed:
            return False
        if not self.rt.protection_only and j["exit"] == "E2" and not needed and not j.get("be"):
            await self.breakeven(j)
            if j.get("be"):
                return True
        if net(j) != qty:
            return True
        j.pop("deadline", None)
        j.update(confirmed_stop=adequate["px"], protected_qty=str(qty))
        self.rt.restoring.discard(j["sym"])
        j["times"].setdefault("protected_ns", time.monotonic_ns())
        if self.keep_existing_protection(j):
            self.ctx.save()
            return False
        for o in legs:
            if ((o["role"] == "pre" and terminal(entry) and not j.get("quarantine") and not self.rt.state["day"].get("halted"))
                    or (o in live_sl and o is not adequate)):
                await self.cancel(j, o, opened.get(o["cid"]))
        if not self.rt.protection_only and needed and (j.get("desired_tp") or j.get("replacement")) and not inflight:
            await self.replace_tp(j, opened, live_tp, needed)
        self.ctx.save()
        return False

    async def replace_tp(self, j, opened, live_tp, needed):
        if j["exit"] == "E2":
            j["tp_deferred"] = "atomic_partial_amend_unavailable"
            return
        pending = j.get("replacement")
        if pending:
            new = next(o for o in j["legs"] if o["cid"] == pending["cid"])
            if new["status"] == "UNSENT" and new["px"] == j.get("desired_tp") and D(new["qty"]) == needed:
                new["status"] = "PLANNED"
                self.send_protection(j, new)
                return
            if terminal(new):
                j.pop("replacement")
                j["tp_deferred"] = "replacement_" + new["status"].lower()
                return
            if new not in live_tp or remaining(new) < needed:
                return
            old = [o for o in live_tp if o is not new]
            if old:
                for o in old:
                    await self.cancel(j, o, opened[o["cid"]])
                return
            if any(o["cid"] in pending["previous"] and (o["cid"] in opened or not terminal(o)) for o in j["legs"]):
                return
            j["tp"] = new["px"]
            j.pop("replacement")
            if j["tp"] == j.get("desired_tp"):
                j.pop("desired_tp")
            return
        if j.get("tp_attempt") == j.get("review"):
            return
        j["tp_attempt"] = j.get("review")
        new = leg_record(j, "tp", needed, j["desired_tp"])
        j["legs"].append(new)
        j["replacement"] = {"cid": new["cid"], "previous": [o["cid"] for o in live_tp]}
        self.send_protection(j, new)

    async def breakeven(self, j):
        fills = [f for f in j["fills"].values() if f["cid"] == j["entry"]["cid"]]
        qty = D(j["entry"]["filled"])
        if sum((D(f["qty"]) for f in fills), D(0)) != qty:
            return
        funding = await Call(self.ex.income, (j["sym"], "FUNDING_FEE", j["first_ms"]), j["id"])
        if len(funding) >= 1000:
            return
        cost = (sum(D(f["commission"]) for f in fills) - sum(D(f["amount"]) for f in funding))/qty
        s = j["side"]
        be = (D(j["entry"]["avg"])+s*cost)/((1-s*D(".0002"))*(1-s*D(".0005")))
        be = (ceil_to if s == 1 else floor_to)(be, D(j["tick"]))
        j["be"] = str(be)
        j["be_ms"] = self.ctx.now_ms()
        j["stop"] = str((max if s == 1 else min)(be, D(j["stop"])))
        self.ctx.save()
