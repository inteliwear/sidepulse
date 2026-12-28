"""Put the directory holding the ``sidepulse`` command on the user's shell PATH."""

from __future__ import annotations

import os
import sys
from pathlib import Path

MARKER = "# Added by SidePulse setup"


def command_dir() -> Path:
    return Path(os.environ.get("SIDEPULSE_BIN_DIR") or Path.home() / ".local" / "bin").expanduser()


def is_installed_copy() -> bool:
    """Whether the ``sidepulse`` command in the command directory runs this installation."""
    if os.name == "nt" or getattr(sys, "frozen", False):
        return False
    try:
        return (command_dir() / "sidepulse").resolve().parent == Path(sys.prefix).resolve() / "bin"
    except OSError:
        return False


def shell_profile(shell: str, home: Path) -> Path:
    name = Path(shell).name
    if name == "zsh":
        return Path(os.environ.get("ZDOTDIR") or home) / ".zshrc"
    if name == "bash":
        # macOS terminals start login shells, which skip .bashrc.
        return home / (".bash_profile" if sys.platform == "darwin" else ".bashrc")
    if name == "fish":
        return home / ".config" / "fish" / "config.fish"
    return home / ".profile"


def ensure_command_on_path(*, dry_run: bool = False) -> Path | None:
    """Add the command directory to the shell profile; return the profile if it needs a change.

    Only a link that runs this installation counts, so running setup from a
    development checkout never edits the profile.
    """
    directory = command_dir()
    if not is_installed_copy() or str(directory) in os.environ.get("PATH", "").split(os.pathsep):
        return None
    home = Path.home()
    profile = shell_profile(os.environ.get("SHELL", ""), home)
    forms = [str(directory)]
    try:
        relative = directory.relative_to(home).as_posix()
        forms += ["$HOME/" + relative, "~/" + relative]
    except ValueError:
        pass
    shown = forms[-2] if len(forms) > 1 else forms[0]
    try:
        existing = profile.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        existing = ""
    except OSError:
        return None
    # A profile that already names the directory applies to new terminals;
    # setup may be running from an app or installer with a shorter PATH.
    if any(form in existing for form in forms):
        return None
    if dry_run:
        return profile
    if profile.name == "config.fish":
        line = f'fish_add_path "{shown}"'
    else:
        line = f'export PATH="{shown}:$PATH"'
    try:
        profile.parent.mkdir(parents=True, exist_ok=True)
        with profile.open("a", encoding="utf-8") as handle:
            handle.write(("" if not existing or existing.endswith("\n") else "\n") + f"\n{MARKER}\n{line}\n")
    except OSError:
        return None
    return profile
