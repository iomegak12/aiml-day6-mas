"""Jira access over MCP (mcp-atlassian for real Jira, mock_jira_mcp offline).

`open_jira()` keeps ONE MCP session open for the app's lifetime (stdio servers are expensive
to spawn per call). `JiraGateway` offers:
  * typed helpers for deterministic code paths (runner, escalation agent)
  * a curated, HITL-guarded tool subset for the LLM-driven Ticket agent

Ticket metadata convention (works on any Jira project, no custom fields needed):
the description starts with a header block

    Customer: Northstar Bank
    Product: Nimbus NF-300
    Version: 5.1.3
    ---
    <free text>
"""

import json
import re
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.types import interrupt

from tac_copilot.config import settings
from tac_copilot.policy import severity_from_priority

AGENT_TOOL_NAMES = ["jira_get_issue", "jira_search", "jira_add_comment", "jira_update_issue",
                    "jira_get_transitions", "jira_transition_issue", "jira_create_issue_link"]
DONE_WORDS = ("done", "resolved", "closed", "complete", "cancel")
HEADER_KEYS = ("customer", "product", "version", "student")


def _text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in result)
    if isinstance(result, tuple):  # (content, artifact)
        return _text(result[0])
    return str(result)


def _json(result: Any) -> Any:
    raw = _text(result)
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def _name(v: Any) -> str | None:
    if isinstance(v, dict):
        return v.get("name") or v.get("display_name") or v.get("displayName") or v.get("value")
    return v


def build_description(customer: str, product: str, version: str, text: str, student: str | None = None) -> str:
    header = f"Customer: {customer}\nProduct: {product}\nVersion: {version}\n"
    if student:
        header += f"Student: {student}\n"
    return f"{header}---\n{text.strip()}"


_AUTOLINK = re.compile(r"\[([^\]]+)\]\(https?://[^)\s]*/browse/\1\)")
_SEPARATOR = re.compile(r"^\s*(?:\\?-{3,}|\*{3,}|_{3,})\s*$")


def parse_description(desc: str | None) -> tuple[dict, str]:
    """Split the 'Customer/Product/Version' header from the body.

    Tolerates Jira Cloud round-trips: header lines as separate paragraphs, '----' separators, bold keys,
    and product names auto-linked as issue keys (e.g. [AR-900](https://site/browse/AR-900)).
    """
    text = _AUTOLINK.sub(r"\1", (desc or "").replace("\r\n", "\n"))
    lines = text.split("\n")
    meta: dict[str, str] = {}
    for i, line in enumerate(lines[:16]):
        if not line.strip():
            continue
        if _SEPARATOR.match(line):
            if meta:
                return meta, "\n".join(lines[i + 1:]).strip()
            break
        k, sep, v = line.partition(":")
        key = k.strip(" *_").lower()
        if not sep or key not in HEADER_KEYS:
            break
        meta[key] = v.strip(" *_")
    return ({}, text.strip()) if not meta else (meta, text.strip())


def normalise_issue(raw: dict) -> dict:
    """Map mcp-atlassian / mock issue JSON to the copilot's ticket dict."""
    f = raw.get("fields", raw)
    meta, body = parse_description(f.get("description"))
    status = f.get("status")
    priority = _name(f.get("priority"))
    comments = f.get("comments") or (f.get("comment") or {}).get("comments") or []
    return {
        "key": raw.get("key"),
        "summary": f.get("summary", ""),
        "description": body,
        "customer": meta.get("customer"),
        "product": meta.get("product"),
        "version": meta.get("version"),
        "student": meta.get("student"),
        "status": _name(status),
        "status_category": (status or {}).get("category") if isinstance(status, dict) else None,
        "priority": priority,
        "severity": severity_from_priority(priority),
        "issue_type": _name(f.get("issue_type") or f.get("issuetype")),
        "labels": f.get("labels") or [],
        "created": f.get("created"),
        "updated": f.get("updated"),
        "assignee": _name(f.get("assignee")),
        "comments": [{"author": _name(c.get("author")), "created": c.get("created"),
                      "body": (c.get("body") or "")[:1500]} for c in comments][-10:],
        "url": raw.get("url") or raw.get("self"),
    }


class JiraGateway:
    def __init__(self, tools: list[BaseTool], mode: str, project_key: str):
        self.tools = {t.name: t for t in tools}
        self.mode = mode
        self.project_key = project_key

    async def call(self, name: str, **args) -> Any:
        args = {k: v for k, v in args.items() if v is not None}
        result = await self.tools[name].ainvoke(args)
        text = _text(result)
        if text.startswith("Error executing tool") or text.startswith("Error calling tool"):
            raise RuntimeError(text[:500])
        return _json(result)

    # ── typed helpers ────────────────────────────────────────────────────────
    async def get_issue(self, key: str) -> dict:
        try:
            raw = await self.call("jira_get_issue", issue_key=key, comment_limit=10)
        except RuntimeError as exc:
            raise LookupError(f"Jira issue {key} not found: {exc}") from exc
        if not isinstance(raw, dict):
            raise LookupError(f"Jira issue {key} not found: {str(raw)[:200]}")
        return normalise_issue(raw)

    async def search(self, jql: str, limit: int = 50) -> list[dict]:
        res = await self.call("jira_search", jql=jql, limit=limit,
                              fields="summary,status,priority,labels,created,updated,description,issuetype")
        issues = res.get("issues", []) if isinstance(res, dict) else []
        return [normalise_issue(i) for i in issues]

    async def open_tickets(self, limit: int = 50) -> list[dict]:
        jql = f"project = {self.project_key} AND statusCategory != Done ORDER BY priority DESC, created ASC"
        return await self.search(jql, limit)

    async def create_issue(self, summary: str, description: str, priority: str, labels: list[str],
                           issue_type: str = "Incident") -> dict:
        extra = json.dumps({"priority": {"name": priority}, "labels": labels})
        res = await self.call("jira_create_issue", project_key=self.project_key, summary=summary,
                              issue_type=issue_type, description=description, additional_fields=extra)
        issue = res.get("issue", res) if isinstance(res, dict) else {}
        return {"key": issue.get("key"), "raw": res if not isinstance(res, dict) else None}

    async def add_comment(self, key: str, body: str) -> Any:
        return await self.call("jira_add_comment", issue_key=key, body=body)

    async def update_fields(self, key: str, fields: dict) -> Any:
        return await self.call("jira_update_issue", issue_key=key, fields=json.dumps(fields))

    async def transitions(self, key: str) -> list[dict]:
        res = await self.call("jira_get_transitions", issue_key=key)
        items = res if isinstance(res, list) else (res.get("transitions", []) if isinstance(res, dict) else [])
        return [{"id": str(t.get("id")), "name": t.get("name"),
                 "to": _name(t.get("to_status") or t.get("to"))} for t in items]

    async def transition(self, key: str, name: str, comment: str | None = None) -> Any:
        return await self.call("jira_transition_issue", issue_key=key, transition_id=name, comment=comment)

    # ── LLM tool subset with HITL guards ─────────────────────────────────────
    def agent_tools(self) -> list[BaseTool]:
        out = []
        for name in AGENT_TOOL_NAMES:
            tool = self.tools.get(name)
            if tool is None:
                continue
            if name == "jira_transition_issue":
                tool = self._guard_transition(tool)
            elif name == "jira_update_issue":
                tool = self._strip_transition(tool)
            out.append(tool)
        return out

    def _guard_transition(self, tool: BaseTool) -> BaseTool:
        """Moving a ticket to a done-like status needs engineer approval (tiered HITL)."""
        async def guarded(**kwargs):
            target = str(kwargs.get("transition_id", ""))
            known = {t["id"]: t for t in await self.transitions(kwargs["issue_key"])}
            target_name = (known.get(target) or {}).get("to") or (known.get(target) or {}).get("name") or target
            if any(w in str(target_name).lower() for w in DONE_WORDS):
                decision = interrupt({
                    "type": "close_approval", "agent": "ticket",
                    "title": f"Approve closing {kwargs['issue_key']}",
                    "summary": f"Ticket agent wants to transition {kwargs['issue_key']} to '{target_name}'.",
                    "proposed_action": {"tool": tool.name, "args": kwargs},
                }) or {}
                if not decision.get("approved"):
                    return f"Engineer rejected the transition to '{target_name}'. Comment: {decision.get('comment', '')}"
            return _text(await tool.ainvoke(kwargs))

        return StructuredTool.from_function(coroutine=guarded, name=tool.name, args_schema=tool.args_schema,
                                            description=tool.description + " Closing transitions require engineer"
                                                                           " approval.")

    def _strip_transition(self, tool: BaseTool) -> BaseTool:
        async def safe(**kwargs):
            kwargs.pop("transition", None)  # status changes must go through the guarded transition tool
            return _text(await tool.ainvoke({k: v for k, v in kwargs.items() if v is not None}))

        return StructuredTool.from_function(coroutine=safe, name=tool.name, args_schema=tool.args_schema,
                                            description=tool.description + " (Use jira_transition_issue for "
                                                                           "status changes.)")


@asynccontextmanager
async def open_jira(mode: str | None = None):
    mode = (mode or settings.jira_mode).lower()
    s = settings if mode == settings.jira_mode else type(settings)(jira_mode=mode)
    client = MultiServerMCPClient({"jira": s.jira_mcp_connection()})
    async with client.session("jira") as session:
        tools = await load_mcp_tools(session)
        yield JiraGateway(tools, mode, s.project_key)
