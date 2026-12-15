"""Live trade log (TA spec v1, 2026-10-29): append-only JSONL, one file per kind — `trades` (one line per closed trade),
`skips` (one line per skipped signal), `daily` (one line per UTC day, written at 00:00 UTC),
and `decisions` (bundle evaluation and order observations linked by candidate id).
`protection` records changes observed in existing position, open-order and TP status reads.

Recording only. `write` may raise (disk full, unwritable path, …); the engine catches every error, logs it (journald)
and counts it for the daily line — a log write never blocks, retries or delays trading. No fsync: the state file stays
the source of truth; these files are for analysis."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

KINDS = ("trades", "skips", "daily", "decisions", "protection")
KST = timezone(timedelta(hours=9))
SCHEMA = 1
# Historical outcome values shared by the journal and the append-only trade log.
REASON_KO = {
    "stop_loss": "손절", "signal_exit": "M20 채널 청산", "model_sync": "모델 동기화 청산",
    "stop_breach": "손절 미작동 정리", "sl_failed": "손절 등록 실패 정리",
    "stop_lost_breach": "손절 주문 소실 후 손절가 돌파 정리", "emergency": "비상 전체 정리",
    "dust_entry": "소액 부분 체결 정리", "time_exit": "24시간 보유 청산", "take_profit": "익절",
    "be_stop": "1차 익절 후 본절", "be_stop_breach": "본절 손절가 돌파 정리",
    "trail_stop": "추적 손절", "trail_stop_breach": "추적 손절가 돌파 정리",
    "daily_loss_halt": "일일 손실 한도 전체 정리", "manual_close": "수동 개입 정리",
}


def kst(ms) -> str | None:
    """Display time (KST) for a UTC millisecond timestamp."""
    if ms is None:
        return None
    return datetime.fromtimestamp(int(ms) / 1000, KST).isoformat(timespec="milliseconds")


def code_commit() -> str:
    """Running code version: env LIVE_V6_COMMIT, else `git rev-parse` of the checkout, else the app directory name
    (deploys extract a tarball into /opt/tradebot/app/<sha>). Read once at start; never raises."""
    env = os.getenv("LIVE_V6_COMMIT")
    if env:
        return env
    root = Path(__file__).resolve().parents[1]
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True,
                           timeout=2, check=False)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return root.name or "unknown"


def _default(o):
    if isinstance(o, Decimal):
        return str(o)
    return str(o)


class EventLog:
    def __init__(self, directory: str, network: str, commit: str | None = None):
        self.paths = {k: os.path.join(directory, f"{network}_{k}.jsonl") for k in KINDS}
        self.commit = commit if commit is not None else code_commit()

    def write(self, kind: str, rec: dict) -> None:
        """Append one line. Raises on any failure (the caller logs and counts it)."""
        line = json.dumps(dict(rec, v=SCHEMA), ensure_ascii=False, default=_default, separators=(",", ":"))
        with open(self.paths[kind], "a", encoding="utf-8") as f:
            f.write(line + "\n")
