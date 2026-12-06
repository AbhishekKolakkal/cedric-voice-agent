"""Lessons: step-by-step workflows Cedric teaches (knowledge/lessons/*.yaml).

Pure functions, no browser and no model. A lesson's progress is a small dict
kept in the graph state:

    {"id": "create_contact", "done": ["open", "name"], "skipped": ["reach"],
     "status": "active" | "paused" | "finished"}

Progress is decided in code: after each successful action the graph builds an
event ({"tool", "record_type", "field", "column"}) and `advance` checks it off
against the steps' `done_when` conditions. Doing a later step skips the
optional steps before it; the model can also skip an optional step on request.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

LESSONS_DIR = Path(__file__).resolve().parent.parent.parent / "knowledge" / "lessons"
STEP_KEYS = ("id", "title", "do", "where", "why", "ask", "mistake", "done_when")
NAVIGATION = {"open_page", "start_create", "start_edit"}


# ------------------------------------------------------------------ loading ----

def load_lessons(path: Path | str = LESSONS_DIR) -> dict[str, dict]:
    """All lessons by id, in file-name order, validated."""
    out: dict[str, dict] = {}
    for p in sorted(Path(path).glob("*.yaml")):
        lesson = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        problems = validate(lesson)
        if problems:
            raise ValueError(f"{p.name}: " + "; ".join(problems))
        out[lesson["id"]] = lesson
    return dict(sorted(out.items(), key=lambda kv: (kv[1].get("order", 99), kv[0])))


def validate(lesson: dict) -> list[str]:
    problems = [f"missing {k}" for k in ("id", "title", "steps", "recap") if not lesson.get(k)]
    ids = set()
    for i, step in enumerate(lesson.get("steps") or []):
        problems += [f"step {i + 1} missing {k}" for k in STEP_KEYS
                     if k not in step or (k != "ask" and not step[k])]
        if "practice" in step and not (isinstance(step["practice"], str) and 0 < len(step["practice"]) <= 80):
            problems.append(f"step {i + 1} practice must be a short task (at most 80 characters)")
        if step.get("id") in ids:
            problems.append(f"step id {step.get('id')!r} repeated")
        ids.add(step.get("id"))
    return problems


def find_lesson(lessons: dict[str, dict], spoken: str) -> dict | None:
    """By id or title, loosely ("create contact", "Link a contact to an account")."""
    s = " ".join(str(spoken or "").lower().replace("_", " ").split())
    for lesson in lessons.values():
        if s in (lesson["id"].replace("_", " "), lesson["title"].lower()):
            return lesson
    words = {w for w in s.split() if w not in ("a", "an", "the", "to", "how")}
    best = [(len(words & set(f"{x['id'].replace('_', ' ')} {x['title'].lower()}".split())), x)
            for x in lessons.values()]
    best = sorted((b for b in best if b[0]), key=lambda b: -b[0])
    if best and (len(best) == 1 or best[0][0] > best[1][0]):
        return best[0][1]
    return None


# ------------------------------------------------------------------ matching ----

def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else [v]


def matches(cond: dict, event: dict) -> bool:
    """A done_when / auto_start_on condition against an action event."""
    if event.get("tool") not in _as_list(cond.get("tool")):
        return False
    for key in ("record_type", "field", "column"):
        if key in cond and event.get(key) not in _as_list(cond[key]):
            return False
    return True


def relates(lesson: dict, event: dict) -> bool:
    """Is this action part of the lesson? Only navigation elsewhere leaves it."""
    if event.get("tool") not in NAVIGATION:
        return True
    if event.get("record_type") in (lesson.get("pages") or []):
        return True
    return any(matches(c, event) for s in lesson["steps"] for c in s["done_when"])


def auto_start(lessons: dict[str, dict], event: dict) -> dict | None:
    for lesson in lessons.values():
        if any(matches(c, event) for c in lesson.get("auto_start_on") or []):
            return lesson
    return None


# ------------------------------------------------------------------ progress ----

def start(lesson: dict, form_type: str | None = None) -> dict:
    progress = {"id": lesson["id"], "done": [], "skipped": [], "status": "active"}
    for step in lesson["steps"]:
        if step.get("satisfied_by_form") and step["satisfied_by_form"] == form_type:
            progress["done"].append(step["id"])
    return progress


def resume(lesson: dict, progress: dict, form_type: str | None) -> tuple[dict, bool]:
    """Continue a paused lesson. If its form is gone, start over (returns restarted=True)."""
    if lesson.get("record_type") and form_type != lesson["record_type"] and (progress["done"] or progress["skipped"]):
        return start(lesson, form_type), True
    return {**progress, "status": "active"}, False


def current(lesson: dict, progress: dict) -> tuple[int | None, dict | None]:
    """The first step neither done nor skipped."""
    seen = set(progress.get("done") or []) | set(progress.get("skipped") or [])
    for i, step in enumerate(lesson["steps"]):
        if step["id"] not in seen:
            return i, step
    return None, None


def advance(lesson: dict, progress: dict, event: dict) -> tuple[dict, list[str]]:
    """Check off the steps this event completes. Returns (progress, newly done ids)."""
    done = list(progress.get("done") or [])
    skipped = list(progress.get("skipped") or [])
    hit = [i for i, s in enumerate(lesson["steps"])
           if s["id"] not in done and any(matches(c, event) for c in s["done_when"])]
    if not hit:
        return progress, []
    newly = []
    for i in hit:
        sid = lesson["steps"][i]["id"]
        done.append(sid)
        newly.append(sid)
        if sid in skipped:
            skipped.remove(sid)
    last = max(hit)
    for s in lesson["steps"][:last]:          # doing a later step passes the earlier ones
        if s["id"] not in done and s["id"] not in skipped:
            skipped.append(s["id"])
    out = {**progress, "done": done, "skipped": skipped}
    if lesson["steps"][-1]["id"] in done:
        out["status"] = "finished"
    return out, newly


def skip(lesson: dict, progress: dict) -> tuple[dict, str | None]:
    """Skip the current step if it is optional. Returns (progress, error)."""
    _, step = current(lesson, progress)
    if step is None:
        return progress, "the lesson has no step left"
    if not step.get("optional"):
        return progress, f"{step['title']!r} can't be skipped"
    return {**progress, "skipped": [*(progress.get("skipped") or []), step["id"]]}, None


# ------------------------------------------------------------------ views ----

def view(lesson: dict, progress: dict) -> dict:
    """For the NOW card: "Create a contact · Step 3 of 6: Accounts" plus ticked steps."""
    i, step = current(lesson, progress)
    n = len(lesson["steps"])
    done, skipped = set(progress.get("done") or []), set(progress.get("skipped") or [])
    steps = []
    for j, s in enumerate(lesson["steps"]):
        state = ("done" if s["id"] in done else "skipped" if s["id"] in skipped
                 else "current" if j == i else "todo")
        steps.append({"label": s["title"], "state": state})
    if progress.get("status") == "finished":
        header = f"{lesson['title']} · Done"
    elif progress.get("status") == "paused":
        header = f"{lesson['title']} · Paused at step {i + 1} of {n}: {step['title']}" if step \
            else f"{lesson['title']} · Paused"
    else:
        header = f"{lesson['title']} · Step {i + 1} of {n}: {step['title']}" if step else lesson["title"]
    return {"id": lesson["id"], "title": lesson["title"], "status": progress.get("status"),
            "step": (i + 1) if step else n, "of": n, "label": step["title"] if step else None,
            "header": header, "steps": steps}


def step_note(lesson: dict, progress: dict) -> dict | None:
    """The current step for the model (tutorial mode)."""
    i, step = current(lesson, progress)
    if step is None:
        return None
    note = {"lesson": lesson["title"], "step": f"{i + 1} of {len(lesson['steps'])}: {step['title']}",
            "do": step["do"], "where": step["where"], "why": step["why"], "common_mistake": step["mistake"]}
    if step.get("ask"):
        note["ask"] = step["ask"]
    if step.get("optional"):
        note["optional"] = True
    nxt = lesson["steps"][i + 1]["title"] if i + 1 < len(lesson["steps"]) else None
    if nxt:
        note["then"] = nxt
    return note


def outline(lesson: dict) -> str:
    return " → ".join(s["title"] + (" (optional)" if s.get("optional") else "") for s in lesson["steps"])


def titles_sentence(lessons: dict[str, dict]) -> str:
    names = [x["title"][0].lower() + x["title"][1:] for x in lessons.values()]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def greeting(lessons: dict[str, dict], first: str = "create_contact") -> str:
    offer = lessons.get(first) or next(iter(lessons.values()))
    return (f"Hi, I'm Cedric. I can show you step by step how to {titles_sentence(lessons)}. "
            f"Shall we start with how to {offer['title'][0].lower() + offer['title'][1:]}?")


def recap(lesson: dict, lessons: dict[str, dict]) -> tuple[str, str | None]:
    """The closing recap, plus the next lesson offered (if any)."""
    text = " ".join(lesson["recap"].split())
    nxt = lessons.get(lesson.get("next_lesson") or "")
    if nxt:
        text += f" Shall we learn how to {nxt['title'][0].lower() + nxt['title'][1:]} next?"
    return text, (nxt["id"] if nxt else None)
