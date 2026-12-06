"""The "NOW" card: what Cedric is doing and the steps done so far.

Tool starts and finishes are turned into short, human-readable lines:

    {"type": "now",
     "current": {"label": "Filling First Name", "state": "in_progress"} | null,
     "steps": [{"label": "Opened a new contact", "state": "done"},
               {"label": "First Name: Pushpa", "state": "done"},
               {"label": "Accounts: did you mean Stop & Shop?", "state": "waiting"}]}

While a lesson runs, "lesson" holds its title, "Step 3 of 6: Accounts" and
every step with its state (done / skipped / current / todo).

Starting a new task (opening a page or a new form) clears the steps. A field
filled again replaces its earlier step (corrections). Knowledge lookups only
show as the current action, never as steps. The worker sends each payload to
the room on the text-stream topic "cedric.now".
"""
from __future__ import annotations

import re
from typing import Any

from app.voice.turnlog import parse_tool_result

LOOKUPS = {"list_pages", "get_page_info", "get_field_info", "read_screen"}
DIALOG_TOOLS = {"open_link_dialog", "dialog_search", "dialog_show_more", "choose_in_dialog", "close_dialog",
                "create_in_dialog"}


def _names(names: Any) -> str:
    if isinstance(names, str):
        return names
    names = [str(n) for n in names or []]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def _noun(record_type: str) -> str:
    """'Contact' -> 'contact', 'KnowledgeBaseArticle' -> 'knowledge base article'."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", record_type or "record").lower()


class NowTracker:
    def __init__(self, store: Any):
        self.store = store
        self.steps: list[dict] = []
        self.current: dict | None = None
        self.record_type: str | None = None
        self._pending: dict[str, dict] = {}       # tool name -> args of the running call
        self.dialog_field: str | None = None      # link field whose list is open
        self.sub_type: str | None = None          # record being created inside a dialog
        self.sub_name: str | None = None
        self.lesson: dict | None = None           # lesson view (set_lesson)

    # ---- helpers --------------------------------------------------------------
    def payload(self) -> dict:
        out = {"type": "now", "current": self.current, "steps": list(self.steps)}
        if self.lesson:
            out["lesson"] = self.lesson
        return out

    def set_lesson(self, view: dict | None) -> dict:
        """Lesson progress from the graph: {"header": "Create a contact · Step 3 of 6: Accounts",
        "steps": [{"label", "state": done|skipped|current|todo}], ...} or None."""
        self.lesson = view
        return self.payload()

    def visitor_did(self, phrases: list[str]) -> dict:
        """Steps the visitor did themselves on their turn ("You: filled Last Name")."""
        for p in phrases:
            label = "You: " + p
            if not self.steps or self.steps[-1]["label"] != label:
                self._add(label)
        self.current = None
        return self.payload()

    def _page_label(self, page: str) -> str:
        info = self.store.get_page_info(page) if page else None
        return info["label"] if info else page

    def _field_label(self, field: str) -> str:
        info = self.store.get_field_info(self.record_type, field) if self.record_type else None
        return info["label"] if info else field

    def _column(self, a: dict) -> dict | None:
        from app.agent.rules import resolve_column
        info = self.store.get_field_info(self.record_type, a.get("field", "")) if self.record_type else None
        return resolve_column(info, a.get("column", "")) if info else None

    def _column_label(self, a: dict) -> str:
        col = self._column(a)
        return col["label"] if col else str(a.get("column", ""))

    def _set_field_step(self, field: str, label: str, state: str) -> None:
        self.steps = [s for s in self.steps if s.get("field") != field]
        self.steps.append({"label": label, "state": state, "field": field})

    def _add(self, label: str, state: str = "done") -> None:
        self.steps.append({"label": label, "state": state})

    def _dialog_finished(self, name: str, a: dict, r: dict, ok: bool, refused: bool) -> dict:
        if name == "open_link_dialog":
            label = self._field_label(a.get("field", ""))
            self.dialog_field = a.get("field")
            self._add(f"Opened the {label} list" if ok else f"Couldn't open the {label} list",
                      "done" if ok else "failed")
        elif name == "dialog_search" and ok:
            self._add(f"Searched for {a.get('text', '')}")
        elif name == "choose_in_dialog":
            names = _names(a.get("names"))
            if ok:
                self.steps = [s for s in self.steps if not s["label"].startswith(("Searched for", "Opened the "))]
                self._add(f"Selected {names}")
            elif not refused:
                self._add(f"{names} isn't in the list", "failed")
        elif name == "close_dialog" and ok:
            if self.sub_type:
                self._add(f"Closed the new {_noun(self.sub_type)} without creating it")
                self.sub_type = self.sub_name = None
            else:
                self._add("Closed the list")
        elif name == "create_in_dialog" and ok:
            info = (self.store.get_field_info(self.record_type, self.dialog_field)
                    if self.record_type and self.dialog_field else None)
            target = (info or {}).get("link_to") or "record"
            self.sub_type, self.sub_name = target, None
            self._add(f"Opened a new {_noun(target)}")
        return self.payload()

    # ---- events ---------------------------------------------------------------
    def tool_started(self, name: str, args: dict) -> dict:
        self._pending[name] = args
        a = args or {}
        if name == "start_create":
            resolved = self.store.resolve_page(a.get("record_type", "")) or a.get("record_type")
            self.steps, self.record_type = [], resolved
            label = f"Opening a new {_noun(resolved)}"
        elif name == "open_page":
            self.steps = []
            label = f"Opening {self._page_label(a.get('page') or a.get('record_type', ''))}"
        elif name == "start_edit":
            label = f"Opening {a.get('record', 'the record')} for editing"
        elif name == "reload_page":
            label = "Reloading the page"
        elif name == "add_entry":
            label = f"Adding another {self._field_label(a.get('field', ''))}"
        elif name == "set_entry":
            label = f"Changing {self._field_label(a.get('field', ''))} {a.get('entry', 1)}"
        elif name == "fill_field":
            label = f"Filling {self._field_label(a.get('field', ''))}"
        elif name == "set_link_column":
            label = f"Setting {self._column_label(a)} at {a.get('record', '')}"
        elif name == "open_link_dialog":
            label = f"Opening the {self._field_label(a.get('field', ''))} list"
        elif name == "dialog_search":
            label = f"Searching for {a.get('text', '')}"
        elif name == "dialog_show_more":
            label = "Showing more"
        elif name == "choose_in_dialog":
            label = f"Selecting {_names(a.get('names'))}"
        elif name == "close_dialog":
            label = "Closing the dialog"
        elif name == "create_in_dialog":
            label = "Opening a new record"
        elif name == "clear_field":
            label = f"Clearing {self._field_label(a.get('field', ''))}"
        elif name == "cancel_form":
            label = "Cancelling the form"
        elif name == "read_back":
            label = "Reading the form back to you"
        elif name == "save_record":
            label = "Saving"
        elif name == "verify_record":
            label = "Checking the saved record"
        elif name in LOOKUPS:
            label = "Looking at the screen" if name == "read_screen" else "Looking that up"
        else:
            label = name.replace("_", " ").capitalize()
        self.current = {"label": label, "state": "in_progress"}
        return self.payload()

    def tool_finished(self, name: str, result_text: str) -> dict:
        a = self._pending.pop(name, {}) or {}
        r = parse_tool_result(result_text)
        note = r.get("note") or ""
        refused = "REFUSED" in note
        ok = r.get("ok") is True or (r.get("ok") is None and not refused and name in LOOKUPS | {"read_back"})
        self.current = None
        if "NOT DONE" in note and "Discard the unsaved" in note:
            question = note.split('Ask the user exactly: "', 1)[-1].split('"', 1)[0]
            self._add(f"{question} (waiting for your answer)", "waiting")
            return self.payload()
        if "NOT DONE" in note and "saved right away" in note:
            question = note.split('Ask the user exactly: "', 1)[-1].split('"', 1)[0]
            self._add(f"{question} (waiting for your answer)", "waiting")
            return self.payload()
        if name == "set_link_column":
            col = self._column(a) or {"label": str(a.get("column", "")), "type": "varchar"}
            record = a.get("record", "")
            key = f"{a.get('field')}:{str(record).lower()}:{col['label']}"
            if ok and col["type"] == "bool":
                from app.agent.rules import parse_bool
                on = parse_bool(a.get("value"))
                if str(a.get("column", "")).strip().lower() == "active" and on is not None:
                    on = not on
                label = f"{col['label']} at {record}" if on else f"Not {col['label'].lower()} at {record}"
                self._set_field_step(key, label, "done")
            elif ok:
                self._set_field_step(key, f"{col['label']} at {record}: {a.get('value', '')}", "done")
            elif not refused:
                self._set_field_step(key, f"{col['label']} at {record}: couldn't set it", "failed")
            return self.payload()
        if name in DIALOG_TOOLS:
            return self._dialog_finished(name, a, r, ok, refused)
        if name == "verify_record" and self.sub_type:
            self.steps = [s for s in self.steps if s["label"] != "Saved"]
            if ok:
                self._add(f"Created {_noun(self.sub_type)} {self.sub_name or ''}".rstrip())
            else:
                self._add(f"Saved the {_noun(self.sub_type)}, but couldn't verify it", "failed")
            self.sub_type = self.sub_name = None
            return self.payload()
        if name == "cancel_form" and ok and self.sub_type:
            self._add(f"Closed the new {_noun(self.sub_type)} without creating it")
            self.sub_type = self.sub_name = None
            return self.payload()
        if name == "start_edit":
            if ok:
                self.steps, self.record_type = [], self.store.resolve_page(a.get("record_type", "")) or self.record_type
                self._add(f"Editing {a.get('record', 'the record')}")
            elif refused:
                self._add(f"Can't edit {a.get('record', 'that record')} in this demo", "failed")
            return self.payload()
        if name == "reload_page":
            if ok:
                self.steps = []
                self._add("Reloaded the page")
            return self.payload()
        if name in ("add_entry", "set_entry"):
            field = a.get("field", "")
            label = self._field_label(field)
            if ok and name == "add_entry":
                extra = ", ".join(x for x in (a.get("phone_type"), "primary" if a.get("primary") else None) if x)
                self._add(f"{label}: {a.get('value', '')}" + (f" ({extra})" if extra else ""))
            elif ok:
                extra = ", ".join(x for x in (a.get("phone_type"), "primary" if a.get("primary") else None) if x)
                self._add(f"{label} {a.get('entry', 1)}: {extra}")
            elif not refused:
                self._add(f"{label}: couldn't change it", "failed")
            return self.payload()
        if name == "start_create":
            self._add(f"Opened a new {_noun(self.record_type)}" if ok
                      else f"Couldn't open a new {_noun(self.record_type)}", "done" if ok else "failed")
        elif name == "open_page":
            label = self._page_label(a.get("page") or a.get("record_type", ""))
            self._add(f"Opened {label}" if ok else f"Couldn't open {label}", "done" if ok else "failed")
        elif name == "fill_field":
            field = a.get("field", "")
            label = self._field_label(field)
            if self.sub_type and ok and field == "name":
                self.sub_name = a.get("value")
            if r.get("needs_confirmation"):
                cand = (r["needs_confirmation"].get("candidates") or [""])
                ask = f"did you mean {cand[0]}?" if len(cand) == 1 else "which one did you mean?"
                self._set_field_step(field, f"{label}: {ask}", "waiting")
            elif ok:
                self._set_field_step(field, f"{label}: {a.get('value', '')}", "done")
            elif not refused:
                self._set_field_step(field, f"{label}: couldn't set it", "failed")
        elif name == "clear_field" and ok:
            self._set_field_step(a.get("field", ""), f"{self._field_label(a.get('field', ''))}: cleared", "done")
        elif name == "cancel_form" and ok:
            self._add("Cancelled the form, nothing saved")
        elif name == "read_back":
            if "CONFIRMING" in note:
                self._add("Read back, waiting for your yes", "waiting")
        elif name == "save_record":
            if ok:
                self._add("Saved")
            elif refused:
                pass                       # e.g. no yes yet: nothing happened
            else:
                self._add("Not saved", "failed")
        elif name == "verify_record":
            self.steps = [s for s in self.steps if s["label"] != "Saved"]
            self._add("Saved and verified" if ok else "Saved, but couldn't verify it", "done" if ok else "failed")
        return self.payload()
