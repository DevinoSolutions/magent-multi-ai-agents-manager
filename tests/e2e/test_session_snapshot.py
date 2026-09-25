"""serve keeps the local session snapshot -- a REAL `magent serve`, end to end.

The session picker paints from ~/.magent/nodes/local/sessions.json instead of
sweeping every psmux socket on every redraw (DECISION-20). That file is only as
good as the process that writes it, so this leg runs the real one: `python -m
magent serve` in its own process, HOME redirected into tmp, and a REAL
executable named `psmux` first on its PATH that answers `-L <name> has-session
-t <name>` with exit 0 for exactly the sessions it was told are live. Nothing
in between is faked: serve's own thread spawns the probes, reads their exit
codes through `psmux.live_sessions`, and writes the file.

Runs on every OS (the stand-in is Python behind a .cmd / #! shim, the same
device as tests/e2e/test_altv_flash.py). Every wait is bounded, the whole test
runs under one wall-clock budget, and teardown kills only the pid it started.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
from typing import TYPE_CHECKING

import pytest

from magent import psmux
from magent.config import SCHEMA_VERSION
from magent.upload_server import SESSION_SNAPSHOT_INTERVAL_S

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.e2e

# The whole test's allowance: two snapshot windows plus a cold serve start.
_BUDGET_S = 4 * SESSION_SNAPSHOT_INTERVAL_S + 30.0

# Answers the one question serve asks, the way psmux does: is `-L <name>` a
# live session? Anything else exits 0.
_SHIM_BODY = """
import sys
argv = sys.argv[1:]
if "has-session" in argv:
    sys.exit(0 if argv[:1] == ["-L"] and argv[1] in LIVE else 1)
sys.exit(0)
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_psmux(bin_dir: Path, live: list[str]) -> None:
    """A REAL executable named `psmux` on ``bin_dir``: serve resolves it with
    the same shutil.which every install uses and spawns it the same way."""
    script = bin_dir / "psmux_shim.py"
    script.write_text(f"LIVE = {live!r}\n" + _SHIM_BODY, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "psmux.cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8"
        )
    else:
        shim = bin_dir / "psmux"
        shim.write_text(
            f'#!/bin/sh\nexec {sys.executable!r} {str(script)!r} "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)


def _child_env(home: Path, bin_dir: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MAGENT_")}
    home_s = str(home)
    drive, tail = os.path.splitdrive(home_s)
    env["USERPROFILE"] = home_s
    env["HOMEDRIVE"] = drive
    env["HOMEPATH"] = tail or "\\"
    env["HOME"] = home_s
    # A real serve supervises a SYSTEM-WIDE keyboard hook, re-prioritises
    # processes by image name, may hand itself off to a desktop session, and
    # would start the node sync daemon: none of that is contained by a HOME
    # redirect, so every one is off here (the test-isolation laws).
    env["MAGENT_HOTKEY_SUPERVISOR"] = "0"
    env["MAGENT_UPLOAD_SUPERVISOR"] = "0"
    env["MAGENT_PSMUX_BOOST"] = "0"
    env["MAGENT_NODE_SYNC"] = "0"
    env["MAGENT_SESSION0_POLICY"] = "allow"
    # Our stand-in multiplexer must win the PATH lookup find_psmux does.
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return env


def _await_snapshot(
    path: Path,
    proc: subprocess.Popen[str],
    *,
    until: float,
    newer_than: float | None = None,
) -> dict[str, object] | None:
    """The snapshot once it exists (and is newer than ``newer_than``), or None
    at ``until`` or when serve has exited. A parse error is NOT swallowed: the
    write is atomic, so a torn file is a product bug and must say so."""
    while time.monotonic() < until:
        if proc.poll() is not None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError:  # not written yet, or mid-os.replace on Windows
            data = None
        if isinstance(data, dict) and (newer_than is None or data["ts"] > newer_than):
            return data
        time.sleep(0.2)
    return None


def test_serve_writes_the_live_sessions_and_keeps_rewriting_them(tmp_path):
    began = time.monotonic()
    unique = uuid.uuid4().hex[:8]
    up_title, down_title = f"mdsnap-{unique}-up", f"mdsnap-{unique}-down"
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_psmux(bin_dir, [psmux.session_name(up_title)])
    for title in (up_title, down_title):
        (tmp_path / title).mkdir()
    cfg = tmp_path / "magent.config.json"
    cfg.write_text(
        json.dumps(
            {
                "version": SCHEMA_VERSION,
                "projects": [
                    {"path": str(tmp_path / t), "title": t, "tool": "probe"}
                    for t in (up_title, down_title)
                ],
                "settings": {
                    "defaultTool": "probe",
                    "tools": {"probe": f"rem mdsnap-{unique}"},
                    "uploadServer": False,
                    "attention": {
                        "badge": False,
                        "flash": False,
                        "toast": False,
                        "ntfy": False,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    snapshot = home / ".magent" / "nodes" / "local" / "sessions.json"
    window = 2 * SESSION_SNAPSHOT_INTERVAL_S

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "magent",
            "--config",
            str(cfg),
            "serve",
            "-p",
            str(_free_port()),
            "--host",
            "127.0.0.1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(home, bin_dir),
    )
    # The budget CLAMPS every stage (tests/e2e/_pty.py's Budget, in two lines)
    # rather than being checked at the end, where the stages' own bounds made
    # it vacuous: no stage may wait past the whole test's allowance.
    deadline = began + _BUDGET_S
    first = second = None
    try:
        first = _await_snapshot(
            snapshot, proc, until=min(time.monotonic() + window, deadline)
        )
        if first is not None:
            second = _await_snapshot(
                snapshot,
                proc,
                until=min(time.monotonic() + window, deadline),
                newer_than=first["ts"],
            )
    finally:
        if proc.poll() is None:
            proc.kill()
        stdout, stderr = proc.communicate(timeout=30)

    diag = f"\nstdout:\n{stdout}\nstderr:\n{stderr}"
    assert first is not None, f"serve wrote no snapshot within {window}s{diag}"
    assert first["sessions"] == [psmux.session_name(up_title)], diag
    assert second is not None, f"serve never rewrote the snapshot{diag}"
