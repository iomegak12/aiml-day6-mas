"""Deterministic SLA / escalation rules driven by config/sla_policy.yaml.

The Escalation agent uses these rules for the *decision* (auditable, testable) and the LLM
only for the human-readable escalation summary.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache

import yaml

from tac_copilot.config import POLICY_PATH

SEVERITY_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}


@lru_cache
def load_policy() -> dict:
    return yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))


def severity_from_priority(priority: str | None, default: str = "P3") -> str:
    if priority and priority.upper() in SEVERITY_RANK:
        return priority.upper()
    return load_policy()["priority_map"].get(priority or "", default)


def priority_from_severity(severity: str) -> str:
    inverse = {}
    for prio, sev in load_policy()["priority_map"].items():
        inverse.setdefault(sev, prio)
    return inverse.get(severity, "Medium")


def requires_reply_approval(severity: str) -> bool:
    return bool(load_policy()["severities"].get(severity, {}).get("approval_required_for_reply", True))


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        try:  # Jira REST style: 2026-11-26T10:15:00.000+0000
            dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError:
            try:  # mcp-atlassian display style: "2026-11-26 19:01:59 India Standard Time" (server-local time)
                dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").astimezone()
            except ValueError:
                return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sla_status(severity: str, created: str | None, now: datetime | None = None) -> dict:
    sev = load_policy()["severities"].get(severity)
    created_dt = _parse_ts(created)
    if not sev or not created_dt:
        return {"state": "unknown"}
    now = now or datetime.now(timezone.utc)
    elapsed = (now - created_dt).total_seconds() / 60
    used = elapsed / sev["resolve_min"]
    state = "breached" if used >= 1 else "at_risk" if used >= load_policy()["sla_risk_threshold"] else "ok"
    return {"state": state, "elapsed_min": round(elapsed), "resolve_target_min": sev["resolve_min"],
            "response_target_min": sev["response_min"], "pct_used": round(used * 100),
            "remaining_min": round(sev["resolve_min"] - elapsed)}


@dataclass
class EscalationDecision:
    escalate: bool
    tier: str
    tier_name: str
    label: str | None
    reasons: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    sla: dict = field(default_factory=dict)


def evaluate(severity: str, created: str | None, *, kb_sufficient: bool | None, sentiment: str | None,
             previous_same_issue: int = 0, fix_available: bool | None = None,
             now: datetime | None = None) -> EscalationDecision:
    pol = load_policy()
    trig = pol["triggers"]
    order = pol["tier_order"]
    sla = sla_status(severity, created, now)
    fired: list[str] = []

    def on(name: str, cond: bool):
        if cond and trig.get(name, {}).get("enabled"):
            fired.append(name)

    on("severity_p1", severity == "P1")
    on("sla_breached", sla.get("state") == "breached")
    on("sla_at_risk", sla.get("state") == "at_risk")
    on("no_kb_match", kb_sufficient is False)
    on("no_fix_available", fix_available is False)
    min_sev = trig["negative_sentiment"].get("min_severity", "P2")
    on("negative_sentiment", sentiment in ("negative", "angry")
       and SEVERITY_RANK.get(severity, 4) <= SEVERITY_RANK[min_sev])
    on("repeat_issue", previous_same_issue >= trig["repeat_issue"].get("min_previous", 2))

    tier = "L1"
    for name in fired:
        t = trig[name]["tier"]
        if order.index(t) > order.index(tier):
            tier = t
    tiers = pol["tiers"]
    return EscalationDecision(
        escalate=bool(fired), tier=tier, tier_name=tiers[tier]["name"],
        label=tiers[tier]["label"] if fired else None,
        reasons=[trig[n]["reason"] for n in fired], triggers=fired, sla=sla,
    )
