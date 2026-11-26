"""Ticket Management agent.

    post_reply (deterministic: approved reply text is posted verbatim)
      -> agent <-> tools (LLM + curated Jira MCP tools; closing transitions are HITL-guarded)
      -> refresh (re-read the issue) -> END
"""

import json
import operator
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from tac_copilot.llm import agent_model
from tac_copilot.state import audit_entry, now_iso, steps_reducer
from tac_copilot.tools.jira_mcp import JiraGateway

MAX_TOOL_ROUNDS = 6


class TicketIn(TypedDict, total=False):
    request: str
    ticket: dict
    triage: dict
    kb: dict
    resolution: dict
    escalation: dict
    reply: dict


class TicketOut(TypedDict, total=False):
    ticket: dict
    reply: dict
    ticket_actions: Annotated[list[dict], operator.add]
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class TicketState(TicketIn, TicketOut, total=False):
    messages: Annotated[list[AnyMessage], add_messages]   # private scratchpad
    rounds: int


SYSTEM = """You are the Ticket Management agent of a TAC copilot working in Jira project {project}.
You act on ticket {key} only (unless the engineer explicitly names another issue).
Default duties, in order:
1. If the ticket status is a 'to do'/'open' style status, move it to 'In Progress' (jira_get_transitions, then jira_transition_issue).
2. Add ONE internal work note with jira_add_comment, starting with "[Internal note] TAC Copilot summary". Include: triage (product/version/severity/category), KB findings with citations, resolution plan highlights, escalation status, reply status. Skip this if a note with identical content was already added in this run.
3. Carry out any explicit engineer instruction (e.g. link duplicates, change priority/labels, close/resolve the ticket).
Never close or resolve the ticket unless the engineer explicitly asked for it. Never post customer-facing replies (already handled).
Call one tool at a time. When finished, reply with a one-paragraph summary of what you changed."""


def build_ticket_agent(jira: JiraGateway):
    tools = jira.agent_tools()

    async def post_reply(s: TicketState) -> dict:
        reply, t = dict(s.get("reply") or {}), s.get("ticket") or {}
        if reply.get("status") != "approved" or reply.get("posted") or not t.get("key"):
            return {}
        await jira.add_comment(t["key"], f"[Customer reply]\n\n{reply['final']}")
        reply.update(posted=True, posted_at=now_iso())
        get_stream_writer()({"agent": "ticket", "stage": "reply_posted", "key": t["key"]})
        return {"reply": reply, "ticket_actions": [{"action": "customer_reply", "key": t["key"]}],
                "audit": [audit_entry("ticket", "reply_posted", key=t["key"])]}

    async def agent(s: TicketState) -> dict:
        t = s.get("ticket") or {}
        if not s.get("messages"):
            context = {
                "ticket": {k: t.get(k) for k in ("key", "status", "priority", "labels", "customer", "product",
                                                 "version", "summary")},
                "triage": {k: (s.get("triage") or {}).get(k) for k in ("product", "version", "severity", "category",
                                                                        "summary", "sentiment")},
                "kb": {k: (s.get("kb") or {}).get(k) for k in ("sufficient", "citations", "answer")},
                "resolution": s.get("resolution"),
                "escalation": {k: (s.get("escalation") or {}).get(k) for k in ("status", "tier_name", "reasons")},
                "reply": {k: (s.get("reply") or {}).get(k) for k in ("status", "posted", "approved_by")},
            }
            msgs = [SystemMessage(SYSTEM.format(project=jira.project_key, key=t.get("key"))),
                    HumanMessage(f"Engineer request: {s.get('request', '')}\n\nCase context:\n"
                                 f"{json.dumps(context, indent=1, default=str)[:7000]}")]
        else:
            msgs = []
        model = agent_model().bind_tools(tools, parallel_tool_calls=False)
        ai = await model.ainvoke((s.get("messages") or []) + msgs)
        for tc in ai.tool_calls:
            get_stream_writer()({"agent": "ticket", "stage": "tool_call", "tool": tc["name"],
                                 "args": {k: (str(v)[:120]) for k, v in tc["args"].items()}})
        return {"messages": msgs + [ai], "rounds": s.get("rounds", 0) + 1}

    def route(s: TicketState) -> str:
        last = s["messages"][-1]
        return "tools" if getattr(last, "tool_calls", None) and s.get("rounds", 0) <= MAX_TOOL_ROUNDS else "refresh"

    async def refresh(s: TicketState) -> dict:
        t = s.get("ticket") or {}
        actions = []
        for m in s.get("messages", []):
            for tc in getattr(m, "tool_calls", None) or []:
                if tc["name"] not in ("jira_get_issue", "jira_search", "jira_get_transitions"):
                    actions.append({"action": tc["name"], "args": {k: str(v)[:200] for k, v in tc["args"].items()}})
        results = [m.content for m in s.get("messages", []) if isinstance(m, ToolMessage)]
        summary = s["messages"][-1].content if s.get("messages") else ""
        fresh = await jira.get_issue(t["key"]) if t.get("key") else t
        get_stream_writer()({"agent": "ticket", "stage": "updated", "status": fresh.get("status"),
                             "actions": [a["action"] for a in actions]})
        return {"ticket": fresh, "ticket_actions": actions,
                "audit": [audit_entry("ticket", "updated", status=fresh.get("status"),
                                      actions=[a["action"] for a in actions], summary=summary[:400],
                                      tool_results=len(results))],
                "run_steps": ["ticket"]}

    g = StateGraph(TicketState, input_schema=TicketIn, output_schema=TicketOut)
    g.add_node("post_reply", post_reply)
    g.add_node("agent", agent)
    g.add_node("tools", ToolNode(tools, handle_tool_errors=True))
    g.add_node("refresh", refresh)
    g.add_edge(START, "post_reply")
    g.add_edge("post_reply", "agent")
    g.add_conditional_edges("agent", route, ["tools", "refresh"])
    g.add_edge("tools", "agent")
    g.add_edge("refresh", END)
    return g.compile(name="ticket")
