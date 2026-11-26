"""Randomised classroom tickets: every click creates a NEW Jira incident for a student.

Each scenario is built from a real issue in data/facts.json so the agents behave predictably, and is
designed to exercise one feature of the copilot. The answer key (expected KB, expected path) is kept
locally in .state/demo_tickets.json - never written to Jira, so agents cannot "see" it.
"""

import json
import random
import re
from collections import Counter
from functools import lru_cache
from threading import Lock

from tac_copilot.config import STATE_DIR
from tac_copilot.demo_tickets import DEMO_LABEL
from tac_copilot.kb.ingest import facts, product_names, product_versions, resolved_tickets
from tac_copilot.state import now_iso

STUDENTS = ["Nishant", "Gahan", "Anna", "Mohammed", "Jakub", "Aleksandra"]
REGISTRY = STATE_DIR / "demo_tickets.json"
_LOCK = Lock()

SCENARIOS = [
    {"id": "p1-outage", "icon": "🔥", "label": "P1 outage", "priority": "Highest",
     "teaches": "Supervisor routing, escalation policy (P1 + angry customer) and two HITL approvals",
     "expected": "triage → kb → resolution → ⏸ escalation approval (L3) → ⏸ P1 reply approval → ticket"},
    {"id": "routine-p3", "icon": "🟢", "label": "Routine P3", "priority": "Medium",
     "teaches": "Happy path: grounded KB answer, upgrade advice, reply auto-approved by policy",
     "expected": "triage → kb → resolution → escalation (not required) → composer (auto) → ticket"},
    {"id": "p2-degradation", "icon": "🟠", "label": "P2 degradation", "priority": "High",
     "teaches": "Severity-based HITL: no escalation, but P2 customer replies need engineer approval",
     "expected": "triage → kb → resolution → escalation (not required) → ⏸ P2 reply approval → ticket"},
    {"id": "no-fix", "icon": "🧪", "label": "No fix yet", "priority": "Medium",
     "teaches": "Resolution agent tools (check_version_affected) + 'no fix available' escalation to Engineering",
     "expected": "triage → kb → resolution (fix_available = false) → ⏸ escalation approval (ENG) → composer → ticket"},
    {"id": "repeat-customer", "icon": "🔁", "label": "Repeat customer", "priority": "Medium",
     "teaches": "Policy uses ticket history: same customer hit the same KB issue ≥2 times → escalate",
     "expected": "triage → kb → resolution → ⏸ escalation approval (repeat issue, L2) → composer → ticket"},
    {"id": "version-trap", "icon": "🧩", "label": "Version trap", "priority": "Medium",
     "teaches": "Corrective RAG with version filters: a 'twin' KB exists for another version - pick the right one",
     "expected": "triage (exact version) → kb cites the version-correct article, not its twin → … → ticket"},
    {"id": "not-in-kb", "icon": "❓", "label": "Not in KB", "priority": "Low",
     "teaches": "CRAG self-correction: grade → rewrite → ticket fallback → INSUFFICIENT → no-KB escalation",
     "expected": "triage → kb (rewrite → tickets → insufficient) → ⏸ escalation approval (L2) → composer → ticket"},
]
SCENARIO_BY_ID = {s["id"]: s for s in SCENARIOS}

OPENERS = {
    "angry": ["This is a production outage and it is completely unacceptable.",
              "URGENT - our business is down right now and we need TAC engaged immediately.",
              "We are losing revenue every minute this continues. Escalate this now."],
    "calm": ["Hi TAC, we noticed the following behaviour and would like your guidance.",
             "Hello, raising this for investigation - impact is limited for now.",
             "Hi team, not urgent, but we want to understand this properly."],
    "polite": ["Hello team, we are seeing a significant degradation and would appreciate your help.",
               "Hi TAC, thanks in advance - this is affecting a noticeable number of users.",
               "Good day, we have a major service degradation that we need help with."],
}
IMPACT = {
    "p1-outage": ["{n} branch sites are completely down and card payments are failing.",
                  "All {n} stores lost connectivity to the data centre; operations are stopped.",
                  "Our core network for {n} buildings is down; patient systems are unreachable."],
    "routine-p3": ["Only {n} devices are affected and a reload clears it temporarily.",
                   "We have a workaround in place on {n} devices; looking for a permanent fix."],
    "p2-degradation": ["Roughly {n} sites see degraded performance during business hours.",
                       "About {n}% of users are affected intermittently, no full outage."],
    "no-fix": ["Seen on {n} devices so far; we would like to know when a fix will ship.",
               "Affects {n} devices; is there a release that fixes this or is one planned?"],
    "repeat-customer": ["We have had this exact problem before on other devices - now it is back on {n} more.",
                        "This is the same issue we raised previously; it has reappeared on {n} devices."],
    "version-trap": ["Seen on {n} devices running exactly this version.",
                     "All {n} affected devices are on the version above; others are fine."],
}
ASKS = ["Is this a known issue, and which release fixes it?", "What is the root cause and the recommended workaround?",
        "Please advise on diagnosis steps and next actions."]


def _product_of(issue: dict) -> str:
    return product_names()[issue["p"]]


def _released(issue: dict) -> bool:
    return bool(issue.get("fixed_in")) and issue["fixed_in"] in product_versions()[_product_of(issue)]


def _headline(issue: dict) -> str:
    t = issue["title"].replace(_product_of(issue), "")
    t = re.sub(r"\b\d+\.\d+(?:\.\d+)?\b", "", t)
    t = re.sub(r"^\s*(?:(?:and|,|on|in)\s*)+", "", t.strip())
    t = re.sub(r"\s{2,}", " ", t).strip(" ,-:")
    if t[:1].isupper() and t[1:2].islower():  # "May drop ..." -> "may drop ..." (keep acronyms like BGP)
        t = t[:1].lower() + t[1:]
    return t


def _symptoms(issue: dict, rng: random.Random, sentences: int = 2) -> str:
    parts = re.split(r"(?<=[.!?])\s+", issue["symptoms"].strip())
    return " ".join(parts[:sentences])


@lru_cache
def _repeat_pairs() -> list[tuple[str, str]]:
    """(customer, kb) pairs seen >=2 times, limited to issues WITH a released fix so the lesson isolates the
    repeat-issue trigger (otherwise 'no fix available' would also fire and lift the tier to ENG)."""
    c = Counter((t["customer"], k) for t in resolved_tickets() for k in t["kb_refs"])
    issues = _issues_by_kb()
    return sorted(pair for pair, n in c.items() if n >= 2 and pair[1] in issues and _released(issues[pair[1]]))


def _issues_by_kb() -> dict[str, dict]:
    return {i["kb"]: i for i in facts()["issues"]}


def generate(scenario_id: str, student: str, rng: random.Random | None = None) -> dict:
    """Return {summary, description_text, customer, product, version, priority, expected_kb, scenario}."""
    rng = rng or random.Random()
    if scenario_id == "random":
        scenario_id = rng.choice(SCENARIOS)["id"]
    sc = SCENARIO_BY_ID[scenario_id]
    f = facts()
    issues = f["issues"]
    customer = rng.choice(f["customers"])
    tone = {"p1-outage": "angry", "p2-degradation": "polite"}.get(scenario_id, "calm")

    if scenario_id == "not-in-kb":
        question = rng.choice(f["unanswerable"])
        product = rng.choice(list(product_versions()))
        version = rng.choice(product_versions()[product])
        summary = f"Question: {question[:90].rstrip('?')}"
        body = (f"{rng.choice(OPENERS['calm'])}\n\n{question}\n\n"
                f"We need an official answer from Veridane for planning purposes.")
        return {"scenario": scenario_id, "customer": customer, "product": product, "version": version,
                "priority": sc["priority"], "summary": summary, "text": body, "expected_kb": []}

    if scenario_id == "no-fix":
        pool = [i for i in issues if not _released(i)]
    elif scenario_id == "version-trap":
        pool = [i for i in issues if i.get("twin_of")]
    elif scenario_id == "repeat-customer":
        customer, kb = rng.choice(_repeat_pairs())
        pool = [_issues_by_kb()[kb]]
    else:  # outage / routine / degradation: a defect with a released fix gives a clean story
        pool = [i for i in issues if _released(i)]
    issue = rng.choice(pool)
    product = _product_of(issue)
    affected = issue["affected"] if isinstance(issue["affected"], list) else product_versions()[product]  # "all"
    version = rng.choice(affected)

    n = rng.choice([3, 4, 6, 8, 12, 15, 20, 30])
    lines = [rng.choice(OPENERS[tone]), "", _symptoms(issue, rng)]
    if rng.random() < 0.7 or scenario_id in ("p1-outage", "version-trap"):
        lines.append(f"Logs show {issue['code']}.")
    lines += ["", rng.choice(IMPACT[scenario_id]).format(n=n)]
    if scenario_id == "p1-outage":
        lines.append("We need a fix TODAY. This is the third outage this quarter.")
    lines += ["", rng.choice(ASKS)]
    return {"scenario": scenario_id, "customer": customer, "product": product, "version": version,
            "priority": sc["priority"], "summary": f"{product} {version} - {_headline(issue)}"[:120],
            "text": "\n".join(lines),
            "expected_kb": [issue["kb"]], "twin_kb": issue.get("twin_of")}


def student_label(student: str) -> str:
    return f"student-{student.lower()}"


def labels_for(student: str, scenario_id: str) -> list[str]:
    return [DEMO_LABEL, "tac-student", student_label(student), f"scenario-{scenario_id}"]


def record(key: str, student: str, gen: dict):
    with _LOCK:
        data = registry()
        data[key] = {"student": student, "scenario": gen["scenario"], "expected_kb": gen["expected_kb"],
                     "twin_kb": gen.get("twin_kb"), "created": now_iso()}
        REGISTRY.write_text(json.dumps(data, indent=2), encoding="utf-8")


def registry() -> dict:
    try:
        return json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
