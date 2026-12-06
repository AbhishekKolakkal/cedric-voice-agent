"""Publish the agent's CRM browser as a LiveKit video track ("crm-view").

    browser thread (Playwright)          publisher thread                       event loop
    screencast frame (base64 JPEG) --> LatestFrame (1 slot) --> decode, resize, -> capture_frame
                                       newer frame replaces      RGBA -> I420; new     (VideoSource)
                                       an untaken one (= drop)   frames at <= fps,
                                                                 repeats at keepalive

Nothing heavy runs on the event loop: base64/JPEG decoding happens on the
publisher thread; the loop only receives a ready VideoFrame. If publishing
falls behind, frames are dropped (the slot keeps only the newest), never queued.
"""
from __future__ import annotations

import asyncio
import base64
import io
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from PIL import Image


class LatestFrame:
    """A one-slot mailbox: put() from the browser thread, take() from the publisher."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._item: tuple[str, float] | None = None
        self.clock = clock
        self.received = 0
        self.dropped = 0
        self.arrival_delay_ms: list[float] = []   # Chrome capture -> received in Python
        self.bursty = 0                           # arrivals < 10 ms after the previous one
        self._last_arrival = 0.0
        self.new_frame = threading.Event()        # wakes the publisher

    def put(self, b64_jpeg: str, captured_at: float) -> None:
        now = self.clock()
        with self._lock:
            if self._item is not None:
                self.dropped += 1          # the previous frame was never published
            self._item = (b64_jpeg, captured_at)
            self.received += 1
            self.arrival_delay_ms.append((now - captured_at) * 1000)
            if now - self._last_arrival < 0.010:
                self.bursty += 1
            self._last_arrival = now
        self.new_frame.set()

    def take(self) -> tuple[str, float] | None:
        with self._lock:
            item, self._item = self._item, None
            return item


def decode_jpeg(b64_jpeg: str, width: int, height: int) -> bytes:
    """Base64 JPEG -> RGBA bytes of exactly width x height."""
    img = Image.open(io.BytesIO(base64.b64decode(b64_jpeg)))
    if img.size != (width, height):
        img = img.resize((width, height))
    return img.convert("RGBA").tobytes()


@dataclass
class Stats:
    published: int = 0          # frames handed to the VideoSource (incl. repeats)
    new: int = 0                # of which carried a new screen image
    latency_ms: list[float] = field(default_factory=list)   # capture -> publish, new frames only
    decode_ms: list[float] = field(default_factory=list)
    new_gap_ms: list[float] = field(default_factory=list)   # between consecutive new frames


class VideoPublisher:
    """Publisher thread: decode the newest frame and publish it.

    New frames are published as soon as they arrive, at most `fps` per second.
    When nothing changes, the last frame is repeated at `keepalive_fps` so the
    stream stays alive for viewers (and late joiners get an image) without
    spending CPU on identical frames.
    """

    def __init__(self, slot: LatestFrame, publish: Callable[[Any, float], None], *,
                 width: int, height: int, fps: float, keepalive_fps: float = 2.0,
                 stats_interval_s: float = 5.0, on_stats: Callable[[dict], None] | None = None,
                 make_frame: Callable[[bytes], Any] = lambda rgba: rgba,
                 clock: Callable[[], float] = time.time):
        self.slot, self.publish, self.make_frame = slot, publish, make_frame
        self.width, self.height, self.fps, self.keepalive_fps = width, height, fps, keepalive_fps
        self.stats_interval_s, self.on_stats, self.clock = stats_interval_s, on_stats, clock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="video-publisher", daemon=True)
        self._last_frame: Any = None
        self._last_publish = 0.0
        self._last_new_start = 0.0
        self._stats = Stats()
        self._window_start = clock()
        self._recv0 = self._drop0 = 0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.slot.new_frame.set()
        self._thread.join(timeout=5)

    def tick(self, allow_repeat: bool = True) -> None:
        """One publishing step (public for tests)."""
        item = self.slot.take()
        if item is not None:
            b64, captured_at = item
            t0 = self.clock()
            if self._last_new_start:
                self._stats.new_gap_ms.append((t0 - self._last_new_start) * 1000)
            self._last_new_start = t0
            # decode + colour conversion once per new image, on this thread
            self._last_frame = self.make_frame(decode_jpeg(b64, self.width, self.height))
            self._stats.decode_ms.append((self.clock() - t0) * 1000)
            self.publish(self._last_frame, captured_at)
            self._stats.new += 1
            self._stats.published += 1
            self._last_publish = self.clock()
        elif allow_repeat and self._last_frame is not None:
            self.publish(self._last_frame, 0.0)   # keep-alive repeat
            self._stats.published += 1
            self._last_publish = self.clock()
        if self.clock() - self._window_start >= self.stats_interval_s - 1e-6:
            self._emit_stats()

    def record_latency(self, captured_at: float, published_at: float) -> None:
        if captured_at:
            self._stats.latency_ms.append((published_at - captured_at) * 1000)

    def _emit_stats(self) -> None:
        now = self.clock()
        span = max(now - self._window_start, 1e-6)
        s = self._stats
        lat = sorted(s.latency_ms)
        out = {
            "window_s": round(span, 1),
            "captured_fps": round((self.slot.received - self._recv0) / span, 1),
            "published_fps": round(s.published / span, 1),
            "new_frame_fps": round(s.new / span, 1),
            "dropped": self.slot.dropped - self._drop0,
            "chrome_to_publish_ms": ({"avg": round(sum(lat) / len(lat), 1), "max": round(lat[-1], 1),
                                      "p50": round(lat[len(lat) // 2], 1)} if lat else None),
            "decode_ms_avg": round(sum(s.decode_ms) / len(s.decode_ms), 1) if s.decode_ms else None,
            # rate while the page is changing (window averages include idle time)
            "active_new_fps": (round(1000 / sorted(s.new_gap_ms)[len(s.new_gap_ms) // 2], 1)
                               if len(s.new_gap_ms) >= 3 else None),
        }
        arrivals = sorted(self.slot.arrival_delay_ms)
        out["chrome_to_python_ms"] = ({"p50": round(arrivals[len(arrivals) // 2], 1),
                                       "max": round(arrivals[-1], 1)} if arrivals else None)
        out["bursty_arrivals"] = self.slot.bursty
        self.slot.arrival_delay_ms, self.slot.bursty = [], 0
        self._recv0, self._drop0 = self.slot.received, self.slot.dropped
        self._stats = Stats()
        self._window_start = now
        if self.on_stats:
            self.on_stats(out)

    def _run(self) -> None:
        min_gap = 1.0 / self.fps
        keepalive = 1.0 / self.keepalive_fps if self.keepalive_fps > 0 else None
        while not self._stop.is_set():
            # wake on a new frame, or when a keep-alive repeat is due
            timeout = keepalive if keepalive else self.stats_interval_s
            got_new = self.slot.new_frame.wait(timeout)
            if self._stop.is_set():
                return
            self.slot.new_frame.clear()
            # cap new frames at `fps`, measured from the start of the previous new frame
            wait = self._last_new_start + min_gap - self.clock()
            if got_new and wait > 0:
                self._stop.wait(wait)
            self.tick(allow_repeat=not got_new)


class CrmVideo:
    """Glue for the worker: VideoSource + track + screencast + publisher thread."""

    TRACK_NAME = "crm-view"

    def __init__(self, room: Any, browser: Any, loop: asyncio.AbstractEventLoop, *, width: int, height: int,
                 fps: float, keepalive_fps: float, quality: int, stats_interval_s: float,
                 on_stats: Callable[[dict], None], track_source: str = "camera",
                 max_bitrate: int = 2_000_000):
        from livekit import rtc
        self.rtc, self.room, self.browser, self.loop = rtc, room, browser, loop
        self.width, self.height, self.quality = width, height, quality
        self.max_bitrate, self.max_framerate = int(max_bitrate), float(fps)
        # "camera" shows up in agent viewers that only render camera tracks;
        # the encoder still gets the screen-content hint via is_screencast=True.
        self.track_source = (rtc.TrackSource.SOURCE_SCREENSHARE if track_source == "screenshare"
                             else rtc.TrackSource.SOURCE_CAMERA)
        self.source = rtc.VideoSource(width, height, is_screencast=True)
        self.track = rtc.LocalVideoTrack.create_video_track(self.TRACK_NAME, self.source)
        self.slot = LatestFrame()
        self.publisher = VideoPublisher(self.slot, self._publish_threadsafe, width=width, height=height,
                                        fps=fps, keepalive_fps=keepalive_fps,
                                        stats_interval_s=stats_interval_s, on_stats=on_stats,
                                        make_frame=self._make_frame)
        self.publication = None

    def _make_frame(self, rgba: bytes) -> Any:
        """RGBA -> I420 once per new image (publisher thread); repeats reuse it."""
        rgba_frame = self.rtc.VideoFrame(self.width, self.height, self.rtc.VideoBufferType.RGBA, rgba)
        return rgba_frame.convert(self.rtc.VideoBufferType.I420)

    def _publish_threadsafe(self, frame: Any, captured_at: float) -> None:
        def on_loop() -> None:
            self.source.capture_frame(frame)
            self.publisher.record_latency(captured_at, time.time())

        self.loop.call_soon_threadsafe(on_loop)

    async def start(self) -> bool:
        # One full-resolution layer: each room has a single visitor, and the low
        # simulcast layers (down to 288x180) make CRM text unreadable.
        opts = self.rtc.TrackPublishOptions(
            source=self.track_source, simulcast=False,
            video_encoding=self.rtc.VideoEncoding(max_bitrate=self.max_bitrate, max_framerate=self.max_framerate))
        self.publication = await self.room.local_participant.publish_track(self.track, opts)
        ok = await asyncio.to_thread(self.browser.call, "start_screencast", self.slot.put, self.quality)
        self.publisher.start()
        return bool(ok)

    async def stop(self) -> None:
        self.publisher.stop()
        try:
            await asyncio.to_thread(self.browser.call, "stop_screencast")
        except Exception:
            pass
        if self.publication is not None and self.room.isconnected():
            try:
                # never resolves if the room is already closing
                await asyncio.wait_for(self.room.local_participant.unpublish_track(self.publication.sid), 2)
            except Exception:
                pass
