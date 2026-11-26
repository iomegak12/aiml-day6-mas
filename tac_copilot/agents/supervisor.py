"""Supervisor: LLM routing with deterministic guardrails, via Command(goto=...)."""

from typing import Literal

from langchain_core.messages import AIMessage
from langgraph.config import get_stream_writer
from langgraph.graph import END
from langgraph.types import Command
from pydantic import BaseModel, Field

from tac_copilot.llm import agent_model
from tac_copilot.state import AGENTS, TacState, audit_entry

MAX_HOPS = 10

AGENT_CARDS = {
    "triage": "Intake & Triage: classify product/version/severity/sentiment, find similar resolved cases.",
    "kb": "KB Retrieval (Corrective RAG): research KB articles, release notes, guides and resolved tickets.",
    "resolution": "Troubleshooting/Resolution: verify affected versions, diagnosis steps, workaround, fix/upgrade.",
    "escalation": "Escalation: apply SLA/escalation policy; if triggered, prepare hand-off and request approval.",
    "composer": "Response Composer & QA: draft + quality-check the customer reply (approval for P1/P2).",
    "ticket": "Ticket Management (Jira): status transitions, internal work notes, post approved reply, links, "
              "closing on engineer request.",
}

DEFAULT_ORDER = ["triage", "kb", "resolution", "escalation", "composer", "ticket"]


class Route(BaseModel):
    next: Literal["triage", "kb", "resolution", "escalation", "composer", "ticket", "FINISH"]
    reason: str = Field(description="One short sentence")


def _status(s: TacState) -> str:
    t, tr, kb = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}
    res, esc, rep = s.get("resolution") or {}, s.get("escalation") or {}, s.get("reply") or {}
    return "\n".join([
        f"ticket: {t.get('key', 'none')} status={t.get('status')} priority={t.get('priority')}",
        f"triage: {'done' if tr else 'missing'} {tr.get('product', '')} {tr.get('version', '')} {tr.get('severity', '')}",
        f"kb: {'missing' if not kb else ('sufficient' if kb.get('sufficient') else 'INSUFFICIENT')} {kb.get('citations', '')}",
        f"resolution: {'missing' if not res else res.get('confidence') + ' confidence'}",
        f"escalation: {esc.get('status', 'not evaluated')}",
        f"reply: {rep.get('status', 'none')}{' (posted)' if rep.get('posted') else ''}",
        f"already run in THIS request: {s.get('run_steps') or []}",
    ])


def _allowed(s: TacState) -> list[str]:
    done = set(s.get("run_steps") or [])
    ok = []
    for a in AGENTS:
        if a in done:
            continue
        if a in ("kb", "resolution", "escalation", "composer") and not (s.get("triage") or "triage" in done) \
                and (s.get("ticket") or {}).get("key"):
            continue  # ticket work needs triage first
        if a in ("resolution", "composer") and not s.get("kb"):
            continue
        if a == "ticket" and not (s.get("ticket") or {}).get("key"):
            continue
        ok.append(a)
    return ok


def _final_summary(s: TacState) -> str:
    t, tr, kb = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}
    res, esc, rep = s.get("resolution") or {}, s.get("escalation") or {}, s.get("reply") or {}
    lines = [f"**{t.get('key', 'Request')}** handled by: {' -> '.join(s.get('run_steps') or []) or 'no agents'}"]
    if tr:
        lines.append(f"- Triage: {tr.get('product')} {tr.get('version')} | {tr.get('severity')} | {tr.get('category')}"
                     f" | sentiment {tr.get('sentiment')}")
    if kb:
        lines.append(f"- KB: {'grounded in ' + ', '.join(kb.get('citations', [])) if kb.get('sufficient') else 'no match'}")
    if res:
        lines.append(f"- Resolution: {res.get('confidence')} confidence, fixed in {res.get('fixed_in') or 'n/a'}")
    if esc:
        target = {"applied": " -> ", "approved": " -> ", "rejected": " (engineer rejected "}.get(esc.get("status"))
        lines.append(f"- Escalation: {esc.get('status')}" + (f"{target}{esc.get('tier_name')}" + (")" if esc.get("status") == "rejected" else "")
                                                             if target else ""))
    if rep:
        lines.append(f"- Reply: {rep.get('status')}{' and posted to Jira' if rep.get('posted') else ''}")
    if t.get("status"):
        lines.append(f"- Jira status: {t.get('status')}")
    return "\n".join(lines)


async def supervisor(s: TacState) -> Command:
    hops = s.get("hops", 0)
    allowed = _allowed(s)
    if hops >= MAX_HOPS or not allowed:
        choice = Route(next="FINISH", reason="hop limit reached" if allowed else "nothing left to do")
    else:
        prompt = (
            "You are the supervisor of a TAC (technical assistance center) copilot team. Decide which specialist "
            "acts next for the engineer's request, or FINISH when the request is satisfied.\n"
            "Specialists:\n" + "\n".join(f"- {k}: {v}" for k, v in AGENT_CARDS.items()) +
            "\n\nGuidance: for 'work the ticket' requests the usual flow is triage -> kb -> resolution -> "
            "escalation -> composer -> ticket. For narrow requests (e.g. 'close the ticket', 'just search the KB', "
            "'redraft the reply') call only the specialists needed. If a reply was rejected, do not redraft unless "
            "asked. Always finish with 'ticket' when Jira should reflect new work done in this request.\n\n"
            f"Engineer request: {s.get('request', '')}\n\nCurrent case status:\n{_status(s)}\n\n"
            f"You may only choose from: {allowed + ['FINISH']}")
        choice = await agent_model().with_structured_output(Route).ainvoke(prompt)
        if choice.next != "FINISH" and choice.next not in allowed:
            fallback = next((a for a in DEFAULT_ORDER if a in allowed), None)
            choice = Route(next=fallback or "FINISH", reason=f"guardrail override ({choice.next} not allowed)")
    get_stream_writer()({"agent": "supervisor", "stage": "route", "next": choice.next, "reason": choice.reason})
    update = {"next_agent": choice.next, "supervisor_reason": choice.reason, "hops": hops + 1,
              "audit": [audit_entry("supervisor", "route", next=choice.next, reason=choice.reason)]}
    if choice.next == "FINISH":
        update["messages"] = [AIMessage(_final_summary(s), name="supervisor")]
        return Command(goto=END, update=update)
    return Command(goto=choice.next, update=update)
