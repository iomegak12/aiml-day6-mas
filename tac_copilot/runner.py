"""TacCopilot runtime: Jira session + SQLite checkpointer + graph, with normalised streaming.

Shared by the CLI (scripts/run_cli.py) and the FastAPI app. One LangGraph thread per ticket.

Event types yielded by start()/resume():
    run_started   {thread_id, request}
    progress      {agent, stage, ...}      <- stream_mode="custom"   (get_stream_writer in agents)
    node          {agent, node}            <- stream_mode="updates"  (subgraphs=True, per-agent node progress)
    token         {agent, text}            <- stream_mode="messages" (KB answer + reply draft tokens)
    interrupt     {id, value}              <- HITL pause (__interrupt__ at the root namespace)
    done          {summary, state}
    error         {message}
"""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from tac_copilot.config import settings
from tac_copilot.graph import build_graph
from tac_copilot.state import RESET
from tac_copilot.tools.jira_mcp import JiraGateway, open_jira

DEFAULT_REQUEST = ("Work this ticket end-to-end: triage it, research the KB, build a resolution plan, check the "
                   "escalation policy, draft the customer reply and update Jira.")
TOKEN_TAGS = {"kb_answer": "kb", "reply_draft": "composer"}
STREAM_MODES = ["updates", "messages", "custom"]


def _agent_from_ns(ns: tuple) -> str | None:
    return ns[0].split(":")[0] if ns else None


def public_state(values: dict) -> dict:
    """JSON-friendly subset of the thread state for UIs."""
    keys = ("ticket", "triage", "kb", "resolution", "escalation", "reply", "ticket_actions", "run_steps", "audit",
            "request", "supervisor_reason")
    out = {k: values.get(k) for k in keys if values.get(k) is not None}
    out["messages"] = [{"role": m.type, "name": getattr(m, "name", None), "content": m.content}
                       for m in values.get("messages", [])][-20:]
    return out


class TacCopilot:
    def __init__(self, jira: JiraGateway, graph):
        self.jira = jira
        self.graph = graph

    @classmethod
    @asynccontextmanager
    async def open(cls, mode: str | None = None):
        async with open_jira(mode) as jira, AsyncSqliteSaver.from_conn_string(str(settings.checkpoint_db)) as saver:
            yield cls(jira, build_graph(jira, checkpointer=saver))

    def thread_id(self, ticket_key: str) -> str:
        return f"{self.jira.mode}:{ticket_key}"

    def config(self, ticket_key: str) -> dict:
        return {"configurable": {"thread_id": self.thread_id(ticket_key)}, "recursion_limit": 100}

    async def pending_interrupts(self, ticket_key: str) -> list[dict]:
        snap = await self.graph.aget_state(self.config(ticket_key))
        return [{"id": i.id, "value": i.value} for i in snap.interrupts]

    async def state(self, ticket_key: str) -> dict:
        snap = await self.graph.aget_state(self.config(ticket_key))
        return {"thread_id": self.thread_id(ticket_key), "next": list(snap.next),
                "interrupts": [{"id": i.id, "value": i.value} for i in snap.interrupts],
                **public_state(snap.values or {})}

    async def start(self, ticket_key: str, request: str | None = None) -> AsyncIterator[dict]:
        if await self.pending_interrupts(ticket_key):
            yield {"type": "error", "message": "This ticket has a pending approval; resolve it first."}
            return
        request = (request or "").strip() or DEFAULT_REQUEST
        ticket = await self.jira.get_issue(ticket_key)
        inputs = {"request": request, "ticket": ticket, "messages": [HumanMessage(request, name="engineer")],
                  "run_steps": [RESET], "hops": 0}
        yield {"type": "run_started", "thread_id": self.thread_id(ticket_key), "request": request,
               "ticket": {k: ticket.get(k) for k in ("key", "summary", "status", "priority", "customer")}}
        async for ev in self._stream(inputs, ticket_key):
            yield ev

    async def resume(self, ticket_key: str, decision: dict) -> AsyncIterator[dict]:
        pending = await self.pending_interrupts(ticket_key)
        if not pending:
            yield {"type": "error", "message": "Nothing to resume for this ticket."}
            return
        yield {"type": "resumed", "thread_id": self.thread_id(ticket_key), "decision": decision}
        async for ev in self._stream(Command(resume=decision), ticket_key):
            yield ev

    async def _stream(self, inputs: Any, ticket_key: str) -> AsyncIterator[dict]:
        cfg = self.config(ticket_key)
        try:
            async for part in self.graph.astream(inputs, cfg, stream_mode=STREAM_MODES, subgraphs=True,
                                                 version="v2"):
                ev = self._normalise(part)
                if ev:
                    yield ev
        except Exception as exc:  # surface failures to the UI instead of dropping the stream
            yield {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            return
        snap = await self.graph.aget_state(cfg)
        values = snap.values or {}
        last = values.get("messages", [])[-1].content if values.get("messages") else ""
        yield {"type": "done" if not snap.interrupts else "paused", "summary": last if not snap.interrupts else "",
               "interrupts": [{"id": i.id, "value": i.value} for i in snap.interrupts]}

    @staticmethod
    def _normalise(part: dict) -> dict | None:
        kind, ns, data = part["type"], part["ns"], part["data"]
        if kind == "custom":
            return {"type": "progress", **data}
        if kind == "messages":
            chunk, meta = data
            tags = meta.get("tags") or []
            agent = next((TOKEN_TAGS[t] for t in tags if t in TOKEN_TAGS), None)
            text = chunk.content if isinstance(chunk.content, str) else ""
            if agent and text:
                return {"type": "token", "agent": agent, "text": text}
            return None
        if kind == "updates":
            if "__interrupt__" in data:
                if ns:  # the same interrupt is re-emitted at the root namespace; report it once
                    return None
                intr = data["__interrupt__"][0]
                return {"type": "interrupt", "id": intr.id, "value": intr.value}
            agent = _agent_from_ns(ns)
            if agent:
                return {"type": "node", "agent": agent, "node": next(iter(data), None)}
            node = next(iter(data), None)
            if node and node != "supervisor":
                return {"type": "agent_done", "agent": node}
        return None
