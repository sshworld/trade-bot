"""Account clock and decimal risk at the exchange boundary."""
from ..rules import D, SymbolRules, floor_to, liquidation_ok

DAY_MS = 86_400_000
KST = 9 * 3600_000


def day_start(now):
    return (now + KST) // DAY_MS * DAY_MS - KST


def day_check(state, now, equity, transfers):
    """Keep the day's saved observation, or anchor equity and transfers at its first account read."""
    start = day_start(now)
    if state.get("start") != start:
        state.clear()
        state.update(start=start, halted=False)
    equity, transfers = D(equity), D(transfers)
    if not equity.is_finite() or not transfers.is_finite():
        return False
    try:
        base, prior_transfers = D(state.get("base", 0)), D(state.get("transfers", 0))
    except ArithmeticError:
        base, prior_transfers = D(0), D(0)
    if not base.is_finite() or base <= 0 or not prior_transfers.is_finite():
        if equity <= 0:
            return False
        base, prior_transfers = equity, transfers
        state.update(base=str(base), transfers=str(prior_transfers), observed_ms=now)
    if equity - (transfers - prior_transfers) <= base * D(".90"):
        state["halted"] = True
    return not state.get("halted", False)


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
