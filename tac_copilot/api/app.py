"""FastAPI backend for the TAC copilot.

    uv run uvicorn tac_copilot.api.app:app --port 8000
    open http://localhost:8000

Streaming endpoints return Server-Sent Events (one JSON event per `data:` line).
"""

import json
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from tac_copilot.config import ROOT, settings
from tac_copilot.demo_tickets import DEMO_LABEL
from tac_copilot.kb.ingest import product_versions
from tac_copilot.runner import DEFAULT_REQUEST, TacCopilot
from tac_copilot.tools.jira_mcp import build_description

WEB_DIR = ROOT / "web"
copilot: TacCopilot | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global copilot
    async with AsyncExitStack() as stack:
        copilot = await stack.enter_async_context(TacCopilot.open())
        yield
        copilot = None


app = FastAPI(title="TAC Copilot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


class RunRequest(BaseModel):
    request: str | None = None


class Decision(BaseModel):
    approved: bool
    edited_text: str | None = None
    comment: str | None = ""


class NewTicket(BaseModel):
    summary: str = Field(min_length=5)
    description: str = Field(min_length=10)
    customer: str
    product: str
    version: str
    priority: str = "Medium"


def _cp() -> TacCopilot:
    if copilot is None:
        raise HTTPException(503, "Copilot is starting")
    return copilot


def _sse(events: AsyncIterator[dict]) -> StreamingResponse:
    async def gen():
        async for ev in events:
            yield f"data: {json.dumps(ev, default=str)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/config")
async def config():
    cp = _cp()
    return {"jira_mode": cp.jira.mode, "project": cp.jira.project_key, "agent_model": settings.agent_model,
            "generation_model": settings.generation_model, "default_request": DEFAULT_REQUEST,
            "products": product_versions(),
            "jira_url": (__import__("os").getenv("ATLASSIAN_URL", "").rstrip("/") if cp.jira.mode == "real" else None)}


@app.get("/api/tickets")
async def tickets(include_done: bool = False):
    cp = _cp()
    if include_done:
        items = await cp.jira.search(f"project = {cp.jira.project_key} ORDER BY created DESC", limit=50)
    else:
        items = await cp.jira.open_tickets()
    out = []
    for t in items:
        pending = await cp.pending_interrupts(t["key"])
        out.append({k: t.get(k) for k in ("key", "summary", "status", "priority", "severity", "customer", "product",
                                          "version", "labels", "created")} | {"pending_approval": bool(pending)})
    return out


@app.post("/api/tickets")
async def create_ticket(body: NewTicket):
    cp = _cp()
    desc = build_description(body.customer, body.product, body.version, body.description)
    res = await cp.jira.create_issue(body.summary, desc, body.priority, [DEMO_LABEL])
    if not res.get("key"):
        raise HTTPException(502, f"Jira did not return a key: {res.get('raw')}")
    return {"key": res["key"]}


@app.get("/api/tickets/{key}")
async def ticket_detail(key: str):
    cp = _cp()
    try:
        issue = await cp.jira.get_issue(key)
    except Exception as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"issue": issue, "thread": await cp.state(key)}


@app.post("/api/tickets/{key}/runs")
async def run(key: str, body: RunRequest):
    return _sse(_cp().start(key, body.request))


@app.post("/api/tickets/{key}/resume")
async def resume(key: str, body: Decision):
    return _sse(_cp().resume(key, body.model_dump()))
