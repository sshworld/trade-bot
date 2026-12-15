"""Read-only Telegram views of the engine journal. Amounts are USDT and reporting days are KST."""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps

from .rules import D
from .strategies.bundle_v5_avwap import EXIT_POLICY, HOLD
from .tradelog import REASON_KO

log = logging.getLogger("live_v6.tgtext")
KST = timezone(timedelta(hours=9))
DISPLAY_REASON_KO = {
    **REASON_KO, "signal_exit": "20봉 채널 청산",
    "bundle_time": "보유 기한 만료", "bundle_stop": "손절", "bundle_take_profit": "익절",
    "bundle_period_end": "거래 기간 종료", "stop_rejected_after_fill": "체결 후 손절 주문 거절",
    "stop_unconfirmed": "손절 주문 미확인", "retry": "청산 재시도",
}
SKIP_KO = {
    "weak_leg_volume": "꺾임 구간 거래대금이 평소보다 약해 건너뜀",
    "postonly_rejected": "현재가에서 즉시 체결될 가격이라 대기 주문 불가",
    "percent_price": "거래소 허용 가격 범위 밖", "quote_withdrawn": "진입 신호 종료",
    "quote_changed": "지정가 조건 변경", "quote_expired": "지정가 유효시간 만료",
    "first_touch": "가격이 진입선에 처음 도달", "out_of_range": "현재가가 진입 대기 범위 밖",
    "v_crossing": "현재가에서 즉시 체결될 가격이라 대기 주문 불가",
    "outside_protection": "손절·익절 거리 조건 미충족", "geometry": "손절·익절 거리 조건 미충족",
    "min_order": "거래소 최소 주문 미달", "min_notional": "거래소 최소 주문금액 미달",
    "min_order_risk_over_cap": "최소 주문 수량의 위험 한도 초과", "margin": "가용 증거금 부족",
    "safety_block": "안전 조건으로 진입 보류", "tick": "거래소 호가 단위 변경",
    "filter_read_failed": "거래소 주문 조건 조회 실패", "daily_halt": "일일 손실 한도 도달",
    "peak_dd": "고점 대비 손실 한도 도달", "data_not_ready": "가격 데이터 대기",
    "atr_warmup": "일봉 변동폭 집계 중", "history_warmup": "과거 분봉 확인 중",
    "bar_gap": "분봉 데이터 누락", "no_current_price": "현재가 수신 대기",
    "no_filters": "거래소 주문 조건 확인 중", "entry_disabled": "신규 진입 중단",
    "max_positions": "보유 종목 수 한도 도달", "dir_cap": "같은 방향 포지션 한도 도달",
    "risk_cap": "위험 한도 도달", "risk_cap_portfolio": "계좌 위험 한도 도달",
    "total_risk_cap": "계좌 위험 한도 도달", "liq_buffer": "강제청산 여유 부족",
    "cooldown": "재진입 대기 중", "conflict": "같은 종목 보유 중", "owner_halt": "진입 중단",
    "position_exists": "같은 종목 보유 중", "manual_mode": "수동 매매 중",
    "postonly_unfilled": "체결 없이 만료",
    "below_min_notional": "거래소 최소 주문금액 미달", "below_min_qty": "거래소 최소 주문 수량 미달",
    "qty_zero": "주문 가능한 수량 부족", "qty_step": "거래소 수량 단위 불일치", "max_qty": "거래소 주문 수량 한도 초과",
    "margin_cap": "증거금 한도 도달", "leverage": "레버리지 설정 확인 중", "stop_trigger": "현재가가 손절가에 도달",
    "bracket": "거래소 레버리지 한도 초과", "late": "신호 주문 가능 시간 경과",
    "outside_trading_period": "거래 기간 밖", "liq_guard": "강제청산 여유 부족",
}
BLOCK_KO = {
    "startup": "시작 점검 중", "reconcile_mismatch": "거래소 기록 대조 중",
    "api_errors": "거래소 연결 오류", "order_status_unknown": "주문 상태 확인 중",
    "ledger_vs_exchange": "거래소 잔액 대조 중", "margin_mode": "증거금 모드 확인 중",
    "stream_stale": "실시간 수신 지연", "market_data_stale": "시장 데이터 지연",
    "bar_close_stale": "봉 마감 데이터 지연", "rate_limited": "거래소 요청 제한",
    "daily_loss": "일일 손실 한도 도달", "peak_dd": "고점 대비 손실 한도 도달",
    "emergency": "비상 정리", "manual": "수동 중단", "line_journal": "보조 전략 주문 기록 확인 중",
}


def safe_text(fallback):
    """A display error must still yield a short, sendable message."""
    def decorate(build):
        @wraps(build)
        def wrapped(*args, **kwargs):
            try:
                return build(*args, **kwargs)
            except Exception:
                log.exception("Telegram formatting failed (%s)", build.__name__)
                return fallback
        return wrapped
    return decorate


def local_time(ms):
    return datetime.fromtimestamp(int(ms) / 1000, KST)


def stamp(ms):
    return local_time(ms).strftime("%m-%d %H:%M") if ms is not None else "확인 중"


def coin(sym):
    return sym.removesuffix("USDT")


def side_name(side):
    if side in (1, "1", "long", "BUY", "롱"):
        return "롱"
    if side in (-1, "-1", "short", "SELL", "숏"):
        return "숏"
    return ""


def trade_side(t):
    side = side_name(t.get("side"))
    if side:
        return side
    # Historical closed journals carry the initial protective stop, but no side.
    entry, stop = t.get("entry_px"), t.get("init_stop_px")
    if entry and stop and D(stop) != D(entry):
        return "롱" if D(stop) < D(entry) else "숏"
    if entry and t.get("exit_px") and t.get("gross"):
        signed = (D(t["exit_px"]) - D(entry)) * D(t["gross"])
        if signed:
            return "롱" if signed > 0 else "숏"
    return ""


def reason_name(reason):
    code = str(reason or "").partition(" ")[0]
    return DISPLAY_REASON_KO.get(code, "기타 청산")


def skip_name(reason, side=""):
    if reason in ("v_crossing", "postonly_rejected") and side:
        relation = "낮아" if side == "롱" else "높아"
        return f"현재가가 지정가보다 {relation} 대기 주문 불가"
    return SKIP_KO.get(reason, f"기타({reason})")


def entry_state(eng, *, starting=False):
    halted = eng.meta.get("halted")
    if halted:
        code = str(halted).partition(":")[0]
        return "매매 중단 · " + BLOCK_KO.get(code, "운영 중단")
    reasons = []
    for key in eng.blocks:
        if starting and key == "startup":
            continue
        code, _, sym = key.partition(":")
        label = BLOCK_KO.get(code, "안전 조건 확인 중")
        reasons.append(f"{coin(sym)} {label}" if sym else label)
    if eng.meta.get("peak_dd"):
        reasons.append(BLOCK_KO["peak_dd"])
    if reasons:
        return "진입 보류 · " + ", ".join(reasons)
    return "진입 가능" if starting or eng.entries_allowed() else "진입 보류"


def balance_line(meta, eng=None):
    wallet, equity = meta.get("wallet"), meta.get("equity")
    if wallet is None:
        eq = "확인 중" if equity is None else f"{D(equity):.2f} USDT"
        return f"평가 {eq} (지갑 확인 중)"
    w = D(wallet)
    if eng is not None and (equity is None or D(equity) == w):
        positions = [(s, j.get("entry_px"), j.get("qty"), int(j.get("side", 1))) for s, j in open_positions(eng).items()]
        positions.extend((s, j.get("entry_px"), j.get("amt"), 1) for s, j in eng.st.get("unknown", {}).items())
        if positions:
            equity = w
            for sym, entry, qty, side in positions:
                mark = current_price(eng, sym)
                if mark is None or not entry or D(entry) <= 0 or qty is None:
                    return f"평가 확인 불가 (지갑 {w:.2f} USDT · 미실현 확인 불가)"
                equity += (D(mark) - D(entry)) * D(qty) * side
    if equity is None:
        return f"평가 {w:.2f} USDT (지갑 {w:.2f})"
    e = D(equity)
    return f"평가 {e:.2f} USDT (지갑 {w:.2f} · 미실현 {e - w:+.2f})"


class Period:
    def __init__(self, trades):
        self.trades = trades
        nets = [D(t["net"]) for t in trades]
        self.net = sum(nets, Decimal(0))
        self.wins = sum(n > 0 for n in nets)
        self.losses = sum(n < 0 for n in nets)
        rs = [D(t["R"]) for t in trades if t.get("R") is not None]
        self.avg_r = sum(rs) / len(rs) if rs else None

    def line(self, name, *, full=False):
        n = len(self.trades)
        details = f"{n}건"
        if full and n:
            details += f", 이익 {self.wins} / 손실 {self.losses}, 승률 {100 * self.wins / n:.0f}%"
            if self.avg_r is not None:
                details += f", 평균 {self.avg_r:+.2f}R"
        return f"{name} {self.net:+.2f} USDT ({details})"


def exit_time_ms(trade):
    times = (int(leg["time"]) for leg in trade.get("exit_legs") or () if leg.get("time"))
    return max(times, default=0) or int(trade["closed_ms"])


class MoneyReport:
    """Anchor every period to the selected KST day, including a settlement sent after midnight."""
    def __init__(self, meta, day: date, eng=None):
        self.day = day
        self.balance = balance_line(meta, eng)
        wallet, start = meta.get("wallet"), meta.get("day_start_wallet")
        known = wallet is not None and start is not None and meta.get("settled_day", day.isoformat()) == day.isoformat()
        change = f"{D(wallet) - D(start):+.2f} USDT" if known else "확인 중"
        self.change = f"지갑 변화 {change} (00시 이후, 수수료·펀딩 포함)"
        self.by_day = defaultdict(list)
        for t in meta.get("trades", []):
            d = local_time(exit_time_ms(t)).date()
            if d <= day:
                self.by_day[d].append(t)
        self.today = Period(self.by_day.get(day, []))
        self.week = self.since(day - timedelta(days=day.weekday()))
        self.month = self.since(day.replace(day=1))

    def since(self, start):
        return Period([t for d, trades in self.by_day.items() if d >= start for t in trades])

    def periods(self):
        return " · ".join([self.today.line("오늘"), self.week.line("이번 주"), self.month.line("이번 달")])


def trade_line(t):
    fields = [coin(t["sym"]), trade_side(t), reason_name(t.get("reason")), f"{D(t['net']):+.2f} USDT"]
    if t.get("R") is not None:
        fields.append(f"({D(t['R']):+.2f}R)")
    return " ".join(filter(None, fields))


def duration(ms):
    mins = max(0, int(ms) // 60_000)
    h, m = divmod(mins, 60)
    return " ".join(p for p in (f"{h}시간" if h else "", f"{m}분" if m or not h else "") if p)


def deadline(j, cfg):
    is_v = j.get("v_quote") or (j.get("h_exit") or {}).get("name") == EXIT_POLICY
    if is_v:
        start = j.get("entry_fill_ms") or j.get("opened_ms") or j.get("model_entry_open")
        return int(start) + HOLD * 60_000 if start is not None else None
    if cfg.max_hold_s and j.get("opened_ms") is not None:
        return int(j["opened_ms"] + cfg.max_hold_s * 1000)
    return None


def distance(px, base):
    return (D(px) / D(base) - 1) * 100


def open_positions(eng):
    return {s: j for s, j in eng.st.get("pos", {}).items() if not eng._closed_flat_confirmed(s, j)}


def resting(eng):
    limits = {}
    observations = getattr(getattr(eng, "v_notices", None), "orders", {})
    for it in eng.st.get("intents", {}).values():
        pd = it.get("pending") or {}
        if not it.get("v_quote") or not pd.get("order_id") or it.get("v_cleanup"):
            continue
        observation = observations.get(it["sym"])
        if observation and observation[0] == it.get("cid"):
            if observation[1] not in ("NEW", "PARTIALLY_FILLED"):
                continue
        elif it.get("hold_reason") or pd.get("qty_unknown"):
            continue
        filled = D(pd.get("filled") or 0)
        observed = D(pd.get("observed_qty") or 0)
        total = D(pd.get("orig_qty") or it["qty"])
        if max(observed, filled) >= total or observed > filled or (it.get("v_trade_seen") and not filled):
            continue
        limits[it["sym"]] = it
    return limits


def current_price(eng, sym):
    latest = getattr(eng, "report_marks", {}).get(sym)
    return latest[1] if latest is not None else eng.marks.get(sym)


def position_line(eng, sym, j, *, detailed=False):
    qty, entry = j["qty"], j["entry_px"]
    side = int(j.get("side", 1))
    line = f"{coin(sym)} {side_name(side)} {qty} @ {entry}"
    mark = current_price(eng, sym)
    if mark is not None:
        up = (D(mark) - D(entry)) * D(qty) * side
        initial_risk = D(j.get("entry_qty") or qty) * abs(D(entry) - D(j.get("stop_px_entry") or j["stop_px"]))
        r = f", {up / initial_risk:+.2f}R" if initial_risk else ""
        line += f" · 현재 {mark} (미실현 {up:+.2f} USDT{r})"
    elif detailed:
        line += " · 현재가 확인 중"
    if detailed:
        targets = j.get("tp") or {}
        tp1 = (j.get("h_exit") or {}).get("tp_px") or targets.get("tp1")
        for label, px in [("손절", j.get("stop_px")), ("익절", tp1), ("2차 익절", targets.get("tp2"))]:
            if px is not None:
                pct = f" (현재가 대비 {distance(px, mark):+.1f}%)" if mark else ""
                line += f" · {label} {px}{pct}"
        end = deadline(j, eng.cfg)
        if end is not None:
            line += f" · 기한까지 {duration(end - eng.now_ms())}"
    return line


def limit_fill(it):
    pd = it["pending"]
    filled = D(pd.get("filled") or 0)
    return f" · 부분 체결 {filled}/{pd.get('orig_qty') or it['qty']}" if filled else ""


def limit_line(it, *, detailed=False):
    q = it["v_quote"]
    name = f"{coin(it['sym'])} {side_name(it['side'])}"
    qty = " " + str(it["qty"]) if detailed else ""
    line = f"{name}{qty} @ {it['pending']['price']}" + limit_fill(it)
    if detailed:
        line += f" · 손절 {q['sl']} · 익절 {q['tp']}"
    return line + (" · 철회 확인 중" if it.get("withdraw") else "")


def operational_lines(eng):
    lines = []
    for sym, row in eng.st.get("unknown", {}).items():
        label = f"기록 없는 포지션: {coin(sym)}"
        if row.get("amt") is not None:
            amt = D(row["amt"])
            label += f" {'롱' if amt > 0 else '숏'} {abs(amt):f} @ {row.get('entry_px') or '확인 중'}"
        lines.append(label + f" · 손절 {row.get('stop_px') or '미확인'}")
    for label, syms in [("청산 미확정", [s for s, j in eng.st.get("pos", {}).items()
                                   if j.get("close_held") or j.get("reconcile_pending")]),
                        ("수동 모드", eng.meta.get("manual", {}))]:
        if syms:
            lines.append(f"{label}: " + ", ".join(coin(s) for s in sorted(syms)))
    return lines


@safe_text("💓 봇 작동 중 · 상세 상태 확인 지연")
def heartbeat(eng):
    now = eng.now_ms()
    report = MoneyReport(eng.meta, local_time(now).date(), eng)
    period = duration(eng.cfg.heartbeat_s * 1000)
    lines = [f"💓 {period} 상태 · {stamp(now)} KST", report.balance, report.periods(), report.change]
    pos = open_positions(eng)
    count = eng._open_position_count()
    positions = f"포지션 {count}개" if count else "포지션 없음"
    if pos:
        positions += ": " + "\n".join(position_line(eng, s, j) for s, j in pos.items())
    lines.append(positions)
    limits = resting(eng)
    if limits:
        lines.append(f"대기 지정가 {len(limits)}개: " + "\n".join(limit_line(it) for it in limits.values()))
    lines.extend(operational_lines(eng))
    if not eng.entries_allowed():
        lines.append(entry_state(eng))
    return "\n".join(lines)


_QUOTE = re.compile(r"^\s*[-+]?\d*\.?\d+(?:[Ee][-+]?\d+)?\s*@\s*(\d*\.?\d+(?:[Ee][-+]?\d+)?)")
_SIDE = re.compile(r"\b(롱|숏|long|short|BUY|SELL|ask|bid)\b", re.I)


def skipped_lines(meta, day):
    groups = defaultdict(list)
    for ms, sym, reason, detail in meta.get("skip_log", []):
        if local_time(ms).date() == day:
            match = _QUOTE.match(detail)
            px = D(match[1]) if match else None
            groups[sym, reason, px].append((int(ms), detail))
    ranked = sorted(groups.items(), key=lambda item: (-len(item[1]), min(item[1]), item[0][:2]))
    lines = []
    for (sym, reason, px), rows in ranked[:5]:
        first, last = min(rows)[0], max(rows)[0]
        sides = set()
        for ms, detail in rows:
            match = _SIDE.search(detail)
            if match:
                word = match[1].lower()
                sides.add("롱" if word in ("롱", "long", "buy", "ask") else "숏")
            elif px is not None or reason in ("v_crossing", "postonly_rejected"):
                minute = ms // 60_000
                sides.update(side_name(rec["side"]) for rec in meta.get("v_notice", {}).values()
                             if rec["sym"] == sym and rec["first"] <= minute <= rec["last"])
        side = sides.pop() if len(sides) == 1 else ""
        name = " ".join(filter(None, (coin(sym), side, format(px, "f") if px is not None else "")))
        lines.append(f"{name} — {skip_name(reason, side)} · {local_time(first):%H:%M}~{local_time(last):%H:%M} · {len(rows)}회")
    if len(ranked) > 5:
        lines.append(f"외 {sum(len(rows) for _, rows in ranked[5:])}건")
    return lines


@safe_text("📊 일일 결산 · 상세 집계 확인 지연")
def daily(eng, day):
    report = MoneyReport(eng.meta, date.fromisoformat(day), eng)
    p = report.today
    lines = [f"📊 일일 결산 {report.day:%m-%d} (KST)", report.balance, report.change,
             f"청산 {len(p.trades)}건 · 이익 {p.wins} / 손실 {p.losses} · 거래 순손익 {p.net:+.2f} USDT"]
    lines.extend("  " + trade_line(t) for t in p.trades)
    lines.append(report.week.line("이번 주") + " · " + report.month.line("이번 달", full=True))
    pos = open_positions(eng)
    held = [f"{coin(s)} {side_name(j.get('side', 1))} {j['qty']} @ {j['entry_px']} · 손절 {j['stop_px']}"
            for s, j in pos.items()]
    if held or not eng.st.get("unknown"):
        lines.append("보유: " + (" · ".join(held) or "없음"))
    skips = skipped_lines(eng.meta, report.day)
    if skips:
        lines.append("진입 못 한 신호: " + "\n".join(skips))
    lines.extend(operational_lines(eng))
    if not eng.entries_allowed():
        lines.append(entry_state(eng))
    return "\n".join(lines)


@safe_text("🟢 진입 체결 · 상세 정보 확인 지연")
def fill(eng, sym, j, owned, *, additional=False):
    entry, stop, tp = j["entry_px"], j["stop_px"], j["h_exit"]["tp_px"]
    risk = abs(D(entry) - D(stop)) * D(owned)
    gain = (D(tp) - D(entry)) * int(j["side"]) * D(owned)
    wallet = D(j.get("wallet_at_entry") or eng.meta.get("wallet") or 0)
    risk_label = f"지갑의 {100 * risk / wallet:.1f}%" if wallet > 0 else "비율 확인 중"
    title = "추가 체결" if additional else "진입"
    position = f"총 {owned} @ 평균 {entry}" if additional else f"{owned} @ {entry}"
    return "\n".join([f"🟢 {title} {coin(sym)} {side_name(j['side'])} · {position} (V 지정가)",
                      f"손절 {stop} ({distance(stop, entry):+.1f}%, {-risk:+.2f} USDT = 1.00R)",
                      f"익절 {tp} ({distance(tp, entry):+.1f}%, {gain:+.2f} USDT = {gain / risk:.2f}R)",
                      f"위험 {risk_label} · 보유 기한 {stamp(deadline(j, eng.cfg))} KST", balance_line(eng.meta, eng)])


@safe_text("🟢 진입 체결 · 상세 정보 확인 지연")
def entry(eng, sym, j, *, planned=None, floor=None):
    side, qty, px, stop = side_name(j.get("side", 1)), j["qty"], j["entry_px"], j["stop_px"]
    limit = " (지정가)" if j.get("entry_mode") == "postonly" else ""
    head = f"🟢 진입 {coin(sym)} {side} · {qty} @ {px}{limit}"
    if planned is not None and D(qty) < D(planned):
        rest = "" if limit else " · 잔여 주문 취소"
        head += f" (주문 수량 {planned} 중 부분 체결{rest})"
    lines = [head, f"손절 {stop} ({distance(stop, px):+.1f}%) · 레버리지 {j['lev']}배"]
    tp = j.get("tp") or {}
    if tp.get("tp1"):
        targets = f"1차 익절 {tp['tp1']} ({distance(tp['tp1'], px):+.1f}%, 수량 {tp['q1']})"
        if tp.get("tp2"):
            targets += f" · 2차 익절 {tp['tp2']} ({distance(tp['tp2'], px):+.1f}%, 수량 {tp['q2']})"
        elif D(tp.get("q2") or 0) > 0:
            targets += " · 잔량 추적 손절"
        lines.append(targets)
    loss = eng._loss_to_stop(D(qty), D(px), D(stop), int(j.get("side", 1)))
    wallet = D(j.get("wallet_at_entry") or 0)
    if wallet > 0:
        pct = f"지갑의 {100 * loss / wallet:.2f}%"
    else:
        pct = "지갑 비율 확인 불가"
        log.warning("entry alert %s: actual risk percentage unavailable (wallet at entry missing or zero)", sym)
    lines.append(f"손절·비용 포함 위험 {loss:.2f} USDT ({pct})")
    if floor is not None:
        lines.append(f"최소 주문 수량 적용 · 주문 시 예상 위험 {floor:.2%}")
    return "\n".join([*lines, balance_line(eng.meta, eng)])


@safe_text("청산 체결 · 상세 손익 확인 지연")
def close(eng, j, t, filled_ms, account):
    net, funding = D(t["net"]), D(t["funding"])
    icon = "🔴" if net < 0 else "🔵"
    elapsed = duration(filled_ms - (j.get("entry_fill_ms") or t["opened_ms"]))
    r = f" ({D(t['R']):+.2f}R)" if t.get("R") is not None else ""
    fund = "펀딩 수령" if funding > 0 else "펀딩"
    lines = [f"{icon} 청산 {coin(t['sym'])} {side_name(j.get('side', 1))} · {reason_name(t['reason'])} · {elapsed} 보유",
             f"순손익 {net:+.2f} USDT{r} · 비용: 수수료 {abs(D(t['fees'])):.2f} USDT · {fund} {abs(funding):.2f} USDT"]
    wallet = (account or {}).get("wallet")
    if wallet is not None:
        w = D(wallet)
        lines.append(f"지갑 {w - net:.2f} → {w:.2f} USDT")
        lines.append(balance_line(account, eng))
    return "\n".join(lines)


@safe_text("▶️ 봇 시작 · 상세 상태 확인 지연")
def startup(eng, diff):
    network = "메인넷" if eng.tg.live else "테스트넷"
    text = (f"▶️ 봇 시작 · {network} · 포지션 {eng._open_position_count()}개 · 대기 지정가 {len(resting(eng))}개"
            f" · {entry_state(eng, starting=True)}")
    return "\n".join([text, *operational_lines(eng), *([f"설정 변경: {diff}"] if diff else [])])


_SLEEVE_NAMES = {"M": "경제지표 발표", "D": "상장폐지", "R": "돌파 재시험", "H": "신고가 돌파", "B": "저점 이탈", "V": "V"}
_EXIT_NAMES = {"r_exit_v1": "15.00R 전량 익절", "r_exit_v2": "2.00R 전량 익절", "h_exit_v2": "분할 익절",
               "m_exit_v1": "추적 손절", "b_exit_v1": "추적 손절", EXIT_POLICY: "지정가 익절"}


def _sizing_fields(summary):
    parts = summary.replace("V 평균 단가선 ", "V 위험 ").split(" · ")
    fields = {}
    def number(value, unit):
        return f"{D(value).normalize():f}{unit}"

    fixed = parts[0].startswith("고정 비율")
    fields["위험 배분"] = "고정 비율" if fixed else "변동성 가중"
    if fixed:
        for code, pct in re.findall(r"([MDRH]) ([\d.eE+-]+)%", parts[0]):
            if D(pct):
                fields[_SLEEVE_NAMES[code] + " 위험"] = number(pct, "%")
    elif m := re.search(r"위험배수 ([\d.eE+-]+)", parts[0]):
        fields["위험 배수"] = number(m[1], "배")
    for part in parts[1:]:
        if part.startswith("증거금 "):
            fields["증거금 배분"] = "공동" if part.endswith("pooled") else "전략별"
            continue
        code = part[:1]
        if code not in _SLEEVE_NAMES:
            continue
        name = _SLEEVE_NAMES[code]
        if code in ("V", "B") and (m := re.search(r" ([\d.eE+-]+)%", part)):
            fields[name + " 위험"] = number(m[1], "%")
        if fixed and name + " 위험" not in fields:
            continue
        if m := re.search(r"롱만|숏만|양방향", part):
            fields[name + " 방향"] = m[0]
        if m := re.search(r"명목≤([\d.eE+-]+)배", part):
            fields[name + " 포지션 한도"] = number(m[1], "배")
        if m := re.search(r"최소주문 올림≤([\d.eE+-]+)%", part):
            fields[name + " 최소 주문 위험 한도"] = number(m[1], "%")
        if m := re.search(r"청산 (\w+)", part):
            fields[name + " 청산"] = _EXIT_NAMES.get(m[1], "별도 청산 규칙")
    return fields


@safe_text("설정 비교 확인 지연")
def sizing_diff(previous, current):
    if not previous or previous == current:
        return ""
    old, new = _sizing_fields(previous), _sizing_fields(current)
    changes = []
    for key in dict.fromkeys([*new, *old]):
        if old.get(key) != new.get(key):
            # For a newly enabled/disabled strategy one risk line is enough.
            if not key.endswith(" 위험") and any(key.startswith(n + " ") and
                    (n + " 위험" not in old or n + " 위험" not in new) for n in _SLEEVE_NAMES.values()):
                continue
            if key in old and key in new:
                changes.append(f"{key} {old[key]} → {new[key]}")
            elif key in new:
                changes.append(f"{key} {new[key]}")
            else:
                changes.append(f"{key} {old[key]} → 해제")
    return " · ".join(changes)


@safe_text("📌 지정가 대기 · 상세 정보 확인 지연")
def placed(eng, it):
    q = it["v_quote"]
    entry, sl, tp = it["pending"]["price"], it["stop_abs"], q["tp"]
    risk = abs(D(entry) - D(sl))
    current = current_price(eng, it["sym"])
    price = f" (현재 {current}, {distance(entry, current):+.1f}%)" if current else " (현재가 확인 중)"
    return (f"📌 지정가 대기 {coin(it['sym'])} {side_name(it['side'])} @ {entry}{price}\n"
            f"손절 {sl} ({distance(sl, entry):+.1f}%) · 익절 {tp} ({distance(tp, entry):+.1f}%, "
            f"{abs(D(tp) - D(entry)) / risk:.2f}R) · 위험 지갑의 {D(it['risk_pct_used']):.1f}%")


@safe_text("📭 지정가 철회 · 상세 정보 확인 지연")
def withdrawn(rec, reason):
    return (f"📭 지정가 철회 {coin(rec['sym'])} {side_name(rec['side'])} @ {rec['price']} · "
            f"{skip_name(reason)}")


@safe_text("⏸ 신호 대기 · 지정가 주문 대기 중")
def crossing(note):
    long = note["side"] > 0
    relation = "높아" if long else "낮아"
    if D(note["entry"]) == D(note["current"]):
        relation = "같아"
        comparison = "와"
    else:
        comparison = "보다"
    return (f"⏸ {coin(note['sym'])} {side_name(note['side'])} 신호 대기 · 선 {note['entry']}가 "
            f"현재가 {note['current']}{comparison} {relation} 대기 주문을 걸 수 없음 · "
            f"가격이 선 {'위' if long else '아래'}로 돌아오면 자동으로 겁니다")
