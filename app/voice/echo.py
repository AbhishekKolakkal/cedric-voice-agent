"""Echo guard: drop transcripts that are the agent hearing its own voice.

With speakers and a microphone in the same room, the agent's speech comes back
through the mic and the STT transcribes it ("Thanks for", "Got it. Contact"...),
which LiveKit then treats as the user interrupting. The guard compares each
transcript that arrives while the agent is speaking (or shortly after) with
what the agent is saying, word by word, allowing for mis-hearings.

Pure logic here; the worker feeds it the agent's speech and the clock.
"""
from __future__ import annotations

import re
import time
from difflib import SequenceMatcher

TAIL_SECONDS = 2.0        # transcripts can arrive this long after the agent stops
WORD_MATCH = 0.75         # per-word similarity that counts as "the same word"
ECHO_RATIO = 0.6          # share of transcript words found in the agent's speech


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", ""))


def _word_in(w: str, pool: set[str]) -> bool:
    if w in pool:
        return True
    return any(SequenceMatcher(None, w, p).ratio() >= WORD_MATCH for p in pool if abs(len(p) - len(w)) <= 3)


def echo_score(transcript: str, agent_text: str) -> float:
    """Share of the transcript's words that appear (fuzzily) in the agent's text."""
    t = words(transcript)
    pool = set(words(agent_text))
    if not t or not pool:
        return 0.0
    return sum(_word_in(w, pool) for w in t) / len(t)


class EchoGuard:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.speaking_text = ""          # what the agent is saying now / said last
        self.speaking = False
        self.stopped_at = 0.0

    def agent_text(self, text: str) -> None:
        """Text the agent is about to speak (reply or greeting)."""
        self.speaking_text = text

    def agent_started(self) -> None:
        self.speaking = True

    def agent_stopped(self) -> None:
        if self.speaking:
            self.speaking = False
            self.stopped_at = self.clock()

    def active(self) -> bool:
        return self.speaking or (self.clock() - self.stopped_at) <= TAIL_SECONDS

    def is_echo(self, transcript: str) -> tuple[bool, float]:
        if not self.active() or not self.speaking_text:
            return False, 0.0
        score = echo_score(transcript, self.speaking_text)
        return score >= ECHO_RATIO, round(score, 2)


# Backchannel: listening noises that must not interrupt the agent when they are
# all the user said ("mm-hmm", "uh-huh", "okay", "yeah", "right").
BACKCHANNEL_WORDS = {"mm", "hmm", "mhm", "mmhmm", "mmhm", "hm", "uh", "huh", "uhhuh", "okay", "ok",
                     "yeah", "right"}


def is_backchannel(transcript: str) -> bool:
    """True if the transcript contains nothing but backchannel words."""
    raw = (transcript or "").lower().replace("-", " ")
    w = re.findall(r"[a-z]+", raw)
    joined = "".join(w)
    if joined in BACKCHANNEL_WORDS:        # "mm-hmm" -> "mmhmm", "uh-huh" -> "uhhuh"
        return True
    return bool(w) and all(x in BACKCHANNEL_WORDS for x in w)
