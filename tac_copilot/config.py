"""Central settings for the TAC copilot. Reads the project-root .env once."""

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CHROMA_DIR = ROOT / ".chroma"
STATE_DIR = ROOT / ".state"
POLICY_PATH = ROOT / "config" / "sla_policy.yaml"
COLLECTION = "tac_corpus"

load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    agent_model: str = field(default_factory=lambda: os.getenv("AGENT_MODEL", "gpt-4o"))
    generation_model: str = field(default_factory=lambda: os.getenv("AGENT_GENERATION_MODEL", "gpt-5.4-mini"))
    embedding_model: str = field(default_factory=lambda: os.getenv("EMBEDDING_MODEL", "text-embedding-3-small"))
    jira_mode: str = field(default_factory=lambda: os.getenv("JIRA_MODE", "mock").strip().lower())
    jira_project_key: str = field(default_factory=lambda: os.getenv("JIRA_PROJECT_KEY", "KAN").strip())
    checkpoint_db: Path = STATE_DIR / "checkpoints.sqlite"
    mock_jira_db: Path = STATE_DIR / "mock_jira.sqlite"

    @property
    def project_key(self) -> str:
        """Project the agents work in: the mock always uses TAC."""
        return "TAC" if self.jira_mode == "mock" else self.jira_project_key

    def jira_mcp_connection(self) -> dict:
        """MCP stdio connection for the Jira server selected by JIRA_MODE."""
        if self.jira_mode == "real":
            env = {
                **os.environ,
                # mcp-atlassian expects JIRA_*; the project .env stores them as ATLASSIAN_*
                "JIRA_URL": os.environ["ATLASSIAN_URL"].rstrip("/"),
                "JIRA_USERNAME": os.environ["ATLASSIAN_EMAIL"],
                "JIRA_API_TOKEN": os.environ["ATLASSIAN_API_TOKEN"],
                "JIRA_PROJECTS_FILTER": self.jira_project_key,
            }
            return {"command": "uvx", "args": ["mcp-atlassian"], "transport": "stdio", "env": env}
        env = {**os.environ, "MOCK_JIRA_DB": str(self.mock_jira_db)}
        return {"command": sys.executable, "args": ["-m", "mock_jira_mcp.server"], "transport": "stdio",
                "env": env, "cwd": str(ROOT)}


settings = Settings()
STATE_DIR.mkdir(exist_ok=True)
