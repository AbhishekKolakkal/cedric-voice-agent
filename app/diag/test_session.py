"""Drive one typed session against the deployed agent and measure the video.

    python -m app.diag.test_session                 # default scripted turns
    python -m app.diag.test_session --no-video      # don't subscribe to the video (less CPU here)

Joins a new room "diag-<time>" as a visitor (needs LIVEKIT_URL / _API_KEY /
_API_SECRET), sends typed turns on lk.chat (quick mode, a contact form with a
CedricTest name, lists; nothing is saved), prints Cedric's replies, and counts
the "crm-view" frames received per second and who published them. Prints a
JSON summary at the end. Run it from your own machine to keep its CPU out of
the server's numbers.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time

from livekit import api, rtc

TURNS = [
    "skip the explanations and just do it: create a new contact",
    "first name Ann, last name CedricTest Loop",
    "her email is ann.loop@example.com",
    "show me the accounts list",
    "yes, discard it",
    "now open the contacts list",
]


async def run(turns: list[str], video: bool, hold_s: float, agent_name: str = "") -> dict:
    load = os.environ
    room_name = f"diag-{int(time.time())}"
    tok = (api.AccessToken(load["LIVEKIT_API_KEY"], load["LIVEKIT_API_SECRET"])
           .with_identity("diag-visitor").with_name("diag")
           .with_grants(api.VideoGrants(room_join=True, room=room_name)))
    if agent_name:          # a worker started with CEDRIC_AGENT_NAME only takes dispatched jobs
        tok = tok.with_room_config(api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=agent_name)]))
    token = tok.to_jwt()
    room = rtc.Room()
    replies: asyncio.Queue = asyncio.Queue()
    t0 = time.time()
    frames: list[float] = []
    publisher: dict = {}

    def on_text(reader, identity):
        async def read():
            text = await reader.read_all()
            if identity != "diag-visitor" and text.strip():
                await replies.put(text.strip())
        asyncio.ensure_future(read())

    room.register_text_stream_handler("lk.transcription", on_text)

    @room.on("track_subscribed")
    def _sub(track, pub, participant):
        if pub.name == "crm-view":
            publisher.update(identity=participant.identity,
                             kind=rtc.ParticipantKind.Name(participant.kind),
                             on_behalf=participant.attributes.get("lk.publish_on_behalf"))
            if video:
                async def count():
                    async for _ in rtc.VideoStream(track):
                        frames.append(time.time())
                asyncio.ensure_future(count())

    await room.connect(load["LIVEKIT_URL"], token, options=rtc.RoomOptions(auto_subscribe=True))
    print(f"joined {room_name}", flush=True)

    async def reply(timeout=120):
        text = await asyncio.wait_for(replies.get(), timeout)
        print(f"cedric ({time.time() - t0:5.1f}s)> {text}", flush=True)

    agent_at = None
    while agent_at is None:
        if any(p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT and "lk.publish_on_behalf" not in p.attributes
               for p in room.remote_participants.values()):
            agent_at = time.time() - t0
        elif time.time() - t0 > 90:
            raise SystemExit("no agent joined within 90 s")
        else:
            await asyncio.sleep(0.1)
    await reply()
    greeted_at = time.time() - t0
    for t in turns:
        await asyncio.sleep(1.0)
        print(f"you    ({time.time() - t0:5.1f}s)> {t}", flush=True)
        await room.local_participant.send_text(t, topic="lk.chat")
        await reply()
    await asyncio.sleep(hold_s)
    end = time.time()
    await room.disconnect()
    out = {"room": room_name, "agent_joined_s": round(agent_at, 1), "greeting_s": round(greeted_at, 1),
           "session_s": round(end - t0, 1), "video_publisher": publisher or None}
    if video and frames:
        span = frames[-1] - frames[0]
        gaps = sorted(b - a for a, b in zip(frames, frames[1:]))
        out["video"] = {"frames": len(frames), "avg_fps": round(len(frames) / span, 1) if span else None,
                        "first_frame_s": round(frames[0] - t0, 1),
                        "max_gap_s": round(gaps[-1], 2) if gaps else None,
                        "p95_gap_ms": round(gaps[int(len(gaps) * 0.95)] * 1000) if gaps else None}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-video", action="store_true")
    ap.add_argument("--hold", type=float, default=15, help="seconds to stay after the last reply")
    ap.add_argument("--agent-name", default=os.environ.get("CEDRIC_AGENT_NAME", ""),
                    help="dispatch to a worker started with this CEDRIC_AGENT_NAME")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(TURNS, not a.no_video, a.hold, a.agent_name))))


if __name__ == "__main__":
    main()
