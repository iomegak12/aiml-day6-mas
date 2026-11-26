"""Background dev server control used by the Makefile (cross-platform: Windows cmd/PowerShell, Git Bash, POSIX).

    python scripts/devserver.py up   [--host 127.0.0.1] [--port 8000] [--jira-mode mock|real]
    python scripts/devserver.py down
    python scripts/devserver.py status
    python scripts/devserver.py logs [-n 60]

One uvicorn process serves both the API (/api/...) and the web UI (/ and /static).
PID -> .state/server.pid, logs -> .state/server.log
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".state"
PID_FILE = STATE / "server.pid"
LOG_FILE = STATE / "server.log"
IS_WIN = os.name == "nt"


def _read_pid() -> dict | None:
    try:
        return json.loads(PID_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    if IS_WIN:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _healthy(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(f"{url}/api/config", timeout=3) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _tail(n: int = 40) -> str:
    try:
        return "\n".join(LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(no log)"


def up(host: str, port: int, jira_mode: str | None, timeout: int) -> int:
    info = _read_pid()
    if info and _alive(info["pid"]):
        print(f"Already running (pid {info['pid']}) at {info['url']}  - use 'make down' first")
        return 0
    url = f"http://{host}:{port}"
    if _healthy(url):
        print(f"Port {port} is already serving a TAC Copilot not started by 'make up'. Stop it or use PORT=<n>.")
        return 1

    STATE.mkdir(exist_ok=True)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    if jira_mode:
        env["JIRA_MODE"] = jira_mode  # overrides .env (python-dotenv does not override existing vars)
    cmd = [sys.executable, "-m", "uvicorn", "tac_copilot.api.app:app", "--host", host, "--port", str(port)]
    log = open(LOG_FILE, "w", encoding="utf-8")
    kwargs: dict = {"cwd": ROOT, "env": env, "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT}
    if IS_WIN:
        # hidden console inherited by MCP grandchildren (no popup windows); own group for tree kill
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    PID_FILE.write_text(json.dumps({"pid": proc.pid, "url": url, "jira_mode": jira_mode or "from .env"}),
                        encoding="utf-8")

    print(f"Starting TAC Copilot (pid {proc.pid}) ...", end="", flush=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            print(f"\nServer exited with code {proc.returncode}. Last log lines:\n{_tail()}")
            PID_FILE.unlink(missing_ok=True)
            return 1
        cfg = _healthy(url)
        if cfg:
            print(" ready\n")
            print(f"  Front-end (web UI) : {url}/")
            print(f"  API                : {url}/api/config   |   docs: {url}/docs")
            print(f"  Jira               : {cfg['jira_mode']} | project {cfg['project']}")
            print(f"  Models             : {cfg['agent_model']} (agents) | {cfg['generation_model']} (writer)")
            print(f"  Logs               : {LOG_FILE.relative_to(ROOT)}   |   stop with: make down")
            return 0
        print(".", end="", flush=True)
        time.sleep(1)
    print(f"\nNot healthy after {timeout}s (still starting?). Check 'make logs'.")
    return 1


def down() -> int:
    info = _read_pid()
    if not info:
        print("Not running (no .state/server.pid)")
        return 0
    pid = info["pid"]
    if not _alive(pid):
        print(f"Not running (stale pid {pid}); cleaned up")
        PID_FILE.unlink(missing_ok=True)
        return 0
    if IS_WIN:
        # /T kills the whole tree: uvicorn + the Jira MCP server subprocess
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
            for _ in range(20):
                if not _alive(pid):
                    break
                time.sleep(0.25)
            else:
                os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    PID_FILE.unlink(missing_ok=True)
    print(f"Stopped TAC Copilot (pid {pid})")
    return 0


def status() -> int:
    info = _read_pid()
    if info and _alive(info["pid"]):
        cfg = _healthy(info["url"])
        state = f"healthy | Jira {cfg['jira_mode']}:{cfg['project']}" if cfg else "starting / unhealthy"
        print(f"Running (pid {info['pid']}) at {info['url']} - {state}")
        return 0
    print("Not running")
    return 0


HELP = """TAC Copilot - make targets
  make up       start API + web UI in the background, wait until healthy, print URLs
  make down     stop the server (and its Jira MCP subprocess)
  make status   show whether it is running
  make logs     tail .state/server.log

Options (make variables):
  HOST=127.0.0.1   PORT=8000   JIRA_MODE=mock|real (default: JIRA_MODE from .env)
  e.g.  make up JIRA_MODE=mock PORT=8080"""


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("up")
    p_up.add_argument("--host", default="127.0.0.1")
    p_up.add_argument("--port", type=int, default=8000)
    p_up.add_argument("--jira-mode", choices=["mock", "real"])
    p_up.add_argument("--timeout", type=int, default=120)
    sub.add_parser("down")
    sub.add_parser("status")
    p_logs = sub.add_parser("logs")
    p_logs.add_argument("-n", type=int, default=60)
    sub.add_parser("help")
    a = ap.parse_args()
    if a.cmd == "help":
        print(HELP)
        return 0
    if a.cmd == "up":
        return up(a.host, a.port, a.jira_mode, a.timeout)
    if a.cmd == "down":
        return down()
    if a.cmd == "status":
        return status()
    print(_tail(a.n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
