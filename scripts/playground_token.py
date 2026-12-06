"""Print a LiveKit URL + access token for joining a room from the Agents Playground.

Usage: .venv/bin/python scripts/playground_token.py [room-name]

The worker (app.voice.worker dev) is dispatched automatically to every new room
in the project, so any fresh room name works. The token is valid for 6 hours.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from livekit import api

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

room = sys.argv[1] if len(sys.argv) > 1 else f"cedric-{time.strftime('%H%M%S')}"
token = (
    api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
    .with_identity(f"tester-{time.strftime('%H%M%S')}")
    .with_name("Tester")
    .with_grants(api.VideoGrants(room_join=True, room=room))
    .with_ttl(timedelta(hours=6))
    .to_jwt()
)
print(f"LiveKit URL : {os.environ['LIVEKIT_URL']}")
print(f"Room        : {room}")
print(f"Token       : {token}")
