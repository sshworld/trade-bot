"""R long exit policy changes apply at entry, including across restarts."""
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_v6.strategies.bundle_v5 import BundleConfig, BundleV5, EnginePort, Market, sizing_from_env
from live_v6.strategies.bundle_v5_core import R_EXIT_V1, R_EXIT_V1_TERMS, R_EXIT_V2, R_EXIT_V2_TERMS
from .test_bundle_tp import TP, _stops, _tps
from .test_bundle_v5 import _bundle_eng, _intent
from .test_bundle_v5_sizing import _enter
from .test_faults import DOGE
from .test_h_exit_v2 import bar
from .test_r_exit_v1 import rbook, rcand


def test_release_profile_selects_full_2r_only_for_new_r_longs(monkeypatch):
    profile = Path(__file__).resolve().parents[1] / "deploy" / "ssanggeuli-live.env"
    for line in profile.read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LIVE_V6_BUNDLE_MARGIN", "pooled")
    strategy = BundleV5(market=Market())
    strategy.on_start(SimpleNamespace())
    b = strategy.drv.book
    b.regime = lambda _: 0
    assert b.exchange_exits and b.r_exit_policy == R_EXIT_V2
    c = rcand(stop=99.0)
    new, = _enter(b, [c])
    with pytest.raises(ValueError, match="R_LONG_ONLY"):
        BundleConfig(**sizing_from_env({"LIVE_V6_BUNDLE_R_EXIT_POLICY": R_EXIT_V2}))
    before, = _enter(rbook(), [c])
    after, = _enter(rbook(policy=R_EXIT_V2), [c])
    assert new["type"] == "skip"                                    # release profile since 2026-12-04: R is off (R:0)
    assert after["h_exit"] == R_EXIT_V2_TERMS
    assert all(before[k] == after[k] for k in ("entry", "stop", "dist", "lev", "qty"))
    port = EnginePort()
    port.handle([after], c.i, SimpleNamespace(notes=[]))
    intent, = port.take()
    assert intent["fixed"]["h_exit"] == R_EXIT_V2_TERMS


@pytest.mark.parametrize("old_policy,terms,target", [(R_EXIT_V1, R_EXIT_V1_TERMS, 115), (R_EXIT_V2, R_EXIT_V2_TERMS, 102)])
def test_paper_exit_after_restart_uses_original_whole_qty_target(old_policy, terms, target):
    b = rbook(policy=old_policy)
    entry, = _enter(b, [rcand(stop=99.0)])
    assert b.close_minute(900, bar(101, 99.5)) == []
    b = type(b)(weights=b.weights, regime=b.regime, state=b.state(), r_exit_policy=R_EXIT_V2)
    assert b.positions()[0][1]["h_exit"] == terms
    b.open_minute(901, bar(102, 99.5), [])
    acts = b.close_minute(901, bar(102, 99.5))
    if old_policy == R_EXIT_V1:
        assert not acts
        b.open_minute(902, bar(target, 99.5), [])
        acts = b.close_minute(902, bar(target, 99.5))
    leg, close = acts
    assert leg["leg"] == "tp1" and leg["qty"] == entry["qty"] and leg["remaining"] == 0
    assert close["reason"] == "take_profit" and close["trade"]["exit_price"] == pytest.approx(target * .9998)
    assert not b.positions()


@pytest.mark.parametrize("component,side", [("H", 1), ("M", 1), ("D", -1), ("R", -1)])
def test_new_recipe_refuses_cross_component_and_short_intents(offline, component, side):
    eng = _bundle_eng(offline, enable_short=True, **TP)
    it = _intent(eng, side=side, stop=".13" if side > 0 else ".17", cid=f"{component}-{DOGE}-1")
    it["fixed"]["h_exit"] = dict(R_EXIT_V2_TERMS)
    eng.execute([it])
    assert not offline.amt(DOGE) and not offline.inner.open_orders(DOGE)


@pytest.mark.parametrize("plan,multiple", [(R_EXIT_V1_TERMS, 15), (R_EXIT_V2_TERMS, 2)])
def test_pending_maker_fill_keeps_its_recipe_after_restart(offline, monkeypatch, plan, multiple):
    offline.inner.books = {DOGE: {"bid": D(".1499"), "ask": D(".1501")}}
    eng = _bundle_eng(offline, entry_mode="postonly_timeout", **TP)
    it = _intent(eng, stop="0.13", cid=f"R-{DOGE}-1")
    it["stop_dist"] = .02
    it["fixed"]["h_exit"] = dict(plan)
    eng.execute([it])
    pending = eng.st["intents"][eng._pending_postonly(DOGE)]["pending"]
    offline.inner.fill_limit(pending["ocid"], 100)
    monkeypatch.setenv("LIVE_V6_BUNDLE_R_EXIT_POLICY", R_EXIT_V2)
    replay = _bundle_eng(offline, entry_mode="postonly_timeout", **TP)
    replay.tick()
    replay.reconcile()
    j = replay.st["pos"][DOGE]
    assert j["h_exit"] == plan
    entry, stop = D(j["entry_px"]), D(j["stop_px_entry"])
    assert (entry, stop) == (D(".1499"), D(".13"))
    target = replay.rules[DOGE].price(entry + multiple * (entry - stop), "up")
    tp, = _tps(offline)
    assert D(tp["qty"]) == offline.amt(DOGE) == 100 and D(tp["stop_price"]) == target
    assert j["tp"]["tp2"] is None and len(_stops(offline)) == 1
    offline.inner.set_price(DOGE, target)
    replay.reconcile()
    assert not offline.amt(DOGE) and not offline.inner.open_orders(DOGE) and not replay.in_manual(DOGE)
