"""Start, watch and stop the CRM video process for one session (agent side).

The agent's process does no video work: it mints a LiveKit token that only
allows publishing video in this room, looks up the browser's DevTools endpoint,
and starts `python -m app.voice.video_process` with the job in its environment
(no API keys). The child's stdout lines (ready / video_stats / error) are
relayed to the session's events log. If the child exits, the voice session
carries on and the page is told the video is unavailable.

States reported through on_state: "starting", "live", "unavailable".
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from typing import Any, Callable

from app.config import ROOT

READY_TIMEOUT_S = 30
PUBLISH_ON_BEHALF = "lk.publish_on_behalf"
# never handed to the video process
_SECRET_ENV = ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "ANTHROPIC_API_KEY", "ASSEMBLYAI_API_KEY")


def video_identity(room_name: str) -> str:
    return f"crm-view-{room_name}"[:120]


def video_token(api_key: str, api_secret: str, *, room_name: str, agent_identity: str,
                source: str = "camera", ttl_s: int = 900) -> str:
    """Join this room only, publish only video from one source, subscribe to nothing.

    Kind "agent" plus lk.publish_on_behalf=<Cedric> marks it as Cedric's video
    (the avatar pattern): LiveKit's room IO never links to it, the worker
    doesn't count it as a visitor, and the page's useVoiceAssistant keeps
    treating Cedric as the agent.
    """
    from livekit import api
    grants = api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=False,
                             can_publish_data=False, can_update_own_metadata=False,
                             can_publish_sources=["screen_share" if source == "screenshare" else "camera"])
    return (api.AccessToken(api_key, api_secret)
            .with_identity(video_identity(room_name)).with_name("CRM view").with_kind("agent")
            .with_attributes({PUBLISH_ON_BEHALF: agent_identity})
            .with_grants(grants).with_ttl(timedelta(seconds=ttl_s)).to_jwt())


def child_env(base: dict[str, str], job: dict) -> dict[str, str]:
    env = {k: v for k, v in base.items() if k not in _SECRET_ENV}
    env["CEDRIC_VIDEO_JOB"] = json.dumps(job)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


class VideoLauncher:
    def __init__(self, browser: Any, *, room_name: str, agent_identity: str, lk_url: str, api_key: str,
                 api_secret: str, video_cfg: dict, viewport: dict, host: str | None,
                 on_state: Callable[[str], None], log: Callable[..., None], ttl_s: int = 900):
        self.browser = browser
        self.room_name, self.agent_identity, self.lk_url = room_name, agent_identity, lk_url
        self.api_key, self.api_secret, self.cfg = api_key, api_secret, video_cfg or {}
        self.viewport, self.host, self.ttl_s = viewport, host, ttl_s
        self.on_state, self.log = on_state, log
        self.proc: asyncio.subprocess.Process | None = None
        self.state = "off"
        self._stopping = False
        self._tasks: list[asyncio.Task] = []
        self._ready = asyncio.Event()

    def _set(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.on_state(state)

    async def start(self) -> bool:
        self._set("starting")
        try:
            ep = await asyncio.to_thread(self.browser.call, "devtools_endpoint")
            if not ep:
                raise RuntimeError("the browser has no DevTools endpoint (video disabled?)")
            job = {
                "url": self.lk_url,
                "token": video_token(self.api_key, self.api_secret, room_name=self.room_name,
                                     agent_identity=self.agent_identity,
                                     source=str(self.cfg.get("track_source", "camera")), ttl_s=self.ttl_s),
                "cdp_http": ep["http"], "target_id": ep["target_id"], "host": self.host,
                "width": int(self.viewport["width"]), "height": int(self.viewport["height"]),
                "fps": float(self.cfg.get("fps", 12)), "keepalive_fps": float(self.cfg.get("keepalive_fps", 2)),
                "quality": int(self.cfg.get("jpeg_quality", 70)),
                "max_bitrate": int(self.cfg.get("max_bitrate", 2_000_000)),
                "track_source": str(self.cfg.get("track_source", "camera")),
                "stats_interval_s": float(self.cfg.get("stats_interval_s", 5)),
            }
            # keep the browser thread pumping so the page stays live while Cedric is idle
            await asyncio.to_thread(self.browser.call, "set_video_viewer", True)
            self.proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "app.voice.video_process", cwd=str(ROOT),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env=child_env(dict(os.environ), job))
        except Exception as exc:
            self.log("video_failed", error=f"{type(exc).__name__}: {exc}")
            await self._unavailable()
            return False
        self.log("video_process_started", pid=self.proc.pid)
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._watch()),
                       asyncio.create_task(self._ready_timeout())]
        return True

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                return
            try:
                msg = json.loads(line[:65536])
            except ValueError:
                continue
            kind = msg.pop("type", None)
            if kind == "ready":
                self._ready.set()
                self.log("video_started", **msg)
                self._set("live")
            elif kind == "video_stats":
                self.log("video_stats", **msg)
            elif kind == "error":
                self.log("video_error", **msg)

    async def _ready_timeout(self) -> None:
        try:
            await asyncio.wait_for(self._ready.wait(), READY_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.log("video_failed", error=f"not publishing after {READY_TIMEOUT_S} s")
            await self.stop(unavailable=True)

    async def _watch(self) -> None:
        assert self.proc
        code = await self.proc.wait()
        if not self._stopping:
            self.log("video_exited", code=code)
            await self._unavailable()

    async def _unavailable(self) -> None:
        self._set("unavailable")
        try:
            await asyncio.wait_for(asyncio.to_thread(self.browser.call, "set_video_viewer", False), 5)
        except Exception:
            pass

    async def stop(self, unavailable: bool = False) -> None:
        """End the video process (session over, or it never got ready)."""
        self._stopping = True
        for t in self._tasks:
            if t is not asyncio.current_task():
                t.cancel()
        proc = self.proc
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        if unavailable:
            await self._unavailable()
        else:
            try:
                await asyncio.wait_for(asyncio.to_thread(self.browser.call, "set_video_viewer", False), 3)
            except Exception:
                pass
