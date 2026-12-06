"""LangGraph agent: gate -> agent <-> tools -> finalize.

  gate      runs once per user message. In phase "confirming" it checks the
            message in code: a clear yes sets user_confirmed; anything else
            clears it and returns to "collecting". Outside "confirming",
            user_confirmed is always cleared.
  agent     the LLM with tools; sees the fixed prompt plus a state note.
  tools     runs tool calls one by one on the browser thread (execute_tool),
            applying their state updates in order.
  finalize  before a reply reaches the user: if a record was saved but not
            verified, or the reply claims "saved" when it isn't, the agent is
            sent back with an automatic check (at most twice); after that the
            reply is replaced by a fixed, honest message.
"""
from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.config import get_stream_writer
from langgraph.graph.message import add_messages

from app.agent import rules
from app.agent.control import APP_EVENT
from app.agent.prompt import state_note, static_prompt
from app.agent.tools import (TOOLS, ToolContext, dialog_snapshot, execute_tool, form_snapshot, lesson_view,
                             tool_succeeded, visitor_sync)
from app.knowledge import lessons as lessons_mod

Phase = Literal["collecting", "confirming", "saving", "saved"]
MAX_NUDGES = 2
CHECK_PREFIX = "[Automatic check by the app, not from the user] "


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    draft: dict[str, dict]          # field -> {"value", "status"}
    phase: Phase
    last_field: str | None
    current_page: str | None
    pending_save: bool
    user_confirmed: bool
    # extra bookkeeping
    record_type: str | None
    saved_id: str | None
    duplicate_warning: bool
    verify_failed: bool
    nudges: int
    reply_override: str | None
    events: Annotated[list[str], operator.add]   # rule decisions, for the log
    turn_fills: dict[str, Any]      # fields filled successfully in the current turn
    correction: dict | None         # bare correction decided by the gate for this turn
    interrupted: bool               # input flag: the user interrupted since the last run
    awaiting_answer: str | None     # yes/no question Cedric ended his last reply with
    spelled: list[dict]             # names the user spelled in this message, decoded
    turn_spelled: list[dict]        # spelled values filled this turn -> letter read-back
    spoken_suffix: str | None       # text the app spoke after the model's reply
    form: dict | None               # the open form on screen {record_type, mode, record_id}
    form_values: dict               # its values as last read from the screen
    form_entries: dict              # its email/phone entries as last read
    entries_dirty: bool             # entries added/changed since the form opened
    entries_expected: dict          # entries at read-back, checked by verify_record
    editing: dict | None            # session record being edited {id, name}
    session_records: list[dict]     # records saved + verified in this session
    pending_discard: dict | None    # navigation held because the form has unsaved changes
    discard_ok: str | None          # the discard question the user said a clear yes to
    asked_discard: str | None       # a discard question Cedric asked in his last reply
    turn_succeeded: list[str]       # tools that succeeded in the current turn
    dialog: dict | None             # the open modal dialog as last read (screen.dialog)
    dialog_field: str | None        # link field whose list dialog is open
    sub_form: dict | None           # record created inside a dialog {type, field, parent_type}
    parent_state: dict | None       # the parent form's draft/phase, restored after the sub form
    form_link_columns: dict         # per-link values on the open form (title / inactive per account)
    link_columns_expected: dict     # those values at read-back, checked by verify_record
    columns_hinted: list[str]       # fields whose per-link options Cedric was told to mention
    mode: str                       # "tutorial" (explain each lesson step) or "quick"
    lesson: dict | None             # lesson progress {id, done, skipped, status}
    paused_lesson: dict | None      # a lesson left for something else, to offer again later
    lesson_offer: str | None        # lesson Cedric proposed in his last words (a yes starts it)
    lesson_aside: str | None        # this turn: "question" / "interrupted" while a lesson runs
    lesson_finished: str | None     # this turn: the lesson finished (recap is added in code)


FIRST_LESSON = "create_contact"     # the lesson the greeting proposes

INITIAL_STATE: dict[str, Any] = {
    "draft": {}, "phase": "collecting", "last_field": None, "current_page": None,
    "pending_save": False, "user_confirmed": False, "record_type": None, "saved_id": None,
    "duplicate_warning": False, "verify_failed": False, "nudges": 0, "reply_override": None,
    "turn_fills": {}, "correction": None, "interrupted": False, "awaiting_answer": None,
    "spelled": [], "turn_spelled": [], "spoken_suffix": None,
    "form": None, "form_values": {}, "form_entries": {}, "entries_dirty": False, "entries_expected": {},
    "editing": None, "session_records": [], "pending_discard": None, "discard_ok": None, "turn_succeeded": [],
    "asked_discard": None, "dialog": None, "dialog_field": None, "sub_form": None, "parent_state": None,
    "form_link_columns": {}, "link_columns_expected": {}, "columns_hinted": [],
    "mode": "tutorial", "lesson": None, "paused_lesson": None, "lesson_offer": FIRST_LESSON,
    "lesson_aside": None, "lesson_finished": None,
}


def message_text(msg: AnyMessage) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def user_text(msg: AnyMessage) -> str:
    """What the user typed: the first text block (later blocks are app notes)."""
    content = msg.content
    if isinstance(content, str):
        return content
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text":
            return b.get("text", "")
    return ""


def _last_user_text(messages: list[AnyMessage]) -> str:
    for m in reversed(messages):
        if isinstance(m, HumanMessage) and not user_text(m).startswith(CHECK_PREFIX):
            return user_text(m)
    return ""


def build_graph(llm: BaseChatModel, ctx: ToolContext):
    system_fixed = static_prompt(ctx.store, ctx.lessons)
    llm_tools = llm.bind_tools(TOOLS)

    def _turn_note() -> dict | None:
        c = ctx.control
        if c is None or not (getattr(c, "available", True) or c.visitor_turn):
            return None
        return {"turn": c.turn, "task": c.task, "practice": bool(c.practice)}

    def _sync_visitor(state: AgentState) -> tuple[dict, list[str], list[dict]]:
        """Apply what the visitor did in the CRM since the last run (their turn).
        Returns (state updates, log events, the visitor's actions for the lesson)."""
        if ctx.control is None:
            return {}, [], []
        sync = ctx.control.drain()
        if not sync:
            return {}, [], []
        upd, events = visitor_sync(dict(state), sync, ctx)
        ctx.control.set_allowed([r["id"] for r in upd.get("session_records", state.get("session_records")) or []])
        return upd, events, list(sync.get("events") or [])

    def _visitor_lesson(state: dict, upd: dict, actions: list[dict]) -> list[str]:
        """Check lesson steps off for the visitor's actions, like for Cedric's."""
        events: list[str] = []
        for ev in actions:
            current = {**state, **upd}
            lupd, lev = _track_lesson(ev["tool"], {}, current, dict(current), event=ev)
            upd.update(lupd)
            events += [f"visitor: {e}" for e in lev]
        return events

    def gate(state: AgentState) -> dict:
        synced, sync_events, visitor_actions = _sync_visitor(state)
        state = {**state, **synced}               # type: ignore[assignment]
        upd: dict[str, Any] = {**synced, "nudges": 0, "reply_override": None, "turn_fills": {},
                               "correction": None, "interrupted": False, "awaiting_answer": None,
                               "turn_spelled": [], "spoken_suffix": None, "turn_succeeded": [],
                               "pending_discard": None, "discard_ok": None}
        text = _last_user_text(state["messages"])
        events: list[str] = list(sync_events)
        # "[App event] the visitor finished their turn": not words from the user,
        # so it confirms, accepts or corrects nothing.
        app_event = text.startswith(APP_EVENT)
        if app_event:
            text = ""
        # "Discard the unsaved contact and go to Accounts?" - asked by a held tool
        # call, or by Cedric in his last reply. Only a clear yes (and no
        # interruption) lets exactly that navigation go ahead.
        question = (state.get("pending_discard") or {}).get("question") or state.get("asked_discard")
        upd["asked_discard"] = None
        if question:
            if rules.is_clear_yes(text) and not state.get("interrupted"):
                upd["discard_ok"] = question
                events.append(f"gate: {text!r} is a clear yes to {question!r} -> discard allowed")
            else:
                events.append(f"gate: {text!r} is not a clear yes to {question!r} -> form kept")
        if state.get("interrupted"):
            # An interruption always cancels a pending confirmation, even if the
            # interrupting words are "yes".
            upd.update(user_confirmed=False, pending_save=False, duplicate_warning=False)
            if state.get("phase") == "confirming":
                upd["phase"] = "collecting"
            events.append("gate: user interrupted -> confirmation cleared")
        elif state.get("phase") == "confirming" and app_event:
            upd["user_confirmed"] = False
        elif state.get("phase") == "confirming":
            if rules.is_clear_yes(text):
                upd["user_confirmed"] = True
                events.append(f"gate: {text!r} is a clear yes -> user_confirmed=true")
            else:
                upd.update(user_confirmed=False, phase="collecting", pending_save=False,
                           duplicate_warning=False)
                events.append(f"gate: {text!r} is not a clear yes -> collecting, confirmation cleared")
        else:
            upd["user_confirmed"] = False

        events += _gate_lesson(state, text, upd)
        events += _visitor_lesson(state, upd, visitor_actions)

        spelled = rules.decode_spelled(text)
        upd["spelled"] = [{**s, "readback": rules.letters_readback(s["value"])} for s in spelled]
        if spelled:
            events.append("gate: spelled " + ", ".join(f"{s['raw']!r} -> {s['value']!r}" for s in spelled))

        correction = _decide_correction(state, text)
        if correction:
            upd["correction"] = correction
            events.append(f"gate: bare correction {correction['value']!r} -> "
                          + (correction["field"] or f"unclear between {correction['candidates']}, ask"))
        upd["events"] = events
        # The system prompt must never change (thinking blocks are bound to it), so
        # the per-turn state note rides on the newest user message instead. That
        # message has not been sent to the model yet, so replacing it (same id)
        # does not edit anything the model has already seen.
        last = state["messages"][-1]
        if isinstance(last, HumanMessage) and isinstance(last.content, str):
            merged = {**state, **upd}
            note = state_note({**merged, "turn_fills": {}, "previous_readback": state.get("spoken_suffix"),
                               "_lessons": ctx.lessons, "_turn": _turn_note(),
                               "_offered": None if merged.get("lesson") else state.get("lesson_offer"),
                               "form_snapshot": form_snapshot(ctx.store, merged),
                               "dialog_snapshot": dialog_snapshot(merged)})
            upd["messages"] = [HumanMessage(id=last.id, content=[
                {"type": "text", "text": last.content},
                {"type": "text", "text": "[App note, not from the user] " + note},
            ])]
        return upd

    def _publish_lesson(progress: dict | None) -> None:
        if ctx.on_lesson:
            ctx.on_lesson(lesson_view(ctx, progress))

    def _gate_lesson(state: AgentState, text: str, upd: dict) -> list[str]:
        """Mode switches, an accepted lesson offer, and asides during a lesson."""
        events = []
        upd.update(lesson_offer=None, lesson_aside=None, lesson_finished=None)
        mode = state.get("mode") or "tutorial"
        wanted = rules.mode_request(text)
        if wanted and wanted != mode:
            upd["mode"] = mode = wanted
            events.append(f"gate: mode -> {wanted}")
        progress = state.get("lesson")
        if progress and progress.get("status") == "finished":
            upd["lesson"] = progress = None          # its recap was given last turn
        offer = state.get("lesson_offer")
        if offer and offer in ctx.lessons and not state.get("interrupted") and not wanted \
                and rules.accepts_offer(text) and state.get("phase") != "confirming":
            lesson = ctx.lessons[offer]
            need = lesson.get("needs_session_record")
            if not need or any(r["type"] == need for r in state.get("session_records") or []):
                if progress and progress.get("status") == "active":
                    upd["paused_lesson"] = {**progress, "status": "paused"}
                progress = lessons_mod.start(lesson, (state.get("form") or {}).get("record_type"))
                upd["lesson"] = progress
                events.append(f"gate: {text!r} accepts the offered lesson {offer}")
                _publish_lesson(progress)
        elif progress and progress.get("status") == "active" and not wanted:
            if state.get("interrupted"):
                upd["lesson_aside"] = "interrupted"
            elif rules.is_question(text):
                upd["lesson_aside"] = "question"
            if upd["lesson_aside"]:
                events.append(f"gate: lesson aside ({upd['lesson_aside']}), lesson stays at its step")
        return events

    def _lesson_event(name: str, args: dict, before: dict, after: dict) -> dict:
        """The finished action, in the terms lessons use."""
        sub = before.get("sub_form")
        rtype = ((sub or {}).get("type") or (before.get("form") or {}).get("record_type")
                 or before.get("record_type"))
        if name in ("start_create", "start_edit", "open_page"):
            rtype = ctx.store.resolve_page(args.get("record_type") or args.get("page") or "") or rtype
        field = None
        if name == "create_in_dialog":
            rtype = (after.get("sub_form") or {}).get("type") or rtype
        elif name in ("choose_in_dialog", "dialog_search"):
            field = before.get("dialog_field")
        elif name == "verify_record" and sub:
            field = sub["field"]
        elif args.get("field"):
            form_type = (before.get("form") or {}).get("record_type") if name in (
                "open_link_dialog", "set_link_column") else rtype
            info = ctx.store.get_field_info(form_type, str(args["field"])) if form_type else None
            field = info["name"] if info else str(args["field"])
        event = {"tool": name, "record_type": rtype, "field": field}
        if name == "set_link_column" and field:
            info = ctx.store.get_field_info((before.get("form") or {}).get("record_type") or "", field) or {}
            col = rules.resolve_column(info, args.get("column", "")) if info else None
            event["column"] = col["name"] if col else args.get("column")
        return event

    def _track_lesson(name: str, args: dict, before: dict, current: dict,
                      event: dict | None = None) -> tuple[dict, list[str]]:
        """Check off lesson steps after a successful action (code, not the model).
        `event` is given for the visitor's own actions (derived from the screen)."""
        if name in ("start_lesson", "skip_lesson_step", "stop_lesson", "read_screen", "list_pages",
                    "get_page_info", "get_field_info", "give_turn", "take_turn"):
            return {}, []
        event = event or _lesson_event(name, args, before, current)
        progress = current.get("lesson")
        upd: dict[str, Any] = {}
        events: list[str] = []
        lesson = ctx.lessons.get((progress or {}).get("id") or "")
        if (lesson and progress.get("status") == "active" and name == "cancel_form" and not before.get("sub_form")
                and (before.get("form") or {}).get("record_type") == lesson.get("record_type")):
            upd["paused_lesson"] = {**progress, "status": "paused"}
            upd["lesson"] = None
            events.append(f"lesson {lesson['id']} paused: its form was cancelled")
            _publish_lesson(upd["paused_lesson"])
            return upd, events
        if lesson and progress.get("status") == "active" and not lessons_mod.relates(lesson, event):
            upd["paused_lesson"] = {**progress, "status": "paused"}
            upd["lesson"] = progress = None
            events.append(f"lesson {lesson['id']} paused: {name} {event.get('record_type')} is something else")
            lesson = None
        if not lesson and (current.get("mode") or "tutorial") == "tutorial":
            other = lessons_mod.auto_start(ctx.lessons, event)
            if other:
                paused = upd.get("paused_lesson", current.get("paused_lesson"))
                if paused and paused.get("id") == other["id"]:
                    progress, _ = lessons_mod.resume(other, paused, (current.get("form") or {}).get("record_type"))
                    upd["paused_lesson"] = None
                else:
                    progress = lessons_mod.start(other, (before.get("form") or {}).get("record_type"))
                lesson = other
                events.append(f"lesson {other['id']} started by {name}")
        if lesson and progress and progress.get("status") == "active":
            new, done = lessons_mod.advance(lesson, progress, event)
            if done:
                events.append(f"lesson {lesson['id']}: done {', '.join(done)}")
            progress = new
            if new.get("status") == "finished":
                upd["lesson_finished"] = lesson["id"]
                events.append(f"lesson {lesson['id']} finished")
        if lesson:
            upd["lesson"] = progress
        if "lesson" in upd and upd["lesson"]:
            if upd["lesson"] != current.get("lesson"):
                _publish_lesson(upd["lesson"])
        elif upd.get("paused_lesson"):
            _publish_lesson(upd["paused_lesson"])          # the card shows "… · Paused at step k"
        return upd, events

    def _decide_correction(state: AgentState, text: str) -> dict | None:
        record_type = state.get("record_type")
        if not record_type or state.get("phase") == "saved":
            return None
        try:
            fields = ctx.store.get_fields(record_type)
        except KeyError:
            return None
        value = rules.bare_correction_value(text, [f["label"] for f in fields])
        if value is None:
            return None
        if state.get("awaiting_answer"):
            # Cedric asked a yes/no question of his own ("discard the draft?");
            # "no, Rohan" answers it ambiguously, so never apply it to a field.
            return {"value": value, "field": None, "status": "ask", "candidates": [],
                    "reason": f"answer to Cedric's question {state['awaiting_answer']!r}"}
        # Only fields filled in the previous turn count; no fallback to older turns.
        previous = dict(state.get("turn_fills") or {})
        field, ranking = rules.resolve_correction(value, previous)
        return {"value": value, "field": field, "status": "decided" if field else "ask",
                "candidates": [f for f, _ in ranking],
                **({} if field else {"reason": "no field filled in the previous turn" if not previous
                                     else "not clearly similar to one field"})}

    def agent(state: AgentState) -> dict:
        if ctx.cancel.is_set():
            return {}
        reply = llm_tools.invoke([SystemMessage(content=system_fixed), *state["messages"]])
        return {"messages": [reply]}

    def route_agent(state: AgentState) -> str:
        if ctx.cancel.is_set():
            return "stopped"
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else "finalize"

    def tools(state: AgentState) -> dict:
        ai: AIMessage = state["messages"][-1]
        current = dict(state)
        out_msgs, events = [], []
        updates: dict[str, Any] = {}
        for call in ai.tool_calls:
            if ctx.cancel.is_set():
                # The user interrupted: a browser call already running has finished,
                # but nothing queued after it runs.
                events.append(f"{call['name']}: skipped, user interrupted")
                out_msgs.append(ToolMessage(content="SKIPPED: the user interrupted, so this was not run.",
                                            tool_call_id=call["id"], name=call["name"]))
                continue
            if ctx.on_tool_call:
                ctx.on_tool_call(call["name"], call.get("args") or {})
            text, upd, ev = execute_tool(call["name"], call.get("args") or {}, current, ctx)
            if ctx.on_tool_result:
                ctx.on_tool_result(call["name"], text)
            before = dict(current)
            current.update(upd)
            if tool_succeeded(text):
                current["turn_succeeded"] = [*(current.get("turn_succeeded") or []), call["name"]]
            if tool_succeeded(text) or (call["name"] == "read_back" and upd.get("phase") == "confirming"):
                lupd, lev = _track_lesson(call["name"], call.get("args") or {}, before, current)
                current.update(lupd)
                upd = {**upd, **lupd}
                ev = [*ev, *lev]
            elif call["name"] in ("start_lesson", "skip_lesson_step", "stop_lesson") and "lesson" in upd:
                _publish_lesson(upd["lesson"])
            updates.update(upd)
            updates["turn_succeeded"] = current.get("turn_succeeded") or []
            events.extend(f"{call['name']}: {e}" for e in ev)
            if ctx.control is not None:
                ctx.control.set_allowed([r["id"] for r in current.get("session_records") or []])
            text += "\n[App note] " + state_note({**current, "_lessons": ctx.lessons, "_turn": _turn_note(),
                                               "form_snapshot": form_snapshot(ctx.store, current),
                                               "dialog_snapshot": dialog_snapshot(current)})
            out_msgs.append(ToolMessage(content=text, tool_call_id=call["id"], name=call["name"]))
        return {**updates, "messages": out_msgs, "events": events}

    def finalize(state: AgentState) -> dict:
        reply = message_text(state["messages"][-1])
        phase = state.get("phase", "collecting")
        # a record created inside a dialog was verified this turn (the parent form is open again)
        created_now = "verify_record" in (state.get("turn_succeeded") or []) and not state.get("sub_form")
        problem = None
        if phase == "saving" and not state.get("verify_failed"):
            problem = ("the record was saved but verify_record has not succeeded yet. "
                       "Call verify_record now, then tell the user the result in one sentence.")
        elif rules.claims_saved(reply) and phase != "saved" and not created_now:
            problem = (f"your reply says the record is saved, but the app's phase is {phase!r} "
                       "(nothing saved and verified). Correct your reply.")
        elif (denied := rules.denies_success(reply, state.get("turn_succeeded") or [])):
            problem = (f"your reply says you can't or didn't do something, but {denied} succeeded this turn "
                       "(see its result). Correct your reply to match what happened.")
        elif rules.tells_visitor_to_operate(reply) and not (ctx.control is not None and ctx.control.visitor_turn):
            problem = ("the user only watches the CRM video and cannot click, type or edit in it. Never tell "
                       "them to do anything in the CRM; do it yourself if you can, otherwise say it isn't "
                       "available in this demo.")
        elif rules.describes_internals(reply):
            problem = ("don't describe how you work internally (tools, lookups, definitions, code, notes). "
                       "Just answer the user.")
        if problem is None:
            return {}
        nudges = state.get("nudges", 0)
        if nudges < MAX_NUDGES:
            return {"messages": [HumanMessage(content=CHECK_PREFIX + problem)], "nudges": nudges + 1,
                    "events": [f"finalize: blocked reply {reply!r}: {problem}"]}
        if phase == "saving":
            override = "I saved the record but could not verify it yet."
        elif rules.claims_saved(reply) and phase != "saved" and not created_now:
            override = "Nothing has been saved yet."
        else:
            override = "Sorry, let me put that differently: what would you like me to do next?"
        return {"reply_override": override,
                "events": [f"finalize: gave up after {nudges} checks; reply replaced with {override!r}"]}

    def route_tools(state: AgentState) -> str:
        return "stopped" if ctx.cancel.is_set() else "agent"

    def route_finalize(state: AgentState) -> str:
        return "agent" if isinstance(state["messages"][-1], HumanMessage) else "speak"

    def stopped(state: AgentState) -> dict:
        upd: dict[str, Any] = {"user_confirmed": False, "pending_save": False, "awaiting_answer": None,
                               "events": ["stopped: user interrupted; remaining steps skipped"]}
        if state.get("phase") == "confirming":
            upd["phase"] = "collecting"
        return upd

    def speak(state: AgentState) -> dict:
        # Only the approved final reply is streamed (stream_mode="custom"), so a
        # reply blocked by finalize is never spoken. If the user spelled a name
        # and it was filled, the app reads it back letter by letter (in code, so
        # it is always exact) and asks for confirmation.
        base = final_reply({**state, "spoken_suffix": None})
        suffix = None
        filled = state.get("turn_spelled") or []
        if filled:
            parts = [f"{f['value']}: {rules.letters_readback(f['value'])}" for f in filled]
            suffix = "I spelled " + "; and ".join(parts) + ". Is that right?"
        offer = None
        finished = ctx.lessons.get(state.get("lesson_finished") or "")
        if finished and (state.get("mode") or "tutorial") == "tutorial":
            recap, offer = lessons_mod.recap(finished, ctx.lessons)
            suffix = f"{suffix} {recap}" if suffix else recap
        spoken = f"{base} {suffix}".strip() if suffix else base
        get_stream_writer()(spoken)
        return {"spoken_suffix": suffix, "awaiting_answer": rules.pending_yes_no_question(spoken),
                "asked_discard": rules.discard_question_in(spoken), "lesson_offer": offer}

    g = StateGraph(AgentState)
    g.add_node("gate", gate)
    g.add_node("agent", agent)
    g.add_node("tools", tools)
    g.add_node("finalize", finalize)
    g.add_node("stopped", stopped)
    g.add_node("speak", speak)
    g.add_edge(START, "gate")
    g.add_edge("gate", "agent")
    g.add_conditional_edges("agent", route_agent,
                            {"tools": "tools", "finalize": "finalize", "stopped": "stopped"})
    g.add_conditional_edges("tools", route_tools, {"agent": "agent", "stopped": "stopped"})
    g.add_conditional_edges("finalize", route_finalize, {"agent": "agent", "speak": "speak"})
    g.add_edge("speak", END)
    g.add_edge("stopped", END)
    return g.compile(checkpointer=InMemorySaver())


def final_reply(state: dict) -> str:
    """What the user hears: the model's reply (or the app's override) plus any
    text the app added after it (letter-by-letter read-back)."""
    base = ""
    if state.get("reply_override"):
        base = state["reply_override"]
    else:
        for m in reversed(state["messages"]):
            if isinstance(m, AIMessage):
                base = message_text(m).strip()
                break
    suffix = state.get("spoken_suffix")
    return f"{base} {suffix}".strip() if suffix else base
