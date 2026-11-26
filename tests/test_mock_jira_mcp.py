"""Mock Jira MCP server exercised over real MCP stdio through JiraGateway (no LLM calls)."""

import json
from contextlib import asynccontextmanager

import pytest

from tac_copilot.config import Settings
from tac_copilot.tools.jira_mcp import JiraGateway, build_description
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools


@asynccontextmanager
async def mock_jira(tmp_path):
    """Fresh mock Jira (own SQLite file) over MCP stdio. Used as a context manager inside each test so the
    MCP session is opened and closed in the same task (anyio cancel-scope rule)."""
    conn = Settings(jira_mode="mock").jira_mcp_connection()
    conn["env"]["MOCK_JIRA_DB"] = str(tmp_path / "jira.sqlite")
    async with MultiServerMCPClient({"jira": conn}).session("jira") as session:
        yield JiraGateway(await load_mcp_tools(session), "mock", "TAC")


async def test_tool_contract_matches_mcp_atlassian_names(tmp_path):
    async with mock_jira(tmp_path) as jira:
        assert {t.name for t in jira.agent_tools()} == {
            "jira_get_issue", "jira_search", "jira_add_comment", "jira_update_issue", "jira_get_transitions",
            "jira_transition_issue", "jira_create_issue_link"}


async def test_create_get_search_update_transition(tmp_path):
    async with mock_jira(tmp_path) as jira:
        desc = build_description("Northstar Bank", "Nimbus NF-300", "5.1.5", "Tunnels reset on rekey")
        key = (await jira.create_issue("Tunnel flaps", desc, "Highest", ["tac-demo"]))["key"]
        assert key == "TAC-1"

        t = await jira.get_issue(key)
        assert (t["customer"], t["product"], t["version"], t["severity"], t["status"]) == \
               ("Northstar Bank", "Nimbus NF-300", "5.1.5", "P1", "To Do")

        assert [x["key"] for x in await jira.open_tickets()] == [key]
        assert [x["key"] for x in await jira.search("project = TAC AND labels = tac-demo")] == [key]

        await jira.update_fields(key, {"labels": ["tac-demo", "escalated", "tac-l3"]})
        await jira.add_comment(key, "[Internal note] hello")
        names = {t["name"] for t in await jira.transitions(key)}
        assert names == {"In Progress", "Done"}
        await jira.transition(key, "Done")

        t = await jira.get_issue(key)
        assert t["status"] == "Done" and "tac-l3" in t["labels"] and t["comments"][-1]["body"] == "[Internal note] hello"
        assert await jira.open_tickets() == []


async def test_unknown_issue_raises(tmp_path):
    async with mock_jira(tmp_path) as jira:
        with pytest.raises(LookupError):
            await jira.get_issue("TAC-999")


async def test_update_tool_cannot_change_status(tmp_path):
    async with mock_jira(tmp_path) as jira:
        key = (await jira.create_issue("S", build_description("C", "Orion OW-20", "4.9", "D"), "Low", []))["key"]
        update = next(t for t in jira.agent_tools() if t.name == "jira_update_issue")
        await update.ainvoke({"issue_key": key, "fields": json.dumps({"labels": ["x"]}), "transition": "Done"})
        t = await jira.get_issue(key)
        assert t["status"] == "To Do" and t["labels"] == ["x"]
