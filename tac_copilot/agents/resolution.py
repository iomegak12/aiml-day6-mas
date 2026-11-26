"""Troubleshooting / Resolution agent: tool-calling loop -> structured ResolutionPlan.

    agent <-> tools (ToolNode, max MAX_TOOL_ROUNDS) -> finalize -> END
"""

import operator
from typing import Annotated, Literal, TypedDict

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from pydantic import BaseModel, Field

from tac_copilot.llm import agent_model
from tac_copilot.state import audit_entry, steps_reducer
from tac_copilot.tools.diagnostics import DIAGNOSTIC_TOOLS

MAX_TOOL_ROUNDS = 5


class ResolutionPlan(BaseModel):
    root_cause: str
    customer_affected: bool | None = Field(description="Is the customer's version affected by the identified defect?")
    diagnosis_steps: list[str] = Field(description="Ordered checks with exact CLI commands")
    workaround: str
    workaround_commands: list[str]
    fix_available: bool | None = Field(description="Does a released version fix the defect? None if unknown")
    fixed_in: str = Field(description="Release that fixes it, or ''")
    recommended_version: str = Field(description="Version the customer should upgrade to, or ''")
    data_to_collect: list[str] = Field(description="Logs/outputs to request from the customer")
    confidence: Literal["high", "medium", "low"]
    references: list[str] = Field(description="KB / RN / ticket ids used")


class ResIn(TypedDict, total=False):
    request: str
    ticket: dict
    triage: dict
    kb: dict


class ResOut(TypedDict, total=False):
    resolution: dict
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class ResState(ResIn, ResOut, total=False):
    messages: Annotated[list[AnyMessage], add_messages]   # private scratchpad (not in input/output schema)
    rounds: int


SYSTEM = ("You are a senior TAC troubleshooting engineer for Veridane Networks. Using the triage and KB findings, "
          "build a resolution plan. Use tools to: verify whether the customer's version is affected "
          "(check_version_affected for each candidate KB), pull the exact diagnosis/workaround "
          "(diagnostic_checklist), check release notes for the fix/upgrade path (release_notes_lookup), and look at "
          "similar resolved cases when the KB is thin (similar_cases). Call one tool at a time. Stop calling tools "
          "once you have enough evidence, then reply 'READY'.")


def _brief(s: ResState) -> str:
    t, tr, kb = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}
    return (f"Ticket {t.get('key', 'n/a')}: {t.get('summary', s.get('request', ''))}\n"
            f"Product/version: {tr.get('product')} {tr.get('version')} | error code: {tr.get('error_code') or 'n/a'}\n"
            f"Symptoms: {'; '.join(tr.get('symptoms', []))}\n"
            f"KB answer (sufficient={kb.get('sufficient')}, citations={kb.get('citations')}):\n{kb.get('answer', 'n/a')}\n"
            f"Engineer request: {s.get('request', '')}")


async def agent(s: ResState) -> dict:
    msgs = s.get("messages") or [SystemMessage(SYSTEM), HumanMessage(_brief(s))]
    model = agent_model().bind_tools(DIAGNOSTIC_TOOLS, parallel_tool_calls=False)
    ai = await model.ainvoke(msgs)
    for tc in ai.tool_calls:
        get_stream_writer()({"agent": "resolution", "stage": "tool_call", "tool": tc["name"], "args": tc["args"]})
    new = [ai] if s.get("messages") else [*msgs, ai]
    return {"messages": new, "rounds": s.get("rounds", 0) + 1}


def route(s: ResState) -> str:
    last = s["messages"][-1]
    if getattr(last, "tool_calls", None) and s.get("rounds", 0) <= MAX_TOOL_ROUNDS:
        return "tools"
    return "finalize"


async def finalize(s: ResState) -> dict:
    transcript = "\n\n".join(f"{m.type.upper()}: {m.content}" for m in s["messages"]
                             if m.content and m.type != "system")
    plan: ResolutionPlan = await agent_model().with_structured_output(ResolutionPlan).ainvoke(
        "Produce the final resolution plan from this investigation. Only use facts present in the transcript.\n\n"
        + transcript)
    res = plan.model_dump()
    get_stream_writer()({"agent": "resolution", "stage": "plan", "confidence": res["confidence"],
                         "fixed_in": res["fixed_in"], "fix_available": res["fix_available"]})
    return {"resolution": res,
            "audit": [audit_entry("resolution", "planned", confidence=res["confidence"], fixed_in=res["fixed_in"],
                                  references=res["references"])],
            "run_steps": ["resolution"]}


def build_resolution_agent():
    g = StateGraph(ResState, input_schema=ResIn, output_schema=ResOut)
    g.add_node("agent", agent)
    g.add_node("tools", ToolNode(DIAGNOSTIC_TOOLS))
    g.add_node("finalize", finalize)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route, ["tools", "finalize"])
    g.add_edge("tools", "agent")
    g.add_edge("finalize", END)
    return g.compile(name="resolution")
