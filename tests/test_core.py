"""Offline tests (no LLM calls): policy rules, state reducers, Jira normalisation, supervisor guardrails."""

from datetime import datetime, timedelta, timezone

from tac_copilot import policy
from tac_copilot.agents.supervisor import _allowed
from tac_copilot.kb.ingest import chroma_filter, markdown_sections, parse_front_matter
from tac_copilot.state import RESET, steps_reducer
from tac_copilot.tools.diagnostics import check_version_affected, diagnostic_checklist
from tac_copilot.tools.jira_mcp import build_description, normalise_issue, parse_description

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def ago(minutes: int) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat()


# ── policy ──────────────────────────────────────────────────────────────────
def test_priority_severity_mapping():
    assert policy.severity_from_priority("Highest") == "P1"
    assert policy.severity_from_priority("Low") == "P4"
    assert policy.severity_from_priority("P2") == "P2"
    assert policy.priority_from_severity("P2") == "High"


def test_reply_approval_tiers():
    assert policy.requires_reply_approval("P1") and policy.requires_reply_approval("P2")
    assert not policy.requires_reply_approval("P3") and not policy.requires_reply_approval("P4")


def test_sla_states():
    assert policy.sla_status("P1", ago(30), NOW)["state"] == "ok"          # 30/240
    assert policy.sla_status("P1", ago(200), NOW)["state"] == "at_risk"    # 83%
    assert policy.sla_status("P1", ago(300), NOW)["state"] == "breached"
    assert policy.sla_status("P3", None, NOW)["state"] == "unknown"


def test_p1_escalates_to_l3():
    d = policy.evaluate("P1", ago(10), kb_sufficient=True, sentiment="neutral", now=NOW)
    assert d.escalate and d.tier == "L3" and "severity_p1" in d.triggers


def test_quiet_p3_not_escalated():
    d = policy.evaluate("P3", ago(10), kb_sufficient=True, sentiment="neutral", fix_available=True, now=NOW)
    assert not d.escalate and d.tier == "L1" and d.label is None


def test_no_kb_match_and_highest_tier_wins():
    d = policy.evaluate("P4", ago(10), kb_sufficient=False, sentiment="neutral", fix_available=False, now=NOW)
    assert d.escalate and set(d.triggers) == {"no_kb_match", "no_fix_available"} and d.tier == "ENG"


def test_negative_sentiment_only_counts_for_p1_p2():
    assert policy.evaluate("P2", ago(5), kb_sufficient=True, sentiment="angry", now=NOW).escalate
    assert not policy.evaluate("P3", ago(5), kb_sufficient=True, sentiment="angry", now=NOW).escalate


def test_repeat_issue_trigger():
    d = policy.evaluate("P3", ago(5), kb_sufficient=True, sentiment="neutral", previous_same_issue=2, now=NOW)
    assert d.triggers == ["repeat_issue"] and d.tier == "L2"


# ── state ───────────────────────────────────────────────────────────────────
def test_steps_reducer_appends_and_resets():
    assert steps_reducer(["triage"], ["kb"]) == ["triage", "kb"]
    assert steps_reducer(["triage", "kb"], [RESET]) == []
    assert steps_reducer(None, None) == []


# ── Jira normalisation ──────────────────────────────────────────────────────
def test_description_header_roundtrip():
    desc = build_description("Northstar Bank", "Nimbus NF-300", "5.1.5", "Tunnels flap.\nSecond line.")
    meta, body = parse_description(desc)
    assert meta == {"customer": "Northstar Bank", "product": "Nimbus NF-300", "version": "5.1.5"}
    assert body == "Tunnels flap.\nSecond line."


def test_description_header_survives_markdown_rendering():
    meta, body = parse_description("**Customer:** Acme\n**Product:** Orion OW-20\n**Version:** 4.9\n\\---\nBody")
    assert meta["customer"] == "Acme" and meta["version"] == "4.9" and body == "Body"


def test_description_header_after_jira_cloud_roundtrip():
    raw = ("Customer: HarborPoint Retail\n\nProduct: Aurora [AR-900](https://x.atlassian.net/browse/AR-900)\n\n"
           "Version: 9.1.4\n\n----\n\nTwo of our [AR-900](https://x.atlassian.net/browse/AR-900) routers stopped.")
    meta, body = parse_description(raw)
    assert meta == {"customer": "HarborPoint Retail", "product": "Aurora AR-900", "version": "9.1.4"}
    assert body == "Two of our AR-900 routers stopped."


def test_sla_parses_mcp_atlassian_display_timestamps():
    assert policy.sla_status("P4", "2026-11-26 19:01:59 India Standard Time")["state"] in ("ok", "at_risk", "breached")


def test_description_without_header():
    meta, body = parse_description("just text")
    assert meta == {} and body == "just text"


def test_normalise_issue_mcp_atlassian_shape():
    raw = {"key": "KAN-7", "summary": "S", "description": build_description("C", "Helix HX-5000", "7.4", "D"),
           "status": {"name": "To Do", "category": "To Do"}, "priority": {"name": "High"}, "labels": ["tac-demo"],
           "created": "2026-11-26T10:00:00.000+0000", "comments": [{"body": "hi", "author": {"display_name": "Bob"}}]}
    t = normalise_issue(raw)
    assert t["key"] == "KAN-7" and t["severity"] == "P2" and t["product"] == "Helix HX-5000"
    assert t["status"] == "To Do" and t["comments"][0]["author"] == "Bob"


def test_normalise_issue_rest_shape():
    raw = {"key": "X-1", "fields": {"summary": "S", "description": "d", "status": {"name": "Done"},
                                    "priority": {"name": "Low"}, "comment": {"comments": []}}}
    t = normalise_issue(raw)
    assert t["severity"] == "P4" and t["status"] == "Done"


# ── supervisor guardrails ───────────────────────────────────────────────────
def test_supervisor_requires_triage_first_for_tickets():
    s = {"ticket": {"key": "TAC-1"}, "run_steps": []}
    assert _allowed(s) == ["triage", "ticket"]


def test_supervisor_requires_kb_for_resolution_and_composer():
    s = {"ticket": {"key": "TAC-1"}, "triage": {"product": "x"}, "run_steps": ["triage"]}
    assert "resolution" not in _allowed(s) and "composer" not in _allowed(s) and "kb" in _allowed(s)


def test_supervisor_never_repeats_in_a_run():
    s = {"ticket": {"key": "TAC-1"}, "triage": {}, "kb": {"sufficient": True},
         "run_steps": ["triage", "kb", "resolution", "escalation", "composer", "ticket"]}
    assert _allowed(s) == []


def test_follow_up_request_can_go_straight_to_ticket():
    s = {"ticket": {"key": "TAC-2"}, "triage": {"product": "x"}, "kb": {"sufficient": True}, "run_steps": []}
    assert "ticket" in _allowed(s) and "composer" in _allowed(s)


# ── KB corpus + diagnostics tools ───────────────────────────────────────────
def test_front_matter_and_sections():
    meta, body = parse_front_matter('---\ndoc_id: "KB-1"\nfixed_in: "9.2.0"\n---\n# T\n## Summary\nA\n## Workaround\nB\n')
    assert meta == {"doc_id": "KB-1", "fixed_in": "9.2.0"}
    assert markdown_sections(body) == {"Summary": "A", "Workaround": "B"}


def test_chroma_filter_version_family():
    f = chroma_filter("Aurora AR-900", "9.1.4", ["kb", "guide"])
    assert {"version_family": {"$in": ["9.1", "all"]}} in f["$and"]
    assert {"doc_type": {"$in": ["kb", "guide"]}} in f["$and"]
    assert chroma_filter() is None


def test_check_version_affected_kb_2102():
    r = check_version_affected.invoke({"kb_id": "KB-2102", "version": "9.1.4"})
    assert r["affected"] is True and r["fixed_in"] == "9.1.6" and r["fix_available"] is True


def test_check_version_affected_all_versions_kb():
    r = check_version_affected.invoke({"kb_id": "KB-2104", "version": "9.3.0"})  # affected_versions: "All versions"
    assert r["affected"] is True and r["fixed_in"] is None and r["fix_available"] is False


def test_diagnostic_checklist_has_sections():
    r = diagnostic_checklist.invoke({"kb_id": "KB-3102"})
    assert r["diagnosis"] and r["workaround"]
