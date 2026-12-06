"""Offline tests for link-field dialogs: choosing in a "Select · …" list,
creating an account from the Accounts dialog (warning first, then the normal
read-back / yes / save / verify), standalone account creation, and the NOW card."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent import rules  # noqa: E402
from app.agent.graph import final_reply  # noqa: E402
from app.agent.prompt import state_note  # noqa: E402
from app.agent.tools import dialog_snapshot  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402
from app.voice.now import NowTracker  # noqa: E402
from tests.test_agent_graph import call, env, say, tool_texts  # noqa: E402,F401  (fixture reuse)

QUESTION = "A new account is saved right away, even if you cancel the contact later. Create it?"


def contact_with_dialog(turn):
    turn("create a contact", call("start_create", record_type="Contact"), say("Last name?"))
    turn("last name CedricTest Dialog", call("fill_field", field="lastName", value="CedricTest Dialog"),
         say("Done."))
    return turn("which accounts are there?", call("open_link_dialog", field="accounts"),
                say("I see AFP Supply, Janeville and Stop & Shop."))


def open_create(turn):
    contact_with_dialog(turn)
    turn("create a new account for him", call("create_in_dialog"), say(QUESTION))
    return turn("yes", call("create_in_dialog"), say("The new account form is open. Its name?"))


# ------------------------------------------------------------- choosing ----

def test_open_dialog_and_choose(env):
    turn, worker, _ = env
    state = contact_with_dialog(turn)
    assert ("open_link_dialog", ("Contact", "accounts")) in worker.calls
    assert state["dialog"]["kind"] == "select" and state["dialog_field"] == "accounts"
    assert dialog_snapshot(state)["rows"] == ["AFP Supply", "Janeville", "Stop & Shop"]
    state = turn("Janeville please", call("dialog_search", text="Jan"),
                 call("choose_in_dialog", names=["Janeville"]), say("Janeville is selected."))
    assert ("dialog_choose", (["Janeville"],)) in worker.calls
    assert state["draft"]["accounts"] == {"value": ["Janeville"], "status": "filled"}
    assert state["dialog"] is None and state["dialog_field"] is None


def test_choose_several_and_missing_name(env):
    turn, worker, _ = env
    contact_with_dialog(turn)
    state = turn("Acme", call("choose_in_dialog", names=["Acme"]), say("Acme isn't in the list."))
    assert '"ok": false' in tool_texts(state)[-1] and "accounts" not in state["draft"]
    state = turn("AFP Supply and Janeville", call("choose_in_dialog", names=["AFP Supply", "Janeville"]),
                 say("Both are selected."))
    assert state["draft"]["accounts"]["value"] == ["AFP Supply", "Janeville"]


def test_open_dialog_refused_on_non_link_field_and_without_form(env):
    turn, worker, _ = env
    state = turn("show accounts", call("open_link_dialog", field="accounts"), say("Open a form first."))
    assert "open a form first" in tool_texts(state)[-1]
    turn("create a contact", call("start_create", record_type="Contact"), say("Last name?"))
    state = turn("list of last names", call("open_link_dialog", field="lastName"), say("That's not a list."))
    assert "not a link field" in tool_texts(state)[-1] and "open_link_dialog" not in worker.names()


def test_navigation_refused_while_dialog_open(env):
    turn, worker, _ = env
    contact_with_dialog(turn)
    state = turn("go to accounts", call("open_page", page="Account"), say("Let me close the list first."))
    assert "list dialog is open" in tool_texts(state)[-1]
    assert "open_page" not in worker.names()
    state = turn("close it", call("close_dialog"), say("Closed."))
    assert state["dialog"] is None and worker.names()[-1] == "dialog_close"


def test_dialog_note_in_state():
    state = {"dialog_snapshot": {"title": "Select · Accounts", "rows": ["A"]},
             "sub_form": {"type": "Account", "field": "accounts", "parent_type": "Contact"}}
    note = state_note(state)
    assert "open_dialog" in note and "creating_in_dialog" in note


# ------------------------------------------------------ creating an account ----

def test_create_in_dialog_needs_warning_and_clear_yes(env):
    turn, worker, _ = env
    contact_with_dialog(turn)
    state = turn("add a new account", call("create_in_dialog"), say(QUESTION))
    assert "NOT DONE" in tool_texts(state)[-1] and QUESTION in tool_texts(state)[-1]
    assert "dialog_create" not in worker.names()
    state = turn("hmm, maybe later", call("create_in_dialog"), say("Okay."))
    assert "dialog_create" not in worker.names()          # not a clear yes
    turn("add a new account", call("create_in_dialog"), say(QUESTION))
    state = turn("yes", call("create_in_dialog"), say("Name?"))
    assert "dialog_create" in worker.names()
    assert state["sub_form"] == {"type": "Account", "field": "accounts", "parent_type": "Contact"}
    assert state["record_type"] == "Account" and state["draft"] == {}
    assert state["parent_state"]["draft"]["lastName"]["value"] == "CedricTest Dialog"


def test_question_asked_without_tool_call_counts(env):
    turn, worker, _ = env
    contact_with_dialog(turn)
    turn("I need a new account", say(QUESTION))            # Cedric asks on his own
    turn("yes", call("create_in_dialog"), say("Name?"))
    assert "dialog_create" in worker.names()


def test_interrupted_yes_does_not_create(env):
    turn, worker, _ = env
    contact_with_dialog(turn)
    turn("add a new account", call("create_in_dialog"), say(QUESTION))
    turn("yes", call("create_in_dialog"), say("Okay."), extra={"interrupted": True})
    assert "dialog_create" not in worker.names()


def test_full_create_link_and_restore_parent(env):
    turn, worker, _ = env
    open_create(turn)
    state = turn("CedricTest Acme GmbH", call("fill_field", field="name", value="CedricTest Acme GmbH"),
                 say("Name set."))
    assert ("fill_field", ("Account", "name", "CedricTest Acme GmbH", None)) in worker.calls
    state = turn("yes", call("save_record"), say("Not yet."))   # no read-back yet
    assert "save_record" not in worker.names()
    state = turn("save the account", call("read_back"), say("Account CedricTest Acme GmbH. Save it?"))
    assert state["phase"] == "confirming"
    state = turn("yes", call("save_record"), call("verify_record"),
                 say("Account CedricTest Acme GmbH is created and linked."))
    assert worker.verified_created == ("Account", "acc1", {"name": "CedricTest Acme GmbH"}, "accounts")
    assert {"type": "Account", "id": "acc1", "name": "CedricTest Acme GmbH"} in state["session_records"]
    # back on the contact: its draft is intact and the account is linked
    assert state["sub_form"] is None and state["record_type"] == "Contact"
    assert state["draft"]["lastName"]["value"] == "CedricTest Dialog"
    assert state["draft"]["accounts"]["value"] == ["CedricTest Acme GmbH"]
    assert state["phase"] == "collecting" and not state["user_confirmed"]
    assert final_reply(state) == "Account CedricTest Acme GmbH is created and linked."


def test_sub_form_read_back_needs_name(env):
    turn, worker, _ = env
    open_create(turn)
    state = turn("save it", call("read_back"), say("It needs a name."))
    assert "required field(s) empty: Name" in tool_texts(state)[-1]


def test_cancel_sub_form_restores_parent(env):
    turn, worker, _ = env
    open_create(turn)
    turn("CedricTest X", call("fill_field", field="name", value="CedricTest X"), say("Set."))
    state = turn("never mind, cancel the account", call("close_dialog"), say("Closed, nothing created."))
    assert worker.names()[-1] == "cancel_form"
    assert state["sub_form"] is None and state["record_type"] == "Contact"
    assert state["draft"]["lastName"]["value"] == "CedricTest Dialog" and "name" not in state["draft"]
    assert not any(r["type"] == "Account" for r in state["session_records"])


def test_duplicate_warning_in_sub_form(env):
    turn, worker, _ = env
    open_create(turn)
    turn("CedricTest Dup", call("fill_field", field="name", value="CedricTest Dup"), say("Set."))
    turn("save it", call("read_back"), say("Save it?"))
    worker.duplicate_next_save = True
    state = turn("yes", call("save_record"), say("An account like this may exist. Create anyway?"))
    assert state["duplicate_warning"] and state["sub_form"]
    state = turn("yes create anyway", call("save_record", confirm_duplicate=True), call("verify_record"),
                 say("Created and linked."))
    assert ("save_record", (True,)) in worker.calls
    assert any(r["name"] == "CedricTest Dup" for r in state["session_records"])


def test_create_refused_for_can_explain_type(env):
    turn, worker, _ = env
    turn("create a contact", call("start_create", record_type="Contact"), say("Last name?"))
    turn("teams list", call("open_link_dialog", field="teams"), say("Here are the teams."))
    state = turn("create a team", call("create_in_dialog"), say("That's not available in this demo."))
    assert "can't" in tool_texts(state)[-1] and "dialog_create" not in worker.names()


def test_standalone_account_create_and_edit(env):
    turn, worker, _ = env
    turn("create an account", call("start_create", record_type="Account"), say("Name?"))
    turn("CedricTest Solo", call("fill_field", field="name", value="CedricTest Solo"), say("Set."))
    turn("save it", call("read_back"), say("Save it?"))
    state = turn("yes", call("save_record"), call("verify_record"), say("Saved and verified."))
    assert state["phase"] == "saved"
    assert {"type": "Account", "id": "abc123", "name": "CedricTest Solo"} in state["session_records"]
    state = turn("edit CedricTest Solo", call("start_edit", record_type="Account", record="CedricTest Solo"),
                 say("Open."))
    assert state["form"]["mode"] == "edit"


# ------------------------------------------------------------- rules / NOW ----

def test_create_question_is_recognised():
    assert rules.create_question("account", "contact") == QUESTION
    assert rules.discard_question_in("Sure. " + QUESTION) == QUESTION
    assert rules.same_question(QUESTION, QUESTION.lower())


def test_now_card_dialog_steps(tmp_path):
    from app.knowledge.build_software_map import main as build_map
    out = tmp_path / "software.json"
    build_map(["--raw", str(ROOT / "tests/fixtures/espo_raw"), "--out", str(out)])
    now = NowTracker(JsonKnowledgeStore(out))
    ok = 'SCREEN DATA\n{"ok": true, "did": "x", "screen": {"errors": []}}'
    now.tool_started("start_create", {"record_type": "Contact"})
    now.tool_finished("start_create", ok)
    now.tool_started("open_link_dialog", {"field": "accounts"})
    assert now.payload()["current"]["label"] == "Opening the Accounts list"
    now.tool_finished("open_link_dialog", ok)
    now.tool_started("choose_in_dialog", {"names": ["AFP Supply"]})
    p = now.tool_finished("choose_in_dialog", ok)
    labels = [s["label"] for s in p["steps"]]
    assert labels[-1] == "Selected AFP Supply" and "Opened the Accounts list" not in labels
    # creating an account in the dialog
    now.tool_started("open_link_dialog", {"field": "accounts"})
    now.tool_finished("open_link_dialog", ok)
    now.tool_started("create_in_dialog", {})
    p = now.tool_finished("create_in_dialog", f'[App rule] NOT DONE: ... Ask the user exactly: "{QUESTION}" Only')
    assert p["steps"][-1]["state"] == "waiting" and QUESTION in p["steps"][-1]["label"]
    now.tool_started("create_in_dialog", {})
    assert now.tool_finished("create_in_dialog", ok)["steps"][-1]["label"] == "Opened a new account"
    now.tool_started("fill_field", {"field": "name", "value": "Acme GmbH"})
    now.tool_finished("fill_field", ok)
    now.tool_started("verify_record", {})
    p = now.tool_finished("verify_record", ok)
    assert p["steps"][-1]["label"] == "Created account Acme GmbH"
