"""Offline tests: aliases, capabilities and field lookups in the knowledge store,
using the fixture map plus the repository's knowledge/aliases.yaml and
knowledge/capabilities.yaml."""
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.knowledge.build_software_map import main as build_map  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore, KnowledgeStore  # noqa: E402
from app.voice.providers import keyterms  # noqa: E402


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    out = tmp_path_factory.mktemp("k") / "software.json"
    build_map(["--raw", str(ROOT / "tests/fixtures/espo_raw"), "--out", str(out)])
    return JsonKnowledgeStore(out)


@pytest.fixture(scope="module")
def real():
    return JsonKnowledgeStore()      # the real knowledge/software.json


def test_protocol(store):
    assert isinstance(store, KnowledgeStore)


@pytest.mark.parametrize("name, type_", [
    ("Contact", "Contact"), ("contacts", "Contact"), ("#Contact", "Contact"), ("people", "Contact"),
    ("the people page", "Contact"), ("companies", "Account"), ("Company", "Account"),
    ("deals", "Opportunity"), ("home", "Home"), ("dashboard", "Home"), ("Home page", "Home"),
])
def test_resolve_page_by_type_label_alias(store, name, type_):
    assert store.resolve_page(name) == type_


def test_unknown_page(store):
    assert store.resolve_page("spaceships") is None and store.get_page_info("spaceships") is None


@pytest.mark.parametrize("rt, field, name", [
    ("Contact", "lastName", "lastName"), ("contacts", "Last Name", "lastName"), ("people", "surname", "lastName"),
    ("Contact", "mobile", "phoneNumber"), ("Contact", "zip", "addressPostalCode"),
    ("Contact", "company", "accounts"),          # Contact-specific alias wins over "*"
    ("deals", "value", "amount"), ("Opportunity", "close date", "closeDate"),
])
def test_get_field_info_by_name_label_alias(store, rt, field, name):
    info = store.get_field_info(rt, field)
    assert info is not None and info["name"] == name


def test_field_alias_only_if_field_exists(store):
    assert store.get_field_info("Account", "mobile") is None       # Account has no phone in the fixture


def test_capabilities(store):
    assert store.capabilities("Contact") == {"open": "can_do", "explain": "can_do", "create": "can_do",
                                             "fill": "can_do", "edit": "can_do", "delete": "can_explain"}
    deals = store.capabilities("deals")
    assert deals["open"] == "can_do" and deals["create"] == "can_explain" and deals["fill"] == "can_explain"
    assert store.capabilities("Home")["open"] == "can_do"


def test_list_pages_has_aliases_and_capabilities(store):
    pages = {p["type"]: p for p in store.list_pages()}
    assert "people" in pages["Contact"]["aliases"]
    assert pages["Contact"]["cedric_can"]["create"] == "can_do"
    assert "form_fields" not in pages["Contact"] and "dashboards" not in pages["Home"]


def test_aliases_yaml_points_at_real_pages_and_fields(real):
    """Every alias in knowledge/aliases.yaml must resolve against the real map."""
    data = yaml.safe_load((ROOT / "knowledge/aliases.yaml").read_text())
    for type_, names in data["pages"].items():
        for n in names:
            assert real.resolve_page(n) == type_, (n, type_)
    for scope, mapping in data["fields"].items():
        if scope == "*":
            continue
        for alias, fname in mapping.items():
            info = real.get_field_info(scope, alias)
            assert info and info["name"] == fname, (scope, alias)
    assert real.get_field_info("Contact", "mobile")["name"] == "phoneNumber"


def test_keyterms_within_100_and_include_aliases(real):
    terms = keyterms(real)
    assert len(terms) <= 100
    for t in ("Contacts", "Last Name", "mobile", "zip", "deals", "companies", "people"):
        assert t in terms, t
    assert not ("deal" in terms and "deals" in terms)             # one form per word
