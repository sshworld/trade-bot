"""Read-only Telegram commands for the live (mainnet) bot. No trading commands
(user: /halt and /resume not needed). /chart is not offered (needs matplotlib + extra REST klines on the VPS).

  * mainnet only: runner starts it only when the notifier is live AND configured; never in testnet / tests / replay.
  * only chat id ALLOWED_CHAT (성헌) is answered; every command (any chat) is audited without storing chat identifiers.
  * long-poll getUpdates (timeout 50 s) on a daemon thread; replies go out on a second daemon thread. The engine
    thread only builds the reply text from in-memory state (no REST, no blocking) via `poll()` (runner loop hook).
  * polling failures log only the exception type and HTTP status when available (the token is in the URL) with backoff;
    nothing here can raise into, block or crash the engine."""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import tgtext as tg
from .rules import D
from .strategies.bundle_v5_avwap import LIFE
from .strategies.bundle_v5_signals import DAY

log = logging.getLogger("live_v6.tgcmd")
ALLOWED_CHAT = 7450291244
COMMANDS = {
    "/status": "지갑·평가 금액, 포지션과 대기 지정가",
    "/today": "오늘의 청산과 진입하지 못한 신호",
    "/pnl": "오늘·이번 주·이번 달 손익과 최근 7일 내역",
    "/trades": "최근 청산 10건과 합계",
    "/signals": "종목별 진입 신호와 대기 사유",
    "/help": "조회 명령 목록 (/more도 가능)",
}


def _protection(eng, s, j):
    lines = []
    obs = getattr(eng, "protection_snapshot", {}).get(s)
    if not obs or obs["cid"] != j.get("cid"):
        lines.append("    거래소 보호 주문 대조 대기")
        return lines
    legs = []
    for suffix, key, qty, label in (("t1", "tp1", "q1", "1차 익절"), ("t2", "tp2", "q2", "2차 익절")):
        order = obs["legs"].get(suffix)
        target = (j.get("tp") or {}).get(key)
        planned = None
        if target:
            prior = j.get("tp_revisions", {}).get(suffix, {}).get("filled") or 0
            planned = D(j["tp"][qty]) - D(prior) - D((order or {}).get("executed_qty") or 0)
        if order:
            display = f"{label} {order['qty']} @ {order['px']}"
            if target and (D(order["qty"]) != planned or D(order["px"]) != D(target)):
                display += f" (계획 {planned} @ {target} · 불일치)"
            if suffix == "t2" and not j.get("h_exit", {}).get("tp2_r", eng.cfg.tp2_r):
                display += " · 잔여 주문 취소 확인 대기"
            legs.append(display)
        elif j.get(key + "_done") and target:
            legs.append(f"{label} 체결 · 잔량 {obs['qty']}")
        elif target:
            fallback = (j.get("tp_market_cids") or {}).get(suffix)
            detail = "시장가 체결 확인 대기" if fallback else "거래소 주문 확인 대기"
            sent = j.get("tp_market_check", {}).get(suffix, {}).get("sent_ms")
            if fallback and sent is not None:
                detail += f" ({max(0, (eng.now_ms() - sent) // 1000)}초)"
            legs.append(f"{label} {planned} @ {target} {detail}")
    if eng.cfg.take_profit and not j.get("tp"):
        legs.append("익절 계획 확인 대기")
    if j.get("tp1_done") and (j.get("tp") or {}).get("tp1") and not (j.get("tp") or {}).get("tp2"):
        legs.append("잔량 추적 손절")
    lines.append(f"    거래소 대조 {tg.stamp(obs['time'])} KST · 손절 {obs['stop'] or '미확인'}"
                 + (" · " + " · ".join(legs) if legs else ""))
    return lines


@tg.safe_text("📟 상태 · 상세 정보 확인 지연")
def status_text(eng):
    now = eng.now_ms()
    report = tg.MoneyReport(eng.meta, tg.local_time(now).date(), eng)
    lines = [f"📟 상태 {tg.stamp(now)} KST", report.balance, report.periods(), report.change, tg.entry_state(eng)]
    positions = tg.open_positions(eng)
    count = eng._open_position_count()
    lines.append(f"포지션 {count}개" if count else "포지션 없음")
    for sym, j in positions.items():
        lines.append("  " + tg.position_line(eng, sym, j, detailed=True))
        lines.extend(_protection(eng, sym, j))
    limits = tg.resting(eng)
    lines.append(f"대기 지정가 {len(limits)}개" if limits else "대기 지정가 없음")
    lines.extend("  " + tg.limit_line(it, detailed=True) for it in limits.values())
    lines.extend(tg.operational_lines(eng))
    for sym in eng.meta.get("cleanup_due", {}):
        if sym not in positions and not any(it.get("sym") == sym for it in eng.st.get("intents", {}).values()):
            lines.append(f"{tg.coin(sym)} 잔여 주문 정리 확인 대기")
    interval = getattr(eng.strategy, "decision_interval_ms", None)
    cadence = tg.duration(interval) if interval else None
    if interval and interval < 60_000:
        cadence = f"{interval / 1000:g}초"
    last = eng.meta.get("last_bar_close")
    lines.append("마지막 판단 " + (tg.stamp(last) + " KST" if last is not None else "대기 중")
                 + (f" ({cadence}마다)" if cadence else " (실시간)"))
    if hasattr(eng.strategy, "trigger"):
        distances = []
        for sym in eng.cfg.symbols:
            mark = tg.current_price(eng, sym)
            if mark is None or sym in positions:
                continue
            target = eng.strategy.trigger(sym, eng)
            if target:
                distances.append((tg.distance(target, mark), tg.coin(sym)))
        if distances:
            lines.append("돌파까지: " + " · ".join(f"{s} {pct:+.2f}%" for pct, s in sorted(distances)))
    return "\n".join(lines)


def today_text(eng):
    day = tg.local_time(eng.now_ms()).date()
    return eng.daily_summary(day.isoformat()).replace("📊 일일 결산", "📊 오늘 결산 (진행 중)", 1)


def pnl_text(eng):
    report = tg.MoneyReport(eng.meta, tg.local_time(eng.now_ms()).date(), eng)
    lines = ["📊 기간별 거래 순손익 (KST)", report.balance, report.change,
             report.today.line("오늘", full=True), report.week.line("이번 주", full=True),
             report.month.line("이번 달", full=True), "최근 7일"]
    for offset in range(7):
        day = report.day - timedelta(days=offset)
        lines.append(tg.Period(report.by_day.get(day, [])).line(day.strftime("%m-%d")))
    return "\n".join(lines)


def trades_text(eng):
    recent = sorted(eng.meta.get("trades", []), key=tg.exit_time_ms, reverse=True)[:10]
    lines = ["최근 청산 내역 (KST)", tg.balance_line(eng.meta, eng)]
    if not recent:
        lines.append("청산 내역 없음")
    lines.extend(f"{tg.stamp(tg.exit_time_ms(t))} {tg.trade_line(t)}" for t in recent)
    lines.append(tg.Period(recent).line("합계"))
    return "\n".join(lines)


def _signal(eng, driver, sym):
    if driver is None or driver.v is None:
        return "데이터 대기"
    current = eng.now_ms() // 60_000
    note = eng.v_notices.signals.get(sym, {})
    if note.get("minute") != current:
        return "데이터 대기"
    why = note.get("why")
    if why in ("history_warmup", "atr_warmup", "bar_gap", "no_current_price", "data_not_ready", "no_filters"):
        return "데이터 대기 · " + tg.skip_name(why)
    v = driver.v
    state = v.states.get(sym, {})
    swing = state.get("swing", {})
    minute = state.get("next")
    conf, trend = swing.get("confirmed"), swing.get("trend")
    consumed = max(eng.meta.get("v_filled", {}).get(sym, -1), getattr(driver.book, "v_filled", {}).get(sym, -1))
    if conf is not None and (conf <= consumed or (minute is not None and minute > conf + LIFE)):
        text = "선 사용 완료"
        candle = v.last_close.get(sym)
        if not candle or minute != current or candle[0] != current - 1 or trend not in (1, -1):
            return "데이터 대기"
        _, atrs = v.daily.get(sym, (None, {}))
        atr = atrs.get(minute - minute % DAY)
        pivot = swing.get("high" if trend > 0 else "low")
        if not pivot or not atr or not candle[1]:
            return text + " · 다음 꺾임 데이터 대기"
        target = D(pivot["pivot"]) - trend * 2 * D(atr)
        remaining = max(0, -trend * tg.distance(target, candle[1]))
        return text + f" · 다음 꺾임 확정까지 약 {remaining:.1f}%"
    why = note.get("skip") or why
    if why:
        why = "v_crossing" if why == "crossing" else why
        return f"신호 대기(걸 수 없음: {tg.skip_name(why, tg.side_name(note.get('side')))})"
    if conf is not None and swing.get("active"):
        return "신호 대기 · 지정가 조건 확인 중"
    return "데이터 대기"


def signals_text(eng):
    positions, limits = tg.open_positions(eng), tg.resting(eng)
    driver = None
    failed = False
    try:
        if hasattr(eng.strategy, "_driver"):
            driver = eng.strategy._driver(eng)
    except Exception:
        log.exception("Telegram signal driver unavailable")
        failed = True
    lines = ["종목별 진입 신호"]
    for sym in eng.cfg.symbols:
        try:
            if sym in positions:
                state = "보유 중"
                if sym in limits:
                    state += tg.limit_fill(limits[sym])
            elif sym in limits:
                state = "대기 지정가 @ " + str(limits[sym]["pending"]["price"]) + tg.limit_fill(limits[sym])
            else:
                state = "확인 실패" if failed else _signal(eng, driver, sym)
        except Exception:
            log.exception("Telegram signal view failed (%s)", sym)
            state = "확인 실패"
        lines.append(f"{tg.coin(sym)} · {state}")
    return "\n".join(lines)


def more_text():
    return "조회 명령 목록\n" + "\n".join(f"{cmd} — {description}" for cmd, description in COMMANDS.items())


@tg.safe_text("⚠️ 명령 처리 실패 · 잠시 후 다시 조회해 주세요")
def reply_for(eng, text: str) -> str:
    cmd = text.strip().split()[0].split("@")[0].lower() if text and text.strip() else ""
    handler = {"/status": status_text, "/today": today_text, "/pnl": pnl_text,
               "/trades": trades_text, "/signals": signals_text}.get(cmd)
    return handler(eng) if handler else more_text()


class TelegramConflict(RuntimeError):
    pass


class CommandBot:
    def __init__(self, token: str, eng, allowed_chat: int = ALLOWED_CHAT, log_path: str | None = None,
                 http=None, poll_timeout: int = 50, clock=time.time):
        self.token, self.eng, self.allowed = token, eng, int(allowed_chat)
        self.log_path, self.poll_timeout, self.clock = log_path, poll_timeout, clock
        self.http = http or httpx.Client(timeout=poll_timeout + 15)
        self.inbox: queue.Queue = queue.Queue()
        self.outbox: queue.Queue = queue.Queue()
        self.offset = None
        self.stop_flag = threading.Event()
        self.errors = 0
        self.records: list[dict] = []

    # ── network threads ──
    def _api(self, method, **params):
        r = self.http.post(f"https://api.telegram.org/bot{self.token}/{method}", data=params,
                           timeout=self.poll_timeout + 15 if method == "getUpdates" else 10)
        if r.status_code == 409:
            raise TelegramConflict("409 conflict (another getUpdates poller or a webhook)")
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"telegram ok=false {body.get('error_code')}")
        return body.get("result")

    def _skip_backlog(self):
        res = self._api("getUpdates", offset=-1, timeout=0) or []
        self.offset = (res[-1]["update_id"] + 1) if res else None

    def poll_once(self):
        params = {"timeout": self.poll_timeout, "allowed_updates": json.dumps(["message"])}
        if self.offset is not None:
            params["offset"] = self.offset
        for u in self._api("getUpdates", **params) or []:
            self.offset = u["update_id"] + 1
            self.handle_update(u)

    def handle_update(self, u):
        msg = u.get("message") or {}
        text = str(msg.get("text") or "")
        if not text.startswith("/"):
            return
        chat = (msg.get("chat") or {}).get("id")
        frm = msg.get("from") or {}
        ok = chat == self.allowed
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "msg_ts": msg.get("date"),
               "username": frm.get("username"), "text": text.split()[0].split("@")[0], "accepted": ok}
        if rec["text"] not in (*COMMANDS, "/more", "/start"):
            rec["text"] = "미등록 명령"
        self._log(rec)
        if ok:
            self.inbox.put((chat, text))

    def _log(self, rec):
        self.records.append(rec)
        del self.records[:-200]
        log.warning("tg command %s %s", rec["text"],
                    "accepted" if rec["accepted"] else "IGNORED (not allowed)")
        if self.log_path:
            try:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError as e:
                log.error("command log write failed: %s", e)

    def _poll_loop(self):
        backoff = 5.0
        fails = 0
        try:
            self._skip_backlog()                          # commands sent while the bot was down are not replayed
        except Exception as e:  # noqa: BLE001
            log.error("telegram commands: backlog skip failed: %s", type(e).__name__)
        while not self.stop_flag.is_set():
            try:
                self.poll_once()
                backoff = 5.0
                fails = 0
            except Exception as e:  # noqa: BLE001  (never the exception text: the token is in the URL)
                self.errors += 1
                fails += 1
                status = 409 if isinstance(e, TelegramConflict) else \
                    e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                detail = type(e).__name__
                if status is not None:
                    detail += f" HTTP {status}"
                log_failure = log.error if status in (401, 404, 409) or fails == 3 else log.warning
                log_failure("telegram commands: getUpdates failed (%s) → retry in %.0fs", detail, backoff)
                self.stop_flag.wait(backoff)
                backoff = min(backoff * 2, 120.0)

    def _send_loop(self):
        while not self.stop_flag.is_set():
            try:
                chat, text = self.outbox.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._api("sendMessage", chat_id=chat, text=text[:4000])
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                log.error("telegram commands: reply failed: %s", type(e).__name__)

    def start(self):
        for fn in (self._poll_loop, self._send_loop):
            threading.Thread(target=fn, daemon=True, name=f"tgcmd-{fn.__name__}").start()
        return self

    def stop(self):
        self.stop_flag.set()

    # ── engine thread (runner loop hook): cheap, in-memory only ──
    def poll(self, max_n: int = 5):
        for _ in range(max_n):
            try:
                chat, text = self.inbox.get_nowait()
            except queue.Empty:
                return
            try:
                out = reply_for(self.eng, text)
            except Exception:  # noqa: BLE001
                log.exception("telegram command failed")
                out = "⚠️ 명령 처리 실패"
            self.outbox.put((chat, out))


def maybe_start(eng, network: str, log_path: str | None = None):
    """Mainnet + live notifier + token only; otherwise None (no thread, no request)."""
    n = eng.tg
    if network != "mainnet" or not getattr(n, "live", False) or not getattr(n, "configured", False):
        return None
    return CommandBot(n.token, eng, log_path=log_path).start()
