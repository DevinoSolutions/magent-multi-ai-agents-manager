"""remote_mux -- the single owner of every subprocess aimed at a node."""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import errno
import inspect
import io
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tarfile
import time
import types
from importlib import resources
from pathlib import Path
from typing import NoReturn

import pytest

from magent import attach_client, launch, log, node_scripts, nodes, psmux, remote_mux
from magent.attach_client import SSH_CONNECTION_OPTS
from magent.env import SCRUBBED_INHERITED_VARS
from magent.nodes import LoadSample, Node, NodeConfigError, Recipe, RepoSpec
from magent.remote_mux import RemoteError

# By value, at import: conftest's _no_real_ssh patches the MODULE attribute, so
# this name still holds the real resolver for the one test that proves it.
from magent.remote_mux import find_ssh as real_find_ssh
from magent.sessions import build_resume_command
from tests.unit._deny_stat import deny_scandir, deny_stat
from tests.unit._fake_ssh import make_fake_ssh
from tests.unit._git_repos import commit, git, make_origin_and_clone, needs_git
from tests.unit._path_shims import LOSES_THE_RACE, MKDIR_REFUSED, path_shim, refuses

NODE = Node(nick="second", host="box-second", user="demo", root="~/magent")


class TestTheSocketHasOneOwner:
    def test_remote_mux_reexports_the_attach_clients_name(self):
        # DECISION-3: the probe (here) and the pane's remote attach command
        # (attach_client) must name the same tmux server, so there is one
        # literal, in the leaf.
        assert remote_mux.SOCKET is attach_client.TMUX_SOCKET
        assert remote_mux.SOCKET == "magent"


LS = ["tmux", "-L", remote_mux.SOCKET, "ls"]


class TestTheSshClientCarriesNoLauncherOpinion:
    """ssh forwards part of its client's environment: Debian's openssh
    1:10.0p1-1 (Ubuntu 26.04, Debian 13) defaults to ``SendEnv``/``AcceptEnv
    LANG LC_* COLORTERM NO_COLOR``. A launcher's ``NO_COLOR`` therefore reached
    the node's tmux server and every agent on it; ``run`` spawns ssh with
    ``spawn_child_env()``, the seam local agent spawns use."""

    def _env_of_a_run(self, monkeypatch) -> dict[str, str]:
        seen: list[dict[str, str] | None] = []

        def fake_spawn(argv, **kwargs):
            seen.append(kwargs.get("env"))
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(remote_mux, "_spawn", fake_spawn)
        remote_mux.run(NODE, LS, timeout_s=5)
        (env,) = seen
        assert env is not None, "ssh must not inherit the launcher env as-is"
        return env

    @pytest.mark.parametrize("name", sorted(SCRUBBED_INHERITED_VARS))
    def test_a_launcher_override_or_harness_marker_does_not_cross(
        self, fake_ssh, monkeypatch, name
    ):
        monkeypatch.setenv(name, "1")
        assert name not in self._env_of_a_run(monkeypatch)

    def test_what_ssh_is_meant_to_forward_still_crosses(self, fake_ssh, monkeypatch):
        monkeypatch.setenv("LANG", "C.UTF-8")
        monkeypatch.setenv("COLORTERM", "truecolor")
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
        env = self._env_of_a_run(monkeypatch)
        assert env["LANG"] == "C.UTF-8"
        assert env["COLORTERM"] == "truecolor"
        assert env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"


class TestSshArgv:
    def test_a_command_carries_the_batch_options_then_the_target(self, fake_ssh):
        assert remote_mux.ssh_argv(NODE, LS) == [
            fake_ssh.path,
            *remote_mux.SSH_BATCH_OPTS,
            NODE.target,
            "bash -c " + shlex.quote(shlex.join(LS)),
        ]

    def test_batch_mode_is_always_on(self, fake_ssh):
        argv = remote_mux.ssh_argv(NODE, LS, tty=True)
        assert argv[argv.index("BatchMode=yes") - 1] == "-o"

    def test_the_connect_bound_is_strictly_under_the_probe_budget(self, fake_ssh):
        # Over it, a dead node always surfaces as the subprocess timeout (rc
        # None, "hung") and never as ssh's own 255 ("unreachable").
        argv = remote_mux.ssh_argv(NODE, LS)
        (opt,) = [a for a in argv if a.startswith("ConnectTimeout=")]
        assert argv[argv.index(opt) - 1] == "-o"
        assert int(opt.split("=", 1)[1]) < remote_mux.PROBE_TIMEOUT_S

    def test_the_interactive_attach_set_is_not_reused(self, fake_ssh):
        # attach_client's set is scoped to the attach pane, whose connect
        # bound is longer than a whole probe here.
        attach_bounds = [
            opt for opt in SSH_CONNECTION_OPTS if opt.startswith("ConnectTimeout=")
        ]
        assert attach_bounds
        argv = remote_mux.ssh_argv(NODE, LS)
        for opt in attach_bounds:
            assert opt not in argv

    def test_argv0_is_the_client_find_ssh_resolved_never_a_bare_ssh(self, fake_ssh):
        # A bare "ssh" spawned by any caller would resolve the REAL client off
        # PATH, past the conftest guard that only patches find_ssh.
        assert remote_mux.ssh_argv(NODE, LS)[0] == fake_ssh.path

    def test_no_client_is_rc_127(self):
        with pytest.raises(RemoteError) as exc:
            remote_mux.ssh_argv(NODE, LS)
        assert exc.value.rc == 127
        assert exc.value.command_redacted[0] == "ssh"
        # The rule looks past PATH (Windows' own OpenSSH first), so the reason
        # must not blame PATH alone.
        assert exc.value.stderr_tail == "no ssh client found"

    def test_a_tty_is_requested_only_when_asked(self, fake_ssh):
        assert "-t" not in remote_mux.ssh_argv(NODE, ["x"])
        argv = remote_mux.ssh_argv(NODE, ["x"], tty=True)
        assert argv[argv.index(NODE.target) - 1] == "-t"


class TestRemoteError:
    def test_it_carries_the_rc_the_tail_and_the_redacted_command(self):
        err = RemoteError(255, "Connection refused", ("ssh", "demo@h", "true"))
        assert (err.rc, err.stderr_tail, err.command_redacted) == (
            255,
            "Connection refused",
            ("ssh", "demo@h", "true"),
        )
        assert "rc=255" in str(err)
        assert "Connection refused" in str(err)

    def test_it_is_a_runtime_error(self):
        assert isinstance(RemoteError(None, "", ()), RuntimeError)

    def test_timed_out_is_false_unless_the_caller_says_so(self):
        # rc None alone cannot tell "never ran" from "may have run": only the
        # timeout path says the outcome is unknown.
        assert RemoteError(None, "boom", ("ssh",)).timed_out is False
        assert RemoteError(255, "refused", ("ssh",)).timed_out is False
        assert RemoteError(None, "t", ("ssh",), timed_out=True).timed_out is True

    def test_outcome_unknown_is_either_kill_and_never_stored(self):
        # Retry safety is DERIVED from the two stored facts, so three flags can
        # never drift: a timeout and an over-cap reply both killed the local ssh
        # mid-call, and neither kill stops a non-tty remote command.
        assert RemoteError(None, "boom", ("ssh",)).outcome_unknown is False
        assert RemoteError(1, "boom", ("ssh",)).outcome_unknown is False
        err = RemoteError(None, "t", ("ssh",), timed_out=True)
        assert (err.outcome_unknown, err.timed_out, err.over_cap) == (True, True, False)
        err = RemoteError(None, "x", ("ssh",), over_cap=True)
        assert (err.outcome_unknown, err.timed_out, err.over_cap) == (True, False, True)

    def test_outcome_unknown_cannot_be_set_or_passed(self):
        err = RemoteError(None, "boom", ("ssh",))
        with pytest.raises(AttributeError):
            err.outcome_unknown = True  # type: ignore[misc]  # reason: asserting it is read-only
        with pytest.raises(TypeError):
            RemoteError(None, "boom", ("ssh",), outcome_unknown=True)  # type: ignore[call-arg]  # reason: asserting it is never stored

    def test_it_is_a_timeout_only_when_told(self):
        # rc None alone is ambiguous (spawn failure, over-cap reply, timeout);
        # the flag is what node_sync reads as "the node did not answer".
        assert RemoteError(None, "", ()).timed_out is False
        assert RemoteError(None, "", (), timed_out=True).timed_out is True

    def test_a_row_reads_the_whole_tail_but_over_the_cap_only_the_cap(self):
        # Over the cap the child's words are the log's; the flag decides it,
        # never the wording, and nothing is dropped from the error itself.
        tail = "reply exceeded 8 bytes\nboom: disk full"
        over = RemoteError(None, tail, ("ssh",), over_cap=True)
        assert over.row_text == "reply exceeded 8 bytes"
        assert over.stderr_tail == tail
        assert "boom: disk full" in str(over)
        assert RemoteError(1, tail, ("ssh",)).row_text == tail


class TestTheSshResolver:
    def test_it_reads_path(self, tmp_path, monkeypatch):
        if sys.platform == "win32":
            (tmp_path / "ssh.cmd").write_text("@echo off\r\n", encoding="utf-8")
        else:
            (tmp_path / "ssh").write_text("#!/bin/sh\n", encoding="utf-8")
            (tmp_path / "ssh").chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        real_find_ssh.cache_clear()
        try:
            found = real_find_ssh()
            assert found is not None
            assert Path(found).parent == tmp_path
        finally:
            real_find_ssh.cache_clear()

    def test_it_is_the_attach_panes_rule(self, tmp_path, monkeypatch):
        # One rule for the node calls and the attach pane: Windows' own
        # OpenSSH over whatever PATH offers, so the bring-up and the window
        # dial through the same client and the same agent.
        client = tmp_path / "OpenSSH" / "ssh.exe"
        client.parent.mkdir()
        client.write_bytes(b"")
        monkeypatch.setattr(attach_client, "_system_directory", lambda: tmp_path)
        monkeypatch.setattr(attach_client.shutil, "which", lambda _n: "/msys/bin/ssh")
        real_find_ssh.cache_clear()
        try:
            assert real_find_ssh() == str(client)
        finally:
            real_find_ssh.cache_clear()

    def test_the_client_is_logged_once_at_debug(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(attach_client, "_system_directory", lambda: None)
        monkeypatch.setattr(attach_client.shutil, "which", lambda _n: "/msys/bin/ssh")
        # get_logger sets the level on its FIRST call; configure it first so
        # caplog's DEBUG is the level in force, not overwritten by that call.
        log.get_logger("nodes")
        caplog.set_level(logging.DEBUG, logger="magent.nodes")
        real_find_ssh.cache_clear()
        try:
            real_find_ssh()
            real_find_ssh()
        finally:
            real_find_ssh.cache_clear()
        said = [
            r
            for r in caplog.records
            if r.name == "magent.nodes" and "/msys/bin/ssh" in r.getMessage()
        ]
        assert [r.levelno for r in said] == [logging.DEBUG]


class TestTheFakeIsARealBinary:
    def test_it_records_argv_and_the_exact_stdin_bytes(self, fake_ssh):
        subprocess.run(
            [fake_ssh.path, "-o", "BatchMode=yes", "demo@h", "tmux ls"],
            input=b"\x00secret\xff",
            check=True,
            timeout=30,
        )
        (call,) = fake_ssh.calls()
        assert call.argv == ["-o", "BatchMode=yes", "demo@h", "tmux ls"]
        assert call.stdin == b"\x00secret\xff"

    def test_the_first_matching_reply_answers(self, fake_ssh):
        fake_ssh.set_reply("has-session", stdout="first", rc=1)
        fake_ssh.set_reply("tmux", stdout="second")
        r = subprocess.run(
            [fake_ssh.path, "tmux has-session -t =api"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert (r.returncode, r.stdout) == (1, b"first")


class TestRun:
    def test_the_remote_command_is_one_bash_c_argument(self, fake_ssh):
        # DECISION-9: ONE remote string, and bash -- not the node user's login
        # shell -- parses the argv inside it.
        sock = remote_mux.SOCKET
        remote_mux.run(
            NODE,
            ["tmux", "-L", sock, "new-session", "-c", "/home/demo/my repo"],
            timeout_s=30,
        )
        (call,) = fake_ssh.calls()
        assert call.argv[-1].startswith("bash -c ")
        assert call.argv[-1] == "bash -c " + shlex.quote(
            f"tmux -L {sock} new-session -c '/home/demo/my repo'"
        )
        assert call.argv[-2] == "demo@box-second"
        assert "BatchMode=yes" in call.argv

    def test_the_spawned_program_is_the_client_find_ssh_resolved(self, fake_ssh):
        # The fake records the path it was SPAWNED as -- proof the process
        # that ran is the one the guard seam chose, not a PATH lookup.
        remote_mux.run(NODE, ["true"], timeout_s=30)
        (call,) = fake_ssh.calls()
        assert Path(call.program).samefile(fake_ssh.path)

    def test_a_client_that_vanished_before_the_spawn_is_rc_127(
        self, tmp_path, monkeypatch
    ):
        gone = str(tmp_path / "no-such-ssh.exe")
        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: gone)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        assert exc.value.rc == 127

    def test_a_spawn_failure_never_names_this_pcs_client_path(
        self, tmp_path, monkeypatch
    ):
        # CPython's POSIX _execute_child puts the executable path in str(e);
        # an error or a log line names the program, never where it lives.
        gone = str(tmp_path / "no-such-ssh.exe")
        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: gone)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        assert gone not in str(exc.value)
        # The program and the class: never the path, never the OS's words
        # ("No such file or directory" / "The system cannot find the file").
        assert exc.value.stderr_tail == "could not start ssh (FileNotFoundError)"

    def test_a_spawn_failure_with_no_os_words_is_named_by_its_class(self, monkeypatch):
        # No strerror either: still the class, never str(e) and its path.
        def refuse(*_a: object, **_k: object) -> None:
            raise OSError(r"C:\Tools\OpenSSH\ssh.exe is not a valid image")

        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: "ssh")
        monkeypatch.setattr(remote_mux.subprocess, "Popen", refuse)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        assert exc.value.stderr_tail == "could not start ssh (OSError)"
        assert "OpenSSH" not in str(exc.value)
        assert "valid image" not in str(exc.value)

    def test_a_spawn_failure_is_logged_like_any_other_failure(
        self, tmp_path, monkeypatch
    ):
        gone = str(tmp_path / "no-such-ssh.exe")
        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: gone)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        logged = (log.LOG_DIR / "nodes.log").read_text(encoding="utf-8")
        (line,) = [
            ln
            for ln in logged.splitlines()
            if "WARNING" in ln and "could not start" in ln
        ]
        assert NODE.target in line
        # The OS's words and code the screen never shows are the log's.
        cause = exc.value.__cause__
        assert isinstance(cause, FileNotFoundError)
        assert f"errno {cause.errno}" in line
        assert f"{cause.strerror}" in line
        # Only discriminates on POSIX: Windows' CreateProcess OSErrors never
        # carry the filename, so a Windows-only green proves nothing here.
        assert gone not in logged

    def test_a_spawn_failure_never_ran_so_its_outcome_is_known(
        self, tmp_path, monkeypatch
    ):
        # A client that vanished between find_ssh and the spawn: rc 127
        # (FileNotFoundError), never ran, so a retry of a mutation is safe.
        gone = str(tmp_path / "no-such-ssh.exe")
        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: gone)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        assert exc.value.rc == 127
        assert (exc.value.timed_out, exc.value.outcome_unknown) == (False, False)

    def test_an_exact_tmux_target_reaches_bash_quoted(self, fake_ssh):
        # zsh would expand a bare `=api` as a command lookup; inside the
        # single-quoted bash -c payload the login shell never sees it bare.
        sock = remote_mux.SOCKET
        remote_mux.run(
            NODE, ["tmux", "-L", sock, "kill-session", "-t", "=api"], timeout_s=30
        )
        (call,) = fake_ssh.calls()
        assert call.argv[-1] == f"bash -c 'tmux -L {sock} kill-session -t =api'"

    def test_it_returns_the_completed_process(self, fake_ssh):
        fake_ssh.set_reply("uptime", stdout="up 3 days\n")
        result = remote_mux.run(NODE, ["uptime"], timeout_s=30)
        assert (result.returncode, result.stdout) == (0, b"up 3 days\n")

    def test_a_non_zero_exit_raises_with_the_stderr_tail(self, fake_ssh):
        fake_ssh.set_reply("false", stderr="line one\nboom\n", rc=3)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["false"], timeout_s=30)
        assert exc.value.rc == 3
        assert exc.value.stderr_tail.endswith("boom")

    def test_the_stderr_tail_is_bounded(self, fake_ssh):
        fake_ssh.set_reply("noisy", stderr="".join(f"l{i}\n" for i in range(100)), rc=1)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["noisy"], timeout_s=30)
        assert exc.value.stderr_tail.splitlines() == [f"l{i}" for i in range(80, 100)]

    def test_check_false_hands_back_any_exit_code(self, fake_ssh):
        fake_ssh.set_reply("false", rc=1)
        assert (
            remote_mux.run(NODE, ["false"], timeout_s=30, check=False).returncode == 1
        )

    def test_a_timeout_is_mandatory(self):
        with pytest.raises(TypeError):
            remote_mux.run(NODE, ["true"])

    def test_a_hung_node_is_cut_off_at_the_bound(self, fake_ssh):
        fake_ssh.set_mode("timeout")
        started = time.monotonic()
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["sleep"], timeout_s=1)
        assert exc.value.rc is None
        assert exc.value.timed_out is True
        # Killing the local ssh does not stop a non-tty remote command.
        assert exc.value.outcome_unknown is True
        assert time.monotonic() - started < 10

    def test_a_client_that_cannot_be_executed_is_not_a_timeout(self, monkeypatch):
        def denied(*_a: object, **_k: object) -> object:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: "ssh")
        monkeypatch.setattr(remote_mux.subprocess, "Popen", denied)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5, quiet=True)
        assert (exc.value.rc, exc.value.stderr_tail) == (
            None,
            "could not start ssh (PermissionError)",
        )
        assert "Permission denied" not in str(exc.value)
        assert exc.value.timed_out is False
        # The rc-None case where nothing ran: the flags must not say it may have.
        assert (exc.value.over_cap, exc.value.outcome_unknown) == (False, False)

    def test_a_quiet_spawn_failure_hands_its_callers_the_os_words(self, monkeypatch):
        # A quiet call (pull_node's) logs nothing itself; os_detail is what its
        # callers add to their WARNING -- the OS's words, never str(cause),
        # which on POSIX carries the client's path.
        client = "/opt/secret/ssh"

        def denied(*_a: object, **_k: object) -> object:
            raise PermissionError(13, "Permission denied", client)

        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: client)
        monkeypatch.setattr(remote_mux.subprocess, "Popen", denied)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5, quiet=True)
        assert remote_mux.os_detail(exc.value) == "errno 13, Permission denied"
        assert client not in remote_mux.os_detail(exc.value)

    def test_the_os_detail_names_a_winerror_when_set(self):
        cause = OSError(13, "Access is denied")
        cause.winerror = 5
        error = RemoteError(None, "could not start ssh (OSError)", ("ssh",))
        error.__cause__ = cause
        assert remote_mux.os_detail(error) == "errno 13, winerror 5, Access is denied"

    @pytest.mark.parametrize(
        "cause",
        [
            None,
            tarfile.ReadError("not a tar archive"),
            OSError(r"C:\Tools\OpenSSH\ssh.exe is not a valid image"),
        ],
        ids=["none", "not-an-os-error", "no-os-words"],
    )
    def test_no_os_words_behind_an_error_is_no_detail(self, cause):
        error = RemoteError(None, "could not start ssh (OSError)", ("ssh",))
        error.__cause__ = cause
        assert remote_mux.os_detail(error) == ""

    def test_no_ssh_client_is_rc_127_without_spawning(self):
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["true"], timeout_s=5)
        assert exc.value.rc == 127
        assert exc.value.timed_out is False
        # Nothing was spawned, so nothing ran: a retry is safe.
        assert exc.value.outcome_unknown is False

    def test_a_failed_command_did_not_time_out(self, fake_ssh):
        fake_ssh.set_reply("false", rc=1)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["false"], timeout_s=30)
        assert (exc.value.rc, exc.value.timed_out) == (1, False)
        assert exc.value.outcome_unknown is False

    def test_stdin_travels_as_bytes_and_is_named_only_by_its_length(self, fake_ssh):
        fake_ssh.set_reply("cat", rc=1)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["cat"], timeout_s=30, input_bytes=b"ghp_FAKETOKEN")
        (call,) = fake_ssh.calls()
        assert call.stdin == b"ghp_FAKETOKEN"
        assert "ghp_FAKETOKEN" not in str(exc.value)
        assert exc.value.command_redacted[-1] == "<stdin: 13 bytes>"
        assert exc.value.command_redacted[0] == "ssh"


@pytest.fixture
def spawned(monkeypatch):
    """Every Popen remote_mux makes, kept so a test can ask if it is dead.
    Wraps whatever Popen is in place (conftest's guard included)."""
    procs: list[subprocess.Popen[bytes]] = []
    inner = remote_mux.subprocess.Popen

    def _record(*a, **k):
        proc = inner(*a, **k)
        procs.append(proc)
        return proc

    monkeypatch.setattr(remote_mux.subprocess, "Popen", _record)
    return procs


# Small enough that a test's reply is quick to write, big enough to span many
# pipe reads.
CAP = 256 * 1024

# The GRANDCHILD that holds a child's stderr open (inherited). It writes its
# OWN pid to argv[1], whole or not at all: on Windows sys.executable may be a
# launcher, and the pid to kill is the sleeping interpreter's, not whatever
# Popen.pid names. The 90s sleep outlives every bound the call has
# (timeout_s=60 + two 1s reaps), so the teardown's kill-by-pid always hits the
# live grandchild, never a pid Windows reused. Not longer: an unbounded-join
# mutant waits out the whole sleep.
_HELD_STDERR_GRANDCHILD = """\
import os, sys, time
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(90)
"""

# A child that leaves that grandchild behind, waits for its pid file (so the
# teardown never finds it missing), says argv[2] on stderr, pauses so the
# reader holds it before the flood starts (the pause sets the order, not a
# race), then floods stdout. When the reader stops at the cap the child leaves
# WITHOUT a word: Python's BrokenPipeError traceback would land on stderr
# after argv[2], racing the kill, and glue itself to a half-written last line.
_HELD_STDERR_CHILD = (
    f"GRANDCHILD = {_HELD_STDERR_GRANDCHILD!r}\n"
    """\
import os, subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", GRANDCHILD, sys.argv[1]],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=None,
)
deadline = time.monotonic() + 30
while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline:
    time.sleep(0.01)
sys.stderr.write(sys.argv[2])
sys.stderr.flush()
time.sleep(0.3)
block = b"x" * 65536
try:
    while True:
        sys.stdout.buffer.write(block)
        sys.stdout.flush()
except OSError:
    os._exit(1)
"""
)

# A child with no grandchild that says argv[1] on stderr, pauses as the one
# above does, then floods stdout. When the reader stops at the cap, argv[2]
# says how its stderr ends: "killed" keeps it open and waits, so it ends only
# when the kill reaches it, as ssh's own stderr does; "dies-at-the-pipe"
# leaves at once without a word, ending it ON ITS OWN -- but after the cap, as
# a writer killed by SIGPIPE does; "complains-at-the-pipe" says a whole line
# first, as a writer that ignores SIGPIPE does: pull.sh's python3 prints a
# BrokenPipeError traceback, and the Windows ssh client was measured passing
# it on after the cap.
_PLAIN_STDERR_CHILD = """\
import os, sys, time
sys.stderr.write(sys.argv[1])
sys.stderr.flush()
time.sleep(0.3)
block = b"x" * 65536
try:
    while True:
        sys.stdout.buffer.write(block)
        sys.stdout.flush()
except OSError:
    if sys.argv[2] == "killed":
        time.sleep(60)
    if sys.argv[2] == "complains-at-the-pipe":
        sys.stderr.write("BrokenPipeError: [Errno 32] Broken pipe\\n")
        sys.stderr.flush()
    os._exit(1)
"""

_COMPLAINT = "BrokenPipeError: [Errno 32] Broken pipe"
# The kill orders that hold the kill back long enough for a complaining child
# to say its line: under the others the kill may reach it first.
_KILL_WAITS = ("pipe-closed-first", "main-late")


class TestTheReplyIsBoundedInMemory:
    def test_every_entry_point_defaults_to_the_module_cap(self):
        for fn in (remote_mux._spawn, remote_mux.run, remote_mux.run_script):
            param = inspect.signature(fn).parameters["max_stdout_bytes"]
            assert param.kind is inspect.Parameter.KEYWORD_ONLY, fn.__name__
            assert param.default == remote_mux.MAX_REPLY_BYTES, fn.__name__
        assert remote_mux.MAX_REPLY_BYTES == 64 * 1024 * 1024

    def test_a_pull_reply_may_exceed_its_member_total(self):
        # Header, meta line, tar headers and padding, and the trailer ride on
        # top of the members' bytes.
        assert remote_mux.PULL_MAX_REPLY_BYTES > remote_mux.PULL_MAX_TOTAL_BYTES

    def test_a_reply_over_the_cap_is_a_remote_error_and_the_child_dies(
        self, fake_ssh, spawned, caplog
    ):
        caplog.set_level(logging.WARNING, logger="magent.nodes")
        fake_ssh.set_reply("big", stdout="x" * (CAP + 1))
        started = time.monotonic()
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["big"], timeout_s=30, max_stdout_bytes=CAP)
        # Under the 30s timeout, with room for a loaded box (a spawn: 8-10s).
        assert time.monotonic() - started < 25
        assert exc.value.rc is None
        # The node ANSWERED (too much), so it is not a silent node -- node_sync
        # reads timed_out as unreachable -- but the command was killed mid-run
        # and may still be running there: a mutation must not be retried.
        assert exc.value.timed_out is False
        assert exc.value.over_cap is True
        assert exc.value.outcome_unknown is True
        assert exc.value.stderr_tail.splitlines()[0] == f"reply exceeded {CAP} bytes"
        assert exc.value.command_redacted[0] == "ssh"
        (proc,) = spawned
        assert proc.poll() is not None
        (line,) = [r.getMessage() for r in caplog.records if r.name == "magent.nodes"]
        assert line.startswith(f"node call reply exceeded {CAP} bytes: ssh ")

    def test_a_real_over_cap_error_is_a_failed_node_not_an_unreachable_one(
        self, fake_ssh
    ):
        # node_sync's own pin builds its RemoteError by hand; this one is what
        # _spawn really raises, so a flag the over-cap raise grows (timed_out)
        # cannot silently turn an over-cap pull into "unreachable".
        from magent import node_sync

        fake_ssh.set_reply("big", stdout="x" * (CAP + 1))
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["big"], timeout_s=30, max_stdout_bytes=CAP)
        assert node_sync._classify(exc.value)[0] == node_sync.FAILED

    def test_a_quiet_call_over_the_cap_logs_nothing(self, fake_ssh, caplog):
        caplog.set_level(logging.WARNING, logger="magent.nodes")
        fake_ssh.set_reply("big", stdout="x" * (CAP + 1))
        with pytest.raises(RemoteError, match="reply exceeded"):
            remote_mux.run(
                NODE, ["big"], timeout_s=30, max_stdout_bytes=CAP, quiet=True
            )
        assert [r for r in caplog.records if r.name == "magent.nodes"] == []

    def test_a_reply_exactly_at_the_cap_is_returned_intact(self, fake_ssh):
        body = "".join(chr(ord("a") + i % 26) for i in range(CAP))
        fake_ssh.set_reply("exact", stdout=body)
        result = remote_mux.run(NODE, ["exact"], timeout_s=30, max_stdout_bytes=CAP)
        assert result.returncode == 0
        assert result.stdout == body.encode("ascii")

    def test_a_child_that_never_exits_is_cut_off_by_the_cap_not_the_timeout(
        self, fake_ssh, spawned
    ):
        fake_ssh.set_mode("flood")
        started = time.monotonic()
        with pytest.raises(RemoteError, match=f"reply exceeded {CAP} bytes") as exc:
            remote_mux.run(NODE, ["flood"], timeout_s=60, max_stdout_bytes=CAP)
        assert time.monotonic() - started < 15
        assert exc.value.rc is None
        (proc,) = spawned
        assert proc.poll() is not None

    def test_a_large_stdin_and_a_cap_sized_reply_do_not_deadlock(self, fake_ssh):
        payload = bytes(range(256)) * (4 * 1024 * 1024 // 256)
        body = "y" * CAP
        fake_ssh.set_reply("echo", stdout=body)
        started = time.monotonic()
        result = remote_mux.run(
            NODE,
            ["echo"],
            timeout_s=30,
            input_bytes=payload,
            max_stdout_bytes=CAP,
        )
        assert time.monotonic() - started < 15
        assert result.stdout == body.encode("ascii")
        (call,) = fake_ssh.calls()
        assert call.stdin == payload

    @pytest.mark.usefixtures("stepped_clock")
    def test_the_over_cap_error_keeps_what_the_child_said_on_stderr(self, fake_ssh):
        # The likely cause of a flood is the child's last words before it.
        # The stepped clock orders them before the cap on every platform.
        fake_ssh.set_reply("flood", stderr="boom: disk full\n")
        fake_ssh.set_mode("flood")
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["flood"], timeout_s=60, max_stdout_bytes=CAP)
        lines = exc.value.stderr_tail.splitlines()
        assert lines[0] == f"reply exceeded {CAP} bytes"
        assert "boom: disk full" in lines[1:]

    def test_the_fakes_pause_puts_its_last_words_before_the_flood(self, fake_ssh):
        # On the real clock this time: the fake's pause after its words
        # (0722571) is what orders them before the cap. Without it, Windows'
        # clock before Python 3.13 (15.6 ms ticks) stamps the words' read and
        # the cap alike, and a tie is after -- the words would be lost.
        fake_ssh.set_reply("flood", stderr="boom: disk full\n")
        fake_ssh.set_mode("flood")
        with pytest.raises(RemoteError) as exc:
            remote_mux.run(NODE, ["flood"], timeout_s=60, max_stdout_bytes=CAP)
        lines = exc.value.stderr_tail.splitlines()
        assert lines[0] == f"reply exceeded {CAP} bytes"
        assert "boom: disk full" in lines[1:]

    def _flood_past_a_held_stderr(
        self, tmp_path, said: str = "boom: disk full\n"
    ) -> tuple[RemoteError, float]:
        """_HELD_STDERR_CHILD's over-cap error after it said ``said``, and how
        long it took. The teardown kills the grandchild's own pid, once, and
        only if the grandchild wrote it."""
        pidfile = tmp_path / "grandchild.pid"
        started = time.monotonic()
        try:
            with pytest.raises(RemoteError) as exc:
                remote_mux._spawn(
                    [sys.executable, "-c", _HELD_STDERR_CHILD, str(pidfile), said],
                    timeout_s=60,
                    input_bytes=None,
                    check=True,
                    shown=("child",),
                    label="test child",
                    quiet=True,
                    max_stdout_bytes=CAP,
                )
            elapsed = time.monotonic() - started
        finally:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGTERM)
        return exc.value, elapsed

    def test_the_stderr_wait_after_the_cap_is_bounded_by_the_reap(self, tmp_path):
        # A grandchild still holds stderr, so it never ends: the over-cap path
        # must give up after the reap bound, not wait out the grandchild's 90s.
        error, elapsed = self._flood_past_a_held_stderr(tmp_path)
        assert error.stderr_tail.splitlines()[0] == f"reply exceeded {CAP} bytes"
        assert elapsed < 20

    def test_a_stderr_held_open_still_hands_over_the_childs_words(self, tmp_path):
        # The words were read before the cap; only the stream's END waits on
        # the grandchild. Dropping them made the error depend on how fast some
        # other process exits -- the fake ssh's flake on a loaded Windows box,
        # where kill() takes cmd.exe and the interpreter behind it holds stderr.
        error, _ = self._flood_past_a_held_stderr(tmp_path)
        assert "boom: disk full" in error.stderr_tail.splitlines()[1:]

    @pytest.fixture(
        params=["as-it-comes", "pipe-closed-first", "kill-read-first", "main-late"]
    )
    def kill_order(self, request, monkeypatch) -> str:
        """What comes first after the cap. ``pipe-closed-first`` holds the kill
        back, so the child always writes into the pipe the reader closed first
        -- the order a loaded box produced, where the child's words must still
        be just what it said. ``kill-read-first`` lets the kill land in full
        before _spawn goes on: a stream the kill ended has been read to its
        end, and looks just like one that ended on its own to any question
        asked after the kill. ``main-late`` holds _spawn back once the cap is
        passed, before it kills anything: a writer that dies at the closed
        pipe has ended its stream ON ITS OWN by then -- after the cap, which
        no question about "ended yet?" can tell from before it. Returns the
        order's name, for a pin whose words exist only when the kill waits."""
        kill = remote_mux._kill
        if request.param == "pipe-closed-first":

            def late_kill(proc: subprocess.Popen[bytes]) -> None:
                time.sleep(1.5)
                kill(proc)

            monkeypatch.setattr(remote_mux, "_kill", late_kill)
        elif request.param == "kill-read-first":

            def settled_kill(proc: subprocess.Popen[bytes]) -> None:
                kill(proc)
                time.sleep(0.5)

            monkeypatch.setattr(remote_mux, "_kill", settled_kill)
        elif request.param == "main-late":
            finish = remote_mux._finish

            def late_finish(
                proc: subprocess.Popen[bytes],
                out: remote_mux._Drain,
                err: remote_mux._Drain,
                timeout_s: float,
            ) -> bool:
                done = finish(proc, out, err, timeout_s)
                if out.over:
                    time.sleep(1.0)
                return done

            monkeypatch.setattr(remote_mux, "_finish", late_finish)
        return request.param

    @pytest.mark.usefixtures("kill_order")
    def test_a_stderr_held_open_mid_line_never_hands_over_the_fragment(self, tmp_path):
        # The stream is still open, so its last line may be half-written: only
        # whole lines are the child's words -- the log's; the row is the cap.
        # The half line is cut from the words, never lost: after_cap has it.
        error, _ = self._flood_past_a_held_stderr(
            tmp_path, said="boom: disk full\nwriting blo"
        )
        lines = error.stderr_tail.splitlines()
        assert lines[0] == f"reply exceeded {CAP} bytes"
        assert "boom: disk full" in lines[1:]
        assert "writing blo" not in error.stderr_tail
        assert "writing blo" in error.after_cap
        assert launch._node_error_text(error) == f"reply exceeded {CAP} bytes"

    @pytest.mark.usefixtures("kill_order")
    def test_a_stderr_held_open_before_a_whole_line_gives_no_reason(self, tmp_path):
        # No line has ended yet: the cap is the whole story, never a fragment.
        error, _ = self._flood_past_a_held_stderr(tmp_path, said="writing blo")
        assert error.stderr_tail == f"reply exceeded {CAP} bytes"
        assert "writing blo" in error.after_cap
        assert launch._node_error_text(error) == f"reply exceeded {CAP} bytes"

    @staticmethod
    def _flood_past_a_plain_stderr(said: str, ending: str) -> RemoteError:
        """_PLAIN_STDERR_CHILD's over-cap error after it said ``said`` and
        ended as ``ending``. The base interpreter, for the reason pin (c)
        gives."""
        python = getattr(sys, "_base_executable", sys.executable)
        with pytest.raises(RemoteError) as exc:
            remote_mux._spawn(
                [python, "-I", "-c", _PLAIN_STDERR_CHILD, said, ending],
                timeout_s=60,
                input_bytes=None,
                check=True,
                shown=("child",),
                label="test child",
                quiet=True,
                max_stdout_bytes=CAP,
            )
        assert exc.value.over_cap
        return exc.value

    @pytest.mark.parametrize(
        "ending", ["killed", "dies-at-the-pipe", "complains-at-the-pipe"]
    )
    def test_a_stderr_that_ended_after_the_cap_never_hands_over_the_fragment(
        self, kill_order, ending
    ):
        # No grandchild: the stream ends after the cap, by the kill (as ssh's
        # own does) or by the writer at the pipe the cap closed -- dying, or
        # complaining first. None is the end of the child's saying -- it was
        # cut off wherever it was -- so the half line goes just as from a
        # stream still open, and a complaint about the closed pipe, a whole
        # line or not, is no reason either: the log's, never the row's.
        error = self._flood_past_a_plain_stderr("boom: disk full\nwriting blo", ending)
        lines = error.stderr_tail.splitlines()
        assert lines[0] == f"reply exceeded {CAP} bytes"
        assert "boom: disk full" in lines[1:]
        assert "writing blo" not in error.stderr_tail
        assert "writing blo" in error.after_cap
        assert "Broken pipe" not in error.stderr_tail
        assert launch._node_error_text(error) == f"reply exceeded {CAP} bytes"
        if ending == "complains-at-the-pipe" and kill_order in _KILL_WAITS:
            assert _COMPLAINT in str(error)  # what launch logs

    def test_an_error_printed_after_a_big_stdout_is_the_logs_not_the_rows(
        self, kill_order
    ):
        # Nothing said before the flood, a whole line after it: the reason is
        # the cap alone, and the words are still in the log's copy.
        error = self._flood_past_a_plain_stderr("", "complains-at-the-pipe")
        assert error.stderr_tail == f"reply exceeded {CAP} bytes"
        assert launch._node_error_text(error) == f"reply exceeded {CAP} bytes"
        if kill_order in _KILL_WAITS:
            assert _COMPLAINT in str(error)

    @pytest.mark.parametrize(
        "ending", ["killed", "dies-at-the-pipe", "complains-at-the-pipe"]
    )
    @pytest.mark.usefixtures("stepped_clock")
    def test_a_stderr_whose_end_ties_the_cap_is_trimmed(self, ending):
        # A coarse clock (Windows' before Python 3.13 ticks every 15.6 ms)
        # stamps the cap and the stream's end alike. Which came first is then
        # unknown, and a tie trims. Under the stepped clock the words read
        # first come before the cap, and the end -- or a complaint at the
        # pipe -- ties it.
        error = self._flood_past_a_plain_stderr("boom: disk full\nwriting blo", ending)
        assert error.stderr_tail.splitlines()[0] == f"reply exceeded {CAP} bytes"
        assert "boom: disk full" in error.stderr_tail.splitlines()[1:]
        assert "writing blo" not in error.stderr_tail
        assert "writing blo" in error.after_cap
        assert "Broken pipe" not in error.stderr_tail

    def test_a_stderr_that_ended_keeps_its_last_line_without_a_newline(self):
        # A stream that ended BEFORE the cap was not cut off mid-write, so its
        # last line is whole even unterminated: any other is trimmed. The child
        # pauses after closing it, so the stream has ended well before the
        # flood can reach the cap: the pause sets the order, not a race. The
        # base interpreter, not sys.executable: on Windows that is a venv
        # launcher holding its own copy of the pipe, so the stream would end
        # only once the kill reached through it.
        child = (
            "import os, sys, time\n"
            "sys.stderr.write('boom: disk full')\n"
            "sys.stderr.flush()\n"
            "os.close(2)\n"
            "time.sleep(0.3)\n"
            "block = b'x' * 65536\n"
            "while True:\n"
            "    sys.stdout.buffer.write(block)\n"
            "    sys.stdout.flush()\n"
        )
        python = getattr(sys, "_base_executable", sys.executable)
        with pytest.raises(RemoteError) as exc:
            remote_mux._spawn(
                [python, "-I", "-c", child],
                timeout_s=60,
                input_bytes=None,
                check=True,
                shown=("child",),
                label="test child",
                quiet=True,
                max_stdout_bytes=CAP,
            )
        assert exc.value.over_cap
        assert exc.value.stderr_tail.splitlines()[1:] == ["boom: disk full"]
        assert launch._node_error_text(exc.value) == f"reply exceeded {CAP} bytes"

    def test_the_drain_hands_over_what_arrived_before_the_stream_ends(self):
        # A data() taken mid-read is what has arrived, and the read goes on
        # from empty: exactly the cap (16 bytes) is held first, so a drain
        # that kept counting the handed-over bytes would trim past its last
        # chunk.
        r, w = os.pipe()
        drain = remote_mux._Drain(os.fdopen(r, "rb"), 16, tail=True)
        drain.start()
        try:
            os.write(w, b"boom: disk full\n")
            deadline = time.monotonic() + 5
            while drain._held < 16 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert drain.is_alive()
            assert drain.data() == b"boom: disk full\n"
            os.write(w, b"more\n")
        finally:
            os.close(w)
        drain.join(5)
        assert not drain.is_alive()
        assert drain.data() == b"more\n"

    def test_the_drain_parts_what_it_holds_by_when_each_read_came(self):
        # Each read carries its own time, so what came before a moment and
        # what came at or after it part cleanly -- one stamp for the whole
        # buffer could not -- and the tail's cap (4 bytes) trims the oldest
        # bytes first. The sleeps outlast a coarse clock's tick.
        r, w = os.pipe()
        drain = remote_mux._Drain(os.fdopen(r, "rb"), 4, tail=True)
        drain.start()
        try:
            os.write(w, b"aaa")
            deadline = time.monotonic() + 5
            while drain._held < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)
            at = time.monotonic()
            time.sleep(0.05)
            os.write(w, b"bbb")
        finally:
            os.close(w)
        drain.join(5)
        assert not drain.is_alive()
        assert drain.split(at) == (b"a", b"bbb")
        assert drain.data() == b""

    def test_a_read_stamped_the_same_instant_as_the_cap_counts_as_after(
        self, monkeypatch
    ):
        # A coarse clock (Windows' before Python 3.13) can stamp a read and
        # the cap alike. Which came first is then unknown, and unknown is
        # after: a line left out of the reason, never another's kept in it.
        monkeypatch.setattr(
            remote_mux, "time", types.SimpleNamespace(monotonic=lambda: 7.0)
        )
        r, w = os.pipe()
        drain = remote_mux._Drain(os.fdopen(r, "rb"), 16, tail=True)
        drain.start()
        try:
            os.write(w, b"boom: disk full\n")
        finally:
            os.close(w)
        drain.join(5)
        assert not drain.is_alive()
        assert drain.split(7.0) == (b"", b"boom: disk full\n")

    def test_the_drain_drops_what_it_held_once_over_the_cap(self):
        # Two writes, so the first cap's worth is HELD before the byte that
        # tips it over arrives: a drain that kept its chunks would hand
        # them back.
        cap = 1024
        r, w = os.pipe()
        drain = remote_mux._Drain(os.fdopen(r, "rb"), cap, tail=False)
        drain.start()
        try:
            os.write(w, b"a" * cap)
            deadline = time.monotonic() + 5
            while drain._held < cap and time.monotonic() < deadline:
                time.sleep(0.01)
            assert drain._held == cap
            os.write(w, b"b")
        finally:
            os.close(w)
        drain.join(5)
        assert not drain.is_alive()
        assert drain.over
        assert drain.data() == b""

    def test_run_script_hands_its_cap_to_run(self, fake_ssh):
        fake_ssh.set_reply("bash -s", stdout="x" * (CAP + 1))
        with pytest.raises(RemoteError, match=f"reply exceeded {CAP} bytes"):
            remote_mux.run_script(
                NODE, "sample", [], timeout_s=30, max_stdout_bytes=CAP
            )


class TestTheScriptsShip:
    def test_a_script_loads_by_name(self):
        text = node_scripts.script("sample")
        assert text.startswith("#!/usr/bin/env bash\n")
        # The run_script contract: the LAST line hands the rest of stdin
        # (the sentinel + payload) to main instead of executing it.
        assert text.rstrip("\n").splitlines()[-1] == 'main "$@"; exit $?'

    def test_an_unknown_script_is_a_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            node_scripts.script("no_such_script")

    @pytest.mark.parametrize("name", ["./lib", "sample/../lib", "../x", "", "a-b"])
    def test_the_loader_takes_only_a_plain_script_name(self, name):
        with pytest.raises(ValueError, match="is not a script name"):
            node_scripts.script(name)

    def test_an_include_line_is_replaced_by_that_file(self):
        # One script travels over stdin, so shared functions are inlined at
        # load time -- the node never sources a file.
        text = node_scripts.script("sample")
        assert "# @include" not in text
        assert "magent_sample()" in text
        assert "magent_payload()" in text

    def test_the_library_never_calls_main(self):
        # lib.sh is include-only: a `main` call in it would run before the
        # including script's own main.
        lib = node_scripts.script("lib")
        assert 'main "$@"' not in lib
        assert "# @include" not in lib

    def test_the_library_takes_the_socket_as_a_required_first_argument(self):
        lib = node_scripts.script("lib")
        assert 'MAGENT_SOCKET="${1:?' in lib
        assert "\nshift\n" in lib

    def test_every_script_includes_the_library(self):
        # The socket convention lives in lib.sh; an ENTRY script without it
        # would read the socket as its own first argument. Non-entry scripts
        # (sourced libraries, files run by something other than run_script)
        # are listed, with reasons, in node_scripts.NON_ENTRY_SCRIPTS.
        names = [
            p.name.removesuffix(".sh")
            for p in resources.files("magent.node_scripts").iterdir()
            if p.name.endswith(".sh") and p.name not in node_scripts.NON_ENTRY_SCRIPTS
        ]
        assert names
        for name in names:
            assert "\n# @include lib.sh\n" in node_scripts._read(name), name

    def test_every_non_entry_script_exists(self):
        # A stale name in the set would silently exempt nothing -- or a
        # future file that happens to reuse it.
        shipped = {
            p.name
            for p in resources.files("magent.node_scripts").iterdir()
            if p.name.endswith(".sh")
        }
        assert "lib.sh" in node_scripts.NON_ENTRY_SCRIPTS
        assert shipped >= node_scripts.NON_ENTRY_SCRIPTS

    def test_no_script_names_the_socket_itself(self):
        # DECISION-3/26 ii: the socket's one owner is attach_client.TMUX_SOCKET
        # (remote_mux.SOCKET); a script only ever says "$MAGENT_SOCKET". Every
        # file is scanned, non-entry scripts included.
        for p in resources.files("magent.node_scripts").iterdir():
            if not p.name.endswith(".sh"):
                continue
            text = p.read_text(encoding="utf-8")
            assert set(re.findall(r"-L\s+(\S+)", text)) <= {'"$MAGENT_SOCKET"'}, p.name
            assert f"-L {remote_mux.SOCKET}" not in text, p.name

    def test_an_include_is_one_level_deep(self, monkeypatch):
        files = {"a": "x\n# @include b.sh\ny\n", "b": "# @include c.sh\n"}
        monkeypatch.setattr(node_scripts, "_read", files.__getitem__)
        with pytest.raises(ValueError, match="nested") as exc:
            node_scripts.script("a")
        # The message names the file whose include nests.
        assert "b.sh" in str(exc.value)

    @pytest.mark.parametrize("second", ["b.sh", "b"])
    def test_a_file_included_twice_is_refused(self, monkeypatch, second):
        # lib.sh's top level shifts $1 off: a second copy would shift again,
        # and MAGENT_SOCKET would silently become the caller's first argument.
        files = {"a": f"# @include b.sh\nx\n# @include {second}\n", "b": "y\n"}
        monkeypatch.setattr(node_scripts, "_read", files.__getitem__)
        with pytest.raises(ValueError, match="more than once") as exc:
            node_scripts.script("a")
        assert "a.sh" in str(exc.value)
        assert "b.sh" in str(exc.value)

    def test_no_packaged_script_carries_a_carriage_return(self):
        # bash on the node reads `\r` as part of every command. .gitattributes
        # pins *.sh to LF; this catches a checkout that ignored it. BYTES:
        # read_text() translates CRLF to LF, so a text read could never fail.
        scripts = [
            p
            for p in resources.files("magent.node_scripts").iterdir()
            if p.name.endswith(".sh")
        ]
        assert scripts
        for script in scripts:
            assert b"\r" not in script.read_bytes(), script.name

    def test_the_payload_sentinel_has_one_spelling(self):
        # lib.sh's magent_payload compares against a literal; remote_mux frames
        # with PAYLOAD_SENTINEL. A drift would make every payload vanish.
        lib = node_scripts.script("lib")
        body = re.search(r"^magent_payload\(\) \{\n(.*?)^\}", lib, re.M | re.S)
        assert body is not None
        assert f'[ "$line" = {remote_mux.PAYLOAD_SENTINEL} ]' in body.group(1)
        assert set(re.findall(r"__MAGENT_\w*?__", lib)) == {remote_mux.PAYLOAD_SENTINEL}

    @pytest.mark.skipif(
        not Path("/proc/loadavg").exists() or shutil.which("bash") is None,
        reason="sample.sh reads Linux /proc (the pool is Linux)",
    )
    def test_sample_prints_one_load_sample_under_real_bash(self, tmp_path):
        # A fake tmux on PATH: the real one is never resolved from a test.
        tmux = make_fake_ssh(tmp_path, name="tmux")
        tmux.set_reply("list-sessions", stdout="api: 1 windows\nweb: 1 windows\n")
        env = {**os.environ, "PATH": f"{tmux.base}{os.pathsep}{os.environ['PATH']}"}
        r = subprocess.run(
            # A socket that is NOT remote_mux.SOCKET: proves it is read, not baked in.
            ["bash", "-s", "--", "mgtest"],
            input=node_scripts.script("sample").encode("utf-8"),
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        sample = json.loads(r.stdout)
        assert set(sample) == {f.name for f in dataclasses.fields(LoadSample)}
        assert sample["my_sessions"] == 2
        assert sample["nproc"] >= 1
        assert sample["mem_total_mb"] > 0
        (call,) = tmux.calls()
        assert "-L mgtest list-sessions" in " ".join(call.argv)

    @pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("bash") is None,
        reason="needs a POSIX bash",
    )
    def test_a_script_without_the_socket_fails_loudly(self, tmp_path):
        tmux = make_fake_ssh(tmp_path, name="tmux")
        env = {**os.environ, "PATH": f"{tmux.base}{os.pathsep}{os.environ['PATH']}"}
        r = subprocess.run(
            ["bash", "-s", "--"],
            input=node_scripts.script("sample").encode("utf-8"),
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )
        assert r.returncode != 0
        assert b"tmux socket" in r.stderr
        assert tmux.calls() == []


class TestRunScript:
    def test_the_script_rides_stdin_to_bash_s(self, fake_ssh):
        remote_mux.run_script(NODE, "sample", ["--x", "a b"], timeout_s=30)
        (call,) = fake_ssh.calls()
        # Through run(), so inside the DECISION-9 bash -c wrapper too; the
        # socket is $1, before the caller's args (DECISION-26 ii).
        assert call.argv[-1] == "bash -c " + shlex.quote(
            shlex.join(["bash", "-s", "--", remote_mux.SOCKET, "--x", "a b"])
        )
        assert call.stdin == node_scripts.script("sample").encode("utf-8")

    def test_the_socket_is_passed_even_with_no_args(self, fake_ssh):
        remote_mux.run_script(NODE, "sample", [], timeout_s=30)
        (call,) = fake_ssh.calls()
        assert call.argv[-1] == "bash -c " + shlex.quote(
            shlex.join(["bash", "-s", "--", remote_mux.SOCKET])
        )

    def test_a_payload_follows_the_sentinel_line(self, fake_ssh):
        remote_mux.run_script(NODE, "sample", [], timeout_s=30, stdin=b'{"k": 1}')
        (call,) = fake_ssh.calls()
        assert call.stdin == (
            node_scripts.script("sample").encode("utf-8")
            + b"\n__MAGENT_PAYLOAD__\n"
            + b'{"k": 1}'
        )

    def test_the_wire_carries_no_carriage_return(self, fake_ssh):
        # What ssh actually READ, script and payload framing both: bash on the
        # node would take a `\r` as part of every command.
        remote_mux.run_script(NODE, "sample", [], timeout_s=30, stdin=b'{"k": 1}')
        (call,) = fake_ssh.calls()
        assert call.stdin
        assert b"\r" not in call.stdin

    def test_a_secret_never_reaches_argv_the_error_or_the_log(self, fake_ssh):
        token = "ghp_FAKE0123456789TOKEN"
        fake_ssh.set_reply("bash -s", stderr="provision failed\n", rc=1)
        with pytest.raises(RemoteError) as exc:
            remote_mux.run_script(
                NODE,
                "sample",
                ["--user", "demo"],
                timeout_s=30,
                stdin=json.dumps({"gh": token}).encode("utf-8"),
            )
        calls = fake_ssh.calls()
        assert calls
        for call in calls:
            assert token not in " ".join(call.argv)
            assert token.encode("utf-8") in call.stdin
        assert token not in str(exc.value)
        assert token not in " ".join(exc.value.command_redacted)
        # The failure WAS logged: an empty sweep below would pass vacuously.
        assert (log.LOG_DIR / "nodes.log").exists()
        logfiles = list(log.LOG_DIR.glob("*.log*"))
        assert logfiles
        for logfile in logfiles:
            assert token not in logfile.read_text(encoding="utf-8", errors="replace")

    def test_the_timeout_is_mandatory_here_too(self):
        with pytest.raises(TypeError):
            remote_mux.run_script(NODE, "sample", [])

    @pytest.mark.parametrize("name", sorted(node_scripts.NON_ENTRY_SCRIPTS))
    def test_a_non_entry_script_is_refused_before_any_ssh(self, fake_ssh, name):
        with pytest.raises(ValueError, match="not a run_script entry point"):
            remote_mux.run_script(NODE, name.removesuffix(".sh"), [], timeout_s=30)
        assert fake_ssh.calls() == []

    def test_an_unknown_script_is_refused_before_any_ssh(self, fake_ssh):
        with pytest.raises(FileNotFoundError):
            remote_mux.run_script(NODE, "no_such_script", [], timeout_s=30)
        assert fake_ssh.calls() == []

    @pytest.mark.parametrize("name", ["./lib", "sample/../lib", "lib.sh", "Sample"])
    def test_a_name_that_is_not_a_script_name_is_refused_before_any_ssh(
        self, fake_ssh, name
    ):
        # "./lib" and "sample/../lib" both LOADED lib.sh and slipped past the
        # name-based non-entry check; the loader validates the name itself,
        # so it cannot reach outside the package either.
        with pytest.raises(ValueError, match="is not a script name"):
            remote_mux.run_script(NODE, name, [], timeout_s=30)
        assert fake_ssh.calls() == []

    @pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("bash") is None,
        reason="needs a POSIX bash",
    )
    def test_real_bash_hands_the_payload_to_the_script(self):
        # The wire assumption the whole protocol rests on: bash -s reads the
        # script from a pipe byte by byte, so `main` gets the rest of stdin --
        # and lib.sh's magent_payload finds the sentinel in it.
        body = (
            node_scripts.script("lib")
            + "main() { magent_payload; }\n"
            + 'main "$@"; exit $?\n'
        )
        r = subprocess.run(
            ["bash", "-s", "--", remote_mux.SOCKET],
            input=remote_mux._frame_script(body, b"line1\nline2"),
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert r.stdout == b"line1\nline2"

    @pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("bash") is None,
        reason="needs a POSIX bash",
    )
    @pytest.mark.parametrize(
        "tail",
        [b"", b"\nno sentinel here\n", b"\n__MAGENT_PAYLOAD__"],
        ids=["nothing-after-the-script", "no-sentinel", "sentinel-without-newline"],
    )
    def test_a_missing_sentinel_fails_loudly(self, tail):
        # Without the sentinel line the payload is not "empty", it is missing:
        # magent_payload must say so instead of handing main nothing, rc 0.
        body = (
            node_scripts.script("lib")
            + "main() { magent_payload; }\n"
            + 'main "$@"; exit $?\n'
        )
        r = subprocess.run(
            ["bash", "-s", "--", remote_mux.SOCKET],
            input=remote_mux._frame_script(body, None) + tail,
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert r.returncode != 0
        assert r.stdout == b""
        assert remote_mux.PAYLOAD_SENTINEL.encode("ascii") in r.stderr

    @pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("bash") is None,
        reason="needs a POSIX bash",
    )
    def test_an_empty_payload_after_the_sentinel_is_still_a_payload(self):
        body = (
            node_scripts.script("lib")
            + "main() { magent_payload; }\n"
            + 'main "$@"; exit $?\n'
        )
        r = subprocess.run(
            ["bash", "-s", "--", remote_mux.SOCKET],
            input=remote_mux._frame_script(body, b""),
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert (r.returncode, r.stdout) == (0, b"")


@pytest.fixture
def sentry_events(monkeypatch):
    """magent's REAL ``init_sentry`` over the real sentry-sdk, with three
    things changed, each isolating one thing: the in-memory ``_Capture``
    transport keeps events off the network (they land in this list);
    ``default_integrations=False`` keeps the SDK's process-global patches out
    of the rest of the run; and ``atexit.register`` is stubbed so no flush hook
    outlives the test. The global client is torn down afterwards, so no other
    test inherits it. Nothing else is isolated: init_sentry's own integrations
    load for real."""
    sentry_sdk = pytest.importorskip("sentry_sdk")
    transport_mod = pytest.importorskip("sentry_sdk.transport")
    events: list[dict[str, object]] = []

    class _Capture(transport_mod.Transport):
        def capture_envelope(self, envelope):
            event = envelope.get_event()
            if event is not None:
                events.append(event)

    real_init = sentry_sdk.init
    # default_integrations=False: the stdlib one patches subprocess.Popen for
    # the rest of the process (and cannot patch conftest's guarded Popen at
    # all); excepthook/argv/modules are process-global too. Frame locals are
    # the CLIENT's doing (its exception serializer), not an integration's, so
    # the reproduction stands; init_sentry's own integrations still load.
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        lambda **kw: real_init(**kw, transport=_Capture(), default_integrations=False),
    )
    # The transport and integrations above do not cover exit: init_sentry
    # registers a flush and the SDK its own atexit hook, and neither may
    # outlive this test.
    monkeypatch.setattr(atexit, "register", lambda *_a, **_k: None)
    try:
        yield events
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
        assert not sentry_sdk.get_client().is_active()


class TestASecretNeverReachesSentry:
    def test_a_failed_run_scripts_event_carries_no_payload(
        self, tmp_path, monkeypatch, sentry_events
    ):
        # The reviewer's reproduction: sentry-sdk 2.x ships frame locals by
        # default and scrubs by key NAME, so `stdin`/`input_bytes` -- holding
        # the payload -- rode along in the RemoteError's event verbatim.
        from magent.sentry import init_sentry

        init_sentry("https://example@o0.ingest.sentry.io/0")
        token = "ghp_DECOY1234"
        gone = str(tmp_path / "no-such-ssh.exe")
        monkeypatch.setattr("magent.remote_mux.find_ssh", lambda: gone)
        import sentry_sdk

        with pytest.raises(RemoteError) as exc:
            remote_mux.run_script(
                NODE,
                "sample",
                [],
                timeout_s=5,
                stdin=json.dumps({"gh": token}).encode("utf-8"),
            )
        sentry_sdk.capture_exception(exc.value)
        (event,) = sentry_events
        dumped = json.dumps(event, default=str)
        # The traceback WAS captured -- the frames are there, only their
        # locals are not -- so the absence below is not vacuous.
        assert "run_script" in dumped
        assert token not in dumped


class TestHasSession:
    def test_the_probe_is_an_exact_match_on_the_magent_socket(self, fake_ssh):
        remote_mux.has_session(NODE, "api")
        (call,) = fake_ssh.calls()
        # `=api` (DECISION-4): tmux PREFIX-matches a bare `-t api` against
        # `api-2`. Inside the DECISION-9 bash -c wrapper.
        assert call.argv[-1] == "bash -c 'tmux -L magent has-session -t =api'"

    @pytest.mark.parametrize(
        ("rc", "answer"), [(0, True), (1, False), (255, None), (127, None), (2, None)]
    )
    def test_only_tmuxs_own_no_is_false(self, fake_ssh, rc, answer):
        fake_ssh.set_reply("has-session", rc=rc)
        assert remote_mux.has_session(NODE, "api") is answer

    def test_a_hung_node_is_unknown_not_dead(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "PROBE_TIMEOUT_S", 1.0)
        assert remote_mux.has_session(NODE, "api") is None

    def test_no_ssh_client_is_unknown(self):
        assert remote_mux.has_session(NODE, "api") is None


class TestCapturePane:
    """``peek`` and ``sessions --json`` read a node session's pane with ONE
    bounded ssh call; a node that does not answer is "could not read", never
    a crash and never an empty pane."""

    def test_the_capture_targets_the_exact_session_on_the_magent_socket(self, fake_ssh):
        remote_mux.capture_pane(NODE, "api")
        (call,) = fake_ssh.calls()
        # `=api:` -- capture-pane takes a PANE target, where a bare `=api` is
        # no pane (see decoration_args), and `api` alone would prefix-match.
        assert call.argv[-1] == "bash -c 'tmux -L magent capture-pane -p -t =api:'"

    def test_the_pane_text_comes_back(self, fake_ssh):
        fake_ssh.set_reply("capture-pane", stdout="hello\nFable 5.1 · high\n")
        assert remote_mux.capture_pane(NODE, "api") == "hello\nFable 5.1 · high\n"

    @pytest.mark.parametrize("rc", [1, 255, 127])
    def test_a_failed_capture_is_none(self, fake_ssh, rc):
        fake_ssh.set_reply("capture-pane", stdout="partial", rc=rc)
        assert remote_mux.capture_pane(NODE, "api") is None

    def test_a_hung_node_is_none_within_the_probe_bound(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "PROBE_TIMEOUT_S", 1.0)
        started = time.monotonic()
        assert remote_mux.capture_pane(NODE, "api") is None
        assert time.monotonic() - started < 4.5

    def test_a_reply_past_the_cap_is_none(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("flood")
        monkeypatch.setattr(remote_mux, "CAPTURE_MAX_BYTES", 64 * 1024)
        assert remote_mux.capture_pane(NODE, "api") is None

    def test_no_ssh_client_is_none(self):
        assert remote_mux.capture_pane(NODE, "api") is None


class TestTheNumberReaders:
    # The readers are nodes' (the leaf owns the one load-sample parse);
    # remote_mux reaches them only through nodes._load_sample.
    def test_finite_takes_bare_numbers(self):
        assert nodes._finite(3) == 3.0
        assert nodes._finite(0.5) == 0.5

    @pytest.mark.parametrize("value", ["1.5", True, None, [1]])
    def test_finite_refuses_a_non_number_with_a_type_error(self, value):
        with pytest.raises(TypeError):
            nodes._finite(value)

    @pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
    def test_finite_refuses_a_non_finite_reading_with_a_value_error(self, value):
        with pytest.raises(ValueError, match="non-finite"):
            nodes._finite(value)

    def test_integral_takes_an_int_or_a_whole_float(self):
        assert nodes._integral(16) == 16
        assert nodes._integral(16.0) == 16
        assert type(nodes._integral(16.0)) is int

    @pytest.mark.parametrize("value", ["16", True, False, None])
    def test_integral_refuses_a_non_number_with_a_type_error(self, value):
        with pytest.raises(TypeError):
            nodes._integral(value)

    @pytest.mark.parametrize("value", [16.9, math.nan, math.inf])
    def test_integral_refuses_a_fraction_or_a_non_finite_float(self, value):
        with pytest.raises(ValueError, match="not a whole reading"):
            nodes._integral(value)

    def test_integral_refuses_an_int_too_large_for_a_float(self):
        # A count is scored as a float: bounding it here keeps the overflow
        # in the reader's refusal set instead of crashing score_node.
        with pytest.raises(OverflowError):
            nodes._integral(10**400)


class TestSample:
    def test_the_node_answers_one_load_sample(self, fake_ssh):
        fake_ssh.set_reply(
            "bash -s",
            stdout=(
                '{"ts": 1727200000, "nproc": 16, "load1": 0.5, "load5": 1.25, '
                '"load15": 2.0, "mem_total_mb": 64000, "mem_avail_mb": 48000, '
                '"my_sessions": 3}\n'
            ),
        )
        assert remote_mux.sample(NODE) == LoadSample(
            ts=1727200000.0,
            nproc=16,
            load1=0.5,
            load5=1.25,
            load15=2.0,
            mem_total_mb=64000,
            mem_avail_mb=48000,
            my_sessions=3,
        )
        (call,) = fake_ssh.calls()
        assert call.stdin == node_scripts.script("sample").encode("utf-8")

    def test_garbage_is_a_remote_error_not_a_crash(self, fake_ssh):
        fake_ssh.set_reply("bash -s", stdout="bash: awk: command not found\n")
        with pytest.raises(RemoteError, match="not a load sample") as exc:
            remote_mux.sample(NODE)
        # A bounded head of what came back: the likely real cause (a .bashrc
        # banner on stdout) is otherwise only "Extra data: line 2".
        assert "got b'bash: awk: command not found\\n'" in exc.value.stderr_tail
        # rc 0: the node answered; the answer was malformed.
        assert exc.value.rc == 0

    # Refused before json parses it, whatever json would do with it on this
    # stack: raise (either class), or -- one level past the bound, beside a
    # good sample's fields -- parse it whole. Far inside the reply cap, and
    # still the node's bad answer.
    @pytest.mark.parametrize(
        "stdout",
        [
            pytest.param("[" * 200_000, id="200k-open"),
            pytest.param(
                '{"ts": 1727200000, "nproc": 16, "load1": 0.5, "load5": 1.25, '
                '"load15": 2.0, "mem_total_mb": 64000, "mem_avail_mb": 48000, '
                '"my_sessions": 3, "junk": ' + "[" * 64 + "]" * 64 + "}",
                id="65-deep-beside-a-good-sample",
            ),
        ],
    )
    def test_a_reply_nested_too_deeply_is_a_remote_error_not_a_crash(
        self, fake_ssh, stdout
    ):
        fake_ssh.set_reply("bash -s", stdout=stdout)
        with pytest.raises(RemoteError, match="not a load sample") as exc:
            remote_mux.sample(NODE)
        assert isinstance(exc.value, RemoteError), repr(exc.value)
        assert "not a load sample" in exc.value.stderr_tail
        assert exc.value.rc == 0
        assert exc.value.stderr_tail.startswith(
            "not a load sample: nested deeper than 64 levels; got b'"
        )

    def test_the_head_of_what_came_back_is_bounded(self, fake_ssh):
        fake_ssh.set_reply("bash -s", stdout="x" * 5000)
        with pytest.raises(RemoteError, match="not a load sample") as exc:
            remote_mux.sample(NODE)
        assert "x" * 200 in exc.value.stderr_tail
        assert "x" * 201 not in exc.value.stderr_tail

    @pytest.mark.parametrize(
        "field",
        [
            # 1e400 parses to inf; _integral refuses it before any int()
            # conversion ("ValueError: not a whole reading: inf").
            '"nproc": 1e400',
            # A 401-digit integer: float() of it is an OverflowError, an
            # ArithmeticError and not a ValueError. It reaches sample()'s
            # OverflowError catch from a float field (_finite) and from a
            # count field (_integral bounds a count by the same float()).
            '"ts": 1' + "0" * 400,
            '"mem_avail_mb": 1' + "0" * 400,
            # The int fields are as strict as the float ones: no fraction, no
            # bool (json `true` is a Python bool, and bool is an int).
            '"nproc": 16.9',
            '"nproc": true',
            '"my_sessions": "3"',
            # A numeric string is not a reading either -- sample.sh prints
            # bare numbers.
            '"load1": "0.5"',
            '"load1": false',
        ],
        ids=[
            "infinite-count",
            "float-overflow",
            "count-overflow",
            "fractional-count",
            "bool-count",
            "string-count",
            "string-reading",
            "bool-reading",
        ],
    )
    def test_a_malformed_number_is_not_a_load_sample(self, monkeypatch, field):
        # This is a parsing test, not a transport test: no fake ssh is
        # spawned. run_script is stubbed to hand sample() the malformed
        # stdout directly, so the OverflowError/ValueError/TypeError catch
        # inside sample() is exercised without a subprocess round trip.
        good = {
            "ts": "1727200000",
            "nproc": "16",
            "load1": "0.5",
            "load5": "1.25",
            "load15": "2.0",
            "mem_total_mb": "64000",
            "mem_avail_mb": "48000",
            "my_sessions": "3",
        }
        key = field.split(":", 1)[0].strip('"')
        body = ", ".join(field if k == key else f'"{k}": {v}' for k, v in good.items())
        stdout = ("{" + body + "}\n").encode("utf-8")

        def fake_run_script(
            node: Node, script: str, args: list[str], *, timeout_s: float, stdin=None
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess([], 0, stdout, b"")

        monkeypatch.setattr(remote_mux, "run_script", fake_run_script)
        with pytest.raises(RemoteError, match="not a load sample"):
            remote_mux.sample(NODE)

    def test_an_unreachable_node_is_a_remote_error(self, fake_ssh):
        fake_ssh.set_reply("bash -s", stderr="ssh: connect: refused\n", rc=255)
        with pytest.raises(RemoteError) as exc:
            remote_mux.sample(NODE)
        assert exc.value.rc == 255

    @pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
    def test_a_non_finite_reading_is_not_a_load_sample(self, fake_ssh, bad):
        fake_ssh.set_reply(
            "bash -s",
            stdout=(
                f'{{"ts": 1727200000, "nproc": 16, "load1": {bad}, "load5": 1.25, '
                f'"load15": 2.0, "mem_total_mb": 64000, "mem_avail_mb": 48000, '
                f'"my_sessions": 3}}\n'
            ),
        )
        with pytest.raises(RemoteError, match="not a load sample"):
            remote_mux.sample(NODE)

    def test_the_errors_command_is_the_script_call_redacted(self, fake_ssh):
        # Named the way run() names it: `ssh`, not this PC's client path; the
        # one bash -c remote string (not its characters); stdin by length.
        fake_ssh.set_reply("bash -s", stdout="[]\n")
        with pytest.raises(RemoteError) as exc:
            remote_mux.sample(NODE)
        shown = exc.value.command_redacted
        assert shown[0] == "ssh"
        assert shown[-2] == "bash -c " + shlex.quote(
            shlex.join(["bash", "-s", "--", remote_mux.SOCKET])
        )
        script_len = len(node_scripts.script("sample").encode("utf-8"))
        assert shown[-1] == f"<stdin: {script_len} bytes>"


class TestWhichReposMakeTheProject:
    def test_a_repo_project_is_itself(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert remote_mux.repo_paths(tmp_path) == [tmp_path]

    def test_a_workspace_is_its_child_repos_in_name_order(self, tmp_path):
        for name in ("web", "api", "notes"):
            (tmp_path / name).mkdir()
        (tmp_path / "web" / ".git").mkdir()
        (tmp_path / "api" / ".git").mkdir()
        assert remote_mux.repo_paths(tmp_path) == [tmp_path / "api", tmp_path / "web"]

    def test_a_folder_with_no_repo_is_empty(self, tmp_path):
        (tmp_path / "notes").mkdir()
        assert remote_mux.repo_paths(tmp_path) == []

    def test_a_missing_folder_is_empty(self, tmp_path):
        assert remote_mux.repo_paths(tmp_path / "gone") == []

    def test_an_unreadable_folder_is_a_remote_error_naming_it(
        self, tmp_path, monkeypatch
    ):
        # Every failure this module reports is a RemoteError; a bare
        # PermissionError would escape callers that catch only that.
        def denied(self):
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "iterdir", denied)
        with pytest.raises(RemoteError) as exc:
            remote_mux.repo_paths(tmp_path)
        assert exc.value.rc is None
        # The folder is the user's own configured project, so it is named;
        # the OS's words are not ours, so only their class is.
        assert exc.value.stderr_tail == f"cannot read {tmp_path} (PermissionError)"
        assert "Permission denied" not in str(exc.value)
        logged = (log.LOG_DIR / "nodes.log").read_text(encoding="utf-8")
        (line,) = [ln for ln in logged.splitlines() if "repo lookup failed" in ln]
        assert "WARNING" in line
        assert "Permission denied" in line

    def test_an_error_with_no_os_words_is_named_by_its_class(
        self, tmp_path, monkeypatch
    ):
        # An OSError with no strerror is named by its class too; its str()
        # (which can name another path) goes to the log.
        def broken(self):
            raise OSError(r"C:\Users\demo\ws: gone")

        monkeypatch.setattr(Path, "iterdir", broken)
        with pytest.raises(RemoteError) as exc:
            remote_mux.repo_paths(tmp_path)
        assert exc.value.stderr_tail == f"cannot read {tmp_path} (OSError)"
        assert "ws: gone" not in str(exc.value)
        logged = (log.LOG_DIR / "nodes.log").read_text(encoding="utf-8")
        assert r"C:\Users\demo\ws: gone" in logged

    def test_a_workspace_repo_that_cannot_be_read_fails_it_not_left_out(
        self, tmp_path, monkeypatch
    ):
        # Python 3.14's Path.exists reads an unreadable .git as "no repo":
        # the workspace would come up without it and say nothing.
        for name in ("api", "web"):
            (tmp_path / name / ".git").mkdir(parents=True)
        deny_stat(monkeypatch, tmp_path / "web" / ".git")
        with pytest.raises(RemoteError) as exc:
            remote_mux.repo_paths(tmp_path)
        assert exc.value.rc is None
        assert exc.value.stderr_tail == f"cannot read {tmp_path} (PermissionError)"
        assert "Permission denied" not in str(exc.value)

    def test_a_repo_whose_git_cannot_be_read_is_an_error_not_no_repo(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / ".git").mkdir()
        deny_stat(monkeypatch, tmp_path / ".git")
        with pytest.raises(RemoteError) as exc:
            remote_mux.repo_paths(tmp_path)
        assert exc.value.stderr_tail == f"cannot read {tmp_path} (PermissionError)"
        assert "Permission denied" not in str(exc.value)

    def test_a_drive_that_is_not_ready_is_an_error_not_empty(
        self, tmp_path, monkeypatch
    ):
        # EIO (or Windows' ERROR_NOT_READY) says nothing about what is
        # there; only "no such entry" is empty.
        deny_stat(monkeypatch, tmp_path / ".git", code=errno.EIO, winerror=21)
        with pytest.raises(RemoteError):
            remote_mux.repo_paths(tmp_path)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
    def test_a_real_unsearchable_workspace_repo_fails_it(self, tmp_path):
        if os.geteuid() == 0:
            pytest.skip("root searches a mode-0 folder: no EACCES to provoke")
        for name in ("api", "web"):
            (tmp_path / name / ".git").mkdir(parents=True)
        (tmp_path / "web").chmod(0)
        try:
            with pytest.raises(RemoteError) as exc:
                remote_mux.repo_paths(tmp_path)
        finally:
            (tmp_path / "web").chmod(0o700)
        assert exc.value.stderr_tail == f"cannot read {tmp_path} (PermissionError)"
        assert "Permission denied" not in str(exc.value)


@needs_git
class TestTheLocalTreeIsReadNotChanged:
    """D7's inputs, read from REAL git. The fixture builds the repos; the
    product only reads them."""

    @pytest.fixture(autouse=True)
    def _isolated_git(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        # A repo search must stop at tmp_path, whatever encloses it.
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    def test_a_clean_pushed_clone(self, tmp_path):
        origin, clone = make_origin_and_clone(tmp_path)
        state = remote_mux.git_state(clone)
        assert Path(state.url).resolve() == origin.resolve()
        assert (
            state.branch,
            state.dirty,
            state.unpushed,
            state.detached,
            state.no_commits,
        ) == ("main", False, False, False, False)

    def test_an_uncommitted_edit_is_dirty(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        (clone / "README.md").write_text("changed\n", encoding="utf-8")
        state = remote_mux.git_state(clone)
        assert state.dirty
        assert not state.unpushed

    def test_an_untracked_file_is_dirty_too(self, tmp_path):
        # It would not be on the node either: origin never saw it.
        _, clone = make_origin_and_clone(tmp_path)
        (clone / "notes.txt").write_text("x\n", encoding="utf-8")
        assert remote_mux.git_state(clone).dirty

    def test_a_local_commit_is_unpushed(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        commit(clone, name="b.txt", text="b\n", message="second")
        state = remote_mux.git_state(clone)
        assert state.unpushed
        assert not state.dirty

    def test_a_branch_that_was_never_pushed_is_unpushed(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        git(clone, "switch", "-q", "-c", "feat/x")
        state = remote_mux.git_state(clone)
        assert (state.branch, state.unpushed) == ("feat/x", True)

    def test_a_detached_head_has_no_branch(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        git(clone, "checkout", "-q", "--detach")
        state = remote_mux.git_state(clone)
        assert (state.detached, state.branch, state.unpushed) == (True, "", False)

    def test_a_repo_without_origin_has_an_empty_url(self, tmp_path):
        repo = tmp_path / "solo"
        repo.mkdir()
        git(repo, "init", "-q")
        commit(repo)
        state = remote_mux.git_state(repo)
        assert (state.url, state.unpushed) == ("", False)

    def test_a_repo_with_no_commits_reads_without_error(self, tmp_path):
        # An unborn branch still NAMES a branch: HEAD is a symbolic ref to a
        # ref that does not exist yet. Not detached, and with no origin there
        # is nothing to be ahead of.
        repo = tmp_path / "empty"
        repo.mkdir()
        git(repo, "init", "-q")
        state = remote_mux.git_state(repo)
        assert (
            state.url,
            state.branch,
            state.detached,
            state.unpushed,
            state.dirty,
            state.no_commits,
        ) == ("", "main", False, False, False, True)

    def test_an_empty_clone_has_no_commits_and_counts_as_unpushed(self, tmp_path):
        # rev-list against a HEAD that does not exist fails; that stays
        # "unpushed" (never a pass), and no_commits tells D7 why, so the
        # refusal does not name a push that cannot work ("src refspec main
        # does not match any").
        origin = tmp_path / "empty-origin.git"
        git(tmp_path, "init", "-q", "--bare", str(origin))
        clone = tmp_path / "empty"
        git(tmp_path, "clone", "-q", str(origin), str(clone))
        state = remote_mux.git_state(clone)
        assert state.url
        assert (state.branch, state.no_commits, state.unpushed) == ("main", True, True)

    def test_the_ignored_listing_rides_along(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        (clone / ".gitignore").write_text(".env\n", encoding="utf-8")
        git(clone, "add", ".gitignore")
        git(clone, "commit", "-q", "--no-verify", "-m", "ignore")
        (clone / ".env").write_text("K=v\n", encoding="utf-8")
        assert ".env" in remote_mux.git_state(clone).ignored

    def test_reading_the_state_changes_nothing(self, tmp_path):
        _, clone = make_origin_and_clone(tmp_path)
        (clone / "README.md").write_text("changed\n", encoding="utf-8")

        def snapshot() -> tuple[str, str, str]:
            return (
                git(clone, "status", "--porcelain", "--branch"),
                git(clone, "for-each-ref"),
                git(clone, "stash", "list"),
            )

        before = snapshot()
        remote_mux.git_state(clone)
        assert snapshot() == before

    def test_the_read_rewrites_no_index(self, tmp_path):
        # A plain `git status` refreshes the stat cache: it takes index.lock
        # and rewrites .git/index (measured) -- a live agent's own git call in
        # that repo then fails "index.lock: File exists".
        _, clone = make_origin_and_clone(tmp_path)
        readme = clone / "README.md"
        later = readme.stat().st_mtime + 120
        os.utime(readme, (later, later))  # same bytes, stale stat: a refresh
        index = clone / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        state = remote_mux.git_state(clone)
        assert not state.dirty
        assert (index.read_bytes(), index.stat().st_mtime_ns) == before
        assert not (clone / ".git" / "index.lock").exists()

    def test_a_user_hiding_untracked_files_does_not_hide_them_here(self, tmp_path):
        # status.showUntrackedFiles=no empties `status --porcelain`; the file
        # would still be missing on the node.
        _, clone = make_origin_and_clone(tmp_path)
        git(clone, "config", "status.showUntrackedFiles", "no")
        (clone / "notes.txt").write_text("x\n", encoding="utf-8")
        assert git(clone, "status", "--porcelain") == ""  # the config bites
        assert remote_mux.git_state(clone).dirty

    def test_a_hook_env_cannot_aim_the_read_at_another_repo(
        self, tmp_path, monkeypatch
    ):
        # A git hook exports GIT_DIR (absolute, in a worktree); the launch
        # path can run under one. The read locates its repo by -C alone.
        origin, clone = make_origin_and_clone(tmp_path)
        (clone / ".gitignore").write_text(".env\n", encoding="utf-8")
        git(clone, "add", ".gitignore")
        git(clone, "commit", "-q", "--no-verify", "-m", "ignore")
        git(clone, "push", "-q")
        (clone / ".env").write_text("K=v\n", encoding="utf-8")
        other = tmp_path / "other"
        other.mkdir()
        git(other, "init", "-q")
        git(other, "switch", "-q", "-c", "elsewhere")
        commit(other, name="other.txt", text="o\n", message="other")
        (other / "stray.txt").write_text("s\n", encoding="utf-8")
        other_index = (other / ".git" / "index").read_bytes()
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
        monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        state = remote_mux.git_state(clone)
        assert Path(state.url).resolve() == origin.resolve()
        assert (state.branch, state.dirty, state.unpushed) == ("main", False, False)
        assert ".env" in state.ignored
        assert (other / ".git" / "index").read_bytes() == other_index

    def test_a_folder_that_is_not_a_repo_is_a_remote_error(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        with pytest.raises(RemoteError):
            remote_mux.git_state(plain)

    def test_a_missing_git_is_named_not_mistaken_for_ssh(self, tmp_path, monkeypatch):
        # _spawn reads a FileNotFoundError as the missing ssh CLIENT (rc 127);
        # a local git read that never ran says so instead, like ignored_paths.
        def no_such_program(*_args, **_kwargs):
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(remote_mux.subprocess, "Popen", no_such_program)
        with pytest.raises(RemoteError) as exc:
            remote_mux.git_state(tmp_path)
        assert exc.value.rc is None
        assert exc.value.stderr_tail == "git not found on PATH"
        assert exc.value.command_redacted[0] == "git"


def _wrapped(argv: list[str]) -> str:
    return "bash -c " + shlex.quote(shlex.join(argv))


class TestTheNodesSessionList:
    def test_the_names_come_back_one_per_line(self, fake_ssh):
        fake_ssh.set_reply("list-sessions", stdout="api\nweb\n")
        assert remote_mux.list_sessions(NODE) == ["api", "web"]
        assert fake_ssh.calls()[0].argv[-1] == _wrapped(
            ["tmux", "-L", "magent", "list-sessions", "-F", "#{session_name}"]
        )

    def test_tmuxs_own_no_is_an_empty_list(self, fake_ssh):
        fake_ssh.set_reply("list-sessions", stderr="no server running", rc=1)
        assert remote_mux.list_sessions(NODE) == []

    def test_an_unreachable_node_is_none_not_empty(self, fake_ssh):
        fake_ssh.set_reply("list-sessions", rc=255)
        assert remote_mux.list_sessions(NODE) is None

    def test_no_ssh_client_is_none(self):
        assert remote_mux.list_sessions(NODE) is None


class TestKillingANodeSession:
    def test_a_killed_session_is_true_and_targets_the_exact_name(self, fake_ssh):
        assert remote_mux.kill_session(NODE, "api") is True
        assert fake_ssh.calls()[0].argv[-1] == _wrapped(
            ["tmux", "-L", "magent", "kill-session", "-t", "=api"]
        )

    def test_a_session_that_was_not_there_is_false(self, fake_ssh):
        fake_ssh.set_reply("kill-session", rc=1)
        assert remote_mux.kill_session(NODE, "api") is False

    def test_an_unreachable_node_is_none(self, fake_ssh):
        fake_ssh.set_reply("kill-session", rc=255)
        assert remote_mux.kill_session(NODE, "api") is None


class TestANodeSessionIsDecoratedLikeALocalOne:
    @pytest.mark.parametrize("code_hint", [True, False])
    def test_the_same_ten_commands_scoped_to_the_session(self, code_hint):
        node = remote_mux.decoration_args("api", "second", code_hint)
        local = psmux.decoration_argv("api", "psmux", code_hint)
        assert len(node) == len(local) == 10
        assert all(a[:3] == ["tmux", "-L", "magent"] for a in node)
        # Server-wide key bindings are identical after the prefix.
        assert node[0][3:] == local[0][3:]
        assert node[5][3:] == local[5][3:]
        brand, brand_len = psmux.status_left("second")
        hints, hints_len = psmux.status_hints(code_hint)
        # `set -t` takes a PANE target: a bare `=api` is read as a pane and
        # fails ("no such session: =api"), and the script's `|| true` hid
        # it. `=api:` is the exact session, and its current pane.
        assert node[1][3:] == ["set", "-t", "=api:", "status-right", hints]
        assert node[2][3:] == ["set", "-t", "=api:", "status-right-length", hints_len]
        assert node[3][3:] == ["set", "-t", "=api:", "status-left", brand]
        assert node[4][3:] == ["set", "-t", "=api:", "status-left-length", brand_len]
        assert node[6][3:] == [
            "rename-window",
            "-t",
            "=api:",
            psmux.window_display_name("api"),
        ]
        assert node[7][3:] == ["setw", "-t", "=api:", "automatic-rename", "off"]
        assert node[8][3:] == ["setw", "-t", "=api:", "window-status-format", "#W"]
        assert node[9][3:] == [
            "setw",
            "-t",
            "=api:",
            "window-status-current-format",
            "#W",
        ]

    def test_status_left_is_the_node_brand_and_its_length(self):
        # R-D5.
        args = remote_mux.decoration_args("api", "second", False)
        text, cells = psmux.status_brand("second")
        assert args[3][-1] == text
        assert int(args[4][-1]) == int(cells) + 2

    def test_the_script_is_one_tolerant_line_per_command(self):
        script = remote_mux.decoration_script("api", "second", True)
        lines = script.splitlines()
        assert len(lines) == 10
        for line, argv in zip(
            lines, remote_mux.decoration_args("api", "second", True), strict=True
        ):
            assert line.endswith(" || true")
            assert shlex.split(line.removesuffix(" || true")) == argv

    def test_decorate_sends_the_script_on_stdin(self, fake_ssh, monkeypatch):
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        assert remote_mux.decorate(NODE, "api", "second") is True
        call = fake_ssh.calls()[0]
        assert call.argv[-1] == _wrapped(["bash", "-s"])
        assert (
            call.stdin == remote_mux.decoration_script("api", "second", False).encode()
        )

    def test_an_unreachable_node_is_false(self, fake_ssh, monkeypatch):
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        fake_ssh.set_reply("bash -s", rc=255)
        assert remote_mux.decorate(NODE, "api", "second") is False

    # The script names the session, and a project title with no UTF-8 form
    # cannot be sent. Cosmetic like every decoration failure: False, never
    # raised, with the class and the codec's words in nodes.log alone.
    def test_a_session_name_with_no_utf_8_form_is_false_and_sends_nothing(
        self, fake_ssh, monkeypatch, caplog
    ):
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        caplog.set_level("WARNING", logger="magent.nodes")
        try:
            answer: bool | UnicodeError = remote_mux.decorate(
                NODE, "api\ud83d", "second"
            )
        except UnicodeError as e:
            answer = e
        assert answer is False
        assert fake_ssh.calls() == []
        (record,) = [r for r in caplog.records if r.name == "magent.nodes"]
        assert record.levelno == logging.WARNING
        message = record.getMessage()
        assert message.startswith(
            "decoration of 'api\\ud83d' on second not sent (UnicodeEncodeError): "
        )
        assert message.endswith("surrogates not allowed")

    # Already so before the pass above, pinned with it: a decoration's own
    # failure logs the program it ran, never this PC's path to the client.
    def test_a_decoration_that_times_out_logs_the_program_never_its_path(
        self, fake_ssh, monkeypatch, caplog
    ):
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        monkeypatch.setattr(remote_mux, "SCRIPT_TIMEOUT_S", 1.0)
        fake_ssh.set_mode("timeout")
        caplog.set_level("WARNING", logger="magent.nodes")
        assert remote_mux.decorate(NODE, "api", "second") is False
        (message,) = [
            r.getMessage() for r in caplog.records if r.name == "magent.nodes"
        ]
        assert message.startswith("node call timed out after 1.0s: ssh ")
        assert str(fake_ssh.path) not in caplog.text


_SENTINEL = b"\n__MAGENT_PAYLOAD__\n"
_ROOT = "/home/demo/magent/api"
_RESULT = {
    "sid": "api",
    "attached_existing": False,
    "cwd": _ROOT,
    "commits": {_ROOT: "0123abcd"},
    "dirty": {_ROOT: True},
    "shipped": [".env"],
}


def _recipe(tmp_path: Path, **changes: object) -> Recipe:
    root = tmp_path / "api"
    root.mkdir(exist_ok=True)
    # Bytes, not write_text: on Windows text mode would write CRLF, and the
    # payload must carry a file's bytes exactly as they are on disk.
    env = root / ".env"
    env.write_bytes(b"SECRET=hunter2\n")
    memory = tmp_path / "memory"
    memory.mkdir(exist_ok=True)
    (memory / "MEMORY.md").write_bytes(b"- remember\n")
    base = Recipe(
        project="api",
        sid="api",
        repos=(
            RepoSpec(
                url="git@github.com:me/api.git",
                branch="main",
                remote_dir="~/magent/api",
            ),
        ),
        push_files=(env,),
        memory_dir=memory,
        remote_root="~/magent/api",
        local_root=root,
        tool="claude",
        command="claude --continue",
        fresh_command="claude",
    )
    return dataclasses.replace(base, **changes)


def _members(stdin: bytes) -> dict[str, bytes]:
    payload = stdin.split(_SENTINEL, 1)[1]
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        for member in tar.getmembers():
            if member.isfile():
                handle = tar.extractfile(member)
                assert handle is not None
                out[member.name] = handle.read()
    return out


def _tokens(members: dict[str, bytes]) -> list[str]:
    return [t.decode() for t in members["header"].split(b"\0")[:-1]]


def _script_run(mode: str) -> str:
    # run_script adds the socket as $1 on every call (DECISION-26 ii).
    return _wrapped(
        [
            "bash",
            "-s",
            "--",
            remote_mux.SOCKET,
            mode,
            "api",
            _ROOT,
            nodes.encoded_project_dir(_ROOT),
        ]
    )


@pytest.fixture
def patient_probe(monkeypatch):
    """The HOME probe's budget in these tests only. The fake ssh is a Python
    shim; on a loaded Windows box its start alone has overrun the product's
    10s (a green test failing as "timed out"). What a probe timeout DOES is
    pinned elsewhere with its own override."""
    monkeypatch.setattr(remote_mux, "PROBE_TIMEOUT_S", 60.0)


@pytest.fixture
def node_home(fake_ssh, monkeypatch, patient_probe):
    monkeypatch.setattr(psmux, "code_on_path", lambda: False)
    fake_ssh.set_reply("printenv HOME", stdout="/home/demo\n")
    return fake_ssh


def _answers(fake, result: dict[str, object] | None = None) -> None:
    fake.set_reply("bash -s --", stdout=json.dumps(result or _RESULT) + "\n")


class TestOneConnectionBringsAProjectUp:
    def test_the_node_is_asked_for_its_home_then_runs_the_script(
        self, node_home, tmp_path
    ):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        first, second = node_home.calls()
        assert first.argv[-1] == _wrapped(["printenv", "HOME"])
        # R-D4: the folder on the node is <root>/<local folder name>.
        assert second.argv[-1] == _script_run("up")
        assert second.stdin.startswith(node_scripts.script("bring_up").encode())

    def test_the_header_carries_repos_and_both_commands(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert _tokens(_members(node_home.calls()[1].stdin)) == [
            "MAGENT1",
            "0",
            "1",
            "git@github.com:me/api.git",
            "main",
            _ROOT,
            "3",
            "bash",
            "-lc",
            remote_mux.SESSION_AUTH_PRELUDE + "exec claude --continue",
            "3",
            "bash",
            "-lc",
            remote_mux.SESSION_AUTH_PRELUDE + "exec claude",
        ]

    def test_allow_dirty_is_the_second_token(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path), allow_dirty=True)
        assert _tokens(_members(node_home.calls()[1].stdin))[1] == "1"

    def test_a_resume_id_sends_the_resume_and_no_fresh_form(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path), resume_id="abc")
        tokens = _tokens(_members(node_home.calls()[1].stdin))
        resume = build_resume_command("claude", "claude --continue", "abc")
        assert tokens[6:] == [
            "3",
            "bash",
            "-lc",
            f"{remote_mux.SESSION_AUTH_PRELUDE}exec {resume}",
            "0",
        ]

    def test_no_fresh_form_is_a_zero_count(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path, fresh_command=None))
        assert _tokens(_members(node_home.calls()[1].stdin))[-1] == "0"

    def test_secrets_and_memory_ride_stdin_never_argv(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        call = node_home.calls()[1]
        members = _members(call.stdin)
        assert members["project/.env"] == b"SECRET=hunter2\n"
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert "hunter2" not in " ".join(call.argv)

    def test_a_push_file_in_a_subfolder_ships_under_a_slash_name(
        self, node_home, tmp_path
    ):
        # Never a Windows separator: `config\.env` would reach the node as ONE
        # file name with a literal backslash in it.
        root = tmp_path / "api"
        (root / "config").mkdir(parents=True)
        nested = root / "config" / ".env.local"
        nested.write_bytes(b"K=V\n")
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path, push_files=(nested,)))
        members = _members(node_home.calls()[1].stdin)
        assert members["project/config/.env.local"] == b"K=V\n"

    def test_the_decoration_is_the_nodes_brand(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        members = _members(node_home.calls()[1].stdin)
        assert members["decorate"].decode() == remote_mux.decoration_script(
            "api", "second", False
        )

    def test_the_last_line_is_the_result(self, node_home, tmp_path):
        node_home.set_reply(
            "bash -s --", stdout="cloning...\n" + json.dumps(_RESULT) + "\n"
        )
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)) == remote_mux.BringUpResult(
            sid="api",
            attached_existing=False,
            commits={_ROOT: "0123abcd"},
            cwd=_ROOT,
            shipped=(".env",),
            dirty={_ROOT: True},
        )

    def test_a_tree_flag_that_is_not_a_bool_is_left_unknown(self, node_home, tmp_path):
        # A folder missing from ``dirty`` is unknown on the PC, never
        # clean: only a real true/false says the tree was read.
        _answers(node_home, {**_RESULT, "dirty": {_ROOT: "false", "/x": None}})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).dirty == {}

    def test_a_result_without_tree_flags_leaves_every_tree_unknown(
        self, node_home, tmp_path
    ):
        _answers(node_home, {k: v for k, v in _RESULT.items() if k != "dirty"})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).dirty == {}

    def test_an_attach_to_a_live_session_is_reported(self, node_home, tmp_path):
        _answers(node_home, {**_RESULT, "attached_existing": True})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).attached_existing is True

    def test_a_home_that_is_not_absolute_stops_before_the_script(
        self, fake_ssh, patient_probe, tmp_path
    ):
        fake_ssh.set_reply("printenv HOME", stdout="\n")
        with pytest.raises(RemoteError, match="HOME"):
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert len(fake_ssh.calls()) == 1

    def test_a_script_refusal_carries_its_exit_code_and_message(
        self, node_home, tmp_path
    ):
        node_home.set_reply(
            "bash -s --",
            stderr=(
                "magent: ~/magent/api has uncommitted changes on the node; "
                "pass --allow-dirty"
            ),
            rc=3,
        )
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert info.value.rc == 3
        assert "--allow-dirty" in info.value.stderr_tail

    def test_output_that_is_not_a_result_is_a_remote_error(self, node_home, tmp_path):
        node_home.set_reply("bash -s --", stdout="hello\n")
        with pytest.raises(RemoteError, match="not a bring-up result"):
            remote_mux.bring_up(NODE, _recipe(tmp_path))

    def test_blank_output_is_a_remote_error_not_a_crash(self, node_home, tmp_path):
        # No last line to read is no result, never an IndexError out of `up`.
        node_home.set_reply("bash -s --", stdout="\n  \n")
        with pytest.raises(RemoteError, match="not a bring-up result"):
            remote_mux.bring_up(NODE, _recipe(tmp_path))

    # Refused before json parses it, whatever json would do with it on this
    # stack: raise RecursionError out of the bring-up worker (aborting the
    # whole `up`), or -- one level past the bound, beside a good result's
    # fields -- parse it whole. Still the node's bad answer: this node's row.
    @pytest.mark.parametrize(
        "last_line",
        [
            pytest.param("[" * 200_000, id="200k-open"),
            pytest.param(
                json.dumps(_RESULT)[:-1] + ', "junk": ' + "[" * 64 + "]" * 64 + "}",
                id="65-deep-beside-a-good-result",
            ),
        ],
    )
    def test_a_result_nested_too_deeply_is_a_remote_error_not_a_crash(
        self, node_home, tmp_path, last_line
    ):
        node_home.set_reply("bash -s --", stdout="cloning...\n" + last_line + "\n")
        with pytest.raises(RemoteError, match="not a bring-up result") as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        # rc 0: the node answered; the answer was malformed.
        assert info.value.rc == 0

    # The backstop behind the scan: a RecursionError out of the parse is no
    # result, never a raise.
    def test_a_recursion_error_the_scan_let_through_is_no_result_never_raised(
        self, monkeypatch
    ):
        def loads(text: str) -> object:
            raise RecursionError("maximum recursion depth exceeded")

        monkeypatch.setattr(remote_mux.json_depth, "nests_too_deep", lambda text: False)
        monkeypatch.setattr(remote_mux, "json", types.SimpleNamespace(loads=loads))
        done = subprocess.CompletedProcess([], 0, stdout=b"{}\n", stderr=b"")
        try:
            found: object = remote_mux._parse_result(done)
        except RecursionError as e:  # a raise is this pin's FAILURE
            found = e
        assert found is None

    def test_a_home_refusal_names_the_probe_that_ran(
        self, fake_ssh, patient_probe, tmp_path
    ):
        # RemoteError's law: command_redacted is what RAN, as _run_shown says it.
        fake_ssh.set_reply("printenv HOME", stdout="\n")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert info.value.command_redacted == (
            "ssh",
            *remote_mux.SSH_BATCH_OPTS,
            NODE.target,
            _wrapped(["printenv", "HOME"]),
        )

    def test_an_unreadable_result_names_the_script_run_that_ran(
        self, node_home, tmp_path
    ):
        node_home.set_reply("bash -s --", stdout="hello\n")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        call = node_home.calls()[1]
        assert info.value.command_redacted == (
            "ssh",
            *remote_mux.SSH_BATCH_OPTS,
            NODE.target,
            _script_run("up"),
            f"<stdin: {len(call.stdin)} bytes>",
        )

    def test_a_delivered_payload_is_framed_once(self, node_home, tmp_path, monkeypatch):
        # The frame is a copy of the payload (up to 64 MiB): the run builds
        # it, and a SUCCESS never builds a second one just to name it.
        framed: list[str] = []
        real = remote_mux._script_call

        def spy(script, args, stdin):
            framed.append(script)
            return real(script, args, stdin)

        monkeypatch.setattr(remote_mux, "_script_call", spy)
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert framed == ["bring_up"]

    def test_a_nul_in_a_command_is_refused(self, node_home, tmp_path):
        with pytest.raises(ValueError, match="NUL"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, command="claude\0x"))

    def test_push_files_without_a_local_root_is_refused(self, node_home, tmp_path):
        with pytest.raises(ValueError, match="local_root"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, local_root=None))


class TestTheBringUpStaysInsideItsFolders:
    """B's review forward corrections: the push copy is contained on the PC
    side, and the node root is validated where it first enters a remote
    command."""

    def test_a_push_file_outside_the_project_is_refused(self, node_home, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("not yours\n", encoding="utf-8")
        with pytest.raises(ValueError, match="outside"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, push_files=(outside,)))
        # Every file is vetted and read before any ssh.
        assert node_home.calls() == []

    def test_a_symlink_that_leaves_the_project_is_refused(self, node_home, tmp_path):
        # A string check on the config entry cannot see this: the link sits
        # inside the project and points anywhere.
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        target = tmp_path / "id_ed25519"
        target.write_text("PRIVATE KEY\n", encoding="utf-8")
        link = recipe.local_root / "linked.env"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("this account cannot create symlinks")
        with pytest.raises(ValueError, match="outside"):
            remote_mux.bring_up(NODE, dataclasses.replace(recipe, push_files=(link,)))
        assert node_home.calls() == []

    @pytest.mark.parametrize(
        ("rel", "name"),
        [
            (".env", ".env"),
            ("config\\.env", "config/.env"),
            ("config/sub/.env", "config/sub/.env"),
        ],
    )
    def test_an_archive_name_uses_forward_slashes_only(self, rel, name):
        assert remote_mux._archive_name(rel) == name

    @pytest.mark.parametrize(
        "rel", ["..\\x", "a\\..\\..\\x", "../x", "/etc/passwd", "", "a//b", "./x"]
    )
    def test_an_archive_name_that_can_climb_is_refused(self, rel):
        # A POSIX file name may carry a literal backslash; once mapped to '/',
        # `a\..\..\x` would climb out of the project on the node.
        with pytest.raises(ValueError):
            remote_mux._archive_name(rel)

    @pytest.mark.parametrize("rel", [".env\n", "a\nb/.env", "a\x1bb", "tab\there"])
    def test_an_archive_name_with_a_control_character_is_refused(self, rel):
        # The node's shell strips trailing newlines in $(...): `.env\n` would
        # be resolved as `.env`, beside whatever link the node has there.
        with pytest.raises(ValueError, match="control character"):
            remote_mux._archive_name(rel)

    # A name that is not UTF-8 on disk reaches here as lone surrogates: tar
    # would write \udc80 as the byte 0x80 -- another name on the node -- and
    # cannot write \ud800 at all.
    @pytest.mark.parametrize("rel", ["cfg\ud800.env", "a/lo\udc80.env"])
    def test_an_archive_name_with_no_utf_8_form_is_refused(self, rel):
        with pytest.raises(ValueError, match="no UTF-8 form"):
            remote_mux._archive_name(rel)

    # NTFS takes both names; Linux takes only \udc80 (the byte 0x80).
    @pytest.mark.parametrize("name", ["cfg\ud800.env", "cfg\udc80.env"])
    def test_a_push_file_with_no_utf_8_name_is_refused_before_any_ssh(
        self, node_home, tmp_path, name
    ):
        _answers(node_home)
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        pushed = recipe.local_root / name
        try:
            pushed.write_bytes(b"K=V\n")
        except (OSError, UnicodeError):
            pytest.skip("this filesystem refuses a name that is not Unicode")
        with pytest.raises(ValueError, match="no UTF-8 form"):
            remote_mux.bring_up(NODE, dataclasses.replace(recipe, push_files=(pushed,)))
        assert node_home.calls() == []

    @pytest.mark.parametrize("root", ["magent/api", "-oProxyCommand=x/api"])
    def test_a_node_root_that_is_not_absolute_is_refused_before_the_script(
        self, node_home, tmp_path, root
    ):
        with pytest.raises(NodeConfigError, match="absolute"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, remote_root=root))
        assert len(node_home.calls()) == 1

    def test_a_repo_folder_that_is_not_absolute_is_refused(self, node_home, tmp_path):
        repo = RepoSpec(
            url="git@github.com:me/api.git", branch="main", remote_dir="api"
        )
        with pytest.raises(NodeConfigError, match="absolute"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, repos=(repo,)))
        assert len(node_home.calls()) == 1

    def test_push_mode_validates_the_root_too(self, node_home, tmp_path):
        with pytest.raises(NodeConfigError, match="absolute"):
            remote_mux.push_files(NODE, _recipe(tmp_path, remote_root="-rf"))
        assert len(node_home.calls()) == 1


class TestTextWithNoUtf8FormIsRefusedInOurWords:
    """The header and the decoration script frame config values (a command,
    a project title) as UTF-8. One with no UTF-8 form is a ValueError in our
    words and the class -- the row a user reads -- with the codec's own
    words chained for nodes.log. Nothing was sent: the HOME probe, if it
    ran, is the only call (a refusal hoisted before it passes too)."""

    @staticmethod
    def _nothing_sent(node_home) -> None:
        home = _wrapped(["printenv", "HOME"])
        assert [c.argv[-1] for c in node_home.calls() if c.argv[-1] != home] == []

    def test_a_command_with_no_utf_8_form(self, node_home, tmp_path):
        _answers(node_home)
        with pytest.raises(ValueError) as info:
            remote_mux.bring_up(
                NODE, _recipe(tmp_path, command="claude --continue \ud83d")
            )
        assert str(info.value) == (
            "the project's repo, node folder or command has text with no "
            "UTF-8 form (UnicodeEncodeError)"
        )
        assert isinstance(info.value.__cause__, UnicodeEncodeError)
        self._nothing_sent(node_home)

    def test_a_session_name_with_no_utf_8_form(self, node_home, tmp_path):
        _answers(node_home)
        with pytest.raises(ValueError) as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path, sid="api\ud83d"))
        assert str(info.value) == (
            "the project's session name has text with no UTF-8 form "
            "(UnicodeEncodeError)"
        )
        assert isinstance(info.value.__cause__, UnicodeEncodeError)
        self._nothing_sent(node_home)


def _in_thread(fn, *, timeout_s: float = 20.0) -> BaseException | None:
    """Run ``fn`` on a daemon thread and return what it raised (None for a
    clean return). A call still running after ``timeout_s`` FAILS the test
    rather than hanging it: the FIFO pins prove "refused", not "blocked"."""
    import threading

    outcome: list[BaseException | None] = []

    def body() -> None:
        try:
            fn()
        except BaseException as e:  # noqa: BLE001 # reason: handed back to the test verbatim
            outcome.append(e)
        else:
            outcome.append(None)

    worker = threading.Thread(target=body, daemon=True)
    worker.start()
    worker.join(timeout_s)
    assert not worker.is_alive(), f"still running after {timeout_s}s -- it blocked"
    return outcome[0]


needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")


class TestAPushFileIsReadAsVetted:
    """What ships is the regular file that was vetted, read through the path
    it resolved to, bounded in size -- and every refusal lands before any
    ssh."""

    def test_the_resolved_path_is_the_one_opened(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        real = recipe.local_root / "real.env"
        real.write_bytes(b"REAL=1\n")
        link = recipe.local_root / "linked.env"
        _link_or_skip(link, real)
        opened: list[str] = []
        real_open = os.open

        def spy(path, flags, *args):
            opened.append(os.fspath(path))
            return real_open(path, flags, *args)

        monkeypatch.setattr(remote_mux.os, "open", spy)
        _answers(node_home)
        remote_mux.bring_up(NODE, dataclasses.replace(recipe, push_files=(link,)))
        # The in-project link keeps its OWN name on the node (lexical)...
        members = _members(node_home.calls()[1].stdin)
        assert members["project/linked.env"] == b"REAL=1\n"
        assert "project/real.env" not in members
        # ...and the bytes come from the path the containment check resolved.
        assert os.path.realpath(real) in opened
        assert os.fspath(link) not in opened

    def test_a_folder_is_not_a_push_file(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        folder = recipe.local_root / "config"
        folder.mkdir()
        with pytest.raises(ValueError, match="not a regular file"):
            remote_mux.bring_up(NODE, dataclasses.replace(recipe, push_files=(folder,)))
        assert node_home.calls() == []

    @needs_fifo
    def test_a_fifo_push_file_is_refused_not_read(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        fifo = recipe.local_root / "pipe.env"
        os.mkfifo(fifo)
        raised = _in_thread(
            lambda: remote_mux.bring_up(
                NODE, dataclasses.replace(recipe, push_files=(fifo,))
            )
        )
        assert isinstance(raised, ValueError)
        assert "not a regular file" in str(raised)
        assert node_home.calls() == []

    @needs_fifo
    def test_a_fifo_in_memory_is_skipped_not_read(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        os.mkfifo(recipe.memory_dir / "pipe.md")
        _answers(node_home)
        assert _in_thread(lambda: remote_mux.bring_up(NODE, recipe)) is None
        members = _members(node_home.calls()[1].stdin)
        assert "memory/pipe.md" not in members
        assert "memory/MEMORY.md" in members
        assert "pipe.md" in _nodes_log()

    def test_a_memory_file_that_cannot_be_read_is_named_and_skipped(
        self, node_home, tmp_path, monkeypatch
    ):
        # Not fatal (memory never fails a bring-up) and not "not a regular
        # file" either -- which is all Python 3.14's Path.is_file would say.
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        denied = recipe.memory_dir / "denied.md"
        denied.write_bytes(b"secret\n")
        deny_stat(monkeypatch, denied)
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        members = _members(node_home.calls()[1].stdin)
        assert "memory/denied.md" not in members
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert "denied.md cannot be read" in _nodes_log()

    def test_a_memory_subfolder_that_cannot_be_listed_is_logged_not_fatal(
        self, node_home, tmp_path, monkeypatch
    ):
        # os.walk's default onerror skips it in silence.
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        sub = recipe.memory_dir / "sub"
        sub.mkdir()
        (sub / "x.md").write_bytes(b"x\n")
        deny_scandir(monkeypatch, sub)
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        members = _members(node_home.calls()[1].stdin)
        assert "memory/sub/x.md" not in members
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert "sub cannot be read" in _nodes_log()

    def test_an_oversize_push_file_is_refused_unopened(
        self, node_home, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(remote_mux, "PUSH_FILE_MAX_BYTES", 4)

        def never(*_args):
            raise AssertionError("an oversize file was opened")

        monkeypatch.setattr(remote_mux.os, "open", never)
        with pytest.raises(ValueError, match="15 bytes") as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert ".env" in str(info.value)
        assert node_home.calls() == []

    def test_a_push_set_over_the_payload_cap_is_refused(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        second = recipe.local_root / ".env.local"
        second.write_bytes(b"SECRET=hunter3\n")
        monkeypatch.setattr(remote_mux, "PAYLOAD_MAX_BYTES", 20)
        with pytest.raises(ValueError, match="20") as info:
            remote_mux.bring_up(
                NODE,
                dataclasses.replace(recipe, push_files=(*recipe.push_files, second)),
            )
        assert ".env.local" in str(info.value)
        assert node_home.calls() == []

    def test_an_oversize_memory_file_is_skipped_not_fatal(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        (recipe.memory_dir / "huge.md").write_bytes(b"x" * 100)
        monkeypatch.setattr(remote_mux, "PUSH_FILE_MAX_BYTES", 16)
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        members = _members(node_home.calls()[1].stdin)
        assert "memory/huge.md" not in members
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert "huge.md" in _nodes_log()

    def test_memory_past_the_payload_cap_is_skipped_not_fatal(
        self, node_home, tmp_path, monkeypatch
    ):
        # .env is 15 bytes; MEMORY.md's 11 would take the payload to 26.
        monkeypatch.setattr(remote_mux, "PAYLOAD_MAX_BYTES", 20)
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        members = _members(node_home.calls()[1].stdin)
        assert members["project/.env"] == b"SECRET=hunter2\n"
        assert "memory/MEMORY.md" not in members
        assert "MEMORY.md" in _nodes_log()

    def test_the_caps(self):
        assert remote_mux.PUSH_FILE_MAX_BYTES == 16 * 1024 * 1024
        assert remote_mux.PAYLOAD_MAX_BYTES == 64 * 1024 * 1024


_STAT_FIELDS = (
    "st_mode",
    "st_ino",
    "st_dev",
    "st_nlink",
    "st_uid",
    "st_gid",
    "st_size",
    "st_atime",
    "st_mtime",
    "st_ctime",
)


def _lstat_lies(
    monkeypatch, path: Path, *, like: Path | None = None, **changes: int
) -> None:
    """``os.lstat(path)`` answers ``like``'s stat (default: ``path``'s own,
    through any link) with ``changes`` -- the file as it looked BEFORE a swap,
    so each pin reaches the one guard that runs after the lstat. A call is
    matched by abspath, never realpath (posixpath.realpath calls os.lstat
    itself), against both names ``path`` goes by: its own, and the resolved
    one a caller may have vetted it under."""
    real_lstat = os.lstat
    want = {
        os.path.normcase(os.path.abspath(path)),
        os.path.normcase(os.path.realpath(path)),
    }
    base = os.stat(like if like is not None else path)
    lie = os.stat_result(
        [changes.get(name, getattr(base, name)) for name in _STAT_FIELDS]
    )

    def fake(p, *args, **kwargs):
        if os.path.normcase(os.path.abspath(os.fspath(p))) in want:
            return lie
        return real_lstat(p, *args, **kwargs)

    monkeypatch.setattr(remote_mux.os, "lstat", fake)


class TestTheReadSurvivesASwap:
    """Each guard AFTER the lstat, pinned by an lstat that lies -- the file as
    it was vetted, before something was swapped in under the same name."""

    @needs_fifo
    def test_a_fifo_the_lstat_called_regular_is_refused_not_read(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)
        assert recipe.local_root is not None
        fifo = recipe.local_root / "pipe.env"
        os.mkfifo(fifo)
        _lstat_lies(monkeypatch, fifo, st_mode=stat.S_IFREG | 0o600, st_size=1)
        # O_NONBLOCK keeps the open from waiting for a writer; fstat refuses.
        raised = _in_thread(
            lambda: remote_mux.bring_up(
                NODE, dataclasses.replace(recipe, push_files=(fifo,))
            )
        )
        assert isinstance(raised, ValueError)
        assert "not a regular file" in str(raised)
        assert node_home.calls() == []

    def test_a_file_that_grew_after_the_lstat_is_refused(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)  # .env is 15 bytes
        monkeypatch.setattr(remote_mux, "PUSH_FILE_MAX_BYTES", 8)
        _lstat_lies(monkeypatch, recipe.push_files[0], st_size=4)
        with pytest.raises(ValueError, match="grew past the cap of 8") as info:
            remote_mux.bring_up(NODE, recipe)
        assert ".env" in str(info.value)
        assert node_home.calls() == []

    def test_a_file_swapped_between_lstat_and_open_is_refused(
        self, node_home, tmp_path, monkeypatch
    ):
        recipe = _recipe(tmp_path)
        env = recipe.push_files[0]
        _lstat_lies(monkeypatch, env, st_ino=os.stat(env).st_ino + 1)
        with pytest.raises(ValueError, match="changed") as info:
            remote_mux.bring_up(NODE, recipe)
        assert ".env" in str(info.value)
        assert node_home.calls() == []

    @pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX O_NOFOLLOW")
    def test_a_link_the_lstat_called_regular_is_not_opened(self, tmp_path, monkeypatch):
        # The read itself: whatever vetted the path, the open never follows a
        # final-component link, even one the lstat reported as the file.
        secret = tmp_path / "id_ed25519"
        secret.write_bytes(b"TOPSECRET\n")
        link = tmp_path / "leak.md"
        _link_or_skip(link, secret)
        _lstat_lies(monkeypatch, link, like=secret)
        with pytest.raises(OSError):
            remote_mux._read_regular(link, cap=100, what="memory file leak.md")

    def test_a_memory_link_the_lstat_called_regular_never_ships(
        self, node_home, tmp_path, monkeypatch
    ):
        # is_symlink trusts the lying lstat; what stops the link is the
        # memory walk's realpath containment (Windows, where there is no
        # O_NOFOLLOW) or the open (POSIX) -- never nothing.
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        secret = tmp_path / "id_ed25519"
        secret.write_bytes(b"TOPSECRET\n")
        leak = recipe.memory_dir / "leak.md"
        _link_or_skip(leak, secret)
        _lstat_lies(monkeypatch, leak, like=secret)
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        stdin = node_home.calls()[1].stdin
        assert "memory/leak.md" not in _members(stdin)
        assert b"TOPSECRET" not in stdin
        assert "leak.md" in _nodes_log()


class TestWhatTheNodeAnswersIsVetted:
    """The node's words -- its $HOME, the result's cwd -- are data, and the
    local repo's url/branch are argv on the node: none may carry a control
    character or pose as an option."""

    @pytest.mark.parametrize(
        "answer", ["/home/demo\nWelcome!\n", "/home/a\tmin\n", "/home/demo\r\n"]
    )
    def test_a_home_with_a_control_character_is_refused(
        self, fake_ssh, patient_probe, tmp_path, answer
    ):
        fake_ssh.set_reply("printenv HOME", stdout=answer)
        with pytest.raises(RemoteError, match="HOME") as info:
            remote_mux.bring_up(NODE, _recipe(tmp_path))
        assert info.value.command_redacted == (
            "ssh",
            *remote_mux.SSH_BATCH_OPTS,
            NODE.target,
            _wrapped(["printenv", "HOME"]),
        )
        assert len(fake_ssh.calls()) == 1

    @pytest.mark.parametrize(
        "cwd", ["magent/api", "-rf", "/home/demo/x\ny", "/home/demo/\x1b[2Jx", 7]
    )
    def test_a_result_cwd_that_is_not_a_clean_absolute_path_is_the_root(
        self, node_home, tmp_path, cwd
    ):
        _answers(node_home, {**_RESULT, "cwd": cwd})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).cwd == _ROOT

    def test_a_clean_absolute_cwd_is_taken(self, node_home, tmp_path):
        _answers(node_home, {**_RESULT, "cwd": "/srv/api"})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).cwd == "/srv/api"

    @pytest.mark.parametrize(
        ("url", "branch"),
        [("--upload-pack=touch /tmp/x", "main"), ("git@github.com:me/api.git", "-b")],
    )
    def test_a_url_or_branch_that_poses_as_an_option_is_refused(
        self, node_home, tmp_path, url, branch
    ):
        repo = RepoSpec(url=url, branch=branch, remote_dir="~/magent/api")
        with pytest.raises(ValueError, match="option"):
            remote_mux.bring_up(NODE, _recipe(tmp_path, repos=(repo,)))
        # The HOME probe only: the script never ran.
        assert len(node_home.calls()) == 1


class TestThePayloadAndResultShapes:
    """Pins for the shapes a mutation run found unpinned (cq-D7 m6)."""

    def test_every_member_is_0600_with_a_zero_mtime(self, node_home, tmp_path):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        payload = node_home.calls()[1].stdin.split(_SENTINEL, 1)[1]
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            infos = tar.getmembers()
        assert infos
        assert {(m.mode, m.mtime) for m in infos} == {(0o600, 0)}

    def test_memory_keeps_its_subfolders_in_name_order(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        (recipe.memory_dir / "sub").mkdir()
        (recipe.memory_dir / "sub" / "c.md").write_bytes(b"c\n")
        (recipe.memory_dir / "b.md").write_bytes(b"b\n")
        (recipe.memory_dir / "a.md").write_bytes(b"a\n")
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        members = _members(node_home.calls()[1].stdin)
        assert [n for n in members if n.startswith("memory/")] == [
            "memory/MEMORY.md",
            "memory/a.md",
            "memory/b.md",
            "memory/sub/c.md",
        ]
        assert members["memory/sub/c.md"] == b"c\n"

    def test_a_bring_up_carries_the_applier_that_trusts_the_folder(
        self, node_home, tmp_path
    ):
        _answers(node_home)
        remote_mux.bring_up(NODE, _recipe(tmp_path))
        members = _members(node_home.calls()[1].stdin)
        assert members["node_apply.py"] == node_scripts.source("node_apply.py").encode(
            "utf-8"
        )

    def test_attached_existing_is_true_only_for_json_true(self, node_home, tmp_path):
        _answers(node_home, {**_RESULT, "attached_existing": "false"})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).attached_existing is False

    def test_a_result_without_a_cwd_is_the_root(self, node_home, tmp_path):
        _answers(node_home, {k: v for k, v in _RESULT.items() if k != "cwd"})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).cwd == _ROOT

    def test_commits_that_are_not_an_object_are_empty(self, node_home, tmp_path):
        _answers(node_home, {**_RESULT, "commits": [_ROOT, "0123abcd"]})
        assert remote_mux.bring_up(NODE, _recipe(tmp_path)).commits == {}

    def test_push_mode_sends_allow_dirty(self, node_home, tmp_path):
        # A push never touches git, so the node's dirty check must not stop it.
        _answers(node_home)
        remote_mux.push_files(NODE, _recipe(tmp_path))
        assert _tokens(_members(node_home.calls()[1].stdin))[1] == "1"


def _link_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("this account cannot create symlinks")


needs_junctions = pytest.mark.skipif(
    sys.platform != "win32", reason="NTFS junctions are Windows-only"
)


def _junction(link: Path, target: Path) -> None:
    """A directory junction at ``link`` -> ``target``: no admin needed, which
    is exactly why it is the link to guard against."""
    import _winapi  # reason: Windows-only stdlib; the tests using it skip elsewhere

    _winapi.CreateJunction(str(target), str(link))
    assert not link.is_symlink()  # the premise: pathlib does not see it


def _nodes_log() -> str:
    path = log.LOG_DIR / "nodes.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


class TestMemoryNeverFollowsALink:
    """A bring-up never fails because of memory, and never ships what a link
    in the memory folder points at: the folder is Claude's, a link in it can
    name ~/.ssh."""

    def _bring_up(self, node_home, recipe: Recipe) -> bytes:
        _answers(node_home)
        remote_mux.bring_up(NODE, recipe)
        return node_home.calls()[1].stdin

    def test_a_file_link_inside_memory_is_skipped(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        secret = tmp_path / "id_ed25519"
        secret.write_bytes(b"TOPSECRET\n")
        _link_or_skip(recipe.memory_dir / "leak.md", secret)
        stdin = self._bring_up(node_home, recipe)
        members = _members(stdin)
        assert "memory/leak.md" not in members
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert b"TOPSECRET" not in stdin
        assert "leak.md" in _nodes_log()

    def test_a_folder_link_inside_memory_is_skipped(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        keys = tmp_path / "dot-ssh"
        keys.mkdir()
        (keys / "id_ed25519").write_bytes(b"TOPSECRET\n")
        _link_or_skip(recipe.memory_dir / "keys", keys, directory=True)
        stdin = self._bring_up(node_home, recipe)
        assert not any(n.startswith("memory/keys") for n in _members(stdin))
        assert b"TOPSECRET" not in stdin
        assert "keys" in _nodes_log()

    def test_a_memory_folder_that_is_a_link_ships_no_memory(self, node_home, tmp_path):
        keys = tmp_path / "dot-ssh"
        keys.mkdir()
        (keys / "id_ed25519").write_bytes(b"TOPSECRET\n")
        linked = tmp_path / "linked-memory"
        _link_or_skip(linked, keys, directory=True)
        stdin = self._bring_up(node_home, _recipe(tmp_path, memory_dir=linked))
        assert not any(n.startswith("memory/") for n in _members(stdin))
        assert b"TOPSECRET" not in stdin
        assert "linked-memory" in _nodes_log()

    # A junction is the link a STANDARD Windows user can make (no admin, no
    # developer mode), and Path.is_symlink() is False for one while os.walk
    # descends into it -- so the symlink pins above do not cover it.
    @needs_junctions
    def test_a_junction_inside_memory_is_skipped(self, node_home, tmp_path):
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        keys = tmp_path / "dot-ssh"
        keys.mkdir()
        (keys / "id_ed25519").write_bytes(b"TOPSECRET\n")
        _junction(recipe.memory_dir / "keys", keys)
        stdin = self._bring_up(node_home, recipe)
        members = _members(stdin)
        assert not any(n.startswith("memory/keys") for n in members)
        assert members["memory/MEMORY.md"] == b"- remember\n"
        assert b"TOPSECRET" not in stdin
        # Pruned at the folder: the walk never even lists what is behind it.
        assert f"memory link {recipe.memory_dir / 'keys'} skipped" in _nodes_log()
        assert "outside memory" not in _nodes_log()

    @needs_junctions
    def test_a_memory_folder_that_is_a_junction_ships_no_memory(
        self, node_home, tmp_path
    ):
        keys = tmp_path / "dot-ssh"
        keys.mkdir()
        (keys / "id_ed25519").write_bytes(b"TOPSECRET\n")
        joined = tmp_path / "joined-memory"
        _junction(joined, keys)
        stdin = self._bring_up(node_home, _recipe(tmp_path, memory_dir=joined))
        assert not any(n.startswith("memory/") for n in _members(stdin))
        assert b"TOPSECRET" not in stdin
        assert "joined-memory" in _nodes_log()

    def test_a_folder_swapped_for_a_link_mid_walk_never_ships(
        self, node_home, tmp_path, monkeypatch
    ):
        # The walk listed `notes` as a plain folder; by the time its files
        # are checked it is a link to ~/.ssh. Every per-FILE check passes
        # (the file is regular and no link itself) -- only resolving the file
        # against the resolved memory folder catches the parent swap.
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        keys = tmp_path / "dot-ssh"
        keys.mkdir()
        (keys / "id_ed25519").write_bytes(b"TOPSECRET\n")
        notes = recipe.memory_dir / "notes"
        _link_or_skip(notes, keys, directory=True)
        real_walk = os.walk

        def walk(top, *args, **kwargs):
            yield from real_walk(top, *args, **kwargs)
            yield os.fspath(notes), [], ["id_ed25519"]

        monkeypatch.setattr(remote_mux.os, "walk", walk)
        stdin = self._bring_up(node_home, recipe)
        assert not any(n.startswith("memory/notes") for n in _members(stdin))
        assert b"TOPSECRET" not in stdin
        assert "outside memory" in _nodes_log()

    def test_memory_under_a_linked_parent_still_ships(self, node_home, tmp_path):
        # A dotfiles setup links ~/.claude itself; the memory folder INSIDE it
        # is a plain folder and must still ship.
        dotfiles = tmp_path / "dotfiles"
        (dotfiles / "memory").mkdir(parents=True)
        (dotfiles / "memory" / "MEMORY.md").write_bytes(b"- dotfiles\n")
        claude = tmp_path / "claude"
        _link_or_skip(claude, dotfiles, directory=True)
        stdin = self._bring_up(
            node_home, _recipe(tmp_path, memory_dir=claude / "memory")
        )
        assert _members(stdin)["memory/MEMORY.md"] == b"- dotfiles\n"

    def test_a_skipped_file_whose_name_is_not_unicode_is_still_logged(
        self, node_home, tmp_path, monkeypatch, capsys
    ):
        # The name is the disk's: a byte that is not UTF-8 decodes to a lone
        # surrogate on Linux, NTFS keeps unpaired UTF-16 halves as they are.
        # Strict UTF-8 cannot write one; the skip must still reach nodes.log.
        assert Path.home() == tmp_path.parent / f"{tmp_path.name}-home"
        assert log.LOG_DIR.is_relative_to(tmp_path)
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        try:
            (recipe.memory_dir / "caf\udce9.md").write_bytes(b"x" * 100)
        except (OSError, UnicodeError):
            pytest.skip("this filesystem refuses a name that is not Unicode")
        monkeypatch.setattr(remote_mux, "PUSH_FILE_MAX_BYTES", 16)
        # A handler that cannot encode the record reports it on stderr, with
        # the chained error -- raw name and all -- and a strict stderr raises
        # THAT out of logger.warning: memory would have failed the bring-up.
        try:
            stdin: bytes | UnicodeError = self._bring_up(node_home, recipe)
        except UnicodeError as e:
            stdin = e
        assert isinstance(stdin, bytes), f"the bring-up raised {type(stdin).__name__}"
        assert [n for n in _members(stdin) if n.startswith("memory/")] == [
            "memory/MEMORY.md"
        ]
        # The name is refused before the file is ever read, cap or not.
        assert "caf\\udce9.md cannot be named on the node" in _nodes_log()
        assert "Logging error" not in capsys.readouterr().err

    def test_a_memory_file_with_no_utf_8_name_stays_behind(
        self, node_home, tmp_path, capsys
    ):
        # NTFS takes both names; Linux only \udc80 (the byte 0x80), which tar
        # would ship under another name; APFS neither.
        assert log.LOG_DIR.is_relative_to(tmp_path)
        recipe = _recipe(tmp_path)
        assert recipe.memory_dir is not None
        escaped = {"hi\ud800.md": "hi\\ud800.md", "lo\udc80.md": "lo\\udc80.md"}
        made: list[str] = []
        for name in escaped:
            try:
                (recipe.memory_dir / name).write_bytes(b"m\n")
            except (OSError, UnicodeError):
                continue
            made.append(name)
        if not made:
            pytest.skip("this filesystem refuses every name that is not Unicode")
        try:
            stdin: bytes | UnicodeError = self._bring_up(node_home, recipe)
        except UnicodeError as e:
            stdin = e
        assert isinstance(stdin, bytes), f"the bring-up raised {type(stdin).__name__}"
        assert [n for n in _members(stdin) if n.startswith("memory/")] == [
            "memory/MEMORY.md"
        ]
        for name in made:
            assert f"{escaped[name]} cannot be named on the node" in _nodes_log()
        assert "Logging error" not in capsys.readouterr().err


class TestPushingFilesToARunningProject:
    def test_push_mode_ships_the_files_and_no_memory(self, node_home, tmp_path):
        _answers(node_home, {**_RESULT, "shipped": [".env"]})
        assert remote_mux.push_files(NODE, _recipe(tmp_path)) == [".env"]
        call = node_home.calls()[1]
        assert call.argv[-1] == _script_run("push")
        members = _members(call.stdin)
        assert "project/.env" in members
        assert not any(name.startswith("memory/") for name in members)

    def test_a_push_result_without_a_list_ships_nothing(self, node_home, tmp_path):
        _answers(node_home, {"sid": "api"})
        assert remote_mux.push_files(NODE, _recipe(tmp_path)) == []


def _fake_git_popen(monkeypatch, *, hang: bool = False) -> list:
    """Every local git child, recorded without running git: argv, env and the
    bound ``_spawn`` waited under (``_finish``'s ``timeout_s``). Answers a
    clean, pushed ``main`` through real pipes, which ``_spawn``'s drain
    threads read to EOF; ``hang`` makes the wait run out instead."""
    spawned: list = []
    replies = {
        "remote": b"git@github.com:me/api.git\n",
        "symbolic-ref": b"main\n",
        "rev-list": b"0\n",
    }

    def _pipe(data: bytes):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, data)
        os.close(write_fd)
        return os.fdopen(read_fd, "rb")

    class FakeProc:
        def __init__(self, argv, **kwargs):
            self.argv = argv
            self.env = kwargs.get("env")
            self.returncode = 0
            self.timeout = None
            self.killed = False
            self.stdin = None
            self.stdout = _pipe(replies.get(argv[4], b""))
            self.stderr = _pipe(b"")
            spawned.append(self)

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return 0

    real_finish = remote_mux._finish

    def finish(proc, out, err, timeout_s):
        proc.timeout = timeout_s
        return False if hang else real_finish(proc, out, err, timeout_s)

    monkeypatch.setattr(remote_mux.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(remote_mux, "_finish", finish)
    return spawned


class TestEveryLocalGitReadIsBoundedScrubbedAndLockFree:
    """The argv, env and timeout of every git child ``git_state`` spawns,
    pinned without running git."""

    def test_each_read_takes_no_optional_lock_and_the_one_bound(
        self, tmp_path, monkeypatch
    ):
        spawned = _fake_git_popen(monkeypatch)
        remote_mux.git_state(tmp_path)
        verbs = [proc.argv[4] for proc in spawned]
        assert {"rev-parse", "status", "rev-list", "ls-files"} <= set(verbs)
        for proc in spawned:
            assert proc.argv[:4] == ["git", "-C", str(tmp_path), "--no-optional-locks"]
            # ignored_paths included: it walks the same tree status does.
            assert proc.timeout == remote_mux.GIT_TIMEOUT_S

    def test_status_counts_every_untracked_file_and_submodule(
        self, tmp_path, monkeypatch
    ):
        spawned = _fake_git_popen(monkeypatch)
        remote_mux.git_state(tmp_path)
        (status,) = [p.argv for p in spawned if p.argv[4] == "status"]
        assert "--untracked-files=normal" in status
        assert "--ignore-submodules=none" in status

    def test_no_child_inherits_a_repo_locating_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere" / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "elsewhere"))
        spawned = _fake_git_popen(monkeypatch)
        remote_mux.git_state(tmp_path)
        for proc in spawned:
            assert proc.env is not None
            assert "GIT_DIR" not in proc.env
            assert "GIT_WORK_TREE" not in proc.env
            assert proc.env["PATH"] == os.environ["PATH"]

    def test_a_hung_read_is_killed_at_the_bound_and_names_the_timeout(
        self, tmp_path, monkeypatch
    ):
        spawned = _fake_git_popen(monkeypatch, hang=True)
        with pytest.raises(RemoteError) as exc:
            remote_mux.git_state(tmp_path)
        (proc,) = spawned
        assert proc.timeout == remote_mux.GIT_TIMEOUT_S
        assert proc.killed
        assert exc.value.rc is None
        assert "timed out" in exc.value.stderr_tail
        assert exc.value.timed_out is True
        assert exc.value.outcome_unknown is True


_SSH_SHIM = """#!/bin/sh
# Stand-in ssh: run the remote command string (the LAST argument) right here.
for last; do :; done
exec /bin/sh -c "$last"
"""

_FAKE_TMUX = r"""#!/bin/sh
# Stateful stand-in for `tmux -L magent`: one file per session.
state=$FAKE_TMUX_STATE
echo "$*" >> "$state/calls.log"
if [ "$1" = "-V" ]; then echo "${FAKE_TMUX_VERSION:-tmux 3.4}"; exit 0; fi
[ "$1" = "-L" ] && shift 2
cmd=$1; shift
case $cmd in
  has-session)
    [ -f "$state/sessions/${2#=}" ]; exit $? ;;
  new-session)
    name= cwd= env=
    while [ $# -gt 0 ]; do
      case $1 in
        -d) shift ;;
        -e) env="${env:+$env }$2"; shift 2 ;;
        -s) name=$2; shift 2 ;;
        -c) cwd=$2; shift 2 ;;
        --) shift; break ;;
        *) break ;;
      esac
    done
    if [ -n "${FAKE_TMUX_FAIL_NEW:-}" ]; then echo "fake: refused" >&2; exit 1; fi
    if [ -f "$state/sessions/$name" ]; then echo "duplicate session: $name" >&2; exit 1; fi
    # Exit 0, but the session is gone before anyone looks (a command that dies).
    if [ -n "${FAKE_TMUX_DIE_AFTER_NEW:-}" ]; then exit 0; fi
    mkdir -p "$state/sessions"
    umask > "$state/umask"
    { echo "cwd=$cwd"; echo "env=$env"; echo "cmd=$*"; } > "$state/sessions/$name"
    exit 0 ;;
  set | setw | rename-window)
    # A -t here is a PANE/WINDOW target, as real tmux reads it: `=sid` with no
    # colon is no session at all (measured: "no such session: =sid", exit 1),
    # and only a live session takes the option. What it took goes to
    # applied.log -- the decoration's `|| true` hides every refusal.
    target=
    prev=
    for arg; do
      [ "$prev" = -t ] && target=$arg
      prev=$arg
    done
    if [ -n "$target" ]; then
      case $target in
        *:*) ;;
        *) echo "no such session: $target" >&2; exit 1 ;;
      esac
      name=${target%%:*}
      if [ ! -f "$state/sessions/${name#=}" ]; then
        echo "can't find session: ${name#=}" >&2; exit 1
      fi
    fi
    echo "$cmd $*" >> "$state/applied.log"
    exit 0 ;;
  *) exit 0 ;;
esac
"""


def _exe(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class TestTheScriptLiterals:
    def test_the_socket_is_the_argument_lib_sh_reads_never_a_literal(self):
        # DECISION-3/26 ii: run_script passes remote_mux.SOCKET as $1, lib.sh
        # reads it into MAGENT_SOCKET, and the script never names it.
        text = node_scripts.script("bring_up")
        assert 'mux() { tmux -L "$MAGENT_SOCKET" "$@"; }' in text
        assert f"-L {remote_mux.SOCKET}" not in text

    def test_the_session_is_created_with_a_utf8_locale(self):
        # DECISION-26 viii / spec section 6: sshd hands a non-login command
        # no locale, and the agent's UI draws box and prompt glyphs.
        assert "mux new-session -d -e LANG=C.UTF-8 " in node_scripts.script("bring_up")

    def test_every_session_probe_is_an_exact_name_match(self):
        # tmux prefix-matches a bare name: `api` would answer for `api-2`.
        text = node_scripts.script("bring_up")
        assert text.count('mux has-session -t "=$sid"') == 2
        assert not re.search(r'-t "\$sid"', text)

    def test_the_agent_command_follows_an_end_of_options(self):
        # An argv whose first word starts with "-" is the command, not an option.
        assert (
            'mux new-session -d -e LANG=C.UTF-8 -s "$sid" -c "$root" -- "${cmd[@]}"'
            in node_scripts.script("bring_up")
        )

    def test_nothing_is_extracted_before_the_umask_is_tightened(self):
        # The payload carries secrets: no moment where a file of it is
        # readable by another user on the node.
        main = node_scripts._read("bring_up").split("\nmain() {", 1)[1]
        assert 0 <= main.index("umask 077") < main.index("tar -x")

    def test_a_folder_the_payload_lands_in_is_made_0700_outright(self):
        # A default ACL on a parent makes the kernel IGNORE the umask for a
        # new folder (GitHub's runner homes carry one), so the mode is stated
        # on each folder the script creates, never left to `umask 077`. And
        # never `mkdir -p -m 700`: -p gives -m to the last folder only.
        text = node_scripts._read("bring_up")
        helper = _shell_function(text, "mkdir_private")
        assert "mkdir -m 700 -- " in helper
        assert "mkdir -p" not in helper
        for name in ("copy_tree", "seed_memory"):
            body = _shell_function(text, name)
            assert "mkdir_private " in body
            assert "umask" not in body
            assert "mkdir " not in body

    def test_a_folder_that_appears_meanwhile_is_already_there(self):
        # Another bring-up may make a folder between the walk and the mkdir:
        # that is "already there", not a failure, and its "File exists" is
        # dropped. A real failure keeps mkdir's words, above the line its
        # caller dies with (the rig proves all three on a real shell).
        helper = _shell_function(node_scripts._read("bring_up"), "mkdir_private")
        assert (
            'why=$(mkdir -m 700 -- "$dir" 2>&1) || [ -d "$dir" ] ||'
            " { printf '%s\\n' \"$why\" >&2; return 1; }"
        ) in helper

    def test_the_archive_is_never_extracted_with_absolute_names(self):
        text = node_scripts._read("bring_up")
        assert not re.search(r"\btar\b[^\n]*(\s-P\b|--absolute-names)", text)


def _header_of(*tokens: str) -> bytes:
    return b"".join(t.encode("utf-8") + b"\0" for t in tokens)


def _push_header() -> bytes:
    # MAGENT1, allow-dirty, no repos, no command, no fresh form.
    return _header_of("MAGENT1", "1", "0", "0", "0")


def _raw_payload(
    *members: tarfile.TarInfo | tuple[str, bytes], header: bytes | None = None
) -> bytes:
    """A payload built by hand, past ``_payload``'s PC-side checks: what the
    node must refuse on its own."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        remote_mux._add_bytes(tar, "header", header or _push_header())
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                tar.addfile(member)
            else:
                remote_mux._add_bytes(tar, *member)
    return buf.getvalue()


def _tar_of(*members: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for member in members:
            remote_mux._add_bytes(tar, *member)
    return buf.getvalue()


def _link(name: str, target: str, kind: bytes = tarfile.SYMTYPE) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info


def _tree(path: Path) -> list[str]:
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def _shell_function(text: str, name: str) -> str:
    """The code of the shell function ``name`` in a node script, without its
    comment lines."""
    found = re.search(rf"\n{name}\(\) \{{\n(.*?)\n\}}\n", text, re.DOTALL)
    assert found, f"no {name}() in the script"
    lines = found.group(1).splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _grant_by_default_acl(path: Path) -> None:
    """Give ``path`` a default ACL of u::rwx g::r-x o::r-x -- the shape a
    GitHub runner home carries -- written as the kernel's own xattr, so no
    setfacl is needed. Where the filesystem keeps no POSIX ACLs, or keeps one
    that does not override the umask, there is nothing to prove."""
    user_obj, group_obj, other, no_id = 0x01, 0x04, 0x20, 0xFFFFFFFF
    blob = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perm, no_id)
        for tag, perm in ((user_obj, 7), (group_obj, 5), (other, 5))
    )
    try:
        os.setxattr(path, "system.posix_acl_default", blob)
    except OSError as exc:
        _no_real_acl(f"no POSIX default ACL on this filesystem: {exc}")
    probe = path / ".acl-probe"
    mask = os.umask(0o077)
    try:
        probe.mkdir()
    finally:
        os.umask(mask)
    mode = stat.S_IMODE(probe.stat().st_mode)
    probe.rmdir()
    if mode == 0o700:
        _no_real_acl("a default ACL here does not override the umask")


def _no_real_acl(reason: str) -> NoReturn:
    # A skip on a dev box; on CI a runner that cannot carry the canary is a
    # provisioning bug, never a quiet pass.
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(reason)
    pytest.skip(reason)


# Shadows the script's own `umask` with one pinned to 000. The most
# permissive default ACL leaves a new folder exactly its creation's mode
# argument, which is what umask 000 leaves: owner-only here is owner-only
# under EVERY default ACL, on any filesystem, with no setfacl.
_UMASK_000 = "umask() { builtin umask 000; }\nbuiltin umask 000\n"


def _refuses_in_raw_bytes(folder: str) -> str:
    """``refuses(folder, MKDIR_REFUSED)``, with a reason that carries a
    terminal-title sequence and two bytes that are not UTF-8."""
    return (
        f'case "$last" in {shlex.quote(folder)})\n'
        "  printf 'mkdir: \\033]0;x\\007denied \\377\\376\\n' >&2\n"
        "  exit 1 ;;\n"
        "esac\n"
        'exec "$real" "$@"\n'
    )


# bring_up.sh's mkdir_private is its only `mkdir -m`: every other mkdir there
# (the scratch folder beside the payload) is the real one.
_ONLY_MKDIR_PRIVATE = '[ "$1" = -m ] || exec "$real" "$@"\n'


@pytest.mark.skipif(sys.platform != "linux", reason="nodes are Linux; /proc, stat -c")
class TestSampleShOnARealShell:
    """``magent_sample``'s claude_auth: the same three file checks doctor's
    claude-auth makes, read by the one parse -- and the token never printed."""

    TOKEN = "sk-ant-oat01-DECOY-" + "ab12_-" * 16

    def _sample(self, tmp_path) -> tuple[bytes, LoadSample]:
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        _exe(bindir / "tmux", "#!/bin/sh\nexit 1\n")
        result = subprocess.run(
            ["bash", "-s", "--", remote_mux.SOCKET],
            input=node_scripts.script("sample").encode("utf-8"),
            env={"HOME": str(tmp_path / "home"), "PATH": f"{bindir}:/usr/bin:/bin"},
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout, nodes._load_sample(json.loads(result.stdout))

    def _token_file(self, tmp_path, text: str, mode: int = 0o600) -> Path:
        path = tmp_path / "home" / ".magent" / "claude-oauth-token"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_no_token_file_says_false(self, tmp_path):
        (tmp_path / "home").mkdir()

        _, sample = self._sample(tmp_path)

        assert sample.claude_auth is False

    def test_an_owner_only_subscription_token_says_true_and_is_not_printed(
        self, tmp_path
    ):
        self._token_file(tmp_path, self.TOKEN + "\n")

        raw, sample = self._sample(tmp_path)

        assert sample.claude_auth is True
        assert b"sk-ant" not in raw

    @pytest.mark.parametrize(
        ("text", "mode"),
        [
            (TOKEN + "\n", 0o644),  # readable by others: doctor fails it too
            ("sentinel-secret-9d2a\n", 0o600),  # not a subscription token
            ("", 0o600),
        ],
    )
    def test_a_token_doctor_would_fail_says_false(self, tmp_path, text, mode):
        self._token_file(tmp_path, text, mode)

        _, sample = self._sample(tmp_path)

        assert sample.claude_auth is False

    def test_a_link_to_a_good_token_says_false(self, tmp_path):
        real = tmp_path / "elsewhere"
        real.write_text(self.TOKEN + "\n", encoding="utf-8")
        real.chmod(0o600)
        link = tmp_path / "home" / ".magent" / "claude-oauth-token"
        link.parent.mkdir(parents=True)
        link.symlink_to(real)

        _, sample = self._sample(tmp_path)

        assert sample.claude_auth is False


@pytest.mark.skipif(
    sys.platform != "linux", reason="nodes are Linux; real bash/git/tar"
)
@needs_git
class TestBringUpShOnARealShell:
    @pytest.fixture
    def rig(self, tmp_path, monkeypatch):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _exe(bindir / "ssh", _SSH_SHIM)
        _exe(bindir / "tmux", _FAKE_TMUX)
        state = tmp_path / "tmux-state"
        (state / "sessions").mkdir(parents=True)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/local/bin:/usr/bin:/bin")
        monkeypatch.setenv("FAKE_TMUX_STATE", str(state))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setattr(remote_mux, "find_ssh", lambda: str(bindir / "ssh"))
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        origin, clone = make_origin_and_clone(tmp_path)
        (clone / ".env").write_bytes(b"SECRET=hunter2\n")
        memory = tmp_path / "local-memory"
        memory.mkdir()
        (memory / "MEMORY.md").write_bytes(b"- remember\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        node = Node(
            nick="second", host="localhost", user="me", root=str(tmp_path / "node")
        )
        root = tmp_path / "node" / "api"
        recipe = Recipe(
            project="api",
            sid="api",
            repos=(RepoSpec(url=str(origin), branch="main", remote_dir=str(root)),),
            push_files=(clone / ".env",),
            memory_dir=memory,
            remote_root=str(root),
            local_root=clone,
            tool="claude",
            command="claude --continue",
            fresh_command="claude",
        )
        return {
            "node": node,
            "recipe": recipe,
            "root": root,
            "clone": clone,
            "state": state,
            "outside": outside,
            "enc": nodes.encoded_project_dir(str(root)),
        }

    def _session(self, rig, sid="api"):
        return (rig["state"] / "sessions" / sid).read_text(encoding="utf-8")

    def _log(self, rig):
        return (rig["state"] / "calls.log").read_text(encoding="utf-8")

    def _applied(self, rig):
        """What the fake tmux TOOK: the set/setw/rename-window calls a live
        session accepted. ``calls.log`` has every call, refused or not."""
        path = rig["state"] / "applied.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def _push_raw(self, rig, payload: bytes):
        root = str(rig["root"])
        return remote_mux.run_script(
            rig["node"],
            "bring_up",
            ["push", "api", root, nodes.encoded_project_dir(root)],
            timeout_s=30,
            stdin=payload,
        )

    def test_a_first_bring_up_clones_ships_seeds_and_starts_fresh(self, rig):
        root, clone = rig["root"], rig["clone"]
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert (result.sid, result.attached_existing, result.cwd) == (
            "api",
            False,
            str(root),
        )
        assert result.commits == {str(root): git(clone, "rev-parse", "HEAD")}
        assert result.shipped == (".env",)
        assert (root / "README.md").read_text(encoding="utf-8") == "hello\n"
        env = root / ".env"
        assert env.read_bytes() == b"SECRET=hunter2\n"
        assert stat.S_IMODE(env.stat().st_mode) == 0o600
        seeded = (
            Path.home() / ".claude" / "projects" / rig["enc"] / "memory" / "MEMORY.md"
        )
        assert seeded.read_bytes() == b"- remember\n"
        assert stat.S_IMODE(seeded.stat().st_mode) == 0o600
        # No transcript on the node for this folder: the fresh form runs.
        assert (
            self._session(rig)
            == f"cwd={root}\nenv=LANG=C.UTF-8\ncmd=bash -lc {remote_mux.SESSION_AUTH_PRELUDE}exec claude\n"
        )

    def test_a_first_bring_up_trusts_the_project_folder_only(self, rig):
        # Claude Code's trust prompt defaults to "exit" and nobody is at a
        # node's pane to answer it: the folder is trusted before the agent
        # starts, and nothing else in ~/.claude.json changes.
        claude_json = Path.home() / ".claude.json"
        claude_json.write_text(
            json.dumps({"numStartups": 7, "projects": {"/elsewhere": {"x": 1}}}),
            encoding="utf-8",
        )
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert json.loads(claude_json.read_text(encoding="utf-8")) == {
            "numStartups": 7,
            "projects": {
                "/elsewhere": {"x": 1},
                str(rig["root"]): {"hasTrustDialogAccepted": True},
            },
        }

    def test_a_trust_that_cannot_be_written_still_starts_the_session(self, rig):
        # Like the decoration: the prompt comes back, the session is not lost.
        (Path.home() / ".claude.json").write_text("{torn", encoding="utf-8")
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert result.attached_existing is False
        assert "cmd=" in self._session(rig)

    def test_the_session_keeps_the_users_umask(self, rig):
        # umask 077 guards the payload's secrets; the agent (and the tmux
        # server it may start) must not inherit it.
        mask = os.umask(0o022)
        os.umask(mask)
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert (rig["state"] / "umask").read_text(
            encoding="utf-8"
        ).strip() == f"{mask:04o}"

    def test_a_transcript_on_the_node_resumes_instead(self, rig):
        store = Path.home() / ".claude" / "projects" / rig["enc"]
        store.mkdir(parents=True)
        (store / "abc.jsonl").write_bytes(b"{}\n")
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert (
            f"cmd=bash -lc {remote_mux.SESSION_AUTH_PRELUDE}exec claude --continue\n"
            in self._session(rig)
        )

    def test_existing_memory_on_the_node_is_never_overwritten(self, rig):
        memory = Path.home() / ".claude" / "projects" / rig["enc"] / "memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_bytes(b"node's own\n")
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert (memory / "MEMORY.md").read_bytes() == b"node's own\n"

    def test_a_memory_folder_that_is_a_dangling_link_is_never_written_through(
        self, rig
    ):
        store = Path.home() / ".claude" / "projects" / rig["enc"]
        store.mkdir(parents=True)
        (store / "memory").symlink_to(rig["outside"] / "mem")
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert not (rig["outside"] / "mem").exists()
        assert (store / "memory").is_symlink()

    def test_a_live_session_is_attached_and_nothing_else_is_touched(self, rig):
        state = rig["state"]
        (state / "sessions" / "api").write_bytes(b"cwd=/x\ncmd=old\n")
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert result.attached_existing is True
        assert not rig["root"].exists()
        assert "new-session" not in self._log(rig)
        assert "set -t =api: status-left-length 18\n" in self._applied(rig)

    def test_a_second_bring_up_fast_forwards_to_origin(self, rig):
        clone, state = rig["clone"], rig["state"]
        remote_mux.bring_up(rig["node"], rig["recipe"])
        (state / "sessions" / "api").unlink()
        commit(clone, name="b.txt", text="b\n", message="second")
        git(clone, "push", "-q", "origin", "main")
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert result.commits == {str(rig["root"]): git(clone, "rev-parse", "HEAD")}
        assert (rig["root"] / "b.txt").exists()

    def test_a_dirty_node_tree_is_exit_3_naming_allow_dirty(self, rig):
        state = rig["state"]
        remote_mux.bring_up(rig["node"], rig["recipe"])
        (state / "sessions" / "api").unlink()
        (rig["root"] / "README.md").write_bytes(b"edited on the node\n")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 3
        assert "--allow-dirty" in info.value.stderr_tail
        # ...and --allow-dirty starts it anyway, leaving the edit alone.
        remote_mux.bring_up(rig["node"], rig["recipe"], allow_dirty=True)
        assert (rig["root"] / "README.md").read_bytes() == b"edited on the node\n"

    def _unshipped(self, rig) -> Recipe:
        # No push file lands in the clone: its tree is exactly origin's.
        return dataclasses.replace(rig["recipe"], push_files=())

    def test_a_clean_tree_is_reported_clean(self, rig):
        result = remote_mux.bring_up(rig["node"], self._unshipped(rig))
        assert result.dirty == {str(rig["root"]): False}

    def test_an_untracked_file_is_reported_dirty_and_not_refused(self, rig):
        # The refusal ignores untracked files; the report counts them, as
        # repo_status.sh does -- "clean" would say they are not there.
        remote_mux.bring_up(rig["node"], self._unshipped(rig))
        (rig["state"] / "sessions" / "api").unlink()
        (rig["root"] / "notes.txt").write_bytes(b"node only\n")
        result = remote_mux.bring_up(rig["node"], self._unshipped(rig))
        assert result.attached_existing is False
        assert result.dirty == {str(rig["root"]): True}

    def test_a_shipped_file_git_does_not_ignore_reads_as_dirty(self, rig):
        # Read after the ship: the tree the session starts on, which is
        # what repo_status.sh would report at that moment.
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert git(rig["root"], "status", "--porcelain") == "?? .env"
        assert result.dirty == {str(rig["root"]): True}

    def test_allow_dirty_reports_no_tree_state(self, rig):
        # --allow-dirty looks at nothing, so it claims nothing either way.
        result = remote_mux.bring_up(
            rig["node"], self._unshipped(rig), allow_dirty=True
        )
        assert result.commits != {}
        assert result.dirty == {}

    def test_an_attach_reports_no_tree_state(self, rig):
        (rig["state"] / "sessions" / "api").write_bytes(b"cwd=/x\ncmd=old\n")
        assert remote_mux.bring_up(rig["node"], rig["recipe"]).dirty == {}

    def _up_then_stop(self, rig) -> Path:
        # A first bring-up, then the session gone: the next one reaches git.
        remote_mux.bring_up(rig["node"], rig["recipe"])
        (rig["state"] / "sessions" / "api").unlink()
        return rig["root"]

    def _origin_moves_on(self, rig) -> None:
        commit(rig["clone"], name="o.txt", text="o\n", message="on origin")
        git(rig["clone"], "push", "-q", "origin", "main")

    @pytest.mark.parametrize("allow_dirty", [False, True])
    def test_a_node_commit_no_branch_holds_is_exit_3_naming_it(self, rig, allow_dirty):
        # Checking out the branch would orphan it: never, --allow-dirty or not.
        root = self._up_then_stop(rig)
        git(root, "checkout", "-q", "--detach")
        commit(root, name="n.txt", text="n\n", message="node only")
        mine = git(root, "rev-parse", "HEAD")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"], allow_dirty=allow_dirty)
        assert info.value.rc == 3
        assert git(root, "rev-parse", "--short", "HEAD") in info.value.stderr_tail
        assert "detached" in info.value.stderr_tail
        assert git(root, "rev-parse", "HEAD") == mine

    def test_a_node_commit_only_a_stash_holds_is_exit_3(self, rig):
        # refs/stash is no keeper: a later `git stash drop` loses the commit.
        root = self._up_then_stop(rig)
        git(root, "checkout", "-q", "--detach")
        commit(root, name="n.txt", text="n\n", message="node only")
        mine = git(root, "rev-parse", "HEAD")
        (root / "n.txt").write_text("stashed\n", encoding="utf-8")
        git(root, "stash", "-q")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"], allow_dirty=True)
        assert info.value.rc == 3
        assert "a commit no branch or tag holds" in info.value.stderr_tail
        assert git(root, "rev-parse", "HEAD") == mine

    def test_a_detached_head_a_branch_holds_is_brought_back_to_the_branch(self, rig):
        root = self._up_then_stop(rig)
        git(root, "checkout", "-q", "--detach")
        self._origin_moves_on(rig)
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert git(root, "symbolic-ref", "--short", "HEAD") == "main"
        assert result.commits == {str(root): git(rig["clone"], "rev-parse", "HEAD")}

    def test_a_node_on_another_branch_is_switched_and_says_so(self, rig, monkeypatch):
        root = self._up_then_stop(rig)
        git(root, "checkout", "-q", "-b", "side")
        seen: list[bytes] = []
        real = remote_mux.run_script

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            seen.append(result.stderr)
            return result

        monkeypatch.setattr(remote_mux, "run_script", spy)
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert git(root, "symbolic-ref", "--short", "HEAD") == "main"
        assert f"magent: {root} was on side; switching it to main" in seen[-1].decode()

    def test_a_node_commit_that_diverged_from_origin_is_exit_5_and_kept(self, rig):
        root = self._up_then_stop(rig)
        commit(root, name="n.txt", text="n\n", message="node only")
        mine = git(root, "rev-parse", "HEAD")
        self._origin_moves_on(rig)
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 5
        assert "could not fast-forward (local changes or divergence)" in (
            info.value.stderr_tail
        )
        assert git(root, "rev-parse", "HEAD") == mine

    def test_a_divergence_refusal_leaves_the_tree_on_its_own_branch(self, rig):
        root = self._up_then_stop(rig)
        commit(root, name="n.txt", text="n\n", message="node only")
        git(root, "checkout", "-q", "-b", "side")
        self._origin_moves_on(rig)
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 5
        assert git(root, "symbolic-ref", "--short", "HEAD") == "side"

    def test_a_git_status_that_fails_is_exit_5_naming_it(self, rig):
        # Not "clean": an unreadable tree is never waved through as unchanged.
        root = self._up_then_stop(rig)
        (root / ".git" / "HEAD").write_bytes(b"garbage\n")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 5
        assert f"magent: git status failed in {root}" in info.value.stderr_tail

    def test_a_url_with_credentials_never_reaches_a_message(self, rig, monkeypatch):
        monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
        url = "https://someone:sekret@127.0.0.1:1/x.git"
        root = str(rig["root"])
        header = _header_of(
            "MAGENT1",
            "0",
            "1",
            url,
            "main",
            root,
            "3",
            "bash",
            "-lc",
            "exec claude",
            "0",
        )
        with pytest.raises(RemoteError) as info:
            remote_mux.run_script(
                rig["node"],
                "bring_up",
                ["up", "api", root, nodes.encoded_project_dir(root)],
                timeout_s=30,
                stdin=_raw_payload(header=header),
            )
        assert info.value.rc == 5
        assert (
            "magent: git clone of https://***@127.0.0.1:1/x.git failed"
            in info.value.stderr_tail
        )
        assert "sekret" not in info.value.stderr_tail

    def test_a_tmux_older_than_3_2_is_exit_4(self, rig, monkeypatch):
        monkeypatch.setenv("FAKE_TMUX_VERSION", "tmux 3.1c")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 4
        assert "magent: tmux 3.1c is too old; magent needs tmux 3.2 or newer" in (
            info.value.stderr_tail
        )

    def test_a_session_that_will_not_start_is_exit_4(self, rig, monkeypatch):
        monkeypatch.setenv("FAKE_TMUX_FAIL_NEW", "1")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 4
        assert "magent: tmux could not start session api" in info.value.stderr_tail

    def test_a_session_that_exits_as_soon_as_it_starts_is_exit_4(
        self, rig, monkeypatch
    ):
        monkeypatch.setenv("FAKE_TMUX_DIE_AFTER_NEW", "1")
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 4
        assert "magent: session api exited as soon as it started" in (
            info.value.stderr_tail
        )

    def test_the_work_folder_is_gone_after_a_success_and_after_a_refusal(
        self, rig, tmp_path, monkeypatch
    ):
        # The unpacked payload holds secrets; the EXIT trap removes it on
        # every path out, `die` included.
        work = tmp_path / "script-tmp"
        work.mkdir()
        monkeypatch.setenv("TMPDIR", str(work))
        remote_mux.bring_up(rig["node"], rig["recipe"])
        assert list(work.iterdir()) == []
        (rig["state"] / "sessions" / "api").unlink()
        monkeypatch.setenv("FAKE_TMUX_FAIL_NEW", "1")
        with pytest.raises(RemoteError):
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert list(work.iterdir()) == []

    def test_a_control_character_in_a_result_field_still_parses(self, rig):
        # The result is ONE JSON line: every C0 character is escaped.
        root = rig["root"].with_name("api\x01\x1b")
        root.mkdir(parents=True)
        result = remote_mux.run_script(
            rig["node"],
            "bring_up",
            ["push", "api", str(root), nodes.encoded_project_dir(str(rig["root"]))],
            timeout_s=30,
            stdin=_raw_payload(("project/.env", b"K=V\n")),
        )
        assert json.loads(result.stdout.decode().splitlines()[-1])["cwd"] == str(root)

    @pytest.mark.parametrize(
        ("mode", "root", "stdin", "said"),
        [
            pytest.param("pull", "ok", "push", "unknown mode: pull", id="mode"),
            pytest.param(
                "push", "rel", "push", "the project root must be absolute", id="root"
            ),
            pytest.param(
                "push", "ok", "nohdr", "payload has no header", id="no-header"
            ),
            pytest.param(
                "push", "ok", "magic", "unknown payload header: MAGENT9", id="magic"
            ),
            pytest.param("push", "ok", "short", "truncated payload header", id="short"),
            pytest.param(
                "push", "ok", "count", "bad count in payload header", id="count"
            ),
            pytest.param("up", "ok", "push", "no command to start", id="no-command"),
        ],
    )
    def test_each_bad_input_is_exit_2_in_the_scripts_own_words(
        self, rig, mode, root, stdin, said
    ):
        rig["root"].mkdir(parents=True)
        where = str(rig["root"]) if root == "ok" else "node/api"
        payload = {
            "push": _raw_payload(),
            "nohdr": _tar_of(("decorate", b"")),
            "magic": _raw_payload(header=_header_of("MAGENT9", "1", "0", "0", "0")),
            "short": _raw_payload(header=b"MAGENT1\0"),
            "count": _raw_payload(header=_header_of("MAGENT1", "1", "x", "0", "0")),
        }[stdin]
        with pytest.raises(RemoteError) as info:
            remote_mux.run_script(
                rig["node"],
                "bring_up",
                [mode, "api", where, nodes.encoded_project_dir(str(rig["root"]))],
                timeout_s=30,
                stdin=payload,
            )
        assert info.value.rc == 2
        assert f"magent: {said}" in info.value.stderr_tail

    def test_the_decoration_brands_the_node(self, rig):
        # Read from what the fake tmux TOOK, never from what was sent: every
        # decoration line is `|| true`, so a target tmux refuses (a bare
        # `=sid` on set/setw/rename-window) left this rig green on calls.log.
        remote_mux.bring_up(rig["node"], rig["recipe"])
        applied = self._applied(rig)
        assert (
            "set -t =api: status-left #[bold,fg=green] magent #[default]@second"
            in applied
        )
        assert "set -t =api: status-left-length 18\n" in applied
        # All eight option commands landed, not only the two named above.
        sent = [
            " ".join(argv[3:])
            for argv in remote_mux.decoration_args("api", "second", False)
            if argv[3] in ("set", "setw", "rename-window")
        ]
        assert len(sent) == 8
        assert applied.splitlines() == sent

    def test_the_fake_tmux_reads_a_target_as_tmux_does(self, rig):
        # The rig's judge of the decoration. A session command takes a bare
        # `=sid`; set/setw/rename-window read -t as a PANE/WINDOW target and
        # refuse one (tmux 3.4: "no such session: =api", exit 1), taking the
        # exact session only as `=sid:`.
        (rig["state"] / "sessions" / "api").write_bytes(b"cmd=x\n")

        def tmux(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["tmux", "-L", "magent", *args],
                capture_output=True,
                text=True,
                timeout=30,
            )

        assert tmux("has-session", "-t", "=api").returncode == 0
        assert tmux("has-session", "-t", "=web").returncode == 1
        refused = tmux("set", "-t", "=api", "status-left", "X")
        assert (refused.returncode, refused.stderr) == (1, "no such session: =api\n")
        assert tmux("setw", "-t", "=api", "automatic-rename", "off").returncode == 1
        assert tmux("rename-window", "-t", "=api", "api").returncode == 1
        assert tmux("set", "-t", "=web:", "status-left", "X").returncode == 1
        assert self._applied(rig) == ""
        assert tmux("set", "-t", "=api:", "status-left", "X").returncode == 0
        assert self._applied(rig) == "set -t =api: status-left X\n"

    def test_an_encoded_name_outside_the_alphabet_is_exit_2(self, rig):
        with pytest.raises(RemoteError) as info:
            remote_mux.run_script(
                rig["node"],
                "bring_up",
                ["up", "api", str(rig["root"]), "../evil"],
                timeout_s=30,
                stdin=_raw_payload(),
            )
        assert info.value.rc == 2
        assert "magent: bad encoded project name: ../evil" in info.value.stderr_tail

    def test_a_dash_led_encoded_name_seeds_resumes_and_ships(self, rig):
        # Every encoded name starts with "-" (/home/x is -home-x): nothing
        # that takes it, or a path built from it, may read it as an option.
        assert rig["enc"].startswith("-")
        store = Path.home() / ".claude" / "projects" / rig["enc"]
        store.mkdir(parents=True)
        (store / "abc.jsonl").write_bytes(b"{}\n")
        result = remote_mux.bring_up(rig["node"], rig["recipe"])
        assert result.shipped == (".env",)
        assert (store / "memory" / "MEMORY.md").read_bytes() == b"- remember\n"
        assert (
            f"cmd=bash -lc {remote_mux.SESSION_AUTH_PRELUDE}exec claude --continue\n"
            in self._session(rig)
        )

    @pytest.mark.parametrize(
        "field", ["url", "branch", "dir"], ids=["url", "branch", "relative-dir"]
    )
    def test_a_repo_token_that_could_be_an_option_is_exit_2(self, rig, field):
        # Defense in depth: the PC refuses these too, but the node reads the
        # header as untrusted input like every other member.
        marker = rig["outside"] / "ran"
        repo = {"url": str(rig["clone"]), "branch": "main", "dir": str(rig["root"])}
        repo[field] = {
            "url": f"--upload-pack=touch {marker}",
            "branch": f"--upload-pack=touch {marker}",
            "dir": "-api",
        }[field]
        header = _header_of(
            "MAGENT1",
            "0",
            "1",
            repo["url"],
            repo["branch"],
            repo["dir"],
            "3",
            "bash",
            "-lc",
            "exec claude",
            "0",
        )
        root = str(rig["root"])
        with pytest.raises(RemoteError) as info:
            remote_mux.run_script(
                rig["node"],
                "bring_up",
                ["up", "api", root, nodes.encoded_project_dir(root)],
                timeout_s=30,
                stdin=_raw_payload(header=header),
            )
        assert info.value.rc == 2
        assert {
            "url": "a repo url may not start with -",
            "branch": "a branch may not start with -",
            "dir": "a repo folder must be absolute: -api",
        }[field] in info.value.stderr_tail
        assert not marker.exists()
        assert not rig["root"].exists()
        assert not (rig["state"] / "sessions" / "api").exists()

    def test_pushing_before_the_folder_exists_is_exit_5(self, rig):
        with pytest.raises(RemoteError) as info:
            remote_mux.push_files(rig["node"], rig["recipe"])
        assert info.value.rc == 5
        assert "is not on this node yet; bring the project up first" in (
            info.value.stderr_tail
        )

    def test_pushing_into_a_running_project_rewrites_the_files(self, rig):
        remote_mux.bring_up(rig["node"], rig["recipe"])
        (rig["clone"] / ".env").write_bytes(b"SECRET=rotated\n")
        assert remote_mux.push_files(rig["node"], rig["recipe"]) == [".env"]
        assert (rig["root"] / ".env").read_bytes() == b"SECRET=rotated\n"

    # The node-side half of containment: the payload is checked on the PC, but
    # the node trusts no member name and no link it finds in its own folders.

    @pytest.mark.parametrize(
        "member",
        [
            pytest.param("/ABS", id="absolute"),
            pytest.param("project/../../../DOTDOT", id="dotdot"),
            pytest.param("memory/../../DOTDOT", id="memory-dotdot"),
        ],
    )
    def test_a_member_name_that_can_leave_its_folder_is_exit_2(self, rig, member):
        rig["root"].mkdir(parents=True)
        name = str(rig["outside"]) + member if member.startswith("/") else member
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload((name, b"x\n")))
        assert info.value.rc == 2
        assert "would land outside its folder" in info.value.stderr_tail
        assert _tree(rig["root"]) == []
        assert _tree(rig["outside"]) == []

    @pytest.mark.parametrize(
        "member",
        [
            pytest.param(("project/.env", tarfile.SYMTYPE), id="symlink"),
            pytest.param(("memory/MEMORY.md", tarfile.SYMTYPE), id="memory-symlink"),
            pytest.param(("project/.env", tarfile.LNKTYPE), id="hardlink"),
        ],
    )
    def test_a_link_in_the_payload_is_exit_2_and_never_created(self, rig, member):
        rig["root"].mkdir(parents=True)
        name, kind = member
        secret = rig["outside"] / "secret"
        secret.write_bytes(b"mine\n")
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload(_link(name, str(secret), kind)))
        assert info.value.rc == 2
        assert _tree(rig["root"]) == []

    def test_a_folder_on_the_node_that_links_outside_is_never_written_through(
        self, rig
    ):
        root = rig["root"]
        root.mkdir(parents=True)
        (root / "config").symlink_to(rig["outside"])
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload(("project/config/.env", b"K=V\n")))
        assert info.value.rc == 5
        assert "outside" in info.value.stderr_tail
        assert _tree(rig["outside"]) == []

    def test_a_file_on_the_node_that_links_outside_is_never_written_through(self, rig):
        root = rig["root"]
        root.mkdir(parents=True)
        secret = rig["outside"] / "secret"
        secret.write_bytes(b"mine\n")
        (root / ".env").symlink_to(secret)
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload(("project/.env", b"K=V\n")))
        assert info.value.rc == 5
        assert secret.read_bytes() == b"mine\n"

    def test_a_member_name_ending_in_a_newline_is_exit_2_and_never_written_through(
        self, rig
    ):
        # $(realpath ...) strips the trailing newline: `project/.env\n` would
        # resolve as `$root/.env` and the copy would follow the node's link.
        root = rig["root"]
        root.mkdir(parents=True)
        secret = rig["outside"] / "secret"
        secret.write_bytes(b"mine\n")
        (root / ".env").symlink_to(secret)
        with pytest.raises(RemoteError) as info:
            self._push_raw(
                rig,
                _raw_payload(("project/a.txt", b"a\n"), ("project/.env\n", b"K=V\n")),
            )
        assert info.value.rc == 2
        assert "control character" in info.value.stderr_tail
        assert secret.read_bytes() == b"mine\n"
        # Refused before anything was written, the good member included.
        assert _tree(root) == [".env"]

    def test_a_folder_whose_name_ends_in_a_newline_is_resolved_as_itself(self, rig):
        # The containment base goes through the same newline-safe capture: a
        # bare $(realpath) would resolve `api\n` as `api` and refuse the push.
        root = rig["root"].with_name("api\n")
        root.mkdir(parents=True)
        result = remote_mux.run_script(
            rig["node"],
            "bring_up",
            ["push", "api", str(root), nodes.encoded_project_dir(str(rig["root"]))],
            timeout_s=30,
            stdin=_raw_payload(("project/.env", b"K=V\n")),
        )
        assert json.loads(result.stdout)["shipped"] == [".env"]
        assert (root / ".env").read_bytes() == b"K=V\n"
        assert not rig["root"].exists()

    def test_a_push_leaves_every_shipped_file_owner_only(self, rig):
        # A file already on the node at 0644 is REPLACED by a 0600 one, never
        # rewritten in place (a reader holding it open never sees the secret).
        remote_mux.bring_up(rig["node"], rig["recipe"])
        env = rig["root"] / ".env"
        env.chmod(0o644)
        before = env.stat().st_ino
        remote_mux.push_files(rig["node"], rig["recipe"])
        assert stat.S_IMODE(env.stat().st_mode) == 0o600
        assert env.stat().st_ino != before
        assert [
            p.name for p in rig["root"].iterdir() if p.name.startswith(".magent")
        ] == []

    def test_a_folder_created_on_the_way_is_owner_only(self, rig):
        # The folders copy_tree makes are 0700, not only the files 0600.
        root = rig["root"]
        root.mkdir(parents=True)
        self._push_raw(rig, _raw_payload(("project/sub/.env", b"K=V\n")))
        assert stat.S_IMODE((root / "sub").stat().st_mode) == 0o700
        assert (root / "sub" / ".env").read_bytes() == b"K=V\n"

    @pytest.fixture(params=["umask-000-model", "real-acl"])
    def ignored_umask(self, request, monkeypatch):
        """What a default ACL on a parent does to a new folder: the umask
        stops counting. ``umask-000-model`` is the deterministic gate (see
        ``_UMASK_000``); ``real-acl`` is the canary that the model matches
        the kernel. Returns the step that readies a parent folder."""
        if request.param == "real-acl":
            return _grant_by_default_acl
        script = node_scripts.script

        def blind(name: str) -> str:
            head, sep, rest = script(name).partition("\nset -euo pipefail\n")
            assert sep, f"{name}.sh has no `set -euo pipefail` line"
            return head + sep + _UMASK_000 + rest

        monkeypatch.setattr(node_scripts, "script", blind)
        return lambda path: None

    def test_a_default_acl_cannot_widen_a_folder_created_on_the_way(
        self, rig, ignored_umask
    ):
        # A default ACL on the parent makes the kernel ignore the umask: under
        # `umask 077` alone, sub/ and sub/deeper/ came out 0755, listable by
        # anyone. The file itself stays 0600 either way (mktemp).
        root = rig["root"]
        root.mkdir(parents=True)
        ignored_umask(root)
        self._push_raw(rig, _raw_payload(("project/sub/deeper/.env", b"K=V\n")))
        modes = [
            stat.S_IMODE(p.stat().st_mode)
            for p in (
                root / "sub",
                root / "sub" / "deeper",
                root / "sub" / "deeper" / ".env",
            )
        ]
        assert modes == [0o700, 0o700, 0o600]

    def test_a_folder_already_on_the_node_keeps_its_own_mode(self, rig):
        # Only a folder the script made is 0700: one that was already there is
        # the node's own, and a push is no reason to chmod it.
        root = rig["root"]
        (root / "sub").mkdir(parents=True)
        root.chmod(0o751)
        (root / "sub").chmod(0o755)
        self._push_raw(rig, _raw_payload(("project/sub/deeper/.env", b"K=V\n")))
        modes = [
            stat.S_IMODE(p.stat().st_mode)
            for p in (root, root / "sub", root / "sub" / "deeper")
        ]
        assert modes == [0o751, 0o755, 0o700]

    def test_a_default_acl_cannot_widen_the_seeded_memory_folders(
        self, rig, ignored_umask
    ):
        # The seed lands under ~/.claude, on a home that may carry a default
        # ACL: every folder the seed creates is 0700, and ~/.claude, already
        # there, keeps its own mode.
        home = Path.home()
        ignored_umask(home)
        claude = home / ".claude"
        claude.mkdir()
        claude.chmod(0o755)
        remote_mux.bring_up(rig["node"], rig["recipe"])
        store = claude / "projects" / rig["enc"]
        modes = [
            stat.S_IMODE(p.stat().st_mode)
            for p in (claude, claude / "projects", store, store / "memory")
        ]
        assert modes == [0o755, 0o700, 0o700, 0o700]
        assert stat.S_IMODE((store / "memory" / "MEMORY.md").stat().st_mode) == 0o600

    def test_a_folder_another_bring_up_made_first_is_not_a_refusal(
        self, rig, tmp_path, monkeypatch
    ):
        # One person's two PCs bring up at once on a fresh node: every folder
        # the walk found missing, the other mkdir_private made (0700) a moment
        # before this mkdir ran. mkdir -p shrugged that off; so must this, and
        # mkdir's "File exists" never reaches the screen.
        root = rig["root"]
        root.mkdir(parents=True)
        path_shim(tmp_path, monkeypatch, "mkdir", _ONLY_MKDIR_PRIVATE + LOSES_THE_RACE)
        result = self._push_raw(
            rig, _raw_payload(("project/sub/deeper/.env", b"K=V\n"))
        )
        assert result.returncode == 0
        assert b"mkdir" not in result.stderr
        assert json.loads(result.stdout)["shipped"] == ["sub/deeper/.env"]
        modes = [
            stat.S_IMODE(p.stat().st_mode)
            for p in (
                root / "sub",
                root / "sub" / "deeper",
                root / "sub" / "deeper" / ".env",
            )
        ]
        assert modes == [0o700, 0o700, 0o600]

    def test_a_seed_folder_another_bring_up_made_first_is_not_a_refusal(
        self, rig, tmp_path, monkeypatch
    ):
        # The seed's walk, from a home with no ~/.claude yet, loses the same
        # race on every folder: the bring-up goes on and the seed lands.
        path_shim(tmp_path, monkeypatch, "mkdir", _ONLY_MKDIR_PRIVATE + LOSES_THE_RACE)
        remote_mux.bring_up(rig["node"], rig["recipe"])
        claude = Path.home() / ".claude"
        memory = claude / "projects" / rig["enc"] / "memory"
        assert (memory / "MEMORY.md").read_bytes() == b"- remember\n"
        modes = [
            stat.S_IMODE(p.stat().st_mode)
            for p in (claude, claude / "projects", memory.parent, memory)
        ]
        assert modes == [0o700] * 4

    def test_a_folder_that_cannot_be_made_is_refused_in_the_scripts_words(
        self, rig, tmp_path, monkeypatch
    ):
        # A mkdir that really fails, and leaves nothing: the push dies with
        # exit 5 and the script's own line last, mkdir's reason above it --
        # nodes.log's, never the row's -- and nothing written.
        root = rig["root"]
        root.mkdir(parents=True)
        path_shim(tmp_path, monkeypatch, "mkdir", refuses(f"{root}/sub", MKDIR_REFUSED))
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload(("project/sub/deeper/.env", b"K=V\n")))
        assert info.value.rc == 5
        lines = info.value.stderr_tail.splitlines()
        assert lines[-1] == "magent: cannot create a folder for sub/deeper/.env"
        reason = f"mkdir: cannot create directory '{root}/sub': Permission denied"
        assert reason in lines[:-1]
        assert reason in str(info.value)  # what launch logs
        assert launch._node_error_text(info.value) == (
            "cannot create a folder for sub/deeper/.env"
        )
        assert _tree(root) == []

    def test_a_refusals_raw_bytes_reach_the_error_and_never_the_row(
        self, rig, tmp_path, monkeypatch
    ):
        # mkdir's words are the node's own, whatever their bytes: $why hands
        # them on whole -- the ESC sequence as it was, a byte that is not
        # UTF-8 as U+FFFD -- for launch to log escaped, and the row is still
        # the script's own line.
        root = rig["root"]
        root.mkdir(parents=True)
        path_shim(tmp_path, monkeypatch, "mkdir", _refuses_in_raw_bytes(f"{root}/sub"))
        with pytest.raises(RemoteError) as info:
            self._push_raw(rig, _raw_payload(("project/sub/deeper/.env", b"K=V\n")))
        lines = info.value.stderr_tail.splitlines()
        assert lines[-1] == "magent: cannot create a folder for sub/deeper/.env"
        fffd = "\N{REPLACEMENT CHARACTER}"
        assert f"mkdir: \x1b]0;x\x07denied {fffd}{fffd}" in lines[:-1]
        assert launch._node_error_text(info.value) == (
            "cannot create a folder for sub/deeper/.env"
        )

    def test_a_seed_folder_that_cannot_be_made_is_refused_in_the_scripts_words(
        self, rig, tmp_path, monkeypatch
    ):
        # The seed's own refusal: exit 5 before any session starts, the
        # script's own line last with mkdir's reason above it, and no memory
        # written.
        dest = Path.home() / ".claude" / "projects" / rig["enc"] / "memory"
        path_shim(tmp_path, monkeypatch, "mkdir", refuses(str(dest), MKDIR_REFUSED))
        with pytest.raises(RemoteError) as info:
            remote_mux.bring_up(rig["node"], rig["recipe"])
        assert info.value.rc == 5
        lines = info.value.stderr_tail.splitlines()
        assert lines[-1] == f"magent: cannot create {dest}"
        reason = f"mkdir: cannot create directory '{dest}': Permission denied"
        assert reason in lines[:-1]
        assert launch._node_error_text(info.value) == f"cannot create {dest}"
        assert not dest.exists()
        assert not (rig["state"] / "sessions" / "api").exists()

    def test_a_failed_decoration_still_starts_the_session(self, rig):
        # The one step allowed to fail: a bare status line is not a failed
        # bring-up.
        root = str(rig["root"])
        header = _header_of("MAGENT1", "1", "0", "3", "bash", "-lc", "exec claude", "0")
        result = remote_mux.run_script(
            rig["node"],
            "bring_up",
            ["up", "api", root, nodes.encoded_project_dir(root)],
            timeout_s=30,
            stdin=_raw_payload(("decorate", b"exit 1\n"), header=header),
        )
        assert result.returncode == 0
        assert (
            b"magent: status-line decoration failed (the session is up)"
            in result.stderr
        )
        assert json.loads(result.stdout.decode().splitlines()[-1])["sid"] == "api"
        assert "cmd=bash -lc exec claude\n" in self._session(rig)

    def test_a_link_that_stays_inside_the_folder_is_written_through(self, rig):
        root = rig["root"]
        (root / "real").mkdir(parents=True)
        (root / "config").symlink_to(root / "real")
        result = self._push_raw(rig, _raw_payload(("project/config/.env", b"K=V\n")))
        assert json.loads(result.stdout)["shipped"] == ["config/.env"]
        assert (root / "real" / ".env").read_bytes() == b"K=V\n"


class TestRunScriptCanHandBackAFailure:
    def test_check_false_returns_the_exit_code(self, fake_ssh):
        fake_ssh.set_reply("bash -s", stdout="fail\tx\ty\n", rc=1)
        r = remote_mux.run_script(
            NODE, "sample", [], timeout_s=remote_mux.SCRIPT_TIMEOUT_S, check=False
        )
        assert (r.returncode, r.stdout) == (1, b"fail\tx\ty\n")


_REAL_BASH = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="needs a POSIX bash",
)
CLAUDE_DECOY = "sk-ant-oat01-DECOY-" + "ab12_-" * 16


class TestANodeSessionStartsOnTheSubscription:
    """ONE seam: every node session's command runs the auth prelude first --
    the API-key variables scrubbed, the node's subscription token (the file
    node_apply installs) exported as CLAUDE_CODE_OAUTH_TOKEN."""

    def test_the_agent_runs_after_the_prelude(self):
        assert remote_mux._login_argv("claude --continue") == [
            "bash",
            "-lc",
            remote_mux.SESSION_AUTH_PRELUDE + "exec claude --continue",
        ]
        assert remote_mux._login_argv("") == []

    def test_the_prelude_names_no_secret_only_the_file(self):
        prelude = remote_mux.SESSION_AUTH_PRELUDE
        assert "sk-ant" not in prelude
        assert '"$HOME/.magent/claude-oauth-token"' in prelude
        assert "\n" not in prelude  # one header token, one line

    def _session_env(self, home: Path, **inherited: str) -> dict[str, str]:
        """What a session's agent is started with: the prelude under a real
        bash, ``env`` standing in for claude."""
        (cmd,) = remote_mux._login_argv("env")[2:]
        done = subprocess.run(
            ["bash", "-c", cmd],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", **inherited},
            capture_output=True,
            timeout=30,
            check=True,
        )
        return dict(
            line.split("=", 1)
            for line in done.stdout.decode("utf-8").splitlines()
            if "=" in line
        )

    def _token_file(self, home: Path, body: str) -> None:
        path = home / ".magent" / "claude-oauth-token"
        path.parent.mkdir(parents=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o600)

    @_REAL_BASH
    def test_the_token_is_exported_and_the_keys_are_scrubbed(self, tmp_path):
        self._token_file(tmp_path, CLAUDE_DECOY + "\n")
        env = self._session_env(
            tmp_path,
            ANTHROPIC_API_KEY="sk-ant-api03-DECOY-key",
            ANTHROPIC_AUTH_TOKEN="DECOY-auth",
        )
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == CLAUDE_DECOY
        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env

    @_REAL_BASH
    def test_a_file_without_a_final_newline_still_reads(self, tmp_path):
        self._token_file(tmp_path, CLAUDE_DECOY)
        assert self._session_env(tmp_path)["CLAUDE_CODE_OAUTH_TOKEN"] == CLAUDE_DECOY

    @_REAL_BASH
    def test_no_file_means_no_inherited_token_either(self, tmp_path):
        env = self._session_env(
            tmp_path, CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-DECOY-inherited"
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


class TestAnAccountCommand:
    @pytest.mark.parametrize(
        ("cmd", "account", "want"),
        [
            (
                "claude --continue",
                "7",
                "aswap run 7 --share-history -- --continue",
            ),
            ("claude", "7", "aswap run 7 --share-history --"),
            (
                "claude --resume abc",
                "a.b+c@example.com",
                "aswap run a.b+c@example.com --share-history -- --resume abc",
            ),
            (
                "claude  --model  opus",
                "Acct_1",
                "aswap run Acct_1 --share-history -- --model  opus",
            ),
        ],
    )
    def test_claude_becomes_aswap_run(self, cmd, account, want):
        assert remote_mux.account_command(cmd, account) == want

    @pytest.mark.parametrize("cmd", ["codex", "gemini --yolo", "claude-code", "", " "])
    def test_a_command_that_is_not_claude_is_refused(self, cmd):
        with pytest.raises(NodeConfigError, match="Claude Code only"):
            remote_mux.account_command(cmd, "7")

    @pytest.mark.parametrize("account", ["-x", "a b", "", "x;rm", "$(id)", "a'b"])
    def test_a_bad_account_is_refused_before_it_reaches_a_shell(self, account):
        with pytest.raises(NodeConfigError, match="not an aswap account"):
            remote_mux.account_command("claude", account)


class TestAnAccountSessionStart:
    def test_the_account_prelude_reads_no_token_file(self):
        prelude = remote_mux.ACCOUNT_AUTH_PRELUDE
        assert "claude-oauth-token" not in prelude
        assert ".magent" not in prelude
        assert "export" not in prelude
        for var in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ):
            assert var in prelude
        assert "\n" not in prelude

    def test_an_account_runs_through_aswap_after_its_own_prelude(self):
        argv = remote_mux._login_argv("claude --continue", "7")
        assert argv == [
            "bash",
            "-lc",
            remote_mux.ACCOUNT_AUTH_PRELUDE
            + "exec aswap run 7 --share-history -- --continue",
        ]
        assert "claude-oauth-token" not in argv[2]

    def test_no_account_is_byte_identical_to_before(self):
        want = [
            "bash",
            "-lc",
            remote_mux.SESSION_AUTH_PRELUDE + "exec claude --continue",
        ]
        assert remote_mux._login_argv("claude --continue") == want
        assert remote_mux._login_argv("claude --continue", None) == want
        assert remote_mux._login_argv("claude --continue", "") == want

    def test_no_command_is_empty_even_with_an_account(self):
        assert remote_mux._login_argv("", "7") == []

    def test_the_start_commands_both_run_as_the_account(self, tmp_path):
        recipe = _recipe(tmp_path, account="7")
        main, fresh = remote_mux._start_argvs(recipe, None)
        prelude = remote_mux.ACCOUNT_AUTH_PRELUDE
        assert main[2] == f"{prelude}exec aswap run 7 --share-history -- --continue"
        assert fresh[2] == f"{prelude}exec aswap run 7 --share-history --"

    def test_a_resume_id_runs_as_the_account_with_no_fresh_form(self, tmp_path):
        recipe = _recipe(tmp_path, account="7")
        main, fresh = remote_mux._start_argvs(recipe, "abc")
        resume = build_resume_command("claude", "claude --continue", "abc")
        assert main[2] == (
            f"{remote_mux.ACCOUNT_AUTH_PRELUDE}exec "
            + remote_mux.account_command(resume, "7")
        )
        assert fresh == []

    def test_a_recipe_without_an_account_starts_as_before(self, tmp_path):
        recipe = _recipe(tmp_path)
        main, fresh = remote_mux._start_argvs(recipe, None)
        assert main == remote_mux._login_argv("claude --continue")
        assert fresh == remote_mux._login_argv("claude")

    def test_a_non_claude_tool_with_an_account_is_refused(self, tmp_path):
        recipe = _recipe(tmp_path, account="7", command="codex", fresh_command=None)
        with pytest.raises(NodeConfigError, match="Claude Code only"):
            remote_mux._start_argvs(recipe, None)


class TestSendKeys:
    def test_the_keys_go_to_the_exact_session_in_one_call(self, fake_ssh):
        assert remote_mux.send_keys(NODE, "api", ["Enter"]) is True
        (call,) = fake_ssh.calls()
        assert call.argv[-1] == _wrapped(
            ["tmux", "-L", "magent", "send-keys", "-t", "=api:", "Enter"]
        )

    def test_several_keys_keep_their_order(self, fake_ssh):
        assert remote_mux.send_keys(NODE, "api", ["Escape", "Up", "Enter"]) is True
        (call,) = fake_ssh.calls()
        assert call.argv[-1].endswith("=api: Escape Up Enter'")

    @pytest.mark.parametrize("key", ["ls", "Enter; rm", "enter", "-l", "M-x", ""])
    def test_a_key_outside_the_set_is_refused_and_never_sent(self, fake_ssh, key):
        with pytest.raises(ValueError, match="not tmux key names"):
            remote_mux.send_keys(NODE, "api", ["Enter", key])
        assert fake_ssh.calls() == []

    def test_no_keys_is_refused(self, fake_ssh):
        with pytest.raises(ValueError, match="none given"):
            remote_mux.send_keys(NODE, "api", [])
        assert fake_ssh.calls() == []

    @pytest.mark.parametrize("rc", [1, 255, 127])
    def test_a_failed_send_is_false(self, fake_ssh, rc):
        fake_ssh.set_reply("send-keys", rc=rc)
        assert remote_mux.send_keys(NODE, "api", ["Enter"]) is False

    def test_a_hung_node_is_false(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "SEND_TIMEOUT_S", 1.0)
        assert remote_mux.send_keys(NODE, "api", ["Enter"]) is False

    def test_no_ssh_client_is_false(self):
        assert remote_mux.send_keys(NODE, "api", ["Enter"]) is False


class TestSendText:
    def test_the_text_is_literal_after_a_double_dash(self, fake_ssh):
        assert remote_mux.send_text(NODE, "api", "hello world") is True
        (call,) = fake_ssh.calls()
        assert call.argv[-1] == _wrapped(
            [
                "tmux",
                "-L",
                "magent",
                "send-keys",
                "-l",
                "-t",
                "=api:",
                "--",
                "hello world",
            ]
        )

    def test_a_leading_dash_and_shell_syntax_stay_text(self, fake_ssh):
        text = "-rf $(id); `x` 'q' \"d\""
        assert remote_mux.send_text(NODE, "api", text) is True
        (call,) = fake_ssh.calls()
        assert call.argv[-1] == _wrapped(
            ["tmux", "-L", "magent", "send-keys", "-l", "-t", "=api:", "--", text]
        )

    def test_it_never_presses_enter(self, fake_ssh):
        remote_mux.send_text(NODE, "api", "hi")
        (call,) = fake_ssh.calls()
        assert "Enter" not in call.argv[-1]

    @pytest.mark.parametrize("rc", [1, 255, 127])
    def test_a_failed_send_is_false(self, fake_ssh, rc):
        fake_ssh.set_reply("send-keys", rc=rc)
        assert remote_mux.send_text(NODE, "api", "hi") is False

    def test_a_hung_node_is_false(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "SEND_TIMEOUT_S", 1.0)
        assert remote_mux.send_text(NODE, "api", "hi") is False

    def test_no_ssh_client_is_false(self):
        assert remote_mux.send_text(NODE, "api", "hi") is False

    @pytest.mark.parametrize("text", ["", "a\0b"])
    def test_nothing_to_type_or_a_nul_is_refused(self, fake_ssh, text):
        with pytest.raises(ValueError, match="nothing to type"):
            remote_mux.send_text(NODE, "api", text)
        assert fake_ssh.calls() == []


class TestAccountCheck:
    def test_the_probe_runs_what_a_session_runs_with_version(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="2.1.358 (Claude Code)\n")
        remote_mux.account_check(NODE, "7")
        (call,) = fake_ssh.calls()
        line = call.argv[-1]
        assert "aswap run 7 --share-history -- --version" in line
        assert "command -v aswap" in line
        assert "login" not in line  # it never signs in

    def test_a_good_account_is_ready(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="2.1.358 (Claude Code)\n")
        check = remote_mux.account_check(NODE, "7")
        assert check == remote_mux.AccountCheck(
            "7", "ready", detail="2.1.358 (Claude Code)"
        )
        assert check.fix == ""

    def test_the_version_may_follow_other_lines(self, fake_ssh):
        fake_ssh.set_reply(
            "share-history", stdout="switching to 7\n2.1.358 (Claude Code)\n"
        )
        assert remote_mux.account_check(NODE, "7").state == "ready"

    def test_a_missing_aswap_is_no_aswap(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="MAGENT-NO-ASWAP\n")
        check = remote_mux.account_check(NODE, "7")
        assert check.state == "no-aswap"
        assert check.fix == "ssh -t demo@box-second aswap login 7"
        assert "demo@box-second" in check.detail

    def test_aswap_saying_the_account_is_missing_is_no_account_though_it_exits_0(
        self, fake_ssh
    ):
        fake_ssh.set_reply(
            "share-history", stdout="Error: Account-99 does not exist\n", rc=0
        )
        check = remote_mux.account_check(NODE, "99")
        assert check.state == "no-account"
        assert check.fix == "ssh -t demo@box-second aswap login 99"
        assert "99" in check.detail

    def test_anything_else_is_unknown_and_names_the_login(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="segfault\n", rc=139)
        check = remote_mux.account_check(NODE, "7")
        assert check.state == "unknown"
        assert check.fix == "ssh -t demo@box-second aswap login 7"
        assert check.detail == "segfault"

    def test_a_good_looking_line_with_a_failing_exit_is_not_ready(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="2.1.358 (Claude Code)\n", rc=1)
        assert remote_mux.account_check(NODE, "7").state == "unknown"

    def test_a_silent_node_is_unknown(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="")
        assert remote_mux.account_check(NODE, "7").state == "unknown"

    def test_the_detail_is_printable_and_bounded(self, fake_ssh):
        fake_ssh.set_reply("share-history", stdout="x\x1b[31m" + "y" * 500 + "\n")
        detail = remote_mux.account_check(NODE, "7").detail
        assert len(detail) <= 200
        assert "\x1b" not in detail

    def test_an_unreachable_node_is_unknown(self):
        check = remote_mux.account_check(NODE, "7")
        assert (check.account, check.state) == ("7", "unknown")

    def test_a_hung_node_is_unknown(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "ACCOUNT_CHECK_TIMEOUT_S", 1.0)
        assert remote_mux.account_check(NODE, "7").state == "unknown"

    def test_a_bad_account_is_refused_before_ssh(self, fake_ssh):
        with pytest.raises(NodeConfigError, match="not an aswap account"):
            remote_mux.account_check(NODE, "-x")
        assert fake_ssh.calls() == []


class TestPushRepo:
    def test_it_pushes_head_with_upstream_in_the_given_folder(self, fake_ssh):
        fake_ssh.set_reply(
            "push -u origin HEAD",
            stdout="branch 'main' set up to track 'origin/main'.\n",
        )
        pushed, said = remote_mux.push_repo(NODE, "~/magent/api")
        assert (pushed, said) == (True, "branch 'main' set up to track 'origin/main'.")
        (call,) = fake_ssh.calls()
        assert 'git -C "$HOME"/magent/api push -u origin HEAD' in call.argv[-1]

    def test_an_absolute_folder_is_quoted(self, fake_ssh):
        remote_mux.push_repo(NODE, "/srv/my api")
        (call,) = fake_ssh.calls()
        _, _, line = shlex.split(shlex.split(call.argv[-1])[2])
        assert "git -C '/srv/my api' push -u origin HEAD" in line

    @pytest.mark.parametrize(
        "reply",
        [
            " ! [rejected]        main -> main (fetch first)\n",
            "fatal: could not read from remote repository.\n",
            "error: failed to push some refs to 'origin'\n",
        ],
    )
    def test_a_refusal_in_gits_words_is_not_pushed(self, fake_ssh, reply):
        # `| tail` makes the shell's exit 0, so git's words decide.
        fake_ssh.set_reply("push -u origin HEAD", stdout=reply, rc=0)
        pushed, said = remote_mux.push_repo(NODE, "~/magent/api")
        assert pushed is False
        assert said == reply.strip()

    def test_a_non_zero_exit_is_not_pushed(self, fake_ssh):
        fake_ssh.set_reply(
            "push -u origin HEAD", stdout="Everything up-to-date\n", rc=1
        )
        assert remote_mux.push_repo(NODE, "~/magent/api")[0] is False

    def test_an_unreachable_node_is_not_pushed_and_never_raises(self):
        pushed, said = remote_mux.push_repo(NODE, "~/magent/api")
        assert pushed is False
        assert isinstance(said, str)

    def test_a_hung_node_is_not_pushed(self, fake_ssh, monkeypatch):
        fake_ssh.set_mode("timeout")
        monkeypatch.setattr(remote_mux, "GIT_PUSH_TIMEOUT_S", 1.0)
        assert remote_mux.push_repo(NODE, "~/magent/api")[0] is False
