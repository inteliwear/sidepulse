#!/usr/bin/env python3
"""Report Claude Code hook events to a linked SidePulse receiver.

This runs where SidePulse is not installed, such as a Claude Code cloud
session, so it uses only the standard library and talks to the bridge
directly. It never prints to stdout (Claude Code reads hook stdout) and
always exits 0.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_SERVER = "https://bridge.sidepulse.io"
CHANNEL = re.compile(r"[A-Za-z0-9_-]{11,128}\Z")
MAX_BODY_BYTES = 2048
MAX_MESSAGE_BYTES = 1024
MAX_TITLE_CHARS = 72
HEARTBEAT_SECONDS = 60
LOG_LIMIT_BYTES = 64 * 1024
LINK_FILE = Path(__file__).resolve().parent / "link-code"
INPUT_NEEDED = ("waiting for your input", "waiting for input", "needs your input",
                "needs input", "permission", "approval", "confirm")


def parse_link(value: str | None) -> tuple[str, str] | None:
    """Accept the bare code or the whole command printed by `sidepulse link`."""
    server = os.environ.get("SIDEPULSE_SERVER", "").strip() or DEFAULT_SERVER
    channel = ""
    for word in (value or "").split():
        if word.startswith("SIDEPULSE_SERVER="):
            server = word.split("=", 1)[1]
        else:
            channel = word
    server = server.strip("'\"").rstrip("/")
    if not CHANNEL.match(channel) or not server.startswith(("https://", "http://")):
        return None
    return server, channel


def configured_link() -> tuple[str, str] | None:
    for name in ("CLAUDE_PLUGIN_OPTION_LINK_CODE", "SIDEPULSE_LINK_CODE"):
        link = parse_link(os.environ.get(name))
        if link:
            return link
    try:
        # scripts/claude-hooks.sh saves the code beside its copy of this script.
        return parse_link(LINK_FILE.read_text(encoding="utf-8"))
    except OSError:
        return None


def data_dir() -> Path:
    configured = os.environ.get("CLAUDE_PLUGIN_DATA", "").strip()
    if configured:
        base = Path(configured)
    elif LINK_FILE.exists():
        base = LINK_FILE.parent / "data"
    else:
        base = Path(tempfile.gettempdir()) / f"sidepulse-plugin-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def log(directory: Path, text: str) -> None:
    """Keep a short diagnostic trail. The link code never goes in it."""
    try:
        path = directory / "report.log"
        if path.exists() and path.stat().st_size > LOG_LIMIT_BYTES:
            path.replace(directory / "report.log.1")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + text + "\n")
    except OSError:
        pass


def local_daemon_running() -> bool:
    """An installed SidePulse has its own hooks; reporting twice would duplicate sessions."""
    if not hasattr(socket, "AF_UNIX"):
        return False
    homes = [Path.home() / ".local" / "state"]
    if os.environ.get("XDG_STATE_HOME"):
        homes.insert(0, Path(os.environ["XDG_STATE_HOME"]).expanduser())
    for home in homes:
        path = home / "sidepulse" / "agent-monitor" / "program-status.sock"
        if not path.exists():
            continue
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.1)
                probe.connect(str(path))
            return True
        except OSError:
            continue
    return False


def clean(value: object, limit_bytes: int) -> str:
    text = " ".join(str(value).split())
    text = "".join(c for c in text if ord(c) >= 32 and not 127 <= ord(c) <= 159)
    return text.encode("utf-8")[:limit_bytes].decode("utf-8", errors="ignore")


def prompt_title(prompt: object) -> str | None:
    if not isinstance(prompt, str) or prompt.lstrip().startswith("<task-notification>"):
        return None
    text = re.sub(r"```.*?```", " ", prompt, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = clean(text, 4096).strip(" -:#")
    if not text:
        return None
    return text if len(text) <= MAX_TITLE_CHARS else text[:MAX_TITLE_CHARS - 1].rstrip() + "…"


def question_text(tool_input: object) -> str | None:
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    for question in questions if isinstance(questions, list) else []:
        if isinstance(question, dict):
            for field in ("question", "title", "header"):
                if isinstance(question.get(field), str) and question[field].strip():
                    return question[field]
    return None


def status_for(event: dict, previous: dict) -> dict | None:
    """Map one hook event to a status, or None when it changes nothing."""
    name = event.get("hook_event_name")
    tool = event.get("tool_name")
    if name == "SessionStart":
        # A resumed or compacted session stays hidden until it shows activity.
        return {"state": "idle"} if event.get("source") == "startup" else None
    if name == "UserPromptSubmit":
        return {"state": "working"}
    if name == "PreToolUse" and tool == "AskUserQuestion":
        status = {"state": "blocked", "kind": "question"}
        if text := question_text(event.get("tool_input")):
            status["msg"] = text
        return status
    if name in {"PreToolUse", "PostToolUse", "PostToolUseFailure"}:
        return {"state": "working"}
    if name == "PermissionRequest":
        if tool == "AskUserQuestion":
            return None  # PreToolUse already reported the question.
        return {"state": "blocked", "kind": "permission", "msg": f"Permission needed: {tool}" if tool else "Permission needed"}
    if name == "Notification":
        text = f"{event.get('notification_type', '')} {event.get('message', '')}".lower()
        # A finished turn stays finished; the idle reminder is not a new question.
        if previous.get("state") in {"done", "blocked"} or not any(phrase in text for phrase in INPUT_NEEDED):
            return None
        status = {"state": "blocked", "kind": "permission" if "permission" in text else "question"}
        if event.get("message"):
            status["msg"] = event["message"]
        return status
    if name == "Stop":
        status = {"state": "done"}
        if event.get("last_assistant_message"):
            status["msg"] = event["last_assistant_message"]
        return status
    if name == "SessionEnd":
        return {"state": "clear"}
    return None


def build_update(event: dict, status: dict, publisher: str, title: str | None) -> dict:
    session_id = str(event["session_id"])
    status = dict(status)
    if "msg" in status:
        status["msg"] = clean(status["msg"], MAX_MESSAGE_BYTES)
        if not status["msg"]:
            del status["msg"]
    if status["state"] != "clear":
        status["app"] = "claude-code"
        if title:
            status["title"] = clean(title, 192)
    now = time.time_ns()
    update = {
        "v": 1,
        "type": "program_status",
        "publisher": publisher,
        # Matches the scope SidePulse's own Claude hooks use for this session.
        "scope": "claude-" + hashlib.sha256(session_id.encode()).hexdigest()[:32],
        "seq": now // 1000,
        "updated_at": now // 1_000_000,
        "status": status,
    }
    if status["state"] != "clear":
        update["context"] = {"provider": "claude", "session_id": clean(session_id, 512)}
    return update


def encode(update: dict) -> bytes:
    def body() -> bytes:
        return json.dumps(update, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    while len(body()) > MAX_BODY_BYTES and update["status"].get("msg"):
        update["status"]["msg"] = update["status"]["msg"][:-16]
    return body()


def post(server: str, channel: str, body: bytes, timeout: float = 4) -> str:
    url = f"{server}/api/leds/{urllib.parse.quote(channel, safe='')}"
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(64).decode("utf-8", errors="replace").strip()


def load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def publisher_id(directory: Path) -> str:
    path = directory / "publisher-id"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    value = str(uuid.uuid4())
    try:
        path.write_text(value, encoding="utf-8")
    except OSError:
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"sidepulse-plugin:{socket.gethostname()}"))
    return value


def report(event: dict, directory: Path) -> str:
    name = event.get("hook_event_name")
    if not isinstance(event.get("session_id"), str) or not event["session_id"]:
        return f"{name}: no session id"
    if event.get("agent_id"):
        return f"{name}: subagent event skipped"
    link = configured_link()
    if link is None:
        return f"{name}: no link code configured"
    # SIDEPULSE_PLUGIN_FORCE=1 reports anyway, to try the plugin on the receiving computer.
    if os.environ.get("SIDEPULSE_PLUGIN_FORCE") != "1" and local_daemon_running():
        return f"{name}: local SidePulse is running, left to its own hooks"

    session_path = directory / ("session-" + hashlib.sha256(event["session_id"].encode()).hexdigest()[:32] + ".json")
    previous = load_json(session_path)
    title = previous.get("title")
    if not title and name == "UserPromptSubmit":
        title = prompt_title(event.get("prompt"))
    status = status_for(event, previous)
    if status is None:
        if title != previous.get("title"):
            session_path.write_text(json.dumps({**previous, "title": title}), encoding="utf-8")
        return f"{name}: no status change"

    unchanged = (status["state"] == previous.get("state") and status.get("msg") == previous.get("msg")
                 and title == previous.get("title"))
    if unchanged and time.time() - float(previous.get("sent_at") or 0) < HEARTBEAT_SECONDS:
        return f"{name}: {status['state']} already sent"

    update = build_update(event, status, publisher_id(directory), title)
    # Claude Code gives SessionEnd hooks 1.5 seconds in total.
    reply = post(*link, encode(update), timeout=1.2 if name == "SessionEnd" else 4)
    if status["state"] == "clear":
        session_path.unlink(missing_ok=True)
    else:
        session_path.write_text(json.dumps({"title": title, "state": status["state"], "msg": status.get("msg"),
                                            "sent_at": time.time()}), encoding="utf-8")
    return f"{name}: sent {status['state']} -> {reply}"


def main() -> int:
    try:
        directory = data_dir()
    except OSError:
        return 0
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if isinstance(event, dict):
            log(directory, report(event, directory))
    except Exception as exc:  # A status light must never break a session.
        # str(exc) can carry the request URL, which contains the link code.
        log(directory, f"failed: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
