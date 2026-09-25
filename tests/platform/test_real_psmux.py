"""REAL psmux lifecycle + full attach chain: sessions brought up through the
same platform primitives the launch/attach paths use, interrogated and torn
down through the psmux module's real subprocess primitives.

What this proves (against a live psmux server, zero stubs):

* ``platform.launch_psmux_session`` really creates a detached session
  (``has_session`` true) rooted at the requested cwd;
* ``psmux.pane_cwd`` (the #41 pane_cwd guard's happy path) reports that REAL
  working directory back from the live pane;
* after ``kill_server``, ``pane_cwd`` degrades to ``""`` promptly (well inside
  its 3s subprocess-timeout guard) and ``has_session`` is false -- the exact
  degradation the guard promises callers that fan this across sessions.

Skips cleanly when psmux is not installed or the platform has no psmux
support (macOS/Linux, and CI runners without the binary).
"""

import contextlib
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from magent import psmux
from magent.platform import PsmuxWindowOpts, get_platform

pytestmark = [
    pytest.mark.platform,
    pytest.mark.skipif(psmux.find_psmux() is None, reason="psmux not installed"),
    pytest.mark.skipif(
        not get_platform().supports_psmux(),
        reason="platform backend has no psmux session support",
    ),
]


def _wait_until(check, timeout: float, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() >= deadline:
            return result
        time.sleep(interval)


def _norm_path(p: str) -> str:
    """Tolerant path normalizer for comparing psmux's pane_current_path (which
    may come back cygwin-style, e.g. /c/Users/... or /cygdrive/c/...) against a
    Windows path -- forward slashes, drive letter unified, casefolded."""
    s = p.strip().replace("\\", "/")
    for prefix in ("/cygdrive/", "/"):
        rest = s[len(prefix) :]
        if (
            s.startswith(prefix)
            and len(rest) >= 2
            and rest[1] == "/"
            and rest[0].isalpha()
        ):
            s = f"{rest[0]}:{rest[1:]}"
            break
    return s.rstrip("/").casefold()


def _same_dir(reported: str, expected: Path) -> bool:
    if not reported:
        return False
    try:
        if os.path.exists(reported) and os.path.samefile(reported, expected):
            return True
    except OSError:
        pass
    return _norm_path(reported) == _norm_path(str(expected))


def test_real_session_pane_cwd_and_kill(tmp_path):
    unique = uuid.uuid4().hex[:12]
    name = f"mdrl-psx-{unique}"
    workdir = tmp_path / f"cwd-{unique}"
    workdir.mkdir()

    # The sent command drops a file: rendering-independent proof of delivery
    # AND execution. (capture-pane is useless as the observable on headless
    # CI runners -- the pane shell runs but never renders into the virtual
    # screen, so its buffer stays empty forever.)
    marker = workdir / f"mdrl-{unique}.delivered"

    created = False
    try:
        # Bring the session up the way run_magent does: through the
        # platform primitive (real `psmux new-session -d -c <cwd>` + send-keys).
        get_platform().launch_psmux_session(
            [
                PsmuxWindowOpts(
                    window_name=name,
                    cwd=str(workdir),
                    command=f'echo delivered > "{marker}"',
                )
            ]
        )
        created = True

        assert _wait_until(lambda: psmux.has_session(name), timeout=10), (
            f"psmux session {name!r} never came up"
        )

        reported = _wait_until(lambda: psmux.pane_cwd(name), timeout=15)
        assert _same_dir(reported, workdir), (
            f"pane_cwd reported {reported!r}, expected {workdir}"
        )

        # The agent command really landed in the pane. Regression pin: the
        # send-keys senders used to be fire-and-forget, so a parent that exits
        # immediately (sshd tears down `magent up`'s process tree on channel
        # close -- the host side of attach) killed them before the keystrokes
        # arrived, leaving every session a bare shell with no agent running.
        if not _wait_until(marker.exists, timeout=20):
            binary = psmux.find_psmux() or "psmux"
            panes = subprocess.run(
                [
                    binary,
                    "-L",
                    name,
                    "list-panes",
                    "-F",
                    "cmd=#{pane_current_command} dead=#{pane_dead}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            cap = subprocess.run(
                [binary, "-L", name, "capture-pane", "-p"],
                capture_output=True,
                text=True,
                check=False,
            )
            pytest.fail(
                "send-keys command never executed (marker file absent)\n"
                f"  list-panes rc={panes.returncode} out={panes.stdout!r} err={panes.stderr!r}\n"
                f"  capture rc={cap.returncode} out={cap.stdout!r} err={cap.stderr!r}"
            )

        # Kill THIS session's server and watch the primitives degrade honestly.
        assert psmux.kill_server(name), f"kill_server({name!r}) failed"

        assert _wait_until(
            lambda: not psmux.has_session(name) and psmux.pane_cwd(name) == "",
            timeout=3.5,
        ), "session still answering ~3s after kill_server"

        # The pane_cwd timeout guard, for real: a call against the dead server
        # returns "" and does so promptly (bounded by its own 3s guard).
        start = time.monotonic()
        assert psmux.pane_cwd(name) == ""
        assert time.monotonic() - start < 4.0, "pane_cwd exceeded its timeout guard"
    finally:
        if created:
            psmux.kill_server(name)  # idempotent; only ever targets our name

    assert not psmux.has_session(name), f"cleanup left psmux session {name!r} alive"


# --- full chain: create -> attach in a REAL wt window -> teardown -------------
#
# What the chain test proves beyond the lifecycle test above (still zero
# stubs): the ATTACH path. ``platform.attach_psmux`` opens a real Windows
# Terminal window running ``psmux attach`` against the live session, titled by
# the product's own ``titles.make_title`` grammar; the window materializes on
# the real desktop under exactly that ``magent:`` title; the psmux server sees a
# REAL attached client (``list-clients``); and after ``kill_server`` the
# session is gone and the primitives degrade as promised. Cleanup closes
# exactly the one uuid-titled window this test opened.

_WM_CLOSE = 0x0010


def _list_clients(name: str) -> str:
    """Raw ``psmux list-clients`` output for a session ("" on error)."""
    import subprocess

    binary = psmux.find_psmux()
    assert binary is not None  # module pytestmark guarantees it
    try:
        result = subprocess.run(
            [binary, "-L", name, "list-clients"],
            capture_output=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (result.stdout or "").strip() if result.returncode == 0 else ""


@pytest.mark.skipif(
    shutil.which("wt") is None, reason="Windows Terminal (wt) not on PATH"
)
def test_full_chain_create_attach_in_real_wt_window_teardown(tmp_path):
    import ctypes

    from magent.platform import get_platform
    from magent.titles import make_title, parse_title

    plat = get_platform()
    unique = uuid.uuid4().hex[:12]
    name = f"mdrl-att-{unique}"
    title = make_title(name)  # the product's title grammar, never hand-built
    workdir = tmp_path / f"cwd-{unique}"
    workdir.mkdir()

    created = False
    try:
        # 1. Create the detached session through the launch-path primitive.
        get_platform().launch_psmux_session(
            [
                PsmuxWindowOpts(
                    window_name=name,
                    cwd=str(workdir),
                    command=f"rem mdrl-att-{unique}",
                )
            ]
        )
        created = True
        assert _wait_until(lambda: psmux.has_session(name), timeout=10), (
            f"psmux session {name!r} never came up"
        )
        # Empirical psmux quirk (pinned): a fresh DETACHED session already
        # reports one pseudo-client (e.g. "/dev/pts/0: ... pwsh"), so "no
        # clients before attach" is false. The attach proof below is therefore
        # a DELTA: the wt attach must add a client beyond this baseline.
        baseline = {ln for ln in _list_clients(name).splitlines() if ln}

        # 2. Attach through the product attach path: a REAL wt window.
        plat.attach_psmux(name, title)

        hwnd = _wait_until(lambda: plat.find_window(title), timeout=90)
        assert hwnd, (
            f"attach window {title!r} never materialized; magent: windows visible: "
            f"{[t for t in plat.snapshot_windows() if t.startswith('magent:')]}"
        )
        # The title on the live HWND round-trips through the product grammar.
        parsed = parse_title(title)
        assert parsed == (name, None)

        # 3. The psmux server sees a REAL new attached client.
        def _new_clients() -> set[str]:
            return {ln for ln in _list_clients(name).splitlines() if ln} - baseline

        clients = _wait_until(_new_clients, timeout=30)
        assert clients, (
            f"no NEW client attached to {name!r} after the wt window opened; "
            f"baseline={sorted(baseline)}, now={_list_clients(name)!r}"
        )

        # 4. Teardown: detach the client through the product primitive, then
        #    kill the server and watch the primitives degrade honestly.
        assert psmux.detach_client(name), "detach_client failed against a live client"
        assert psmux.kill_server(name), f"kill_server({name!r}) failed"
        assert _wait_until(lambda: not psmux.has_session(name), timeout=5), (
            "session still answering after kill_server"
        )
    finally:
        if created:
            psmux.kill_server(name)
        # Close exactly our uuid-titled window (the attach client may keep the
        # tab open after the server dies; wt closeOnExit behavior is not ours
        # to assert). Verified gone below.
        hwnd = plat.find_window(title)
        if hwnd:
            ctypes.windll.user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        _wait_until(lambda: plat.find_window(title) is None, timeout=15)

    assert not psmux.has_session(name), f"cleanup left psmux session {name!r} alive"
    assert plat.find_window(title) is None, f"cleanup left window {title!r} open"


def _unique_socket() -> str:
    """A psmux socket name no live fleet server can ever share."""
    return f"mgtest-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def test_attach_to_a_session_that_does_not_exist_exits_non_zero():
    """The picker's failed-attach sweep assumes an attach to a DEAD session
    exits non-zero -- psmux has lied with exit codes before (a bare
    `has-session` exited 0 for a socket with no server on psmux 3.3.6; on
    3.3.8 it answers rc 1, but the `-t` form stays the probe the product
    uses regardless). Measured here, on a socket name unique to this run so
    it can never reach the live fleet's servers: no `new-session`, no
    `kill-server`, nothing to tear down."""
    binary = psmux.find_psmux()
    assert binary is not None  # module pytestmark guarantees it
    sock = _unique_socket()
    result = subprocess.run(
        [binary, "-L", sock, "attach", "-t", f"{sock}-absent"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode != 0, (
        f"attach to a missing session exited 0; stdout={result.stdout!r}, "
        f"stderr={result.stderr!r}"
    )


def test_the_products_bare_attach_to_a_session_that_does_not_exist_exits_non_zero():
    """The same premise on the argv the product RUNS: the picker's
    ``_attach_session`` and ``attach_psmux`` both spawn ``psmux -L <sid>
    attach`` with NO ``-t``. A dead session is a socket with no server --
    exactly where a bare ``has-session`` lied with rc 0 on psmux 3.3.6 (on
    3.3.8 it answers rc 1, but the ``-t`` form stays the probe the product
    uses regardless) and where psmux may start a spare server -- so the
    test above, which passes ``-t``, cannot speak for this argv. The socket
    is unique to this run and is killed in
    ``finally`` whatever happened, then probed with the truthful ``-t`` form
    (``psmux.has_session``) to prove nothing survived.

    Measured on psmux 3.3.8 (2026-09-25): rc 1, stderr ``psmux: can't find
    session: 0``, in about 0.2 s, and no server or registry entry left behind.
    The premise holds for the bare argv too."""
    binary = psmux.find_psmux()
    assert binary is not None  # module pytestmark guarantees it
    sock = _unique_socket()
    rc: int | None = None
    observed = "hung past the 20s timeout"
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            result = subprocess.run(
                [binary, "-L", sock, "attach"],
                stdin=subprocess.DEVNULL,
                capture_output=True,  # stdout and stderr both PIPE
                text=True,
                timeout=20,
                check=False,
            )
            rc = result.returncode
            observed = f"rc={rc} stdout={result.stdout!r} stderr={result.stderr!r}"
    finally:
        # Only ever this run's own socket. rc ignored: with no server there is
        # nothing to kill, and that is the expected case.
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(
                [binary, "-L", sock, "kill-server"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                check=False,
            )
        survived = psmux.has_session(sock, psmux=binary, timeout=10)
    assert not survived, f"cleanup left a server on {sock!r} ({observed})"
    assert rc is not None, f"bare attach to a dead session {observed}"
    assert rc != 0, f"bare attach to a dead session exited 0: {observed}"
