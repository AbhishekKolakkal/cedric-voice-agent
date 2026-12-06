"""Offline tests for taking turns with the visitor: what the visitor did,
derived from two screens; the turn state; the graph refusing Cedric's browser
actions on the visitor's turn and syncing the draft, saves and lesson steps
afterwards ("now you try"); the RPC handlers; and the browser-side
visitor_input in the local Chrome against a hand-made page."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent import rules  # noqa: E402
from app.agent.control import APP_EVENT, VisitorControl, derive_events, describe_events  # noqa: E402
from app.agent.graph import final_reply  # noqa: E402
from app.browser.visitor import DISABLED_MESSAGE, NOT_YOURS_MESSAGE, TOO_FAST_MESSAGE  # noqa: E402
from app.knowledge import lessons as L  # noqa: E402
from app.voice.visitor_rpc import NOT_YOUR_TURN, VisitorRpc  # noqa: E402
from tests.test_agent_graph import call, env, say, tool_texts  # noqa: E402,F401  (fixture reuse)
from tests.test_tutor import note_of  # noqa: E402

CC = L.load_lessons()["create_contact"]


def scr(page, form=None, values=None, **extra):
    return {"page": page, "form": form, "values": values or {}, "errors": [], "buttons": [], **extra}


CREATE = {"record_type": "Contact", "mode": "create", "record_id": None}


# ----------------------------------------------------------- derive_events ----

def test_opening_a_create_form_and_typing():
    ev, saved = derive_events(scr("Contact"), scr("Contact/create", CREATE, {"assignedUser": "Admin"}),
                              ignore_new=lambda t: {"assignedUser"})
    assert ev == [{"tool": "start_create", "record_type": "Contact", "field": None}] and saved is None
    # typed before we looked: counts; defaults don't
    ev, _ = derive_events(scr("Contact"), scr("Contact/create", CREATE, {"assignedUser": "Admin", "lastName": "Li"}),
                          ignore_new=lambda t: {"assignedUser"})
    assert [e["tool"] for e in ev] == ["start_create", "fill_field"] and ev[1]["field"] == "lastName"


def test_fill_and_clear_on_the_same_form():
    a = scr("Contact/create", CREATE, {"lastName": "Li", "firstName": "Ann"})
    b = scr("Contact/create", CREATE, {"lastName": "Lee", "firstName": ""})
    ev, _ = derive_events(a, b)
    assert {(e["tool"], e["field"]) for e in ev} == {("fill_field", "lastName"), ("clear_field", "firstName")}


def test_create_form_saved_is_a_new_record():
    a = scr("Contact/create", CREATE, {"firstName": "Ann", "lastName": "CedricTest Lee"})
    ev, saved = derive_events(a, scr("Contact/view/new1"))
    assert saved == {"type": "Contact", "id": "new1", "name": "Ann CedricTest Lee", "new": True}
    assert [e["tool"] for e in ev] == ["save_record", "verify_record"]


def test_cancelled_create_is_no_save():
    a = scr("Contact/create", CREATE, {"lastName": "X"})
    ev, saved = derive_events(a, scr("Contact"))
    assert saved is None and ev == [{"tool": "open_page", "record_type": "Contact", "field": None}]


def test_edit_in_place_saved_only_after_a_save_click():
    form = {"record_type": "Contact", "mode": "edit", "record_id": "mine1"}
    a = scr("Contact/view/mine1", form, {"lastName": "Lee"})
    ev, saved = derive_events(a, scr("Contact/view/mine1"), last_click={"tag": "button", "label": "Cancel"})
    assert saved is None and ev == []
    ev, saved = derive_events(a, scr("Contact/view/mine1"),
                              last_click={"tag": "button", "label": "Save", "name": "save"})
    assert saved["new"] is False and [e["tool"] for e in ev] == ["save_record", "verify_record"]


def test_link_columns_entries_and_dialog():
    a = scr("Contact/create", CREATE, {"lastName": "Li"},
            link_columns={"accounts": [{"name": "AFP", "id": "a1", "role": "", "isInactive": False}]},
            entries={"phoneNumber": [{"value": "1"}]})
    b = scr("Contact/create", CREATE, {"lastName": "Li"},
            link_columns={"accounts": [{"name": "AFP", "id": "a1", "role": "CEO", "isInactive": False}]},
            entries={"phoneNumber": [{"value": "1"}, {"value": "2"}]},
            dialog={"kind": "select", "title": "Select · Accounts"})
    ev, _ = derive_events(a, b)
    assert {"tool": "set_link_column", "record_type": "Contact", "field": "accounts", "column": "role"} in ev
    assert {"tool": "add_entry", "record_type": "Contact", "field": "phoneNumber"} in ev
    assert any(e["tool"] == "open_link_dialog" and e["title"] == "Select · Accounts" for e in ev)
    assert describe_events(ev).startswith("added another phoneNumber")


# ----------------------------------------------------------- VisitorControl ----

class BrowserStub:
    def __init__(self, screen):
        self.screen, self.calls = screen, []

    def call(self, fn, *args):
        self.calls.append((fn, args))
        return {"ok": True, "did": fn, "screen": self.screen}


def test_control_turns_practice_and_drain():
    stub = BrowserStub(scr("Contact"))
    c = VisitorControl(worker=stub)
    seen = []
    c.on_change = seen.append
    practice = {"lesson": "create_contact", "step": "open", "done_when": CC["steps"][0]["done_when"]}
    c.set_allowed(["mine1"])
    c.give("open a new contact form", practice)
    assert c.visitor_turn and seen[-1] == {"type": "turn", "turn": "visitor", "task": "open a new contact form",
                                           "viewport": {"width": 1280, "height": 800}, "available": True}
    assert stub.calls[-1] == ("visitor_mode", (True, ["mine1"]))
    ev, done = c.observe(scr("Contact"))                          # nothing yet
    assert ev == [] and not done
    ev, done = c.observe(scr("Contact/create", CREATE))
    assert done and ev[0]["tool"] == "start_create"
    sync = c.drain()
    assert sync["events"][0]["tool"] == "start_create" and c.drain() is None   # consumed once
    stub.screen = scr("Contact/create", CREATE)
    r = c.take()
    assert r["practice_done"] and r["task"] == "open a new contact form" and not c.visitor_turn
    assert stub.calls[-1] == ("visitor_mode", (False, []))
    assert c.summary() == "opened a new Contact form"


def test_a_visitor_save_makes_the_record_editable():
    c = VisitorControl(worker=BrowserStub(scr("Contact/create", CREATE)))
    c.give()
    c.observe(scr("Contact/create", CREATE, {"lastName": "CedricTest Lee"}))
    c.observe(scr("Contact/view/new9"))
    assert "new9" in c.allowed_ids
    assert c.drain()["saved"][0]["id"] == "new9"


def test_rate_limits_per_kind():
    t = [0.0]
    c = VisitorControl(clock=lambda: t[0])
    assert sum(c.allow("click") for _ in range(10)) == 5
    t[0] += 1.0
    assert sum(c.allow("click") for _ in range(10)) == 3


# ---------------------------------------------------------------- the graph ----

@pytest.fixture()
def turns(env):
    turn, worker, llm = env
    plain = worker.call

    def call_(fn, *args, **kw):
        if fn == "visitor_mode":
            worker.calls.append((fn, args))
            return worker._r(True, "Visitor's turn" if args[0] else "Cedric's turn")
        return plain(fn, *args, **kw)

    worker.call = call_
    control = VisitorControl(worker=worker, store=turn.ctx.store)
    turn.ctx.control = control

    def visitor(**change):
        """The visitor changes the page; the worker then reads it (observe)."""
        for k, v in change.items():
            setattr(worker, k, v)
        return control.observe(worker._r(True, "read")["screen"])

    return turn, worker, control, visitor


def test_browser_tools_refused_on_the_visitors_turn(turns):
    turn, worker, control, visitor = turns
    control.give("look around")
    state = turn("fill in the last name Lee", call("fill_field", field="lastName", value="Lee"),
                 call("read_screen"), say("It's your turn: type Lee into Last Name."))
    texts = tool_texts(state)
    assert "NOT DONE: it is the visitor's turn" in texts[0]
    assert texts[1].startswith("SCREEN DATA")                       # reading is fine
    assert "fill_field" not in worker.names()
    # telling the visitor what to type is allowed on their turn
    assert final_reply(state) == "It's your turn: type Lee into Last Name."
    assert "VISITOR'S TURN" in note_of(state)["turn"]


def test_telling_to_click_is_still_blocked_on_cedrics_turn(turns):
    turn, worker, control, visitor = turns
    state = turn("how do I make a contact?", say("Click Create Contact at the top right."),
                 say("Create Contact is at the top right of the Contacts list."))
    assert final_reply(state) == "Create Contact is at the top right of the Contacts list."
    assert note_of(state)["turn"] == "yours (the visitor watches)"


def test_practice_step_handed_over_watched_and_checked_off(turns):
    turn, worker, control, visitor = turns
    state = turn("yes", call("give_turn"), say("Contacts is in the left menu. Your turn: click Create Contact."))
    # the task comes from the lesson step, not from the model
    assert control.visitor_turn and control.task == "open a new contact form"
    assert control.practice["step"] == "open"
    assert "VISITOR'S TURN" in tool_texts(state)[0]
    assert final_reply(state).endswith("Your turn: click Create Contact.")     # not blocked
    assert "practice" in note_of(state)["lesson_step"]
    # the visitor opens Contacts, then the create form
    assert visitor(page="Contact") == ([{"tool": "open_page", "record_type": "Contact", "field": None}], False)
    ev, done = visitor(page="Contact/create", form=dict(CREATE))
    assert done
    r = control.take()
    assert r["practice_done"]
    state = turn(APP_EVENT + "The visitor did it themselves: open a new contact form.",
                 say("Well done! Now the name: what's the person's first and last name?"))
    assert state["lesson"]["done"] == ["open"] and L.current(CC, state["lesson"])[1]["id"] == "name"
    assert state["form"] == CREATE and state["record_type"] == "Contact"
    assert any("visitor: lesson create_contact: done open" in e for e in state["events"])


def test_visitor_edits_enter_the_draft_and_drop_a_confirmation(turns):
    turn, worker, control, visitor = turns
    turn("skip the explanations", call("start_create", record_type="Contact"),
         call("fill_field", field="lastName", value="CedricTest Lee"), say("Done."))
    state = turn("save it", call("read_back"), say("Last name CedricTest Lee. Save?"))
    assert state["phase"] == "confirming"
    control.give()
    visitor(values={"lastName": "CedricTest Lee", "firstName": "Ann"})
    control.take()
    state = turn("yes", call("save_record"), say("Let me read it back first."))
    assert state["draft"]["firstName"] == {"value": "Ann", "status": "filled", "by": "visitor"}
    assert state["phase"] == "collecting" and not state["user_confirmed"]
    assert "REFUSED" in tool_texts(state)[-1] and "save_record" not in worker.names()


def test_app_event_never_confirms(turns):
    turn, worker, control, visitor = turns
    turn("skip the explanations", call("start_create", record_type="Contact"),
         call("fill_field", field="lastName", value="CedricTest Lee"), say("Done."))
    turn("save it", call("read_back"), say("Save?"))
    state = turn(APP_EVENT + "yes", say("Okay."))
    assert state["user_confirmed"] is False


def test_visitor_save_becomes_a_session_record_and_finishes_the_lesson(turns):
    turn, worker, control, visitor = turns
    turn("yes", call("start_create", record_type="Contact"), say("Name?"))
    control.give("save the contact")
    visitor(values={"firstName": "Ann", "lastName": "CedricTest Lee"})
    visitor(page="Contact/view/new7", form=None, values={})
    control.take()
    state = turn(APP_EVENT + "The visitor handed the turn back.", say("You saved Ann CedricTest Lee. Well done!"))
    assert state["session_records"] == [{"type": "Contact", "id": "new7", "name": "Ann CedricTest Lee"}]
    assert state["phase"] == "saved" and state["saved_id"] == "new7"
    assert state["lesson"]["status"] == "finished"
    assert "To do this yourself" in final_reply(state)                 # recap after the visitor's save
    assert "new7" in control.allowed_ids


def test_give_turn_refused_while_a_dialog_is_open(turns):
    turn, worker, control, visitor = turns
    turn("skip the explanations", call("start_create", record_type="Contact"),
         call("open_link_dialog", field="accounts"), say("Here's the list."))
    state = turn("let me try", call("give_turn", task="pick one"), say("Let's close the list first."))
    assert "a dialog is open" in tool_texts(state)[-1] and not control.visitor_turn


def test_take_turn_tool(turns):
    turn, worker, control, visitor = turns
    control.give("open Accounts")
    visitor(page="Account")
    state = turn("you do it", call("take_turn"), call("open_page", page="Account"), say("Here are the accounts."))
    assert not control.visitor_turn
    assert "On their turn the visitor opened Account." in tool_texts(state)[0]
    assert worker.names()[-1] == "open_page"


# ------------------------------------------------------------------ RPC ----

class RpcBrowser:
    def __init__(self):
        self.screen = scr("Home")
        self.inputs = []
        self.next = {"ok": True, "did": "click", "blocked": None, "message": None}

    def call(self, fn, *args):
        if fn == "visitor_input":
            self.inputs.append(args)
            return dict(self.next)
        return {"ok": True, "did": fn, "screen": self.screen}


def run(coro):
    return asyncio.run(coro)


def test_rpc_input_checks_turn_validation_and_limits():
    b = RpcBrowser()
    c = VisitorControl(worker=b)
    replies, logs = [], []
    rpc = VisitorRpc(c, b, reply=replies.append, log=lambda k, **f: logs.append((k, f)),
                     idle_click_s=0.01, idle_key_s=0.01)

    async def go():
        out = [json.loads(await rpc.handle_input(json.dumps({"type": "click", "x": 5, "y": 5})))]
        c.give()
        out.append(json.loads(await rpc.handle_input(json.dumps({"type": "click", "x": 5000, "y": 5}))))
        out.append(json.loads(await rpc.handle_input(json.dumps({"type": "key", "key": "s",
                                                                   "modifiers": ["Control"]}))))
        b.next = {"ok": False, "did": "blocked click", "blocked": "disabled", "message": DISABLED_MESSAGE}
        out.append(json.loads(await rpc.handle_input(json.dumps({"type": "click", "x": 5, "y": 5}))))
        b.next = {"ok": True, "did": "key", "blocked": None, "message": None}
        out.append(json.loads(await rpc.handle_input(json.dumps({"type": "key", "key": "x", "modifiers": []}))))
        for _ in range(6):
            last = json.loads(await rpc.handle_input(json.dumps({"type": "click", "x": 5, "y": 5})))
        out.append(last)
        await asyncio.sleep(0.05)
        return out

    out = run(go())
    assert out[0] == {"ok": False, "message": NOT_YOUR_TURN, "turn": "cedric"}
    assert out[1] == {"ok": False, "error": "outside the page"}
    assert out[2] == {"ok": False, "error": "shortcut not allowed"}
    assert out[3] == {"ok": False, "message": DISABLED_MESSAGE}
    assert out[4] == {"ok": True}
    assert out[5] == {"ok": False, "message": TOO_FAST_MESSAGE, "limited": True}
    assert len(b.inputs) == 6                       # 1 blocked click + 1 key + 4 more clicks (burst 5)
    assert all(f.get("did") == "key" for k, f in logs if k == "visitor_input" and f["type"] == "key")


def test_rpc_practice_done_hands_back_and_tells_cedric():
    b = RpcBrowser()
    b.screen = scr("Contact")
    c = VisitorControl(worker=b)
    replies = []
    rpc = VisitorRpc(c, b, reply=replies.append, idle_click_s=0.01)

    async def go():
        c.give("open a new contact form", {"lesson": "create_contact", "step": "open",
                                           "done_when": CC["steps"][0]["done_when"]})
        b.screen = scr("Contact/create", CREATE)
        await rpc.handle_input(json.dumps({"type": "click", "x": 1200, "y": 60}))
        await asyncio.sleep(0.1)

    run(go())
    assert not c.visitor_turn
    assert replies == [APP_EVENT + "The visitor did it themselves: open a new contact form. It's your turn again: "
                                   "say well done in a few words and continue the lesson."]


def test_rpc_turn_button():
    b = RpcBrowser()
    c = VisitorControl(worker=b)
    replies = []
    rpc = VisitorRpc(c, b, reply=replies.append)

    async def go():
        a = json.loads(await rpc.handle_turn(json.dumps({"turn": "visitor"})))
        b.screen = scr("Account")
        z = json.loads(await rpc.handle_turn(json.dumps({"turn": "cedric"})))
        bad = json.loads(await rpc.handle_turn("{}"))
        return a, z, bad

    a, z, bad = run(go())
    assert a == {"ok": True, "turn": "visitor"} and z == {"ok": True, "turn": "cedric"} and not bad["ok"]
    assert replies[0].startswith(APP_EVENT + "The visitor handed the turn back. What they did: opened Account.")


def test_turns_need_a_live_video():
    b = RpcBrowser()
    c = VisitorControl(worker=b)
    sent = []
    c.on_change = sent.append
    assert c.payload()["available"] is True
    c.set_available(False)
    assert sent[-1]["available"] is False
    rpc = VisitorRpc(c, b, reply=lambda t: None)
    r = json.loads(run(rpc.handle_turn(json.dumps({"turn": "visitor"}))))
    assert not r["ok"] and r["turn"] == "cedric" and not c.visitor_turn
    c.set_available(True)
    assert sent[-1]["available"] is True
    assert json.loads(run(rpc.handle_turn(json.dumps({"turn": "visitor"}))))["turn"] == "visitor"


def test_give_turn_refused_without_the_video(turns):
    turn, worker, control, visitor = turns
    control.available = False
    state = turn("let me try", call("give_turn", task="open Accounts"), say("I'll do it for you."))
    assert "NOT AVAILABLE" in tool_texts(state)[0] and not control.visitor_turn
    assert "turn" not in note_of(state)


# ----------------------------------------------------- visitor_input in Chrome ----

PAGE = """
<style>button,a{position:fixed;width:120px;height:30px;display:block}</style>
<button id="rm" data-action="delete" style="left:10px;top:10px">Remove</button>
<button id="edit" data-action="edit" style="left:200px;top:10px">Edit</button>
<a id="adm" href="#Admin" style="left:400px;top:10px">Administration</a>
<button id="sneaky" data-action="toggleColumn" style="left:600px;top:10px">Email</button>
<input id="txt" style="position:fixed;left:10px;top:100px;width:200px">
<script>
window.clicked = [];
document.addEventListener('click', e => { const b = e.target.closest('[data-action]');
  if (b) clicked.push(b.dataset.action); if (b && b.id === 'sneaky') location.hash = '#Admin/users'; });
</script>"""


@pytest.fixture(scope="module")
def espo_page():
    from playwright.sync_api import sync_playwright
    from app.browser.espo import EspoBrowser
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(channel="chrome", headless=True)
    except Exception as exc:                     # noqa: BLE001
        pytest.skip(f"local Chrome not available: {exc}")
    pg = browser.new_page(viewport={"width": 1280, "height": 800})
    b = EspoBrowser()
    b.page, b._context = pg, pg.context
    yield b
    b.page = b._context = None
    browser.close()
    pw.stop()


def load(b, hash_):
    b.page.set_content(f"<html><body>{PAGE}</body></html>")
    b.page.evaluate("h => history.replaceState(null, '', h)", hash_)


def test_visitor_click_blocked_before_it_happens(espo_page):
    load(espo_page, "#Contact/view/old1")
    r = espo_page.visitor_input({"type": "click", "x": 50, "y": 20}, ["mine1"])
    assert r == {"ok": False, "did": "blocked click", "blocked": "disabled", "message": DISABLED_MESSAGE}
    r = espo_page.visitor_input({"type": "click", "x": 250, "y": 20}, ["mine1"])
    assert r["blocked"] == "not_yours" and r["message"] == NOT_YOURS_MESSAGE
    r = espo_page.visitor_input({"type": "click", "x": 450, "y": 20}, ["mine1"])
    assert r["blocked"] == "disabled"
    assert espo_page.page.evaluate("window.clicked") == []


def test_visitor_click_allowed_and_own_record_editable(espo_page):
    load(espo_page, "#Contact/view/mine1")
    r = espo_page.visitor_input({"type": "click", "x": 250, "y": 20}, ["mine1"])
    assert r["ok"] and r["target"]["label"] == "Edit"
    assert espo_page.page.evaluate("window.clicked") == ["edit"]


def test_blocked_route_is_reverted(espo_page):
    load(espo_page, "#Contact")
    r = espo_page.visitor_input({"type": "click", "x": 650, "y": 20}, [])
    assert r["blocked"] == "disabled" and r["did"] == "blocked page #Admin/users"
    assert espo_page.page.evaluate("location.hash") == "#Contact"


def test_typing_and_keys(espo_page):
    load(espo_page, "#Contact/create")
    espo_page.visitor_input({"type": "click", "x": 50, "y": 110}, [])
    for ch in "Müller":
        assert espo_page.visitor_input({"type": "key", "key": ch, "modifiers": []}, [])["ok"]
    assert espo_page.page.input_value("#txt") == "Müller"
    espo_page.page.focus("#rm")
    r = espo_page.visitor_input({"type": "key", "key": "Enter", "modifiers": []}, [])
    assert r["blocked"] == "disabled"
    load(espo_page, "#Contact/edit/old1")
    r = espo_page.visitor_input({"type": "key", "key": "s", "modifiers": ["Control"]}, [])
    assert r["blocked"] == "not_yours"


def test_visitor_mode_off_restores_cedrics_page(espo_page):
    load(espo_page, "#Contact/view/old1")
    espo_page.visitor_mode(True, [])
    espo_page.visitor_mode(False, [])
    espo_page.page.click("#rm")                       # Cedric's own action is never blocked
    assert espo_page.page.evaluate("window.clicked") == ["delete"]
