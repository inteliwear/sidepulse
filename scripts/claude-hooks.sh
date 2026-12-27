#!/bin/bash
# Report Claude Code sessions to SidePulse from a machine where SidePulse is
# not installed, such as a Claude Code cloud environment. Put this in the
# environment's setup script, with the code that `sidepulse link` prints:
#
#   curl -fsSL https://raw.githubusercontent.com/inteliwear/sidepulse/main/scripts/claude-hooks.sh | bash -s -- LINK_CODE
#
# The environment must be allowed to reach bridge.sidepulse.io.
#
# It installs one standard-library Python script and Claude Code hooks that run
# it. A failed setup script stops a cloud session from starting, so this always
# exits 0 and only prints what went wrong.

CODE=${1:-${SIDEPULSE_LINK_CODE:-}}
BASE=${SIDEPULSE_RAW_BASE:-https://raw.githubusercontent.com/inteliwear/sidepulse/main}
DIR=${SIDEPULSE_HOOK_DIR:-"$HOME/.claude/sidepulse"}
SETTINGS=${CLAUDE_CONFIG_DIR:-"$HOME/.claude"}/settings.json

fail() {
    printf 'sidepulse: %s; Claude Code sessions will not be reported.\n' "$1" >&2
    exit 0
}

command -v python3 >/dev/null 2>&1 || fail 'python3 is not installed'
umask 077
mkdir -p "$DIR" || fail "cannot create $DIR"
curl -fsSL "$BASE/plugins/sidepulse/scripts/report.py" -o "$DIR/report.py.new" \
    || fail 'could not download the reporter'
mv "$DIR/report.py.new" "$DIR/report.py" || fail "cannot write $DIR/report.py"

if [ -n "$CODE" ]; then
    printf '%s\n' "$CODE" > "$DIR/link-code" || fail "cannot write $DIR/link-code"
fi

python3 - "$SETTINGS" "$DIR/report.py" <<'PY' || fail "could not update $SETTINGS"
import json
import shlex
import sys
from pathlib import Path

settings, script = Path(sys.argv[1]), sys.argv[2]
try:
    data = json.loads(settings.read_text(encoding="utf-8"))
except FileNotFoundError:
    data = {}
if not isinstance(data, dict):
    raise SystemExit("settings.json is not a JSON object")
hooks = data.setdefault("hooks", {})
command = "python3 " + shlex.quote(script)
for event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
              "PermissionRequest", "Notification", "Stop", "SessionEnd"):
    hook = {"type": "command", "command": command, "timeout": 10}
    # Reporting must not delay prompts or tools. The two events that end a turn
    # or a session wait, so their state is sent before the process can exit.
    if event not in {"Stop", "SessionEnd"}:
        hook["async"] = True
    entries = [entry for entry in hooks.get(event, []) if not (
        isinstance(entry, dict) and any(
            isinstance(item, dict) and item.get("command") == command for item in entry.get("hooks", [])))]
    hooks[event] = entries + [{"hooks": [hook]}]
settings.parent.mkdir(parents=True, exist_ok=True)
settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

if [ -s "$DIR/link-code" ]; then
    printf 'sidepulse: Claude Code hooks installed in %s\n' "$SETTINGS"
else
    printf 'sidepulse: hooks installed, but no link code yet. Run `sidepulse link` on the computer with your SidePulse, then:\n  echo LINK_CODE > %s/link-code\n' "$DIR"
fi
exit 0
