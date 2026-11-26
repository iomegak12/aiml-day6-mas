"""Offline, Jira-shaped MCP server (stdio) backed by SQLite.

Exposes the same tool names and argument names as sooperset/mcp-atlassian for the subset the
TAC copilot uses, so agents work unchanged with JIRA_MODE=mock or real.

    uv run python -m mock_jira_mcp.server       # normally launched by langchain-mcp-adapters
"""

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP

DB_PATH = Path(os.getenv("MOCK_JIRA_DB", Path(__file__).resolve().parent.parent / ".state" / "mock_jira.sqlite"))
STATUSES = {"To Do": "To Do", "In Progress": "In Progress", "Done": "Done"}
CATEGORY = {"To Do": "To Do", "In Progress": "In Progress", "Done": "Done"}
TRANSITIONS = [{"id": "11", "name": "To Do", "to": "To Do"}, {"id": "21", "name": "In Progress", "to": "In Progress"},
               {"id": "31", "name": "Done", "to": "Done"}]
PRIORITY_ORDER = {"Highest": 1, "High": 2, "Medium": 3, "Low": 4, "Lowest": 5}

mcp = FastMCP("mock-jira")


def _obj(v) -> dict:
    """FastMCP pre-parses JSON strings, so JSON args may arrive as str or dict."""
    if not v:
        return {}
    return v if isinstance(v, dict) else json.loads(v)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def _db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE IF NOT EXISTS issues (key TEXT PRIMARY KEY, num INTEGER, project TEXT, summary TEXT,
            description TEXT, issue_type TEXT, status TEXT, priority TEXT, labels TEXT, assignee TEXT,
            reporter TEXT, created TEXT, updated TEXT);
        CREATE TABLE IF NOT EXISTS comments (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, body TEXT,
            author TEXT, public INTEGER, created TEXT);
        CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, inward TEXT,
            outward TEXT);
    """)
    return con


def _issue(con, key: str, comment_limit: int = 10) -> dict | None:
    r = con.execute("SELECT * FROM issues WHERE key = ?", (key,)).fetchone()
    if not r:
        return None
    comments = con.execute("SELECT * FROM comments WHERE key = ? ORDER BY id DESC LIMIT ?",
                           (key, comment_limit or 0)).fetchall()
    links = con.execute("SELECT * FROM links WHERE inward = ? OR outward = ?", (key, key)).fetchall()
    return {
        "id": str(r["num"]), "key": r["key"], "summary": r["summary"], "description": r["description"],
        "status": {"name": r["status"], "category": CATEGORY[r["status"]]},
        "issue_type": {"name": r["issue_type"]}, "priority": {"name": r["priority"]},
        "labels": json.loads(r["labels"] or "[]"),
        "assignee": {"display_name": r["assignee"]} if r["assignee"] else None,
        "reporter": {"display_name": r["reporter"]}, "created": r["created"], "updated": r["updated"],
        "comments": [{"id": str(c["id"]), "body": c["body"], "author": {"display_name": c["author"]},
                      "created": c["created"], "public": bool(c["public"])} for c in reversed(comments)],
        "issuelinks": [{"type": lk["type"], "inward_issue": lk["inward"], "outward_issue": lk["outward"]}
                       for lk in links],
    }


def _touch(con, key: str):
    con.execute("UPDATE issues SET updated = ? WHERE key = ?", (_now(), key))


def _require(con, key: str):
    if not con.execute("SELECT 1 FROM issues WHERE key = ?", (key,)).fetchone():
        raise ValueError(f"Issue {key} does not exist")


def _match(issue: dict, clause: str) -> bool:
    clause = clause.strip()
    m = re.match(r'(\w+)\s*(!=|=|~|in|not in)\s*(.+)$', clause, re.I)
    if not m:
        return True
    field, op, val = m.group(1).lower(), m.group(2).lower(), m.group(3).strip()
    vals = [v.strip().strip('"\'') for v in val.strip("()").split(",")] if "in" in op else [val.strip('"\'')]
    actual: list[str]
    if field == "project":
        actual = [issue["key"].split("-")[0]]
    elif field == "statuscategory":
        actual = [issue["status"]["category"]]
    elif field == "status":
        actual = [issue["status"]["name"]]
    elif field == "priority":
        actual = [issue["priority"]["name"]]
    elif field == "labels":
        actual = issue["labels"]
    elif field == "key":
        actual = [issue["key"]]
    elif field in ("text", "summary", "description"):
        hay = (issue["summary"] + " " + (issue["description"] or "")).lower()
        return all(w in hay for w in vals[0].lower().split())
    else:
        return True
    low = [a.lower() for a in actual]
    hit = any(v.lower() in low for v in vals)
    return not hit if op in ("!=", "not in") else hit


@mcp.tool()
def jira_get_issue(issue_key: str, fields: str | None = None, expand: str | None = None,
                   comment_limit: int = 10) -> str:
    """Get details of a specific Jira issue including its comments."""
    with _db() as con:
        issue = _issue(con, issue_key, comment_limit)
    if not issue:
        raise ValueError(f"Issue {issue_key} does not exist")
    return json.dumps(issue, indent=2)


@mcp.tool()
def jira_search(jql: str, fields: str | None = None, limit: int = 10, start_at: int = 0,
                projects_filter: str | None = None) -> str:
    """Search Jira issues using JQL. Supports project, status, statusCategory, priority, labels, key, text ~."""
    where, _, order = re.split(r"\border\s+by\b", jql, maxsplit=1, flags=re.I)[0], None, None
    clauses = [c for c in re.split(r"\s+and\s+", where.strip(), flags=re.I) if c]
    with _db() as con:
        keys = [r["key"] for r in con.execute("SELECT key FROM issues ORDER BY num")]
        issues = [_issue(con, k, 0) for k in keys]
    issues = [i for i in issues if all(_match(i, c) for c in clauses)]
    if re.search(r"order\s+by\s+priority", jql, re.I):
        issues.sort(key=lambda i: (PRIORITY_ORDER.get(i["priority"]["name"], 9), i["created"]))
    elif re.search(r"order\s+by\s+created\s+desc", jql, re.I):
        issues.sort(key=lambda i: i["created"], reverse=True)
    page = issues[start_at:start_at + min(max(limit, 1), 50)]
    return json.dumps({"total": len(issues), "start_at": start_at, "max_results": limit, "issues": page}, indent=2)


@mcp.tool()
def jira_create_issue(project_key: str, summary: str, issue_type: str, assignee: str | None = None,
                      description: str | None = None, components: str | None = None,
                      additional_fields: str | dict | None = None) -> str:
    """Create a new Jira issue. additional_fields is a JSON string, e.g. {"priority": {"name": "High"}}."""
    extra = _obj(additional_fields)
    prio = extra.get("priority", {})
    prio = prio.get("name") if isinstance(prio, dict) else prio
    with _db() as con:
        num = (con.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM issues WHERE project = ?",
                           (project_key,)).fetchone()[0])
        key = f"{project_key}-{num}"
        con.execute("INSERT INTO issues VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, num, project_key, summary, description or "", issue_type, "To Do", prio or "Medium",
                     json.dumps(extra.get("labels", [])), assignee, "TAC Portal", _now(), _now()))
        issue = _issue(con, key)
    return json.dumps({"message": "Issue created successfully", "issue": issue}, indent=2)


@mcp.tool()
def jira_update_issue(issue_key: str, fields: str | dict | None = None, additional_fields: str | dict | None = None,
                      components: str | None = None, transition: str | None = None,
                      comment: str | None = None) -> str:
    """Update a Jira issue. fields is a JSON string, e.g. {"labels": ["a"], "priority": {"name": "High"}}."""
    upd = {**_obj(fields), **_obj(additional_fields)}
    with _db() as con:
        _require(con, issue_key)
        for k, v in upd.items():
            if k == "labels":
                con.execute("UPDATE issues SET labels = ? WHERE key = ?", (json.dumps(v), issue_key))
            elif k == "priority":
                con.execute("UPDATE issues SET priority = ? WHERE key = ?",
                            (v.get("name") if isinstance(v, dict) else v, issue_key))
            elif k in ("summary", "description", "assignee"):
                con.execute(f"UPDATE issues SET {k} = ? WHERE key = ?", (v, issue_key))
        if comment:
            con.execute("INSERT INTO comments (key, body, author, public, created) VALUES (?,?,?,?,?)",
                        (issue_key, comment, "TAC Copilot", 0, _now()))
        if transition:
            _do_transition(con, issue_key, transition)
        _touch(con, issue_key)
        issue = _issue(con, issue_key)
    return json.dumps({"message": f"Issue {issue_key} updated successfully", "issue": issue}, indent=2)


@mcp.tool()
def jira_add_comment(issue_key: str, body: str, visibility: str | None = None, public: bool | None = None) -> str:
    """Add a comment to a Jira issue (public=true for customer-visible on service desks)."""
    with _db() as con:
        _require(con, issue_key)
        cur = con.execute("INSERT INTO comments (key, body, author, public, created) VALUES (?,?,?,?,?)",
                          (issue_key, body, "TAC Copilot", 1 if public else 0, _now()))
        _touch(con, issue_key)
    return json.dumps({"success": True, "comment": {"id": str(cur.lastrowid), "body": body, "created": _now()}})


@mcp.tool()
def jira_get_transitions(issue_key: str) -> str:
    """Get available status transitions for a Jira issue."""
    with _db() as con:
        r = con.execute("SELECT status FROM issues WHERE key = ?", (issue_key,)).fetchone()
    if not r:
        raise ValueError(f"Issue {issue_key} does not exist")
    return json.dumps([{"id": t["id"], "name": t["name"], "to_status": {"name": t["to"]}}
                       for t in TRANSITIONS if t["to"] != r["status"]], indent=2)


def _do_transition(con, issue_key: str, transition_id: str):
    t = next((t for t in TRANSITIONS if transition_id.lower() in (t["id"], t["name"].lower())), None)
    if not t:
        raise ValueError(f"Unknown transition '{transition_id}'. Use jira_get_transitions.")
    con.execute("UPDATE issues SET status = ? WHERE key = ?", (t["to"], issue_key))


@mcp.tool()
def jira_transition_issue(issue_key: str, transition_id: str, fields: str | dict | None = None,
                          comment: str | None = None) -> str:
    """Transition a Jira issue to a new status (transition ID or case-insensitive name)."""
    with _db() as con:
        _require(con, issue_key)
        _do_transition(con, issue_key, transition_id)
        if comment:
            con.execute("INSERT INTO comments (key, body, author, public, created) VALUES (?,?,?,?,?)",
                        (issue_key, comment, "TAC Copilot", 0, _now()))
        _touch(con, issue_key)
        issue = _issue(con, issue_key)
    return json.dumps({"success": True, "message": f"Issue {issue_key} transitioned", "issue": issue}, indent=2)


@mcp.tool()
def jira_create_issue_link(link_type: str, inward_issue_key: str, outward_issue_key: str,
                           comment: str | None = None) -> str:
    """Create a link between two Jira issues (e.g. 'Duplicate', 'Relates')."""
    with _db() as con:
        _require(con, inward_issue_key)
        _require(con, outward_issue_key)
        con.execute("INSERT INTO links (type, inward, outward) VALUES (?,?,?)",
                    (link_type, inward_issue_key, outward_issue_key))
    return json.dumps({"success": True, "message": f"Link '{link_type}' created"})


if __name__ == "__main__":
    mcp.run()
