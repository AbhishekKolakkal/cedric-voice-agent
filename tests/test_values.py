"""Offline tests for app.browser.values (option matching, dates, link picking)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.browser.values import (  # noqa: E402
    iso_to_site_date,
    match_option,
    normalize,
    pick_link_candidate,
    site_date_to_iso,
)

SALUTATIONS = ["", "Mr.", "Ms.", "Mrs.", "Dr."]


# ----------------------------------------------------------------- enums ----

@pytest.mark.parametrize("said, expected", [
    ("Dr.", "Dr."), ("dr", "Dr."), ("DR", "Dr."), (" dr. ", "Dr."), ("doctor", "Dr."), ("Doctor", "Dr."),
    ("mr", "Mr."), ("mister", "Mr."), ("Mrs", "Mrs."), ("missus", "Mrs."), ("ms", "Ms."),
])
def test_salutation_matches(said, expected):
    assert match_option(said, SALUTATIONS) == expected


@pytest.mark.parametrize("said", ["Professor", "", "   ", "m", "x", "Sir"])
def test_salutation_no_match(said):
    assert match_option(said, SALUTATIONS) is None


def test_mr_is_not_ambiguous_with_mrs():
    # "mr" equals "Mr." exactly, even though "Mrs." also starts with "mr"
    assert match_option("mr", SALUTATIONS) == "Mr."


def test_unique_prefix_and_multiword():
    statuses = ["New", "Assigned", "In Process", "Converted", "Recycled", "Dead"]
    assert match_option("in process", statuses) == "In Process"
    assert match_option("in_process", statuses) == "In Process"
    assert match_option("conv", statuses) == "Converted"
    assert match_option("re", statuses) == "Recycled"
    assert match_option("d", statuses) is None             # single letter is too short


def test_ambiguous_prefix_is_rejected():
    assert match_option("ca", ["Call", "Cancelled", "Held"]) is None
    assert match_option("cal", ["Call", "Cancelled", "Held"]) == "Call"


def test_empty_option_never_matched():
    assert match_option("", ["", "A"]) is None
    assert match_option("none", ["", "A"]) is None


def test_normalize():
    assert normalize("  Dr.  ") == "dr"
    assert normalize("In_Process") == "in process"
    assert normalize("Stop & Shop") == "stop shop"


# ----------------------------------------------------------------- dates ----

@pytest.mark.parametrize("fmt, text", [
    ("MM/DD/YYYY", "03/14/1992"),
    ("DD/MM/YYYY", "14/03/1992"),
    ("DD.MM.YYYY", "14.03.1992"),
    ("YYYY-MM-DD", "1992-03-14"),
    ("D/M/YYYY", "14/3/1992"),
    ("DD MMM YYYY", "14 Mar 1992"),
    ("MMMM D, YYYY", "March 14, 1992"),
    ("YY-MM-DD", "92-03-14"),
])
def test_date_roundtrip(fmt, text):
    assert iso_to_site_date("1992-03-14", fmt) == text
    if "YY" in fmt and "YYYY" not in fmt:
        assert site_date_to_iso(text, fmt) == "2092-03-14"   # 2-digit years are ambiguous
    else:
        assert site_date_to_iso(text, fmt) == "1992-03-14"


def test_date_literal_text_in_brackets():
    assert iso_to_site_date("1992-03-14", "[Day] DD") == "Day 14"


@pytest.mark.parametrize("bad", ["1992-02-30", "14/03/1992", "1992-13-01", "", "yesterday"])
def test_invalid_iso_raises(bad):
    with pytest.raises(ValueError):
        iso_to_site_date(bad, "MM/DD/YYYY")


@pytest.mark.parametrize("text", ["", "1992-03-14", "13/14/1992", "02/30/1992", "3/14/1992 "])
def test_site_date_that_does_not_match(text):
    # strict format (MM needs 2 digits) and real calendar dates only
    assert site_date_to_iso(text, "MM/DD/YYYY") is None


# ----------------------------------------------------------------- links ----

def test_link_exact_match_wins_over_partials():
    names = ["Irving's Sport Goods", "Irving's Sport Goods Branch"]
    assert pick_link_candidate("irving's sport goods", names) == (
        "Irving's Sport Goods", ["Irving's Sport Goods"], "exact")


def test_link_exact_match_is_case_insensitive_only():
    assert pick_link_candidate("STOP & SHOP", ["Stop & Shop"]) == ("Stop & Shop", ["Stop & Shop"], "exact")
    # punctuation is NOT ignored: "Stop and Shop" is only a candidate, not a match
    assert pick_link_candidate("Stop Shop", ["Stop & Shop"]) == (None, ["Stop & Shop"], "partial")


def test_link_single_partial_match_needs_confirmation():
    assert pick_link_candidate("Stop", ["Stop & Shop"]) == (None, ["Stop & Shop"], "partial")


def test_link_several_partial_matches_are_ambiguous():
    assert pick_link_candidate("St", ["Stop & Shop", "Stratabiz"]) == (
        None, ["Stop & Shop", "Stratabiz"], "ambiguous")


def test_link_duplicate_exact_names_are_ambiguous():
    assert pick_link_candidate("Acme", ["Acme", "Acme", "Acme Ltd"]) == (None, ["Acme", "Acme"], "duplicate")


def test_link_no_match():
    assert pick_link_candidate("zzq", []) == (None, [], "none")
