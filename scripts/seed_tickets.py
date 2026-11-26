"""Seed demo TAC incidents into Jira through MCP (same code path for mock and real).

    uv run python scripts/seed_tickets.py                 # JIRA_MODE from .env
    uv run python scripts/seed_tickets.py --mode mock     # offline mock (.state/mock_jira.sqlite)
    uv run python scripts/seed_tickets.py --list          # just list open tickets

Idempotent: scenarios whose summary already exists with the tac-demo label are skipped.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tac_copilot.demo_tickets import DEMO_LABEL, SCENARIOS  # noqa: E402
from tac_copilot.tools.jira_mcp import build_description, open_jira  # noqa: E402


async def main(mode: str | None, list_only: bool):
    async with open_jira(mode) as jira:
        print(f"Jira mode={jira.mode} project={jira.project_key}")
        if not list_only:
            existing = {t["summary"] for t in await jira.search(f'project = {jira.project_key} AND labels = {DEMO_LABEL}')}
            for sc in SCENARIOS:
                if sc["summary"] in existing:
                    print(f"  skip (exists): {sc['summary'][:70]}")
                    continue
                desc = build_description(sc["customer"], sc["product"], sc["version"], sc["text"])
                res = await jira.create_issue(sc["summary"], desc, sc["priority"], [DEMO_LABEL])
                print(f"  created {res['key'] or res['raw']}: [{sc['priority']}] {sc['summary'][:70]}")
        for t in await jira.open_tickets():
            print(f"  {t['key']:<8} {t['priority'] or '-':<8} {t['status']:<12} {t['customer'] or '-':<26} "
                  f"{t['summary'][:60]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["mock", "real"])
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    asyncio.run(main(a.mode, a.list))
