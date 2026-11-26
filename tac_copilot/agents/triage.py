"""Intake & Triage agent: classify the ticket and find similar resolved cases.

    similar_cases -> classify -> END      (structured output: TriageResult)
"""

import operator
from typing import Annotated, Literal, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from tac_copilot.kb.ingest import product_versions, vectorstore
from tac_copilot.llm import agent_model
from tac_copilot.policy import severity_from_priority
from tac_copilot.state import audit_entry, steps_reducer

PRODUCTS = Literal["Aurora AR-900", "Nimbus NF-300", "Orion OW-20", "Atlas SD-WAN", "Helix HX-5000", "Unknown"]


class TriageResult(BaseModel):
    product: PRODUCTS = Field(description="Veridane product the ticket is about")
    version: str = Field(description="Software version exactly as listed for the product, or '' if not stated")
    category: str = Field(description="Technical area, e.g. Routing, VPN, Wireless, HA, Switching, Upgrade, Licensing")
    severity: Literal["P1", "P2", "P3", "P4"] = Field(
        description="P1 outage/critical business impact, P2 major degradation, P3 partial/workaround exists, "
                    "P4 question/cosmetic")
    severity_rationale: str
    error_code: str = Field(description="Log message / error code verbatim (e.g. %IKEV2-3-...), or ''")
    sentiment: Literal["positive", "neutral", "negative", "angry"]
    summary: str = Field(description="One-sentence technical problem statement")
    symptoms: list[str] = Field(description="2-5 short observable symptoms")
    search_query: str = Field(description="Short KB search query: symptom + feature + product, no customer names")
    missing_info: list[str] = Field(description="Information the engineer should request from the customer, if any")


class TriageIn(TypedDict, total=False):
    request: str
    ticket: dict


class TriageOut(TypedDict, total=False):
    triage: dict
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class TriageState(TriageIn, TriageOut, total=False):
    similar: list[dict]


def _ticket_text(s: TriageState) -> str:
    t = s.get("ticket") or {}
    if not t:
        return s.get("request", "")
    return (f"Ticket {t.get('key')} | customer: {t.get('customer') or 'n/a'} | reported priority: "
            f"{t.get('priority') or 'n/a'} | product field: {t.get('product') or 'n/a'} | "
            f"version field: {t.get('version') or 'n/a'}\nSummary: {t.get('summary', '')}\n"
            f"Description: {t.get('description', '')}")


def similar_cases(s: TriageState) -> dict:
    t = s.get("ticket") or {}
    query = f"{t.get('summary', '')}\n{t.get('description', '')}".strip() or s.get("request", "")
    docs = vectorstore().similarity_search(query, k=4, filter={"doc_type": "ticket"})
    similar = [{"ticket_id": d.metadata["doc_id"], "product": d.metadata.get("product"),
                "version": d.metadata.get("version"), "customer": d.metadata.get("customer"),
                "kb_refs": [k for k in d.metadata.get("kb_refs", "").split(",") if k],
                "subject": d.page_content.split("\n", 1)[0]} for d in docs]
    get_stream_writer()({"agent": "triage", "stage": "similar_cases", "tickets": [x["ticket_id"] for x in similar]})
    return {"similar": similar}


async def classify(s: TriageState) -> dict:
    versions = "\n".join(f"- {p}: {', '.join(v)}" for p, v in product_versions().items())
    similar = "\n".join(f"- {x['ticket_id']} ({x['product']} {x['version']}, {', '.join(x['kb_refs']) or 'no KB'}): "
                        f"{x['subject']}" for x in s.get("similar", []))
    prompt = (
        "You are the intake & triage specialist of the Veridane Networks Technical Assistance Center.\n"
        f"Known products and released versions:\n{versions}\n\n"
        f"Similar resolved tickets (hints only, may be wrong):\n{similar or '- none'}\n\n"
        f"Classify this ticket:\n{_ticket_text(s)}")
    result: TriageResult = await agent_model().with_structured_output(TriageResult).ainvoke(prompt)
    triage = result.model_dump()
    reported = (s.get("ticket") or {}).get("priority")
    triage["reported_severity"] = severity_from_priority(reported) if reported else None
    triage["similar_tickets"] = s.get("similar", [])
    get_stream_writer()({"agent": "triage", "stage": "classified", "product": triage["product"],
                         "version": triage["version"], "severity": triage["severity"],
                         "sentiment": triage["sentiment"]})
    return {"triage": triage,
            "audit": [audit_entry("triage", "classified", product=triage["product"], version=triage["version"],
                                  severity=triage["severity"], category=triage["category"],
                                  sentiment=triage["sentiment"])],
            "run_steps": ["triage"]}


def build_triage_agent():
    g = StateGraph(TriageState, input_schema=TriageIn, output_schema=TriageOut)
    g.add_node("similar_cases", similar_cases)
    g.add_node("classify", classify)
    g.add_edge(START, "similar_cases")
    g.add_edge("similar_cases", "classify")
    g.add_edge("classify", END)
    return g.compile(name="triage")
