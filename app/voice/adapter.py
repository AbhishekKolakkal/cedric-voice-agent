"""LangGraph-as-LLM for LiveKit, built on livekit.plugins.langchain.LLMAdapter.

Two behaviours of the stock adapter don't fit our graph, so they are overridden:

1. Input. The stock adapter re-sends the whole LiveKit chat context every turn
   and de-duplicates by matching string replies. Our graph keeps its own history
   in a checkpointer (one thread per session), its replies carry thinking blocks
   (list content), and that history must stay append-only. So only the newest
   user message is sent; the checkpoint has everything else.

2. Output. stream_mode="custom": the graph's `speak` node emits only the reply
   that passed `finalize`, so a reply the app blocked is never spoken.

Interruptions. When LiveKit interrupts a reply while the graph is still running,
it cancels this stream. The graph run itself is shielded so it can finish
cleanly (keeping its checkpoint consistent): the shared cancel token makes it
skip any queued tool calls and stop. Either way, the next run is flagged
`interrupted`, which makes the gate clear any pending confirmation.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable

from langchain_core.messages import HumanMessage
from livekit.plugins.langchain import LLMAdapter
from livekit.plugins.langchain.langgraph import LangGraphStream, _to_chat_chunk

from app.agent.graph import INITIAL_STATE


class CedricLLM(LLMAdapter):
    def __init__(self, graph: Any, *, config: dict, cancel: threading.Event,
                 on_run_start: Callable[[str], None] | None = None,
                 on_reply: Callable[[str], None] | None = None) -> None:
        super().__init__(graph, config=config, stream_mode="custom")
        self.cancel = cancel
        self.on_reply = on_reply
        self.pending_interrupt = False
        self.on_run_start = on_run_start
        self._running: asyncio.Task | None = None
        self._sent_ids: set[str] = set()
        self._first = True

    def mark_interrupted(self) -> None:
        """Called when the user talks over the agent (speech or thinking)."""
        self.pending_interrupt = True
        if self._running and not self._running.done():
            self.cancel.set()

    def chat(self, *, chat_ctx, tools=None, conn_options=None, **kwargs):  # type: ignore[override]
        from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
        return CedricStream(
            self, chat_ctx=chat_ctx, tools=tools or [], graph=self._graph,
            conn_options=conn_options or DEFAULT_API_CONNECT_OPTIONS, config=self._config,
            context=self._context, subgraphs=self._subgraphs, stream_mode=self._stream_mode,
        )


def newest_user_message(chat_ctx: Any) -> Any | None:
    for msg in reversed(chat_ctx.messages()):
        if msg.role == "user" and (msg.text_content or "").strip():
            return msg
    return None


class CedricStream(LangGraphStream):
    async def _run(self) -> None:
        adapter: CedricLLM = self._llm  # type: ignore[assignment]

        # A previous (interrupted) run may still be finishing its browser call.
        if adapter._running and not adapter._running.done():
            try:
                await asyncio.shield(adapter._running)
            except Exception:
                pass

        msg = newest_user_message(self._chat_ctx)
        if msg is None or msg.id in adapter._sent_ids:
            return
        adapter._sent_ids.add(msg.id)
        text = msg.text_content.strip()

        payload: dict[str, Any] = {"messages": [HumanMessage(content=text, id=msg.id)]}
        if adapter._first:
            payload = {**INITIAL_STATE, **payload}
            adapter._first = False
        if adapter.pending_interrupt:
            payload["interrupted"] = True
            adapter.pending_interrupt = False
        adapter.cancel.clear()
        if adapter.on_run_start:
            adapter.on_run_start(text)

        task = asyncio.create_task(self._drive(payload), name="cedric_graph_run")
        adapter._running = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            adapter.mark_interrupted()
            raise

    async def _drive(self, payload: dict) -> None:
        async for item in self._graph.astream(payload, self._config, stream_mode="custom"):
            chunk = _to_chat_chunk(item)
            if chunk is None:
                continue
            adapter: CedricLLM = self._llm  # type: ignore[assignment]
            if adapter.on_reply and isinstance(item, str):
                adapter.on_reply(item)     # e.g. the echo guard learns what will be spoken
            try:
                self._event_ch.send_nowait(chunk)
            except Exception:
                pass   # stream already closed (interrupted): the reply is dropped


__all__ = ["CedricLLM", "newest_user_message"]
