"""The CRM video in its own process: token, DevTools target, child env, launcher
lifecycle, and the screencast against a local Chrome (no network)."""
import asyncio
import base64
import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.voice import video_launcher  # noqa: E402
from app.voice.video_launcher import (PUBLISH_ON_BEHALF, VideoLauncher, child_env,  # noqa: E402
                                      video_identity, video_token)
from app.voice.video_process import Screencast, pick_target  # noqa: E402


def jwt_claims(token: str) -> dict:
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


# ------------------------------------------------------------------ token ----

def test_video_token_only_publishes_video_in_its_room():
    c = jwt_claims(video_token("key", "secret-123456789012345678901234567890", room_name="room-1",
                               agent_identity="agent-AJ_1", ttl_s=900))
    assert c["sub"] == video_identity("room-1") == "crm-view-room-1"
    assert c["kind"] == "agent"
    assert c["attributes"] == {PUBLISH_ON_BEHALF: "agent-AJ_1"}
    v = c["video"]
    assert v["roomJoin"] is True and v["room"] == "room-1"
    assert v["canPublish"] is True
    assert v["canSubscribe"] is False
    assert v["canPublishData"] is False
    assert v.get("canUpdateOwnMetadata", False) is False
    assert v["canPublishSources"] == ["camera"]
    assert not v.get("roomAdmin") and not v.get("roomCreate") and not v.get("roomList")
    assert 890 <= c["exp"] - c["nbf"] <= 910


def test_video_token_screen_share_source():
    c = jwt_claims(video_token("key", "secret-123456789012345678901234567890", room_name="r",
                               agent_identity="a", source="screenshare"))
    assert c["video"]["canPublishSources"] == ["screen_share"]


def test_child_env_has_the_job_but_no_keys():
    base = {"PATH": "/bin", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s",
            "ANTHROPIC_API_KEY": "a", "ASSEMBLYAI_API_KEY": "b", "LIVEKIT_URL": "wss://x"}
    env = child_env(base, {"token": "t"})
    assert json.loads(env["CEDRIC_VIDEO_JOB"]) == {"token": "t"}
    for k in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "ANTHROPIC_API_KEY", "ASSEMBLYAI_API_KEY"):
        assert k not in env
    assert env["PATH"] == "/bin" and env["PYTHONPATH"]


# ------------------------------------------------------------- DevTools ----

def test_pick_target_by_id_then_host():
    targets = [
        {"id": "w", "type": "service_worker", "url": "https://demo.us.espocrm.com/sw.js", "webSocketDebuggerUrl": "ws://w"},
        {"id": "a", "type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://a"},
        {"id": "b", "type": "page", "url": "https://demo.us.espocrm.com/#Contact", "webSocketDebuggerUrl": "ws://b"},
        {"id": "c", "type": "page", "url": "https://demo.us.espocrm.com/", "webSocketDebuggerUrl": None},
    ]
    assert pick_target(targets, "a", "demo.us.espocrm.com")["id"] == "a"
    assert pick_target(targets, "gone", "demo.us.espocrm.com")["id"] == "b"
    assert pick_target(targets, None, None)["id"] == "a"
    assert pick_target(targets[:1], None, None) is None


# ------------------------------------------------------------- launcher ----

class FakeBrowser:
    def __init__(self, endpoint=None):
        self.endpoint = endpoint if endpoint is not None else {"http": "http://127.0.0.1:1", "target_id": "T"}
        self.calls = []

    def call(self, name, *args):
        self.calls.append((name, *args))
        if name == "devtools_endpoint":
            return self.endpoint or None
        return None


def fake_child(monkeypatch, script: str):
    """Run `script` instead of app.voice.video_process (same env and pipes)."""
    real = asyncio.create_subprocess_exec

    async def spawn(exe, *args, **kw):
        return await real(exe, "-c", script, **kw)

    monkeypatch.setattr(video_launcher.asyncio, "create_subprocess_exec", spawn)


def make_launcher(browser, states, logs):
    return VideoLauncher(browser, room_name="r", agent_identity="agent-1", lk_url="wss://lk.example",
                         api_key="key", api_secret="secret-123456789012345678901234567890",
                         video_cfg={"fps": 12}, viewport={"width": 1280, "height": 800},
                         host="demo.us.espocrm.com", on_state=states.append,
                         log=lambda kind, **f: logs.append((kind, f)))


CHILD_READY_THEN_CRASH = r"""
import json, os, sys, time
job = json.loads(os.environ["CEDRIC_VIDEO_JOB"])
leak = [k for k in ("LIVEKIT_API_SECRET", "LIVEKIT_API_KEY") if k in os.environ]
print(json.dumps({"type": "ready", "identity": "crm-view-r", "leak": leak, "target": job["target_id"]}), flush=True)
print(json.dumps({"type": "video_stats", "published_fps": 11.5}), flush=True)
time.sleep(0.3)
sys.exit(3)
"""

CHILD_RUNS_UNTIL_STOPPED = r"""
import json, sys
print(json.dumps({"type": "ready"}), flush=True)
sys.stdin.read()
"""


def test_launcher_live_then_crash_marks_unavailable(monkeypatch):
    fake_child(monkeypatch, CHILD_READY_THEN_CRASH)
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    states, logs, browser = [], [], FakeBrowser()

    async def go():
        lw = make_launcher(browser, states, logs)
        assert await lw.start()
        for _ in range(100):
            if lw.state == "unavailable":
                break
            await asyncio.sleep(0.05)
        await lw.stop()

    asyncio.run(go())
    assert states == ["starting", "live", "unavailable"]
    started = dict(logs)["video_started"]
    assert started["leak"] == [] and started["target"] == "T"
    assert ("video_stats", {"published_fps": 11.5}) in logs
    assert ("video_exited", {"code": 3}) in logs
    assert ("set_video_viewer", True) in browser.calls and browser.calls[-1] == ("set_video_viewer", False)


def test_launcher_stop_ends_the_child_without_unavailable(monkeypatch):
    fake_child(monkeypatch, CHILD_RUNS_UNTIL_STOPPED)
    states, logs, browser = [], [], FakeBrowser()

    async def go():
        lw = make_launcher(browser, states, logs)
        await lw.start()
        for _ in range(100):
            if lw.state == "live":
                break
            await asyncio.sleep(0.05)
        t0 = time.time()
        await lw.stop()
        assert time.time() - t0 < 3.5
        assert lw.proc.returncode is not None

    asyncio.run(go())
    assert states == ["starting", "live"]
    assert not any(k == "video_exited" for k, _ in logs)
    assert browser.calls[-1] == ("set_video_viewer", False)


def test_launcher_without_devtools_endpoint_is_unavailable(monkeypatch):
    fake_child(monkeypatch, CHILD_RUNS_UNTIL_STOPPED)
    states, logs, browser = [], [], FakeBrowser(endpoint={})

    async def go():
        assert not await make_launcher(browser, states, logs).start()

    asyncio.run(go())
    assert states == ["starting", "unavailable"]
    assert logs[0][0] == "video_failed"


def test_launcher_not_ready_in_time(monkeypatch):
    fake_child(monkeypatch, "import sys; sys.stdin.read()")
    monkeypatch.setattr(video_launcher, "READY_TIMEOUT_S", 0.5)
    states, logs, browser = [], [], FakeBrowser()

    async def go():
        lw = make_launcher(browser, states, logs)
        await lw.start()
        await asyncio.sleep(1.5)
        assert lw.proc.returncode is not None

    asyncio.run(go())
    assert states == ["starting", "unavailable"]
    assert any(k == "video_failed" and "not publishing" in f["error"] for k, f in logs)


# ------------------------------------------------- EspoBrowser endpoint ----

def test_espo_devtools_endpoint_and_video_off(monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from app.browser.espo import EspoBrowser
    from app.config import load_config
    cfg = load_config()
    cfg = {**cfg, "browser": {**cfg.get("browser", {}), "headless": True}, "video": {"enabled": True}}
    monkeypatch.setenv("CEDRIC_VIDEO", "off")
    assert EspoBrowser(cfg).devtools_endpoint() is None
    monkeypatch.delenv("CEDRIC_VIDEO")
    b = EspoBrowser(cfg)
    try:
        try:
            ep = b.devtools_endpoint()
        except Exception as exc:
            pytest.skip(f"no local Chrome: {exc}")
        assert ep["http"] == f"http://127.0.0.1:{b.devtools_port}"
        targets = json.loads(urllib.request.urlopen(ep["http"] + "/json/list", timeout=5).read())
        assert ep["target_id"] in [t["id"] for t in targets if t["type"] == "page"]
        b.set_video_viewer(True)
        assert b.screencast_active
    finally:
        b.close()
    assert not b.screencast_active


# ---------------------------------------------- screencast (local Chrome) ----

def _free_port():
    from app.browser.espo import _free_port as fp
    return fp()


@pytest.fixture(scope="module")
def chrome_page():
    pw_mod = pytest.importorskip("playwright.sync_api")
    port = _free_port()
    pw = pw_mod.sync_playwright().start()
    try:
        browser = pw.chromium.launch(channel="chrome", headless=True,
                                     args=[f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"])
    except Exception as exc:
        pw.stop()
        pytest.skip(f"no local Chrome: {exc}")
    page = browser.new_context(viewport={"width": 640, "height": 400}).new_page()
    yield page, port
    browser.close()
    pw.stop()


def test_devtools_only_on_localhost(chrome_page):
    page, port = chrome_page
    targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
    assert any(t["type"] == "page" for t in targets)
    assert all(t["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/") for t in targets if "webSocketDebuggerUrl" in t)


def test_screencast_gets_frames_and_follows_navigation(chrome_page):
    page, port = chrome_page
    page.goto("data:text/html,<body style='background:red'><h1>one</h1></body>")
    cdp = page.context.new_cdp_session(page)
    target_id = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
    cdp.detach()

    frames: list[str] = []
    cast = Screencast(f"http://127.0.0.1:{port}", target_id, lambda data, ts: frames.append(data),
                      width=640, height=400, quality=60)
    loop = asyncio.new_event_loop()
    task = loop.create_task(cast.run())
    def run_loop():
        try:
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass

    th = threading.Thread(target=run_loop, daemon=True)
    th.start()

    def wait_for(n, timeout=10.0):
        end = time.time() + timeout
        while len(frames) < n and time.time() < end:
            page.wait_for_timeout(50)
        return len(frames) >= n

    try:
        assert wait_for(1), "no screencast frame"
        before = len(frames)
        page.goto("data:text/html,<body style='background:blue'><h1>two</h1></body>")
        assert wait_for(before + 1), "no frame after navigation"
        assert base64.b64decode(frames[-1])[:2] == b"\xff\xd8"          # JPEG
    finally:
        loop.call_soon_threadsafe(task.cancel)
        th.join(5)
