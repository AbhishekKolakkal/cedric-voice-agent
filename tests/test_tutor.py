"""Offline tests for tutor mode: lesson files, mode switching, lesson progress
checked off in code, pausing for questions / interruptions / a change of
direction and resuming, the recap, and the NOW card's lesson view."""
import json
import sys
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent import rules  # noqa: E402
from app.agent.graph import final_reply  # noqa: E402
from app.knowledge import lessons as L  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402
from app.voice.now import NowTracker  # noqa: E402
from tests.test_agent_graph import call, env, say, tool_texts  # noqa: E402,F401  (fixture reuse)

LESSONS = L.load_lessons()
CC = LESSONS["create_contact"]


def note_of(state) -> dict:
    """The app note attached to the newest user message."""
    for m in reversed(state["messages"]):
        if isinstance(m, HumanMessage) and isinstance(m.content, list):
            text = m.content[1]["text"]
            return json.loads(text.split("current state kept by the app: ", 1)[1])
    raise AssertionError("no note")


@pytest.fixture()
def tutor(env):
    """The env fixture plus a record of what the NOW card was sent."""
    turn, worker, llm = env
    seen: list = []
    turn.ctx.on_lesson = seen.append
    return turn, worker, seen


# ------------------------------------------------------------ lesson files ----

def test_all_lessons_load_and_are_complete():
    assert list(LESSONS) == ["create_contact", "link_account", "create_account", "edit_contact"]
    for lesson in LESSONS.values():
        assert L.validate(lesson) == []
        for s in lesson["steps"]:
            assert s["where"] and s["why"] and s["mistake"] and s["do"]
            for key in ("do", "where", "why", "ask", "mistake"):     # descriptive, never "click X yourself"
                assert not rules.tells_visitor_to_operate(s.get(key) or ""), (lesson["id"], s["id"], key)
        assert lesson["recap"].startswith("To do this yourself:")


def test_lessons_only_name_real_fields():
    store = JsonKnowledgeStore()
    for lesson in LESSONS.values():
        for s in lesson["steps"]:
            for cond in s["done_when"]:
                rtype = cond.get("record_type") or lesson["record_type"]
                for f in L._as_list(cond.get("field")) if cond.get("field") else []:
                    page = "Contact" if f == "accounts" else rtype
                    assert store.get_field_info(page, f), (lesson["id"], s["id"], f)


def test_find_lesson_and_greeting():
    assert L.find_lesson(LESSONS, "create_contact")["id"] == "create_contact"
    assert L.find_lesson(LESSONS, "Link a contact to an account")["id"] == "link_account"
    assert L.find_lesson(LESSONS, "how to create an account")["id"] == "create_account"
    assert L.find_lesson(LESSONS, "create") is None                        # ambiguous
    g = L.greeting(LESSONS)
    assert "create a contact, link a contact to an account, create an account or edit a contact" in g
    assert g.endswith("Shall we start with how to create a contact?")


# ---------------------------------------------------------------- progress ----

def test_progress_skip_and_view():
    p = L.start(CC)
    p, done = L.advance(CC, p, {"tool": "start_create", "record_type": "Contact"})
    assert done == ["open"]
    p, done = L.advance(CC, p, {"tool": "fill_field", "record_type": "Contact", "field": "firstName"})
    assert done == []                                                       # Last Name completes it
    p, _ = L.advance(CC, p, {"tool": "fill_field", "record_type": "Contact", "field": "lastName"})
    v = L.view(CC, p)
    assert v["header"] == "Create a contact · Step 3 of 6: Email and phone"
    assert [s["state"] for s in v["steps"]] == ["done", "done", "current", "todo", "todo", "todo"]
    # linking an account passes the optional email step
    p, _ = L.advance(CC, p, {"tool": "choose_in_dialog", "record_type": "Contact", "field": "accounts"})
    assert [s["state"] for s in L.view(CC, p)["steps"]][:4] == ["done", "done", "skipped", "done"]
    # an email added later still counts
    p, _ = L.advance(CC, p, {"tool": "add_entry", "record_type": "Contact", "field": "emailAddress"})
    assert "reach" in p["done"] and "reach" not in p["skipped"]
    _, err = L.skip(CC, p)
    assert "can't be skipped" in err                                        # the read-back isn't optional
    p, _ = L.advance(CC, p, {"tool": "read_back", "record_type": "Contact"})
    p, _ = L.advance(CC, p, {"tool": "verify_record", "record_type": "Contact"})
    assert p["status"] == "finished" and L.view(CC, p)["header"] == "Create a contact · Done"


def test_account_created_in_dialog_is_not_the_contact_save():
    p = L.start(CC)
    for e in ({"tool": "start_create", "record_type": "Contact"},
              {"tool": "fill_field", "record_type": "Contact", "field": "lastName"},
              {"tool": "verify_record", "record_type": "Account", "field": "accounts"}):
        p, _ = L.advance(CC, p, e)
    assert "account" in p["done"] and p["status"] == "active" and L.current(CC, p)[1]["id"] == "review"


def test_link_lesson_counts_an_open_contact_form():
    p = L.start(LESSONS["link_account"], form_type="Contact")
    assert p["done"] == ["contact_form"] and L.current(LESSONS["link_account"], p)[1]["id"] == "find"


def test_relates_and_auto_start():
    assert L.relates(CC, {"tool": "open_page", "record_type": "Contact"})
    assert L.relates(CC, {"tool": "fill_field", "record_type": "Contact", "field": "x"})
    assert not L.relates(CC, {"tool": "open_page", "record_type": "Account"})
    assert L.auto_start(LESSONS, {"tool": "start_create", "record_type": "Account"})["id"] == "create_account"
    assert L.auto_start(LESSONS, {"tool": "open_page", "record_type": "Account"}) is None


# ------------------------------------------------------------------- rules ----

@pytest.mark.parametrize("text,mode", [
    ("skip the explanations", "quick"), ("Just do it.", "quick"), ("no more explanations please", "quick"),
    ("explain again", "tutorial"), ("Can you explain the steps again?", "tutorial"),
    ("her name is Ann", None), ("what does this do?", None), ("do it", None),
])
def test_mode_request(text, mode):
    assert rules.mode_request(text) == mode


@pytest.mark.parametrize("text,q", [("what is an account?", True), ("why is Last Name required", True),
                                    ("Hmm, how do I find it later", True), ("Lee", False), ("yes", False),
                                    ("her email is a@b.com", False)])
def test_is_question(text, q):
    assert rules.is_question(text) is q


@pytest.mark.parametrize("text,ok", [("yes", True), ("sure, let's go", True), ("okay", True),
                                     ("no thanks", False), ("let's do something else", False),
                                     ("what can you teach?", False)])
def test_accepts_offer(text, ok):
    assert rules.accepts_offer(text) is ok


# ------------------------------------------------------------------- graph ----

def test_default_is_tutorial_and_yes_starts_offered_lesson(tutor):
    turn, worker, seen = tutor
    state = turn("yes please", call("start_create", record_type="Contact"),
                 say("Contacts is in the left menu; I'm opening a new one. What's the name?"))
    assert state["mode"] == "tutorial"
    assert state["lesson"]["id"] == "create_contact" and state["lesson"]["done"] == ["open"]
    assert seen[0]["header"] == "Create a contact · Step 1 of 6: Open a new contact"
    assert seen[-1]["header"] == "Create a contact · Step 2 of 6: Name"
    assert note_of(state)["lesson_step"]["step"] == "1 of 6: Open a new contact"   # started by the gate
    # the tool result tells the model the next step, with where / why / ask
    tool_note = json.loads(tool_texts(state)[-1].split("current state kept by the app: ", 1)[1])
    assert tool_note["lesson_step"]["step"] == "2 of 6: Name"
    assert "Last Name is the only required field" in tool_note["lesson_step"]["why"]


def test_declining_the_offer_starts_nothing(tutor):
    turn, worker, seen = tutor
    state = turn("no, what else can you do?", say("I can also teach linking accounts."))
    assert state["lesson"] is None and seen == []
    assert note_of(state)["you_proposed"].startswith("your last words proposed the lesson 'create_contact'")
    assert state["lesson_offer"] is None                    # one answer only


def contact_lesson(turn):
    turn("yes", call("start_create", record_type="Contact"), say("Name?"))
    return turn("Ann Lee", call("fill_field", field="firstName", value="Ann"),
                call("fill_field", field="lastName", value="Lee"), say("Next, email and phone?"))


def test_question_pauses_and_lesson_resumes(tutor):
    turn, worker, seen = tutor
    state = contact_lesson(turn)
    assert L.current(CC, state["lesson"])[1]["id"] == "reach"
    state = turn("why do I need an email at all?", call("get_field_info", record_type="Contact",
                                                        field="emailAddress"),
                 say("It lets your team reach her. Shall we continue with email and phone?"))
    note = note_of(state)
    assert state["lesson_aside"] == "question" and "lesson_aside" in note
    assert "continue with 3 of 6: Email and phone" in note["lesson_aside"]
    assert L.current(CC, state["lesson"])[1]["id"] == "reach"             # still there
    state = turn("her email is ann@example.com",
                 call("fill_field", field="emailAddress", value="ann@example.com"), say("Next, Accounts."))
    assert state["lesson_aside"] is None and "lesson_aside" not in note_of(state)
    assert L.current(CC, state["lesson"])[1]["id"] == "account"


def test_interruption_is_an_aside(tutor):
    turn, worker, seen = tutor
    contact_lesson(turn)
    state = turn("wait", say("Sure. Shall we go on with email and phone?"), extra={"interrupted": True})
    assert state["lesson_aside"] == "interrupted" and "interrupted" in note_of(state)["lesson_aside"]


def test_skip_optional_step_and_mode_switching(tutor):
    turn, worker, seen = tutor
    contact_lesson(turn)
    state = turn("skip the explanations, no email", call("skip_lesson_step"), say("Account?"))
    assert state["mode"] == "quick"
    note = note_of(state)
    assert note["mode"] == "quick" and "lesson_step" not in note and "lesson_progress" in note
    assert L.current(CC, state["lesson"])[1]["id"] == "account"
    state = turn("explain again please", say("Accounts is next to the name; it links her company."))
    assert state["mode"] == "tutorial" and note_of(state)["lesson_step"]["step"] == "4 of 6: Accounts"


def test_cannot_skip_required_step(tutor):
    turn, worker, seen = tutor
    turn("yes", call("start_create", record_type="Contact"), say("Name?"))
    state = turn("skip that", call("skip_lesson_step"), say("The last name is needed."))
    assert "NOT SKIPPED" in tool_texts(state)[-1]


def test_full_lesson_recap_and_next_offer(tutor):
    turn, worker, seen = tutor
    contact_lesson(turn)
    turn("no email", call("skip_lesson_step"), say("Account?"))
    turn("no account", call("skip_lesson_step"), say("Shall I read it back?"))
    state = turn("save it", call("read_back"), say("Ann Lee. Shall I save it?"))
    assert seen[-1]["header"] == "Create a contact · Step 6 of 6: Save"
    state = turn("yes", call("save_record"), call("verify_record"), say("Saved and verified."))
    reply = final_reply(state)
    assert reply.startswith("Saved and verified. To do this yourself: open Contacts in the left menu")
    assert reply.endswith("Shall we learn how to link a contact to an account next?")
    assert state["lesson"]["status"] == "finished" and state["lesson_offer"] == "link_account"
    assert seen[-1]["header"] == "Create a contact · Done"
    assert all(s["state"] in ("done", "skipped") for s in seen[-1]["steps"])
    # the save rules still applied: read-back, yes, save, verify
    assert worker.names()[-3:] == ["read_screen", "save_record", "verify_record"]
    # "yes" to the proposal starts the next lesson
    state = turn("sure", call("start_create", record_type="Contact"), say("A new contact is open."))
    assert state["lesson"]["id"] == "link_account" and state["lesson"]["done"] == ["contact_form"]


def test_change_direction_pauses_and_start_lesson_resumes(tutor):
    turn, worker, seen = tutor
    turn("yes", call("start_create", record_type="Contact"), say("Name?"))
    state = turn("actually, show me the accounts list first", call("open_page", page="Account"),
                 say("Here are the accounts. Shall we go back to creating the contact?"))
    assert state["lesson"] is None and state["paused_lesson"]["id"] == "create_contact"
    assert seen[-1]["header"] == "Create a contact · Paused at step 2 of 6: Name"
    tool_note = json.loads(tool_texts(state)[-1].split("current state kept by the app: ", 1)[1])
    assert tool_note["paused_lesson"].startswith("Create a contact · Paused at step 2 of 6: Name")
    state = turn("yes, back to the contact", call("start_lesson", lesson="create_contact"),
                 say("We'll start again with a new contact."))
    assert "RESTARTED" in tool_texts(state)[-1]                            # its form was closed
    assert state["lesson"]["status"] == "active" and state["paused_lesson"] is None


def test_other_lesson_started_by_navigation(tutor):
    turn, worker, seen = tutor
    turn("let me see something first", say("Sure."))
    state = turn("create an account", call("start_create", record_type="Account"), say("Name?"))
    assert state["lesson"]["id"] == "create_account" and state["lesson"]["done"] == ["open"]


def test_quick_mode_starts_no_lesson(tutor):
    turn, worker, seen = tutor
    state = turn("just do it: create a contact", call("start_create", record_type="Contact"), say("Last name?"))
    assert state["mode"] == "quick" and state["lesson"] is None and seen == []


def test_edit_lesson_needs_a_session_contact(tutor):
    turn, worker, seen = tutor
    state = turn("teach me editing", call("start_lesson", lesson="edit_contact"),
                 say("First we need a contact of our own."))
    assert "NOT STARTED" in tool_texts(state)[-1] and state["lesson"] is None


def test_system_prompt_lists_lessons_and_stays_fixed(tutor):
    turn, worker, seen = tutor
    from app.agent.prompt import static_prompt
    p = static_prompt(turn.ctx.store, turn.ctx.lessons)
    assert "create_contact (Create a contact)" in p and p == static_prompt(turn.ctx.store, turn.ctx.lessons)


# --------------------------------------------------------------------- NOW ----

def test_now_card_carries_lesson():
    now = NowTracker(store=None)
    p = L.start(CC)
    p, _ = L.advance(CC, p, {"tool": "start_create", "record_type": "Contact"})
    payload = now.set_lesson(L.view(CC, p))
    assert payload["lesson"]["header"] == "Create a contact · Step 2 of 6: Name"
    assert payload["lesson"]["steps"][0] == {"label": "Open a new contact", "state": "done"}
    assert "lesson" not in now.set_lesson(None)


def test_cancelling_the_lesson_form_pauses_it(tutor):
    turn, worker, seen = tutor
    contact_lesson(turn)
    state = turn("cancel the contact, don't save it", call("cancel_form"), say("Cancelled, nothing saved."))
    assert state["lesson"] is None and state["paused_lesson"]["id"] == "create_contact"
    assert seen[-1]["header"] == "Create a contact · Paused at step 3 of 6: Email and phone"
