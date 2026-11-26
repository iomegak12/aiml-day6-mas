"""Response Composer & QA agent (evaluator-optimizer) with a HITL approval gate.

    draft -> qa --revise (max 3)--> draft
              `--pass--> approval_gate -> END
                         (interrupt() for P1/P2 per config/sla_policy.yaml)
"""

import operator
from typing import Annotated, Literal, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from tac_copilot.llm import agent_model, generation_model
from tac_copilot.policy import requires_reply_approval
from tac_copilot.state import audit_entry, now_iso, steps_reducer

MAX_ITERATIONS = 3


class QAResult(BaseModel):
    verdict: Literal["pass", "revise"]
    grounded: bool = Field(description="Every technical claim is supported by the KB answer / resolution plan")
    technical_accuracy: int = Field(ge=1, le=5)
    tone: int = Field(ge=1, le=5, description="Empathetic, professional, no blame, no internal jargon")
    issues: list[str]
    feedback: str = Field(description="Concrete instructions for the writer; empty when verdict is pass")


class ComposerIn(TypedDict, total=False):
    request: str
    ticket: dict
    triage: dict
    kb: dict
    resolution: dict
    escalation: dict


class ComposerOut(TypedDict, total=False):
    reply: dict
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class ComposerState(ComposerIn, ComposerOut, total=False):
    draft: str
    qa: list[dict]
    iterations: int


def _emit(stage: str, **data):
    get_stream_writer()({"agent": "composer", "stage": stage, **data})


def _context(s: ComposerState) -> str:
    t, tr, kb = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}
    res, esc = s.get("resolution") or {}, s.get("escalation") or {}
    parts = [f"Ticket {t.get('key', '')} from {t.get('customer') or 'the customer'}: {t.get('summary', '')}",
             f"Triage: {tr.get('product', '')} {tr.get('version', '')} | {tr.get('severity', '')} | "
             f"sentiment {tr.get('sentiment', '')} | {tr.get('summary', '')}",
             f"KB findings (sufficient={kb.get('sufficient')}):\n{kb.get('answer', 'n/a')}"]
    if res:
        parts.append(f"Resolution plan: {res}")
    if esc:
        parts.append(f"Escalation: escalate={esc.get('escalate')} status={esc.get('status')} "
                     f"tier={esc.get('tier_name')} sla={esc.get('sla')}")
    if s.get("request"):
        parts.append(f"Engineer instruction: {s['request']}")
    return "\n\n".join(parts)


async def draft(s: ComposerState) -> dict:
    it = s.get("iterations", 0) + 1
    feedback = s["qa"][-1]["feedback"] if s.get("qa") else ""
    _emit("drafting", iteration=it)
    prompt = (
        "Write the customer-facing reply for this TAC ticket, on behalf of Veridane Networks TAC.\n"
        "Rules: acknowledge impact; explain cause plainly; give the workaround with exact commands; state the fixed "
        "release / upgrade path if known; list any information still needed from the customer; if the case is "
        "escalated, say a senior engineering team is engaged and when the next update will come (use the SLA "
        "response target). Never mention internal tiers, KB ids, ticket ids of other customers or tool names. "
        "Do not invent facts beyond the context. If the KB is insufficient, do not guess a root cause; explain "
        "next diagnostic steps instead. Plain text email body, no subject line.\n\n"
        f"{_context(s)}" + (f"\n\nPrevious draft:\n{s['draft']}\n\nQA feedback to address:\n{feedback}" if feedback else ""))
    msg = await generation_model().ainvoke(prompt, config={"tags": ["reply_draft"]})
    return {"draft": msg.content, "iterations": it}


async def qa(s: ComposerState) -> dict:
    prompt = ("You are the TAC quality reviewer. Grade the draft reply against the case context. Fail it if it "
              "contains claims not supported by the context, wrong versions/commands, internal jargon (tiers, KB ids,"
              " other customers), or a cold tone.\n\n"
              f"<context>\n{_context(s)}\n</context>\n\n<draft>\n{s['draft']}\n</draft>")
    result: QAResult = await agent_model().with_structured_output(QAResult).ainvoke(prompt)
    _emit("qa", iteration=s["iterations"], verdict=result.verdict, issues=result.issues)
    return {"qa": (s.get("qa") or []) + [{"iteration": s["iterations"], **result.model_dump()}]}


def after_qa(s: ComposerState) -> str:
    if s["qa"][-1]["verdict"] == "pass" or s["iterations"] >= MAX_ITERATIONS:
        return "approval_gate"
    return "draft"


def approval_gate(s: ComposerState) -> dict:
    severity = (s.get("triage") or {}).get("severity", "P3")
    reply = {"draft": s["draft"], "qa": s["qa"], "iterations": s["iterations"], "severity": severity,
             "qa_passed": s["qa"][-1]["verdict"] == "pass", "created": now_iso()}
    if requires_reply_approval(severity) or not reply["qa_passed"]:
        _emit("awaiting_approval", severity=severity)
        decision = interrupt({
            "type": "reply_approval", "agent": "composer",
            "title": f"Approve customer reply ({severity})",
            "summary": f"QA {'passed' if reply['qa_passed'] else 'did NOT pass'} after {s['iterations']} "
                       f"iteration(s). Edit the text if needed before approving.",
            "proposed_action": {"reply": s["draft"]},
            "qa": s["qa"][-1],
        }) or {}
        approved = bool(decision.get("approved"))
        reply.update(status="approved" if approved else "rejected", approved_by="engineer",
                     final=(decision.get("edited_text") or s["draft"]) if approved else None,
                     engineer_comment=decision.get("comment", ""))
    else:
        reply.update(status="approved", approved_by="auto (policy)", final=s["draft"])
    _emit("reply_" + reply["status"])
    return {"reply": reply,
            "audit": [audit_entry("composer", f"reply_{reply['status']}", severity=severity,
                                  iterations=s["iterations"], approved_by=reply.get("approved_by"))],
            "run_steps": ["composer"]}


def build_composer_agent():
    g = StateGraph(ComposerState, input_schema=ComposerIn, output_schema=ComposerOut)
    g.add_node("draft", draft)
    g.add_node("qa", qa)
    g.add_node("approval_gate", approval_gate)
    g.add_edge(START, "draft")
    g.add_edge("draft", "qa")
    g.add_conditional_edges("qa", after_qa, ["draft", "approval_gate"])
    g.add_edge("approval_gate", END)
    return g.compile(name="composer")
