"use client";

import {
  RoomAudioRenderer,
  RoomContext,
  VideoTrack,
  useChat,
  useLocalParticipant,
  useRoomContext,
  useTextStream,
  useTracks,
  useTranscriptions,
  useVoiceAssistant,
} from "@livekit/components-react";
import { Room, RoomEvent, Track } from "livekit-client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { keyInput, toViewport, wheelPixels, type Size } from "../lib/coords";
import Turnstile, { type TurnstileHandle } from "./Turnstile";

const SESSION_LIMIT_S = 600;          // matches voice.max_session_s on the agent
const VIDEO_TRACK = "crm-view";
const NOW_TOPIC = "cedric.now";
const CONTROL_TOPIC = "cedric.control";
const TURN_TOPIC = "cedric.turn";      // agent -> page: whose turn it is
const VIDEO_TOPIC = "cedric.video";    // agent -> page: state of the CRM video process
const INPUT_RPC = "cedric.input";      // page -> agent: one click / scroll / key
const TURN_RPC = "cedric.turn";        // page -> agent: take or hand back the turn
const DEFAULT_VIEWPORT: Size = { width: 1280, height: 800 };

type Step = { label: string; state: "done" | "failed" | "waiting" | "in_progress" };
type LessonStep = { label: string; state: "done" | "skipped" | "current" | "todo" };
type Lesson = { title: string; header: string; status: string; step: number; of: number; steps: LessonStep[] };
type NowPayload = { type: "now"; current: Step | null; steps: Step[]; lesson?: Lesson | null };
type TurnPayload = { type: "turn"; turn: "cedric" | "visitor"; task: string | null; viewport?: Size; available?: boolean };
type VideoState = "starting" | "live" | "unavailable" | "off";

function fmt(s: number) {
  const m = Math.floor(s / 60).toString().padStart(2, "0");
  return `${m}:${Math.floor(s % 60).toString().padStart(2, "0")}`;
}

export default function VoiceGuide({ needsCode = false, turnstileSiteKey = null }: {
  needsCode?: boolean;
  turnstileSiteKey?: string | null;
}) {
  const [accessCode, setAccessCode] = useState("");
  const [botToken, setBotToken] = useState<string | null>(null);
  const turnstile = useRef<TurnstileHandle>(null);
  const room = useMemo(() => new Room({ adaptiveStream: true, dynacast: true }), []);
  const [phase, setPhase] = useState<"idle" | "connecting" | "live" | "ended">("idle");
  const [error, setError] = useState<string | null>(null);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [endReason, setEndReason] = useState<string | null>(null);

  useEffect(() => {
    const onDisconnected = () => {
      setPhase((p) => (p === "live" ? "ended" : p));
      setStartedAt(null);
    };
    room.on(RoomEvent.Disconnected, onDisconnected);
    return () => {
      room.off(RoomEvent.Disconnected, onDisconnected);
      room.disconnect();
    };
  }, [room]);

  // session timer + hard 10-minute limit
  useEffect(() => {
    if (!startedAt) return;
    const t = setInterval(() => {
      const s = (Date.now() - startedAt) / 1000;
      setElapsed(s);
      if (s >= SESSION_LIMIT_S) {
        setEndReason("The 10-minute demo session has ended.");
        room.disconnect();
      }
    }, 500);
    return () => clearInterval(t);
  }, [startedAt, room]);

  // Runs in the click handler: the user gesture unlocks the microphone and audio playback.
  const start = useCallback(async () => {
    setError(null);
    setEndReason(null);
    setPhase("connecting");
    try {
      const res = await fetch("/api/token", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ accessCode: needsCode ? accessCode : undefined, turnstileToken: botToken ?? undefined }),
      });
      const details = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(details.error || `token request failed (${res.status})`);
      await room.connect(details.serverUrl, details.participantToken);
      await Promise.all([room.localParticipant.setMicrophoneEnabled(true), room.startAudio()]);
      setStartedAt(Date.now());
      setElapsed(0);
      setPhase("live");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setPhase("idle");
      room.disconnect();
    } finally {
      // a Turnstile token is single-use: get a fresh one for the next attempt
      setBotToken(null);
      turnstile.current?.reset();
    }
  }, [room, needsCode, accessCode, botToken]);
  const ready = (!needsCode || accessCode.trim().length > 0) && (!turnstileSiteKey || botToken !== null);

  const live = phase === "live";
  const remainingLate = elapsed > SESSION_LIMIT_S - 60;

  return (
    <RoomContext.Provider value={room}>
      <div className="shell">
        <header className="topbar">
          <div>
            <h1>EspoCRM voice guide</h1>
            <p>Live demo on the public EspoCRM demo · talk, interrupt or type</p>
          </div>
          <div className="topbar-right">
            <span className="privacy">Sessions are logged for quality. Audio is not stored.</span>
            <span className={`timer${remainingLate && live ? " late" : ""}`}>
              {fmt(live ? elapsed : 0)} / {fmt(SESSION_LIMIT_S)}
            </span>
          </div>
        </header>

        <main className="main">
          <section className="crm-card">
            {live ? (
              <LiveCrm />
            ) : (
              <>
                <div className="crm-bar">
                  <span className="crm-url">demo.us.espocrm.com</span>
                  <span className="badge-live">Live view</span>
                </div>
                <div className="crm-stage"><span className="crm-empty" /></div>
              </>
            )}
            {!live && (
              <div className="start">
                {phase === "ended" ? <h2>Session ended</h2> : <h2>Meet Cedric</h2>}
                <p>
                  {endReason ??
                    (phase === "ended"
                      ? "Thanks for trying the demo. You can start a new session."
                      : "Cedric works the EspoCRM demo for you while you talk. Starting the demo turns on your microphone.")}
                </p>
                <form className="start-form" onSubmit={(e) => { e.preventDefault(); if (ready) start(); }}>
                  {needsCode && (
                    <input className="code-input" type="password" autoComplete="off" value={accessCode}
                           onChange={(e) => setAccessCode(e.target.value)} placeholder="Access code"
                           aria-label="Access code" maxLength={200} />
                  )}
                  {turnstileSiteKey && (
                    <Turnstile ref={turnstile} siteKey={turnstileSiteKey} onToken={setBotToken} />
                  )}
                  <button className="btn-primary" type="submit" disabled={phase === "connecting" || !ready}>
                    {phase === "connecting" ? "Connecting…" : phase === "ended" ? "Start again" : "Start the demo"}
                  </button>
                </form>
                {error && <span className="error">{error}</span>}
              </div>
            )}
          </section>

          <AgentPanel live={live} />
        </main>
      </div>
      {live && <RoomAudioRenderer />}
    </RoomContext.Provider>
  );
}

/* ------------------------------------------------------------------ video */

const VIDEO_MESSAGES: Record<VideoState, string> = {
  starting: "Starting the CRM view…",
  live: "Starting the CRM view…",
  unavailable: "The CRM view is unavailable right now. Cedric can still talk you through it.",
  off: "The CRM view is off for this session.",
};

/** The CRM video comes from its own participant ("crm-view-<room>"), so match the track by name only. */
function CrmView({ state }: { state: VideoState }) {
  const tracks = useTracks([Track.Source.Camera, Track.Source.ScreenShare], { onlySubscribed: true });
  const crm = tracks.find((t) => t.publication?.trackName === VIDEO_TRACK);
  if (!crm || state === "unavailable" || state === "off") {
    return <span className="crm-empty">{VIDEO_MESSAGES[state]}</span>;
  }
  return <VideoTrack trackRef={crm} />;
}

function useVideoState(): VideoState {
  const { textStreams } = useTextStream(VIDEO_TOPIC);
  return useMemo(() => {
    for (let i = textStreams.length - 1; i >= 0; i--) {
      try {
        const p = JSON.parse(textStreams[i].text);
        if (p?.type === "video" && p.state in VIDEO_MESSAGES) return p.state as VideoState;
      } catch {
        /* a stream still arriving */
      }
    }
    return "starting";
  }, [textStreams]);
}

function useTurn(): TurnPayload {
  const { textStreams } = useTextStream(TURN_TOPIC);
  return useMemo(() => {
    for (let i = textStreams.length - 1; i >= 0; i--) {
      try {
        const p = JSON.parse(textStreams[i].text);
        if (p?.type === "turn") return p as TurnPayload;
      } catch {
        /* a stream still arriving */
      }
    }
    return { type: "turn", turn: "cedric", task: null } as TurnPayload;
  }, [textStreams]);
}

/** The live CRM: turn bar, the video, and (on the visitor's turn) input capture. */
function LiveCrm() {
  const turn = useTurn();
  const video = useVideoState();
  const { agent } = useVoiceAssistant();
  const { localParticipant } = useLocalParticipant();
  const [switching, setSwitching] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mine = turn.turn === "visitor";
  const canTakeTurn = mine || (turn.available !== false && video === "live");

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(null), 3000);
  }, []);

  const rpc = useCallback(
    async (method: string, payload: object): Promise<{ ok?: boolean; message?: string } | null> => {
      if (!agent) return null;
      try {
        const res = await localParticipant.performRpc({
          destinationIdentity: agent.identity, method, payload: JSON.stringify(payload), responseTimeout: 10000,
        });
        return JSON.parse(res);
      } catch {
        return null;
      }
    },
    [agent, localParticipant],
  );

  const switchTurn = async () => {
    setSwitching(true);
    await rpc(TURN_RPC, { turn: mine ? "cedric" : "visitor" });
    setSwitching(false);
  };

  return (
    <>
      <div className={`crm-bar${mine ? " visitor" : ""}`}>
        <span className="crm-url">demo.us.espocrm.com</span>
        <span className={`turn-badge ${mine ? "visitor" : "cedric"}`} aria-live="polite">
          {mine ? `Your turn${turn.task ? `: ${turn.task}` : ""}` : "Cedric's turn"}
        </span>
        {canTakeTurn && (
          <button type="button" className="turn-btn" onClick={switchTurn} disabled={switching || !agent}>
            {mine ? "Give back to Cedric" : "Your turn"}
          </button>
        )}
      </div>
      <div className={`crm-stage${mine ? " visitor" : ""}`}>
        <CrmView state={video} />
        {mine && (
          <InputLayer viewport={turn.viewport ?? DEFAULT_VIEWPORT} send={(ev) => rpc(INPUT_RPC, ev)}
                      onMessage={showToast} />
        )}
        {toast && <div className="crm-toast" role="status">{toast}</div>}
      </div>
    </>
  );
}

/**
 * Transparent layer over the video that turns the visitor's clicks, wheel and
 * keys into agent input. Coordinates are mapped from the displayed picture
 * (object-fit: contain, so letterbox bars are ignored) to the agent's viewport.
 * Inputs are sent one at a time, in order; wheel deltas are coalesced.
 */
function InputLayer({ viewport, send, onMessage }: {
  viewport: Size;
  send: (ev: object) => Promise<{ ok?: boolean; message?: string } | null>;
  onMessage: (msg: string) => void;
}) {
  const layer = useRef<HTMLDivElement>(null);
  const queue = useRef<Promise<void>>(Promise.resolve());
  const wheel = useRef<{ x: number; y: number; dx: number; dy: number; timer: ReturnType<typeof setTimeout> | null }>(
    { x: 0, y: 0, dx: 0, dy: 0, timer: null });
  const [ping, setPing] = useState<{ x: number; y: number; id: number } | null>(null);

  const enqueue = useCallback((ev: object) => {
    queue.current = queue.current.then(async () => {
      const res = await send(ev);
      if (res?.message) onMessage(res.message);
    });
  }, [send, onMessage]);

  const point = useCallback((clientX: number, clientY: number) => {
    const video = layer.current?.parentElement?.querySelector("video");
    if (!video) return null;
    const r = video.getBoundingClientRect();
    return toViewport({ x: clientX, y: clientY }, { left: r.left, top: r.top, width: r.width, height: r.height },
                      { width: video.videoWidth, height: video.videoHeight }, viewport);
  }, [viewport]);

  useEffect(() => {
    const el = layer.current;
    if (!el) return;
    el.focus();
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const p = point(e.clientX, e.clientY);
      if (!p) return;
      const d = wheelPixels(e.deltaX, e.deltaY, e.deltaMode, viewport.height);
      const w = wheel.current;
      w.x = p.x; w.y = p.y; w.dx += d.x; w.dy += d.y;
      if (!w.timer) {
        w.timer = setTimeout(() => {
          enqueue({ type: "scroll", x: w.x, y: w.y, dx: Math.round(w.dx), dy: Math.round(w.dy) });
          w.dx = 0; w.dy = 0; w.timer = null;
        }, 120);
      }
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [point, enqueue, viewport.height]);

  const onPointerDown = (e: React.PointerEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    layer.current?.focus();
    const p = point(e.clientX, e.clientY);
    if (!p) return;
    const r = layer.current!.getBoundingClientRect();
    setPing({ x: e.clientX - r.left, y: e.clientY - r.top, id: Date.now() });
    enqueue({ type: "click", x: p.x, y: p.y, button: "left" });
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    const k = keyInput({ key: e.key, ctrlKey: e.ctrlKey, metaKey: e.metaKey, altKey: e.altKey, shiftKey: e.shiftKey,
                         isComposing: e.nativeEvent.isComposing });
    if (!k) return;
    e.preventDefault();
    enqueue(k);
  };

  return (
    <div ref={layer} className="input-layer" tabIndex={0} onPointerDown={onPointerDown} onKeyDown={onKeyDown}
         onContextMenu={(e) => e.preventDefault()} aria-label="The CRM: click and type here on your turn">
      {ping && <span key={ping.id} className="click-ping" style={{ left: ping.x, top: ping.y }} />}
    </div>
  );
}

/* ------------------------------------------------------------ agent panel */

function AgentPanel({ live }: { live: boolean }) {
  return (
    <aside className="panel">
      {live ? <LivePanel /> : <IdlePanel />}
    </aside>
  );
}

function IdlePanel() {
  return (
    <>
      <div className="agent-head">
        <div>
          <div className="agent-name">Cedric</div>
          <div className="agent-status"><span className="dot" />OFFLINE</div>
        </div>
        <span className="chip">EN</span>
      </div>
      <div className="now"><div className="now-title">NOW</div><div className="now-idle">Not started yet.</div></div>
      <div className="convo"><span className="convo-empty">Your conversation with Cedric will appear here.</span></div>
      <div className="saveline">Nothing is saved until you say yes to the read-back.</div>
    </>
  );
}

const STATUS: Record<string, string> = { listening: "LISTENING", thinking: "THINKING", speaking: "SPEAKING" };

function LivePanel() {
  const { state } = useVoiceAssistant();
  const label = STATUS[state] ?? (state === "disconnected" ? "OFFLINE" : "CONNECTING");
  return (
    <>
      <div className="agent-head">
        <div>
          <div className="agent-name">Cedric</div>
          <div className="agent-status"><span className={`dot ${state}`} />{label}</div>
        </div>
        <span className="chip">EN</span>
      </div>
      <NowCard />
      <Conversation />
      <div className="saveline">Nothing is saved until you say yes to the read-back.</div>
      <Composer />
    </>
  );
}

function LessonProgress({ lesson }: { lesson: Lesson }) {
  const mark = { done: "✓", skipped: "–", current: "›", todo: "○" } as const;
  return (
    <div className="lesson">
      <div className="lesson-header">{lesson.header}</div>
      <ol className="lesson-steps">
        {lesson.steps.map((s, i) => (
          <li key={i} className={s.state}>
            <span className="lesson-mark">{mark[s.state]}</span>
            {s.label}
          </li>
        ))}
      </ol>
    </div>
  );
}

function StepMark({ state }: { state: Step["state"] }) {
  if (state === "in_progress") return <span className="mark in_progress"><span className="spinner" /></span>;
  const symbol = state === "done" ? "✓" : state === "failed" ? "✕" : "…";
  return <span className={`mark ${state}`}>{symbol}</span>;
}

function NowCard() {
  const { textStreams } = useTextStream(NOW_TOPIC);
  const now: NowPayload | null = useMemo(() => {
    for (let i = textStreams.length - 1; i >= 0; i--) {
      try {
        const p = JSON.parse(textStreams[i].text);
        if (p?.type === "now") return p as NowPayload;
      } catch {
        /* a stream still arriving */
      }
    }
    return null;
  }, [textStreams]);

  const steps = now?.steps ?? [];
  return (
    <div className="now">
      <div className="now-title">NOW</div>
      {now?.lesson && <LessonProgress lesson={now.lesson} />}
      {now?.current ? (
        <div className="now-current">{now.current.label}…</div>
      ) : steps.length === 0 ? (
        <div className="now-idle">Waiting for your request.</div>
      ) : null}
      {(steps.length > 0 || now?.current) && (
        <ul className="steps">
          {steps.map((s, i) => (
            <li key={i}><StepMark state={s.state} />{s.label}</li>
          ))}
          {now?.current && <li><StepMark state="in_progress" />{now.current.label}</li>}
        </ul>
      )}
    </div>
  );
}

type Line = { id: string; who: "user" | "agent"; text: string; at: number };

function Conversation() {
  const transcriptions = useTranscriptions();
  const { chatMessages } = useChat();
  const { localParticipant } = useLocalParticipant();
  const endRef = useRef<HTMLDivElement>(null);

  const lines: Line[] = useMemo(() => {
    const out: Line[] = transcriptions
      .filter((t) => t.text.trim())
      .map((t) => ({
        id: t.streamInfo.id,
        who: t.participantInfo.identity === localParticipant.identity ? "user" : "agent",
        text: t.text.trim(),
        at: t.streamInfo.timestamp,
      }));
    // typed messages (the agent treats them as user turns)
    for (const m of chatMessages) {
      if (!m.message.trim()) continue;
      const mine = !m.from || m.from.identity === localParticipant.identity;
      out.push({ id: `chat-${m.id}`, who: mine ? "user" : "agent", text: m.message.trim(), at: m.timestamp });
    }
    return out.sort((a, b) => a.at - b.at);
  }, [transcriptions, chatMessages, localParticipant.identity]);

  useEffect(() => endRef.current?.scrollIntoView({ block: "end" }), [lines.length, lines[lines.length - 1]?.text]);

  return (
    <div className="convo">
      {lines.length === 0 && <span className="convo-empty">Say hello, or type below.</span>}
      {lines.map((l) => (
        <div key={l.id} className={l.who === "user" ? "msg-user" : "msg-agent"}>{l.text}</div>
      ))}
      <div ref={endRef} />
    </div>
  );
}

function Composer() {
  const { send, isSending } = useChat();
  const { localParticipant, isMicrophoneEnabled } = useLocalParticipant();
  const [text, setText] = useState("");
  const [paused, setPaused] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const msg = text.trim();
    if (!msg) return;
    setText("");
    await send(msg); // topic lk.chat: the agent takes it as a user turn
  };

  const togglePause = async () => {
    const next = !paused;
    setPaused(next);
    await localParticipant.setMicrophoneEnabled(!next);
    await localParticipant.sendText(JSON.stringify({ action: next ? "pause" : "resume" }), { topic: CONTROL_TOPIC });
  };

  return (
    <form className="composer" onSubmit={submit}>
      <input value={text} onChange={(e) => setText(e.target.value)} placeholder="Or type a message"
             aria-label="Type a message to Cedric" disabled={isSending} />
      <div className="controls">
        <button type="button" className={`ctl${isMicrophoneEnabled ? " on" : ""}`} disabled={paused}
                onClick={() => localParticipant.setMicrophoneEnabled(!isMicrophoneEnabled)}
                aria-pressed={isMicrophoneEnabled}>
          {isMicrophoneEnabled ? "🎙 Mic on" : "🎙 Mic off"}
        </button>
        <button type="button" className={`ctl${paused ? " on" : ""}`} onClick={togglePause} aria-pressed={paused}>
          {paused ? "▶ Resume" : "⏸ Pause"}
        </button>
        <EndButton />
      </div>
    </form>
  );
}

function EndButton() {
  const room = useRoomContext();
  return (
    <button type="button" className="ctl end" onClick={() => room.disconnect()}>
      End
    </button>
  );
}
