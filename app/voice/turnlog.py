"""Per-utterance voice log: logs/voice-<id>.jsonl.

Every final transcript is one utterance. When the graph starts a run, the
utterances its input contains are merged into that run's "turn" record; any
earlier utterance that never reached the graph (e.g. LiveKit discarded it) is
written as a "dropped_turn" record. Each tool call keeps the screen errors from
its result.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable


def clock(t: float | None) -> str | None:
    """Unix time -> 'HH:MM:SS.mmm' (local)."""
    if not t:
        return None
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def parse_tool_result(text: str) -> dict:
    """Summary of a tool result string: ok/did/errors for screen data, else the rule/map text."""
    if text.startswith("SCREEN DATA"):
        try:
            data = json.loads(text.split("\n", 2)[1])
            screen = data.get("screen") or {}
            return {"ok": data.get("ok"), "did": data.get("did"),
                    "errors": screen.get("errors", []),
                    **({"notices": screen["notices"]} if screen.get("notices") else {}),
                    **({"needs_confirmation": data["needs_confirmation"]} if "needs_confirmation" in data else {})}
        except (IndexError, ValueError):
            pass
    if text.startswith("SKIPPED"):
        return {"ok": False, "did": "skipped (user interrupted)", "errors": []}
    return {"ok": None, "note": text.split("\n[App note]")[0][:300], "errors": []}


class TurnLog:
    def __init__(self, path: Path, state_getter: Callable[[], dict], final_reply: Callable[[dict], str],
                 now: Callable[[], float] = time.time):
        self.path = path
        self.state_getter = state_getter
        self.final_reply = final_reply
        self.now = now
        self.pending: list[dict] = []      # utterances not yet part of a run
        self.rec: dict | None = None       # the turn currently running / speaking
        self.speech_end: float | None = None
        self.last_transcript = 0.0
        self.n_events = 0

    # --- inputs -------------------------------------------------------------
    def user_started(self, t: float) -> None:
        # A new utterance begins: an older speech end (e.g. of a dropped "mm-hmm")
        # must not be used for it.
        self.speech_end = None

    def user_stopped(self, t: float) -> None:
        self.speech_end = t
        # LiveKit can deliver the (backdated) end-of-speech after the final
        # transcript; attach it to that utterance if it has none yet.
        target = self.pending[-1] if self.pending else (
            self.rec["utterances"][-1] if self.rec and self.rec["utterances"] else None)
        if target is not None and target.get("t_speech_end") is None and target["t_transcript"] >= t:
            target["t_speech_end"] = t
            self.speech_end = None

    def transcript(self, text: str, t: float) -> None:
        """A final transcript = one utterance."""
        # The VAD speech end belongs to this utterance only if it came after the
        # previous transcript; otherwise derive it later from LiveKit's EOU metrics.
        end = self.speech_end if self.speech_end and self.speech_end > self.last_transcript else None
        self.pending.append({"text": text, "t_speech_end": end, "t_transcript": t})
        self.speech_end = None
        self.last_transcript = t

    def eou_metrics(self, end_of_utterance_delay: float, transcription_delay: float) -> None:
        target = self.pending[-1] if self.pending else None
        if target is not None:
            target["eou"] = {"end_of_utterance_delay_ms": round(end_of_utterance_delay * 1000),
                             "transcription_delay_ms": round(transcription_delay * 1000)}
            target["eou_transcription_delay"] = transcription_delay

    def run_start(self, text: str) -> None:
        self.flush()
        run = _norm(text)
        merged = [u for u in self.pending if _norm(u["text"]) and _norm(u["text"]) in run]
        for u in self.pending:
            if u not in merged:
                self._write_dropped(u)
        self.pending = []
        self.rec = {"user": text, "utterances": merged, "t_run_start": self.now(), "tools": []}

    def tool_call(self, name: str, args: dict) -> None:       # called from the graph's thread
        if self.rec is not None:
            t = self.now()
            self.rec.setdefault("t_first_tool", t)
            self.rec["tools"].append({"name": name, "args": args, "_t_start": t})

    def tool_result(self, name: str, text: str) -> None:       # called from the graph's thread
        if self.rec is not None:
            for t in reversed(self.rec["tools"]):
                if t["name"] == name and "result" not in t:
                    t["result"] = parse_tool_result(text)
                    if "_t_start" in t:
                        t["duration_ms"] = round((self.now() - t.pop("_t_start")) * 1000)
                    break

    def agent_speaking(self, t: float) -> None:
        if self.rec is not None:
            self.rec.setdefault("t_first_audio", t)

    def interrupted(self, during: str) -> None:
        if self.rec is not None:
            self.rec.setdefault("interrupted", during)

    # --- outputs ------------------------------------------------------------
    def _write(self, record: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    @staticmethod
    def _speech_end(u: dict) -> tuple[float | None, str | None]:
        if u.get("t_speech_end"):
            return u["t_speech_end"], "vad"
        if u.get("t_transcript") and u.get("eou_transcription_delay") is not None:
            return u["t_transcript"] - u["eou_transcription_delay"], "livekit_eou"
        return None, None

    def _write_dropped(self, u: dict) -> None:
        end, _ = self._speech_end(u)
        self._write({"kind": "dropped_turn", "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "text": u["text"], "reason": "never reached the agent (not committed as a turn)",
                     "clock": {"speech_end": clock(end), "transcript": clock(u.get("t_transcript"))},
                     "livekit_eou": u.get("eou")})

    def flush(self) -> None:
        rec, self.rec = self.rec, None
        if not rec:
            return
        values = self.state_getter()
        events = values.get("events", [])
        last = rec["utterances"][-1] if rec["utterances"] else {}
        end, source = self._speech_end(last)

        def ms(t: float | None) -> int | None:
            return round((t - end) * 1000) if end and t else None

        self._write({
            "kind": "turn",
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "user": rec["user"],
            "utterances": [u["text"] for u in rec["utterances"]],
            "tool_calls": rec["tools"],
            "screen_errors": [e for t in rec["tools"] for e in (t.get("result") or {}).get("errors", [])],
            "reply": self.final_reply(values),
            "rule_events": events[self.n_events:],
            "interrupted": rec.get("interrupted"),
            "clock": {"speech_end": clock(end), "transcript": clock(last.get("t_transcript")),
                      "first_tool_call": clock(rec.get("t_first_tool")),
                      "first_audio": clock(rec.get("t_first_audio"))},
            "timings_ms": {"speech_end_to_transcript": ms(last.get("t_transcript")),
                           "speech_end_to_first_tool_call": ms(rec.get("t_first_tool")),
                           "speech_end_to_first_audio": ms(rec.get("t_first_audio")),
                           "speech_end_source": source},
            "livekit_eou": last.get("eou"),
            "state": {k: values.get(k) for k in ("phase", "record_type", "last_field", "user_confirmed",
                                                  "correction", "spelled", "awaiting_answer", "draft")},
        })
        self.n_events = len(events)

    def close(self) -> None:
        self.flush()
        for u in self.pending:
            self._write_dropped(u)
        self.pending = []
