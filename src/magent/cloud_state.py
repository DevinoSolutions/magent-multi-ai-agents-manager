"""The cloud pane's remembered "Created cloud session" marker.

``claude --cloud`` prints "Created cloud session: <title>" plus the session id
once, then the pane returns to a shell and the text scrolls away. The first
time magent sees that line (``fleet.read_cloud_created``) it saves
``{title, session_id, seen_at}`` here, one small file per psmux session under
``<agent_state.STATE_DIR>/cloud-created/``, so ``status`` and a refusal keep
naming the session after the line is gone.

Keyed by the psmux session name, which is reused by every re-create, so a stale
record must never outlive its pane: ``psmux.stop_sessions`` (every user-facing
down/stop) and ``psmux.bring_up`` (before it creates a cloud pane) call
``clear``. A fresh "Created" line naming another id replaces the record.

Text only, never to classify a pane. Stdlib-only leaf; every function is
best-effort and never raises (an unreadable record is no record).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from typing import TYPE_CHECKING

from magent import agent_state, fsutil

if TYPE_CHECKING:
    from pathlib import Path

SUBDIR = "cloud-created"


def _path(session: str) -> Path:
    # Resolved at call time from the (possibly redirected) state store.
    key = hashlib.sha1(session.encode("utf-8")).hexdigest()[:16]
    return agent_state.STATE_DIR / SUBDIR / f"{key}.json"


def load(session: str) -> tuple[str, str | None] | None:
    """``(title, session id or None)`` saved for ``session``, else None."""
    try:
        data = json.loads(_path(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("session") != session:
        return None
    title = data.get("title")
    sid = data.get("session_id")
    if not isinstance(title, str):
        return None
    return title, sid if isinstance(sid, str) and sid else None


def save(session: str, title: str, session_id: str | None) -> None:
    """Remember a seen "Created" line; a no-op when it is what is saved."""
    if load(session) == (title, session_id or None):
        return
    body = json.dumps(
        {
            "session": session,
            "title": title,
            "session_id": session_id,
            "seen_at": time.time(),
        }
    ).encode("utf-8")
    with contextlib.suppress(OSError):
        fsutil.write_atomic(_path(session), body)


def clear(session: str) -> None:
    """Forget ``session``'s record (its pane is gone or about to be re-created)."""
    with contextlib.suppress(OSError):
        _path(session).unlink()
