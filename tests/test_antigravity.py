import io
import json
import sys
import subprocess

import pytest

from sidepulse.antigravity_hook import normalize_payload
from sidepulse.hook import hook_log_main
from sidepulse.install import configure_antigravity_hooks
from sidepulse.program_status import ProgramState
from sidepulse.program_transport import ProgramServer
from sidepulse.session_actions import session_resume_command
from sidepulse.providers import antigravity_config_path, detect_antigravity_config, detect_log_path


def test_refresh_and_uninstall_preserve_custom_hooks(tmp_path):
    config = antigravity_config_path(tmp_path)
    log = tmp_path / "log path" / "events"
    assert configure_antigravity_hooks(log, config, dry_run=True).changed
    assert not config.exists()
    assert not log.exists()
    config.parent.mkdir(parents=True)
    custom = {"type": "command", "command": "./format"}
    original = {
        "formatter": {"Stop": [custom]},
        "sidepulse": {"Stop": [custom], "enabled": False,
                      "PreToolUse": [{"matcher": "view_file", "hooks": [custom]}]},
    }
    config.write_text(json.dumps(original))
    assert configure_antigravity_hooks(log, config).changed
    assert not configure_antigravity_hooks(log, config).changed
    assert detect_log_path("antigravity", tmp_path) == log
    detected = detect_antigravity_config(tmp_path)
    assert not detected.hooks_enabled
    assert set(detected.hook_events) == {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}
    assert configure_antigravity_hooks(log, config, uninstall=True).changed
    assert json.loads(config.read_text()) == original
    assert not configure_antigravity_hooks(log, config, uninstall=True).changed


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SIDEPULSE_DISABLE_EVENT_SOCKET", raising=False)
    state = ProgramState(publisher="test-sidepulse")
    server = ProgramServer(state)
    server.start()
    try:
        yield state
    finally:
        server.stop()
        state.close()


def test_installed_commands_report_native_lifecycle(tmp_path, daemon):
    config = antigravity_config_path(tmp_path)
    log = tmp_path / "events with spaces"
    configure_antigravity_hooks(log, config)
    assert detect_antigravity_config(tmp_path).hooks_enabled
    group = json.loads(config.read_text())["sidepulse"]
    base = {"conversationId": "session-1", "workspacePaths": ["/work/example"],
            "transcriptPath": r"C:\Users\a\.gemini\antigravity-cli\brain\session-1\log"}
    for event, extra, state in [
        ("SessionStart", {}, "idle"),
        ("PreInvocation", {"lastUserInput": "Update documentation"}, "working"),
        ("PreToolUse", {"toolCall": {"name": "view_file"}}, "working"),
        ("PostToolUse", {"toolCall": {"name": "view_file"}, "error": "File missing"}, "error"),
        ("PreToolUse", {"toolCall": {"name": "ask_question", "args": {
            "questions": [{"question": "Which project?"}]}}}, "blocked"),
        ("PostToolUse", {"toolCall": {"name": "ask_question"}}, "working"),
        ("PreToolUse", {"toolCall": {"name": "ask_permission"}}, "blocked"),
        ("Stop", {"terminationReason": "model_stop", "fullyIdle": False}, "working"),
        ("Stop", {"terminationReason": "error", "error": "Connection lost"}, "error"),
        ("Stop", {"terminationReason": "model_stop", "fullyIdle": True}, "done"),
    ]:
        entry = group[event][0]
        handler = entry["hooks"][0] if event.endswith("ToolUse") else entry
        result = subprocess.run(handler["command"], shell=True, capture_output=True,
                                text=True, input=json.dumps({**base, **extra}), timeout=10, check=True)
        assert json.loads(result.stdout) == ({"decision": "allow"} if event == "PreToolUse" else {})
        (status,) = daemon.statuses()
        assert status.provider == "antigravity"
        assert session_resume_command(status) == "cd /work/example && agy --conversation session-1"
        _, report = daemon.pending_events("test-device")[-1]
        assert report["status"]["state"] == state
        assert report["context"]["session_id"] == "session-1"
        assert report["context"]["origin"] == "Antigravity CLI"
        assert report["context"]["cwd"] == "/work/example"
        if event == "PreInvocation":
            assert report["context"]["title"] == "Update documentation"
        if state == "blocked":
            if extra["toolCall"]["name"] == "ask_question":
                assert report["status"]["msg"] == "Which project?"
                assert report["status"]["kind"] == "question"
            else:
                assert report["status"]["kind"] == "permission"


@pytest.mark.parametrize(("directory", "label"), [("antigravity", "Antigravity App"),
                                                  ("antigravity-ide", "Antigravity IDE")])
def test_desktop_origins(directory, label):
    raw = {"conversationId": "session", "transcriptPath": f"/a/{directory}/brain/session/log"}
    assert normalize_payload("Stop", raw)["agent_origin"] == label
    assert normalize_payload("Stop", {}) is None


def test_invalid_input_leaves_the_permission_decision_with_antigravity(tmp_path, monkeypatch, capsys):
    log = tmp_path / "events"
    monkeypatch.setattr(sys, "stdin", io.StringIO("invalid json"))
    assert hook_log_main("antigravity", log, event="PreToolUse") == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}
    assert not log.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS application bundle")
def test_chat_opener_has_a_named_stable_bundle_and_private_launch(tmp_path, monkeypatch):
    import plistlib
    from sidepulse import antigravity_opener as opener

    app = opener.install_opener(tmp_path)
    signature = app / "Contents/_CodeSignature/CodeResources"
    stamp = signature.stat().st_mtime_ns
    assert opener.install_opener(tmp_path) == app
    assert signature.stat().st_mtime_ns == stamp
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert (app / "Contents/Resources" / info["CFBundleIconFile"]).read_bytes() == opener.ICON.read_bytes()
    assert "CFBundleIconName" not in info
    assert info["CFBundleDisplayName"] == "SidePulse Chat Opener"
    assert info["CFBundleIdentifier"] == "io.sidepulse.chat-opener"
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(app)], check=True)
    monkeypatch.setattr(opener, "install_opener", lambda: app)
    assert opener.run_antigravity_helper("check") in {"missing", "granted"}


def test_keyboard_search_uses_current_title_and_detects_duplicates(tmp_path):
    import sqlite3
    from sidepulse.antigravity_opener import conversation_search_title

    path = tmp_path / "summaries.db"
    assert conversation_search_title("one", path) == ("", "")
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id, title)")
        db.execute("INSERT INTO conversation_summaries VALUES ('one', 'Café 🪴')")
        db.commit()
        assert conversation_search_title("one", path) == ("Café 🪴", "")
        db.execute("INSERT INTO conversation_summaries VALUES ('two', 'Café 🪴')")
        db.commit()
        assert conversation_search_title("one", path) == ("Café 🪴", "duplicate")
        db.execute("UPDATE conversation_summaries SET title = 'Renamed' WHERE conversation_id = 'one'")
        db.commit()
        assert conversation_search_title("one", path) == ("Renamed", "")
        assert conversation_search_title("absent", path) == ("", "")


def test_open_antigravity_script_switches_via_sidebar_selected_row_and_return_retry():
    import shutil
    from sidepulse import antigravity_opener as opener

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available for JS harness")

    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const source = fs.readFileSync(process.argv[1], "utf8");

function runScenario(setup) {
    let now = 1000;
    const pressed = [];
    const keys = [];
    const state = setup({
        recordPress: (el) => pressed.push(el),
        recordKey: (ev) => keys.push(ev),
    });

    const wrapList = (arr) => ({ count: arr.length, objectAtIndex: (i) => arr[i] });
    const wrapStr = (s) => ({
        __raw: s,
        dataUsingEncoding: () => ({ bytes: s }),
    });

    const $ = Object.assign((v) => wrapStr(v), {
        kCFBooleanTrue: true,
        kCGEventFlagMaskCommand: 0x100000,
        NSUTF16LittleEndianStringEncoding: 10,
        NSApplicationActivateIgnoringOtherApps: 2,
        AXUIElementCreateApplication: () => state.app,
        AXUIElementSetAttributeValue: () => 0,
        AXUIElementCopyAttributeValue: (el, nameObj, ref) => {
            const name = nameObj.__raw;
            if (!el || !(name in el.attrs)) return -25212;
            const val = typeof el.attrs[name] === "function" ? el.attrs[name]() : el.attrs[name];
            if (val === undefined || val === null) return -25212;
            ref[0] = Array.isArray(val) ? wrapList(val) : val;
            return 0;
        },
        AXUIElementPerformAction: (el, actionObj) => {
            if (actionObj.__raw !== "AXPress") return -1;
            pressed.push(el);
            return el.onPress ? el.onPress() : 0;
        },
        CFEqual: (a, b) => a === b,
        CGEventCreateKeyboardEvent: (_src, code, down) => ({ code, down, flags: 0, text: "" }),
        CGEventSetFlags: (ev, flags) => { ev.flags = flags; },
        CGEventKeyboardSetUnicodeString: (ev, _len, bytes) => { ev.text = bytes; },
        CGEventPostToPid: (_pid, ev) => {
            if (!ev.down) return;
            keys.push(ev);
            if (state.onKey) state.onKey(ev);
        },
    });

    const ctx = {
        ObjC: {
            import: () => {},
            bindFunction: () => {},
            castRefToObject: (v) => v,
            unwrap: (v) => (v && typeof v === "object" && "__raw" in v ? v.__raw : v),
            deepUnwrap: (v) => v,
        },
        $: $,
        Ref: () => [null],
        delay: (sec) => {
            now += Math.round(sec * 1000);
            if (state.onTick) state.onTick(now);
        },
        Date: { now: () => now },
    };

    vm.runInNewContext(source, ctx, { filename: process.argv[1] });
    const processObj = {
        processIdentifier: 42,
        active: true,
        activateWithOptions: () => {},
    };
    const result = ctx.searchConversation(
        processObj,
        state.sessionId,
        state.title,
        Boolean(state.duplicate),
    );
    return { result, pressed, keys };
}

const SID = "11111111-2222-3333-4444-555555555555";
const urlObj = (path) => ({ host: "127.0.0.1", path });

// 1. Direct sidebar AXPress succeeds without opening Cmd+K.
{
    let currentPath = "/c/other";
    const webArea = { attrs: { AXRole: "AXWebArea", AXURL: () => urlObj(currentPath), AXChildren: [] } };
    const sidebarLink = {
        attrs: { AXRole: "AXLink", AXURL: urlObj("/c/" + SID), AXDescription: "My Chat", AXChildren: [] },
        onPress: () => { currentPath = "/c/" + SID; return 0; },
    };
    const win = { attrs: { AXRole: "AXWindow", AXChildren: [webArea, sidebarLink] } };
    const app = { attrs: { AXFocusedWindow: win } };

    const { result, pressed, keys } = runScenario(() => ({ app, sessionId: SID, title: "My Chat" }));
    assert.strictEqual(result, "");
    assert.strictEqual(pressed.length, 1);
    assert.strictEqual(pressed[0], sidebarLink);
    assert.strictEqual(keys.length, 0);
}

// 2. Cmd+K matches AXSelected row outside AXFocusedUIElement via child AXStaticText,
//    skips combobox subtree, and retries Return past FastPick's stale-results suppression.
{
    let currentPath = "/c/other";
    let searchOpen = false;
    let typed = "";
    let returns = 0;
    let resultsLoaded = false;

    const webArea = { attrs: { AXRole: "AXWebArea", AXURL: () => urlObj(currentPath), AXChildren: [] } };
    const comboText = {
        attrs: { AXRole: "AXStaticText", AXSelected: true, AXValue: () => typed, AXChildren: [] },
    };
    const combo = {
        attrs: {
            AXRole: "AXComboBox",
            AXPlaceholderValue: "Search for conversations",
            AXValue: () => typed,
            AXChildren: [comboText],
        },
    };
    const resultText = {
        attrs: { AXRole: "AXStaticText", AXTitle: "Fix chat switch\n2m ago", AXChildren: [] },
    };
    const resultRow = {
        attrs: { AXRole: "AXGroup", AXSelected: true, AXChildren: [resultText] },
    };
    const win = {
        attrs: {
            AXRole: "AXWindow",
            AXChildren: () => {
                const list = [webArea];
                if (searchOpen) list.push(combo);
                if (searchOpen && resultsLoaded) list.push(resultRow);
                return list;
            },
        },
    };
    const app = { attrs: { AXFocusedWindow: win, AXFocusedUIElement: () => (searchOpen ? combo : webArea) } };

    const { result, keys } = runScenario(() => ({
        app,
        sessionId: SID,
        title: "Fix chat switch",
        onKey: (ev) => {
            if (ev.code === 40 && ev.flags === 0x100000) searchOpen = true;
            else if (ev.text) typed = ev.text;
            else if (ev.code === 36) {
                returns += 1;
                if (returns >= 3) currentPath = "/c/" + SID;
            }
        },
        onTick: (now) => {
            if (typed === "Fix chat switch" && now >= 1400) resultsLoaded = true;
        },
    }));
    assert.strictEqual(result, "");
    assert.strictEqual(returns, 3);
    assert.strictEqual(keys.filter((k) => k.code === 36).length, 3);
}

// 3. Combobox child AXStaticText alone never false-matches when no result row exists.
{
    let searchOpen = false;
    let typed = "";
    const webArea = { attrs: { AXRole: "AXWebArea", AXURL: urlObj("/c/other"), AXChildren: [] } };
    const comboText = {
        attrs: { AXRole: "AXStaticText", AXSelected: true, AXValue: () => typed, AXChildren: [] },
    };
    const combo = {
        attrs: {
            AXRole: "AXComboBox",
            AXPlaceholderValue: "Search for conversations",
            AXValue: () => typed,
            AXChildren: [comboText],
        },
    };
    const win = { attrs: { AXRole: "AXWindow", AXChildren: () => (searchOpen ? [webArea, combo] : [webArea]) } };
    const app = { attrs: { AXFocusedWindow: win, AXFocusedUIElement: () => (searchOpen ? combo : webArea) } };

    const { result, keys } = runScenario(() => ({
        app,
        sessionId: SID,
        title: "Missing chat",
        onKey: (ev) => {
            if (ev.code === 40 && ev.flags === 0x100000) searchOpen = true;
            else if (ev.text) typed = ev.text;
        },
    }));
    assert.strictEqual(result, "Choose the matching chat in Antigravity\u2019s open search.");
    assert.strictEqual(keys.filter((k) => k.code === 36).length, 0);
}

// 4. Direct AXLink inside search results navigates even when duplicate is true.
{
    let currentPath = "/c/other";
    let searchOpen = false;
    let typed = "";
    const webArea = { attrs: { AXRole: "AXWebArea", AXURL: () => urlObj(currentPath), AXChildren: [] } };
    const combo = {
        attrs: {
            AXRole: "AXComboBox",
            AXPlaceholderValue: "Search for conversations",
            AXValue: () => typed,
            AXChildren: [],
        },
    };
    const searchLink = {
        attrs: { AXRole: "AXLink", AXURL: urlObj("/c/" + SID), AXTitle: "Dup title", AXChildren: [] },
        onPress: () => { currentPath = "/c/" + SID; return 0; },
    };
    const win = {
        attrs: {
            AXRole: "AXWindow",
            AXChildren: () => {
                const list = [webArea];
                if (searchOpen) list.push(combo);
                if (typed === "Dup title") list.push(searchLink);
                return list;
            },
        },
    };
    const app = { attrs: { AXFocusedWindow: win, AXFocusedUIElement: () => (searchOpen ? combo : webArea) } };

    const { result, pressed, keys } = runScenario(() => ({
        app,
        sessionId: SID,
        title: "Dup title",
        duplicate: true,
        onKey: (ev) => {
            if (ev.code === 40 && ev.flags === 0x100000) searchOpen = true;
            else if (ev.text) typed = ev.text;
        },
    }));
    assert.strictEqual(result, "");
    assert.strictEqual(pressed.length, 1);
    assert.strictEqual(pressed[0], searchLink);
    assert.strictEqual(keys.filter((k) => k.code === 36).length, 0);
}

// 5. Return retry stops immediately if search loses focus or value changes.
{
    let searchOpen = false;
    let typed = "";
    let returns = 0;
    let focusLost = false;
    const webArea = { attrs: { AXRole: "AXWebArea", AXURL: urlObj("/c/other"), AXChildren: [] } };
    const combo = {
        attrs: {
            AXRole: "AXComboBox",
            AXPlaceholderValue: "Search for conversations",
            AXValue: () => typed,
            AXChildren: [],
        },
    };
    const resultRow = {
        attrs: { AXRole: "AXGroup", AXSelected: true, AXDescription: "Focus chat", AXChildren: [] },
    };
    const win = {
        attrs: {
            AXRole: "AXWindow",
            AXChildren: () => (searchOpen ? [webArea, combo, resultRow] : [webArea]),
        },
    };
    const app = {
        attrs: {
            AXFocusedWindow: win,
            AXFocusedUIElement: () => (searchOpen && !focusLost ? combo : webArea),
        },
    };

    const { result, keys } = runScenario(() => ({
        app,
        sessionId: SID,
        title: "Focus chat",
        onKey: (ev) => {
            if (ev.code === 40 && ev.flags === 0x100000) searchOpen = true;
            else if (ev.text) typed = ev.text;
            else if (ev.code === 36) {
                returns += 1;
                focusLost = true;
            }
        },
    }));
    assert.strictEqual(result, "Antigravity did not open the selected chat.");
    assert.strictEqual(returns, 1);
    assert.strictEqual(keys.filter((k) => k.code === 36).length, 1);
}
"""
    subprocess.run([node, "-e", harness, str(opener.SCRIPT)], check=True, timeout=15)
