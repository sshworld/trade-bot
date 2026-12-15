"""Telegram lifecycle of a V setup. Order and strategy state are read-only to this observer."""
import logging
from functools import wraps

from . import tgtext

log = logging.getLogger("live_v6.v_notice")
TERMINAL = {"quote_withdrawn", "quote_expired", "out_of_range", "first_touch", "daily_halt", "peak_dd"}
TEMPORARY = {"crossing", "data_not_ready", "no_current_price", "bar_gap", "history_warmup", "atr_warmup", "no_filters"}
HALF_HOUR_MS = 30 * 60_000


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
        self.outbox = []

    @observe_event
    def flush(self):
        """The engine has saved the notice keys. A restart during delivery cannot repeat the notice."""
        pending, self.outbox = self.outbox, []
        for message in pending:
            self.eng.notify(message, silent=True)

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
    def minute(self, minute, checks):
        # Engine saves the committed minute as usual. No writes per symbol or per crossing observation.
        self.signals = {n["sym"]: dict(n, minute=minute) for n in checks if n["comp"] == "V"}
        for sym, n in self.signals.items():
            if n.get("confirmed") is None or not n.get("side"):
                continue
            rec = self._setup(sym, n["confirmed"], n["side"], minute)
            if n["why"] != "crossing":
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
                self.outbox.append(tgtext.crossing(n))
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
            elif note.get("why") == "out_of_range":
                self._ended(rec, "out_of_range")
            elif rec["confirmed"] <= self.eng.meta.get("v_filled", {}).get(sym, -1):
                self._ended(rec, "first_touch")
            elif not note.get("signal") and note.get("why") not in TEMPORARY:
                self._ended(rec, "quote_withdrawn")

    @observe_event
    def skipped(self, sym, reason, minute):
        note = self.signals.get(sym)
        if note and note["minute"] == minute:
            note["why"] = reason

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
            self.outbox.append(tgtext.placed(self.eng, it))
        self.eng.save()  # first acknowledged order or genuine re-placement only

    @observe_event
    def withdrawing(self, it, reason, replacement):
        rec = self._order_setup(it)
        note = self.signals.get(it["sym"], {})
        if reason == "quote_changed" and replacement:
            confirmed = replacement["fixed"]["v_quote"]["info"]["confirmed"]
            if confirmed != rec["confirmed"]:
                reason = "quote_withdrawn"
        elif reason == "quote_withdrawn" and note.get("minute") == self.eng.now_ms() // 60_000:
            why = note.get("why")
            if note.get("confirmed") in (None, rec["confirmed"]) and (why in TEMPORARY or why == "out_of_range"):
                reason = why
        rec["cancel"] = [it["cid"], reason]  # the engine can subsequently classify a halt as entry_disabled

    @observe_event
    def unfilled(self, it, reason):
        rec = self._order_setup(it)
        if rec.get("finished_cid") == it["cid"]:
            return  # retry after a delayed pre-arm cleanup
        rec["finished_cid"] = it["cid"]
        cancel = rec.pop("cancel", None)
        if cancel and cancel[0] == it["cid"]:
            reason = cancel[1]
        if reason == "entry_disabled":
            if self.eng.meta.get("daily_halt"):
                reason = "daily_halt"
            elif self.eng.meta.get("peak_dd"):
                reason = "peak_dd"
        if reason in TERMINAL:
            self._ended(rec, reason)
        elif reason in TEMPORARY or reason == "quote_changed":
            rec["between_orders"] = rec.get("state") in ("open", "muted")
        elif reason in ("restart", "shutdown"):
            rec.pop("between_orders", None)

    def _ended(self, rec, reason):
        rec.pop("between_orders", None)
        state = rec.get("state")
        if state == "open":
            rec["withdrawn_ms"] = self.eng.now_ms()
            self.outbox.append(tgtext.withdrawn(rec, reason))
        elif state == "muted":
            log.info("V repeat withdrawal notice suppressed: %s %s", rec["sym"], rec["confirmed"])
        rec["state"] = "ended"

    @observe_event
    def filled(self, it):
        rec = self._order_setup(it)
        rec["state"] = "filled"
        rec.pop("between_orders", None)
        rec.pop("cancel", None)
