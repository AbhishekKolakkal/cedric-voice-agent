"""Offline tests for decoding spelled names and the letter-by-letter read-back."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agent.rules import (  # noqa: E402
    decode_spelled, letters_readback, pending_yes_no_question, spelled_conflict,
)


def values(text):
    return [d["value"] for d in decode_spelled(text)]


@pytest.mark.parametrize("text, expected", [
    # live transcripts: the STT spelled out the word "umlaut" as letters
    ("Last name Muller, M-U-U-M-L-A-U-L-L-E-R.", ["Müller"]),
    ("Last name Mueller, M-U-U-M-L-A-U-T-L-L-E-R.", ["Müller"]),
    ("First name Pushpa, spelled P-U-S-H-P-A.", ["Pushpa"]),
    # "u umlaut" said as words
    ("M U umlaut L L E R", ["Müller"]),
    ("M, U umlaut, L, L, E, R", ["Müller"]),
    ("S C H O umlaut N", ["Schön"]),
    ("B A umlaut R", ["Bär"]),
    # double, capital, dash, space
    ("M U umlaut double L E R", ["Müller"]),
    ("capital M C capital D O N A L D", ["McDonald"]),
    ("S M I T H dash J O N E S", ["Smith-Jones"]),
    ("S M I T H hyphen J O N E S", ["Smith-Jones"]),
    ("A N N space M A R I E", ["Ann Marie"]),
    ("R-O-H-A-N", ["Rohan"]),
    # two names in one message
    ("first name P-U-S-H-P-A, last name M U umlaut double L E R", ["Pushpa", "Müller"]),
])
def test_decode(text, expected):
    assert values(text) == expected


@pytest.mark.parametrize("text", [
    "create a contact named Ann", "I want a contact", "Is A the first letter?", "u umlaut",
    "no, Rohan", "save it", "A B",   # fewer than 3 letters is not a spelling
])
def test_not_spelled(text):
    assert values(text) == []


def test_readback():
    assert letters_readback("Müller") == "M, U umlaut, L, L, E, R"
    assert letters_readback("McDonald") == "M, C, capital D, O, N, A, L, D"
    assert letters_readback("Smith-Jones") == "S, M, I, T, H, dash, J, O, N, E, S"
    assert letters_readback("Ann Marie") == "A, N, N, space, M, A, R, I, E"


def test_spelled_conflict_catches_mangled_values():
    spelled = decode_spelled("Last name Muller, M-U-U-M-L-A-U-L-L-E-R.")
    assert spelled_conflict("Muumlauller", spelled) == "Müller"     # raw letters (live failure)
    assert spelled_conflict("Muller", spelled) == "Müller"          # umlaut dropped
    assert spelled_conflict("MÜLLER", spelled) == "Müller"          # wrong case
    assert spelled_conflict("Müller", spelled) is None               # exact: fine
    assert spelled_conflict("Pushpa", spelled) is None               # a different value: fine


@pytest.mark.parametrize("reply, question", [
    ("Your draft is still open. Should I discard it and create Rahul Sharma?",
     "Should I discard it and create Rahul Sharma?"),
    ("I spelled Müller: M, U umlaut, L, L, E, R. Is that right?", "Is that right?"),
    ("Did you mean Stop & Shop?", "Did you mean Stop & Shop?"),
    ("Done. Anything else, like email or phone?", None),
    ("What last name should I use?", None),
    ("The draft is open.", None),
])
def test_pending_yes_no_question(reply, question):
    assert pending_yes_no_question(reply) == question
