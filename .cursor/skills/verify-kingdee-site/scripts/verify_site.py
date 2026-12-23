"""Launch and drive the static Kingdee MCP docs site.

Does not start kingdee-mcp and does not contact a Kingdee server.
Evidence is written under this skill's artifacts/ directory and is never deleted by cleanup.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO = SKILL_DIR.parents[2]
DOCS = REPO / "docs"
STATE = SKILL_DIR / "run-state.json"
ARTIFACTS = SKILL_DIR / "artifacts"
DEFAULT_PORT = 41731


def _port() -> int:
    return int(os.environ.get("VERIFY_SITE_PORT", str(DEFAULT_PORT)))


def _base() -> str:
    return f"http://127.0.0.1:{_port()}"


def _load_state() -> dict | None:
    if not STATE.exists():
        return None
    return json.loads(STATE.read_text(encoding="utf-8"))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        probe = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in probe.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _get(path: str) -> tuple[int, str]:
    url = _base() + path
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body


def launch() -> int:
    existing = _load_state()
    if existing and _pid_alive(int(existing.get("pid", 0))):
        print(f"already running pid={existing['pid']} url={existing['url']}")
        print("refuse to start a second server on the same state file")
        return 2
    if not (DOCS / "index.html").exists():
        print(f"missing {DOCS / 'index.html'}")
        return 1
    proc = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(_port()), "--bind", "127.0.0.1"],
        cwd=str(DOCS),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    state = {"pid": proc.pid, "port": _port(), "url": _base() + "/", "cwd": str(DOCS)}
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    for _ in range(30):
        try:
            status, body = _get("/index.html")
        except Exception:
            status, body = 0, ""
        if status == 200 and "Kingdee MCP" in body:
            print(f"ready pid={proc.pid} url={state['url']}")
            return 0
        if proc.poll() is not None:
            print(f"server exited early code={proc.returncode}")
            return 1
        import time
        time.sleep(0.1)
    print("server did not become ready")
    return 1


def doctor() -> int:
    state = _load_state()
    if not state:
        print("no run-state.json; this instance was not started by verify_site.py launch")
        return 1
    pid = int(state["pid"])
    if not _pid_alive(pid):
        print(f"pid {pid} is not running")
        return 1
    if int(state.get("port", -1)) != _port():
        print(f"state port {state.get('port')} != VERIFY_SITE_PORT {_port()}")
        return 1
    status, body = _get("/index.html")
    if status != 200 or "让 AI 直接操作金蝶云星空" not in body:
        print(f"homepage not usable status={status}")
        return 1
    print(f"ok pid={pid} url={state['url']}")
    return 0


def drive_homepage() -> int:
    if doctor() != 0:
        return 1
    status, body = _get("/index.html")
    required = [
        "让 AI 直接操作金蝶云星空",
        'id="install"',
        "uvx kingdee-mcp",
        "能做的事",
        "FCustId.FNumber",
        "FPOOrderEntry",
    ]
    missing = [item for item in required if item not in body]
    out = ARTIFACTS / "homepage"
    out.mkdir(parents=True, exist_ok=True)
    (out / "body.html").write_text(body, encoding="utf-8")
    (out / "body-excerpt.html").write_text(body[:2500], encoding="utf-8")
    proof = {
        "feature": "homepage-install",
        "url": _base() + "/index.html",
        "status": status,
        "missing": missing,
        "saw_install_command": "uvx kingdee-mcp" in body,
        "saw_customer_field": "FCustId.FNumber" in body,
    }
    (out / "proof.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
    if missing or status != 200:
        print("homepage drive failed")
        print(json.dumps(proof, ensure_ascii=False, indent=2))
        return 1
    print(f"homepage drive ok evidence={out}")
    return 0


def cleanup() -> int:
    state = _load_state()
    if not state:
        print("nothing to stop")
        return 0
    pid = int(state["pid"])
    if _pid_alive(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], check=False, capture_output=True)
        else:
            os.kill(pid, 15)
    if STATE.exists():
        STATE.unlink()
    print(f"stopped pid={pid}; left {ARTIFACTS} in place")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["launch", "doctor", "drive", "cleanup"])
    parser.add_argument("target", nargs="?", default="homepage")
    args = parser.parse_args()
    if args.command == "launch":
        return launch()
    if args.command == "doctor":
        return doctor()
    if args.command == "cleanup":
        return cleanup()
    if args.target != "homepage":
        print("this helper drives homepage only; use the feature map for other pages")
        return 2
    return drive_homepage()


if __name__ == "__main__":
    raise SystemExit(main())
