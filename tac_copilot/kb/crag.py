"""KB Retrieval agent: Corrective RAG (CRAG) subgraph.

    formulate -> retrieve_kb -> grade --relevant--> generate -> END
                                  |--none (kb)--> rewrite -> retrieve_tickets -> grade
                                  `--none (tickets)--> insufficient -> END

Patterned on rag-practices notebook 09, extended with triage-driven product/version filters
(guards against version-twin articles), parallel grading and streamed progress events.
"""

import asyncio
from typing import Annotated, Literal, TypedDict

from langchain_core.documents import Document
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from tac_copilot.kb.ingest import chroma_filter, doc_brief, doc_ids, format_docs, vectorstore
from tac_copilot.llm import agent_model, generation_model
from tac_copilot.state import audit_entry, steps_reducer
import operator

KB_DOC_TYPES = ["kb", "release_note", "guide"]
INSUFFICIENT = "INSUFFICIENT_DATA"


class KbIn(TypedDict, total=False):
    request: str
    ticket: dict
    triage: dict


class KbOut(TypedDict, total=False):
    kb: dict
    audit: Annotated[list[dict], operator.add]
    run_steps: Annotated[list[str], steps_reducer]


class KbState(KbIn, KbOut, total=False):
    question: str
    query: str
    product: str | None
    version: str | None
    source: str
    documents: list[Document]
    relevant: list[Document]
    path: list[str]


class Grade(BaseModel):
    relevant: Literal["yes", "no"] = Field(description="Does the document describe the same issue AND apply to the "
                                                       "customer's product/version (when known)?")


def _emit(stage: str, **data):
    get_stream_writer()({"agent": "kb", "stage": stage, **data})


def formulate(s: KbState) -> dict:
    t = s.get("triage") or {}
    product = t.get("product") if t.get("product") not in (None, "", "Unknown") else None
    version = t.get("version") or None
    if t.get("search_query"):
        parts = [t["search_query"]]
        if t.get("error_code"):
            parts.append(t["error_code"])
        question = (f"{product or ''} {version or ''}: {t.get('summary', '')}\n"
                    f"Symptoms: {'; '.join(t.get('symptoms', []))}").strip()
        query = " ".join(parts)
    else:
        question = query = s.get("request", "")
    _emit("formulate", query=query, product=product, version=version)
    return {"question": question, "query": query, "product": product, "version": version, "path": ["formulate"]}


def _search(query: str, k: int, product, version, doc_types, mmr: bool = False) -> list[Document]:
    vs = vectorstore()
    for flt in (chroma_filter(product, version, doc_types), chroma_filter(product, None, doc_types),
                chroma_filter(None, None, doc_types)):
        if mmr:
            docs = vs.max_marginal_relevance_search(query, k=k, fetch_k=k * 4, filter=flt)
        else:
            docs = vs.similarity_search(query, k=k, filter=flt)
        if docs:
            return docs
    return []


def retrieve_kb(s: KbState) -> dict:
    docs = _search(s["query"], 5, s.get("product"), s.get("version"), KB_DOC_TYPES)
    _emit("retrieve", source="kb", doc_ids=doc_ids(docs))
    return {"source": "kb", "documents": docs, "path": s["path"] + ["retrieve_kb"]}


async def grade(s: KbState) -> dict:
    grader = agent_model().with_structured_output(Grade)
    ctx = f"Customer product: {s.get('product') or 'unknown'}; version: {s.get('version') or 'unknown'}."
    prompts = [f"{ctx}\nQuestion: {s['question']}\n\nDocument [{d.metadata['doc_id']}] "
               f"(product={d.metadata.get('product')}, version_family={d.metadata.get('version_family')}):\n"
               f"{d.page_content}" for d in s["documents"]]
    grades = await grader.abatch(prompts) if prompts else []
    keep = [d for d, g in zip(s["documents"], grades) if g.relevant == "yes"]
    _emit("grade", source=s["source"], relevant=doc_ids(keep), total=len(s["documents"]))
    return {"relevant": keep, "path": s["path"] + [f"grade_{s['source']}"]}


def after_grade(s: KbState) -> str:
    if s["relevant"]:
        return "generate"
    return "rewrite" if s["source"] == "kb" else "insufficient"


async def rewrite(s: KbState) -> dict:
    msg = await agent_model().ainvoke(
        "Rewrite this support problem as a short search query describing the symptom (keep product names and "
        f"error codes). Reply with the query only.\n{s['question']}")
    _emit("rewrite", query=msg.content)
    return {"query": msg.content, "path": s["path"] + ["rewrite"]}


def retrieve_tickets(s: KbState) -> dict:
    docs = _search(s["query"], 4, s.get("product"), None, ["ticket"], mmr=True)
    _emit("retrieve", source="tickets", doc_ids=doc_ids(docs))
    return {"source": "tickets", "documents": docs, "path": s["path"] + ["retrieve_tickets"]}


async def generate(s: KbState) -> dict:
    _emit("generate", citations=doc_ids(s["relevant"]))
    prompt = (
        "You are a TAC knowledge assistant helping a support engineer. Answer ONLY from the context and cite "
        "sources inline as [doc_id]. Structure: Root cause, Diagnosis steps (commands), Workaround, Fixed in / "
        "upgrade guidance. If the context is for a different version than the customer's, say so explicitly. "
        "Be concise.\n"
        f"<context>\n{format_docs(s['relevant'])}\n</context>\n"
        f"Customer product/version: {s.get('product') or 'unknown'} {s.get('version') or ''}\n"
        f"Question: {s['question']}")
    msg = await generation_model().ainvoke(prompt, config={"tags": ["kb_answer"]})
    kb = {"question": s["question"], "query": s["query"], "answer": msg.content, "sufficient": True,
          "source": s["source"], "citations": doc_ids(s["relevant"]),
          "docs": [doc_brief(d) for d in s["relevant"]], "path": s["path"] + ["generate"]}
    return {"kb": kb, "path": kb["path"]}


def insufficient(s: KbState) -> dict:
    _emit("insufficient")
    kb = {"question": s["question"], "query": s.get("query"), "sufficient": False, "source": None,
          "answer": f"{INSUFFICIENT}: neither the KB, release notes, guides nor resolved tickets cover this issue.",
          "citations": [], "docs": [], "path": s["path"] + ["insufficient"]}
    return {"kb": kb, "path": kb["path"]}


def finish(s: KbState) -> dict:
    kb = s["kb"]
    return {"audit": [audit_entry("kb", "retrieved", path=" -> ".join(kb["path"]), citations=kb["citations"],
                                  sufficient=kb["sufficient"])],
            "run_steps": ["kb"]}


def build_kb_agent():
    g = StateGraph(KbState, input_schema=KbIn, output_schema=KbOut)
    for name, fn in [("formulate", formulate), ("retrieve_kb", retrieve_kb), ("grade", grade), ("rewrite", rewrite),
                     ("retrieve_tickets", retrieve_tickets), ("generate", generate),
                     ("insufficient", insufficient), ("finish", finish)]:
        g.add_node(name, fn)
    g.add_edge(START, "formulate")
    g.add_edge("formulate", "retrieve_kb")
    g.add_edge("retrieve_kb", "grade")
    g.add_conditional_edges("grade", after_grade, ["generate", "rewrite", "insufficient"])
    g.add_edge("rewrite", "retrieve_tickets")
    g.add_edge("retrieve_tickets", "grade")
    g.add_edge("generate", "finish")
    g.add_edge("insufficient", "finish")
    g.add_edge("finish", END)
    return g.compile(name="kb")


async def answer(question: str, product: str | None = None, version: str | None = None) -> dict:
    """Standalone helper (eval / CLI): run CRAG for a free-text question."""
    triage = {"product": product, "version": version} if (product or version) else {}
    out = await build_kb_agent().ainvoke({"request": question, "triage": triage})
    return out["kb"]


if __name__ == "__main__":  # quick smoke test
    import sys
    print(asyncio.run(answer(" ".join(sys.argv[1:]) or "IPsec tunnels reset on phase 2 rekey on 5.1.3"))["answer"])
