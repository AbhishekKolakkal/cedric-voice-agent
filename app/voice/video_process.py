"""The CRM video as its own process, one per session.

    python -m app.voice.video_process        (started by app/voice/video_launcher.py)

The agent's process does no video work. This process:
  * connects to the session's Chromium over its DevTools endpoint (127.0.0.1
    inside the container only) and runs Page.startScreencast on the session's
    page itself, restarting it if a main-frame navigation brings no new frame
    and reconnecting if the connection drops;
  * decodes and converts frames on its publisher thread (app/voice/video.py);
  * joins the LiveKit room as its own participant ("crm-view-<room>", kind
    agent, publishing on behalf of Cedric) with a token the agent minted that
    only allows publishing video in that room, and publishes track "crm-view".

The job arrives in the environment variable CEDRIC_VIDEO_JOB (JSON); the
process gets no API keys. It writes one JSON object per line to stdout
({"type": "ready"} once publishing, {"type": "video_stats", ...} every few
seconds, {"type": "error", ...}), and exits when its stdin closes (the agent
is gone), on SIGTERM, or if the page can't be reached any more.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

TRACK_NAME = "crm-view"
MAX_CDP_FAILURES = 15            # consecutive failed (re)connects before giving up
NAV_FRAME_S = 2.0                # restart the screencast if a navigation brings no frame


def emit(kind: str, **fields: Any) -> None:
    sys.stdout.write(json.dumps({"type": kind, **fields}) + "\n")
    sys.stdout.flush()


# ------------------------------------------------------------------ DevTools ----

def pick_target(targets: list[dict], target_id: str | None, host: str | None) -> dict | None:
    """The session's page in /json/list: by id, else the first page on the CRM host."""
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        if target_id and t.get("id") == target_id:
            return t
    for t in pages:
        if host and urlparse(t.get("url") or "").hostname == host:
            return t
    return pages[0] if pages else None


class Screencast:
    """Page.startScreencast over the page's DevTools websocket; frames go to on_frame."""

    def __init__(self, http: str, target_id: str | None, on_frame: Callable[[str, float], None], *,
                 width: int, height: int, quality: int, host: str | None = None):
        self.http, self.target_id, self.on_frame = http.rstrip("/"), target_id, on_frame
        self.width, self.height, self.quality, self.host = width, height, quality, host
        self._id = 0
        self.frames = 0
        self.restarts = 0

    async def _send(self, ws, method: str, params: dict | None = None) -> None:
        self._id += 1
        await ws.send_str(json.dumps({"id": self._id, "method": method, "params": params or {}}))

    async def _start(self, ws) -> None:
        await self._send(ws, "Page.startScreencast", {
            "format": "jpeg", "quality": self.quality, "maxWidth": self.width, "maxHeight": self.height,
            "everyNthFrame": 1})

    async def _ws_url(self, session) -> str:
        async with session.get(f"{self.http}/json/list") as r:
            targets = await r.json(content_type=None)
        t = pick_target(targets, self.target_id, self.host)
        if t is None:
            raise ConnectionError("no page to watch")
        self.target_id = t["id"]
        return t["webSocketDebuggerUrl"]

    async def run(self) -> None:
        """Until cancelled; raises after MAX_CDP_FAILURES failed connects in a row."""
        import aiohttp
        failures = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=5)) as session:
            while True:
                try:
                    url = await self._ws_url(session)
                    async with session.ws_connect(url, max_msg_size=64 * 1024 * 1024) as ws:
                        failures = 0
                        await self._send(ws, "Page.enable")
                        await self._start(ws)
                        await self._pump(ws)
                except (aiohttp.ClientError, OSError, ConnectionError, asyncio.TimeoutError, ValueError) as exc:
                    failures += 1
                    if failures >= MAX_CDP_FAILURES:
                        raise ConnectionError(f"page unreachable: {exc}") from exc
                self.restarts += 1
                await asyncio.sleep(min(2.0, 0.2 * (failures + 1)))

    async def _pump(self, ws) -> None:
        """Ack frames and pass them on. Chrome keeps the screencast across
        navigations by itself (restarting it right on frameNavigated loses it),
        so restart only if no frame arrives within NAV_FRAME_S after a main-frame
        navigation."""
        import aiohttp
        navigated_at: float | None = None
        while True:
            try:
                msg = await ws.receive(timeout=0.5)
            except asyncio.TimeoutError:
                msg = None
            if navigated_at is not None and time.monotonic() - navigated_at > NAV_FRAME_S:
                navigated_at = None
                self.restarts += 1
                await self._send(ws, "Page.stopScreencast")
                await self._start(ws)
            if msg is None:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    return
                continue
            data = json.loads(msg.data)
            method = data.get("method")
            params = data.get("params") or {}
            if method == "Page.screencastFrame":
                navigated_at = None
                await self._send(ws, "Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
                self.frames += 1
                self.on_frame(params.get("data") or "",
                              (params.get("metadata") or {}).get("timestamp") or time.time())
            elif method == "Page.frameNavigated" and not (params.get("frame") or {}).get("parentId"):
                navigated_at = time.monotonic()
            elif method in ("Inspector.detached", "Inspector.targetCrashed"):
                return


# ------------------------------------------------------------------ publishing ----

async def run(job: dict) -> int:
    from livekit import rtc

    from app.voice.video import LatestFrame, VideoPublisher

    w, h = int(job["width"]), int(job["height"])
    fps = float(job.get("fps", 12))
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def watch_stdin() -> None:          # the agent's process is gone -> stop
        reader = asyncio.StreamReader()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        while await reader.read(1024):
            pass
        stop.set()

    stdin_task = asyncio.create_task(watch_stdin())
    room = rtc.Room()
    await room.connect(job["url"], job["token"], options=rtc.RoomOptions(auto_subscribe=False))
    source = rtc.VideoSource(w, h, is_screencast=True)
    track = rtc.LocalVideoTrack.create_video_track(TRACK_NAME, source)
    # One full-resolution layer: low simulcast layers make CRM text unreadable.
    opts = rtc.TrackPublishOptions(
        source=(rtc.TrackSource.SOURCE_SCREENSHARE if job.get("track_source") == "screenshare"
                else rtc.TrackSource.SOURCE_CAMERA),
        simulcast=False,
        video_encoding=rtc.VideoEncoding(max_bitrate=int(job.get("max_bitrate", 2_000_000)), max_framerate=fps))
    await room.local_participant.publish_track(track, opts)

    def make_frame(rgba: bytes) -> Any:
        return rtc.VideoFrame(w, h, rtc.VideoBufferType.RGBA, rgba).convert(rtc.VideoBufferType.I420)

    slot = LatestFrame()
    publisher: VideoPublisher

    def publish(frame: Any, captured_at: float) -> None:   # publisher thread -> this loop
        def on_loop() -> None:
            source.capture_frame(frame)
            publisher.record_latency(captured_at, time.time())
        loop.call_soon_threadsafe(on_loop)

    publisher = VideoPublisher(slot, publish, width=w, height=h, fps=fps,
                               keepalive_fps=float(job.get("keepalive_fps", 2)),
                               stats_interval_s=float(job.get("stats_interval_s", 5)),
                               on_stats=lambda st: emit("video_stats", **st), make_frame=make_frame)
    publisher.start()
    cast = Screencast(job["cdp_http"], job.get("target_id"), slot.put, width=w, height=h,
                      quality=int(job.get("quality", 70)), host=job.get("host"))
    cast_task = asyncio.create_task(cast.run())
    emit("ready", track=TRACK_NAME, identity=room.local_participant.identity, pid=os.getpid())
    code = 0
    stop_task = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait({cast_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    if cast_task in done and cast_task.exception():
        emit("error", error=f"{type(cast_task.exception()).__name__}: {cast_task.exception()}")
        code = 2
    for t in (cast_task, stop_task, stdin_task):
        t.cancel()
    publisher.stop()
    try:
        await asyncio.wait_for(room.disconnect(), 3)
    except Exception:
        pass
    return code


def main() -> None:
    try:
        job = json.loads(os.environ["CEDRIC_VIDEO_JOB"])
    except (KeyError, ValueError):
        emit("error", error="CEDRIC_VIDEO_JOB missing or not JSON")
        sys.exit(2)
    try:
        sys.exit(asyncio.run(run(job)))
    except Exception as exc:          # reported to the agent, which shows the video as unavailable
        emit("error", error=f"{type(exc).__name__}: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
