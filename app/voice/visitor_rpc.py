"""LiveKit RPC handlers for the visitor's turn (page -> agent).

  cedric.input  {"type": "click", "x", "y"} | {"type": "scroll", "x", "y", "dx", "dy"}
                | {"type": "key", "key", "modifiers"}   (viewport pixels, 1280x800)
                -> {"ok", "message"?}   message: "That action is disabled in this demo." etc.
  cedric.turn   {"turn": "visitor" | "cedric"}  (the page's turn button)
                -> {"ok", "turn"}

Each input is validated, rate-limited and then performed on the browser thread
(the page guard blocks disabled actions there). Once the visitor pauses (1 s
after a click or scroll, 2.5 s after typing), the screen is read and compared
with the last one (`VisitorControl.observe`). When that completes a practice
step, or the visitor hands the turn back, the turn returns to Cedric and he is
told what happened through an "[App event]" message.

Typed characters are never logged; only the event type and outcome are.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from app.agent.control import APP_EVENT, VisitorControl, event_phrases
from app.browser.visitor import TOO_FAST_MESSAGE, validate_event

IDLE_AFTER_CLICK_S = 1.0
IDLE_AFTER_KEY_S = 2.5
NOT_YOUR_TURN = "It's Cedric's turn. Press \"Your turn\" to take over."


def practice_done_event(task: str | None) -> str:
    return (APP_EVENT + f"The visitor did it themselves: {task or 'the step'}. It's your turn again: "
            "say well done in a few words and continue the lesson.")


def handed_back_event(task: str | None, what: str) -> str:
    did = f"What they did: {what}." if what else "They didn't change anything."
    if task:
        return (APP_EVENT + f"The visitor handed the turn back before finishing: {task}. {did} "
                "It's your turn again; offer to do it or help.")
    return APP_EVENT + f"The visitor handed the turn back. {did} It's your turn again."


class VisitorRpc:
    def __init__(self, control: VisitorControl, browser: Any, *,
                 reply: Callable[[str], Awaitable[None] | None],
                 log: Callable[..., None] = lambda kind, **f: None,
                 on_visitor_steps: Callable[[list[str]], None] | None = None,
                 idle_click_s: float = IDLE_AFTER_CLICK_S, idle_key_s: float = IDLE_AFTER_KEY_S):
        self.control, self.browser = control, browser
        self.reply, self.log, self.on_visitor_steps = reply, log, on_visitor_steps
        self.idle_click_s, self.idle_key_s = idle_click_s, idle_key_s
        self._observe_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()          # one input at a time, in order

    # ---- RPC entry points ------------------------------------------------------
    async def handle_input(self, payload: str) -> str:
        try:
            raw = json.loads(payload)
        except (ValueError, TypeError):
            return json.dumps({"ok": False, "error": "bad payload"})
        c = self.control
        if not c.visitor_turn:
            return json.dumps({"ok": False, "message": NOT_YOUR_TURN, "turn": c.turn})
        ev, why = validate_event(raw, c.viewport)
        if ev is None:
            self.log("visitor_input_refused", reason=why)
            return json.dumps({"ok": False, "error": why})
        if not c.allow(ev["type"]):
            self.log("visitor_input_limited", type=ev["type"])
            return json.dumps({"ok": False, "message": TOO_FAST_MESSAGE, "limited": True})
        async with self._lock:
            if not c.visitor_turn:
                return json.dumps({"ok": False, "message": NOT_YOUR_TURN, "turn": c.turn})
            r = await asyncio.to_thread(self.browser.call, "visitor_input", ev, list(c.allowed_ids))
        c.record_input(ev, r)
        self.log("visitor_input", type=ev["type"], ok=r.get("ok"), blocked=r.get("blocked"),
                 did=r.get("did") if ev["type"] != "key" else "key")
        self._schedule_observe(self.idle_key_s if ev["type"] == "key" else self.idle_click_s)
        out: dict = {"ok": bool(r.get("ok"))}
        if r.get("message"):
            out["message"] = r["message"]
        return json.dumps(out)

    async def handle_turn(self, payload: str) -> str:
        try:
            want = (json.loads(payload) or {}).get("turn")
        except (ValueError, TypeError, AttributeError):
            want = None
        if want not in ("visitor", "cedric"):
            return json.dumps({"ok": False, "error": "turn must be visitor or cedric"})
        if want == "visitor" and not getattr(self.control, "available", True):
            return json.dumps({"ok": False, "error": "the CRM view is not available", "turn": self.control.turn})
        if want == "visitor" and not self.control.visitor_turn:
            await asyncio.to_thread(self.control.give, None, None)
            self.log("turn", turn="visitor", by="visitor")
        elif want == "cedric" and self.control.visitor_turn:
            await self.finish("handed_back")
        return json.dumps({"ok": True, "turn": self.control.turn})

    # ---- watching the page -------------------------------------------------------
    def _schedule_observe(self, delay: float) -> None:
        if self._observe_task and not self._observe_task.done():
            self._observe_task.cancel()
        self._observe_task = asyncio.create_task(self._observe_after(delay))

    async def _observe_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self.observe()

    async def observe(self) -> None:
        if not self.control.visitor_turn:
            return
        async with self._lock:
            r = await asyncio.to_thread(self.browser.call, "read_screen")
        events, done = self.control.observe(r.get("screen") or {})
        if events:
            phrases = event_phrases(events, self.control.label)
            self.log("visitor_observed", events=[{k: e.get(k) for k in ("tool", "record_type", "field", "column")}
                                                for e in events])
            if self.on_visitor_steps and phrases:
                self.on_visitor_steps(phrases)
        if done:
            await self.finish("practice_done")

    async def finish(self, reason: str) -> None:
        """Back to Cedric, and tell him what happened."""
        if self._observe_task and not self._observe_task.done() and self._observe_task is not asyncio.current_task():
            self._observe_task.cancel()
        if not self.control.visitor_turn:
            return
        what_before = self.control.summary()
        async with self._lock:
            r = await asyncio.to_thread(self.control.take)
        what = self.control.summary() or what_before
        done = reason == "practice_done" or r.get("practice_done")
        text = practice_done_event(r.get("task")) if done else handed_back_event(r.get("task"), what)
        self.log("turn", turn="cedric", reason="practice_done" if done else reason)
        res = self.reply(text)
        if asyncio.iscoroutine(res):
            await res
