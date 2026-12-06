"""Offline tests of the visitor-input safety: event validation, rate limits and
the injected page guard (GUARD_JS) in the local Chrome against hand-made pages
that copy EspoCRM's markup. No network. Guard tests skip if Chrome can't start."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.browser.visitor import (GUARD_JS, InputLimits, RateLimiter, playwright_key,  # noqa: E402
                                 validate_event)

VP = {"width": 1280, "height": 800}


# ---------------------------------------------------------------- validation

def test_click_inside_viewport_is_normalized():
    ev, why = validate_event({"type": "click", "x": 100.4, "y": 799.2}, VP)
    assert why is None and ev == {"type": "click", "x": 100, "y": 799, "button": "left"}


@pytest.mark.parametrize("raw,reason", [
    ({"type": "click", "x": 1280, "y": 10}, "outside the page"),
    ({"type": "click", "x": -1, "y": 10}, "outside the page"),
    ({"type": "click", "x": "a", "y": 10}, "bad coordinates"),
    ({"type": "click", "x": 5, "y": 5, "button": "right"}, "only left clicks"),
    ({"type": "drag", "x": 5, "y": 5}, "unknown event type"),
    ("click", "bad event"),
])
def test_bad_clicks_refused(raw, reason):
    assert validate_event(raw, VP) == (None, reason)


def test_scroll_is_clamped():
    ev, _ = validate_event({"type": "scroll", "x": 10, "y": 10, "dx": 0, "dy": 99999}, VP)
    assert ev["dy"] == 2000 and ev["dx"] == 0


@pytest.mark.parametrize("key,mods,ok", [
    ("a", [], True), ("ü", [], True), ("Enter", [], True), ("Tab", ["Shift"], True),
    ("a", ["Control"], True), ("v", ["Meta"], True),
    ("s", ["Control"], False),          # save shortcut
    ("Enter", ["Control"], False),
    ("w", ["Control"], False), ("p", ["Meta"], False),
    ("F5", [], False), ("x", ["Alt"], False), ("a", ["Hyper"], False),
])
def test_keys(key, mods, ok):
    ev, why = validate_event({"type": "key", "key": key, "modifiers": mods}, VP)
    assert (ev is not None) is ok, why


def test_playwright_key():
    assert playwright_key({"key": "ä", "modifiers": []}) == ("type", "ä")
    assert playwright_key({"key": "A", "modifiers": ["Shift"]}) == ("type", "A")
    assert playwright_key({"key": "a", "modifiers": ["Control"]}) == ("press", "Control+a")
    assert playwright_key({"key": "Tab", "modifiers": ["Shift"]}) == ("press", "Shift+Tab")
    assert playwright_key({"key": " ", "modifiers": []}) == ("type", " ")


def test_rate_limiter_bursts_then_refills():
    now = [0.0]
    rl = RateLimiter(rate=2, burst=3, clock=lambda: now[0])
    assert [rl.allow() for _ in range(4)] == [True, True, True, False]
    now[0] = 0.5                         # one token back
    assert rl.allow() and not rl.allow()


def test_input_limits_separate_buckets():
    now = [0.0]
    lim = InputLimits(clock=lambda: now[0])
    clicks = [lim.allow("click") for _ in range(8)]
    assert clicks.count(True) == 5
    assert lim.allow("key")              # typing still allowed
    assert not lim.allow("wheel")        # unknown kind


# ---------------------------------------------------------------- page guard

@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(channel="chrome", headless=True)
    except Exception as exc:                     # noqa: BLE001
        pytest.skip(f"local Chrome not available: {exc}")
    pg = browser.new_page(viewport=VP)
    yield pg
    browser.close()
    pw.stop()


def load(page, html, hash_, visitor=True, allowed=()):
    page.set_content(f"<html><body>{html}<script>window.clicked=[];"
                     "document.addEventListener('click',e=>{const a=e.target.closest('[data-action],button,a');"
                     "if(a)window.clicked.push(a.getAttribute('data-action')||a.innerText.trim());"
                     "e.preventDefault();});</script></body></html>")
    page.evaluate("h => history.replaceState(null, '', h)", hash_)
    page.evaluate(GUARD_JS)
    page.evaluate("([v, a]) => window.__cedricGuard.set(v, a)", [visitor, list(allowed)])


def check(page, selector):
    return page.evaluate("s => window.__cedricGuard.check(document.querySelector(s))", selector)


LIST_ACTIONS = """
<div class="btn-group"><a class="btn" data-action="create" href="#Contact/create">Create Contact</a>
 <ul class="dropdown-menu">
  <li><a data-action="remove" id="rm"><span id="rm-text">Remove</span></a></li>
  <li><a data-action="massUpdate" id="mu">Mass Update</a></li>
  <li><a data-action="merge" id="mg">Merge</a></li>
  <li><a data-action="export" id="ex">Export</a></li>
  <li><a data-action="follow" id="fo">Follow</a></li>
 </ul></div>
<a data-action="savePreset" id="sp">Save Filter</a>
<table><tr class="list-row" data-id="old1"><td><a href="#Contact/view/old1" id="name1">Ann Old</a></td>
 <td><ul><li><a data-action="quickView" href="#Contact/view/old1" id="qv1">View</a></li>
  <li><a data-action="quickEdit" href="#Contact/edit/old1" id="qe1">Edit</a></li>
  <li><a data-action="quickRemove" id="qr1">Remove</a></li></ul></td></tr>
 <tr class="list-row" data-id="mine1"><td><a href="#Contact/view/mine1">Bo CedricTest</a></td>
 <td><a data-action="quickEdit" href="#Contact/edit/mine1" id="qe2">Edit</a></td></tr></table>
<a class="btn" id="plain-remove">  Remove </a>
<a href="#Admin/userInterface" id="admin">Administration</a>
<a data-action="toggleColumn" id="col">Email</a>
"""


@pytest.mark.parametrize("sel", ["#rm", "#rm-text", "#mu", "#mg", "#ex", "#sp", "#qr1",
                                 "#plain-remove", "#admin", "#fo"])
def test_disabled_actions_on_list(page, sel):
    load(page, LIST_ACTIONS, "#Contact", allowed=["mine1"])
    assert check(page, sel) == "disabled"


@pytest.mark.parametrize("sel", ["a[data-action=create]", "#qv1", "#name1", "#col"])
def test_harmless_actions_on_list(page, sel):
    load(page, LIST_ACTIONS, "#Contact", allowed=["mine1"])
    assert check(page, sel) is None


def test_quick_edit_only_for_session_records(page):
    load(page, LIST_ACTIONS, "#Contact", allowed=["mine1"])
    assert check(page, "#qe1") == "not_yours"
    assert check(page, "#qe2") is None


DETAIL = """
<div class="detail-button-container"><button class="btn" data-action="edit" id="edit">Edit</button>
 <button class="btn" data-action="delete" id="del">Remove</button></div>
<div class="cell" data-name="title"><a data-action="inlineEdit" id="inl"><span class="fas fa-pencil-alt"></span></a></div>
<div class="panel" data-name="opportunities"><a data-action="createRelated" id="cr">+</a>
 <a data-action="unlinkRelated" id="ul">Unlink</a></div>
<div class="cell" data-name="phoneNumber"><a role="button" class="pull-right inline-edit-link" id="pencil"><span class="fas fa-pencil-alt"></span></a>
 <a href="tel:+49" data-action="dial" id="tel">+49</a><span id="val">Value</span></div>
<a data-action="mailTo" id="mail">a@b.c</a><a data-action="createActivity" id="meet">Schedule Meeting</a>
"""


def test_detail_of_other_record_blocks_changes(page):
    load(page, DETAIL, "#Contact/view/old1", allowed=["mine1"])
    assert check(page, "#edit") == "not_yours"
    assert check(page, "#inl span") == "not_yours"
    assert check(page, "#cr") == "not_yours"
    assert check(page, "#del") == "disabled"
    assert check(page, "#ul") == "disabled"
    assert check(page, "#pencil span") == "not_yours"
    assert check(page, "#meet") == "not_yours"
    assert check(page, "#mail") == "disabled" and check(page, "#tel") == "disabled"


def test_detail_of_session_record_allows_edit_not_remove(page):
    load(page, DETAIL, "#Contact/view/mine1", allowed=["mine1"])
    assert check(page, "#edit") is None
    assert check(page, "#inl span") is None
    assert check(page, "#del") == "disabled"


SAVE_FORM = """<div class="record"><button class="btn btn-primary" data-action="save" data-name="save" id="save">Save</button>
<button data-action="cancel" id="cancel">Cancel</button><input data-name="lastName" id="ln"></div>"""


def test_save_allowed_on_create_and_own_records_only(page):
    load(page, SAVE_FORM, "#Contact/create")
    assert check(page, "#save") is None
    load(page, SAVE_FORM, "#Contact/edit/mine1", allowed=["mine1"])
    assert check(page, "#save") is None
    load(page, SAVE_FORM, "#Contact/edit/old1", allowed=["mine1"])
    assert check(page, "#save") == "not_yours"
    assert check(page, "#cancel") is None


def test_create_dialog_save_allowed_on_any_page(page):
    html = ('<div class="modal-dialog"><div class="modal-header"><h4 class="modal-title">Create Account</h4></div>'
            '<button data-name="save" data-action="save" id="msave">Save</button></div>')
    load(page, html, "#Contact/view/old1")
    assert check(page, "#msave") is None


def test_listeners_block_only_on_visitor_turn(page):
    load(page, LIST_ACTIONS, "#Contact", visitor=True)
    page.click("#mu")
    assert page.evaluate("window.clicked") == []
    blocked = page.evaluate("window.__cedricGuard.takeBlocked()")
    assert blocked["reason"] == "disabled" and blocked["label"] == "Mass Update"
    assert page.evaluate("window.__cedricGuard.takeBlocked()") is None
    page.click("#col")
    assert page.evaluate("window.clicked") == ["toggleColumn"]
    # Cedric's turn: the guard does nothing
    page.evaluate("window.__cedricGuard.set(false, [])")
    page.click("#mu")
    assert page.evaluate("window.clicked") == ["toggleColumn", "massUpdate"]


def test_double_click_on_a_field_of_another_record_is_blocked(page):
    load(page, DETAIL + '<script>window.dbl=0;document.addEventListener("dblclick",()=>dbl++);</script>',
         "#Contact/view/old1", allowed=["mine1"])
    page.dblclick("#val")
    assert page.evaluate("window.dbl") == 0
    assert page.evaluate("window.__cedricGuard.takeBlocked()")["reason"] == "not_yours"
    page.evaluate("history.replaceState(null, '', '#Contact/view/mine1')")
    page.dblclick("#val")
    assert page.evaluate("window.dbl") == 1


def test_check_point_uses_element_under_cursor(page):
    load(page, LIST_ACTIONS.replace('id="plain-remove"', 'id="plain-remove" style="position:fixed;left:0;top:0;'
                                    'width:100px;height:40px;display:block"'), "#Contact")
    assert page.evaluate("window.__cedricGuard.checkPoint(10, 10)") == "disabled"
    assert page.evaluate("window.__cedricGuard.checkPoint(1200, 790)") is None


def test_save_shortcut_and_enter_on_buttons(page):
    load(page, SAVE_FORM + DETAIL, "#Contact/edit/old1")
    g = "window.__cedricGuard"
    assert page.evaluate(f"{g}.checkKey('s', ['Control'])") == "not_yours"
    page.focus("#del")
    assert page.evaluate(f"{g}.checkKey('Enter', [])") == "disabled"
    page.focus("#ln")
    assert page.evaluate(f"{g}.checkKey('Enter', [])") is None
    load(page, SAVE_FORM, "#Contact/create")
    assert page.evaluate(f"{g}.checkKey('s', ['Control'])") is None


def test_keydown_listener_blocks_enter_on_remove(page):
    load(page, DETAIL + '<script>window.keys=[];document.addEventListener("keydown",e=>keys.push(e.key));</script>',
         "#Contact/view/old1")
    page.focus("#del")
    page.keyboard.press("Enter")
    assert page.evaluate("window.keys") == []
    assert page.evaluate("window.__cedricGuard.takeBlocked()")["reason"] == "disabled"


def test_blocked_route(page):
    load(page, "", "#Admin/users")
    assert page.evaluate("window.__cedricGuard.blockedRoute()") == "#Admin/users"
    load(page, "", "#Contact/create")
    assert page.evaluate("window.__cedricGuard.blockedRoute()") is None


def test_guard_is_idempotent(page):
    load(page, LIST_ACTIONS, "#Contact", allowed=["mine1"])
    page.evaluate(GUARD_JS)                      # re-evaluated before each action
    assert check(page, "#qe2") is None           # state kept
