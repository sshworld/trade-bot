"""Test doubles for the v6 fault suite.

FakeExchange   in-memory USDT-M futures account (offline backend). Same interface as BinanceREST.
FaultEx        method-level fault injector wrapped around ANY backend (fake or real testnet client).
FaultTransport httpx transport wrapper for the real testnet client: injects HTTP 5xx/429/418, timeouts,
               connection drops and "request executed, response lost" at the network layer.
"""
from __future__ import annotations

import itertools
import time
from decimal import Decimal

import httpx

from live_v6.exchange import ExchangeUnavailable, OrderRejected, WouldTrigger

FILTERS = {  # tick, step, minQty, minNotional (Binance exchangeInfo 2026-10-20)
    "BTCUSDT": ("0.1", "0.001", "0.001", "50"), "ETHUSDT": ("0.01", "0.001", "0.001", "20"),
    "SOLUSDT": ("0.01", "0.01", "0.01", "5"), "BNBUSDT": ("0.01", "0.01", "0.01", "5"),
    "XRPUSDT": ("0.0001", "0.1", "0.1", "5"), "DOGEUSDT": ("0.00001", "1", "1", "5"),
}
# LOT_SIZE maxQty, MARKET_LOT_SIZE (min, step, max), PERCENT_PRICE (up, down) — exchangeInfo 2026-10-26 (real values)
EXTRA = {
    "BTCUSDT": ("1000", ("0.001", "0.001", "120"), ("1.03", "0.97")),
    "ETHUSDT": ("10000", ("0.001", "0.001", "2000"), ("1.03", "0.97")),
    "SOLUSDT": ("1000000", ("0.01", "0.01", "80000"), ("1.03", "0.97")),
    "BNBUSDT": ("100000", ("0.01", "0.01", "2000"), ("1.05", "0.95")),
    "XRPUSDT": ("10000000", ("0.1", "0.1", "2000000"), ("1.05", "0.95")),
    "DOGEUSDT": ("300000000", ("1", "1", "30000000"), ("1.10", "0.90")),
}
BRACKETS = {s: [{"floor": 0.0, "cap": 5e4, "mmr": m, "max_lev": 50}, {"floor": 5e4, "cap": 1e9, "mmr": 0.05, "max_lev": 10}]
            for s, m in {"BTCUSDT": 0.004, "ETHUSDT": 0.004, "SOLUSDT": 0.005, "BNBUSDT": 0.005, "XRPUSDT": 0.005,
                         "DOGEUSDT": 0.0065}.items()}


class ProcessKilled(BaseException):
    """Simulated process death (not an Exception: the engine must not catch it)."""


class FakeExchange:
    def __init__(self, wallet="1000", prices=None):
        self.wallet = Decimal(wallet)
        self.price = {s: Decimal(p) for s, p in (prices or {"BTCUSDT": "60000", "ETHUSDT": "3000", "SOLUSDT": "150",
                                                            "BNBUSDT": "600", "XRPUSDT": "0.6", "DOGEUSDT": "0.15"}).items()}
        self.pos = {}          # sym -> {"amt", "entry", "margin"}
        self.orders = {}       # client id -> normalized order
        self.algos = {}        # algo id -> stop
        self.algo_hist = {}    # client algo id -> GET /fapi/v1/algoOrder view (status + resulting fill)
        self.lev = {s: 20 for s in FILTERS}
        self.mt = {s: "CROSSED" for s in FILTERS}
        self.fills = []
        self.incomes = []
        self.accepted = {}     # client id -> times accepted (duplicate detector)
        self.stops_fire = True # False: exchange stop "does not fire" (breach test)
        self._id = itertools.count(1)
        self.kl = {}           # (sym, interval) -> kline rows (tests set them; forming bar = close_time in the future)

    def __repr__(self):
        return "FakeExchange"

    # reads
    def exchange_info(self):
        return {"symbols": [{"symbol": s, "filters": [{"filterType": "PRICE_FILTER", "tickSize": t},
                                                       {"filterType": "LOT_SIZE", "stepSize": st, "minQty": mq,
                                                        "maxQty": EXTRA[s][0]},
                                                       {"filterType": "MARKET_LOT_SIZE", "minQty": EXTRA[s][1][0],
                                                        "stepSize": EXTRA[s][1][1], "maxQty": EXTRA[s][1][2]},
                                                       {"filterType": "PERCENT_PRICE", "multiplierUp": EXTRA[s][2][0],
                                                        "multiplierDown": EXTRA[s][2][1]},
                                                       {"filterType": "MIN_NOTIONAL", "notional": mn}]}
                            for s, (t, st, mq, mn) in FILTERS.items()]}

    def brackets(self, s):
        return BRACKETS[s]

    def account(self):
        upnl = sum((self.price[s] - p["entry"]) * p["amt"] for s, p in self.pos.items())
        return {"wallet": self.wallet, "available": self.wallet - sum(p["margin"] for p in self.pos.values()),
                "equity": self.wallet + upnl, "margin_used": sum(p["margin"] for p in self.pos.values())}

    def positions(self, symbols):
        return {s: {"amt": self.pos[s]["amt"] if s in self.pos else Decimal(0),
                    "entry": self.pos[s]["entry"] if s in self.pos else Decimal(0),
                    "leverage": self.lev[s], "margin_type": self.mt[s]} for s in symbols}

    def mark_prices(self):
        return dict(self.price)

    def mark_price(self, s):
        return self.price[s]

    def book(self, s):
        if s in getattr(self, "books", {}):                # tests: explicit bid / ask (post-only entries)
            return dict(self.books[s])
        return {"bid": self.price[s], "ask": self.price[s]}

    def klines(self, s, interval, limit):
        return [dict(r) for r in self.kl.get((s, interval), [])[-limit:]]

    def funding(self, s, start_ms):
        return []

    def open_orders(self, s):
        return [dict(o) for o in self.algos.values() if o["symbol"] == s] + [
            {"kind": "std", "id": o["id"], "client_id": o["client_id"], "symbol": s, "type": "LIMIT", "side": o["side"],
             "stop_price": Decimal(0), "close_position": False, "reduce_only": o.get("reduce_only", False),
             **({"price": o["price"], "qty": o["orig_qty"], "executed_qty": o["executed_qty"],
                 "time_in_force": o.get("time_in_force")} if o.get("reduce_only") or o["client_id"].endswith("vL0") else {})}
            for o in self.orders.values() if o["symbol"] == s and o["status"] in ("NEW", "PARTIALLY_FILLED")]

    def get_order(self, s, cid):
        return dict(self.orders[cid]) if cid in self.orders else None

    def get_order_by_id(self, s, oid):
        return next((dict(o) for o in self.orders.values() if o["id"] == str(oid) and o["symbol"] == s), None)

    def algo_order(self, s, cid):
        return dict(self.algo_hist[cid]) if cid in self.algo_hist else None

    def _algo_end(self, o, status, oid=None, q=Decimal(0), px=Decimal(0)):
        self.algo_hist[o["client_id"]] = {"status": status, "order_id": oid, "executed_qty": q, "avg_price": px}

    def user_trades(self, s, start_ms, *, complete=False):
        return [f for f in self.fills if f["symbol"] == s and f["time"] >= start_ms]

    def income(self, s, typ, start_ms):
        return [r for r in self.incomes if (s is None or r["symbol"] == s) and (typ is None or r["type"] == typ)
                and r["time"] >= start_ms]

    # writes
    def set_margin_type(self, s, mt="ISOLATED"):
        if s in self.pos or any(o["symbol"] == s for o in self.algos.values()):
            if self.mt[s] != mt:
                raise OrderRejected(-4048, "Margin type cannot be changed if there exists position.")
        self.mt[s] = mt

    def margin_type(self, s):
        return self.mt[s]

    def set_leverage(self, s, lev):
        self.lev[s] = int(lev)
        return int(lev)                      # BinanceREST: leverage echoed in the response body

    def leverage(self, s):                   # GET /fapi/v1/symbolConfig
        return self.lev[s]

    def market(self, s, side, qty, cid, reduce_only=False, fill_qty=None):
        if cid in self.orders:
            raise OrderRejected(-4116, "ClientOrderId is duplicated.")
        qty = Decimal(qty)
        px = self.price[s]
        cur = self.pos.get(s, {}).get("amt", Decimal(0))
        signed = qty if side == "BUY" else -qty
        if reduce_only:
            if cur == 0 or (cur > 0) == (signed > 0):
                raise OrderRejected(-2022, "ReduceOnly Order is rejected.")
            signed = max(-abs(cur), min(abs(cur), signed)) if cur > 0 else min(abs(cur), signed)
        else:                                             # exchange-side filters of a MARKET entry (real exchangeInfo)
            _t, step, mq, mn = FILTERS[s]
            _lot_max, (m_min, m_step, m_max), _pp = EXTRA[s]
            if qty % Decimal(step) or qty % Decimal(m_step) or qty < Decimal(mq) or qty < Decimal(m_min):
                raise OrderRejected(-1013, "Filter failure: LOT_SIZE")
            if qty > Decimal(m_max) or qty > Decimal(_lot_max):
                raise OrderRejected(-1013, "Filter failure: MARKET_LOT_SIZE")
            if qty * px < Decimal(mn):
                raise OrderRejected(-4164, "Order's notional must be no smaller than min notional (unless reduce only).")
            avail = self.wallet - sum(p_["margin"] for p_ in self.pos.values())
            if qty * px / self.lev[s] > avail:
                raise OrderRejected(-2019, "Margin is insufficient.")
        if fill_qty is not None:
            signed = (fill_qty if signed > 0 else -fill_qty)
        oid = str(next(self._id))
        self._fill(s, signed, px, oid)
        self.accepted[cid] = self.accepted.get(cid, 0) + 1
        st = "FILLED" if abs(signed) == qty else "EXPIRED"
        self.orders[cid] = {"id": oid, "client_id": cid, "status": st, "avg_price": px, "executed_qty": abs(signed),
                            "orig_qty": qty, "update_time": 0, "symbol": s, "side": side, "reduce_only": reduce_only}
        return dict(self.orders[cid])

    def _fill(self, s, signed, px, oid="?"):
        p = self.pos.get(s)
        now = int(time.time() * 1000)
        fee = abs(signed) * px * Decimal("0.0005")
        self.wallet -= fee
        rpnl = Decimal(0)
        if p is None:
            self.pos[s] = {"amt": signed, "entry": px, "margin": abs(signed) * px / self.lev[s]}
        else:
            if (p["amt"] > 0) == (signed > 0):
                raise AssertionError("averaging / adding to a position")
            rpnl = (px - p["entry"]) * min(abs(signed), abs(p["amt"])) * (1 if p["amt"] > 0 else -1)
            self.wallet += rpnl
            p["amt"] += signed
            p["margin"] = abs(p["amt"]) * p["entry"] / self.lev[s]
            if p["amt"] == 0:
                del self.pos[s]
                for k in [k for k, o in self.algos.items() if o["symbol"] == s and o["close_position"]]:
                    self._algo_end(self.algos.pop(k), "EXPIRED")                          # closePosition stops auto-cancel when flat
        self.fills.append({"symbol": s, "order_id": oid, "trade_id": str(next(self._id)),
                           "side": "BUY" if signed > 0 else "SELL", "price": px,
                           "qty": abs(signed), "commission": fee, "realized_pnl": rpnl, "time": now})
        self.incomes += [{"type": "COMMISSION", "amount": -fee, "time": now, "symbol": s, "tran_id": str(next(self._id))}]
        if rpnl:
            self.incomes.append({"type": "REALIZED_PNL", "amount": rpnl, "time": now, "symbol": s, "tran_id": str(next(self._id))})

    def stop(self, s, side, trigger, cid, qty=None):
        if any(o["client_id"] == cid for o in self.algos.values()):
            raise OrderRejected(-4116, "duplicated clientAlgoId")
        p = self.pos.get(s)
        trigger = Decimal(trigger)
        if qty is None:                                   # closePosition: Binance rules
            if not p:
                raise OrderRejected(-4509, "Time in Force (TIF) GTE can only be used with open positions.")
            if any(o["symbol"] == s and o["side"] == side and o["close_position"] for o in self.algos.values()):
                raise OrderRejected(-4130, "An open stop or take profit order with GTE and closePosition in the direction is existing.")
        if p and ((p["amt"] > 0 and self.price[s] <= trigger) or (p["amt"] < 0 and self.price[s] >= trigger)):
            raise WouldTrigger(-2021, "Order would immediately trigger.")
        aid = str(next(self._id))
        self.algos[aid] = {"kind": "algo", "id": aid, "client_id": cid, "symbol": s, "type": "STOP_MARKET", "side": side,
                           "stop_price": trigger, "close_position": qty is None, "reduce_only": True,
                           "qty": Decimal(qty) if qty is not None else Decimal(0), "working_type": "MARK_PRICE"}
        self.accepted[cid] = self.accepted.get(cid, 0) + 1
        self._algo_end(self.algos[aid], "NEW")
        return dict(self.algos[aid])

    def take_profit(self, s, side, trigger, cid, qty, working_type="MARK_PRICE"):
        if any(o["client_id"] == cid for o in self.algos.values()):
            raise OrderRejected(-4116, "duplicated clientAlgoId")
        p, trigger = self.pos.get(s), Decimal(trigger)
        if p and ((p["amt"] > 0 and self.price[s] >= trigger) or (p["amt"] < 0 and self.price[s] <= trigger)):
            raise WouldTrigger(-2021, "Order would immediately trigger.")
        aid = str(next(self._id))
        self.algos[aid] = {"kind": "algo", "id": aid, "client_id": cid, "symbol": s, "type": "TAKE_PROFIT_MARKET", "side": side,
                           "stop_price": trigger, "close_position": False, "reduce_only": True, "qty": Decimal(qty),
                           "working_type": working_type}
        self.accepted[cid] = self.accepted.get(cid, 0) + 1
        self._algo_end(self.algos[aid], "NEW")
        return dict(self.algos[aid])

    def cancel(self, s, o):
        if self.algos.pop(o["id"], None) is not None:
            self._algo_end(o, "CANCELED")
            return
        for x in self.orders.values():                    # resting LIMIT entry
            matches = x["id"] == o["id"] if o.get("id") else x["client_id"] == o.get("client_id")
            if x["symbol"] == s and matches and x["status"] in ("NEW", "PARTIALLY_FILLED"):
                x["status"] = "CANCELED"

    def limit_postonly(self, s, side, qty, price, cid):
        """LIMIT GTX: rejected (-5022) when it would cross the book (book(s) bid/ask), else rests as NEW.
        Tests fill it with fill_limit(); `gtx_reject` = number of next submissions to refuse regardless."""
        if cid in self.orders:
            raise OrderRejected(-4116, "ClientOrderId is duplicated.")
        price = Decimal(price)
        bk = self.book(s)
        if getattr(self, "gtx_reject", 0) > 0 or (side == "BUY" and price >= bk["ask"] and bk["ask"] != bk["bid"]) or \
                (side == "SELL" and price <= bk["bid"] and bk["ask"] != bk["bid"]):
            self.gtx_reject = max(0, getattr(self, "gtx_reject", 0) - 1)
            self.accepted[cid] = self.accepted.get(cid, 0) + 1
            raise OrderRejected(-5022, "Due to the order could not be executed as maker, the Post Only order will be rejected.")
        oid = str(next(self._id))
        self.accepted[cid] = self.accepted.get(cid, 0) + 1
        self.orders[cid] = {"id": oid, "client_id": cid, "status": "NEW", "avg_price": Decimal(0), "executed_qty": Decimal(0),
                            "orig_qty": Decimal(qty), "update_time": 0, "symbol": s, "side": side, "reduce_only": False,
                            "price": price, "type": "LIMIT", "time_in_force": "GTX"}
        return dict(self.orders[cid])

    def limit_gtc(self, s, side, qty, price, cid, reduce_only=False):
        assert reduce_only and self.pos[s]["amt"] * (1 if side == "SELL" else -1) > 0
        if cid in self.orders:
            raise OrderRejected(-4116, "ClientOrderId is duplicated.")
        self.orders[cid] = dict(id=str(next(self._id)), client_id=cid, status="NEW", avg_price=Decimal(0),
                                executed_qty=Decimal(0), orig_qty=Decimal(qty), update_time=0, symbol=s,
                                side=side, reduce_only=True, price=Decimal(price), type="LIMIT")
        self.accepted[cid] = self.accepted.get(cid, 0) + 1
        return dict(self.orders[cid])

    def fill_limit(self, cid, q):
        """Test helper: the resting LIMIT order `cid` gets a (partial) fill of q at its price (position grows)."""
        o = self.orders[cid]
        assert o["status"] in ("NEW", "PARTIALLY_FILLED"), o["status"]
        q = min(Decimal(q), o["orig_qty"] - o["executed_qty"])
        s, px = o["symbol"], o["price"]
        signed = q if o["side"] == "BUY" else -q
        p = self.pos.get(s)
        if o["reduce_only"]:
            assert p and p["amt"] * signed < 0 and abs(signed) <= abs(p["amt"])
            self._fill(s, signed, px, o["id"])
        elif p is None:
            self._fill(s, signed, px, o["id"])
        else:                                             # same-side add of the same entry order (averaging allowed)
            fee = q * px * Decimal("0.0005")
            self.wallet -= fee
            amt = p["amt"] + signed
            p["entry"] = (p["entry"] * abs(p["amt"]) + px * q) / abs(amt)
            p["amt"] = amt
            p["margin"] = abs(amt) * p["entry"] / self.lev[s]
            self.fills.append({"symbol": s, "order_id": o["id"], "trade_id": str(next(self._id)), "side": o["side"],
                               "price": px, "qty": q, "commission": fee, "realized_pnl": Decimal(0), "time": int(time.time() * 1000)})
        tot = o["executed_qty"] + q
        o["avg_price"] = (o["avg_price"] * o["executed_qty"] + px * q) / tot
        o["executed_qty"] = tot
        o["status"] = "FILLED" if tot == o["orig_qty"] else "PARTIALLY_FILLED"

    # test helpers
    def set_price(self, s, px):
        """Move the price; the exchange-side stop fires like Binance (unless stops_fire=False)."""
        self.price[s] = Decimal(px)
        p = self.pos.get(s)
        if not p or not self.stops_fire:
            return
        px = self.price[s]
        for o in list(self.algos.values()):
            if o["symbol"] != s:
                continue
            tp = o["type"] == "TAKE_PROFIT_MARKET"
            long_ = p["amt"] > 0
            hit = (px >= o["stop_price"] if long_ else px <= o["stop_price"]) if tp else \
                  (px <= o["stop_price"] if long_ else px >= o["stop_price"])
            if hit and o["side"] == ("SELL" if long_ else "BUY"):
                q = abs(p["amt"]) if o["close_position"] else min(abs(p["amt"]), o["qty"])
                self.algos.pop(o["id"], None)
                oid = str(next(self._id))
                self._algo_end(o, "FINISHED", oid, q, px)
                self._fill(s, -q if long_ else q, px, oid)
                return

    def open_position_raw(self, s, amt, px=None):
        """External/manual position (e.g. left over, or opened outside the bot)."""
        if px:
            self.price[s] = Decimal(px)
        self._fill(s, Decimal(amt), self.price[s])


class FaultEx:
    """Wrap a backend; `inject(method, mode, times, match)` makes the next `times` matching calls misbehave.
    modes: 'unavailable' (never sent), 'lost' (executed, response lost), 'reject', 'kill_after' (executed, process
    dies), 'kill_before', or a callable(inner_fn, *args, **kw) for custom behaviour (partial fills, overrides)."""

    def __init__(self, inner):
        self.inner = inner
        self.rules = []
        self.calls = []

    def __repr__(self):
        return f"FaultEx({self.inner!r})"

    def inject(self, method, mode, times=1, match=None):
        self.rules.append({"method": method, "mode": mode, "left": times, "match": match})

    def lag_margin_change(self, symbol, *, position_reads, config_reads=0):
        """Keep each read-back stale independently after the next margin set for this symbol.
        Use inject("margin_type", "unavailable") for a failed symbolConfig read."""
        def after_set(fn, s, mt="ISOLATED"):
            previous = self.inner.margin_type(s)
            result = fn(s, mt)

            def stale_position(read, symbols):
                rows = read(symbols)
                rows[s] = dict(rows[s], margin_type=previous)
                return rows

            self.inject("positions", stale_position, position_reads, match=lambda symbols: s in symbols)
            self.inject("margin_type", lambda read, sym: previous, config_reads, match=lambda sym: sym == s)
            return result

        self.inject("set_margin_type", after_set, match=lambda s, mt="ISOLATED": s == symbol)

    def clear(self):
        self.rules.clear()

    def __getattr__(self, name):
        fn = getattr(self.inner, name)
        if not callable(fn):
            return fn

        def call(*a, **kw):
            self.calls.append((name, a))
            for r in self.rules:
                if r["method"] == name and r["left"] > 0 and (r["match"] is None or r["match"](*a, **kw)):
                    r["left"] -= 1
                    m = r["mode"]
                    if callable(m):
                        return m(fn, *a, **kw)
                    if m == "unavailable":
                        raise ExchangeUnavailable(f"injected: {name} never sent")
                    if m == "reject":
                        raise OrderRejected(-2010, f"injected reject {name}")
                    if m == "kill_before":
                        raise ProcessKilled(name)
                    out = fn(*a, **kw)
                    if m == "lost":
                        raise ExchangeUnavailable(f"injected: {name} response lost")
                    if m == "kill_after":
                        raise ProcessKilled(name)
                    return out
            return fn(*a, **kw)
        return call


class FaultTransport(httpx.BaseTransport):
    """Network-layer faults for the real client. rules: list of (path_substring, mode, times, method)
    modes: 'http503' 'http500' 'http429' 'http418' 'timeout' 'connect' 'lost' (forward, then drop the response)."""

    def __init__(self):
        self.inner = httpx.HTTPTransport()
        self.rules = []
        self.log = []

    def inject(self, path, mode, times=1, method=None):
        self.rules.append({"path": path, "mode": mode, "left": times, "method": method})

    def handle_request(self, request):
        for r in self.rules:
            if r["left"] > 0 and r["path"] in request.url.path and (r["method"] is None or r["method"] == request.method):
                r["left"] -= 1
                self.log.append((request.method, request.url.path, r["mode"]))
                m = r["mode"]
                if m.startswith("http"):
                    return httpx.Response(int(m[4:]), json={"code": -1000, "msg": "injected"}, request=request)
                if m == "timeout":
                    raise httpx.ReadTimeout("injected", request=request)
                if m == "connect":
                    raise httpx.ConnectError("injected", request=request)
                if m == "lost":
                    resp = self.inner.handle_request(request)
                    resp.read()
                    raise httpx.ReadTimeout("injected: response lost", request=request)
        return self.inner.handle_request(request)

    def close(self):
        self.inner.close()
