"""Run every browser call on one dedicated thread.

Playwright's sync API is bound to the thread that started it, while LangGraph
and LiveKit run code on other threads. All espo.* calls therefore go through a
job queue served by one thread, so the browser session is created and used on
the same thread no matter who calls.

While the CRM video watches the page, the thread "pumps" when it has no job: sync
Playwright only delivers events (route handler calls, dialogs) while the thread is inside
a Playwright call, so idle time is spent in short page waits. A job arriving
meanwhile waits at most one pump interval (~15 ms).
"""
from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from typing import Any, Callable

from app.browser import espo

PUMP_MS = 15
IDLE_WAIT_S = 0.25


class BrowserWorker:
    def __init__(self, headless: bool | None = None):
        self._headless = headless
        self._q: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="browser", daemon=True)
        self._thread.start()

    # ---- public --------------------------------------------------------------
    def call(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        """Run espo.<fn_name>(*args) on the browser thread and return its result."""
        return self.submit(self._resolve(fn_name), *args, **kwargs).result()

    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        fut: Future = Future()
        self._q.put((fn, args, kwargs, fut))
        return fut

    def close(self) -> None:
        try:
            self.submit(espo.close).result(timeout=30)
        finally:
            self._q.put(None)
            self._thread.join(timeout=10)

    # ---- browser thread ------------------------------------------------------
    def _resolve(self, fn_name: str) -> Callable:
        if fn_name == "api_get":
            return lambda *a, **k: espo.session().api_get(*a, **k)
        return getattr(espo, fn_name)

    def _pumping(self) -> bool:
        sess = espo._session
        return bool(sess is not None and sess.screencast_active)

    def _loop(self) -> None:
        while True:
            pumping = self._pumping()
            try:
                item = self._q.get_nowait() if pumping else self._q.get(timeout=IDLE_WAIT_S)
            except queue.Empty:
                if pumping:
                    espo.session().pump(PUMP_MS)
                continue
            if item is None:
                return
            fn, args, kwargs, fut = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                if self._headless is not None:
                    espo.session().headless = self._headless
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:   # noqa: BLE001 - hand every error to the caller
                fut.set_exception(exc)
