"""Speech-to-text and text-to-speech from config.yaml (swap providers there).

    stt: {provider: assemblyai, model: ..., language: en, min_turn_silence_ms, max_turn_silence_ms}
    tts: {provider: assemblyai, model: ..., language: en}

Plugins are imported inside the builders so other providers can be swapped in,
but they must already have been imported (and so registered) on the main
thread: app/voice/worker.py imports them at module level. Importing a plugin
for the first time here, inside a job thread, raises
"Plugins must be registered on the main thread".

Key terms for recognition come from the software map: menu page labels and the
Contact form's field labels (at most voice.max_keyterms, default 100).
"""
from __future__ import annotations

from typing import Any

from app.config import load_config
from app.knowledge.store import JsonKnowledgeStore, KnowledgeStore


def keyterms(store: KnowledgeStore, max_terms: int = 100) -> list[str]:
    """Page labels, then Contact field labels, then spoken aliases, capped."""
    terms: list[str] = [p["label"] for p in store.list_pages()]
    try:
        terms += [f["label"] for f in store.get_fields("Contact")]
    except KeyError:
        pass
    terms += list(getattr(store, "spoken_names", lambda: [])())
    def stem(t: str) -> str:
        t = t.lower().strip()
        return t[:-1] if t.endswith("s") and not t.endswith("ss") else t

    seen: dict[str, None] = {}
    stems: set[str] = set()
    for t in terms:
        t = t.strip()
        # one form per word: "deal"/"deals", "ticket"/"tickets" add nothing for recognition
        if t and stem(t) not in stems:
            seen[t] = None
            stems.add(stem(t))
    return list(seen)[:max_terms]


def build_stt(config: dict | None = None, store: KnowledgeStore | None = None) -> Any:
    config = config or load_config()
    cfg = config["stt"]
    provider = cfg.get("provider", "assemblyai")
    if provider == "assemblyai":
        from livekit.plugins import assemblyai

        kwargs: dict[str, Any] = {"model": cfg["model"]}
        if cfg.get("language"):
            kwargs["language_codes"] = [cfg["language"]]   # language_code is deprecated
        if cfg.get("min_turn_silence_ms") is not None:
            kwargs["min_turn_silence"] = int(cfg["min_turn_silence_ms"])
        if cfg.get("max_turn_silence_ms") is not None:
            kwargs["max_turn_silence"] = int(cfg["max_turn_silence_ms"])
        if cfg.get("voice_focus"):
            kwargs["voice_focus"] = cfg["voice_focus"]
            if cfg.get("voice_focus_threshold") is not None:
                kwargs["voice_focus_threshold"] = float(cfg["voice_focus_threshold"])
        terms = keyterms(store or JsonKnowledgeStore(), config.get("voice", {}).get("max_keyterms", 100))
        if terms:
            kwargs["keyterms_prompt"] = terms
        return assemblyai.STT(**kwargs)
    raise ValueError(f"unsupported stt provider {provider!r}")


def build_tts(config: dict | None = None) -> Any:
    config = config or load_config()
    cfg = config["tts"]
    provider = cfg.get("provider", "assemblyai")
    if provider == "assemblyai":
        from livekit.plugins import assemblyai

        kwargs: dict[str, Any] = {"model": cfg["model"]}
        if cfg.get("language"):
            kwargs["language"] = cfg["language"]
        return assemblyai.TTS(**kwargs)
    raise ValueError(f"unsupported tts provider {provider!r}")
