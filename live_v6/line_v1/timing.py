"""Per-symbol, bounded latency distributions. Monotonic durations never span process restarts."""
import math


def measure(j):
    times = j["times"]
    result = {}
    for name, a, b in (("queue_ms", "receive_ns", "dequeue_ns"), ("pre_stop_ms", "dequeue_ns", "pre_confirm_ns"),
                       ("submit_ms", "pre_confirm_ns", "send_ns"), ("reply_ms", "send_ns", "reply_ns"),
                       ("protect_ms", "first_seen_ns", "protected_ns")):
        if a in times and b in times and times[a] and times[b] >= times[a] and not j.get("restarted"):
            result[name] = (times[b]-times[a])/1e6
    if times.get("receive_ms") and times.get("clock_offset_ms") is not None:
        result["exchange_to_receive_ms"] = times["receive_ms"]+times["clock_offset_ms"]-times["trade_ms"]
    return result


def summary(samples):
    out = {}
    for name in {k for row in samples for k in row}:
        values = sorted(row[name] for row in samples if name in row)
        out[name] = {f"p{p}": values[math.ceil(len(values)*p/100)-1] for p in (50,95,99)}
        out[name].update(max=max(values), count=len(values))
    return out
