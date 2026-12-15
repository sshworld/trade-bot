"""TA 2026-10-29: the 🟢 entry alert shows the ACTUAL risk, not the configured "(0.5%)" label.

actual % = (loss to the stop incl. fees) ÷ wallet at entry × 100, with the sizing loss model
(sizing.py qty_floor loss: qty·stop distance + notional·(2·taker fee + entry slippage + stop slippage)), applied to the
filled entry: qty, fill price and the stop re-placed from the fill. Same formula on the q0 and the qty_floor path.
Expected values are recomputed here from the journal, independently of engine.py."""
import logging
from decimal import Decimal

import pytest

from live_v6.sizing import TAKER_FEE

from .conftest import Backend, unique_T
from .fakes import FakeExchange
from .test_sizing_minorder import _eng


def _expected_loss(eng, sym):
    j, p = eng.st["pos"][sym], eng.cfg.sizing
    qty, fill, stop = (Decimal(j[k]) for k in ("qty", "entry_px", "stop_px"))
    return abs(fill - stop) * qty + qty * fill * (2 * TAKER_FEE + Decimal(str(p.entry_slippage)) + Decimal(str(p.stop_slippage)))


def _expected_pct(eng, sym) -> str:
    wallet = Decimal(eng.st["pos"][sym]["wallet_at_entry"])
    return f"{_expected_loss(eng, sym) / wallet * 100:.2f}"


def _alert(eng):
    return next(m for m in eng.tg.sent if "🟢 진입" in m)


def test_entry_alert_shows_actual_risk_normal_path(offline):
    eng = _eng(offline)
    assert eng.enter("DOGEUSDT", Decimal("0.0045"), unique_T())
    assert eng.st["pos"]["DOGEUSDT"] and eng.cfg.sizing.risk_pct == 0.5
    pct, a = _expected_pct(eng, "DOGEUSDT"), _alert(eng)
    assert pct != "0.50"                                    # fees push the actual loss above the configured 0.5 %
    assert f"(지갑의 {pct}%)" in a and "(지갑의 0.5%)" not in a, a


def test_entry_alert_shows_actual_risk_min_order_path(offline):
    # live 10/21 BTC case: q0 < exchange minimum → min qty 0.001, actual loss ≈ 1.4-1.5 % of wallet 117.47
    eng = _eng(offline, wallet="117.46733957", prices={"BTCUSDT": "84134.3"}, symbols=("BTCUSDT",), entry_order=("BTCUSDT",))
    assert eng.enter("BTCUSDT", Decimal("1562.0"), unique_T())
    assert eng.st["pos"]["BTCUSDT"]["qty"] == "0.001"
    pct, a = _expected_pct(eng, "BTCUSDT"), _alert(eng)
    assert Decimal("1.3") < Decimal(pct) < Decimal("1.6"), pct
    assert f"(지갑의 {pct}%)" in a and "(지갑의 0.5%)" not in a, a


def test_entry_alert_amount_and_wallet_percentage_include_the_same_costs(offline):
    eng = _eng(offline)
    assert eng.enter("DOGEUSDT", Decimal("0.0045"), unique_T())
    j, a = eng.st["pos"]["DOGEUSDT"], _alert(eng)
    head = f"🟢 진입 DOGE 롱 · {j['qty']} @ {j['entry_px']}\n손절 {j['stop_px']}"
    assert head in a and f"레버리지 {j['lev']}배" in a
    assert f"손절·비용 포함 위험 {_expected_loss(eng, 'DOGEUSDT'):.2f} USDT (지갑의 {_expected_pct(eng, 'DOGEUSDT')}%)" in a


@pytest.mark.parametrize("bad", ["0", None], ids=["wallet_0", "wallet_missing"])
def test_alert_keeps_actual_amount_when_wallet_percentage_unavailable(offline, tmp_path_factory, caplog, bad):
    """A missing wallet affects only the percentage. The actual loss and exchange protection remain available."""
    ref = _eng(Backend("offline", FakeExchange(), tmp=tmp_path_factory.mktemp("ctl")))   # control: same signal, untampered
    assert ref.enter("DOGEUSDT", Decimal("0.0045"), unique_T())
    jr = ref.st["pos"]["DOGEUSDT"]
    eng = _eng(offline)
    orig = eng._journal_entry

    def tamper(sym, intent, o):
        j = orig(sym, intent, o)
        if bad is None:
            j.pop("wallet_at_entry")
        else:
            j["wallet_at_entry"] = bad
        return j
    eng._journal_entry = tamper
    with caplog.at_level(logging.WARNING, logger="live_v6.engine"):
        assert eng.enter("DOGEUSDT", Decimal("0.0045"), unique_T()) is True
    j = eng.st["pos"]["DOGEUSDT"]
    assert (j["qty"], j["stop_px"], j["entry_px"]) == (jr["qty"], jr["stop_px"], jr["entry_px"])
    assert eng.find_stop(Decimal(j["qty"]), offline.inner.open_orders("DOGEUSDT")) is not None   # exchange stop live
    assert not eng.st["intents"]
    a = _alert(eng)
    assert f"{_expected_loss(eng, 'DOGEUSDT'):.2f} USDT (지갑 비율 확인 불가)" in a, a
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "actual risk" in r.getMessage()]
    assert len(warns) == 1, [r.getMessage() for r in caplog.records]
