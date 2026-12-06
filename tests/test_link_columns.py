"""Offline tests for per-link values on a contact's Accounts (Title = role,
Inactive = isInactive): map, rules, verify comparison, agent tool, read-back,
hint, NOW card and the in-page reader."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent import rules  # noqa: E402
from app.agent.graph import final_reply  # noqa: E402,F401
from app.browser.espo import link_columns_match  # noqa: E402
from app.knowledge.build_software_map import link_columns  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402
from app.voice.now import NowTracker  # noqa: E402
from tests.test_agent_graph import call, env, say, tool_texts  # noqa: E402,F401  (fixture reuse)

COLS = [{"name": "role", "label": "Title", "type": "varchar", "max_length": 100},
        {"name": "isInactive", "label": "Inactive", "type": "bool"}]
ACCOUNTS = {"name": "accounts", "label": "Accounts", "type": "linkMultiple", "columns": COLS}


# ------------------------------------------------------------------ map ----

def test_link_columns_from_metadata():
    fdef = {"type": "linkMultiple", "columns": {"role": "contactRole", "isInactive": "contactIsInactive"}}
    link = {"entity": "Account", "additionalColumns": {"role": {"type": "varchar", "len": 100},
                                                       "isInactive": {"type": "bool", "default": False}}}
    i18n = {"Account": {"fields": {"contactRole": "Title", "contactIsInactive": "Inactive"}}}
    assert link_columns(fdef, link, i18n) == COLS
    assert link_columns({"type": "linkMultiple"}, link, i18n) == []
    assert link_columns(fdef, {"entity": "Account"}, {})[0] == {"name": "role", "label": "Role", "type": "varchar"}


def test_fixture_map_has_columns(tmp_path):
    from app.knowledge.build_software_map import main as build_map
    out = tmp_path / "software.json"
    build_map(["--raw", str(ROOT / "tests/fixtures/espo_raw"), "--out", str(out)])
    info = JsonKnowledgeStore(out).get_field_info("Contact", "accounts")
    assert info["columns"] == COLS
    assert "columns" not in JsonKnowledgeStore(out).get_field_info("Contact", "teams")


# ---------------------------------------------------------------- rules ----

@pytest.mark.parametrize("spoken,name", [("Title", "role"), ("job title", "role"), ("role", "role"),
                                         ("inactive", "isInactive"), ("Active", "isInactive"),
                                         ("isInactive", "isInactive")])
def test_resolve_column(spoken, name):
    assert rules.resolve_column(ACCOUNTS, spoken)["name"] == name


def test_resolve_column_unknown():
    assert rules.resolve_column(ACCOUNTS, "salary") is None


@pytest.mark.parametrize("value,want", [(True, True), ("yes", True), ("on", True), ("inactive", True),
                                        ("no", False), ("off", False), ("active", False), ("maybe", None)])
def test_parse_bool(value, want):
    assert rules.parse_bool(value) is want


def test_read_back_text_and_expectations():
    rows = {"accounts": [{"name": "AFP Supply", "id": "a1", "role": "Head of Sales", "isInactive": False},
                         {"name": "Janeville", "id": "a2", "role": "", "isInactive": True}]}
    values = rules.with_link_details({"lastName": "X", "accounts": ["AFP Supply", "Janeville"]}, rows, [ACCOUNTS])
    assert values["accounts"] == ["AFP Supply (Title: Head of Sales, not inactive)",
                                  "Janeville (no title, inactive)"]
    assert rules.expected_link_columns(rows, [ACCOUNTS]) == {"accountsColumns": {
        "AFP Supply": {"role": "Head of Sales", "isInactive": False},
        "Janeville": {"role": "", "isInactive": True}}}


def test_link_columns_match_api_shape():
    names = {"a1": "AFP Supply", "a2": "Janeville"}
    cols = {"a1": {"role": "Head of Sales", "isInactive": False}, "a2": {"role": None, "isInactive": True}}
    want = {"AFP Supply": {"role": "Head of Sales", "isInactive": False}, "janeville": {"role": "", "isInactive": True}}
    assert link_columns_match(cols, names, want) == []
    assert link_columns_match(cols, names, {"AFP Supply": {"isInactive": True}}) == [
        "AFP Supply isInactive: expected True, got False"]
    assert link_columns_match(cols, names, {"Stop & Shop": {"role": ""}}) == ["'Stop & Shop' is not linked"]


# ---------------------------------------------------------------- agent ----

def contact(turn):
    turn("create a contact", call("start_create", record_type="Contact"), say("Last name?"))
    turn("CedricTest Cols", call("fill_field", field="lastName", value="CedricTest Cols"), say("Done."))


def test_title_needs_a_linked_account_and_hint_once(env):
    turn, worker, _ = env
    contact(turn)
    state = turn("her title at AFP Supply is Head of Sales",
                 call("set_link_column", field="accounts", record="AFP Supply", column="Title", value="Head of Sales"),
                 say("AFP Supply isn't linked yet."))
    assert "not linked in Accounts yet" in tool_texts(state)[-1]
    state = turn("link AFP Supply", call("fill_field", field="accounts", value="AFP Supply"),
                 say("Linked AFP Supply. You can also set her title there or mark her inactive."))
    assert "mention this once" in tool_texts(state)[-1] and state["columns_hinted"] == ["accounts"]
    state = turn("and Janeville", call("fill_field", field="accounts", value="Janeville"), say("Linked."))
    assert "mention this once" not in tool_texts(state)[-1]                # only once per form
    state = turn("her title at afp supply is Head of Sales",
                 call("set_link_column", field="accounts", record="afp supply", column="title", value="Head of Sales"),
                 call("set_link_column", field="Accounts", record="Janeville", column="Inactive", value="yes"),
                 say("Done."))
    assert ("set_link_column", ("Contact", "accounts", "afp supply", "role", "Head of Sales")) in worker.calls
    assert ("set_link_column", ("Contact", "accounts", "Janeville", "isInactive", True)) in worker.calls
    assert state["entries_dirty"]                                          # leaving asks first


def test_active_column_inverts_and_bad_values_refused(env):
    turn, worker, _ = env
    contact(turn)
    turn("link Janeville", call("fill_field", field="accounts", value="Janeville"), say("Linked."))
    turn("she's still active at Janeville",
         call("set_link_column", field="accounts", record="Janeville", column="active", value="yes"), say("Ok."))
    assert ("set_link_column", ("Contact", "accounts", "Janeville", "isInactive", False)) in worker.calls
    state = turn("inactive maybe", call("set_link_column", field="accounts", record="Janeville",
                                        column="Inactive", value="perhaps"), say("Yes or no?"))
    assert "yes or no" in tool_texts(state)[-1]
    state = turn("salary 5", call("set_link_column", field="accounts", record="Janeville",
                                  column="salary", value="5"), say("No such detail."))
    assert "it has: Title, Inactive" in tool_texts(state)[-1]
    state = turn("teams detail", call("set_link_column", field="teams", record="Sales",
                                      column="Title", value="x"), say("No."))
    assert "keeps no per-link details" in tool_texts(state)[-1]
    assert worker.names().count("set_link_column") == 1


def test_read_back_verify_and_change_after_read_back(env):
    turn, worker, _ = env
    contact(turn)
    turn("link AFP Supply", call("fill_field", field="accounts", value="AFP Supply"), say("Linked."))
    turn("title Head of Sales", call("set_link_column", field="accounts", record="AFP Supply",
                                     column="Title", value="Head of Sales"), say("Set."))
    state = turn("save it", call("read_back"), say("Save?"))
    assert "Accounts: AFP Supply (Title: Head of Sales, not inactive)" in tool_texts(state)[-1]
    # a change after the read-back drops the confirmation
    state = turn("actually mark her inactive there",
                 call("set_link_column", field="accounts", record="AFP Supply", column="Inactive", value="yes"),
                 say("Marked inactive."))
    assert state["phase"] == "collecting" and not state["pending_save"]
    state = turn("save it", call("read_back"), say("Save?"))
    assert "AFP Supply (Title: Head of Sales, inactive)" in tool_texts(state)[-1]
    state = turn("yes", call("save_record"), call("verify_record"), say("Saved and verified."))
    assert worker.expected["accountsColumns"] == {"AFP Supply": {"role": "Head of Sales", "isInactive": True}}
    assert state["phase"] == "saved"


def test_state_note_shows_details(env):
    turn, worker, _ = env
    contact(turn)
    turn("link AFP Supply", call("fill_field", field="accounts", value="AFP Supply"), say("Linked."))
    state = turn("title Boss", call("set_link_column", field="accounts", record="AFP Supply",
                                    column="Title", value="Boss"), say("Set."))
    assert "AFP Supply (Title: Boss, not inactive)" in tool_texts(state)[-1]   # note after the tool result


# ------------------------------------------------------------------- NOW ----

def test_now_card_labels(tmp_path):
    from app.knowledge.build_software_map import main as build_map
    out = tmp_path / "software.json"
    build_map(["--raw", str(ROOT / "tests/fixtures/espo_raw"), "--out", str(out)])
    now = NowTracker(JsonKnowledgeStore(out))
    ok = 'SCREEN DATA\n' + json.dumps({"ok": True, "did": "x", "screen": {"errors": []}})
    now.tool_started("start_create", {"record_type": "Contact"})
    now.tool_finished("start_create", ok)
    a = {"field": "accounts", "record": "AFP Supply", "column": "title", "value": "Head of Sales"}
    assert now.tool_started("set_link_column", a)["current"]["label"] == "Setting Title at AFP Supply"
    assert now.tool_finished("set_link_column", ok)["steps"][-1]["label"] == "Title at AFP Supply: Head of Sales"
    a = {"field": "accounts", "record": "Janeville", "column": "Inactive", "value": "yes"}
    now.tool_started("set_link_column", a)
    assert now.tool_finished("set_link_column", ok)["steps"][-1]["label"] == "Inactive at Janeville"
    a = {**a, "value": "no"}
    now.tool_started("set_link_column", a)
    p = now.tool_finished("set_link_column", ok)
    assert [s["label"] for s in p["steps"]].count("Inactive at Janeville") == 0     # replaced
    assert p["steps"][-1]["label"] == "Not inactive at Janeville"


# ------------------------------------------------------ in-page reader ----

LINKED = """
<div id="main"><div class="record"><button data-action="save">Save</button>
<div class="cell" data-name="accounts"><div class="field"><div class="link-container list-group">
 <div class="list-group-item link-with-role link-group-item-with-columns" data-id="a1"><div>
  <span class="link-item-column"><input class="role" data-column="role" placeholder="Title" value="Head of Sales"></span>
  <div class="btn-group"><button class="dropdown-toggle"></button><ul class="dropdown-menu"><li>
   <a data-action="toggleBoolColumn" data-column="isInactive" data-id="a1"><span class="check-icon hidden"></span>Inactive</a>
  </li></ul></div><div class="link-item-name">AFP Supply&nbsp;</div></div></div>
 <div class="list-group-item link-with-role link-group-item-with-columns" data-id="a2"><div>
  <span class="link-item-column"><input class="role" data-column="role" placeholder="Title" value=""></span>
  <div class="btn-group"><button class="dropdown-toggle"></button><ul class="dropdown-menu"><li>
   <a data-action="toggleBoolColumn" data-column="isInactive" data-id="a2"><span class="check-icon"></span>Inactive</a>
  </li></ul></div><div class="link-item-name">Janeville</div></div></div>
</div></div></div></div></div>"""


def test_read_link_columns_js():
    from playwright.sync_api import sync_playwright

    from app.browser.espo import READ_LINK_COLUMNS_JS
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(channel="chrome", headless=True)
    except Exception as exc:                     # noqa: BLE001
        pytest.skip(f"local Chrome not available: {exc}")
    try:
        page = browser.new_page()
        page.set_content(f"<html><body>{LINKED}</body></html>")
        got = page.evaluate(READ_LINK_COLUMNS_JS, [{"name": "accounts", "columns": COLS}])
        assert got == {"accounts": [
            {"name": "AFP Supply", "id": "a1", "role": "Head of Sales", "isInactive": False},
            {"name": "Janeville", "id": "a2", "role": "", "isInactive": True}]}
    finally:
        browser.close()
        pw.stop()
