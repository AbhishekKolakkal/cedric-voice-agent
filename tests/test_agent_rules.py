"""Offline tests for app.agent.rules."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agent.rules import build_expected, claims_saved, is_clear_yes, missing_required, summarize  # noqa: E402


@pytest.mark.parametrize("text", ["yes", "Yes!", "YES.", "save it", "Save it.", "go ahead", "correct",
                                  "yes please", "ok", "That's correct", "that’s correct", "create anyway"])
def test_clear_yes(text):
    assert is_clear_yes(text)


@pytest.mark.parametrize("text", ["wait, don't save yet", "no", "yes but change the email", "not yet",
                                  "yes, Rohan", "save it later", "hmm", "", "what is the accounts field for?",
                                  "no, Rohan", "yes no", "don't save it"])
def test_not_clear_yes(text):
    assert not is_clear_yes(text)


@pytest.mark.parametrize("reply", ["The contact has been saved.", "Saved!", "Done, Rohan Sharma is saved now.",
                                   "I've saved Rohan Sharma.", "Rohan Sharma was created successfully.",
                                   "Successfully saved the contact."])
def test_claims_saved(reply):
    assert claims_saved(reply)


@pytest.mark.parametrize("reply", ["Shall I save it?", "It is not saved yet.", "I haven't saved anything.",
                                   "I'll save it once you confirm.", "Nothing has been saved.",
                                   "What last name should I use?", "Should I save it before you add more?",
                                   "Done.", "Done, first name is Rohan.",
                                   "I can only change contacts we created in this session."])
def test_does_not_claim_saved(reply):
    assert not claims_saved(reply)


FIELDS = [
    {"name": "salutationName", "label": "Salutation", "type": "enum", "required": False},
    {"name": "firstName", "label": "First Name", "type": "varchar", "required": False},
    {"name": "lastName", "label": "Last Name", "type": "varchar", "required": True},
    {"name": "accounts", "label": "Accounts", "type": "linkMultiple", "required": False},
    {"name": "phoneNumber", "label": "Phone", "type": "phone", "required": False},
    {"name": "birthday", "label": "Birthday", "type": "date", "required": False},
    {"name": "createdAt", "label": "Created", "type": "datetime", "required": True, "read_only": True},
]


def test_build_expected_uses_only_comparable_filled_fields():
    draft = {
        "salutationName": {"value": "Dr.", "status": "filled"},
        "firstName": {"value": "Rohan", "status": "filled"},
        "lastName": {"value": "Sharma", "status": "filled"},
        "accounts": {"value": ["Stop & Shop"], "status": "filled"},      # link: not in API as-is
        "phoneNumber": {"value": "+1 555", "status": "filled"},         # may be reformatted
        "birthday": {"value": "03/14/1992", "status": "filled"},        # -> ISO
        "unknownField": {"value": "x", "status": "filled"},
    }
    assert build_expected(draft, FIELDS, "MM/DD/YYYY") == {
        "salutationName": "Dr.", "firstName": "Rohan", "lastName": "Sharma", "birthday": "1992-03-14"}


def test_build_expected_skips_failed_cleared_and_pending():
    draft = {
        "firstName": {"value": "Rahul", "status": "failed"},
        "lastName": {"value": "", "status": "cleared"},
        "accounts": {"value": "Stop", "status": "needs_confirmation"},
    }
    assert build_expected(draft, FIELDS, "MM/DD/YYYY") == {}


def test_missing_required_ignores_read_only():
    assert [f["name"] for f in missing_required({"firstName": "A"}, FIELDS)] == ["lastName"]
    assert missing_required({"lastName": "B"}, FIELDS) == []


def test_summarize_in_form_order():
    values = {"lastName": "Sharma", "firstName": "Rohan", "accounts": ["A", "B"], "birthday": ""}
    assert summarize(values, FIELDS) == "First Name: Rohan; Last Name: Sharma; Accounts: A, B"


from app.agent.rules import asks_to_save  # noqa: E402


@pytest.mark.parametrize("text", ["save it", "Save.", "please save the contact", "that's all", "I'm done",
                                  "ok save it now", "submit it"])
def test_asks_to_save(text):
    assert asks_to_save(text)


@pytest.mark.parametrize("text", ["wait, don't save yet", "do not save", "add a contact named Priya Nair",
                                  "yes", "save it later", "no", "hold on, not done", ""])
def test_does_not_ask_to_save(text):
    assert not asks_to_save(text)


# ------------------------------------------------------- bare corrections ----
from app.agent.rules import bare_correction_value, despell, resolve_correction, same_value  # noqa: E402

LABELS = ["Salutation", "First Name", "Last Name", "Email", "Accounts"]


@pytest.mark.parametrize("text, value", [
    ("no, Rohan", "Rohan"), ("No Rohan.", "Rohan"), ("nope, it's Rohan", "Rohan"),
    ("actually Rohan", "Rohan"), ("sorry, I said Rohan", "Rohan"), ("no, R-O-H-A-N", "Rohan"),
    ("no no, Rohan", "Rohan"), ("I meant Mueller", "Mueller"), ("no, r o h a n", "Rohan"),
])
def test_bare_correction_value(text, value):
    assert bare_correction_value(text, LABELS) == value


@pytest.mark.parametrize("text", [
    "no, the first name is Rohan",      # names a field: the model decides
    "no, last name Rohan", "no", "no, don't save", "nope, cancel", "Rohan",  # no correction marker
    "actually, can you add an email address for her please",                # too long
    "no, his name is Rohan",            # generic field word
])
def test_not_bare_correction(text):
    assert bare_correction_value(text, LABELS) is None


def test_despell():
    assert despell("M-U-E-L-L-E-R") == "Mueller"
    assert despell("m.u.e.l.l.e.r") == "Mueller"
    assert despell("Rohan") == "Rohan"
    assert despell("St. Louis") == "St. Louis"


def test_rahul_rohan_goes_to_first_name():
    field, ranking = resolve_correction("Rohan", {"firstName": "Rahul", "lastName": "Sharma"})
    assert field == "firstName"
    assert ranking[0][0] == "firstName" and ranking[0][1] > ranking[1][1]


def test_last_name_correction():
    assert resolve_correction("Sharman", {"firstName": "Rahul", "lastName": "Sharma"})[0] == "lastName"
    assert resolve_correction("Smyth", {"lastName": "Smith"})[0] == "lastName"   # single candidate


def test_unclear_correction_asks():
    assert resolve_correction("Anna", {"firstName": "Ann", "lastName": "Anne"})[0] is None
    assert resolve_correction("Lee", {"firstName": "Kim", "lastName": "Park"})[0] is None   # nothing similar
    assert resolve_correction("Lee", {})[0] is None


def test_correction_compares_only_text_values():
    field, _ = resolve_correction("Rohan", {"firstName": "Rahul", "accounts": ["Rohan Inc"]})
    assert field == "firstName"


def test_same_value():
    assert same_value("rohan", "Rohan") and same_value("R-O-H-A-N", "Rohan")
    assert not same_value("Rahul", "Rohan")
