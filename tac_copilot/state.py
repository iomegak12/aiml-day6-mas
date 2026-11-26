"""Shared state for the TAC copilot graph.

One LangGraph thread per Jira ticket (thread_id = ticket key). Each run starts with a new
engineer `request`; per-run bookkeeping (`run_steps`, `hops`) is reset by the runner, while
ticket knowledge (triage, kb, resolution, ...) persists across runs via the checkpointer.
"""

import operator
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

RESET = "__reset__"

AGENTS = ("triage", "kb", "resolution", "escalation", "composer", "ticket")


def steps_reducer(left: list[str] | None, right: list[str] | None) -> list[str]:
    """Append steps; a [RESET] update clears the list (used at the start of every run)."""
    if right and right[0] == RESET:
        return list(right[1:])
    return (left or []) + (right or [])


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def audit_entry(agent: str, action: str, **detail: Any) -> dict:
    return {"ts": now_iso(), "agent": agent, "action": action, **({"detail": detail} if detail else {})}


class TacState(TypedDict, total=False):
    # conversation with the TAC engineer
    messages: Annotated[list[AnyMessage], add_messages]
    request: str                    # current engineer instruction
    ticket: dict                    # normalised Jira issue (see tools/jira_mcp.normalise_issue)
    # specialist outputs
    triage: dict                    # TriageResult + similar_tickets
    kb: dict                        # CRAG result: question, answer, citations, docs, path, sufficient
    resolution: dict                # ResolutionPlan
    escalation: dict                # policy evaluation + decision
    reply: dict                     # draft, qa history, status, final
    ticket_actions: Annotated[list[dict], operator.add]
    # orchestration
    next_agent: str
    supervisor_reason: str
    run_steps: Annotated[list[str], steps_reducer]
    hops: int
    audit: Annotated[list[dict], operator.add]
