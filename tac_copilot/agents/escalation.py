"""Escalation agent: policy rules decide, the LLM writes the hand-off, a human approves.

    evaluate --no triggers--> END
             `--triggers--> summarize -> approval (interrupt) -> apply (Jira) -> END
"""

import operator
from typing import Annotated, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from tac_copilot import policy
from tac_copilot.kb.ingest import resolved_tickets
from tac_copilot.llm import agent_model
from tac_copilot.state import audit_entry, now_iso, steps_reducer
from tac_copilot.tools.jira_mcp import JiraGateway


class EscIn(TypedDict, total=False):
    request: str
    ticket: dict
    triage: dict
    kb: dict
    resolution: dict
    escalation: dict


class EscOut(TypedDict, total=False):
    escalation: dict
    ticket_actions: Annotated[list[dict], operator.add]
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class EscState(EscIn, EscOut, total=False):
    decision: dict


def _emit(stage: str, **data):
    get_stream_writer()({"agent": "escalation", "stage": stage, **data})


def previous_same_issue(customer: str | None, kb_ids: list[str]) -> int:
    if not customer or not kb_ids:
        return 0
    return sum(1 for t in resolved_tickets()
               if t["customer"] == customer and set(t["kb_refs"]) & set(kb_ids))


def build_escalation_agent(jira: JiraGateway | None):

    def evaluate(s: EscState) -> dict:
        prior = s.get("escalation") or {}
        if prior.get("status") in ("applied", "approved"):
            _emit("already_escalated", tier=prior.get("tier"))
            return {"decision": {**prior, "skip": True}}
        t, tr, kb, res = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}, s.get("resolution") or {}
        severity = tr.get("severity") or t.get("severity") or "P3"
        kb_ids = [c for c in kb.get("citations", []) if c.startswith("KB-")]
        d = policy.evaluate(severity, t.get("created"), kb_sufficient=kb.get("sufficient") if kb else None,
                            sentiment=tr.get("sentiment"),
                            previous_same_issue=previous_same_issue(t.get("customer"), kb_ids),
                            fix_available=res.get("fix_available") if res else None)
        decision = {**d.__dict__, "severity": severity, "evaluated": now_iso()}
        _emit("evaluated", escalate=d.escalate, tier=d.tier, triggers=d.triggers, sla=d.sla.get("state"))
        return {"decision": decision}

    def after_evaluate(s: EscState) -> str:
        d = s["decision"]
        if d.get("skip"):
            return "skip"
        return "summarize" if d["escalate"] else "not_required"

    def skip(s: EscState) -> dict:
        return {"run_steps": ["escalation"]}

    def not_required(s: EscState) -> dict:
        esc = {**s["decision"], "status": "not_required"}
        return {"escalation": esc, "audit": [audit_entry("escalation", "not_required", sla=esc["sla"])],
                "run_steps": ["escalation"]}

    async def summarize(s: EscState) -> dict:
        t, tr, kb, res = s.get("ticket") or {}, s.get("triage") or {}, s.get("kb") or {}, s.get("resolution") or {}
        d = s["decision"]
        msg = await agent_model().ainvoke(
            f"Write a concise internal escalation hand-off for the {d['tier_name']} team (markdown, <=180 words): "
            "Problem, Business impact, What TAC has done / found (cite KB ids), Why escalating, Ask.\n\n"
            f"Ticket {t.get('key')} ({t.get('customer')}): {t.get('summary')}\nTriage: {tr}\n"
            f"Escalation triggers: {d['reasons']} | SLA: {d['sla']}\nKB: {kb.get('answer', 'n/a')}\n"
            f"Resolution plan: {res or 'not available'}")
        return {"decision": {**d, "handoff": msg.content}}

    def approval(s: EscState) -> dict:
        d = s["decision"]
        _emit("awaiting_approval", tier=d["tier"])
        answer = interrupt({
            "type": "escalation_approval", "agent": "escalation",
            "title": f"Approve escalation to {d['tier_name']}",
            "summary": "Triggers: " + "; ".join(d["reasons"]),
            "proposed_action": {"tier": d["tier"], "label": d["label"], "handoff": d["handoff"], "sla": d["sla"]},
        }) or {}
        approved = bool(answer.get("approved"))
        return {"decision": {**d, "status": "approved" if approved else "rejected",
                             "handoff": answer.get("edited_text") or d["handoff"],
                             "engineer_comment": answer.get("comment", "")}}

    def after_approval(s: EscState) -> str:
        return "apply" if s["decision"]["status"] == "approved" else "rejected"

    def rejected(s: EscState) -> dict:
        d = s["decision"]
        return {"escalation": d, "audit": [audit_entry("escalation", "rejected_by_engineer", tier=d["tier"],
                                                       comment=d.get("engineer_comment"))],
                "run_steps": ["escalation"]}

    async def apply(s: EscState) -> dict:
        d, t = s["decision"], s.get("ticket") or {}
        actions = []
        if jira and t.get("key"):
            labels = sorted(set(t.get("labels", [])) | {"escalated", d["label"]})
            await jira.update_fields(t["key"], {"labels": labels})
            actions.append({"action": "labels", "key": t["key"], "labels": labels})
            body = (f"[Internal note] Escalated to {d['tier_name']} by TAC Copilot (engineer approved)\n\n"
                    f"{d['handoff']}")
            await jira.add_comment(t["key"], body)
            actions.append({"action": "internal_comment", "key": t["key"], "kind": "escalation_handoff"})
        _emit("applied", tier=d["tier"], actions=len(actions))
        esc = {**d, "status": "applied" if actions else "approved", "applied": now_iso()}
        return {"escalation": esc, "ticket_actions": actions,
                "audit": [audit_entry("escalation", "escalated", tier=d["tier"], triggers=d["triggers"])],
                "run_steps": ["escalation"]}

    g = StateGraph(EscState, input_schema=EscIn, output_schema=EscOut)
    for name, fn in [("evaluate", evaluate), ("skip", skip), ("not_required", not_required),
                     ("summarize", summarize), ("approval", approval), ("rejected", rejected), ("apply", apply)]:
        g.add_node(name, fn)
    g.add_edge(START, "evaluate")
    g.add_conditional_edges("evaluate", after_evaluate, {"skip": "skip", "summarize": "summarize",
                                                         "not_required": "not_required"})
    g.add_edge("summarize", "approval")
    g.add_conditional_edges("approval", after_approval, ["apply", "rejected"])
    for n in ("skip", "not_required", "rejected", "apply"):
        g.add_edge(n, END)
    return g.compile(name="escalation")
