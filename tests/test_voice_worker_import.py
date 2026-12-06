"""Importing the worker registers every LiveKit plugin on the main thread.

Console mode runs the job on a separate thread, where registering a plugin
raises "Plugins must be registered on the main thread". So all plugins the job
uses must be registered by the module import alone, without starting a job.
"""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_worker_import_registers_plugins_on_main_thread():
    assert threading.current_thread() is threading.main_thread()
    import app.voice.worker  # noqa: F401
    from livekit.agents import Plugin

    titles = {p.title for p in Plugin.registered_plugins}
    assert {"livekit.plugins.assemblyai", "livekit.plugins.silero", "livekit.plugins.langchain"} <= titles


def test_building_stt_and_tts_in_a_job_thread_does_not_register_plugins():
    """What console mode does: build the providers on a non-main thread."""
    import app.voice.worker  # noqa: F401  (registers plugins on the main thread)
    from livekit.agents import Plugin
    from app.voice.providers import build_stt, build_tts

    before = len(Plugin.registered_plugins)
    errors: list[BaseException] = []

    def job():
        try:
            build_stt()
            build_tts()
        except BaseException as exc:   # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=job)
    t.start()
    t.join()
    assert not errors, errors
    assert len(Plugin.registered_plugins) == before


def test_llm_provider_imported_at_module_level():
    import app.voice.worker  # noqa: F401
    assert "langchain_anthropic" in sys.modules and "anthropic" in sys.modules


def test_interruptions_are_vad_with_one_word_and_no_preemptive_generation():
    from app.voice.worker import TURN_HANDLING
    assert TURN_HANDLING["interruption"] == {"enabled": True, "mode": "vad", "min_words": 1}
    assert TURN_HANDLING["preemptive_generation"] == {"enabled": False}
    assert TURN_HANDLING["turn_detection"] == "stt"
