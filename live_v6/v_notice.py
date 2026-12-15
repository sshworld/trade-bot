"""Telegram lifecycle of a V setup. Order and strategy state are read-only to this observer."""
import logging
from collections import deque
from dataclasses import dataclass
from functools import wraps

from . import tgtext
from .rules import D
from .strategies.bundle_v5_signals import S as V_SYMBOLS

log = logging.getLogger("live_v6.v_notice")
TERMINAL = {"quote_withdrawn", "quote_expired", "out_of_range", "first_touch", "daily_halt", "peak_dd",
            "postonly_unfilled"}
HALF_HOUR_MS = 30 * 60_000


@dataclass
class Notice:
    text: str
    silent: bool
    event_ms: int
    kind: str | None = None
    attempts: int = 0


def defer_live_notices(fn):
    """A stream callback or tick can finish all its exchange work before a Telegram POST."""
    @wraps(fn)
    def wrapped(eng, *args, **kwargs):
        previous = eng._defer_notices
        eng._defer_notices = getattr(eng.tg, "live", False)
        try:
            return fn(eng, *args, **kwargs)
        finally:
            eng._defer_notices = previous
            if not previous:                       # outermost call: deliver what it queued
                try:
                    eng.v_notices.flush()
                except Exception as e:
                    log.error("Telegram notice delivery failed after %s: %s", fn.__name__, type(e).__name__)
    return wrapped


def observe_event(fn):
    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception:
            log.exception("V notification observation failed (%s)", fn.__name__)
    return wrapped


class VNotices:
    def __init__(self, eng):
        self.eng = eng
        self.signals = {}  # most recent committed minute, for /signals and withdrawal attribution
        self.orders = {}   # last authenticated order status or unresolved read, per symbol
        self.outbox = deque()

    def enqueue(self, text, *, silent=False, event_ms=None, kind=None):
        self.outbox.append(Notice(text, silent, self.eng.now_ms() if event_ms is None else event_ms, kind))

    def flush(self):
        """Deliver in observation order. A failed head gets one attempt per tick."""
        while self.outbox:
            notice = self.outbox[0]
            notice.attempts += 1
            if not self.eng.notify(notice.text, kind=notice.kind, silent=notice.silent, event_ms=notice.event_ms):
                if notice.attempts < 3:
                    return
                log.error("Dropping Telegram notice after %d failed attempts: %s", notice.attempts,
                          notice.text.splitlines()[0])
            self.outbox.popleft()

    def _setup(self, sym, confirmed, side, minute):
        records = self.eng.meta.setdefault("v_notice", {})
        key = f"{sym}:{confirmed}"
        rec = records.pop(key, None)
        if rec is None:
            rec = dict(sym=sym, confirmed=confirmed, side=side, first=minute)
        records[key] = rec
        if len(records) > 50:
            del records[next(iter(records))]
        rec["last"] = max(minute, rec.get("last", minute))
        return rec

    def _order_setup(self, it):
        return self._setup(it["sym"], it["v_quote"]["info"]["confirmed"], it["side"], self.eng.now_ms() // 60_000)

    @observe_event
    def minute(self, minute, checks, enabled=()):
        # Engine saves the committed minute as usual. No writes per symbol or per crossing observation.
        self.signals = {n["sym"]: dict(n, minute=minute) for n in checks if n.get("comp") == "V" and n.get("sym")}
        # The driver checks every V symbol but omits successful no-signal rows from its decision log.
        if "V" in enabled:
            for sym in V_SYMBOLS:
                self.signals.setdefault(sym, dict(minute=minute, signal=False, why=""))
        for sym, n in self.signals.items():
            if n.get("confirmed") is None or not n.get("side"):
                continue
            rec = self._setup(sym, n["confirmed"], n["side"], minute)
            if n.get("why") != "crossing":
                continue
            last = rec.get("cross_last")
            if last == minute:
                continue
            if last != minute - 1:
                rec["cross_start"] = minute
            rec["cross_last"] = minute
            if (minute - rec["cross_start"] + 1 >= 30 and not rec.get("paused")
                    and minute == self.eng.now_ms() // 60_000):
                rec["paused"] = True
                self.enqueue(tgtext.crossing(n), silent=True)
        if minute == self.eng.now_ms() // 60_000:
            self._ended_between_orders()

    def _ended_between_orders(self):
        """After repricing or a crossing, the old GTX may already be gone when the signal ends."""
        pending = {it["sym"] for it in self.eng.st["intents"].values()}
        for rec in self.eng.meta.get("v_notice", {}).values():
            sym = rec["sym"]
            if not rec.get("between_orders") or sym in pending or sym in self.eng.st["pos"]:
                continue
            note = self.signals.get(sym, {})
            if self.eng.meta.get("daily_halt"):
                self._ended(rec, "daily_halt")
            elif self.eng.meta.get("peak_dd"):
                self._ended(rec, "peak_dd")
            elif note.get("confirmed") not in (None, rec["confirmed"]):
                self._ended(rec, "quote_withdrawn")
            elif note.get("why") in TERMINAL:
                self._ended(rec, note["why"])
            elif rec["confirmed"] <= self.eng.meta.get("v_filled", {}).get(sym, -1):
                self._ended(rec, "first_touch")
            elif note and not note.get("signal") and not note.get("why") and not note.get("skip"):
                self._ended(rec, "quote_withdrawn")

    @observe_event
    def skipped(self, sym, reason, minute):
        note = self.signals.get(sym)
        if reason and note and note.get("minute") == minute:
            note["skip"] = reason

    @observe_event
    def placed(self, it):
        rec = self._order_setup(it)
        rec["price"] = it["pending"]["price"]
        rec.pop("between_orders", None)
        if rec.get("state") in ("open", "muted", "filled"):
            return
        now = self.eng.now_ms()
        if rec.get("withdrawn_ms") is not None and now - rec["withdrawn_ms"] < HALF_HOUR_MS:
            rec["state"] = "muted"
            log.info("V repeat placement notice suppressed: %s %s", it["sym"], rec["confirmed"])
        else:
            rec["state"] = "open"
            self.enqueue(tgtext.placed(self.eng, it), silent=True)

    @observe_event
    def withdrawing(self, it, reason, replacement):
        rec = self._order_setup(it)
        note = self.signals.get(it["sym"], {})
        if reason == "quote_changed" and replacement:
            confirmed = replacement["fixed"]["v_quote"]["info"]["confirmed"]
            if confirmed != rec["confirmed"]:
                reason = "quote_withdrawn"
        elif reason == "quote_withdrawn" and note.get("minute") == self.eng.now_ms() // 60_000:
            if note.get("confirmed") in (None, rec["confirmed"]):
                why = note.get("skip") or note.get("why")
                if why:
                    reason = why
                elif note.get("signal"):
                    reason = "quote_changed"
        rec["cancel"] = [it["cid"], reason]  # the engine can subsequently classify a halt as entry_disabled

    @observe_event
    def unfilled(self, it, reason, *, venue_expired=False):
        rec = self._order_setup(it)
        if rec.get("finished_cid") == it["cid"]:
            return  # retry after a delayed pre-arm cleanup
        rec["finished_cid"] = it["cid"]
        cancel = rec.pop("cancel", None)
        if cancel and cancel[0] == it["cid"]:
            reason = cancel[1]
        if venue_expired and reason not in ("restart", "shutdown"):
            reason = "postonly_unfilled"
        if reason == "entry_disabled":
            if self.eng.meta.get("daily_halt"):
                reason = "daily_halt"
            elif self.eng.meta.get("peak_dd"):
                reason = "peak_dd"
        if reason in TERMINAL:
            self._ended(rec, reason)
        elif reason in ("restart", "shutdown"):
            rec.pop("between_orders", None)
        else:
            rec["between_orders"] = rec.get("state") in ("open", "muted")

    def _ended(self, rec, reason):
        rec.pop("between_orders", None)
        state = rec.get("state")
        if state == "open":
            rec["withdrawn_ms"] = self.eng.now_ms()
            self.enqueue(tgtext.withdrawn(rec, reason), silent=True)
        elif state == "muted":
            log.info("V repeat withdrawal notice suppressed: %s %s", rec["sym"], rec["confirmed"])
        rec["state"] = "ended"

    @observe_event
    def order_status(self, it, status):
        self.orders[it["sym"]] = (it["cid"], status)

    @observe_event
    def filled(self, it):
        rec = self._order_setup(it)
        rec["state"] = "filled"
        rec.pop("between_orders", None)
        rec.pop("cancel", None)

    @observe_event
    def position_fill(self, sym, j, owned, history, *, first=False, previous_qty=None):
        rec = self._setup(sym, j["v_quote"]["info"]["confirmed"], j["side"], self.eng.now_ms() // 60_000)
        last = rec.get("owned_qty", previous_qty)
        rec["owned_qty"] = str(owned)
        if first or (last is not None and owned > D(last)):
            filled_ms = history.first_ms
            if not first:
                filled_ms = max((r["time"] for r in history.rows if str(r["order_id"]) == str(j["entry_order_id"])),
                                default=history.first_ms)
            self.enqueue(tgtext.fill(self.eng, sym, j, owned, additional=not first), event_ms=filled_ms)
