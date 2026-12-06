"""Offline tests for the software map builder and knowledge store.

Uses the hand-made fixture in tests/fixtures/espo_raw (same layout as raw/),
never the live site.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.knowledge.build_software_map import (  # noqa: E402
    build_software_map,
    composite_parts,
    humanize,
    layout_field_names,
    load_raw,
    main as build_main,
)
from app.knowledge.menu import flatten_tab_list  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore, KnowledgeStore  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "espo_raw"


@pytest.fixture(scope="module")
def raw():
    return load_raw(FIXTURE)


@pytest.fixture(scope="module")
def software(raw):
    return build_software_map(*raw)


@pytest.fixture(scope="module")
def pages(software):
    return {p["type"]: p for p in software["pages"]}


@pytest.fixture()
def store(tmp_path):
    out = tmp_path / "software.json"
    assert build_main(["--raw", str(FIXTURE), "--out", str(out)]) == 0
    return JsonKnowledgeStore(out)


# ------------------------------------------------------------------ menu ----

def test_flatten_groups_dividers_and_delimiter(raw):
    settings = raw[0]
    items = flatten_tab_list(settings["tabList"])
    assert [i["type"] for i in items] == [
        "Contact", "Account", "Calendar", "Widget", "User", "Stream", "Opportunity"]
    groups = {i["type"]: i["group"] for i in items}
    assert groups["Contact"] == "CRM"            # first occurrence wins over the group
    assert groups["Calendar"] == "Activities"
    assert groups["Widget"] is None              # after a nameless divider
    assert groups["User"] == "Organization"      # inside a group object
    assert groups["Stream"] == "Organization"    # nameless divider inside a group keeps the group
    assert groups["Opportunity"] is None         # group objects don't change the divider section


def test_flatten_ignores_junk():
    assert flatten_tab_list([None, 3, {"type": "divider"}, "_delimiter_", "A"]) == [
        {"type": "A", "group": None}]


# ----------------------------------------------------------------- pages ----

def test_page_entries(pages):
    c = pages["Contact"]
    assert c["label"] == "Contacts" and c["url"] == "#Contact" and c["is_record"] is True
    assert pages["Calendar"]["is_record"] is False
    assert "form_fields" not in pages["Calendar"]


def test_label_fallbacks(pages):
    assert pages["Stream"]["label"] == "Stream"              # scopeNames when no plural
    assert pages["Widget"]["label"] == "Widget"
    assert pages["Widget"]["label_source"] == "generated"    # not in I18n at all
    assert "label_source" not in pages["Contact"]
    assert humanize("MeetingScheduler") == "Meeting Scheduler"


def test_missing_layout_is_flagged(pages):
    assert pages["User"]["form_fields"] == []
    assert pages["User"]["layout_missing"] is True


# ---------------------------------------------------------------- fields ----

def test_layout_field_names_order_dedupe_and_empty_cells():
    layout = [{"rows": [[{"name": "a"}, False], [{"name": "b"}, {"name": "a"}]]},
              {"rows": [[{"name": "c"}]]}, "junk"]
    assert layout_field_names(layout) == ["a", "b", "c"]
    assert layout_field_names({"not": "a list"}) == []


def test_composite_parts_from_metadata(raw):
    settings, metadata, _, _, _ = raw
    assert composite_parts("name", "personName", metadata, settings) == [
        "salutationName", "firstName", "lastName"]   # no middle with firstLast
    assert composite_parts("name", "personName", metadata, {"personNameFormat": "firstMiddleLast"}) == [
        "salutationName", "firstName", "lastName", "middleName"]
    assert composite_parts("address", "address", metadata, settings) == [
        "addressStreet", "addressCity", "addressState", "addressCountry", "addressPostalCode"]
    assert composite_parts("billingAddress", "address", metadata, settings)[0] == "billingAddressStreet"
    assert composite_parts("amount", "currency", metadata, settings) == []   # not flagged composite


def test_contact_form_fields(pages):
    fields = pages["Contact"]["form_fields"]
    names = [f["name"] for f in fields]
    assert names == [
        "salutationName", "firstName", "lastName", "emailAddress",
        "addressStreet", "addressCity", "addressState", "addressCountry", "addressPostalCode",
        "phoneNumber", "accounts", "createdAt", "assignedUser", "teams",
    ]   # name/address expanded, duplicate emailAddress once, ghostField skipped, side panel last
    by = {f["name"]: f for f in fields}
    assert [n for n, f in by.items() if f["required"]] == ["lastName"]
    assert by["lastName"]["part_of"] == "name"
    assert by["addressCity"]["part_of"] == "address"
    assert by["salutationName"]["options"] == ["Mr.", "Ms."]   # empty option dropped
    assert by["emailAddress"]["label"] == "Email Address"      # entity label beats Global
    assert by["firstName"]["label"] == "First Name"            # Global fallback
    assert by["createdAt"]["read_only"] is True
    assert by["createdAt"]["label"] == "Created At"            # humanized fallback
    assert "options" not in by["firstName"]
    # side panel (layout/defaultSidePanel): ":assignedUser" -> assignedUser
    assert by["assignedUser"]["panel"] == "side" and by["assignedUser"]["link_to"] == "User"
    assert by["teams"]["type"] == "linkMultiple" and by["teams"]["link_to"] == "Team"
    assert by["teams"]["label"] == "Teams" and "panel" not in by["accounts"]


def test_with_side_panel_shapes():
    from app.knowledge.build_software_map import with_side_panel
    detail = [{"rows": [[{"name": "name"}]]}]
    out = with_side_panel(detail, [{"name": ":assignedUser"}, {"name": "teams"}, {"x": 1}])
    assert out[-1] == {"rows": [[{"name": "assignedUser"}], [{"name": "teams"}]], "cedric_side": True}
    assert with_side_panel(detail, []) == detail and with_side_panel(detail, {"bad": 1}) == detail


def test_field_entry_keys(pages):
    for f in pages["Account"]["form_fields"]:
        assert {"name", "label", "type", "required", "read_only"} <= set(f)
    by = {f["name"]: f for f in pages["Account"]["form_fields"]}
    assert by["type"]["options"] == ["Customer", "Partner"]
    assert by["industry"]["options"] == ["Banking", "Retail"]


def test_dynamic_logic_merged_logicdefs_wins(pages):
    by = {f["name"]: f for f in pages["Opportunity"]["form_fields"]}
    logic = by["name"]["dynamic_logic"]
    assert logic["required"]["conditionGroup"][0]["attribute"] == "accountId"   # from logicDefs
    assert "visible" in logic                                                   # kept from clientDefs
    assert by["name"]["required"] is False                                      # static flag unchanged
    assert by["amount"]["type"] == "currency" and by["amount"]["required"] is True
    assert "dynamic_logic" not in by["amount"]


def test_no_record_data(software):
    text = json.dumps(software)
    assert '"id"' not in text   # structure only: no record ids/values


# ----------------------------------------------------------------- store ----

def test_store_implements_protocol(store):
    assert isinstance(store, KnowledgeStore)


def test_list_pages(store):
    pages = store.list_pages()
    assert [p["type"] for p in pages][:4] == ["Home", "Contact", "Account", "Calendar"]
    assert all("form_fields" not in p for p in pages)


def test_get_page_info_lookups(store):
    assert store.get_page_info("Contact")["url"] == "#Contact"
    assert store.get_page_info("#Contact")["type"] == "Contact"
    assert store.get_page_info("contacts")["type"] == "Contact"   # label, case-insensitive
    assert store.get_page_info("Nope") is None
    assert "form_fields" in store.get_page_info("Contact")


def test_get_fields(store):
    assert [f["name"] for f in store.get_fields("Account")] == ["name", "type", "industry"]
    assert store.get_fields("Calendar") == []
    with pytest.raises(KeyError):
        store.get_fields("Nope")


def test_store_returns_copies(store):
    store.get_fields("Contact")[0]["name"] = "mutated"
    store.get_page_info("Contact")["label"] = "mutated"
    assert store.get_fields("Contact")[0]["name"] == "salutationName"
    assert store.get_page_info("Contact")["label"] == "Contacts"


def test_site_settings_only_whitelisted(store):
    site = store.site_settings()
    assert site["dateFormat"] == "DD.MM.YYYY"
    assert site["personNameFormat"] == "firstLast"
    assert "outboundEmailFromAddress" not in site and "tabList" not in site



# ------------------------------------------------------------ step 7 additions ----

def field(pages, t, n):
    return next(f for f in pages[t]["form_fields"] if f["name"] == n)


def test_options_by_reference_are_resolved(pages):
    f = field(pages, "Opportunity", "industry")
    assert f["options"] == ["Banking", "Retail"] and f["options_from"] == "Account.industry"
    assert f["option_labels"] == {"Banking": "Banking & Finance"}       # labels of the referenced field


def test_option_labels_keep_values(pages):
    f = field(pages, "Opportunity", "stage")
    assert f["options"] == ["prospecting", "closedWon"]                # stored values
    assert f["option_labels"] == {"prospecting": "Prospecting", "closedWon": "Closed Won"}
    assert "option_labels" not in field(pages, "Account", "type")      # labels equal values: omitted


def test_language_options_and_dynamic_options(pages):
    lang = field(pages, "Opportunity", "language")
    assert lang["options"] == ["en_US", "de_DE"]
    assert lang["option_labels"] == {"en_US": "English (US)", "de_DE": "German"}
    assert field(pages, "Opportunity", "entityType") == {**field(pages, "Opportunity", "entityType"),
                                                          "options_dynamic": True}


def test_link_targets(pages):
    assert field(pages, "Contact", "accounts")["link_to"] == "Account"
    assert field(pages, "Opportunity", "account")["link_to"] == "Account"
    assert field(pages, "Opportunity", "parent")["link_to_any_of"] == ["Account", "Contact"]


def test_defaults(pages):
    assert field(pages, "Opportunity", "stage")["default"] == "prospecting"
    assert field(pages, "Account", "industry")["default"] == "Retail"
    assert "default" not in field(pages, "Account", "type")            # empty default omitted
    close = field(pages, "Opportunity", "closeDate")
    assert close["default_dynamic"] is True and "default" not in close  # no JavaScript stored


def test_email_and_phone_multi_entry(pages):
    phone = field(pages, "Contact", "phoneNumber")
    assert phone["multiple"] is True
    assert phone["phone_types"] == ["Mobile", "Office", "Home"] and phone["default_phone_type"] == "Mobile"
    assert field(pages, "Contact", "emailAddress")["multiple"] is True


def test_help_text_and_part_labels(pages):
    assert field(pages, "Opportunity", "stage")["help"] == "How far the deal has progressed."
    assert field(pages, "Contact", "addressCity")["part_of_label"] == "Address"


def test_permissions_from_acl(pages):
    assert pages["Contact"]["permissions"] == {"create": "yes", "read": "all", "edit": "own", "delete": "no"}
    assert pages["Account"]["permissions"]["create"] == "no"
    assert pages["Calendar"]["permissions"] == {"access": True}
    assert "permissions" not in pages["Widget"]


def test_home_page_with_dashboard(software):
    home = software["pages"][0]
    assert home["type"] == "Home" and home["url"] == "#Home" and home["is_record"] is False
    assert home["dashboards"] == [{"name": "Homepage", "panels": ["Stream", "My Calendar"]}]


def test_no_secrets_or_record_data_from_app_user(software):
    text = json.dumps(software)
    assert "token" not in text and '"user"' not in text
