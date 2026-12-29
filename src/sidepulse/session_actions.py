from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from .claude_desktop import claude_desktop_link
from .jetbrains import (
    JETBRAINS_IDES,
    JetBrainsIDE,
    installed_app_paths_for_bundle_id,
    jetbrains_launch_for_project,
)
from .junie_index import junie_session_project_dir
from .models import AgentStatus, provider_label
from .origin import valid_t3_link

SESSION_OPEN_APP = "app"
SESSION_OPEN_TERMINAL = "terminal"
SESSION_OPEN_VSCODE = "vscode"
SESSION_OPEN_JETBRAINS = "jetbrains"
SESSION_OPEN_T3 = "t3code"
SESSION_OPEN_CHOICES = (
    SESSION_OPEN_T3,
    SESSION_OPEN_APP,
    SESSION_OPEN_TERMINAL,
    SESSION_OPEN_VSCODE,
    SESSION_OPEN_JETBRAINS,
)
SESSION_OPEN_APP_SURFACES = ("app", "ui", "transcript")
SESSION_OPEN_TERMINAL_SURFACES = ("cli", "terminal", "command line")
SESSION_OPEN_VSCODE_SURFACES = ("vscode", "vs code", "visual studio code")
# Origin words naming a host application the menu can bring forward with ``open -a``.
SESSION_OPEN_ORIGIN_APPS = {"tern": "Tern"}


@dataclass(frozen=True)
class IdeOpenTarget:
    bundle_id: str
    project_path: str | None
    app_path: str | None = None
    ide_name: str | None = None


SessionOpenTarget = tuple[str, str | IdeOpenTarget]


def session_deep_link(status: AgentStatus) -> str | None:
    provider = status.provider.lower()
    session_id = status.session_id

    if provider == "codex" and session_id:
        return f"codex://threads/{quote(session_id, safe='')}"
    if provider == "claude":
        return claude_desktop_link(session_id)
    return None


def session_vscode_link(status: AgentStatus) -> str | None:
    if status.provider.lower() != "claude" or not status.session_id:
        return None
    return "vscode://anthropic.claude-code/open?" + urlencode(
        {"session": status.session_id},
        quote_via=quote,
    )


def vscode_url_available(url: str) -> bool:
    if sys.platform != "darwin":
        return True
    from AppKit import NSWorkspace
    from Foundation import NSURL

    ns_url = NSURL.URLWithString_(url)
    return (
        ns_url is not None
        and NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(ns_url) is not None
    )


def jetbrains_terminal_ide(status: AgentStatus) -> JetBrainsIDE | None:
    if not status.origin or " CLI in " not in status.origin:
        return None
    for ide in JETBRAINS_IDES:
        if status.origin == ide.terminal_origin_label(status.provider):
            return ide
    return None


def session_jetbrains_target(status: AgentStatus) -> IdeOpenTarget | None:
    ide = jetbrains_terminal_ide(status)
    if ide is not None:
        if installed_app_paths_for_bundle_id(ide.bundle_id):
            return IdeOpenTarget(ide.bundle_id, None, ide_name=ide.name)
        return None
    project_dir = session_jetbrains_project_dir(status)
    if not project_dir:
        return None
    launch = jetbrains_launch_for_project(project_dir)
    if launch is None:
        return None
    return IdeOpenTarget(
        bundle_id=launch.ide.bundle_id,
        project_path=str(launch.project_path),
        app_path=str(launch.app_path) if launch.app_path else None,
        ide_name=launch.ide.name,
    )


def session_jetbrains_project_dir(status: AgentStatus) -> str | None:
    if status.provider.lower() != "junie":
        return None
    return junie_session_project_dir(status.session_id) or status.cwd


def session_resume_command(status: AgentStatus) -> str | None:
    if not status.session_id:
        return None

    provider = status.provider.lower()
    cwd = shlex.quote(status.cwd or str(Path.home()))
    session_id = shlex.quote(status.session_id)

    if provider == "codex":
        return f"cd {cwd} && codex resume {session_id}"
    if provider == "claude":
        return f"cd {cwd} && claude --resume {session_id}"
    if provider == "grok":
        return f"cd {cwd} && grok --resume {session_id}"
    if provider == "antigravity" and status.origin == "Antigravity CLI":
        return f"cd {cwd} && agy --conversation {session_id}"
    if provider == "junie":
        return f"cd {cwd} && junie --session-id={session_id} --resume"
    if provider == "opencode":
        return f"cd {cwd} && opencode --session {session_id}"
    return None


def default_session_open_action(status: AgentStatus) -> str:
    default = default_session_open_target(status)
    return default[0] if default else SESSION_OPEN_TERMINAL


def default_session_open_target(
    status: AgentStatus,
    *,
    skip_action: str | None = None,
) -> tuple[str, SessionOpenTarget] | None:
    for action in preferred_session_open_actions(status):
        if action == skip_action:
            continue
        target = session_open_target(status, action)
        if target:
            return action, target
    return None


def preferred_session_open_actions(status: AgentStatus) -> tuple[str, ...]:
    origin = normalized_origin(status.origin)
    if status.t3_link or is_t3_origin(status.origin):
        return (SESSION_OPEN_T3, SESSION_OPEN_TERMINAL, SESSION_OPEN_APP, SESSION_OPEN_VSCODE)
    if origin:
        if jetbrains_terminal_ide(status) or (status.provider.lower() == "junie" and "jetbrains" in origin):
            return (SESSION_OPEN_JETBRAINS, SESSION_OPEN_TERMINAL, SESSION_OPEN_APP)
        if session_origin_app(status):
            return (SESSION_OPEN_APP, SESSION_OPEN_TERMINAL, SESSION_OPEN_VSCODE)
        if any(surface in origin for surface in SESSION_OPEN_VSCODE_SURFACES):
            return (SESSION_OPEN_VSCODE, SESSION_OPEN_APP, SESSION_OPEN_TERMINAL)
        if any(surface in origin for surface in SESSION_OPEN_TERMINAL_SURFACES):
            return (SESSION_OPEN_TERMINAL, SESSION_OPEN_APP, SESSION_OPEN_VSCODE)
        if any(surface in origin for surface in SESSION_OPEN_APP_SURFACES):
            return (SESSION_OPEN_APP, SESSION_OPEN_VSCODE, SESSION_OPEN_TERMINAL)
        if "cursor" in origin or "windsurf" in origin:
            return (SESSION_OPEN_APP, SESSION_OPEN_TERMINAL, SESSION_OPEN_VSCODE)

    if status.provider.lower() == "claude":
        return (SESSION_OPEN_VSCODE, SESSION_OPEN_TERMINAL, SESSION_OPEN_APP)
    return (SESSION_OPEN_APP, SESSION_OPEN_TERMINAL, SESSION_OPEN_VSCODE)


def session_open_origin(status: AgentStatus) -> str | None:
    if not is_t3_origin(status.origin) and session_open_target(status, SESSION_OPEN_T3):
        return f"{provider_label(status.provider)} in T3 Code"
    return status.origin


def is_t3_origin(origin: str | None) -> bool:
    label = normalized_origin(origin).split(" · ", 1)[0]
    return label == "t3 code" or label.endswith(" in t3 code")


def normalized_origin(origin: str | None) -> str:
    return " ".join(str(origin or "").strip().lower().replace("-", " ").split())


def session_origin_app(status: AgentStatus) -> str | None:
    """The host application named by the session's origin, when the menu can open it."""
    for word in normalized_origin(status.origin).split():
        app = SESSION_OPEN_ORIGIN_APPS.get(word)
        if app:
            return app
    return None


def session_open_target(
    status: AgentStatus,
    action: str,
) -> SessionOpenTarget | None:
    if status.is_remote_herdr:
        return None
    if action == SESSION_OPEN_T3:
        link = valid_t3_link(status.t3_link)
        return ("url", link) if link else None
    if action == SESSION_OPEN_APP:
        if status.provider.lower() == "antigravity" and status.origin == "Antigravity App" and status.session_id:
            return "antigravity", status.session_id
        url = session_deep_link(status)
        if url:
            return ("url", url)
        app = session_origin_app(status)
        return ("app", app) if app else None
    if action == SESSION_OPEN_VSCODE:
        url = session_vscode_link(status)
        return ("url", url) if url and vscode_url_available(url) else None
    if action == SESSION_OPEN_TERMINAL:
        command = session_resume_command(status)
        return ("terminal", command) if command else None
    if action == SESSION_OPEN_JETBRAINS:
        target = session_jetbrains_target(status)
        return ("ide", target) if target else None
    return None


def available_session_open_actions(status: AgentStatus) -> tuple[str, ...]:
    return tuple(available_session_open_targets(status))


def available_session_open_targets(status: AgentStatus) -> dict[str, SessionOpenTarget]:
    targets = {}
    for action in SESSION_OPEN_CHOICES:
        target = session_open_target(status, action)
        if target is not None:
            targets[action] = target
    return targets


def session_open_action_label(
    status: AgentStatus, action: str, target: SessionOpenTarget | None = None
) -> str:
    provider = status.provider.lower()
    if action == SESSION_OPEN_T3:
        return "Open in T3 Code"
    if action == SESSION_OPEN_APP:
        if provider == "codex":
            return "Open in Codex"
        if provider == "claude":
            return "Open Claude App"
        if provider == "antigravity":
            return "Open in Antigravity"
        app = session_origin_app(status)
        if app:
            return f"Open in {app}"
        return "Open App"
    if action == SESSION_OPEN_VSCODE:
        return "Open in VS Code"
    if action == SESSION_OPEN_JETBRAINS:
        ide_target = target[1] if target is not None else session_jetbrains_target(status)
        if isinstance(ide_target, IdeOpenTarget) and ide_target.ide_name:
            return f"Open in {ide_target.ide_name}"
        return "Open in JetBrains IDE"
    if action == SESSION_OPEN_TERMINAL:
        return "Resume in Terminal"
    return action
