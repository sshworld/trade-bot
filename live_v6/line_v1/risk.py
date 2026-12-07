"""Account clock and decimal risk at the exchange boundary."""
from ..rules import D, SymbolRules, floor_to, liquidation_ok

DAY_MS = 86_400_000
KST = 9 * 3600_000


def day_start(now):
    return (now + KST) // DAY_MS * DAY_MS - KST


def has_midnight_base(state, start):
    try:
        base = D(state.get("base", 0))
        return (state.get("start") == start and state.get("observed_ms", start) == start
                and base.is_finite() and base > 0 and D(state.get("transfers", 0)).is_finite())
    except (ValueError, TypeError, ArithmeticError):
        return False


def day_check(state, now, equity, transfers, *, midnight=None):
    """Only a verified boundary observation or reconstruction can establish the day's equity."""
    start = day_start(now)
    if state.get("start") != start:
        state.clear()
        state.update(start=start, halted=False)
    equity, transfers = D(equity), D(transfers)
    if not equity.is_finite() or not transfers.is_finite():
        return False
    if not has_midnight_base(state, start):
        # Older journals can contain the time of a first, midday read. Preserve the day's halt.
        for k in ("base", "transfers", "observed_ms", "base_source"):
            state.pop(k, None)
        if midnight is None and now == start:
            midnight = (equity, transfers, "snapshot")
        if midnight is None:
            return False
        base, included_transfers, source = midnight
        if not base.is_finite() or base <= 0 or not included_transfers.is_finite():
            return False
        state.update(base=str(base), transfers=str(included_transfers), observed_ms=start, base_source=source)
    if equity - (transfers - D(state.get("transfers", 0))) <= D(state["base"]) * D(".90"):
        state["halted"] = True
    return not state.get("halted", False)


def _midnight_upnl(ex, sym, start, observed, position, entry, realised, traded):
    qty, changed = position
    cost = qty * entry
    if changed > observed or (qty and entry <= 0):
        return None
    if changed >= start or traded:
        fills = ex.line_trades(sym, start, None)
        if not fills:
            return None
        ids = set()
        booked = D(0)
        for f in fills:
            key, side = str(f["trade_id"]), f["side"]
            size, px, pnl = D(f["qty"]), D(f["price"]), D(f["realized_pnl"])
            if (not start <= f["time"] <= observed or not key.isdigit() or key in ids or side not in ("BUY", "SELL")
                    or not all(x.is_finite() for x in (size, px, pnl)) or size <= 0 or px <= 0):
                return None
            ids.add(key)
            signed = size if side == "BUY" else -size
            qty -= signed
            cost -= signed * px + pnl
            booked += pnl
        if booked != realised:
            return None
    if not qty:
        return D(0)
    if cost / qty <= 0:
        return None
    # Signed cost also works for shorts. Only the MARK open of the exact boundary minute is admissible.
    return qty * ex.line_midnight_mark(sym, start) - cost


def reconstruct_midnight(ex, account, observed):
    """Reverse wallet income and the signed position cost for each USDT contract at the KST boundary."""
    start = day_start(observed)
    positions = account.get("position_updates")
    if not positions or not account.get("exposure_confirmed"):
        return None
    rows = ex.income(None, None, start, require_complete=True)
    if len(rows) >= 1000:
        return None
    base, cashflow = D(account["wallet"]), D(0)
    seen, traded, realised = set(), set(), {}
    for row in rows:
        amount, key, sym = D(row["amount"]), (row["type"], row["tran_id"]), row.get("symbol")
        if not start <= row["time"] <= observed or not amount.is_finite() or not key[1] or key in seen:
            return None
        seen.add(key)
        base -= amount
        if row["type"] == "TRANSFER":
            cashflow += amount
        if row["type"] in ("REALIZED_PNL", "COMMISSION", "INSURANCE_CLEAR"):
            traded.add(sym)
        if row["type"] == "REALIZED_PNL":
            realised[sym] = realised.get(sym, D(0)) + amount
    if traded - positions.keys():
        return None
    for sym, position in positions.items():
        entry = account["mark_exposure"][sym][1] if position[0] else D(0)
        pnl = _midnight_upnl(ex, sym, start, observed, position, entry, realised.get(sym, D(0)), sym in traded)
        if pnl is None:
            return None
        base += pnl
    verify = ex.account()
    if verify.get("position_updates") != positions or verify["wallet"] != account["wallet"]:
        return None
    return base, cashflow


def size_order(sym, plan, policy, info, account, row, mark, quote, brackets, risk_used, margin_pending):
    rules = SymbolRules.from_exchange_info(info, sym)
    sign, entry, stop, target = plan.side, D(plan.entry), D(plan.stop), D(plan.tp)
    if row.get("margin_type") != "CROSSED" or row.get("leverage") != 5 or row["amt"] != 0:
        return None
    if any(p <= 0 or p % rules.tick_size for p in (entry, stop, target)) or mark <= 0:
        return None
    if policy.entry == "T":
        bid, ask = quote["bid"], quote["ask"]
        if not 0 < bid <= ask:
            return None
        ref = (ask if sign > 0 else bid) * (1 + sign * D(".0002"))
    else:
        ref = entry
    d = sign * (ref - stop)
    if d <= 0 or sign*(target-ref) < policy.reward*d or sign*(mark-stop) <= 0:
        return None
    price_filter = next(f for s in info["symbols"] if s["symbol"] == sym for f in s["filters"] if f["filterType"] == "PRICE_FILTER")
    for price in (entry, stop, target):
        if ((D(price_filter.get("minPrice", 0)) and price < D(price_filter["minPrice"]))
                or (D(price_filter.get("maxPrice", 0)) and price > D(price_filter["maxPrice"]))):
            return None
    if rules.pct_down and ref < mark*rules.pct_down or rules.pct_up and ref > mark*rules.pct_up:
        return None
    equity = D(account["equity"])
    q = floor_to(equity * policy.risk / 100 / d, rules.order_step)
    value = q*ref
    margin = value * (D(".2") + D(".001"))
    if (q < rules.order_min_qty or (rules.order_max_qty and q > rules.order_max_qty)
            or value < rules.min_notional or risk_used + q*d > equity * policy.cap / 100
            or margin + margin_pending > account["available"]):
        return None
    tier = next((b for b in brackets if D(b["floor"]) <= value < D(b["cap"])), None)
    if not tier or tier["max_lev"] < 5 or not liquidation_ok(float(d/ref), 5, tier["mmr"]):
        return None
    return dict(qty=str(q), risk=str(q*d), margin_reserved=str(margin), ref=str(ref), equity=str(equity),
                step=str(rules.order_step), min_qty=str(rules.order_min_qty), tick=str(rules.tick_size))
