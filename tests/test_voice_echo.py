"""Offline tests for the echo guard, using transcripts from a real session
(logs/voice-20261206-004006.jsonl) where the agent heard its own voice."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.voice.echo import TAIL_SECONDS, EchoGuard, echo_score  # noqa: E402

# (what the STT heard, what the agent was saying)
REAL_ECHOES = [
    ("I've entered first name.", "I've entered first name Pushpa and last name MUUMLOUTLLER, going by your spelled-out letters."),
    ("Thanks for", "Thanks, both first name Pushpa and last name MUUMLOUTLLER are filled in on the form."),
    ("You're welcome.", "You're welcome. Do you want to add anything else to the contact, or save it?"),
    ("Okay.", "Okay, the contact stays as a draft for now."),
    ("Drafted first.", "The draft is still open with the first and last name filled in."),
    ("Understood.", "Understood, I'll leave the contact as a draft until you ask me to save it."),
    ("Got it. Contact", "Got it. The contact remains an unsaved draft."),
    ("Is there anything", "Is there anything you want to change on the contact, or do you want me to save it?"),
    ("First in line.", "The contact has only first and last name so far. Tell me any other details "
                       "you'd like added, such as email, phone, or company."),
]

REAL_USER = [
    ("Create a contact. First name Pushpa, spelled P-U-S-H-P-A, and last name Muller.",
     "Hi, I'm Cedric. What would you like to do in the CRM?"),
    ("wait, don't save", "Here's the draft: First Name Rohan, Last Name Sharma. Should I save it?"),
    ("no, Rohan", "I've started a new contact for Rahul Sharma."),
    ("stop", "The contact has only first and last name so far."),
    ("cancel the form", "I've filled in the first name Priya and last name Nair."),
]


@pytest.mark.parametrize("heard, said", REAL_ECHOES)
def test_real_echoes_are_detected(heard, said):
    assert echo_score(heard, said) >= 0.6


@pytest.mark.parametrize("heard, said", REAL_USER)
def test_real_user_speech_is_kept(heard, said):
    assert echo_score(heard, said) < 0.6


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_guard_only_active_while_speaking_and_shortly_after():
    clock = Clock()
    g = EchoGuard(clock=clock)
    g.agent_text("Okay, the contact stays as a draft for now.")
    assert g.is_echo("Okay.") == (False, 0.0)          # agent not speaking yet
    g.agent_started()
    assert g.is_echo("Okay.")[0]
    g.agent_stopped()
    clock.t += TAIL_SECONDS - 0.1
    assert g.is_echo("Okay.")[0]                       # late transcript of the tail
    clock.t += 0.5
    assert not g.is_echo("Okay.")[0]                   # user's own "okay" later is kept


def test_barge_in_with_new_words_is_kept():
    g = EchoGuard()
    g.agent_text("Here's the draft: First Name Rohan, Last Name Sharma. Should I save it?")
    g.agent_started()
    assert not g.is_echo("wait, don't save")[0]
    assert not g.is_echo("change the email instead")[0]


# ------------------------------------------------------------- backchannel ----
from app.voice.echo import is_backchannel  # noqa: E402


@pytest.mark.parametrize("text", ["mm-hmm", "Mm-hmm.", "uh-huh", "Uh huh", "okay", "Okay.", "OK",
                                  "yeah", "Yeah, yeah.", "right", "Right.", "mhm", "okay yeah"])
def test_backchannel(text):
    assert is_backchannel(text)


@pytest.mark.parametrize("text", ["Stop. Save it.", "okay stop", "yeah but change the email", "wait",
                                  "no", "yes", "right, cancel it", "Okay, cancel the form.", ""])
def test_not_backchannel(text):
    assert not is_backchannel(text)
