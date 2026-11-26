# TAC Copilot — LangGraph multi-agent system

A copilot for Technical Assistance Center (TAC) engineers. It triages tickets, researches a knowledge base
with Corrective RAG, plans fixes, applies an SLA/escalation policy, drafts and QA-checks customer replies,
and updates Jira. Every risky action waits for engineer approval.

The knowledge base is the fictional **Veridane Networks** corpus, copied from `rag-practices`:
- 5 networking products
- 60 KB articles
- 30 release notes
- 5 PDF guides
- 285 resolved tickets

## Architecture

```
                 ┌──────────── Supervisor (LLM routing + guardrails, Command(goto)) ────────────┐
START ─► supervisor ─► triage │ kb (CRAG) │ resolution │ escalation │ composer & QA │ ticket ─► supervisor … ─► END
```

| Agent | Pattern | HITL |
|---|---|---|
| Supervisor | routing with structured output; can't repeat an agent or skip prerequisites | – |
| Intake & Triage | similar-case search, then structured `TriageResult` | – |
| KB Retrieval | **Corrective RAG** subgraph: retrieve → grade → rewrite/ticket fallback → generate or `INSUFFICIENT` | – |
| Troubleshooting / Resolution | tool-calling loop (`ToolNode`), then structured `ResolutionPlan` | – |
| Escalation | rules from [config/sla_policy.yaml](config/sla_policy.yaml) decide; the LLM writes the hand-off | `interrupt()` approval |
| Response Composer & QA | evaluator-optimizer (draft ↔ QA, at most 3 rounds) | `interrupt()` for P1/P2 or a QA fail |
| Ticket Management | approved reply is posted verbatim; LLM plus curated Jira MCP tools | `interrupt()` before any close/resolve transition |

- **Subgraphs.** Each specialist is a compiled subgraph with its own `input_schema` and `output_schema`, so its private scratch state stays inside it. Streaming with `subgraphs=True` shows each agent's progress separately.
- **Persistence.** `AsyncSqliteSaver` at `.state/checkpoints.sqlite`, with one thread per ticket (`<mode>:<KEY>`). Approvals survive process restarts.
- **Streaming.** v2 stream parts with `updates` + `messages` + `custom` modes, normalised in [tac_copilot/runner.py](tac_copilot/runner.py). The API relays them as SSE.
- **Jira over MCP.**
  - `JIRA_MODE=real` launches `uvx mcp-atlassian`, configured from `ATLASSIAN_*`.
  - `JIRA_MODE=mock` launches [mock_jira_mcp/server.py](mock_jira_mcp/server.py), which exposes the same tool names and arguments.
  - Ticket metadata travels as a `Customer:/Product:/Version:` header in the description, so any Jira project works without custom fields.

## Setup

```bash
uv sync
cp .env.example .env                       # fill in keys
uv run python scripts/build_index.py       # ~1.7k chunks into .chroma/
uv run python scripts/seed_tickets.py      # 6 demo incidents (label tac-demo) into JIRA_MODE's Jira
```

## Run

```bash
# Web UI + API in the background (one uvicorn process serves both)
make up                          # http://127.0.0.1:8000  (JIRA_MODE from .env)
make up JIRA_MODE=mock PORT=8080 # offline mock Jira on another port
make status                      # running / healthy?
make logs                        # tail .state/server.log
make down                        # stop server + Jira MCP subprocess

# ...or in the foreground
uv run uvicorn tac_copilot.api.app:app --port 8000      # open http://localhost:8000

# CLI
uv run python scripts/run_cli.py --list
uv run python scripts/run_cli.py KAN-9                               # interactive approvals
uv run python scripts/run_cli.py KAN-9 -r "close the ticket"         # follow-up on the same thread
uv run python scripts/run_cli.py KAN-9 --exit-on-pause               # stop at approval…
uv run python scripts/run_cli.py KAN-9 --resume                      # …resume later from SQLite
uv run python scripts/run_cli.py TAC-1 --mode mock --auto-approve    # offline demo
```

## API

| Method | Path | |
|---|---|---|
| GET | `/api/config` | mode, project, models |
| GET | `/api/tickets?include_done=` | queue (with `pending_approval` flag) |
| POST | `/api/tickets` | create incident in Jira |
| GET | `/api/tickets/{key}` | Jira issue + persisted thread state |
| POST | `/api/tickets/{key}/runs` `{request}` | **SSE**: run the copilot (empty request = work end-to-end) |
| POST | `/api/tickets/{key}/resume` `{approved, edited_text, comment}` | **SSE**: answer the pending approval |

## Verify

```bash
uv run pytest -q                    # 28 offline tests: policy, reducers, Jira parsing, guardrails, mock MCP
uv run python scripts/eval_kb.py    # CRAG on the 58-question golden set -> .state/eval_kb.json
```

Latest eval: hit rate 0.885, MRR 0.827, and 100% correct refusals on the unanswerable questions.

## Classroom mode: generated tickets per student

In the web UI, a student picks their name (Nishant, Gahan, Anna, Mohammed, Jakub or Aleksandra; the browser remembers it). Clicking a chip then creates a **new, randomised** Jira incident. No existing ticket is reused. Each new ticket gets:
- a `[Name]` prefix in the summary,
- a `Student:` line in the description,
- labels `tac-student`, `student-<name>` and `scenario-<id>`.

Tick **only mine** to filter the queue to your own tickets.

| Chip | Built from | Demonstrates |
|---|---|---|
| 🔥 P1 outage | defect with a released fix, angry customer | escalation (L3) and P1 reply approval |
| 🟢 Routine P3 | defect with a released fix, calm customer | happy path; reply auto-approved |
| 🟠 P2 degradation | defect with a released fix, polite customer | P2 reply approval, no escalation |
| 🧪 No fix yet | defect with no fixed release | `check_version_affected` result, escalation to Engineering |
| 🔁 Repeat customer | customer with at least 2 earlier tickets on the same KB issue | repeat-issue trigger (L2) |
| 🧩 Version trap | issue whose "twin" KB covers another version | CRAG version filtering |
| ❓ Not in KB | unanswerable question | CRAG rewrite and ticket fallback, `INSUFFICIENT`, L2 escalation |
| 🎲 Surprise me | any of the above | – |

Each generated ticket shows a **lesson panel**: what it teaches, the expected agent path, and an answer key. After a run the panel marks whether the KB agent cited the expected article. The answer key is stored only in `.state/demo_tickets.json` and never written to Jira, so the agents can't see it.

## Seeded demo scenarios ([tac_copilot/demo_tickets.py](tac_copilot/demo_tickets.py))

| Ticket | Expected path |
|---|---|
| P1 Northstar Bank IPsec rekey (angry) | KB-3102 → L3 escalation approval → P1 reply approval |
| P3 HarborPoint BFD after 49 days | KB-2102 → reply auto-approved by policy |
| P2 Crescent 802.1X RADIUS attrs | KB-4107/4108 → escalation (sentiment) → P2 reply approval |
| P3 Evergreen LACP misbundle | KB-6106/6107 → reply auto-approved |
| P4 EoS/EoL dates | no KB match → L2/ENG escalation approval |
| P2 HarborPoint LTE MTU after 3.1 | KB-5104 → P2 reply approval |
