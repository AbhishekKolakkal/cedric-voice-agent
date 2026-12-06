"""Taking turns in the CRM: Cedric's turn or the visitor's turn.

`VisitorControl` is shared by the voice worker (which receives the visitor's
clicks, scrolls and keys over LiveKit RPC) and the agent graph (which must not
act in the browser while it is the visitor's turn, and keeps its draft in step
with what the visitor did).

After the visitor pauses, the worker reads the screen and calls `observe`.
`derive_events` turns the difference between two screens into the same events
the lessons use for Cedric's own actions ({"tool", "record_type", "field",
"column"}), e.g. a create form appearing is "start_create", a changed Last Name
is "fill_field lastName", a create form turning into the record's page is a
save ("save_record" + "verify_record"). A practice step is done when one of
those events matches the step's done_when.

The graph takes the accumulated changes with `drain` at the start of its next
run (gate): screen, events and records the visitor saved.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable

from app.browser.visitor import InputLimits
from app.knowledge import lessons as lessons_mod

APP_EVENT = "[App event, not from the user] "
MAX_PENDING = 200
_VIEW = re.compile(r"^([A-Z][A-Za-z0-9]*)/view/([A-Za-z0-9]+)$")


def _empty(v: Any) -> bool:
    return v in (None, "", [], {})


def _form_key(form: dict | None) -> tuple | None:
    return (form["record_type"], form.get("mode"), form.get("record_id")) if form else None


def _route_type(page: str) -> str | None:
    m = re.match(r"^([A-Z][A-Za-z0-9]*)", page or "")
    return m.group(1) if m else None


def _record_name(values: dict) -> str:
    name = " ".join(str(values.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
    return name or str(values.get("name") or "").strip()


def _is_save_click(click: dict | None) -> bool:
    if not click:
        return False
    return (click.get("name") == "save" or (click.get("label") or "").strip().lower() in ("save", "create")) \
        and click.get("tag") in ("button", "a")


def derive_events(prev: dict | None, cur: dict, *, last_click: dict | None = None,
                  ignore_new: Callable[[str], set] | None = None) -> tuple[list[dict], dict | None]:
    """What the visitor did between two screens -> (events, saved record or None).

    ignore_new(record_type) names fields whose value a brand-new create form
    shows by itself (defaults such as Assigned User), so they don't count as
    filled by the visitor.
    """
    prev = prev or {}
    events: list[dict] = []
    saved = None
    pf, cf = prev.get("form"), cur.get("form")
    page, prev_page = cur.get("page") or "", prev.get("page") or ""
    rtype = (cf or {}).get("record_type")

    if cf and _form_key(cf) != _form_key(pf):
        events.append({"tool": "start_create" if cf.get("mode") == "create" else "start_edit",
                       "record_type": rtype, "field": None})
        # a form that just opened: values the visitor typed before we looked count,
        # defaults don't
        skip = ignore_new(rtype) if (ignore_new and cf.get("mode") == "create") else set()
        before_vals: dict = {k: v for k, v in (cur.get("values") or {}).items() if k in skip} \
            if cf.get("mode") == "create" else dict(cur.get("values") or {})
        before_entries: dict = {} if cf.get("mode") == "create" else dict(cur.get("entries") or {})
        before_cols: dict = {} if cf.get("mode") == "create" else dict(cur.get("link_columns") or {})
    elif cf:
        before_vals = dict(prev.get("values") or {})
        before_entries = dict(prev.get("entries") or {})
        before_cols = dict(prev.get("link_columns") or {})
    else:
        before_vals, before_entries, before_cols = {}, {}, {}

    if cf:
        vals = cur.get("values") or {}
        for name in sorted(set(vals) | set(before_vals)):
            a, b = before_vals.get(name), vals.get(name)
            if a == b or (_empty(a) and _empty(b)):
                continue
            events.append({"tool": "clear_field" if _empty(b) else "fill_field", "record_type": rtype, "field": name})
        entries = cur.get("entries") or {}
        for name, items in entries.items():
            if len(items or []) > max(1, len(before_entries.get(name) or [])):
                events.append({"tool": "add_entry", "record_type": rtype, "field": name})
        cols = cur.get("link_columns") or {}
        for name, links in cols.items():
            old = {x.get("id"): x for x in before_cols.get(name) or []}
            for link in links or []:
                o = old.get(link.get("id"))
                if o is None:
                    continue                 # newly linked: the field's value change covers it
                for col in ("role", "isInactive"):
                    if col in link and link.get(col) != o.get(col) and not (_empty(link.get(col)) and _empty(o.get(col))):
                        events.append({"tool": "set_link_column", "record_type": rtype, "field": name, "column": col})
        dlg, pdlg = cur.get("dialog") or {}, prev.get("dialog") or {}
        if dlg.get("kind") == "select" and pdlg.get("kind") != "select":
            events.append({"tool": "open_link_dialog", "record_type": rtype, "field": None,
                           "title": dlg.get("title")})

    if pf and not cf:
        m = _VIEW.match(page)
        if m and m.group(1) == pf["record_type"]:
            new = pf.get("mode") == "create"
            same = pf.get("record_id") == m.group(2)
            if (new and not same) or (same and _is_save_click(last_click)):
                name = _record_name(prev.get("values") or {}) or m.group(2)
                saved = {"type": m.group(1), "id": m.group(2), "name": name, "new": new}
                events.append({"tool": "save_record", "record_type": m.group(1), "field": None})
                events.append({"tool": "verify_record", "record_type": m.group(1), "field": None})
    if not cf and not saved and page != prev_page and _route_type(page):
        events.append({"tool": "open_page", "record_type": _route_type(page), "field": None})
    return events, saved


def describe_events(events: list[dict], label: Callable[[str | None, str], str] | None = None) -> str:
    """'opened a new Contact form, filled Last Name, saved the Contact' (for Cedric)."""
    return ", ".join(event_phrases(events, label))


def event_phrases(events: list[dict], label: Callable[[str | None, str], str] | None = None) -> list[str]:
    label = label or (lambda t, f: f)
    words = []
    for e in events:
        t, f = e.get("record_type"), e.get("field")
        what = {
            "start_create": f"opened a new {t} form", "start_edit": f"opened {t} for editing",
            "fill_field": f"filled {label(t, f or '')}", "clear_field": f"emptied {label(t, f or '')}",
            "add_entry": f"added another {label(t, f or '')}",
            "set_link_column": f"changed {e.get('column')} on {label(t, f or '')}",
            "open_link_dialog": f"opened the list {e.get('title') or ''}".rstrip(),
            "save_record": f"saved the {t}", "open_page": f"opened {t}",
        }.get(e["tool"])
        if what and (not words or words[-1] != what):
            words.append(what)
    return words


class VisitorControl:
    """Whose turn it is, plus what the visitor did since the graph last looked.

    Thread-safe: the worker's event loop, the browser thread and the graph's
    thread all use it. `worker` is the BrowserWorker (turn switches set the
    page guard on the browser thread).
    """

    def __init__(self, worker: Any = None, store: Any = None, viewport: dict | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.worker, self.store = worker, store
        self.viewport = viewport or {"width": 1280, "height": 800}
        self.clock = clock
        self._lock = threading.RLock()
        self.turn = "cedric"
        self.available = True                    # False while the CRM video isn't live
        self.task: str | None = None
        self.practice: dict | None = None        # {"lesson", "step", "done_when"}
        self.practice_done = False
        self.allowed_ids: list[str] = []
        self.screen: dict | None = None          # the last screen seen
        self.last_click: dict | None = None
        self.actions = 0
        self.limits = InputLimits(clock)
        self._pending: list[dict] = []
        self._saved: list[dict] = []
        self._dirty = False
        self.turn_events: list[dict] = []        # everything the visitor did this turn
        self.on_change: Callable[[dict], None] | None = None

    # ---- state -------------------------------------------------------------
    @property
    def visitor_turn(self) -> bool:
        return self.turn == "visitor"

    def payload(self) -> dict:
        return {"type": "turn", "turn": self.turn, "task": self.task, "viewport": self.viewport,
                "available": self.available}

    def set_available(self, on: bool) -> None:
        """The video went live (True) or is gone (False). Taking the turn back is the caller's job."""
        with self._lock:
            if self.available == on:
                return
            self.available = on
        self._changed()

    def set_allowed(self, ids: list[str]) -> None:
        with self._lock:
            for i in ids:
                if i not in self.allowed_ids:
                    self.allowed_ids.append(i)

    def _changed(self) -> None:
        if self.on_change:
            self.on_change(self.payload())

    def _ignore_new(self, record_type: str) -> set:
        if not self.store:
            return set()
        try:
            fields = self.store.get_fields(record_type)
        except KeyError:
            return set()
        return {f["name"] for f in fields if f.get("default") not in (None, "", []) or f.get("default_dynamic")}

    # ---- turns ---------------------------------------------------------------
    def give(self, task: str | None = None, practice: dict | None = None) -> dict:
        """Hand the CRM to the visitor. Returns the browser result (with a screen)."""
        r = self.worker.call("visitor_mode", True, list(self.allowed_ids)) if self.worker else {"ok": True}
        with self._lock:
            self.turn, self.task, self.practice = "visitor", task, practice
            self.practice_done = False
            self.actions, self.last_click = 0, None
            self.turn_events = []
            self.limits = InputLimits(self.clock)
            if r.get("screen"):
                self.screen = r["screen"]          # the baseline the visitor starts from
        self._changed()
        return r

    def take(self) -> dict:
        """Back to Cedric. Reads the final screen first so nothing the visitor did is missed."""
        r = self.worker.call("visitor_mode", False, []) if self.worker else {"ok": True}
        if r.get("screen"):
            self.observe(r["screen"])
        with self._lock:
            r = {**r, "practice_done": self.practice_done, "task": self.task}
            self.turn, self.task, self.practice = "cedric", None, None
        self._changed()
        return r

    def label(self, record_type: str | None, field: str) -> str:
        info = self.store.get_field_info(record_type, field) if (self.store and record_type and field) else None
        return (info or {}).get("label") or field

    def summary(self) -> str:
        """What the visitor did this turn, in words."""
        with self._lock:
            return describe_events(self.turn_events, self.label)

    # ---- visitor input ---------------------------------------------------------
    def allow(self, kind: str) -> bool:
        with self._lock:
            return self.limits.allow(kind)

    def record_input(self, ev: dict, result: dict) -> None:
        with self._lock:
            self.actions += 1
            if ev.get("type") == "click" and result.get("ok"):
                self.last_click = result.get("target")

    def observe(self, screen: dict) -> tuple[list[dict], bool]:
        """A screen read after the visitor paused -> (new events, practice just done)."""
        with self._lock:
            events, saved = derive_events(self.screen, screen, last_click=self.last_click,
                                          ignore_new=self._ignore_new)
            self.screen = screen
            self._dirty = True
            if saved:
                self._saved.append(saved)
                if saved["new"] and saved["id"] not in self.allowed_ids:
                    self.allowed_ids.append(saved["id"])
                self.last_click = None
            self._pending = (self._pending + events)[-MAX_PENDING:]
            self.turn_events = (self.turn_events + events)[-MAX_PENDING:]
            done_now = False
            if self.practice and not self.practice_done and any(
                    lessons_mod.matches(c, e) for c in self.practice.get("done_when") or [] for e in events):
                self.practice_done = done_now = True
            return events, done_now

    def drain(self) -> dict | None:
        """What changed since the graph last looked: {screen, events, saved} or None."""
        with self._lock:
            if not self._dirty:
                return None
            out = {"screen": self.screen, "events": self._pending, "saved": self._saved}
            self._pending, self._saved, self._dirty = [], [], False
            return out
