"""Classroom ticket generator: every scenario yields a well-formed, scenario-appropriate ticket (no LLM calls)."""

import random

import pytest

from tac_copilot import demo_generator as demo
from tac_copilot.kb.ingest import kb_article, product_versions, resolved_tickets
from tac_copilot.tools.diagnostics import check_version_affected
from tac_copilot.tools.jira_mcp import build_description, parse_description


@pytest.mark.parametrize("scenario", [s["id"] for s in demo.SCENARIOS] + ["random"])
def test_every_scenario_generates_valid_ticket(scenario):
    for seed in range(15):
        g = demo.generate(scenario, "Anna", random.Random(seed))
        assert g["scenario"] in demo.SCENARIO_BY_ID
        assert g["product"] in product_versions() and g["version"] in product_versions()[g["product"]]
        assert g["priority"] in ("Highest", "High", "Medium", "Low")
        assert len(g["summary"]) > 15 and not g["summary"].lstrip().startswith(":")
        assert len(g["text"]) > 60
        for kb in g["expected_kb"]:
            meta, _ = kb_article(kb)
            assert meta["product"] == g["product"]
            assert check_version_affected.invoke({"kb_id": kb, "version": g["version"]})["affected"] is True


def test_tickets_are_randomised():
    summaries = {demo.generate("routine-p3", "Gahan")["summary"] for _ in range(20)}
    assert len(summaries) > 5


def test_no_fix_scenario_really_has_no_released_fix():
    for seed in range(20):
        g = demo.generate("no-fix", "Jakub", random.Random(seed))
        r = check_version_affected.invoke({"kb_id": g["expected_kb"][0], "version": g["version"]})
        assert r["affected"] is True and r["fix_available"] is False


def test_repeat_customer_has_history_with_that_kb():
    for seed in range(20):
        g = demo.generate("repeat-customer", "Mohammed", random.Random(seed))
        n = sum(1 for t in resolved_tickets() if t["customer"] == g["customer"] and g["expected_kb"][0] in t["kb_refs"])
        assert n >= 2


def test_version_trap_has_twin_for_other_version():
    for seed in range(20):
        g = demo.generate("version-trap", "Aleksandra", random.Random(seed))
        twin_meta, _ = kb_article(g["twin_kb"])
        assert g["version"] not in twin_meta["affected_versions"]


def test_not_in_kb_has_no_expected_article():
    g = demo.generate("not-in-kb", "Nishant", random.Random(1))
    assert g["expected_kb"] == [] and g["priority"] == "Low"


def test_student_header_and_labels():
    desc = build_description("Acme", "Orion OW-20", "4.9", "body", student="Aleksandra")
    meta, body = parse_description(desc)
    assert meta["student"] == "Aleksandra" and body == "body"
    assert demo.labels_for("Aleksandra", "p1-outage") == ["tac-demo", "tac-student", "student-aleksandra",
                                                          "scenario-p1-outage"]
