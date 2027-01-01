"""Cleanup deletes data, so check what it keeps as closely as what it removes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sidepulse import log_files
from sidepulse.audit import read_status_history_records
from sidepulse.log_files import (
    LOG_TIME_FIELDS,
    LogCleanup,
    append_log_line,
    clean_logs,
    delete_logs,
    log_directories,
    trim_log,
)
from sidepulse.settings import (
    DEFAULT_LOG_RETENTION_DAYS,
    HISTORY_TIMEFRAME_CHOICES,
    MIN_LOG_RETENTION_DAYS,
    default_settings_path,
    load_settings,
    read_log_retention_days,
    save_settings,
)


NOW = datetime.now(timezone.utc)
CUTOFF = NOW - timedelta(days=7)


def row(name, days_ago, **extra):
    at = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({LOG_TIME_FIELDS[name]: at, **extra}, ensure_ascii=False)


def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(line + "\n" for line in lines).encode())
    return path


def lines(path):
    return path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("name", LOG_TIME_FIELDS)
def test_old_lines_go_and_recent_lines_stay_byte_for_byte(tmp_path, name):
    keep = [row(name, 6.9, text="é 🎉"), row(name, 0)]
    path = write(tmp_path / name, row(name, 30), row(name, 7.1), *keep)
    size = path.stat().st_size
    removed = trim_log(path, cutoff=CUTOFF)
    assert lines(path) == keep
    assert removed == size - path.stat().st_size


def test_recent_log_is_not_rewritten(tmp_path):
    path = write(tmp_path / "claude.jsonl", row("claude.jsonl", 3))
    with patch.object(log_files, "_drop_beginning") as drop:
        assert trim_log(path, cutoff=CUTOFF) == 0
    drop.assert_not_called()


def test_damaged_and_misdated_lines_do_not_hide_old_ones_or_remove_new_ones(tmp_path):
    name = "claude.jsonl"
    keep = ["{broken recent", '{"logged_at": 5}', "[]", row(name, 1), row(name, 40)]
    path = write(tmp_path / name, "{broken old", row(name, -900), row(name, 9), *keep)
    trim_log(path, cutoff=CUTOFF)
    assert lines(path) == keep


def test_log_untouched_since_the_cutoff_is_emptied_even_without_dates(tmp_path):
    path = write(tmp_path / "claude.jsonl", "{broken", "also broken")
    old = (CUTOFF - timedelta(days=1)).timestamp()
    os.utime(path, (old, old))
    trim_log(path, cutoff=CUTOFF)
    assert path.read_bytes() == b""


def test_size_limit_keeps_the_newest_whole_lines(tmp_path):
    name = "claude.jsonl"
    rows = [row(name, 1, number=number) for number in range(100)]
    path = write(tmp_path / name, *rows)
    trim_log(path, cutoff=CUTOFF, max_bytes=3000, trimmed_bytes=2000)
    kept = lines(path)
    assert kept == rows[-len(kept):]
    assert 2000 - len(rows[0]) - 1 <= path.stat().st_size <= 2000


def test_large_move_keeps_everything_after_the_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(log_files, "COPY_BYTES", 7)
    name = "claude.jsonl"
    keep = [row(name, 1, number=number) for number in range(50)]
    path = write(tmp_path / name, row(name, 8), *keep)
    trim_log(path, cutoff=CUTOFF)
    assert lines(path) == keep


def test_only_sidepulse_logs_are_cleaned_or_deleted(tmp_path):
    state = tmp_path / "state"
    old = row("claude.jsonl", 30)
    log = write(state / "claude.jsonl", old)
    others = [
        write(state / "claude.jsonl.bak", old),
        write(state / "my-notes.jsonl", old),
        write(state / "app-update.json", old),
        write(state / "old" / "claude.jsonl", old),
    ]
    clean_logs(7, (state,))
    assert log.read_bytes() == b""
    write(log, old)
    assert delete_logs((state,)) == (len(old) + 1, [])
    assert log.read_bytes() == b""
    assert [lines(path) for path in others] == [[old]] * len(others)


@pytest.mark.skipif(os.name == "nt", reason="creating links needs extra rights on Windows")
@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_links_are_never_followed(tmp_path, link):
    state = tmp_path / "state"
    state.mkdir()
    old = row("claude.jsonl", 30)
    outside = write(tmp_path / "outside.jsonl", old)
    link(outside, state / "claude.jsonl")
    assert clean_logs(7, (state,)) == 0
    assert delete_logs((state,)) == (0, [state / "claude.jsonl"])
    assert lines(outside) == [old]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_cleanup_keeps_the_file_private(tmp_path):
    path = write(tmp_path / "claude.jsonl", row("claude.jsonl", 30), row("claude.jsonl", 0))
    path.chmod(0o600)
    trim_log(path, cutoff=CUTOFF)
    assert path.stat().st_mode & 0o777 == 0o600


WRITER = """
import json, sys
from pathlib import Path
from sidepulse.log_files import append_log_line
path, writer, stamp = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
for number in range(400):
    append_log_line(path, json.dumps({"logged_at": stamp, "id": f"{writer}-{number}", "pad": "x" * 2000}))
"""


def test_no_line_is_lost_while_other_processes_are_writing(tmp_path):
    path = tmp_path / "claude.jsonl"
    stamp = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    source = os.path.dirname(os.path.dirname(log_files.__file__))
    environment = {**os.environ, "PYTHONPATH": source}
    writers = [
        subprocess.Popen(
            [sys.executable, "-c", WRITER, str(path), str(writer), stamp], env=environment
        )
        for writer in range(4)
    ]
    cuts = 0
    try:
        while any(writer.poll() is None for writer in writers):
            # Put an old line first, so every pass has something to move.
            if path.exists():
                with log_files._open_log(path) as handle:
                    data = handle.read()
                    handle.seek(0)
                    handle.write(row("claude.jsonl", 30).encode() + b"\n" + data)
                    handle.flush()
                cuts += bool(trim_log(path, cutoff=CUTOFF))
    finally:
        codes = [writer.wait(timeout=60) for writer in writers]
    assert codes == [0] * 4
    assert cuts > 5
    found = [json.loads(line)["id"] for line in lines(path)]
    assert len(found) == 1600
    assert set(found) == {f"{writer}-{number}" for writer in range(4) for number in range(400)}


def test_stuck_lock_does_not_hold_up_a_hook_or_allow_a_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(log_files, "LOG_LOCK_WAIT_SECONDS", 0.05)
    old = row("claude.jsonl", 30)
    path = write(tmp_path / "claude.jsonl", old)
    with log_files._open_log(path):
        append_log_line(path, "{}")
        assert clean_logs(7, (tmp_path,)) == 0
    assert lines(path) == [old, "{}"]


@pytest.fixture
def config(tmp_path, monkeypatch):
    """A home folder's settings file, and the one a shell's XDG_CONFIG_HOME points to."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    files = default_settings_path(tmp_path), default_settings_path()
    for path in files:
        path.parent.mkdir(parents=True)
    return SimpleNamespace(home=files[0], xdg=files[1])


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        ("{}", 7), ('{"log_retention_days": 30}', 30), ('{"log_retention_days": 0.5}', 2),
        ('{"log_retention_days": 0}', 7), ('{"log_retention_days": -3}', 7),
        ('{"log_retention_days": "30"}', 7), ('{"log_retention_days": true}', 7),
        ('{"log_retention_days": NaN}', 7), ('{"log_retention_days": Infinity}', 7),
        ('{"log_retention_days": 1e300}', 3650), ("", None), ("{", None), ("[]", None),
    ],
)
def test_retention_setting_fails_safe(config, saved, expected):
    config.home.write_text(saved)
    assert read_log_retention_days() == expected


def test_retention_uses_the_longer_of_two_settings_files(config):
    assert read_log_retention_days() == DEFAULT_LOG_RETENTION_DAYS
    config.home.write_text('{"log_retention_days": 3}')
    assert read_log_retention_days() == 3
    config.xdg.write_text('{"log_retention_days": 30}')
    assert read_log_retention_days() == 30
    config.home.write_text("{")
    assert read_log_retention_days() is None
    assert MIN_LOG_RETENTION_DAYS * 86400 >= max(HISTORY_TIMEFRAME_CHOICES)


def test_running_app_does_not_save_over_an_edited_retention(config):
    settings = load_settings()
    save_settings(settings)
    assert "log_retention_days" not in json.loads(config.xdg.read_text())
    edited = {**json.loads(config.xdg.read_text()), "log_retention_days": 30}
    config.xdg.write_text(json.dumps(edited))
    save_settings(settings.with_hide_sessions_on_exit(True))
    assert read_log_retention_days() == 30
    assert load_settings().hide_sessions_on_exit


def test_appending_gets_the_lock_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(log_files, "LOG_LOCK_WAIT_SECONDS", 0)
    with patch.object(log_files, "_unlock", wraps=log_files._unlock) as unlock:
        append_log_line(tmp_path / "claude.jsonl", "one")
        append_log_line(tmp_path / "claude.jsonl", "two")
    assert unlock.call_count == 2
    assert lines(tmp_path / "claude.jsonl") == ["one", "two"]


def test_unreadable_settings_skip_the_cleanup():
    with (
        patch.object(log_files, "read_log_retention_days", return_value=None),
        patch.object(log_files, "clean_logs") as clean,
    ):
        LogCleanup()._run()
    clean.assert_not_called()


def test_cleanup_runs_at_start_then_hourly_and_never_twice_at_once():
    started, release = threading.Semaphore(0), threading.Event()

    def slow_clean(_days):
        started.release()
        release.wait(5)

    cleanup = LogCleanup()
    with (
        patch.object(log_files, "read_log_retention_days", return_value=7),
        patch.object(log_files, "clean_logs", side_effect=slow_clean) as clean,
    ):
        cleanup.run_if_due(100)
        assert started.acquire(timeout=5)
        cleanup.run_if_due(100 + 3600)
        assert clean.call_count == 1
        release.set()
        cleanup.thread.join(5)
        cleanup.run_if_due(100 + 3599)
        assert clean.call_count == 1
        cleanup.run_if_due(100 + 3600)
        cleanup.thread.join(5)
        assert clean.call_count == 2


def test_daemon_runs_the_cleanup_from_its_loop():
    from sidepulse.daemon_runtime import DaemonRuntime

    class Reached(Exception):
        pass

    # Stop there, before the rest of the loop reads real devices and settings.
    runtime = SimpleNamespace(app_updates=None, log_cleanup=Mock())
    runtime.log_cleanup.run_if_due.side_effect = Reached
    with pytest.raises(Reached):
        DaemonRuntime.poll(runtime)


def test_folder_known_only_to_the_hooks_is_included_but_a_custom_one_is_not(tmp_path):
    shell_state = tmp_path / "xdg" / "sidepulse" / "agent-monitor"
    paths = {"claude": shell_state / "claude.jsonl", "codex": tmp_path / "mine" / "codex.jsonl"}

    def detect(provider):
        if provider in paths:
            return paths[provider]
        raise ValueError("unreadable config")

    with (
        patch.object(log_files, "detect_log_path", side_effect=detect),
        patch.object(log_files, "candidate_state_dirs", return_value=(tmp_path / "default",)),
    ):
        assert log_directories() == (tmp_path / "default", shell_state)


def test_history_still_reads_after_cleanup(tmp_path):
    name = "status-history.jsonl"
    path = write(tmp_path / name, row(name, 9, agent_status="idle"), row(name, 1, agent_status="working"))
    clean_logs(7, (tmp_path,))
    assert [record["agent_status"] for record in read_status_history_records(path)] == ["working"]
