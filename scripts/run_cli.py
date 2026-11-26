"""Console runner for the TAC copilot (streaming + HITL approvals in the terminal).

    uv run python scripts/run_cli.py --list
    uv run python scripts/run_cli.py TAC-1                          # work the ticket end-to-end
    uv run python scripts/run_cli.py TAC-1 -r "close the ticket"    # follow-up request on the same thread
    uv run python scripts/run_cli.py TAC-1 --resume                 # resume a pending approval (e.g. after a crash)
    uv run python scripts/run_cli.py TAC-1 --auto-approve           # non-interactive demo
    uv run python scripts/run_cli.py TAC-1 --state                  # print the persisted thread state
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tac_copilot.runner import TacCopilot  # noqa: E402

C = {"agent": "\033[36m", "dim": "\033[2m", "warn": "\033[33m", "ok": "\033[32m", "err": "\033[31m", "end": "\033[0m"}


def show(ev: dict, state: dict):
    t = ev["type"]
    if t == "token":
        if state.get("stream_agent") != ev["agent"]:
            state["stream_agent"] = ev["agent"]
            print(f"\n{C['dim']}--- {ev['agent']} streaming ---{C['end']}")
        print(ev["text"], end="", flush=True)
        return
    if state.get("stream_agent"):
        print()
        state["stream_agent"] = None
    if t == "progress":
        extra = {k: v for k, v in ev.items() if k not in ("type", "agent", "stage")}
        print(f"{C['agent']}[{ev['agent']}]{C['end']} {ev['stage']} {C['dim']}{json.dumps(extra, default=str)[:220]}{C['end']}")
    elif t == "agent_done":
        print(f"{C['ok']}  ✓ {ev['agent']} done{C['end']}")
    elif t in ("run_started", "resumed"):
        print(f"{C['dim']}{json.dumps(ev, default=str)[:300]}{C['end']}")
    elif t == "interrupt":
        v = ev["value"]
        print(f"\n{C['warn']}⏸  APPROVAL NEEDED - {v.get('title')}{C['end']}\n{v.get('summary')}")
        print(json.dumps(v.get("proposed_action"), indent=2, default=str)[:3000])
    elif t == "done":
        print(f"\n{C['ok']}■ done{C['end']}\n{ev['summary']}")
    elif t == "error":
        print(f"{C['err']}✗ {ev['message']}{C['end']}")


def ask(auto: bool) -> dict:
    if auto:
        print(f"{C['warn']}(auto-approved){C['end']}")
        return {"approved": True}
    ans = input("Approve? [y]es / [n]o / [e]dit text: ").strip().lower()
    if ans.startswith("e"):
        print("Enter replacement text, end with a single '.' line:")
        lines = []
        while (line := input()) != ".":
            lines.append(line)
        return {"approved": True, "edited_text": "\n".join(lines)}
    if ans.startswith("y"):
        return {"approved": True}
    return {"approved": False, "comment": input("Reason: ")}


async def main(a):
    async with TacCopilot.open(a.mode) as cp:
        if a.list:
            for t in await cp.jira.open_tickets():
                print(f"{t['key']:<8} {t['priority'] or '-':<8} {t['status']:<12} {t['customer'] or '-':<26} {t['summary'][:70]}")
            return
        if a.state:
            print(json.dumps(await cp.state(a.ticket), indent=2, default=str))
            return
        ui: dict = {}
        stream = cp.resume(a.ticket, ask(a.auto_approve)) if a.resume else cp.start(a.ticket, a.request)
        while True:
            paused = False
            async for ev in stream:
                show(ev, ui)
                if ev["type"] == "paused":
                    paused = True
            if not paused:
                break
            if a.exit_on_pause:
                print("Exiting with the approval pending; resume later with --resume")
                break
            stream = cp.resume(a.ticket, ask(a.auto_approve))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("ticket", nargs="?")
    ap.add_argument("-r", "--request", default=None)
    ap.add_argument("--mode", choices=["mock", "real"])
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--state", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--auto-approve", action="store_true")
    ap.add_argument("--exit-on-pause", action="store_true", help="stop at the first approval (resume later)")
    args = ap.parse_args()
    if not (args.list or args.ticket):
        ap.error("ticket key required (or --list)")
    asyncio.run(main(args))
