"""Voice agent: LiveKit AgentSession + AssemblyAI STT/TTS + Silero VAD + our LangGraph graph.

Run locally with your microphone and speakers:
    .venv/bin/python -m app.voice.worker console
Or connect through LiveKit (Agents Playground / your own room):
    .venv/bin/python -m app.voice.worker dev

Saving is disabled in code for this step (config voice.allow_save: false).
Each user turn is logged to logs/voice-<time>.jsonl with the final transcript,
tool calls, reply, rule events and timings measured from the end of speech.
"""
from __future__ import annotations

import asyncio
import json
import os
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

from app.config import ROOT, load_config, video_enabled

load_dotenv(ROOT / ".env")

from livekit import rtc  # noqa: E402
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, JobProcess, cli  # noqa: E402

# LiveKit plugins must register on the main thread, i.e. when this module loads.
# Console mode runs the job on another thread, so nothing may import a plugin
# for the first time inside the job. Any provider added to providers.py must
# also be imported here.
from livekit.plugins import assemblyai, langchain, silero  # noqa: E402,F401

# Heavy imports that would otherwise happen on first use inside the job and
# block the event loop (~1.7 s): the LLM provider package and its SDK.
import anthropic  # noqa: E402,F401
import langchain_anthropic  # noqa: E402,F401

from app.agent.browser_worker import BrowserWorker  # noqa: E402
from app.agent.graph import build_graph, final_reply  # noqa: E402
from app.agent.llm import make_llm  # noqa: E402
from app.agent.tools import ToolContext  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402
from app.voice.adapter import CedricLLM  # noqa: E402
from app.voice.echo import EchoGuard, is_backchannel  # noqa: E402
from app.voice.now import NowTracker  # noqa: E402
from app.voice.turnlog import TurnLog, clock  # noqa: E402
from app.voice.video_launcher import VideoLauncher  # noqa: E402
from app.voice.visitor_rpc import VisitorRpc  # noqa: E402
from app.agent.control import VisitorControl  # noqa: E402
from app.voice.providers import build_stt, build_tts  # noqa: E402

log = logging.getLogger("cedric.voice")
from app.agent.graph import FIRST_LESSON  # noqa: E402
from app.knowledge.lessons import greeting as lesson_greeting, load_lessons  # noqa: E402

GREETING = lesson_greeting(load_lessons(), FIRST_LESSON)   # proposes the first lesson
TIME_UP = "We've reached the ten-minute limit for this demo. Thanks for trying it, goodbye!"
VISITOR_GRACE_S = 15             # after the last visitor leaves, wait this long for a reconnect
NOW_TOPIC = "cedric.now"          # agent -> page: the NOW card (JSON)
CONTROL_TOPIC = "cedric.control"  # page -> agent: {"action": "pause" | "resume"}
TURN_TOPIC = "cedric.turn"        # agent -> page: {"type": "turn", "turn", "task", "viewport", "available"}
VIDEO_TOPIC = "cedric.video"      # agent -> page: {"type": "video", "state": starting|live|unavailable|off}
INPUT_RPC = "cedric.input"        # page -> agent RPC: one click / scroll / key on the CRM video
TURN_RPC = "cedric.turn"          # page -> agent RPC: {"turn": "visitor" | "cedric"} (the turn button)

TURN_HANDLING = {
    "turn_detection": "stt",                        # AssemblyAI decides end of turn
    # "vad": any speech with at least one (non-echo, non-backchannel) transcribed
    # word interrupts the agent, predictably. The adaptive detector dropped a
    # clear "Stop. Save it." in a live test. min_words >= 1 also means echo and
    # backchannels dropped in CedricAgent.stt_node can neither pause nor
    # interrupt (with 0, raw VAD activity alone would).
    "interruption": {"enabled": True, "mode": "vad", "min_words": 1},
    # Never run the graph on a guessed transcript: it drives a real browser.
    "preemptive_generation": {"enabled": False},
}


class EventLog:
    """Every transcript (partial and final, kept or dropped as echo) and every
    stretch of agent speech, with clock times, one JSON object per line."""

    def __init__(self, path: Path):
        self.path = path

    def write(self, kind: str, t: float | None = None, **fields: Any) -> None:
        t = t or time.time()
        rec = {"t": clock(t), "unix": round(t, 3), "kind": kind, **fields}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


class CedricAgent(Agent):
    """Drops STT results that are the agent's own voice coming back through the mic.

    Filtering here (before LiveKit sees the text) also prevents echo from
    pausing or interrupting the agent, because interruptions require at least
    one transcribed word (turn_handling interruption.min_words >= 1).
    """

    def __init__(self, guard: EchoGuard, events: EventLog):
        super().__init__(instructions="Replies are produced by the LangGraph agent.")
        self.guard, self.events = guard, events

    async def stt_node(self, audio, model_settings):  # type: ignore[override]
        from livekit.agents import stt as lk_stt
        async for ev in Agent.default.stt_node(self, audio, model_settings):
            if isinstance(ev, lk_stt.SpeechEvent) and ev.type in (
                    lk_stt.SpeechEventType.INTERIM_TRANSCRIPT, lk_stt.SpeechEventType.FINAL_TRANSCRIPT,
                    lk_stt.SpeechEventType.PREFLIGHT_TRANSCRIPT) and ev.alternatives:
                text = ev.alternatives[0].text.strip()
                if text:
                    echo, score = self.guard.is_echo(text)
                    # Backchannel only while the agent is talking: afterwards "okay"
                    # or "yeah" is a real answer.
                    backchannel = not echo and self.guard.speaking and is_backchannel(text)
                    self.events.write("transcript", final=ev.type == lk_stt.SpeechEventType.FINAL_TRANSCRIPT,
                                      text=text, during_agent_speech=self.guard.active(),
                                      echo_score=score, dropped_as_echo=echo,
                                      dropped_as_backchannel=backchannel)
                    if echo or backchannel:
                        continue
            yield ev


def prewarm(proc: JobProcess) -> None:
    """Runs once per process before any job: load the VAD model here, not in the job."""
    proc.userdata["vad"] = silero.VAD.load()


_VOICE_CFG = load_config().get("voice", {})
MAX_SESSIONS = int(_VOICE_CFG.get("max_sessions", 0) or 0)   # 0 = no limit (dev)


def session_load(server: AgentServer) -> float:
    """Each session counts 1/MAX_SESSIONS; at 1.0 the worker reports itself full,
    so LiveKit stops dispatching to it (accepted-but-starting jobs count too)."""
    return len(server.active_jobs) / MAX_SESSIONS if MAX_SESSIONS else 0.0


def recording_options(job_enable_recording: bool, record_audio: bool) -> bool | dict:
    """Observability: never turn on more than the project enables; audio only if allowed."""
    if not job_enable_recording:
        return False
    return True if record_audio else {"audio": False}


server = AgentServer(
    setup_fnc=prewarm,                       # Silero VAD loaded once per process, before any job
    **({"load_fnc": session_load, "load_threshold": 1.0, "num_idle_processes": MAX_SESSIONS}
       if MAX_SESSIONS else {}),
)


# CEDRIC_AGENT_NAME (unset in production): only explicitly dispatched jobs, e.g.
# for measuring a local container while another worker serves the same project.
@server.rtc_session(agent_name=os.environ.get("CEDRIC_AGENT_NAME", ""))
async def entrypoint(ctx: JobContext) -> None:
    config = load_config()
    voice_cfg = config.get("voice", {})
    store = JsonKnowledgeStore()
    browser = BrowserWorker(headless=bool(config.get("browser", {}).get("headless", False)))
    tool_ctx = ToolContext(worker=browser, store=store, allow_save=bool(voice_cfg.get("allow_save", False)))
    graph = build_graph(make_llm(config), tool_ctx)   # provider package already imported above

    thread_id = f"voice-{time.strftime('%Y%m%d-%H%M%S')}"
    graph_config = {"configurable": {"thread_id": thread_id},
                    "recursion_limit": config.get("agent", {}).get("recursion_limit", 40)}
    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    turns = TurnLog(logs / f"{thread_id}.jsonl", lambda: graph.get_state(graph_config).values, final_reply)
    events = EventLog(logs / f"{thread_id}.events.jsonl")
    guard = EchoGuard()
    now_tracker = NowTracker(store)
    main_loop = asyncio.get_running_loop()

    async def send_now(payload: dict) -> None:
        try:
            await ctx.room.local_participant.send_text(json.dumps(payload, ensure_ascii=False),
                                                       topic=NOW_TOPIC)
        except Exception as exc:          # the NOW card must never break the session
            log.debug("NOW update not sent: %s", exc)

    def publish_now(payload: dict) -> None:
        # tool callbacks run on the graph's thread: hand over to the event loop
        main_loop.call_soon_threadsafe(lambda: main_loop.create_task(send_now(payload)))

    def on_tool_call(name: str, args: dict) -> None:
        turns.tool_call(name, args)
        publish_now(now_tracker.tool_started(name, args))

    def on_tool_result(name: str, text: str) -> None:
        turns.tool_result(name, text)
        publish_now(now_tracker.tool_finished(name, text))

    def on_lesson(view: dict | None) -> None:
        events.write("lesson", header=view["header"] if view else None)
        publish_now(now_tracker.set_lesson(view))

    tool_ctx.on_lesson = on_lesson
    tool_ctx.on_tool_call = on_tool_call
    tool_ctx.on_tool_result = on_tool_result

    def on_reply(text: str) -> None:
        guard.agent_text(text)
        events.write("agent_reply_text", text=text)

    llm = CedricLLM(graph, config=graph_config, cancel=tool_ctx.cancel, on_run_start=turns.run_start,
                    on_reply=on_reply)

    session = AgentSession(
        stt=build_stt(config, store),
        vad=ctx.proc.userdata["vad"],
        tts=build_tts(config),
        llm=llm,
        turn_handling=TURN_HANDLING,
    )

    @session.on("user_state_changed")
    def _user_state(ev) -> None:
        events.write("user_state", ev.speech_timestamp or ev.created_at, old=ev.old_state, new=ev.new_state)
        if ev.new_state == "speaking":
            turns.user_started(ev.speech_timestamp or ev.created_at)
        elif ev.old_state == "speaking" and ev.new_state == "listening":
            turns.user_stopped(ev.speech_timestamp or ev.created_at)

    @session.on("user_input_transcribed")
    def _transcribed(ev) -> None:
        if ev.is_final and ev.transcript.strip():
            turns.transcript(ev.transcript.strip(), ev.created_at)

    @session.on("agent_state_changed")
    def _agent_state(ev) -> None:
        events.write("agent_state", ev.created_at, old=ev.old_state, new=ev.new_state)
        if ev.new_state == "speaking":
            guard.agent_started()
            turns.agent_speaking(ev.created_at)
        elif ev.old_state == "speaking":
            guard.agent_stopped()
            if ev.new_state in ("listening", "idle"):
                turns.flush()

    @session.on("speech_created")
    def _speech(ev) -> None:
        def done(handle) -> None:
            if handle.interrupted:
                llm.mark_interrupted()     # clears any pending confirmation on the next turn
                turns.interrupted("speaking")
                events.write("agent_speech_interrupted")
        ev.speech_handle.add_done_callback(done)

    @session.on("overlapping_speech")
    def _overlap(ev) -> None:
        events.write("overlapping_speech", ev.created_at, is_interruption=ev.is_interruption,
                     agent_ended=ev.agent_ended, total_duration=round(ev.total_duration, 2))

    @session.on("agent_false_interruption")
    def _false_interruption(ev) -> None:
        events.write("false_interruption", ev.created_at, resumed=ev.resumed)

    @session.on("metrics_collected")
    def _metrics(ev) -> None:
        if getattr(ev.metrics, "type", "") == "eou_metrics":
            turns.eou_metrics(ev.metrics.end_of_utterance_delay, ev.metrics.transcription_delay)

    video: dict[str, Any] = {"launcher": None, "task": None}

    async def shutdown() -> None:
        # Each step is bounded: the job process has 10 s to exit before it is killed.
        turns.close()
        t0 = time.time()
        if video["task"] is not None:
            video["task"].cancel()
        if video["launcher"] is not None:
            try:
                await asyncio.wait_for(video["launcher"].stop(), 4)
                events.write("video_stopped", s=round(time.time() - t0, 2))
            except Exception as exc:          # incl. TimeoutError
                events.write("video_stop_failed", error=type(exc).__name__, s=round(time.time() - t0, 2))
        t1 = time.time()
        try:
            await asyncio.wait_for(asyncio.to_thread(browser.close), 5)
            events.write("browser_closed", s=round(time.time() - t1, 2))
        except Exception as exc:
            events.write("browser_close_failed", error=type(exc).__name__, s=round(time.time() - t1, 2))

    ctx.add_shutdown_callback(shutdown)

    opened = await asyncio.to_thread(browser.call, "open_demo")
    if not opened["ok"]:
        log.error("could not open the CRM demo: %s", opened["did"])
    record = recording_options(bool(getattr(ctx.job, "enable_recording", False)),
                               bool(voice_cfg.get("record_audio", True)))
    events.write("recording", options=record)
    await session.start(agent=CedricAgent(guard, events), room=ctx.room, record=record)
    guard.agent_text(GREETING)
    events.write("agent_reply_text", text=GREETING)
    greeting = session.say(GREETING)
    await send_now(now_tracker.payload())

    # Pause / resume from the page: stop listening (the page also mutes its mic).
    async def on_control(reader, participant_identity: str) -> None:
        try:
            msg = json.loads(await reader.read_all())
        except (ValueError, TypeError):
            return
        action = msg.get("action")
        if action in ("pause", "resume"):
            session.input.set_audio_enabled(action == "resume")
            events.write("control", action=action, by=participant_identity)

    ctx.room.register_text_stream_handler(
        CONTROL_TOPIC, lambda reader, pid: asyncio.create_task(on_control(reader, pid)))

    # Hard session limit (the page also ends the session at the same time).
    max_s = float(voice_cfg.get("max_session_s", 600))

    async def time_limit() -> None:
        await asyncio.sleep(max_s)
        events.write("time_limit", seconds=max_s)
        try:
            handle = session.say(TIME_UP, allow_interruptions=False)
            await asyncio.wait_for(handle.wait_for_playout(), 15)
        except Exception:
            pass
        ctx.shutdown("session time limit")

    limit_task = asyncio.create_task(time_limit())

    async def cancel_limit() -> None:
        limit_task.cancel()

    ctx.add_shutdown_callback(cancel_limit)

    # End the job (and its Chrome) when the visitor is gone: a closed tab must
    # not hold one of the server's session slots until the time limit.
    leave_timer: dict[str, asyncio.Task | None] = {"task": None}

    def visitors() -> int:
        return sum(1 for p in ctx.room.remote_participants.values()
                   if p.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT)

    async def end_if_still_alone() -> None:
        await asyncio.sleep(VISITOR_GRACE_S)
        if visitors() == 0:
            events.write("visitor_gone", grace_s=VISITOR_GRACE_S)
            ctx.shutdown("visitor left")

    @ctx.room.on("participant_disconnected")
    def _left(participant) -> None:
        if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
            return
        events.write("participant_left", identity=participant.identity,
                     reason=rtc.DisconnectReason.Name(participant.disconnect_reason or 0))
        if visitors() == 0 and leave_timer["task"] is None:
            leave_timer["task"] = asyncio.create_task(end_if_still_alone())

    @ctx.room.on("participant_connected")
    def _joined(participant) -> None:
        if participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT and leave_timer["task"]:
            leave_timer["task"].cancel()          # came back within the grace period
            leave_timer["task"] = None

    @session.on("close")
    def _closed(ev) -> None:
        events.write("session_closed", reason=str(getattr(ev, "reason", "")))
        ctx.shutdown("session closed")

    # The CRM video runs in its own process (app/voice/video_process.py), started
    # after the greeting has been spoken. This process only launches and watches it.
    video_on = video_enabled(config)
    vp = config.get("browser", {}).get("viewport") or {"width": 1280, "height": 800}
    video_state = {"state": "starting" if video_on else "off"}

    async def send_video_state() -> None:
        try:
            await ctx.room.local_participant.send_text(
                json.dumps({"type": "video", "state": video_state["state"]}), topic=VIDEO_TOPIC)
        except Exception as exc:
            log.debug("video state not sent: %s", exc)

    @ctx.room.on("participant_connected")
    def _video_state_for_new(participant) -> None:
        if participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
            main_loop.create_task(send_video_state())

    await send_video_state()

    # Taking turns: only with the video (the visitor acts on what they see), and
    # only while it is live.
    control: VisitorControl | None = None
    rpc: VisitorRpc | None = None
    if video_on:
        control = VisitorControl(worker=browser, store=store,
                                 viewport={"width": int(vp["width"]), "height": int(vp["height"])})
        control.available = False

        async def send_turn(payload: dict) -> None:
            try:
                await ctx.room.local_participant.send_text(json.dumps(payload), topic=TURN_TOPIC)
            except Exception as exc:
                log.debug("turn update not sent: %s", exc)

        def on_turn(payload: dict) -> None:   # called from the graph's or the browser's thread
            events.write("turn_state", turn=payload["turn"], task=payload.get("task"))
            main_loop.call_soon_threadsafe(lambda: main_loop.create_task(send_turn(payload)))

        control.on_change = on_turn

        def on_visitor_steps(phrases: list[str]) -> None:
            main_loop.create_task(send_now(now_tracker.visitor_did(phrases)))

        async def tell_cedric(text: str) -> None:
            events.write("app_event", text=text)
            session.generate_reply(user_input=text)

        rpc = VisitorRpc(control, browser, reply=tell_cedric, on_visitor_steps=on_visitor_steps,
                         log=lambda kind, **f: events.write(kind, **f))

        def from_visitor(identity: str) -> bool:
            p = ctx.room.remote_participants.get(identity)
            return p is not None and p.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT

        async def rpc_input(data: rtc.RpcInvocationData) -> str:
            if not from_visitor(data.caller_identity):
                raise rtc.RpcError(403, "not allowed")
            return await rpc.handle_input(data.payload)

        async def rpc_turn(data: rtc.RpcInvocationData) -> str:
            if not from_visitor(data.caller_identity):
                raise rtc.RpcError(403, "not allowed")
            return await rpc.handle_turn(data.payload)

        ctx.room.local_participant.register_rpc_method(INPUT_RPC, rpc_input)
        ctx.room.local_participant.register_rpc_method(TURN_RPC, rpc_turn)
        tool_ctx.control = control
        await send_turn(control.payload())

        @ctx.room.on("participant_connected")
        def _turn_for_new(participant) -> None:     # a reconnecting page needs the current turn
            if participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
                main_loop.create_task(send_turn(control.payload()))

        async def video_gone() -> None:
            # The voice session carries on; the visitor can't act on what they can't see.
            if rpc is not None and control.visitor_turn:
                await rpc.finish("video_unavailable")
            control.set_available(False)

        def on_video_state(state: str) -> None:
            video_state["state"] = state
            events.write("video_state", state=state)
            main_loop.create_task(send_video_state())
            if state == "live":
                control.set_available(True)
            elif state == "unavailable":
                main_loop.create_task(video_gone())

        launcher_host = urlparse(config.get("crm_base_url", "")).hostname
        video["launcher"] = VideoLauncher(
            browser, room_name=ctx.room.name, agent_identity=ctx.room.local_participant.identity,
            lk_url=os.environ.get("LIVEKIT_URL", ""), api_key=os.environ.get("LIVEKIT_API_KEY", ""),
            api_secret=os.environ.get("LIVEKIT_API_SECRET", ""), video_cfg=config.get("video", {}),
            viewport=vp, host=launcher_host, on_state=on_video_state,
            log=lambda kind, **f: events.write(kind, **f),
            ttl_s=int(voice_cfg.get("max_session_s", 600)) + 300)

        async def start_video_after_greeting() -> None:
            try:
                await greeting.wait_for_playout()
            except Exception:
                pass                                  # interrupted greeting: start anyway
            await video["launcher"].start()

        video["task"] = asyncio.create_task(start_video_after_greeting())


if __name__ == "__main__":
    cli.run_app(server)
