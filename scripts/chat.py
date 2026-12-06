"""Typed chat with the CRM agent. The browser stays visible.

Usage:
    .venv/bin/python scripts/chat.py [--headless]
    printf 'create a contact\\n...' | .venv/bin/python scripts/chat.py   # scripted

Each turn is appended to logs/session-<time>.jsonl with the user text, tool
calls, tool results, rule decisions, the reply and the resulting state.
Type "quit" (or Ctrl-D) to end.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402

from app.agent.browser_worker import BrowserWorker  # noqa: E402
from app.agent.graph import FIRST_LESSON, INITIAL_STATE, build_graph, final_reply, message_text  # noqa: E402
from app.knowledge.lessons import greeting as lesson_greeting  # noqa: E402
from app.agent.llm import make_llm  # noqa: E402
from app.agent.tools import ToolContext  # noqa: E402
from app.config import load_config  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402


def turn_record(user: str, new_msgs: list, state: dict, events: list[str], seconds: float) -> dict:
    calls, results = [], []
    for m in new_msgs:
        if isinstance(m, AIMessage):
            calls += [{"name": c["name"], "args": c["args"]} for c in m.tool_calls]
        elif isinstance(m, ToolMessage):
            results.append({"name": m.name, "content": message_text(m)[:3000]})
        elif isinstance(m, HumanMessage) and m.content != user:
            results.append({"name": "(app check)", "content": message_text(m)})
    return {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"), "seconds": round(seconds, 1), "user": user,
        "tool_calls": calls, "tool_results": results, "rule_events": events,
        "reply": final_reply(state),
        "state": {k: state.get(k) for k in ("phase", "record_type", "last_field", "current_page",
                                            "pending_save", "user_confirmed", "saved_id", "draft")},
    }


def main() -> int:
    config = load_config()
    llm = make_llm(config)
    headless = True if "--headless" in sys.argv else None
    worker = BrowserWorker(headless=headless)
    store = JsonKnowledgeStore()
    tool_ctx = ToolContext(worker=worker, store=store)
    lesson_lines: list[str] = []
    tool_ctx.on_lesson = lambda view: lesson_lines.append(view["header"] if view else "(no lesson)")
    graph = build_graph(llm, tool_ctx)
    thread = {"configurable": {"thread_id": "chat"},
              "recursion_limit": config.get("agent", {}).get("recursion_limit", 40)}

    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    log_path = logs / f"session-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    interactive = sys.stdin.isatty()

    print("Opening the CRM demo...", flush=True)
    opened = worker.call("open_demo")
    if not opened["ok"]:
        print("Could not open the demo:", opened["did"])
        worker.close()
        return 1
    print(f"Ready. Logging to {log_path.relative_to(ROOT)}. Type 'quit' to stop.\n", flush=True)
    print(f"cedric> {lesson_greeting(tool_ctx.lessons, FIRST_LESSON)}\n", flush=True)

    first = True
    try:
        while True:
            try:
                user = input("you> ") if interactive else sys.stdin.readline()
            except EOFError:
                break
            if not interactive:
                if not user:
                    break
                user = user.rstrip("\n")
                print(f"you> {user}")
            user = user.strip()
            if not user:
                continue
            if user.lower() in ("quit", "exit"):
                break

            before = graph.get_state(thread).values if not first else {}
            n_msgs, n_events = len(before.get("messages", [])), len(before.get("events", []))
            payload = {"messages": [HumanMessage(content=user)]}
            if first:
                payload.update(INITIAL_STATE)
                first = False
            t0 = time.time()
            try:
                state = graph.invoke(payload, thread)
            except Exception as exc:   # keep the session alive; log the failure
                state = graph.get_state(thread).values
                state = {**state, "reply_override": f"(error: {type(exc).__name__}: {exc})"}
            record = turn_record(user, state.get("messages", [])[n_msgs + 1:], state,
                                 state.get("events", [])[n_events:], time.time() - t0)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            print(f"cedric> {record['reply']}", flush=True)
            if lesson_lines:                      # what the NOW card shows
                print(f"   [NOW: {lesson_lines[-1]}]", flush=True)
                lesson_lines.clear()
            print(flush=True)
    finally:
        worker.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
