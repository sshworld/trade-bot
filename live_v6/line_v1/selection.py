"""Persist the 4h candidate universe and the hourly/minute approach state independently of the bundle book."""
from .signals import Plan, Settings, approach, plans


def encode(plan):
    return dict(plan._asdict(), pivots=sorted(plan.pivots)) if plan else None


def decode(row):
    return Plan(**dict(row, pivots=frozenset(row["pivots"]))) if row else None


def select(state, view, policy, tick, used, held=False):
    t, snap = view.minute, view.snapshot
    hour = t // 60 * 60
    cfg = Settings(policy.score, float(policy.reward), float(policy.margin), policy.entry, policy.exit)
    old = tuple(decode(x) for x in state.get("choices", ()))
    waiting = frozenset(tuple(i) for i in state.get("waiting", ()))
    resting = decode(state.get("selected"))
    boundary = state.get("hour") != hour
    unchanged = None
    if state.get("four") != snap.time:
        base = plans(snap.zones, snap.market, cfg, tick, used)
        state.update(four=snap.time, base=[encode(p) for p in base])
    else:
        base = tuple(decode(x) for x in state["base"])
    if boundary:
        zones = snap.project(hour)
        if hour == snap.time:
            choices = base
            resting = None
        else:
            ids = {(p.key, p.side) for p in base} & {(z.key, z.role) for z in zones}
            hourly = plans(zones, snap.market._replace(price=view.hour_bar[3]), cfg, tick, used) if (
                any(z.trend for z in zones) or any(p.trend for p in base)) else base
            choices = tuple(p for p in hourly if (p.key, p.side) in ids)
            if resting and resting.trend:
                resting = None
        edges = {(p.key, p.side, p.edge) for p in old if not p.trend}
        unchanged = {(p.key, p.side) for p in choices if not p.trend and (p.key, p.side, p.edge) in edges}
    else:
        choices = old
    choices = tuple(p for p in choices if not p.pivots <= used)
    if resting and resting.pivots <= used:
        resting = None
    if boundary or waiting or not resting or held:
        resting, waiting = approach(choices, view.bar[3], waiting, view.bar, daily_atr=snap.market.daily_atr,
                                    unchanged=unchanged, resting=resting)
    selected = None if held else resting
    state.update(hour=hour, minute=t, choices=[encode(p) for p in choices],
                 selected=encode(selected), waiting=sorted(map(list, waiting)))
    return selected
