# TAC Copilot — Architecture

## 1. System architecture

```mermaid
flowchart TB
  %% ───────────── Engineer interfaces ─────────────
  subgraph CLIENTS["Engineer interfaces"]
    direction LR
    UI["Web UI · web/<br/>ticket queue · live agent stream<br/>approval panel · case-file tabs · new ticket"]
    CLI["CLI · scripts/run_cli.py<br/>--list · -r request · --resume<br/>--exit-on-pause · --auto-approve · --state"]
  end

  subgraph API["FastAPI + uvicorn · tac_copilot/api/app.py"]
    EP["REST: /api/config · /api/tickets · /api/tickets/:key<br/>SSE: POST /runs · POST /resume"]
  end

  subgraph RT["TacCopilot runtime · tac_copilot/runner.py"]
    RUN["start · resume · state<br/>one thread per ticket: mode:KEY<br/>blocks new runs while an approval is pending"]
    NORM["Stream normaliser<br/>astream v2 · subgraphs=True<br/>updates + messages + custom<br/>→ progress · node · token · interrupt · done"]
  end

  %% ───────────── LangGraph ─────────────
  subgraph LG["LangGraph parent graph · tac_copilot/graph.py · shared TacState"]
    SUP{{"Supervisor<br/>LLM Route (structured output)<br/>guardrails: prerequisites · no repeats · ≤10 hops<br/>Command(goto) · final summary"}}
    TRI["Intake + Triage<br/>similar_cases → classify<br/>TriageResult: product · version · P1–P4<br/>sentiment · error code · symptoms"]
    KB["KB Retrieval · Corrective RAG<br/>formulate → retrieve_kb → grade<br/>→ rewrite → retrieve_tickets → grade<br/>→ generate with [doc_id] citations · or INSUFFICIENT"]
    RES["Troubleshooting / Resolution<br/>agent ⇄ ToolNode (≤5 rounds) → finalize<br/>ResolutionPlan: root cause · workaround<br/>fixed_in · upgrade · confidence"]
    ESC["Escalation<br/>evaluate (rules) → summarize (LLM hand-off)<br/>→ ⏸ approval → apply to Jira"]
    COMP["Response Composer + QA<br/>evaluator-optimizer: draft ⇄ qa (≤3)<br/>→ ⏸ approval_gate for P1/P2 or QA fail"]
    TIX["Ticket Management<br/>post_reply (approved text, verbatim)<br/>→ agent ⇄ Jira tools → refresh<br/>⏸ guarded close/resolve"]
  end

  %% ───────────── Supporting services ─────────────
  subgraph KNOW["Knowledge layer · tac_copilot/kb + tools/diagnostics.py"]
    CORPUS[("data/ · Veridane Networks corpus<br/>60 KB · 30 release notes · 5 PDF guides<br/>285 resolved tickets · facts · golden set")]
    CHROMA[(".chroma/ · Chroma tac_corpus<br/>1,739 chunks · 800/100 split<br/>filters: product · version family · doc_type")]
    DIAG["Diagnostic tools<br/>check_version_affected · diagnostic_checklist<br/>release_notes_lookup · similar_cases"]
  end

  subgraph LLM["OpenAI · tac_copilot/llm.py"]
    AM["AGENT_MODEL · gpt-4o<br/>routing · triage · grading · tools · QA"]
    GM["AGENT_GENERATION_MODEL · gpt-5.4-mini<br/>KB answers · customer replies (streamed)"]
    EM["EMBEDDING_MODEL<br/>text-embedding-3-small"]
  end

  subgraph GOV["Governance"]
    POL["config/sla_policy.yaml + policy.py<br/>SLA targets P1–P4 · at-risk / breached<br/>triggers: P1 · SLA · no KB · no fix · sentiment · repeat<br/>tiers L1 → L2 → L3 → ENG · reply approval by severity"]
  end

  subgraph PERSIST["Durable state"]
    CKPT[(".state/checkpoints.sqlite<br/>AsyncSqliteSaver<br/>checkpoints · pending interrupts · audit trail")]
  end

  subgraph JIRA["Jira over MCP · tac_copilot/tools/jira_mcp.py"]
    GW["JiraGateway<br/>typed helpers + curated agent tool subset<br/>⏸ close-transition guard · update without status<br/>Customer/Product/Version description header"]
    MCPC["langchain-mcp-adapters<br/>MultiServerMCPClient · one persistent stdio session"]
    REAL["mcp-atlassian via uvx<br/>JIRA_MODE=real · ATLASSIAN_* → JIRA_*"]
    MOCK["mock_jira_mcp/server.py · FastMCP<br/>JIRA_MODE=mock · same tool contract"]
    ATL[("Atlassian Cloud<br/>My IT Team · project KAN")]
    MSQL[(".state/mock_jira.sqlite<br/>project TAC")]
  end

  subgraph OPS["Scripts + quality"]
    direction LR
    BUILD["build_index.py"]
    SEED["seed_tickets.py<br/>6 demo incidents · label tac-demo"]
    EVAL["eval_kb.py<br/>hit 0.885 · MRR 0.827 · refusals 100%"]
    TEST["pytest · 28 offline tests"]
  end

  %% ───────────── Flows ─────────────
  UI -->|"fetch + SSE"| EP
  EP --> RUN
  CLI --> RUN
  RUN -->|"astream(input) · Command(resume)"| SUP
  RUN -->|"get_issue · open_tickets"| GW
  LG -.->|"v2 stream parts"| NORM
  NORM -.->|"SSE events"| EP
  NORM -.->|"console events"| CLI

  SUP -->|route| TRI & KB & RES & ESC & COMP & TIX
  TRI & KB & RES & ESC & COMP & TIX -.->|return| SUP

  LG <-->|"checkpoint every super-step"| CKPT

  TRI --> CHROMA
  KB --> CHROMA
  RES --> DIAG
  DIAG --> CHROMA
  DIAG --> CORPUS
  BUILD --> CORPUS
  CORPUS -->|"chunk + embed"| CHROMA
  CHROMA -.-> EM

  LG -.->|"structured output · tool calling"| AM
  KB -.->|"tag kb_answer"| GM
  COMP -.->|"tag reply_draft"| GM

  ESC --> POL
  COMP --> POL
  ESC -->|"labels escalated + tier · hand-off note"| GW
  TIX -->|"reply · work note · transitions · links"| GW

  GW --> MCPC
  MCPC --> REAL --> ATL
  MCPC --> MOCK --> MSQL

  SEED --> GW
  EVAL --> KB
  TEST -.-> MOCK
  TEST -.-> POL

  classDef hitl stroke:#d97706,stroke-width:3px
  classDef store fill:#eef2f8,stroke:#64748b
  class ESC,COMP,TIX,GW hitl
  class CORPUS,CHROMA,CKPT,ATL,MSQL store
```

Nodes with an orange border contain a human-in-the-loop `interrupt()`.

## 2. Run lifecycle: streaming, approvals and durable resume (P1 example)

```mermaid
sequenceDiagram
  autonumber
  actor Eng as TAC engineer
  participant UI as Web UI / CLI
  participant API as FastAPI (SSE)
  participant RT as TacCopilot runner
  participant G as LangGraph (Supervisor + agents)
  participant CK as SQLite checkpointer
  participant J as Jira via MCP

  Eng->>UI: Work ticket KAN-9
  UI->>API: POST /api/tickets/KAN-9/runs
  API->>RT: start(KAN-9)
  RT->>J: jira_get_issue (normalise header, priority to severity)
  RT->>G: astream(request + ticket, v2, subgraphs=True)
  loop every super-step
    G->>CK: save checkpoint
    G-->>API: progress, node and token events
    API-->>UI: SSE data lines
  end
  Note over G: Supervisor routes Triage, KB (CRAG), Resolution, Escalation
  G-->>UI: interrupt: approve escalation to L3
  Note over RT,CK: Run paused. State is persisted, so the server may restart here.
  Eng->>UI: Approve (optionally edit the hand-off)
  UI->>API: POST /resume {approved, edited_text, comment}
  API->>RT: resume(decision)
  RT->>G: astream(Command(resume=decision))
  G->>J: labels escalated + tac-l3, internal hand-off note
  G-->>UI: interrupt: approve P1 customer reply (QA result attached)
  Eng->>UI: Approve or edit the reply
  UI->>API: POST /resume
  RT->>G: astream(Command(resume=decision))
  G->>J: post approved reply, move to In Progress, add work note
  G->>CK: final checkpoint and audit trail
  G-->>UI: done + supervisor summary
  Eng->>UI: Follow-up: "close the ticket"
  Note over G: Supervisor routes to Ticket only. The close transition waits for approval.
```
