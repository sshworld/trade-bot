"""Resume LINE coroutines on the engine thread. Only blocking calls run in a pool."""
import logging
import queue
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

log = logging.getLogger("live_v6.line")


@dataclass
class Call:
    fn: object
    args: tuple
    cid: str = ""

    def __await__(self):
        return (yield self)


@dataclass
class Completion:
    key: tuple
    cid: str
    future: object


@dataclass
class RateNotice:
    status: int
    seconds: float


class Dispatch:
    def __init__(self, *, immediate=False):
        self.tasks = {}
        self.follow = {}
        self.immediate = immediate
        self.io = None if immediate else ThreadPoolExecutor(8, "line-order")
        self.safety = None if immediate else ThreadPoolExecutor(8, "line-safety")
        self.history = None if immediate else ThreadPoolExecutor(1, "line-history")
        self.queue = queue.Queue()

    def run(self, key, factory, *, again=False):
        if key in self.tasks:
            if again:
                self.follow[key] = factory
            return
        self.tasks[key] = factory()
        self.step(key)

    def step(self, key, value=None, error=None):
        task = self.tasks[key]
        while True:
            try:
                op = task.throw(error) if error is not None else task.send(value)
            except StopIteration:
                break
            except Exception:
                log.exception("LINE %s", key)
                break
            if self.immediate:
                try:
                    value, error = op.fn(*op.args), None
                except Exception as exc:
                    value, error = None, exc
            else:
                pool = self.history if key[0] == "history" else self.io
                if key[0] in ("first_sl", "stop", "flatten"):
                    pool = self.safety
                future = pool.submit(op.fn, *op.args)
                future.add_done_callback(lambda f, cid=op.cid: self.queue.put(Completion(key, cid, f)))
                return
        del self.tasks[key]
        follow = self.follow.pop(key, None)
        if follow:
            self.run(key, follow)

    def complete(self, event):
        try:
            result = event.future.result()
        except Exception as error:
            self.step(event.key, error=error)
        else:
            self.step(event.key, result)

    def close(self):
        for pool in (self.history, self.io, self.safety):
            if pool:
                pool.shutdown(wait=True, cancel_futures=True)
        for task in self.tasks.values():
            task.close()


class EventQueue(queue.Queue):
    """FIFO within each priority. Order events wake the loop ahead of a market backlog."""
    def __init__(self, meter=None):
        from collections import deque
        self.urgent = deque()
        self.priority = True
        self.meter = meter
        super().__init__()

    def _qsize(self):
        return len(self.urgent) + len(self.queue)

    def _put(self, item):
        from ..events import AccountUpdate, OrderUpdate, StreamStatus
        urgent = (isinstance(item, (AccountUpdate, OrderUpdate, StreamStatus, RateNotice))
                  or isinstance(item, Completion) and item.key[0] != "history")
        (self.urgent if self.priority and urgent else self.queue).append((time.monotonic(), item))

    def restore_fifo(self):
        with self.mutex:
            self.priority = False
            pending = sorted((*self.queue, *self.urgent), key=lambda row: row[0])
            self.queue.clear()
            self.queue.extend(pending)
            self.urgent.clear()

    def _get(self):
        length = self._qsize()
        stamp, item = (self.urgent if self.urgent else self.queue).popleft()
        if self.meter:
            self.meter.record_wait(time.monotonic()-stamp, length)
        return item
