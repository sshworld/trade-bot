"""Binance USDT-M futures REST client (sync, httpx). The exchange is the single source of truth for money.

Error model:
  OrderRejected        definitive 4xx with code — nothing happened.
  ExchangeUnavailable  timeout / network / 5xx / 429 / 418 / -1007 / -1021 (timestamp outside recvWindow) — for WRITES the outcome is UNKNOWN:
                       the caller must query by client id before any retry (never double-submit an entry).
  WouldTrigger         -2021: the stop would trigger immediately.
  RateLimited          429 / 418 (an ExchangeUnavailable): the client backs off for Retry-After. During the backoff only
                       PROTECTIVE calls reach the network (stop placement, cancel, reduceOnly MARKET close, and the
                       position / open-order / order-status reads that verify them); every other call (account, market
                       data, income, funding, entries, leverage/margin) fails fast without a request, so the engine
                       blocks new entries (§8c L0, transient — never a flatten by itself).
Weight: X-MBX-USED-WEIGHT-1M of every response is tracked (`used_weight_1m`, per-minute peaks in `weight_peaks`).

HARD GUARD: mainnet is refused unless LIVE_V6_NETWORK=mainnet AND LIVE_V6_MAINNET_ACK=real-money, and it is always
refused inside pytest / when LIVE_V6_FORBID_MAINNET is set. Keys are never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import sys
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

from .rules import SymbolRules, fmt

log = logging.getLogger("live_v6.exchange")

MAINNET_URL = "https://fapi.binance.com"
TESTNET_URL = "https://testnet.binancefuture.com"


RATE_DEFAULT_S = {429: 10.0, 418: 120.0}   # backoff when Retry-After is missing
WEIGHT_WARN = 1200                         # 50 % of the 2400/min IP limit → warning log
RECV_WINDOW_MS = 10000                     # -1021 seen live with 5000 (VPS latency spikes); Binance max 60000

class ExchangeError(Exception):
    pass


class OrderRejected(ExchangeError):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code, self.msg = code, msg


class WouldTrigger(OrderRejected):
    pass


class ExchangeUnavailable(ExchangeError):
    pass


class RateLimited(ExchangeUnavailable):
    """429 / 418, or a non-protective call refused locally while backing off (Retry-After)."""



class MainnetForbidden(RuntimeError):
    pass


def mainnet_allowed() -> bool:
    if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST") or os.getenv("LIVE_V6_FORBID_MAINNET"):
        return False
    return os.getenv("LIVE_V6_NETWORK") == "mainnet" and os.getenv("LIVE_V6_MAINNET_ACK") == "real-money"


TESTNET_WS = "wss://fstream.binancefuture.com"
MAINNET_WS = "wss://fstream.binance.com"


def ws_base_for(rest_url: str) -> str:
    return TESTNET_WS if guard_url(rest_url) == TESTNET_URL else MAINNET_WS


def guard_url(base_url: str) -> str:
    if base_url.rstrip("/") == TESTNET_URL:
        return TESTNET_URL
    if base_url.rstrip("/") == MAINNET_URL and mainnet_allowed():
        return MAINNET_URL
    raise MainnetForbidden(f"refusing base URL {base_url!r} (only {TESTNET_URL} unless mainnet is explicitly acknowledged)")


def _optional_decimal(value):
    return None if value in (None, "") else Decimal(str(value))


_V_ORDER_ID = re.compile(r"\d+v(?:L0|t1(?:r\d+)?|x\d+)$")


def _norm_order(o: dict, *, v=False) -> dict:
    # Keep optional fields unknown on V orders. Legacy callers retain their original response shape.
    def number(key):
        return _optional_decimal(o.get(key)) if v else Decimal(str(o.get(key) or 0))
    return {"id": None if v and o.get("orderId") is None else str(o.get("orderId")),
            "client_id": o.get("clientOrderId", ""), "status": o.get("status"),
            "avg_price": number("avgPrice"), "executed_qty": number("executedQty"), "orig_qty": number("origQty"),
            "update_time": None if v and o.get("updateTime") in (None, "") else int(o.get("updateTime") or 0)}


def _norm_algo(o: dict) -> dict:
    cp = o.get("closePosition")
    return {"kind": "algo", "id": str(o.get("algoId")), "client_id": o.get("clientAlgoId", ""),
            "symbol": o.get("symbol"), "type": o.get("orderType") or o.get("type"), "side": o.get("side"),
            "stop_price": Decimal(str(o.get("triggerPrice") or 0)),
            "close_position": cp is True or str(cp).lower() == "true", "reduce_only": str(o.get("reduceOnly")).lower() == "true",
            "qty": Decimal(str(o.get("quantity") or 0)), "status": o.get("algoStatus"), "working_type": o.get("workingType")}


class BinanceREST:
    line = None
    v_account_events = False

    def __init__(self, base_url: str, api_key: str, api_secret: str, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None):
        self.base_url = guard_url(base_url)
        self._key = api_key
        self._secret = api_secret.encode()
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)
        self.clock = time.time
        self.backoff_until = 0.0
        self.ban_until = 0.0                        # 418 IP ban: NOTHING is sent until then (critical included)
        self.on_rate_limit = None                   # engine hook (status, retry_after_s) → immediate 🚨 on a 418
        self.used_weight_1m = 0
        self.weight_peaks: dict[int, int] = {}      # minute (epoch // 60) → max X-MBX-USED-WEIGHT-1M seen
        self.requests: dict[int, int] = {}          # minute → requests sent
        self._weight_lock = threading.Lock()

    def __repr__(self):
        return f"BinanceREST({self.base_url})"   # never the keys

    def close(self):
        self._client.close()

    def _note_weight(self, r):
        if self.line is not None:
            with self._weight_lock:
                return self._record_weight(r)
        self._record_weight(r)

    def _record_weight(self, r):
        m = int(self.clock() // 60)
        self.requests[m] = self.requests.get(m, 0) + 1
        w = r.headers.get("X-MBX-USED-WEIGHT-1M") or r.headers.get("x-mbx-used-weight-1m")
        if w and str(w).isdigit():
            self.used_weight_1m = int(w)
            if int(w) > self.weight_peaks.get(m, 0):
                self.weight_peaks[m] = int(w)
                if int(w) >= WEIGHT_WARN:
                    log.warning("Binance used weight %s/2400 in the current minute", w)
        for k in [k for k in self.weight_peaks if k < m - 180]:
            self.weight_peaks.pop(k, None)
            self.requests.pop(k, None)

    def weight_now(self) -> int:
        """Highest X-MBX-USED-WEIGHT-1M seen in the CURRENT minute (0 if none yet)."""
        return self.weight_peaks.get(int(self.clock() // 60), 0)

    def _req(self, method, path, params=None, signed=True, key_only=False, critical=False):
        if self.clock() < self.ban_until:                 # TA 2026-10-21: 418 = IP ban → send nothing (docs: banned IP)
            raise RateLimited(f"{method} {path}: IP ban (418) {self.ban_until - self.clock():.0f}s left (not sent)")
        if self.clock() < self.backoff_until and not critical:
            raise RateLimited(f"{method} {path}: rate-limit backoff {self.backoff_until - self.clock():.0f}s (not sent)")
        params = dict(params or {})
        headers = {"X-MBX-APIKEY": self._key} if key_only else {}
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = RECV_WINDOW_MS
            params["signature"] = hmac.new(self._secret, urlencode(params).encode(), hashlib.sha256).hexdigest()
            headers["X-MBX-APIKEY"] = self._key
        try:
            r = self._client.request(method, path, params=params, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ExchangeUnavailable(f"{method} {path}: {type(e).__name__}") from e
        self._note_weight(r)
        if r.status_code in (418, 429):
            try:
                ra = float(r.headers.get("Retry-After"))
            except (TypeError, ValueError):
                ra = RATE_DEFAULT_S[r.status_code]
            self.backoff_until = max(self.backoff_until, self.clock() + ra)
            if r.status_code == 418:                      # Binance docs: IP auto-banned for not backing off after 429s;
                self.ban_until = max(self.ban_until, self.clock() + ra)   # requests during it only feed the ban
                log.error("Binance HTTP 418 (IP ban) on %s %s → NO requests at all for %.0fs", method, path, ra)
            else:
                log.error("Binance HTTP 429 on %s %s → backoff %.0fs (protective calls only)", method, path, ra)
            if self.on_rate_limit is not None:
                try:
                    self.on_rate_limit(r.status_code, ra)
                except Exception:  # noqa: BLE001  an alert hook must never break the request path
                    log.exception("rate-limit hook failed")
            raise RateLimited(f"{method} {path}: HTTP {r.status_code} retry-after {ra:.0f}s")
        if r.status_code >= 500 or r.status_code == 408:
            raise ExchangeUnavailable(f"{method} {path}: HTTP {r.status_code}")
        try:
            body = r.json() if r.content else {}
        except ValueError as e:
            raise ExchangeUnavailable(f"{method} {path}: bad JSON") from e
        if r.status_code >= 400:
            code = body.get("code") if isinstance(body, dict) else None
            msg = str(body.get("msg", "")) if isinstance(body, dict) else r.text[:200]
            if code in (-1007, -1021):                    # -1021: timestamp vs recvWindow (latency / clock) → transient
                raise ExchangeUnavailable(f"{path}: {code} {msg}")
            if code == -2021 or "immediately trigger" in msg.lower():
                raise WouldTrigger(code, msg)
            raise OrderRejected(code, msg)
        return body

    # ── public data ──
    def exchange_info(self) -> dict:
        return self._req("GET", "/fapi/v1/exchangeInfo", signed=False)

    def server_time(self):
        return int(self._req("GET", "/fapi/v1/time", signed=False)["serverTime"])

    def klines(self, symbol, interval, limit=100) -> list[dict]:
        rows = self._req("GET", "/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit}, signed=False)
        return [{"open_time": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]),
                 "close": float(r[4]), "volume": float(r[5]), "close_time": int(r[6])} for r in rows]

    def funding(self, symbol, start_ms) -> list[tuple[int, float]]:
        """Settled funding [(t rounded to the minute, rate)] since start_ms (paginated, 1000/page)."""
        out, cur = [], int(start_ms)
        for _ in range(20):
            rows = self._req("GET", "/fapi/v1/fundingRate", {"symbol": symbol, "startTime": cur, "limit": 1000}, signed=False)
            for r in rows:
                t = (int(r["fundingTime"]) + 30_000) // 60_000 * 60_000       # research rounds stamps to 1 min
                out.append((t, float(r["fundingRate"])))
            if len(rows) < 1000:
                break
            cur = int(rows[-1]["fundingTime"]) + 1
        dedup = {}
        for t, r in out:
            dedup[t] = r
        return sorted(dedup.items())

    def line_klines(self, symbol, interval, start_ms, end_ms):
        window_ms = 1000 * 60_000 if interval == "1m" else 200 * 86_400_000
        rows = self._req("GET", "/fapi/v1/klines", {"symbol": symbol, "interval": interval, "startTime": start_ms,
                         "endTime": min(end_ms, start_ms+window_ms-1), "limit": 1000}, signed=False)
        return [{"open_time": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]),
                 "close": float(r[4]), "close_time": int(r[6])} for r in rows]

    def mark_prices(self) -> dict[str, Decimal]:
        rows = self._req("GET", "/fapi/v1/premiumIndex", signed=False)
        # Display can compare REST and stream observations on the exchange clock.
        self.mark_price_times = {d["symbol"]: d["time"] for d in rows if isinstance(d.get("time"), int) and d["time"] > 0}
        return {d["symbol"]: Decimal(d["markPrice"]) for d in rows}

    def mark_price(self, symbol) -> Decimal:
        """Mark price of ONE symbol (weight 1) — for the PERCENT_PRICE check right before an entry."""
        d = self._req("GET", "/fapi/v1/premiumIndex", {"symbol": symbol}, signed=False)
        return Decimal(d["markPrice"])

    def book(self, symbol) -> dict:
        d = self._req("GET", "/fapi/v1/ticker/bookTicker", {"symbol": symbol}, signed=False)
        return {"bid": Decimal(d["bidPrice"]), "ask": Decimal(d["askPrice"])}

    # ── account ──
    def brackets(self, symbol) -> list[dict]:
        rows = self._req("GET", "/fapi/v1/leverageBracket", {"symbol": symbol})
        rows = rows if isinstance(rows, list) else [rows]
        for r in rows:
            if r.get("symbol") == symbol:
                return [{"floor": float(b["notionalFloor"]), "cap": float(b["notionalCap"]),
                         "mmr": float(b["maintMarginRatio"]), "max_lev": int(b["initialLeverage"])} for b in r["brackets"]]
        return []

    def account(self) -> dict:
        d = self._req("GET", "/fapi/v2/account")
        for a in d.get("assets", []):
            if a.get("asset") == "USDT":
                account = {"wallet": Decimal(a["walletBalance"]), "available": Decimal(a["availableBalance"]),
                           "equity": Decimal(a.get("marginBalance") or a["walletBalance"]),
                           "margin_used": Decimal(a.get("initialMargin") or 0)}
                if self.line is not None:
                    account["equity_confirmed"] = a.get("marginBalance") not in (None, "")
                    self._line_exposure(account, d.get("positions"))
                if self.v_account_events:
                    account["position_upnl"] = {p["symbol"]: Decimal(p["unrealizedProfit"])
                                                for p in d.get("positions", []) if p.get("symbol", "").endswith("USDT")
                                                and p.get("unrealizedProfit") not in (None, "")}
                return account
        raise ExchangeError("no USDT asset in account")

    @staticmethod
    def _line_exposure(account, positions):
        margins, exposure = {}, {}
        complete = isinstance(positions, list)
        for row in positions if complete else ():
            if not isinstance(row, dict) or not isinstance(sym := row.get("symbol"), str) or not sym:
                complete = False
                continue
            try:
                margin = Decimal(str(row.get("openOrderInitialMargin") or 0))
                if not margin.is_finite() or margin < 0:
                    raise ValueError
                margins[sym] = margin
                qty = Decimal(str(row.get("positionAmt") or 0))
                if not qty.is_finite():
                    raise ValueError
                if qty and sym.endswith("USDT"):
                    entry = Decimal(str(row.get("entryPrice")))
                    upnl = Decimal(str(row.get("unrealizedProfit")))
                    if row.get("positionSide", "BOTH") != "BOTH" or not entry.is_finite() or not upnl.is_finite():
                        raise ValueError
                    exposure[sym] = (qty, entry, upnl)
            except (InvalidOperation, ValueError, TypeError):
                complete = False
        account.update(order_margin_by_symbol=margins, mark_exposure=exposure, exposure_confirmed=complete)

    def positions(self, symbols) -> dict[str, dict]:
        """Rows the exchange actually returned. A requested symbol with no row is absent, not amount 0:
        a missing row is not a confirmed flat position."""
        rows = self._req("GET", "/fapi/v2/positionRisk", critical=True)
        wanted = set(symbols)
        out: dict[str, dict] = {}
        for r in rows:
            s = r.get("symbol")
            if s in wanted:
                if s in out or r.get("positionSide") not in (None, "", "BOTH"):
                    raise ExchangeError(f"positions: ambiguous one-way position for {s}")
                mt = str(r.get("marginType", "")).lower()
                out[s] = {"amt": Decimal(r["positionAmt"]), "entry": Decimal(r["entryPrice"]),
                          "leverage": int(r["leverage"]),
                          "margin_type": "ISOLATED" if mt == "isolated" else "CROSSED" if mt in ("cross", "crossed") else mt.upper()}
        return out

    def _symbol_config(self, symbol) -> dict:
        rows = self._req("GET", "/fapi/v1/symbolConfig", {"symbol": symbol})
        rows = rows if isinstance(rows, list) else [rows]
        for r in rows:
            if isinstance(r, dict) and r.get("symbol") == symbol:
                return r
        raise ExchangeError(f"symbolConfig: no row for {symbol}")

    def margin_type(self, symbol) -> str:
        """marginType from GET /fapi/v1/symbolConfig: "ISOLATED" or "CROSSED" (docs example "CROSSED"). Any other
        value is a failed read (ExchangeError), never a confirmation: only plain ASCII names are accepted."""
        mt = self._symbol_config(symbol).get("marginType")
        v = mt.upper() if isinstance(mt, str) and mt.isascii() else ""
        v = "CROSSED" if v == "CROSS" else v
        if v not in ("ISOLATED", "CROSSED"):
            raise ExchangeError(f"symbolConfig: bad marginType for {symbol}")
        return v

    def leverage(self, symbol) -> int:
        """Configured leverage from GET /fapi/v1/symbolConfig (the per-symbol config record). Used as the leverage
        read-back when /fapi/v2/positionRisk still shows the old value right after a successful POST /fapi/v1/leverage
        (live 2026-10-22 01:39 KST: BNBUSDT set 10x OK, positionRisk read-back 20x, symbolConfig 10x minutes later)."""
        row = self._symbol_config(symbol)
        try:
            return int(row["leverage"])
        except (KeyError, TypeError, ValueError) as e:
            raise ExchangeError(f"symbolConfig: bad leverage for {symbol}: {type(e).__name__}") from e

    def open_orders(self, symbol) -> list[dict]:
        std = self._req("GET", "/fapi/v1/openOrders", {"symbol": symbol}, critical=True)
        algo = self._req("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol}, critical=True)
        if isinstance(algo, dict):
            algo = algo.get("orders")
        if not isinstance(std, list) or not isinstance(algo, list):
            raise ExchangeError(f"open_orders: incomplete order snapshot for {symbol}")
        out = []
        for o in std:
            client = o.get("clientOrderId", "")
            reducing = str(o.get("reduceOnly")).lower() == "true"
            order = {"kind": "std", "id": str(o["orderId"]), "client_id": client, "symbol": symbol,
                     "type": o.get("type"), "side": o.get("side"), "stop_price": Decimal(str(o.get("stopPrice") or 0)),
                     "close_position": str(o.get("closePosition")).lower() == "true", "reduce_only": reducing}
            if _V_ORDER_ID.search(client or ""):
                order.update(qty=_optional_decimal(o.get("origQty")), price=_optional_decimal(o.get("price")),
                             executed_qty=_optional_decimal(o.get("executedQty")), time_in_force=o.get("timeInForce"))
            else:
                order["qty"] = Decimal(str(o.get("origQty") or 0))
                if order["type"] == "LIMIT" and reducing:
                    order.update(price=Decimal(str(o["price"])), executed_qty=Decimal(str(o.get("executedQty") or 0)))
            out.append(order)
        return out + [_norm_algo(o) for o in algo]

    def user_trades(self, symbol, start_ms, *, complete=False) -> list[dict]:
        if complete:
            return self._trade_pages(symbol, start_ms)
        rows = self._req("GET", "/fapi/v1/userTrades", {"symbol": symbol, "startTime": int(start_ms), "limit": 1000})
        return self._trades(rows)

    @staticmethod
    def _trades(rows):
        return [{"order_id": str(r["orderId"]), "trade_id": str(r.get("id") or ""), "side": r["side"],
                 "price": Decimal(r["price"]), "qty": Decimal(r["qty"]), "commission": Decimal(r["commission"]),
                 "realized_pnl": Decimal(r.get("realizedPnl", "0")), "time": int(r["time"])} for r in rows]

    def line_trades(self, symbol, start_ms, from_id=None):
        return self._trade_pages(symbol, start_ms, from_id, line_fields=True)

    def _trade_pages(self, symbol, start_ms, from_id=None, *, line_fields=False):
        """First page by time, then by trade ID. A millisecond can contain more than one page."""
        until = int(self.clock() * 1000)
        result = []
        while start_ms <= until:
            end = min(start_ms + 7 * 86_400_000 - 1, until)
            params = {"fromId": from_id} if from_id is not None else {"startTime": start_ms, "endTime": end}
            rows = self._req("GET", "/fapi/v1/userTrades", dict(params, symbol=symbol, limit=1000), critical=True)
            if not isinstance(rows, list):
                raise ExchangeError("incomplete trade page")
            try:
                page = self._trades(rows)
                if not line_fields and any(not r["trade_id"] or r["side"] not in ("BUY", "SELL")
                                           or not r["qty"].is_finite() or r["qty"] <= 0
                                           or not r["price"].is_finite() or r["price"] <= 0 for r in page):
                    raise ExchangeError("incomplete V execution history")
            except (KeyError, TypeError, ValueError, ArithmeticError) as e:
                raise ExchangeError("unreadable trade page") from e
            if line_fields:
                for f, r in zip(page, rows):
                    f.update(trade_id=str(r.get("id", "")), maker=r.get("maker"), commission_asset=r.get("commissionAsset"))
            result.extend(page)
            if len(rows) == 1000:
                try:
                    next_id = int(rows[-1]["id"]) + 1
                except (KeyError, TypeError, ValueError) as e:
                    raise ExchangeError("missing trade cursor") from e
                if from_id is not None and next_id <= from_id:
                    raise ExchangeError("trade cursor did not advance")
                from_id = next_id
            elif from_id is not None or end == until:
                break
            else:
                start_ms = end + 1
        return result

    def income(self, symbol, income_type, start_ms) -> list[dict]:
        p = {"startTime": int(start_ms), "limit": 1000}
        if symbol:
            p["symbol"] = symbol
        if income_type:
            p["incomeType"] = income_type
        out = []
        for r in self._req("GET", "/fapi/v1/income", p):
            if r.get("asset", "USDT") != "USDT":          # USDT-M ledger only
                continue
            tid = str(r.get("tranId") or "")
            if tid in ("", "0"):                           # tranId=0 transfers: stable synthetic id
                tid = f"{r['incomeType']}:{r['time']}:{r.get('income')}"
            out.append({"type": r["incomeType"], "amount": Decimal(str(r["income"])), "time": int(r["time"]),
                        "symbol": r.get("symbol", ""), "tran_id": tid})
        return out

    # ── user data stream (API-key header only, no signature) ──
    def listen_key(self) -> str:
        return self._req("POST", "/fapi/v1/listenKey", signed=False, key_only=True)["listenKey"]

    def keepalive_listen_key(self):
        self._req("PUT", "/fapi/v1/listenKey", signed=False, key_only=True)

    def close_listen_key(self):
        self._req("DELETE", "/fapi/v1/listenKey", signed=False, key_only=True)

    # ── writes ──
    def _order(self, raw):
        client = raw.get("clientOrderId") or ""
        v_order = bool(_V_ORDER_ID.search(client))
        order = _norm_order(raw, v=v_order)
        if self.line is not None or v_order:
            order.update(symbol=raw.get("symbol"), side=raw.get("side"), type=raw.get("type"),
                         reduce_only=str(raw.get("reduceOnly")).lower() == "true")
        if v_order:
            order.update(price=_optional_decimal(raw.get("price")), time_in_force=raw.get("timeInForce"),
                         reduce_only={"true": True, "false": False}.get(str(raw.get("reduceOnly")).lower()))
        return order

    def set_margin_type(self, symbol, mt="ISOLATED"):
        try:
            self._req("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": mt})
        except OrderRejected as e:
            if e.code != -4046:          # already set
                raise

    def set_leverage(self, symbol, lev: int) -> int | None:
        """Returns the leverage echoed in the response body ({"leverage": N, ...}), None if absent."""
        r = self._req("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": int(lev)})
        try:
            return int(r["leverage"]) if isinstance(r, dict) and r.get("leverage") is not None else None
        except (TypeError, ValueError):
            return None                      # unparseable echo = not confirmed (engine skips the entry)

    def market(self, symbol, side, qty, client_id, reduce_only=False) -> dict:
        p = {"symbol": symbol, "side": side, "type": "MARKET", "quantity": fmt(qty), "newClientOrderId": client_id,
             "newOrderRespType": "RESULT"}
        if reduce_only:
            p["reduceOnly"] = "true"
        return self._order(self._req("POST", "/fapi/v1/order", p, critical=bool(reduce_only)))   # closes: protective

    def limit_postonly(self, symbol, side, qty, price, client_id) -> dict:
        """LIMIT GTX (post-only) entry. Binance refuses an order that would take liquidity (-5022) or answers EXPIRED;
        both reach the caller (OrderRejected / status EXPIRED with nothing filled)."""
        p = {"symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "GTX", "quantity": fmt(qty),
             "price": fmt(price), "newClientOrderId": client_id, "newOrderRespType": "RESULT"}
        return self._order(self._req("POST", "/fapi/v1/order", p))

    def limit_gtc(self, symbol, side, qty, price, client_id, reduce_only=False) -> dict:
        p = {"symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "GTC", "quantity": fmt(qty),
             "price": fmt(price), "newClientOrderId": client_id, "newOrderRespType": "RESULT"}
        if reduce_only:
            p["reduceOnly"] = "true"
            return self._order(self._req("POST", "/fapi/v1/order", p, critical=True))
        return self._order(self._req("POST", "/fapi/v1/order", p))

    def stop(self, symbol, side, trigger, client_id, qty=None) -> dict:
        """Exchange-side STOP_MARKET on MARK_PRICE. Default closePosition=true (closes exactly the live qty, whatever it
        becomes). With `qty`: reduceOnly quantity stop — used only as the overlapping replacement while an existing
        closePosition stop is still live (Binance allows one closePosition stop per side)."""
        p = {"algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": "STOP_MARKET", "triggerPrice": fmt(trigger),
             "workingType": "MARK_PRICE", "clientAlgoId": client_id}
        if qty is None:
            p["closePosition"] = "true"
        else:
            p["quantity"], p["reduceOnly"] = fmt(qty), "true"
        return _norm_algo(self._req("POST", "/fapi/v1/algoOrder", p, critical=True))

    def take_profit(self, symbol, side, trigger, client_id, qty, working_type="MARK_PRICE") -> dict:
        """Exchange-side reduceOnly TAKE_PROFIT_MARKET for `qty` (qrmtf TP1 on MARK_PRICE, TP2 on CONTRACT_PRICE)."""
        p = {"algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": "TAKE_PROFIT_MARKET", "triggerPrice": fmt(trigger),
             "workingType": working_type, "clientAlgoId": client_id, "quantity": fmt(qty), "reduceOnly": "true"}
        return _norm_algo(self._req("POST", "/fapi/v1/algoOrder", p, critical=True))

    def get_order(self, symbol, client_id) -> dict | None:
        try:
            return self._order(self._req("GET", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_id}, critical=True))
        except OrderRejected as e:
            if e.code == -2013:
                return None
            raise

    def get_order_by_id(self, symbol, order_id):
        raw = self._req("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id}, critical=True)
        if raw.get("symbol") != symbol or str(raw.get("orderId")) != str(order_id) or not raw.get("clientOrderId"):
            raise ExchangeError(f"{symbol} order identity unconfirmed")
        return self._order(raw)

    def algo_order(self, symbol, client_id) -> dict | None:
        """Conditional (algo) order status by clientAlgoId and, once triggered, the resulting order's fill
        (GET /fapi/v1/algoOrder → actualOrderId → GET /fapi/v1/order). None = unknown order."""
        try:
            a = self._req("GET", "/fapi/v1/algoOrder", {"clientAlgoId": client_id}, critical=True)
        except OrderRejected as e:
            if e.code in (-2011, -2013):
                return None
            raise
        oid = str(a.get("actualOrderId") or "")
        out = {"status": a.get("algoStatus"), "order_id": oid or None, "executed_qty": Decimal(0), "avg_price": Decimal(0)}
        if self.line is not None:
            out.update(id=str(a.get("algoId")), client_id=a.get("clientAlgoId"), symbol=a.get("symbol"))
        if oid and oid != "0":
            raw = self._req("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": oid}, critical=True)
            if out["status"] == "FINISHED" and raw.get("status") in ("EXPIRED", "EXPIRED_IN_MATCH"):
                if str(raw.get("orderId")) != oid or raw.get("executedQty") in (None, ""):
                    raise ExchangeError(f"algo_order: incomplete expired child for {symbol} {client_id}")
            if self.line is not None and (str(raw.get("orderId")) != oid or raw.get("symbol", symbol) != symbol):
                raise ExchangeError(f"algo_order: child identity mismatch for {symbol}")
            o = _norm_order(raw)
            out.update(executed_qty=o["executed_qty"], avg_price=o["avg_price"], order_status=o["status"])
        return out

    def cancel(self, symbol, order: dict):
        try:
            if order.get("kind") == "algo":
                self._req("DELETE", "/fapi/v1/algoOrder", {"symbol": symbol, "algoId": order["id"]}, critical=True)
            else:
                key = {"orderId": order["id"]} if order.get("id") else {"origClientOrderId": order["client_id"]}
                raw = self._req("DELETE", "/fapi/v1/order", {"symbol": symbol, **key}, critical=True)
                if order.get("client_id", "").endswith("vL0") and isinstance(raw, dict):
                    return self._order(raw)
        except OrderRejected as e:
            if e.code not in (-2011, -2013):
                raise


def rules_from_info(info: dict, symbols) -> dict[str, SymbolRules]:
    return {s: SymbolRules.from_exchange_info(info, s) for s in symbols}
