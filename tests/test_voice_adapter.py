"""Offline tests for the LiveKit adapter (app/voice/adapter.py) with a fake graph."""
import asyncio
import sys
import threading
from pathlib import Path

import pytest
from livekit.agents.llm import ChatContext

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.voice.adapter import CedricLLM  # noqa: E402
from app.voice.providers import keyterms  # noqa: E402
from app.knowledge.build_software_map import main as build_map  # noqa: E402
from app.knowledge.store import JsonKnowledgeStore  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class FakeGraph:
    """Records each run's input; yields one reply per run (stream_mode='custom')."""

    checkpointer = None

    def __init__(self):
        self.payloads: list[dict] = []
        self.release = asyncio.Event()
        self.block = False
        self.finished = 0

    async def astream(self, payload, config, stream_mode="custom", **kw):
        self.payloads.append(payload)
        if self.block:
            await self.release.wait()      # simulates a long browser call
        self.finished += 1
        yield f"reply {len(self.payloads)}"


async def collect(llm, ctx):
    out = []
    async with llm.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                out.append(chunk.delta.content)
    return out


def make(graph):
    return CedricLLM(graph, config={"configurable": {"thread_id": "t"}}, cancel=threading.Event())


def test_sends_only_newest_user_message_once():
    async def run():
        graph = FakeGraph()
        llm = make(graph)
        ctx = ChatContext.empty()
        ctx.add_message(role="assistant", content="Hi, I'm Cedric.")
        ctx.add_message(role="user", content="create a contact")
        assert await collect(llm, ctx) == ["reply 1"]
        ctx.add_message(role="assistant", content="reply 1")
        ctx.add_message(role="user", content="last name Lee")
        assert await collect(llm, ctx) == ["reply 2"]
        assert await collect(llm, ctx) == []          # same newest message: not sent again
        return graph.payloads

    first, second = asyncio.run(run())
    assert [m.content for m in first["messages"]] == ["create a contact"]
    assert first["phase"] == "collecting"              # initial state only on the first run
    assert [m.content for m in second["messages"]] == ["last name Lee"]
    assert "phase" not in second and "interrupted" not in second


def test_interrupt_while_thinking_cancels_and_flags_next_run():
    async def run():
        graph = FakeGraph()
        graph.block = True
        llm = make(graph)
        ctx = ChatContext.empty()
        ctx.add_message(role="user", content="Ann Lee")
        stream = llm.chat(chat_ctx=ctx)
        consumer = asyncio.create_task(stream.__anext__())
        await asyncio.sleep(0.05)                     # graph is "running a browser call"
        await stream.aclose()                         # LiveKit interrupts the reply
        consumer.cancel()
        assert llm.cancel.is_set()                    # queued tool calls will be skipped
        assert graph.finished == 0                    # ...but the running run was not killed
        graph.release.set()                           # the browser call finishes
        graph.block = False
        ctx.add_message(role="user", content="yes")
        out = await collect(llm, ctx)                 # waits for the old run, then runs
        return graph, llm, out

    graph, llm, out = asyncio.run(run())
    assert graph.finished == 2
    assert graph.payloads[1]["interrupted"] is True  # gate will clear any pending confirmation
    assert not llm.cancel.is_set()                    # cleared for the new run
    assert out == ["reply 2"]


def test_interrupt_while_speaking_flags_next_run():
    async def run():
        graph = FakeGraph()
        llm = make(graph)
        ctx = ChatContext.empty()
        ctx.add_message(role="user", content="save it")
        await collect(llm, ctx)
        llm.mark_interrupted()                        # speech handle was interrupted
        assert not llm.cancel.is_set()                # nothing running, nothing to cancel
        ctx.add_message(role="user", content="yes")
        await collect(llm, ctx)
        return graph.payloads

    payloads = asyncio.run(run())
    assert payloads[1]["interrupted"] is True


def test_keyterms_from_software_map(tmp_path):
    out = tmp_path / "software.json"
    build_map(["--raw", str(ROOT / "tests/fixtures/espo_raw"), "--out", str(out)])
    terms = keyterms(JsonKnowledgeStore(out))
    assert "Contacts" in terms and "First Name" in terms and "Postal Code" in terms
    assert len(terms) == len({t.lower() for t in terms})          # no duplicates
    assert len(keyterms(JsonKnowledgeStore(out), max_terms=3)) == 3
