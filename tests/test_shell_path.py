import os
import sys
from pathlib import Path

import pytest

from sidepulse import shell_path

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell profiles")


@pytest.fixture
def install(tmp_path, monkeypatch):
    home = tmp_path / "home"
    prefix = tmp_path / "venv"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/sidepulse").touch()
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "sidepulse").symlink_to(prefix / "bin/sidepulse")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.delenv("SIDEPULSE_BIN_DIR", raising=False)
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    return home


def test_setup_adds_the_command_directory_once(install):
    profile = install / ".zshrc"
    profile.write_text("alias ll='ls -l'")
    assert shell_path.ensure_command_on_path(dry_run=True) == profile
    assert profile.read_text() == "alias ll='ls -l'"
    assert shell_path.ensure_command_on_path() == profile
    assert profile.read_text() == (
        "alias ll='ls -l'\n\n# Added by SidePulse setup\nexport PATH=\"$HOME/.local/bin:$PATH\"\n")
    # The running process still has the old PATH; the profile is not edited twice.
    assert shell_path.ensure_command_on_path() is None


@pytest.mark.parametrize("line", ['export PATH="$HOME/.local/bin:$PATH"', "path+=(~/.local/bin)"])
def test_profile_that_already_names_the_directory_is_left_alone(install, line):
    (install / ".zshrc").write_text(line + "\n")
    assert shell_path.ensure_command_on_path() is None
    assert (install / ".zshrc").read_text() == line + "\n"


def test_nothing_changes_when_already_on_path_or_not_this_install(install, monkeypatch):
    monkeypatch.setenv("PATH", f"/usr/bin:{install / '.local/bin'}")
    assert shell_path.ensure_command_on_path() is None
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(sys, "prefix", str(install / "another-checkout"))
    assert shell_path.ensure_command_on_path() is None
    assert not (install / ".zshrc").exists()


def test_each_shell_gets_its_own_profile_and_syntax(install, monkeypatch):
    monkeypatch.setenv("SHELL", "/opt/homebrew/bin/fish")
    profile = shell_path.ensure_command_on_path()
    assert profile == install / ".config/fish/config.fish"
    assert 'fish_add_path "$HOME/.local/bin"' in profile.read_text()
    monkeypatch.setenv("SHELL", "/bin/bash")
    expected = ".bash_profile" if sys.platform == "darwin" else ".bashrc"
    assert shell_path.ensure_command_on_path() == install / expected
    monkeypatch.setenv("SHELL", "/bin/dash")
    monkeypatch.setenv("SIDEPULSE_BIN_DIR", str(install / ".local/bin"))
    assert shell_path.ensure_command_on_path() == install / ".profile"


def test_setup_installs_the_app_unless_deselected(install, monkeypatch, capsys):
    from sidepulse import cli, status_bar_launch

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setenv("PATH", f"/usr/bin:{install / '.local/bin'}")
    monkeypatch.setattr("sidepulse.service_launch.install_service",
                        lambda **_: __import__("sidepulse.service_launch").service_launch.ServiceInstallResult(Path(""), False, True))
    monkeypatch.setattr(status_bar_launch, "install_launch_agent",
                        lambda **_: status_bar_launch.LaunchAgentResult("label", Path("plist"), False, True))
    app = install / "Applications/SidePulse.app"
    base = ["setup", "--no-agent-monitor", "--no-sd-eject-guard"]
    assert cli.sidepulse_main(base) == 0
    assert (app / "Contents/MacOS/SidePulse").read_text().endswith("-m sidepulse menu\n")
    assert cli.sidepulse_main([*base, "--dry-run", "--no-app"]) == 0
    assert app.exists()
    assert cli.sidepulse_main([*base, "--no-app"]) == 0
    assert not app.exists()
    # Another app at that path, such as a self-contained build, is reported and kept.
    (app / "Contents").mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(b"not a launcher")
    capsys.readouterr()
    assert cli.sidepulse_main(base) == 0
    assert "app: not installed; a different app is already at" in capsys.readouterr().out
    assert not (app / "Contents/MacOS").exists()
    __import__("shutil").rmtree(app)
    # A development checkout leaves the user's app alone.
    assert cli.sidepulse_main(base) == 0
    monkeypatch.setattr(sys, "prefix", str(install / "checkout"))
    assert cli.sidepulse_main([*base, "--no-app"]) == 0
    assert app.exists()
