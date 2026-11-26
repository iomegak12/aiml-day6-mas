# TAC Copilot - dev targets. Works from PowerShell/cmd and Git Bash (GNU Make 4.x).
#
#   make up                     start API + web UI in the background (http://127.0.0.1:8000)
#   make up JIRA_MODE=mock      ...against the offline mock Jira instead of .env's setting
#   make up PORT=8080           ...on another port
#   make down                   stop it (kills uvicorn and its Jira MCP subprocess)
#   make status | make logs
#
# The web UI is served by the FastAPI app itself (/ and /static), so one process provides both.

HOST      ?= 127.0.0.1
PORT      ?= 8000
JIRA_MODE ?=

# Call the venv interpreter directly (not `uv run`) so the detached server outlives this make invocation.
ifeq ($(OS),Windows_NT)
PY := .venv/Scripts/python.exe
else
PY := .venv/bin/python
endif

DEVSERVER := $(PY) scripts/devserver.py

.DEFAULT_GOAL := help
.PHONY: help up down status logs

help:
	@$(DEVSERVER) help

up:
	uv sync --quiet
	$(DEVSERVER) up --host $(HOST) --port $(PORT) $(if $(JIRA_MODE),--jira-mode $(JIRA_MODE),)

down:
	$(DEVSERVER) down

status:
	@$(DEVSERVER) status

logs:
	@$(DEVSERVER) logs
