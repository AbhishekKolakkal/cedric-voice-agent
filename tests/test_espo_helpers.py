"""Offline tests for the pure helpers in app.browser.espo (no browser needed)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.browser.espo import (  # noqa: E402
    expected_display_name,
    is_allowed_url,
    valid_field_name,
    valid_record_type,
    values_match,
)

HOST = "demo.us.espocrm.com"


def test_allows_demo_urls():
    assert is_allowed_url("https://demo.us.espocrm.com/", HOST)
    assert is_allowed_url("https://demo.us.espocrm.com/?l=en_GB#Contact/view/abc", HOST)
    assert is_allowed_url("https://DEMO.us.espocrm.com/api/v1/Contact", HOST)


def test_refuses_other_urls():
    for url in [
        "https://example.com/",
        "http://demo.us.espocrm.com/",                 # not https
        "https://demo.us.espocrm.com.evil.com/",       # suffix trick
        "https://evil.com/?u=https://demo.us.espocrm.com",
        "https://demo.us.espocrm.com@evil.com/",       # userinfo trick
        "https://espocrm.com/",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "",
    ]:
        assert not is_allowed_url(url, HOST), url


def test_record_type_validation():
    assert valid_record_type("Contact")
    assert valid_record_type("Opportunity")
    for bad in ["contact", "Contact/create", "Contact#x", "../Contact", "", "Contact view"]:
        assert not valid_record_type(bad), bad


def test_field_name_validation():
    assert valid_field_name("firstName")
    assert valid_field_name("emailAddress")
    for bad in ['x"]', "first name", "", "1abc", "a[b]"]:
        assert not valid_field_name(bad), bad


def test_expected_display_name():
    assert expected_display_name({"firstName": "Test", "lastName": "Agent 1"}) == "Test Agent 1"
    assert expected_display_name({"lastName": "Solo"}) == "Solo"
    assert expected_display_name({"name": "Given", "firstName": "x"}) == "Given"
    assert expected_display_name({}) == ""


def test_values_match():
    assert values_match("emailAddress", "A@Example.com", "a@example.com")
    assert values_match("lastName", "Agent ", "Agent")
    assert not values_match("lastName", "agent", "Agent")
    assert values_match("description", None, "")
