"""Resolve hook session IDs to existing Claude Desktop sessions."""
from __future__ import annotations

import json
import re
import sys
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode


def claude_desktop_link(session_id: str | None) -> str:
    # The bare claude:// URL has no host and is rejected by Desktop's router.
    fallback = 'claude://claude.ai/recents'
    if not session_id or sys.platform != 'darwin':
        return fallback
    root = Path.home() / 'Library/Application Support/Claude/claude-code-sessions'
    desktop_id = _session_ids(root, int(time.monotonic() // 2)).get(session_id)
    if desktop_id is None:
        return fallback
    # /continue selects an existing Desktop session. /resume imports a CLI
    # transcript and can start another session, so it is not a focus action.
    return 'claude://code/continue?' + urlencode({'session': desktop_id})


@lru_cache(maxsize=4)
def _session_ids(root: Path, _generation: int) -> dict[str, str]:
    candidates: dict[str, set[str]] = {}
    try:
        paths = root.glob('*/*/local_*.json')
        for path in paths:
            try:
                if path.stat().st_size > 1024 * 1024:
                    continue
                row = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            desktop_id = row.get('sessionId')
            if (not isinstance(desktop_id, str)
                    or not re.fullmatch(r'local_[A-Za-z0-9-]{1,64}', desktop_id)
                    or path.stem != desktop_id):
                continue
            cli_id = row.get('cliSessionId')
            if isinstance(cli_id, str) and cli_id:
                candidates.setdefault(cli_id, set()).add(desktop_id)
    except OSError:
        pass
    # Never choose an arbitrary conversation if multiple records claim an ID.
    return {key: next(iter(ids)) for key, ids in candidates.items() if len(ids) == 1}
