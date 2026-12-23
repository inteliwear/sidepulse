"""Synthetic Codex reviewer regressions adapted from @caubert's PR #58.

Source: https://github.com/inteliwear/sidepulse/pull/58
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sidepulse.codex_hook import TURN_CONTEXT_READ_LIMIT, normalize_payload
from sidepulse.collector import AgentMonitor, LiveAgentMonitor, SourceSpec
from sidepulse.hook import format_hook_payload, hook_log_main
from sidepulse.models import AgentMode
from sidepulse.program_adapter import hook_report
from sidepulse.program_status import ProgramState
from sidepulse.providers import parse_log_line


class CodexApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        isolated = patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_DATA_HOME": str(self.root / "data"), "SIDEPULSE_DISABLE_EVENT_SOCKET": "1",
        })
        isolated.start()
        self.addCleanup(isolated.stop)
        self.transcript = self.root / "rollout.jsonl"
        self.payload = {
            "hook_event_name": "PermissionRequest",
            "session_id": "approval-session",
            "turn_id": "approval-turn",
            "tool_name": "mcp__idea__execute_terminal_command",
            "tool_input": {"command": "git fetch upstream"},
            "transcript_path": str(self.transcript),
        }

    def context(self, reviewer, turn="approval-turn"):
        return {"type": "turn_context", "payload": {
            "turn_id": turn, "approvals_reviewer": reviewer,
        }}

    def write_contexts(self, *contexts):
        header = {"type": "session_meta", "payload": {"id": "approval-session"}}
        self.transcript.write_text("\n".join(json.dumps(c) for c in (header, *contexts)) + "\n")

    def test_only_matching_turn_metadata_identifies_automatic_review(self):
        self.write_contexts(self.context("auto_review"), self.context("user", "other-turn"))
        for tool in ("Bash", "apply_patch", "mcp__idea__execute_terminal_command"):
            with self.subTest(tool=tool):
                normalized = normalize_payload(self.payload | {"tool_name": tool})
                self.assertEqual(normalized["sidepulse_approvals_reviewer"], "auto_review")
                self.assertEqual(normalized["tool_input"], self.payload["tool_input"])
        self.assertNotIn("sidepulse_approvals_reviewer", self.payload)

    def test_latest_context_does_not_reuse_an_older_automatic_reviewer(self):
        for reviewer in ("user", None, "future-reviewer", {}, []):
            with self.subTest(reviewer=reviewer):
                self.write_contexts(self.context("auto_review"), self.context(reviewer))
                normalized = normalize_payload(self.payload)
                self.assertNotEqual(normalized.get("sidepulse_approvals_reviewer"), "auto_review")

    def test_app_and_computer_use_approvals_keep_manual_behavior(self):
        self.write_contexts(self.context("auto_review"))
        for tool in ("mcp__codex_apps__github_create_pull_request", "mcp__cua_repl__js", "unknown", None):
            with self.subTest(tool=tool):
                normalized = normalize_payload(self.payload | {"tool_name": tool})
                self.assertNotIn("sidepulse_approvals_reviewer", normalized)
                line = {"logged_at": datetime.now(timezone.utc).isoformat(), "event": normalized}
                record = parse_log_line("codex", json.dumps(line))
                monitor = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
                monitor.ingest_record(record)
                self.assertEqual(monitor.snapshot().aggregate.mode, AgentMode.WAITING_FOR_INPUT)

    def test_missing_changed_or_malformed_metadata_is_conservative(self):
        texts = (
            "not-json\n", "[]\n", '{"type":"turn_context","payload":[]}\n',
            json.dumps(self.context("auto_review", "other-turn")) + "\n",
        )
        for text in texts:
            with self.subTest(text=text):
                self.transcript.write_text(text)
                self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))
        self.transcript.unlink()
        self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))
        self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(
            self.payload | {"transcript_path": "bad\0path"}))

    def test_partial_or_corrupt_new_context_does_not_reuse_old_automatic_setting(self):
        for newer in ('{"type":"turn_context","payload":', 'not-json "turn_context"\n'):
            with self.subTest(newer=newer):
                self.write_contexts(self.context("auto_review"))
                with self.transcript.open("a") as handle:
                    handle.write(newer)
                self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))

    def test_malformed_newer_context_does_not_reuse_an_old_reviewer(self):
        for payload in ([], {}, {"approvals_reviewer": "user"}, {"turn_id": None}):
            with self.subTest(payload=payload):
                self.write_contexts(self.context("auto_review"),
                                    {"type": "turn_context", "payload": payload})
                self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))

    def test_read_is_bounded_and_does_not_open_special_files(self):
        # A context outside the bounded tail cannot silently hide an approval.
        self.write_contexts(self.context("auto_review"))
        with self.transcript.open("a") as handle:
            handle.write("x" * (TURN_CONTEXT_READ_LIMIT + 1) + "\n")
        self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))
        self.transcript.unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.transcript)
            self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))
            self.transcript.unlink()
        self.transcript.mkdir()
        self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))

    def test_long_turn_still_finds_reviewer_metadata(self):
        self.write_contexts(self.context("auto_review"), {
            "type": "response_item", "payload": {"content": "x" * (1536 * 1024)},
        })
        self.assertEqual(normalize_payload(self.payload)["sidepulse_approvals_reviewer"], "auto_review")

    def test_non_permission_events_do_not_read_the_transcript(self):
        for event in ("PreToolUse", "PostToolUse", "Stop"):
            with self.subTest(event=event), patch("sidepulse.codex_hook.os.open") as opened:
                normalize_payload(self.payload | {"hook_event_name": event})
                opened.assert_not_called()

    def lines(self, reviewer):
        self.write_contexts(self.context(reviewer))
        common = self.payload | {"hook_event_name": "PreToolUse"}
        unrelated = common | {"tool_name": "Bash", "tool_input": {"command": "git status"}}
        # The first call is cancelled without a PostToolUse event. A later call
        # runs normally; no new user prompt resets the session in between.
        return [format_hook_payload("codex", json.dumps(p), include_origin=False) for p in (
            common,
            self.payload,
            unrelated,
            unrelated | {"hook_event_name": "PostToolUse", "tool_response": "clean"},
        )]

    def test_cancelled_automatic_review_does_not_leave_live_or_file_monitor_asking(self):
        lines = self.lines("auto_review")
        live = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
        for line in lines:
            live.ingest_record(parse_log_line("codex", json.dumps(line)))
        self.assertEqual(live.snapshot().aggregate.mode, AgentMode.WORKING)
        self.assertEqual(live.pending_permissions_by_key, {})
        log = self.root / "codex.jsonl"
        log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        replay = AgentMonitor(sources=(SourceSpec("codex", log),))
        self.assertEqual(replay.snapshot().aggregate.mode, AgentMode.WORKING)

    def test_manual_review_stays_asking_during_unrelated_parallel_tools(self):
        lines = self.lines("user")
        live = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
        for line in lines:
            live.ingest_record(parse_log_line("codex", json.dumps(line)))
        self.assertEqual(live.snapshot().aggregate.mode, AgentMode.WAITING_FOR_INPUT)
        self.assertTrue(live.pending_permissions_by_key)
        log = self.root / "codex.jsonl"
        log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        replay = AgentMonitor(sources=(SourceSpec("codex", log),))
        self.assertEqual(replay.snapshot().aggregate.mode, AgentMode.WAITING_FOR_INPUT)

    def test_automatic_review_does_not_clear_another_pending_manual_approval(self):
        self.write_contexts(self.context("auto_review"))
        manual = self.payload | {
            "tool_name": "mcp__codex_apps__github_create_pull_request",
            "tool_input": {"repository_full_name": "example/demo", "head": "feature", "base": "main"},
        }
        live = LiveAgentMonitor(sources=(), recovery_sources=(), latest_state_path=None)
        for payload in (manual, self.payload, self.payload | {"hook_event_name": "PostToolUse"}):
            line = format_hook_payload("codex", json.dumps(payload), include_origin=False)
            live.ingest_record(parse_log_line("codex", json.dumps(line)))
        self.assertEqual(live.snapshot().aggregate.mode, AgentMode.WAITING_FOR_INPUT)
        self.assertEqual(len(live.pending_permissions_by_key["codex:session:approval-session"]), 1)
        # Argument ordering must not prevent the matching completion clearing Ask.
        finished = manual | {"hook_event_name": "PostToolUse", "tool_input": {
            "base": "main", "head": "feature", "repository_full_name": "example/demo",
        }}
        line = format_hook_payload("codex", json.dumps(finished), include_origin=False)
        live.ingest_record(parse_log_line("codex", json.dumps(line)))
        self.assertEqual(live.snapshot().aggregate.mode, AgentMode.WORKING)
        self.assertEqual(live.pending_permissions_by_key, {})

    def test_hook_remains_silent_and_delivers_annotated_event_without_transcript_content(self):
        self.write_contexts({"type": "response_item", "payload": {"content": "synthetic prompt sentinel"}},
                            self.context("auto_review"))
        captured = io.StringIO()
        env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
               "XDG_CONFIG_HOME": str(self.root / "config"), "SIDEPULSE_DISABLE_EVENT_SOCKET": "0"}
        log = self.root / "codex.jsonl"
        with patch.dict(os.environ, env), patch.object(sys, "stdin", io.StringIO(json.dumps(self.payload))), \
                patch("sidepulse.program_transport.submit_status") as sent, redirect_stdout(captured):
            result = hook_log_main("codex", log)
        self.assertEqual(result, 0)
        self.assertEqual(captured.getvalue(), "")
        line = json.loads(log.read_text())
        self.assertEqual(line["event"]["sidepulse_approvals_reviewer"], "auto_review")
        self.assertNotIn("synthetic prompt sentinel", log.read_text())
        report = sent.call_args.args[0]
        self.assertEqual(report["status"]["state"], "working")
        self.assertNotIn("id", report["status"])
        self.assertNotIn("synthetic prompt sentinel", json.dumps(report))
        self.assertNotIn("transcript_path", json.dumps(report))


    def test_session_identity_must_match_before_using_turn_metadata(self):
        for session in ({"id": "other-session"}, {},
                        {"id": "approval-session", "session_id": "other-session"}):
            with self.subTest(session=session):
                self.write_contexts(self.context("auto_review"))
                rows = self.transcript.read_text().splitlines()
                rows[0] = json.dumps({"type": "session_meta", "payload": session})
                self.transcript.write_text("\n".join(rows) + "\n")
                self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload))
        self.write_contexts(self.context("auto_review"))
        for change in ({"session_id": None}, {"turn_id": None},
                       {"transcript_path": "relative.jsonl"}):
            with self.subTest(change=change):
                self.assertNotIn("sidepulse_approvals_reviewer", normalize_payload(self.payload | change))

    def test_unverified_incoming_marker_cannot_hide_a_manual_prompt(self):
        self.write_contexts(self.context("user"))
        normalized = normalize_payload(self.payload | {"sidepulse_approvals_reviewer": "auto_review"})
        self.assertEqual(normalized.get("sidepulse_approvals_reviewer"), "user")
        self.transcript.unlink()
        normalized = normalize_payload(self.payload | {"sidepulse_approvals_reviewer": "auto_review"})
        self.assertNotIn("sidepulse_approvals_reviewer", normalized)

    def stores(self):
        sender = ProgramState(publisher="00000000-0000-4000-8000-000000000001")
        receiver = ProgramState(publisher="00000000-0000-4000-8000-000000000002")
        self.addCleanup(sender.close)
        self.addCleanup(receiver.close)
        return sender, receiver

    def deliver(self, sender, receiver, payload):
        line = format_hook_payload("codex", json.dumps(payload), include_origin=False)
        report = hook_report("codex", line)
        if report is not None:
            sender.submit(report)
        for _, update in sender.pending_events("receiver"):
            receiver.receive_update("desktop", update)
        return report

    def test_automatic_review_is_working_in_current_daemon_and_forwarded_view(self):
        sender, receiver = self.stores()
        self.write_contexts(self.context("auto_review"))
        report = self.deliver(sender, receiver, self.payload)
        self.assertEqual(report["status"]["state"], "working")
        self.assertNotIn("id", report["status"])
        self.assertEqual(sender.statuses()[0].mode, AgentMode.WORKING)
        self.assertEqual(receiver.statuses()[0].mode, AgentMode.WORKING)
        # Cancellation may omit a completion hook. A subsequent tool still works.
        self.deliver(sender, receiver, self.payload | {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": "git status"}, "tool_response": "clean",
        })
        self.assertEqual(sender.statuses()[0].mode, AgentMode.WORKING)
        self.assertEqual(receiver.statuses()[0].mode, AgentMode.WORKING)

    def test_automatic_shell_review_never_registers_a_pending_runtime_decision(self):
        sender, receiver = self.stores()
        self.write_contexts(self.context("auto_review"))
        shell = self.payload | {"tool_name": "Bash"}
        self.deliver(sender, receiver, shell | {
            "hook_event_name": "PreToolUse", "tool_use_id": "shell-call",
        })
        report = self.deliver(sender, receiver, shell)
        self.assertIn("_codex_command", report)
        self.assertNotIn("id", report["status"])
        self.assertEqual(sender.statuses()[0].mode, AgentMode.WORKING)
        self.assertEqual(receiver.statuses()[0].mode, AgentMode.WORKING)
        self.assertFalse(any("_codex_approval" in row for row in sender._sessions.values()))
        for _, update in sender.pending_events("receiver"):
            self.assertNotIn("_codex_command", update)

    def test_wrapped_manual_shell_review_tracks_the_matching_invocation(self):
        sender, receiver = self.stores()
        self.write_contexts(self.context("user"))
        shell = self.payload | {"tool_name": "Bash"}
        self.deliver(sender, receiver, shell | {
            "hook_event_name": "PreToolUse", "tool_use_id": "shell-call",
        })
        self.deliver(sender, receiver, shell)
        self.assertEqual(sender.statuses()[0].mode, AgentMode.WAITING_FOR_INPUT)
        self.assertEqual(receiver.statuses()[0].mode, AgentMode.WAITING_FOR_INPUT)
        row, = sender._sessions.values()
        self.assertEqual(row["_codex_approval"], ("approval-session", "approval-turn", "shell-call"))
        for _, update in sender.pending_events("receiver"):
            self.assertNotIn("_codex_approval", update)
            self.assertNotIn("_codex_command", update)

    def test_manual_unknown_and_app_approvals_remain_visible_in_daemon_and_forwarding(self):
        for reviewer, tool in (("user", "Bash"), (None, "Bash"),
                               ("auto_review", "mcp__codex_apps__example_action"),
                               ("auto_review", "mcp__cua_repl__js")):
            with self.subTest(reviewer=reviewer, tool=tool):
                sender, receiver = self.stores()
                self.write_contexts(self.context(reviewer))
                payload = self.payload | {"tool_name": tool}
                report = self.deliver(sender, receiver, payload)
                self.assertEqual(report["status"]["kind"], "permission")
                for store in (sender, receiver):
                    self.assertEqual(store.statuses()[0].mode, AgentMode.WAITING_FOR_INPUT)
                self.deliver(sender, receiver, payload | {"hook_event_name": "PostToolUse"})
                for store in (sender, receiver):
                    self.assertEqual(store.statuses()[0].mode, AgentMode.WORKING)

    def test_automatic_review_does_not_replace_a_pending_human_wait_in_daemon(self):
        for kind in ("manual", "blocking-question", "async-question"):
            with self.subTest(kind=kind):
                sender, receiver = self.stores()
                self.write_contexts(self.context("auto_review"))
                if kind == "manual":
                    pending = self.payload | {"tool_name": "mcp__codex_apps__example_action"}
                else:
                    tool = "request_user_input_async" if kind == "async-question" else "request_user_input"
                    pending = self.payload | {"hook_event_name": "PreToolUse", "tool_name": tool,
                                              "tool_input": {"questions": [{"title": "Choose a color"}]}}
                self.deliver(sender, receiver, pending)
                if kind == "async-question":
                    self.deliver(sender, receiver, pending | {"hook_event_name": "PostToolUse",
                                                             "tool_response": {"accepted": True}})
                before = sender.pending_events("receiver")
                self.deliver(sender, receiver, self.payload)
                self.assertEqual(sender.pending_events("receiver"), before)
                for store in (sender, receiver):
                    self.assertEqual(store.statuses()[0].mode, AgentMode.WAITING_FOR_INPUT)
                finished = pending | {"hook_event_name": "PostToolUse", "tool_response": {"answers": {"color": "blue"}}}
                if kind == "async-question":
                    finished = self.payload | {"hook_event_name": "UserPromptSubmit", "prompt": "blue"}
                self.deliver(sender, receiver, finished)
                for store in (sender, receiver):
                    self.assertEqual(store.statuses()[0].mode, AgentMode.WORKING)

    def test_auto_review_in_another_session_cannot_hide_a_real_question(self):
        sender, receiver = self.stores()
        self.write_contexts(self.context("auto_review"))
        self.deliver(sender, receiver, self.payload | {
            "hook_event_name": "PreToolUse", "tool_name": "request_user_input_async",
        })
        self.deliver(sender, receiver, self.payload | {"session_id": "other-session"})
        for store in (sender, receiver):
            modes = {row.session_id: row.mode for row in store.statuses()}
            self.assertEqual(modes["approval-session"], AgentMode.WAITING_FOR_INPUT)
            # The other session cannot borrow this transcript's reviewer metadata.
            self.assertEqual(modes["other-session"], AgentMode.WAITING_FOR_INPUT)


if __name__ == "__main__":
    unittest.main()
