"""Unit tests for magent.psmux leaf primitives.

Focused on pane_cwd's subprocess guards: the P1-06 extraction (137c8d5) that
moved the inline session_picker ``cwd()`` closure into psmux.pane_cwd dropped
its timeout=3 / encoding=utf-8 / errors=replace / OSError-swallow guards. These
pins restore and lock them so a psmux that hangs, emits non-utf-8 bytes, or
isn't launchable can never take down a caller (the attention picker fans
pane_cwd across every live session concurrently).
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
from typing import ClassVar

import pytest

from magent import log, psmux
from magent.config import DEFAULT_TOOLS, MagentConfig, ProjectConfig, Settings
from magent.sessions import AGENT_TOOLS
from tests.unit._fake_panes import SERVER_PID, fake_panes, fake_process_side, pane_tree


class _FakeCompleted:
    """Stand-in for subprocess.CompletedProcess with just the fields
    pane_cwd reads."""

    def __init__(self, returncode: int = 0, stdout: str | None = "") -> None:
        self.returncode = returncode
        self.stdout = stdout


class TestCapturePane:
    def test_returns_pane_text_with_guards(self, monkeypatch):
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return _FakeCompleted(returncode=0, stdout="PS C:\\proj> claude\n")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        assert psmux.capture_pane("sess", psmux="psmux") == "PS C:\\proj> claude\n"
        assert captured["cmd"][:4] == ["psmux", "-L", "sess", "capture-pane"]
        assert captured["timeout"] == 3
        assert captured["errors"] == "replace"

    def test_failure_degrades_to_empty(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: (_ for _ in ()).throw(OSError("no psmux")),
        )
        assert psmux.capture_pane("sess", psmux="psmux") == ""

    def test_a_timeout_is_a_timeout_not_an_empty_pane(self, monkeypatch):
        # A capture that ran out the clock says nothing about the pane: the
        # session may be perfectly live on a loaded box. Reporting it as ""
        # made fleet call a live agent "nopane" and `send` call an unverified
        # prompt delivered.
        def _slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        monkeypatch.setattr(subprocess, "run", _slow)
        assert psmux.read_pane("sess", psmux="psmux") == psmux.PaneCapture(
            text="", timed_out=True
        )
        # The plain-text accessor keeps its "" for callers that only poll.
        assert psmux.capture_pane("sess", psmux="psmux") == ""

    def test_an_unlaunchable_psmux_is_not_a_timeout(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: (_ for _ in ()).throw(OSError("no psmux")),
        )
        assert psmux.read_pane("sess", psmux="psmux") == psmux.PaneCapture(
            text="", timed_out=False
        )

    def test_no_psmux_binary_is_not_a_timeout(self, monkeypatch):
        # No binary resolved is an answer (there is no pane to read), not an
        # unread pane -- and nothing is spawned to find that out.
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: pytest.fail("spawned"))
        assert psmux.read_pane("sess") == psmux.PaneCapture(text="", timed_out=False)

    def test_the_budget_is_read_at_call_time(self, monkeypatch):
        seen: dict[str, object] = {}

        def _run(cmd, **kw):
            seen["timeout"] = kw["timeout"]
            return _FakeCompleted(returncode=0, stdout="x\n")

        monkeypatch.setattr(subprocess, "run", _run)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 7.5)
        assert psmux.read_pane("sess", psmux="psmux") == psmux.PaneCapture(
            text="x\n", timed_out=False
        )
        assert seen["timeout"] == 7.5


class TestPaneCwd:
    def test_targets_the_named_session_explicitly(self, monkeypatch):
        # Regression pin: without `-t <name>`, display-message answers for the
        # CALLING client's own pane. Verified live -- running the picker from
        # inside a psmux session reported the caller's cwd for 41 of 42
        # sessions, so every status row keyed off the wrong project.
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return _FakeCompleted(returncode=0, stdout="/home/proj\n")

        monkeypatch.setattr(subprocess, "run", _fake_run)

        assert psmux.pane_cwd("sess", psmux="psmux") == "/home/proj"
        cmd = captured["cmd"]
        assert cmd[:4] == ["psmux", "-L", "sess", "display-message"]
        assert cmd[cmd.index("-t") + 1] == "sess"
        assert "#{pane_current_path}" in cmd

    def test_passes_timeout_encoding_and_errors_guards(self, monkeypatch):
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return _FakeCompleted(returncode=0, stdout="/home/proj\n")

        monkeypatch.setattr(subprocess, "run", _fake_run)

        result = psmux.pane_cwd("sess", psmux="psmux")

        assert result == "/home/proj"
        assert captured["timeout"] == 3
        assert captured["encoding"] == "utf-8"
        assert captured["errors"] == "replace"
        assert captured["check"] is False
        assert captured["capture_output"] is True

    def test_nonzero_returncode_returns_empty(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: _FakeCompleted(returncode=1, stdout="ignored"),
        )
        assert psmux.pane_cwd("sess", psmux="psmux") == ""

    def test_none_stdout_is_guarded(self, monkeypatch):
        # `(result.stdout or "")` must survive a None stdout, not raise.
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: _FakeCompleted(returncode=0, stdout=None),
        )
        assert psmux.pane_cwd("sess", psmux="psmux") == ""

    @pytest.mark.parametrize(
        "exc",
        [
            OSError("not launchable"),
            subprocess.TimeoutExpired(cmd="psmux", timeout=3),
        ],
    )
    def test_subprocess_failure_returns_empty(self, monkeypatch, exc):
        def _raise(cmd, **kwargs):
            raise exc

        monkeypatch.setattr(subprocess, "run", _raise)
        assert psmux.pane_cwd("sess", psmux="psmux") == ""

    def test_no_binary_returns_empty(self, monkeypatch):
        # No psmux passed and none on PATH -> "" without touching subprocess.
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.pane_cwd("sess") == ""


class TestTheForegroundReading:
    """The foreground reading is still a NECESSARY condition of idle: a pane
    whose pwsh is readable and has nothing under it is idle only while the
    reading is a bare shell."""

    @pytest.mark.parametrize(
        ("foreground", "idle"),
        [
            ("pwsh", True),
            ("pwsh.exe", True),
            ("PWSH.EXE", True),
            ("powershell", True),
            ("/usr/bin/bash", True),
            ("C:\\Program Files\\PowerShell\\7\\pwsh.exe", True),
            ("  pwsh  ", True),
            ("claude", False),
            ("PING", False),
            ("node", False),
            # Unreadable pane: never inject into a session we can't read.
            ("", False),
            # Deliberate exclusion (see _IDLE_SHELLS): on Windows the agent
            # launchers are .cmd shims, so cmd.exe is the foreground command
            # while an agent boots -- calling it idle would type a second
            # command into a live agent.
            ("cmd", False),
            ("cmd.exe", False),
        ],
    )
    def test_classification(self, monkeypatch, foreground, idle):
        # A pane whose pwsh is readable and has nothing under it: the
        # foreground reading is the only thing that varies.
        fake_panes(
            monkeypatch,
            foreground={"sess": foreground},
            pids={"sess": 100},
            snapshot=pane_tree(100),
        )
        assert (psmux.idle_sessions(["sess"], psmux="psmux") == {"sess"}) is idle

    def test_a_shell_reading_over_a_live_agent_is_not_idle(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"sess": "bash"},
            pids={"sess": 100},
            snapshot=pane_tree(100, "cmd.exe", "claude.exe", "bash.exe"),
        )
        assert psmux.idle_sessions(["sess"], psmux="psmux") == set()


class _FakePopen:
    """Stand-in for one fanned-out `display-message` probe, logging when it is
    read so the spawn-then-read ordering can be pinned."""

    def __init__(self, name, stdout, returncode, events, timeout=False):
        self._name = name
        self._stdout = stdout
        self.returncode = returncode
        self._events = events
        self._timeout = timeout
        self.killed = False

    def communicate(self, timeout=None):
        self._events.append(f"read:{self._name}")
        if self._timeout:
            raise subprocess.TimeoutExpired(cmd="psmux", timeout=timeout or 0)
        return self._stdout, ""

    def poll(self):
        # A probe built to time out is one psmux never answered: still running.
        return None if self._timeout else self.returncode

    def kill(self):
        self.killed = True


class TestPaneCurrentCommands:
    def _fan(self, monkeypatch, results, timeouts=()):
        events: list[str] = []

        def _fake_popen(cmd, **kwargs):
            name = cmd[2]
            events.append(f"spawn:{name}")
            return _FakePopen(
                name,
                results.get(name, ("", 0))[0],
                results.get(name, ("", 0))[1],
                events,
                timeout=name in timeouts,
            )

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        return events

    def test_returns_one_reading_per_session(self, monkeypatch):
        self._fan(monkeypatch, {"a": ("claude\n", 0), "b": ("pwsh\n", 0)})
        assert psmux.pane_current_commands(["a", "b"], psmux="psmux") == {
            "a": "claude",
            "b": "pwsh",
        }

    def test_every_probe_is_spawned_before_any_is_read(self, monkeypatch):
        # The point of the fan-out: n concurrent psmux round-trips, not n
        # sequential ones -- `status` must stay fast at 40+ sessions.
        events = self._fan(
            monkeypatch, {"a": ("claude", 0), "b": ("claude", 0), "c": ("claude", 0)}
        )
        psmux.pane_current_commands(["a", "b", "c"], psmux="psmux")
        assert events == [
            "spawn:a",
            "spawn:b",
            "spawn:c",
            "read:a",
            "read:b",
            "read:c",
        ]

    def test_targets_each_session_explicitly(self, monkeypatch):
        # Regression pin: without `-t <name>`, display-message answers for the
        # CALLING client's own pane -- and magent commands are routinely run
        # from inside a psmux session, so revive would read the wrong pane.
        argvs: list[list[str]] = []

        def _fake_popen(cmd, **kwargs):
            argvs.append(cmd)
            return _FakePopen(cmd[2], "claude", 0, [])

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        psmux.pane_current_commands(["sess"], psmux="psmux")
        cmd = argvs[0]
        assert cmd[:4] == ["psmux", "-L", "sess", "display-message"]
        assert cmd[cmd.index("-t") + 1] == "sess"
        assert "#{pane_current_command}" in cmd

    def test_nonzero_and_timeout_degrade_to_empty(self, monkeypatch):
        self._fan(monkeypatch, {"a": ("claude", 1), "b": ("x", 0)}, timeouts=("b",))
        assert psmux.pane_current_commands(["a", "b"], psmux="psmux") == {
            "a": "",
            "b": "",
        }

    def test_unlaunchable_probe_degrades_to_empty(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda cmd, **kw: (_ for _ in ()).throw(OSError("no psmux")),
        )
        assert psmux.pane_current_commands(["a"], psmux="psmux") == {"a": ""}

    def test_no_binary_returns_empty_readings(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.pane_current_commands(["a", "b"]) == {"a": "", "b": ""}

    def test_no_names_spawns_nothing(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda cmd, **kw: pytest.fail("spawned a probe for zero sessions"),
        )
        assert psmux.pane_current_commands([], psmux="psmux") == {}


class _HungProbe:
    """A pane probe psmux never answers: ``communicate`` waits out whatever
    budget it is handed, then times out -- what a wedged server does."""

    def __init__(self):
        self.killed = False
        self.waited: list[float] = []

    def communicate(self, timeout=None):
        self.waited.append(timeout or 0.0)
        time.sleep(max(timeout or 0.0, 0.0))
        raise subprocess.TimeoutExpired(cmd="psmux", timeout=timeout or 0)

    def poll(self):
        return None

    def kill(self):
        self.killed = True


class _AnsweredProbe:
    """A probe that already exited with its answer. Like the real pipe reader,
    a zero budget can time out before the output is handed over."""

    returncode = 0

    def __init__(self, stdout):
        self._stdout = stdout

    def communicate(self, timeout=None):
        if timeout is not None and timeout <= 0:
            raise subprocess.TimeoutExpired(cmd="psmux", timeout=timeout)
        return self._stdout, ""

    def poll(self):
        return 0

    def kill(self):
        pass


class _LateProbe(_AnsweredProbe):
    """A probe that answers, but only after ``delay`` of the budget it is
    handed has gone by."""

    def __init__(self, stdout, delay):
        super().__init__(stdout)
        self._delay = delay

    def communicate(self, timeout=None):
        time.sleep(self._delay)
        return super().communicate(timeout)


class TestTheFanOutWaitsOnOneDeadline:
    """Every probe is spawned before any is read, so they all run at once --
    and the WAIT is one budget too. Waiting a full timeout per probe meant a
    fleet whose psmux hangs cost N x timeout, and that fan-out now sits on the
    attach path (``up --json --revive`` over ssh) as well as ``status``. A
    probe still unanswered at the deadline is unknown (``""``), which the idle
    verdict reads as NOT idle."""

    BUDGET_S = 0.5

    def _fan(self, monkeypatch, probes):
        queue = list(probes)
        monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: queue.pop(0))
        monkeypatch.setattr(psmux, "_FAN_OUT_TIMEOUT_S", self.BUDGET_S)

    def test_n_hung_probes_cost_one_budget_not_n(self, monkeypatch):
        hung = [_HungProbe() for _ in range(4)]
        self._fan(monkeypatch, hung)
        names = [f"p{i}" for i in range(4)]

        started = time.monotonic()
        readings = psmux.pane_current_commands(names, psmux="psmux")
        elapsed = time.monotonic() - started

        # One budget plus scheduling slack; a per-probe wait is 4 budgets.
        assert elapsed < self.BUDGET_S * 2.5, elapsed
        assert readings == dict.fromkeys(names, "")
        assert all(p.killed for p in hung)

    def test_the_pane_pid_probe_shares_the_bound(self, monkeypatch):
        self._fan(monkeypatch, [_HungProbe() for _ in range(4)])
        started = time.monotonic()
        pids = psmux.pane_pids(["a", "b", "c", "d"], psmux="psmux")
        assert time.monotonic() - started < self.BUDGET_S * 2.5
        assert pids == dict.fromkeys("abcd")

    def test_an_answer_that_arrived_in_time_is_still_read(self, monkeypatch):
        # The hung probe spends the whole budget; the one after it had already
        # answered, and "answered by the deadline" is not "unknown".
        self._fan(monkeypatch, [_HungProbe(), _AnsweredProbe("pwsh\n")])
        assert psmux.pane_current_commands(["a", "b"], psmux="psmux") == {
            "a": "",
            "b": "pwsh",
        }

    def test_a_late_answer_does_not_buy_the_next_probe_a_fresh_budget(
        self, monkeypatch
    ):
        # The first probe answers after most of the budget; the hung one after
        # it may only have what is left. A fresh full timeout here is how the
        # "one budget" worst case quietly becomes two.
        hung = _HungProbe()
        self._fan(monkeypatch, [_LateProbe("pwsh\n", self.BUDGET_S * 0.6), hung])
        assert psmux.pane_current_commands(["a", "b"], psmux="psmux") == {
            "a": "pwsh",
            "b": "",
        }
        assert hung.killed
        assert all(waited < self.BUDGET_S * 0.8 for waited in hung.waited), hung.waited

    def test_the_window_fits_a_loaded_host_and_its_share_of_the_attach_read(self):
        # Floor: under a spawn storm one display-message routinely runs past
        # 3 s (FLASH_TIMEOUT_S's measurement), and a spawn storm is exactly
        # when the bring-up's send-verify reads this fan-out. The window is
        # paid once per batch, so it can hold several such probes; at 5 s a
        # slow start read every pane as unknown and the re-send was skipped.
        assert psmux._FAN_OUT_TIMEOUT_S >= 10
        # Ceiling: idle_sessions runs two fan-outs back to back (foreground,
        # then pane pids), so this bounds its SHARE of attach's 30 s
        # `up --json --revive` ssh read, not the read: the has-session probes
        # before it are unbounded on purpose (live_sessions' docstring) and
        # each send_keys after it may take 20 s, so the whole path has no
        # finite bound for a pin to hold.
        from magent.cli import attach

        assert 2 * psmux._FAN_OUT_TIMEOUT_S < attach._STATUS_TIMEOUT_S


class TestIsIdleCommand:
    """The foreground HINT: one of `idle_sessions`' conditions, never a verdict
    on its own (a live agent running its Bash tool reads `bash`)."""

    @pytest.mark.parametrize(
        ("reading", "idle"),
        [("pwsh", True), ("C:\\x\\bash.exe", True), ("claude", False), ("", False)],
    )
    def test_classification(self, reading, idle):
        assert psmux.is_idle_command(reading) is idle


class TestPanePids:
    """`#{pane_pid}` is the pane's OWN process -- the root the idle proof walks
    from -- read with the same fan-out and guards as the foreground probe."""

    def _fan(self, monkeypatch, results):
        argvs: list[list[str]] = []
        events: list[str] = []

        def _fake_popen(cmd, **kwargs):
            argvs.append(cmd)
            events.append(f"spawn:{cmd[2]}")
            stdout, rc = results.get(cmd[2], ("", 0))
            return _FakePopen(cmd[2], stdout, rc, events)

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        return argvs, events

    def test_reads_each_sessions_own_pane_in_one_fan_out(self, monkeypatch):
        argvs, events = self._fan(monkeypatch, {"a": ("35948 \n", 0), "b": ("7", 0)})
        assert psmux.pane_pids(["a", "b"], psmux="psmux") == {"a": 35948, "b": 7}
        assert events == ["spawn:a", "spawn:b", "read:a", "read:b"]
        cmd = argvs[0]
        assert cmd[:4] == ["psmux", "-L", "a", "display-message"]
        assert cmd[cmd.index("-t") + 1] == "a"
        assert cmd[-1] == "#{pane_pid}"

    @pytest.mark.parametrize("raw", ["", "DEMO", "0", "-4", "12x"])
    def test_anything_but_a_positive_pid_is_unreadable(self, monkeypatch, raw):
        # An empty or garbled reading must never become a root to walk from:
        # unreadable is the one answer that keeps the pane out of revive.
        self._fan(monkeypatch, {"a": (raw, 0)})
        assert psmux.pane_pids(["a"], psmux="psmux") == {"a": None}

    def test_a_failed_probe_is_unreadable(self, monkeypatch):
        self._fan(monkeypatch, {"a": ("35948", 1)})
        assert psmux.pane_pids(["a"], psmux="psmux") == {"a": None}

    def test_no_binary_reads_nothing(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.pane_pids(["a"]) == {"a": None}


class TestIdleSessions:
    """The one seam every consumer reads. The consumer-level pins live in
    TestReviveNeverTypesIntoALiveAgent (and the bring-up/status suites); these
    pin the seam's own cost and inputs."""

    def test_no_shell_reading_costs_no_pid_probe_and_no_snapshot(self, monkeypatch):
        probes = fake_panes(
            monkeypatch,
            foreground={"api": "claude", "web": "cmd"},
            pids={"api": 100, "web": 200},
            snapshot=[*pane_tree(100), *pane_tree(200)],
        )
        assert psmux.idle_sessions(["api", "web"], psmux="psmux") == set()
        assert probes.pid_probes == []
        assert probes.snapshots == []

    def test_only_the_shell_readings_are_pid_probed(self, monkeypatch):
        probes = fake_panes(
            monkeypatch,
            foreground={"api": "pwsh", "web": "claude"},
            pids={"api": 100, "web": 200},
            snapshot=[*pane_tree(100), *pane_tree(200, "claude.exe")],
        )
        assert psmux.idle_sessions(["api", "web"], psmux="psmux") == {"api"}
        assert probes.pid_probes == [["api"]]

    def test_held_readings_are_not_probed_again(self, monkeypatch):
        # status already holds every pane's foreground reading for its table.
        fake_panes(
            monkeypatch, foreground={}, pids={"api": 100}, snapshot=pane_tree(100)
        )
        monkeypatch.setattr(
            psmux,
            "pane_current_commands",
            lambda names, psmux=None: pytest.fail("re-probed a held reading"),
        )
        assert psmux.idle_sessions(
            ["api"], psmux="psmux", foreground={"api": "pwsh"}
        ) == {"api"}

    def test_a_session_missing_from_held_readings_is_not_idle(self, monkeypatch):
        # A caller's held readings that lack a session say nothing about it:
        # "no reading" must never stand in for "a shell".
        fake_panes(
            monkeypatch, foreground={}, pids={"api": 100}, snapshot=pane_tree(100)
        )
        monkeypatch.setattr(
            psmux,
            "pane_current_commands",
            lambda names, psmux=None: pytest.fail("re-probed a held reading"),
        )
        assert psmux.idle_sessions(["api"], psmux="psmux", foreground={}) == set()

    def test_every_registry_agent_and_its_runtime_counts(self, monkeypatch):
        from magent.sessions import agent_image_names

        agents = sorted(agent_image_names())
        names = [f"p{i}" for i in range(len(agents))]
        pids = {n: 100 * (i + 1) for i, n in enumerate(names)}
        fake_panes(
            monkeypatch,
            foreground=dict.fromkeys(names, "bash"),
            pids=pids,
            snapshot=[
                e
                for n, image in zip(names, agents, strict=True)
                for e in pane_tree(pids[n], f"{image.upper()}.EXE", "bash.exe")
            ],
        )
        assert psmux.idle_sessions(names, psmux="psmux") == set()

    def test_a_live_launcher_is_the_command_magent_typed(self, monkeypatch):
        # A cmd under the pane's shell with an image no list knows below it is
        # still the launched command; the bare pane beside it is idle.
        fake_panes(
            monkeypatch,
            foreground={"api": "bash", "web": "pwsh"},
            pids={"api": 100, "web": 200},
            snapshot=[
                *pane_tree(100, "cmd.exe", "some-future-agent.exe", "bash.exe"),
                *pane_tree(200),
            ],
        )
        assert psmux.idle_sessions(["api", "web"], psmux="psmux") == {"web"}

    def test_off_windows_nothing_is_ever_idle(self, monkeypatch):
        # No process snapshot exists off Windows, so no proof can exist either.
        fake_panes(
            monkeypatch, foreground={"api": "bash"}, pids={"api": 100}, snapshot=None
        )
        assert psmux.idle_sessions(["api"], psmux="psmux") == set()


class TestPaneTrees:
    """One pane_pids fan-out + one snapshot, a tree (root first) per name."""

    def test_empty_names_probes_nothing(self, monkeypatch):
        probes = fake_process_side(monkeypatch, pids={}, snapshot=[])
        assert psmux.pane_trees([], psmux="psmux") == {}
        assert probes.pid_probes == [] and probes.snapshots == []

    def test_a_tree_per_name_root_first(self, monkeypatch):
        fake_process_side(
            monkeypatch,
            pids={"api": 100, "web": 200},
            snapshot=[*pane_tree(100, "cmd.exe", "claude.exe"), *pane_tree(200)],
        )
        trees = psmux.pane_trees(["api", "web"], psmux="psmux")
        assert trees["api"][0] == ("pwsh.exe", 100, SERVER_PID)
        assert [img for img, _p, _pp in trees["api"]] == [
            "pwsh.exe",
            "cmd.exe",
            "claude.exe",
        ]
        assert trees["web"] == [("pwsh.exe", 200, SERVER_PID)]

    def test_an_unreadable_pid_is_none(self, monkeypatch):
        fake_process_side(monkeypatch, pids={"api": None}, snapshot=pane_tree(100))
        assert psmux.pane_trees(["api"], psmux="psmux") == {"api": None}

    def test_a_pid_absent_from_the_snapshot_is_none(self, monkeypatch):
        fake_process_side(monkeypatch, pids={"api": 999}, snapshot=pane_tree(100))
        assert psmux.pane_trees(["api"], psmux="psmux") == {"api": None}

    def test_a_failed_snapshot_makes_every_name_none(self, monkeypatch):
        fake_process_side(monkeypatch, pids={"api": 100, "web": 200}, snapshot=None)
        assert psmux.pane_trees(["api", "web"], psmux="psmux") == {
            "api": None,
            "web": None,
        }


class TestIdleSessionsImages:
    """The caller-supplied image set: what counts as 'an agent is running'."""

    def test_a_supplied_image_set_adds_to_the_registry(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100, "python.exe"),
        )
        # python is not a registry agent image, so with the default set the
        # pane is idle; naming python in `images` makes it not idle.
        assert psmux.idle_sessions(["api"], psmux="psmux") == {"api"}
        assert (
            psmux.idle_sessions(["api"], psmux="psmux", images=frozenset({"python"}))
            == set()
        )

    @pytest.mark.parametrize(
        "images",
        [
            frozenset({"claude.exe"}),
            frozenset({"Claude"}),
            frozenset({"python"}),
            frozenset(),
        ],
        ids=["exe-spelling", "capitalised", "unrelated", "empty"],
    )
    def test_no_supplied_set_can_hide_a_registry_agent(self, monkeypatch, images):
        # The seam may only make the verdict SAFER: whatever a caller passes,
        # a live claude under the pane still reads not idle.
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100, "claude.exe"),
        )
        assert psmux.idle_sessions(["api"], psmux="psmux", images=images) == set()

    def test_a_supplied_image_is_compared_in_the_stem_spelling(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100, "python.exe"),
        )
        assert (
            psmux.idle_sessions(
                ["api"], psmux="psmux", images=frozenset({"C:\\Py\\Python.EXE"})
            )
            == set()
        )

    def test_the_launcher_is_always_added_to_a_supplied_set(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100, "cmd.exe"),
        )
        # `images` is empty, but _LAUNCHER_IMAGES (cmd) is unioned in regardless.
        assert psmux.idle_sessions(["api"], psmux="psmux", images=frozenset()) == set()


class TestIdleSessionsConsoleStage:
    """The last stage: a pane that passed the tree walk stays idle only if its
    console clients are exactly its own subtree. One helper call, only when a
    pane survived the tree stages."""

    def test_an_idle_pane_with_only_its_subtree_on_the_console(self, monkeypatch):
        probes = fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles={100: frozenset({100})},
        )
        assert psmux.idle_sessions(["api"], psmux="psmux") == {"api"}
        assert probes.console_probes == [[100]]

    def test_a_client_outside_the_subtree_makes_it_not_idle(self, monkeypatch, caplog):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles={100: frozenset({100, 7777})},
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert "7777" in caplog.text

    def test_a_console_without_the_pane_shell_makes_it_not_idle(
        self, monkeypatch, caplog
    ):
        # Every member is inside the subtree, but the root is not among them:
        # the pwsh the keystrokes would land in is not on the console we read.
        tree = pane_tree(100, "python.exe")  # a non-agent child passes the tree stage
        child = tree[1][1]
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=tree,
            consoles={100: frozenset({child})},
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert "not on its own console" in caplog.text

    def test_a_repeated_veto_warns_once_per_episode(self, monkeypatch, caplog):
        # status, revive and every bring-up verify round ask again; a pane whose
        # console can never be read must not append the same WARNING each time.
        consoles: dict[int, frozenset[int] | None] = {100: frozenset({100, 7777})}
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles=consoles,
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            for _ in range(3):
                assert psmux.idle_sessions(["api"], psmux="psmux") == set()
            assert sum("7777" in r.getMessage() for r in caplog.records) == 1
            # The pane reads idle once: that episode is over, so the next veto
            # is news again.
            consoles[100] = frozenset({100})
            assert psmux.idle_sessions(["api"], psmux="psmux") == {"api"}
            consoles[100] = frozenset({100, 7777})
            assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert sum("7777" in r.getMessage() for r in caplog.records) == 2

    def test_a_changed_veto_reason_is_news(self, monkeypatch, caplog):
        # A different outside pid is a different orphan: the actionable line.
        consoles: dict[int, frozenset[int] | None] = {100: frozenset({100, 7777})}
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles=consoles,
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            assert psmux.idle_sessions(["api"], psmux="psmux") == set()
            consoles[100] = frozenset({100, 8888})
            for _ in range(2):
                assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert sum("7777" in r.getMessage() for r in caplog.records) == 1
        assert sum("8888" in r.getMessage() for r in caplog.records) == 1

    def test_a_pane_recreated_under_its_name_is_a_new_episode(
        self, monkeypatch, caplog
    ):
        # Same name, same pid-less reason, but a new pane process: news.
        pids: dict[str, int | None] = {"api": 100}
        snapshot = pane_tree(100)
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids=pids,
            snapshot=snapshot,
            consoles={100: None, 200: None},
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            for _ in range(2):
                assert psmux.idle_sessions(["api"], psmux="psmux") == set()
            pids["api"] = 200
            snapshot[:] = pane_tree(200)
            for _ in range(2):
                assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        unreadable = [r for r in caplog.records if "unreadable" in r.getMessage()]
        assert len(unreadable) == 2

    def test_the_veto_warning_claims_only_that_idle_was_not_proven(
        self, monkeypatch, caplog
    ):
        # An unreadable console is an unknown, not a busy pane: the log says
        # what status and revive say.
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles={100: None},
        )
        with caplog.at_level("WARNING", logger="magent.launch"):
            assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert [r.getMessage() for r in caplog.records] == [
            "pane api is not proven idle: console clients unreadable"
        ]

    def test_the_vetoed_mapping_names_each_vetoed_pane(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh", "web": "pwsh"},
            pids={"api": 100, "web": 200},
            snapshot=[*pane_tree(100), *pane_tree(200)],
            consoles={100: None},
        )
        vetoed: dict[str, str] = {}
        assert psmux.idle_sessions(["api", "web"], psmux="psmux", vetoed=vetoed) == {
            "web"
        }
        assert vetoed == {"api": "console clients unreadable"}

    def test_unreadable_console_clients_make_it_not_idle(self, monkeypatch):
        fake_panes(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            consoles={100: None},
        )
        assert psmux.idle_sessions(["api"], psmux="psmux") == set()

    def test_no_pane_that_survived_the_tree_means_no_helper_call(self, monkeypatch):
        probes = fake_panes(
            monkeypatch,
            foreground={"api": "claude"},  # not a shell reading -> filtered early
            pids={"api": 100},
            snapshot=pane_tree(100),
        )
        assert psmux.idle_sessions(["api"], psmux="psmux") == set()
        assert probes.console_probes == []


def _cfg(projects, **settings):
    return MagentConfig(projects=projects, base_dir=None, settings=Settings(**settings))


class TestEligibleProjectsDedupe:
    def test_duplicate_project_yields_one_entry(self):
        # Two config entries for the same project used to produce two identical
        # status rows -> two identically-titled attach windows, the second of
        # which could never be tiled. First occurrence wins.
        cfg = _cfg(
            [
                ProjectConfig(path="/a/api", tool="claude"),
                ProjectConfig(path="/b/api", tool="codex"),
            ]
        )
        out = psmux.eligible_projects(cfg)
        assert [p["session"] for p in out] == ["api"]
        assert out[0]["tool"] == "claude"
        assert out[0]["path"] == "/a/api"


class TestEligibleProjectsFreshStart:
    """`cmd` is the command every psmux consumer runs -- bring_up creates
    sessions with it, revive_sessions injects it into a fallen-back pane, and
    `up --json` ships it to the attach client for no-mux windows. A project
    directory with no stored conversation must not get `claude --continue`
    there: claude exits with "no conversation found", the pane is left at a
    dead shell, and revive re-runs the same failing command forever."""

    def _cmd(self, monkeypatch, tmp_path, *, has_session):
        monkeypatch.setattr(
            "magent.sessions.claude.has_claude_session",
            lambda project_dir, config_dir=None: has_session,
        )
        cfg = _cfg(
            [ProjectConfig(path=str(tmp_path), tool="claude", title="api")],
            tools={"claude": "claude --continue"},
        )
        return psmux.eligible_projects(cfg)[0]["cmd"]

    def test_a_directory_with_no_conversation_starts_fresh(self, monkeypatch, tmp_path):
        assert self._cmd(monkeypatch, tmp_path, has_session=False) == "claude"

    def test_a_directory_with_a_conversation_still_continues_it(
        self, monkeypatch, tmp_path
    ):
        assert self._cmd(monkeypatch, tmp_path, has_session=True) == "claude --continue"

    def test_an_unresolvable_folder_leaves_the_command_alone(self, monkeypatch):
        # Nothing on this machine to probe -- and the entry is reported down
        # with "folder not found" anyway. Guessing "new" here would be a
        # verdict taken with no evidence.
        monkeypatch.setattr(
            "magent.sessions.claude.has_claude_session",
            lambda project_dir, config_dir=None: pytest.fail(
                "probed a folder that does not resolve"
            ),
        )
        cfg = _cfg(
            [ProjectConfig(path="/nope/api", tool="claude")],
            tools={"claude": "claude --continue"},
        )
        assert psmux.eligible_projects(cfg)[0]["cmd"] == "claude --continue"

    def test_a_named_store_answers_for_that_session(self, monkeypatch, tmp_path):
        """`config_dirs` says WHICH store each session's probe reads -- keyed
        by psmux session id, the key the rest of the product already uses. A
        session absent from the mapping keeps the default store."""
        seen: dict[str, object] = {}

        def _probe(project_dir, config_dir=None):
            seen[project_dir] = config_dir
            return config_dir is None

        monkeypatch.setattr("magent.sessions.claude.has_claude_session", _probe)
        api, web = tmp_path / "api", tmp_path / "web"
        api.mkdir()
        web.mkdir()
        cfg = _cfg(
            [
                ProjectConfig(path=str(api), tool="claude", title="api"),
                ProjectConfig(path=str(web), tool="claude", title="web"),
            ],
            tools={"claude": "claude --continue"},
        )
        profile = tmp_path / "profiles" / "13"
        out = psmux.eligible_projects(cfg, config_dirs={"api": profile})
        assert [p["cmd"] for p in out] == ["claude", "claude --continue"]
        assert seen == {str(api): profile, str(web): None}

    def test_a_tool_with_no_configured_command_stays_empty(self, tmp_path):
        # "" is how psmux_status/bring_up spell "no agent command" -- the
        # fresh-start probe must not turn it into something runnable.
        cfg = _cfg([ProjectConfig(path=str(tmp_path), tool="ghost")], tools={})
        assert psmux.eligible_projects(cfg)[0]["cmd"] == ""


class TestPsmuxStatusDownReason:
    """A project that is short-circuited to down -- never probed at all --
    carries WHY. The live case that motivated this: a project whose folder was
    deleted reported down forever and `up` silently skipped it, with no output
    anywhere naming the folder as the problem."""

    def _status(self, monkeypatch, cfg, *, binary="psmux"):
        monkeypatch.setattr(psmux, "find_psmux", lambda: binary)
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda *a, **k: pytest.fail("probed a project that cannot be probed"),
        )
        _up, down, _all = psmux.psmux_status(cfg)
        return down

    def test_unresolved_folder_says_so(self, monkeypatch):
        cfg = _cfg([ProjectConfig(path="/nope/eBay", tool="claude")])
        down = self._status(monkeypatch, cfg)
        assert [d["name"] for d in down] == ["eBay"]
        assert down[0]["reason"] == "folder not found"

    def test_empty_command_says_so(self, monkeypatch, tmp_path):
        proj = tmp_path / "api"
        proj.mkdir()
        cfg = _cfg([ProjectConfig(path=str(proj), tool="claude")], tools={})
        down = self._status(monkeypatch, cfg)
        assert down[0]["reason"] == "no agent command"

    def test_missing_binary_wins_over_the_per_project_reason(
        self, monkeypatch, tmp_path
    ):
        # Precedence is binary-first: with no psmux installed nothing can be
        # brought up anyway, so naming the machine-wide blocker beats naming a
        # folder the user still could not launch.
        cfg = _cfg([ProjectConfig(path="/nope/eBay", tool="claude")])
        down = self._status(monkeypatch, cfg, binary=None)
        assert down[0]["reason"] == "psmux not installed"

    def test_a_probed_session_that_is_simply_down_carries_no_reason(
        self, monkeypatch, tmp_path
    ):
        # Ordinary down (has-session said no) is self-explanatory -- annotating
        # it would put "(...)" next to every session on a cold machine.
        proj = tmp_path / "api"
        proj.mkdir()
        cfg = _cfg([ProjectConfig(path=str(proj), tool="claude")])

        class _NoSession:
            def wait(self):
                return 1

        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _NoSession())
        _up, down, _all = psmux.psmux_status(cfg)
        assert [d["name"] for d in down] == ["api"]
        assert "reason" not in down[0]


class TestReviveSessions:
    """A psmux session whose agent was Ctrl-C'ed still answers `has-session`,
    so up/attach reuse it and hand back a window at a bare prompt. Revive
    re-sends the agent command to exactly those panes."""

    def _run(
        self,
        monkeypatch,
        *,
        idle,
        only=None,
        sent_ok=True,
        why=None,
        answers=("api", "web"),
        consoles=None,
        tool="claude",
        probe=None,
    ):
        sent: list[tuple] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux,
            "_probe_live",
            probe
            or (lambda names, binary, timeout: {n for n in names if n in answers}),
        )
        # An idle pane is a pwsh with nothing under it; a busy one runs claude.
        pids = {"api": 100, "web": 200}
        fake_panes(
            monkeypatch,
            foreground={n: "pwsh" if n in idle else "claude" for n in pids},
            pids=pids,
            snapshot=[
                e
                for n, pid in pids.items()
                for e in pane_tree(pid, *(() if n in idle else ("claude.exe",)))
            ],
            consoles=consoles,
        )

        def _fake_send(name, *keys, target=None, psmux=None):
            sent.append((name, keys, target))
            return sent_ok

        monkeypatch.setattr(psmux, "send_keys", _fake_send)
        cfg = _cfg(
            [
                ProjectConfig(path="/a/api", tool=tool),
                ProjectConfig(path="/a/web", tool=tool),
            ]
        )
        return psmux.revive_sessions(cfg, only=only, vetoed=why), sent

    def test_only_the_idle_pane_is_revived(self, monkeypatch):
        revived, sent = self._run(monkeypatch, idle={"api"})
        assert revived == ["api"]
        assert [s[0] for s in sent] == ["api"]

    def test_sends_the_agents_resume_command_and_enter(self, monkeypatch):
        # claude's registry default is `claude --continue`, which picks the
        # dead pane's conversation back up rather than starting a fresh chat.
        _, sent = self._run(monkeypatch, idle={"api"})
        name, keys, target = sent[0]
        assert "claude --continue" in keys[0]
        assert keys[-1] == "Enter"
        # -t is required: send-keys without it can land in the caller's pane.
        assert target == name

    def test_a_flapping_probe_does_not_hide_a_live_session(self, monkeypatch):
        # The first has-session probe of `api` is dropped (a loaded host), the
        # retry answers. Revive shares live_sessions' retry, so the idle pane
        # is revived instead of being skipped as "did not answer".
        why: dict[str, str] = {}
        calls: list[list[str]] = []

        def _flap(names, binary, timeout):
            calls.append(list(names))
            return {n for n in names if n != "api" or len(calls) > 1}

        revived, sent = self._run(monkeypatch, idle={"api"}, why=why, probe=_flap)
        assert revived == ["api"]
        assert [s[0] for s in sent] == ["api"]
        assert calls == [["api", "web"], ["api"]]
        assert "api" not in why

    def test_busy_pane_is_left_alone(self, monkeypatch):
        revived, sent = self._run(monkeypatch, idle=set())
        assert revived == []
        assert sent == []

    def test_only_filter_restricts_candidates(self, monkeypatch):
        revived, sent = self._run(monkeypatch, idle={"api", "web"}, only=["web"])
        assert revived == ["web"]
        assert [s[0] for s in sent] == ["web"]

    def test_failed_send_is_not_reported_as_revived(self, monkeypatch):
        revived, _ = self._run(monkeypatch, idle={"api"}, sent_ok=False)
        assert revived == []

    def test_no_psmux_binary_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        cfg = _cfg([ProjectConfig(path="/a/api", tool="claude")])
        assert psmux.revive_sessions(cfg) == []


class TestReviveSaysWhyNot:
    """``vetoed`` gets one reason per session not revived, in the words of the
    check that stopped it: status prints it for ``r<n>``, so a reason that
    names the wrong check sends the user after the wrong thing."""

    _run = TestReviveSessions._run

    def test_a_pane_not_proven_idle_is_not_claimed_as_a_running_agent(
        self, monkeypatch
    ):
        why: dict[str, str] = {}
        revived, _ = self._run(monkeypatch, idle={"api"}, why=why)
        assert revived == ["api"]
        assert why == {
            "web": "its agent is still running, or its pane could not be read"
        }

    def test_a_console_veto_names_itself(self, monkeypatch):
        why: dict[str, str] = {}
        consoles = {100: frozenset({100, 9999})}
        self._run(monkeypatch, idle={"api"}, only=["api"], why=why, consoles=consoles)
        assert why == {
            "api": "its pane is not proven idle: process(es) 9999 outside the"
            " pane's tree share its console"
        }

    def test_an_unreadable_console_is_not_claimed_as_not_idle(
        self, monkeypatch, capsys
    ):
        # Unreadable is an unknown: the pane may well be idle, so the words
        # claim only that idle was not proven -- here and on status's screen.
        from pathlib import Path

        from magent.cli import status as status_mod

        why: dict[str, str] = {}
        consoles = {100: None}
        revived, sent = self._run(
            monkeypatch, idle={"api"}, only=["api"], why=why, consoles=consoles
        )
        assert (revived, sent) == ([], [])
        said = "its pane is not proven idle: console clients unreadable"
        assert why == {"api": said}
        cfg = _cfg([ProjectConfig(path="/a/api", tool="claude")])
        monkeypatch.setattr(status_mod, "_load_config_or_exit", lambda path: cfg)
        status_mod._revive_session(Path("unused.json"), "api")
        out = capsys.readouterr().out
        assert f"Did not revive api: {said}." in out
        assert "is not idle" not in out

    def test_a_failed_send(self, monkeypatch):
        why: dict[str, str] = {}
        self._run(monkeypatch, idle={"api"}, only=["api"], sent_ok=False, why=why)
        assert why == {"api": "the relaunch could not be sent (see launch.log)"}

    def test_a_session_that_did_not_answer(self, monkeypatch):
        why: dict[str, str] = {}
        self._run(monkeypatch, idle={"api", "web"}, why=why, answers=("api",))
        assert why == {"web": "its psmux session did not answer"}

    def test_a_tool_with_no_command(self, monkeypatch):
        why: dict[str, str] = {}
        self._run(monkeypatch, idle={"api"}, only=["api"], why=why, tool="nosuch")
        assert why == {"api": "its tool has no command configured"}

    def test_a_name_not_in_the_config(self, monkeypatch):
        why: dict[str, str] = {}
        revived, sent = self._run(monkeypatch, idle={"api"}, only=["gone"], why=why)
        assert (revived, sent) == ([], [])
        assert why == {"gone": "not an enabled local agent session in the config"}

    def test_no_psmux_binary(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        why: dict[str, str] = {}
        cfg = _cfg([ProjectConfig(path="/a/api", tool="claude")])
        assert psmux.revive_sessions(cfg, only=["api"], vetoed=why) == []
        assert why == {"api": "psmux not found"}

    def test_no_psmux_binary_and_no_only_names_nothing(self, monkeypatch):
        # Nothing was read, so there is no session list to give reasons for.
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        why: dict[str, str] = {}
        cfg = _cfg([ProjectConfig(path="/a/api", tool="claude")])
        assert psmux.revive_sessions(cfg, vetoed=why) == []
        assert why == {}


# Shipped in DEFAULT_TOOLS (and the README) with no AGENT_TOOLS entry, so no
# registry image names their process: today agy and cursor-agent.
_UNREGISTERED_TOOLS = sorted(set(DEFAULT_TOOLS) - set(AGENT_TOOLS))


class TestReviveNeverTypesIntoALiveAgent:
    """``#{pane_current_command}`` is the pane's FOREGROUND DESCENDANT, not the
    pane's own process. While Claude Code runs a tool it reads ``bash`` (the
    Bash tool's child), ``grep``, an MCP server -- or ``pwsh`` -- with
    claude.exe alive above it. Measured live: ``status --json`` called 4 of 31
    sessions idle with claude.exe running in every one, and revive acted on the
    same verdict by typing ``cmd /c claude --continue`` + Enter -- which, into a
    live agent, is a submitted prompt.

    Idle now needs positive proof: the pane's own process readable, and no
    agent anywhere under it. Driven through the real ``revive_sessions`` with
    only the pane probes and the process snapshot substituted.
    """

    def _revive(self, monkeypatch, *, foreground, pids, snapshot, tool="claude"):
        sent: list[tuple[str, tuple[str, ...]]] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux, "_probe_live", lambda names, binary, timeout: set(names)
        )

        def _fake_send(name, *keys, target=None, psmux=None):
            sent.append((name, keys))
            return True

        monkeypatch.setattr(psmux, "send_keys", _fake_send)
        probes = fake_panes(
            monkeypatch, foreground=foreground, pids=pids, snapshot=snapshot
        )
        cfg = _cfg([ProjectConfig(path=f"/a/{n}", tool=tool) for n in foreground])
        return psmux.revive_sessions(cfg), sent, probes

    @pytest.mark.parametrize(
        "foreground", ["bash", "pwsh", "grep", "github-mcp-server"]
    )
    def test_a_tool_in_the_foreground_is_not_a_dead_agent(
        self, monkeypatch, foreground
    ):
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": foreground},
            pids={"api": 100},
            snapshot=pane_tree(100, "cmd.exe", "claude.exe", f"{foreground}.exe"),
        )
        assert revived == []
        assert sent == []

    @pytest.mark.parametrize(
        "chain",
        [
            # A human typed `claude` at the pane's prompt: depth 1, no cmd.
            ("claude.exe", "bash.exe"),
            # An npm-installed Claude Code runs as node, not claude.exe.
            ("cmd.exe", "node.exe", "bash.exe"),
            # Codex: its node shim over the native binary.
            ("cmd.exe", "node.exe", "codex.exe", "pwsh.exe"),
            ("cmd.exe", "codex.exe", "bash.exe"),
            # A human opened a nested shell and started the agent in it: nothing
            # at depth 1 is a launcher or an agent, so only the whole subtree
            # sees it.
            ("pwsh.exe", "claude.exe", "bash.exe"),
        ],
    )
    def test_the_agent_is_found_at_any_depth_under_any_launcher(
        self, monkeypatch, chain
    ):
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": chain[-1].removesuffix(".exe")},
            pids={"api": 100},
            snapshot=pane_tree(100, *chain),
        )
        assert revived == []
        assert sent == []

    @pytest.mark.parametrize("tool", _UNREGISTERED_TOOLS)
    def test_a_shipped_tool_outside_the_registry_is_not_idle_while_it_runs(
        self, monkeypatch, tool
    ):
        # magent's own launch shape: it typed `cmd /c <command>` into the pane,
        # and cmd /c lives exactly as long as its command -- so a live cmd under
        # the pane's shell IS the launched tool, whatever its image is called.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "bash"},
            pids={"api": 100},
            snapshot=pane_tree(100, "cmd.exe", f"{tool}.exe", "bash.exe"),
            tool=tool,
        )
        assert revived == []
        assert sent == []

    @pytest.mark.parametrize("tool", _UNREGISTERED_TOOLS)
    def test_a_shipped_tool_outside_the_registry_is_revived_once_it_is_gone(
        self, monkeypatch, tool
    ):
        # cmd /c exited with its command: the pane's shell has nothing under it.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(100),
            tool=tool,
        )
        assert revived == ["api"]
        assert tool in sent[0][1][0]

    def test_a_pane_with_no_agent_under_it_is_still_revived(self, monkeypatch):
        # The case revive exists for: the agent exited and the pane's pwsh is
        # back at its prompt. A live agent in ANOTHER pane of the same snapshot
        # is not this pane's agent.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh", "web": "bash"},
            pids={"api": 100, "web": 200},
            snapshot=[
                *pane_tree(100),
                *pane_tree(200, "cmd.exe", "claude.exe", "bash.exe"),
            ],
        )
        assert revived == ["api"]
        assert [name for name, _keys in sent] == ["api"]
        assert "claude --continue" in sent[0][1][0]
        assert sent[0][1][-1] == "Enter"

    def test_a_program_in_the_foreground_is_not_idle_even_with_no_agent(
        self, monkeypatch
    ):
        # The foreground reading stays a NECESSARY condition: a pane running a
        # user's own program (no agent anywhere) is not a pane at its prompt,
        # and typing a command into that program's stdin is no better.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "python"},
            pids={"api": 100},
            snapshot=pane_tree(100, "python.exe"),
        )
        assert revived == []
        assert sent == []

    def test_an_unreadable_pane_pid_is_not_idle(self, monkeypatch):
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": None},
            snapshot=pane_tree(100),
        )
        assert revived == []
        assert sent == []

    def test_a_failed_process_snapshot_is_not_idle(self, monkeypatch):
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=None,
        )
        assert revived == []
        assert sent == []

    def test_a_pane_process_gone_from_the_snapshot_is_not_idle(self, monkeypatch):
        # The pid was read, then the process was gone by the snapshot: nothing
        # is known about that pane any more.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=pane_tree(300),
        )
        assert revived == []
        assert sent == []

    def test_a_pane_pid_that_is_not_a_shell_is_not_idle(self, monkeypatch):
        # A pid that names something other than the pane's shell (reused
        # between the read and the snapshot) says nothing about the pane.
        revived, sent, _ = self._revive(
            monkeypatch,
            foreground={"api": "pwsh"},
            pids={"api": 100},
            snapshot=[("notepad.exe", 100, 4)],
        )
        assert revived == []
        assert sent == []

    def test_one_pid_fan_out_and_one_snapshot_serve_the_whole_round(self, monkeypatch):
        names = ["api", "web", "docs"]
        pids = {n: 100 * (i + 1) for i, n in enumerate(names)}
        revived, _, probes = self._revive(
            monkeypatch,
            foreground=dict.fromkeys(names, "pwsh"),
            pids=pids,
            snapshot=[e for pid in pids.values() for e in pane_tree(pid)],
        )
        assert sorted(revived) == sorted(names)
        assert len(probes.snapshots) == 1
        assert [sorted(p) for p in probes.pid_probes] == [sorted(names)]


class TestHasSessionTimeout:
    """``has_session`` gained a bounded form for the bring-up creation verify:
    a wedged psmux server answers nothing at all (the MCPAIRelease incident had
    every control command against its socket time out at 3s), and an unbounded
    probe would hang the whole verify behind it."""

    def _probe(self, monkeypatch, *, run):
        monkeypatch.setattr(subprocess, "run", run)
        return psmux.has_session("api", psmux="psmux", timeout=3.0)

    def test_a_timed_out_probe_is_not_alive(self, monkeypatch):
        def _timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 3.0))

        assert self._probe(monkeypatch, run=_timeout) is False

    def test_the_bound_is_handed_to_subprocess(self, monkeypatch):
        seen: list[object] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _FakeCompleted(returncode=0)

        assert self._probe(monkeypatch, run=_run) is True
        assert seen == [3.0]

    def test_the_default_call_stays_unbounded(self, monkeypatch):
        # Back-compat pin: psmux_status/revive callers must keep their existing
        # blocking behaviour -- only the verify opts into a bound.
        seen: list[object] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _FakeCompleted(returncode=1)

        monkeypatch.setattr(subprocess, "run", _run)
        assert psmux.has_session("api", psmux="psmux") is False
        assert seen == [None]


class TestHasSessionTargetsTheSession:
    """A BARE ``has-session`` is not a liveness probe.

    Proven live on psmux 3.3.6: ``psmux -L definitely-not-a-session-xyz
    has-session`` exits 0 -- there is no server on that socket at all, and psmux
    keeps internal ``__warm__`` spares that answer anyway. Every probe in the
    product therefore reported UP for dead sessions (status said 42/42 up where
    ``-t`` correctly said 40 up / 2 down), which blinded the menu's "already
    running", the creation verify, revive and the corpse sweeps at once.
    """

    def _argv(self, monkeypatch, **kwargs):
        seen: list[list[str]] = []

        def _run(cmd, **_kw):
            seen.append(list(cmd))
            return _FakeCompleted(returncode=0)

        monkeypatch.setattr(subprocess, "run", _run)
        psmux.has_session("api", psmux="psmux", **kwargs)
        return seen[0]

    def test_the_probe_names_the_session_with_t(self, monkeypatch):
        assert self._argv(monkeypatch) == [
            "psmux",
            "-L",
            "api",
            "has-session",
            "-t",
            "api",
        ]

    def test_the_bounded_form_targets_it_too(self, monkeypatch):
        # The creation verify uses the bounded call; both forms are one argv.
        assert self._argv(monkeypatch, timeout=3.0)[-2:] == ["-t", "api"]

    def test_the_status_fan_out_targets_each_session(self, monkeypatch, tmp_path):
        argvs: list[list[str]] = []

        class _Proc:
            def wait(self):
                return 0

        def _popen(cmd, **_kw):
            argvs.append(list(cmd))
            return _Proc()

        (tmp_path / "api").mkdir()
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(subprocess, "Popen", _popen)
        psmux.psmux_status(_cfg([ProjectConfig(path=str(tmp_path / "api"))]))
        assert argvs == [["psmux", "-L", "api", "has-session", "-t", "api"]]


def _markers_in(env: object) -> list[str]:
    """The nesting markers still present in a child's environment.

    Deliberately NOT a blanket ``PSMUX*``/``TMUX*`` sweep: ``TMUX_TMPDIR`` is
    the socket directory and MUST survive (see
    test_env_schema.py::TestPsmuxChildEnv::test_the_socket_dir_survives), so a
    prefix assertion here would demand the very bug that broke CI.
    """
    assert isinstance(env, dict)
    return [
        k
        for k in env
        if not k.upper().endswith("_TMPDIR")
        and (k.upper() in ("TMUX", "TMUX_PANE") or k.upper().startswith("PSMUX"))
    ]


class TestControlCommandsInheritTheEnvironment:
    """Only SESSION CREATION gets the cleaned environment; control and probe
    commands spawn with plain inheritance.

    Scope measured against real psmux 3.3.6 from inside a live pane: with the
    markers present and with them stripped, ``has-session -t``,
    ``display-message -t`` and ``capture-pane -t`` return the same exit code
    and the same bytes -- the nested-session guard only ever fires for
    ``new-session``. Cleaning the environment here would buy nothing while
    putting a rebuilt environment block under every psmux round-trip magent
    makes, and the launch path makes hundreds. The one thing an inherited
    ``$TMUX`` could still do -- let a target-less command answer for the
    CALLER's own pane -- is closed explicitly by the ``-t <session>`` every
    command in this module now passes.
    """

    @pytest.fixture(autouse=True)
    def _inside_a_session(self, monkeypatch):
        monkeypatch.setenv("PSMUX_SESSION", "api")
        monkeypatch.setenv("TMUX", "/tmp/psmux-1/default,123,0")
        monkeypatch.setenv("TMUX_PANE", "%1")

    def _env_of(self, monkeypatch, call):
        seen: list[object] = []

        def _record(cmd, **kwargs):
            seen.append(kwargs.get("env"))
            return _FakeCompleted(returncode=0, stdout="")

        monkeypatch.setattr(subprocess, "run", _record)
        call()
        assert seen, "nothing was spawned"
        return seen

    @pytest.mark.parametrize(
        "call",
        [
            lambda: psmux.has_session("api", psmux="psmux"),
            lambda: psmux.kill_server("api", psmux="psmux"),
            lambda: psmux.send_keys("api", "claude", "Enter", psmux="psmux"),
            lambda: psmux.pane_cwd("api", psmux="psmux"),
            lambda: psmux.capture_pane("api", psmux="psmux"),
            lambda: psmux.detach_client("api", psmux="psmux"),
            lambda: psmux.flash_message("api", "hi", 100, psmux="psmux"),
        ],
    )
    def test_no_env_is_passed_at_all(self, monkeypatch, call):
        # `env=None` is "inherit", which is what every one of these wants.
        assert self._env_of(monkeypatch, call) == [None]

    def test_the_accessor_still_strips_for_the_creating_caller(self):
        # `child_env` stays: platform/windows.py's `new-session` is its one
        # caller, and that IS the command the guard fires for.
        assert _markers_in(psmux.child_env()) == []

    def test_the_decoration_pass_inherits_too(self, monkeypatch):
        monkeypatch.setattr(psmux, "code_on_path", lambda: True)
        assert set(
            self._env_of(
                monkeypatch, lambda: psmux.decorate_session("api", psmux="psmux")
            )
        ) == {None}

    @pytest.mark.parametrize("fan_out", [psmux.pane_current_commands, psmux.pane_pids])
    def test_the_pane_probe_fan_outs_inherit_too(self, monkeypatch, fan_out):
        seen: list[object] = []

        class _Proc:
            returncode = 0

            def communicate(self, timeout=None):
                return "claude", ""

            def poll(self):
                # Answers at once, so it has always exited by the time it's asked.
                return self.returncode

        def _popen(cmd, **kwargs):
            seen.append(kwargs.get("env"))
            return _Proc()

        monkeypatch.setattr(subprocess, "Popen", _popen)
        fan_out(["api"], psmux="psmux")
        assert seen == [None]

    def test_the_accessor_preserves_the_rest_of_the_environment(self, monkeypatch):
        monkeypatch.setenv("MDTEST_KEEP", "yes")
        assert psmux.child_env()["MDTEST_KEEP"] == "yes"


class TestBringUpCreationVerify:
    """Session CREATION is verified, and one bounded respawn is attempted.

    Motivating incident: during a ~40-session attach bring-up storm one
    project's psmux server wedged -- every control command against its socket
    timed out -- and nothing detected it. ``launch_psmux_session`` was called
    once and never probed afterwards, so the picker showed the project "down"
    forever; only a second, storm-free ``magent attach`` brought it back.
    """

    @pytest.fixture
    def slept(self, monkeypatch):
        """The settle before each probe is real seconds; nothing here waits on
        a real process, so record the pauses instead of taking them."""
        out: list[float] = []
        monkeypatch.setattr("magent.psmux.time.sleep", out.append)
        return out

    def _bring_up(self, monkeypatch, tmp_path, *, names, failures=(), plat=None):
        from tests.conftest import FakePlatform

        projects = []
        for n in names:
            (tmp_path / n).mkdir()
            projects.append(ProjectConfig(path=str(tmp_path / n), tool="claude"))
        fp = plat or FakePlatform(
            supports_psmux=True, psmux_launch_failures=set(failures)
        )
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)
        monkeypatch.setattr(
            psmux,
            "has_session",
            lambda name, psmux=None, timeout=None: name in fp.psmux_sessions,
        )
        return psmux.bring_up(_cfg(projects)), fp

    def test_a_session_that_never_came_up_is_respawned(
        self, monkeypatch, tmp_path, slept
    ):
        _created, fp = self._bring_up(
            monkeypatch, tmp_path, names=["api", "web"], failures=["api"]
        )
        assert fp.psmux_launches == [["api", "web"], ["api"]]
        assert fp.psmux_sessions == {"api", "web"}

    def test_only_the_missing_subset_is_respawned(self, monkeypatch, tmp_path, slept):
        _created, fp = self._bring_up(
            monkeypatch, tmp_path, names=["api", "web", "docs"], failures=["web"]
        )
        assert fp.psmux_launches[1] == ["web"]

    def test_a_healthy_bring_up_is_never_respawned(self, monkeypatch, tmp_path, slept):
        _created, fp = self._bring_up(monkeypatch, tmp_path, names=["api", "web"])
        assert fp.psmux_launches == [["api", "web"]]

    def test_the_respawn_replays_the_full_launch_path(
        self, monkeypatch, tmp_path, slept
    ):
        # The retry goes back through `plat.launch_psmux_session` on purpose --
        # a hand-rolled `new-session` would skip the send-keys verify, the
        # status-line decoration and the batch pacing the original recipe has.
        _created, fp = self._bring_up(
            monkeypatch, tmp_path, names=["api"], failures=["api"]
        )
        retried = fp.launched_psmux[-1]
        assert retried.window_name == "api"
        # The tmp project dir has no stored claude conversation, so
        # `eligible_projects` already dropped --continue (build_start_command);
        # what matters here is that the respawn replays THAT command verbatim
        # rather than rebuilding a different one.
        assert retried.command == "claude"
        assert retried.command == fp.launched_psmux[0].command
        assert retried.cwd == str(tmp_path / "api")

    def test_a_recovered_session_counts_as_created(self, monkeypatch, tmp_path, slept):
        # `api` fails its first launch and comes up on the respawn, so the wave
        # really did bring up both -- nothing is reported failed.
        (created, failed), _fp = self._bring_up(
            monkeypatch, tmp_path, names=["api", "web"], failures=["api"]
        )
        assert created == ["api", "web"]
        assert failed == {}

    def test_session_zero_never_reaches_the_spawn(self, monkeypatch, tmp_path, slept):
        # THE choke point's safety net. Every session magent creates goes
        # through launch_verified, so this is the one place that can guarantee
        # no path -- `--go`, the menu's "u", `revive` -- ever puts a psmux
        # server in a logon session the user cannot see. The command shells
        # hand off BEFORE they get here, so arriving here in Session 0 means a
        # path that did not, and the honest outcome is a loud, named failure
        # rather than a second hand-off from inside a subsystem.
        from tests.conftest import FakePlatform

        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "refuse")
        monkeypatch.setattr("magent.env._cached_env", None)
        fp = FakePlatform(supports_psmux=True, interactive_session=False)

        (created, failed), fp = self._bring_up(
            monkeypatch, tmp_path, names=["api", "web"], plat=fp
        )

        assert created == []
        assert failed == {"api": "", "web": ""}
        assert fp.psmux_launches == []

    def test_a_handoff_disposition_also_never_spawns_here(
        self, monkeypatch, tmp_path, slept
    ):
        # "handoff" reaching the choke point means the command shell above did
        # not hand off. Creating the sessions anyway would be the defect; so
        # would handing off from here, which is how a subsystem starts writing
        # scheduled tasks.
        from tests.conftest import FakePlatform

        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "handoff")
        monkeypatch.setattr("magent.env._cached_env", None)
        fp = FakePlatform(
            supports_psmux=True, interactive_session=False, supports_handoff=True
        )

        (_created, failed), fp = self._bring_up(
            monkeypatch, tmp_path, names=["api"], plat=fp
        )

        assert failed == {"api": ""}
        assert fp.psmux_launches == []
        assert fp.handoffs == []

    def test_allow_still_creates_them_where_it_stands(
        self, monkeypatch, tmp_path, slept
    ):
        from tests.conftest import FakePlatform

        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "allow")
        monkeypatch.setattr("magent.env._cached_env", None)
        fp = FakePlatform(supports_psmux=True, interactive_session=False)

        (created, failed), fp = self._bring_up(
            monkeypatch, tmp_path, names=["api"], plat=fp
        )

        assert created == ["api"]
        assert failed == {}

    def test_the_probe_gets_a_settle_before_it_runs(self, monkeypatch, tmp_path, slept):
        # Probing at t=0 would misclassify a slow-but-fine server on a loaded
        # host -- the storm's timeouts were transient churn.
        self._bring_up(monkeypatch, tmp_path, names=["api"])
        assert slept == [psmux._CREATE_VERIFY_SETTLE_S]

    def test_the_re_probe_settles_too(self, monkeypatch, tmp_path, slept):
        self._bring_up(monkeypatch, tmp_path, names=["api"], failures=["api"])
        assert slept == [psmux._CREATE_VERIFY_SETTLE_S] * 2

    def test_the_probe_is_bounded_so_a_wedge_cannot_stall_the_verify(
        self, monkeypatch, tmp_path, slept
    ):
        from tests.conftest import FakePlatform

        seen: list[object] = []
        (tmp_path / "api").mkdir()
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)

        def _probe(name, psmux=None, timeout=None):
            seen.append(timeout)
            return True

        monkeypatch.setattr(psmux, "has_session", _probe)
        psmux.bring_up(_cfg([ProjectConfig(path=str(tmp_path / "api"), tool="claude")]))
        assert seen and all(t is not None for t in seen)

    def test_a_wedged_server_counts_as_missing_and_is_retried(
        self, monkeypatch, tmp_path, slept, caplog
    ):
        # ASYMMETRY with the send-keys verifier, deliberately: that one leaves
        # a pane whose state it could not read ALONE (re-sending would type
        # into a live agent). Creation has no such hazard -- `new-session` is a
        # no-op against a session that already exists -- so an unreadable or
        # timed-out probe counts as MISSING here.
        from tests.conftest import FakePlatform

        (tmp_path / "api").mkdir()
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)
        monkeypatch.setattr(
            psmux, "has_session", lambda name, psmux=None, timeout=None: False
        )
        with caplog.at_level(logging.WARNING, logger="magent.launch"):
            psmux.bring_up(
                _cfg([ProjectConfig(path=str(tmp_path / "api"), tool="claude")])
            )
        assert fp.psmux_launches == [["api"], ["api"]]

    def test_the_warning_names_the_sessions_that_did_not_come_up(
        self, monkeypatch, tmp_path, slept, caplog
    ):
        with caplog.at_level(logging.WARNING, logger="magent.launch"):
            self._bring_up(
                monkeypatch, tmp_path, names=["api", "web"], failures=["api"]
            )
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings, "a session that never came up must be logged loudly"
        text = " ".join(r.getMessage() for r in warnings)
        assert "session did not come up after bring-up" in text
        assert "api" in text
        assert "web" not in text  # the healthy one is not slandered

    def test_a_session_missing_after_the_respawn_is_logged_and_left_alone(
        self, monkeypatch, tmp_path, slept, caplog
    ):
        from tests.conftest import FakePlatform

        (tmp_path / "api").mkdir()
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)
        monkeypatch.setattr(
            psmux, "has_session", lambda name, psmux=None, timeout=None: False
        )
        with caplog.at_level(logging.WARNING, logger="magent.launch"):
            created = psmux.bring_up(
                _cfg([ProjectConfig(path=str(tmp_path / "api"), tool="claude")])
            )
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors and "api" in errors[0].getMessage()
        # Exactly one retry: the wave must not be spent on one stuck session.
        assert len(fp.psmux_launches) == 2
        # ...and the casualty is REPORTED, not counted as a success. `bring_up`
        # used to discard the verify's answer and return every attempted name,
        # so the caller printed "Brought up 1 session(s)" for a session the log
        # in the very same run called "never came up".
        assert created == ([], {"api": ""})

    def test_a_respawn_that_cannot_be_launched_never_raises(
        self, monkeypatch, tmp_path, slept, caplog
    ):
        from tests.conftest import FakePlatform

        fp = FakePlatform(supports_psmux=True, psmux_launch_failures={"api"})
        original = fp.launch_psmux_session
        calls: list[int] = []

        def _flaky(windows):
            calls.append(1)
            if len(calls) > 1:
                raise OSError("psmux vanished mid-wave")
            return original(windows)

        fp.launch_psmux_session = _flaky
        with caplog.at_level(logging.WARNING, logger="magent.launch"):
            created, _fp = self._bring_up(
                monkeypatch, tmp_path, names=["api"], failures=["api"], plat=fp
            )
        assert created == ([], {"api": ""})
        assert len(calls) == 2

    def test_no_psmux_binary_skips_the_verify_entirely(
        self, monkeypatch, tmp_path, slept
    ):
        from tests.conftest import FakePlatform

        (tmp_path / "api").mkdir()
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)
        monkeypatch.setattr(
            psmux,
            "has_session",
            lambda *a, **k: pytest.fail("probed with no psmux binary"),
        )
        created = psmux.bring_up(
            _cfg([ProjectConfig(path=str(tmp_path / "api"), tool="claude")])
        )
        assert fp.psmux_launches == [["api"]]
        assert slept == []
        # Unprovable is not "fine": with no binary to probe with, nothing may be
        # claimed as created either.
        assert created == ([], {"api": ""})


class TestBringUpContainsCreationFailures:
    """A window psmux refuses must cost only itself.

    Live repro of the user's "error towards the end": one project's
    ``new-session`` exited 1 (``psmux: failed to create session 'EmailSESFix'``)
    and ``platform/windows.py`` raised ``CalledProcessError`` through
    ``launch_verified``'s FIRST, unguarded ``launch_psmux_session`` call -- a
    traceback out of `magent up` and out of the menu's `u`, with every remaining
    session in the wave abandoned.
    """

    @pytest.fixture
    def slept(self, monkeypatch):
        out: list[float] = []
        monkeypatch.setattr("magent.psmux.time.sleep", out.append)
        return out

    def _plat(self, monkeypatch, *, boom, live):
        from tests.conftest import FakePlatform

        fp = FakePlatform(supports_psmux=True)
        calls: list[list[str]] = []

        def _launch(windows):
            calls.append([w.window_name for w in windows])
            if len(calls) == 1:
                raise boom
            for w in windows:
                fp.psmux_sessions.add(w.window_name)
            return {}

        fp.launch_psmux_session = _launch
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.platform.get_platform", lambda: fp)
        monkeypatch.setattr(
            psmux,
            "has_session",
            lambda name, psmux=None, timeout=None: (
                name in live or name in fp.psmux_sessions
            ),
        )
        return fp, calls

    def _windows(self, names):
        return [
            psmux.PsmuxWindowOpts(window_name=n, cwd=f"/a/{n}", command="claude")
            for n in names
        ]

    def test_a_raising_first_launch_does_not_propagate(self, monkeypatch, slept):
        boom = subprocess.CalledProcessError(1, ["psmux", "new-session"])
        fp, calls = self._plat(monkeypatch, boom=boom, live={"web"})
        # No pytest.raises: the point is that nothing escapes.
        failed = psmux.launch_verified(fp, self._windows(["api", "web"]))
        assert calls[0] == ["api", "web"]
        assert failed == {}

    def test_the_verify_still_runs_and_respawns_the_missing(self, monkeypatch, slept):
        boom = subprocess.CalledProcessError(1, ["psmux", "new-session"])
        fp, calls = self._plat(monkeypatch, boom=boom, live={"web"})
        psmux.launch_verified(fp, self._windows(["api", "web"]))
        # `web` was already live; only `api` is respawned -- the wave's other
        # sessions are not re-created, and none of them were abandoned.
        assert calls[1] == ["api"]

    def test_the_raise_is_logged_with_its_traceback(self, monkeypatch, slept, caplog):
        boom = OSError("psmux vanished")
        fp, _calls = self._plat(monkeypatch, boom=boom, live={"api"})
        with caplog.at_level(logging.ERROR, logger="magent.launch"):
            psmux.launch_verified(fp, self._windows(["api"]))
        assert any("bring-up raised" in r.getMessage() for r in caplog.records)

    def test_a_session_that_stays_down_is_returned_as_a_casualty(
        self, monkeypatch, slept
    ):
        # First launch raises, the respawn is a silent no-op, the session never
        # answers: it is REPORTED, never claimed as created.
        from tests.conftest import FakePlatform

        fp = FakePlatform(supports_psmux=True)
        calls: list[int] = []

        def _launch(windows):
            calls.append(1)
            if len(calls) == 1:
                raise subprocess.CalledProcessError(1, ["psmux", "new-session"])
            return {}

        fp.launch_psmux_session = _launch
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux, "has_session", lambda name, psmux=None, timeout=None: False
        )
        assert psmux.launch_verified(fp, self._windows(["api"])) == {"api": ""}
        assert len(calls) == 2


# The status-right hint, restated here on purpose: an independent copy is what
# makes these pins catch a drive-by restyle instead of following it.
_EXPECTED_HINT = (
    "#[bold,fg=cyan] F1 #[default]Proj. Picker   "
    "#[bold,fg=cyan] F2 #[default]</> VS Code "
)

# ...and what a machine with no VS Code gets instead: the F1 half alone. F2 is
# the hotkey listener's, and the listener needs `code` on PATH -- advertising
# it on a box without VS Code is a lie the user can only discover by pressing
# the key. Restated here for the same reason as the full hint: a restyle in
# psmux.py must be a deliberate edit here too.
_EXPECTED_HINT_F1_ONLY = "#[bold,fg=cyan] F1 #[default]Proj. Picker "


def _visible_cells(status: str) -> int:
    """Worst-case columns `status` occupies. tmux style directives are free.

    Wide and fullwidth characters cost 2 cells; so does an *ambiguous*-width
    one, which a terminal may render either way -- the budget is only safe if
    it assumes the wide rendering. Today's hint is pure ASCII (pinned below),
    so the 2-cell term contributes nothing; it stays so the budget check keeps
    telling the truth if a wide glyph ever sneaks back in.
    """
    text = re.sub(r"#\[[^\]]*\]", "", status)
    return sum(
        2 if unicodedata.east_asian_width(ch) in {"W", "F", "A"} else 1 for ch in text
    )


class TestTodaysDecorationIsPinned:
    """Characterization, written green BEFORE the brand grows a node suffix: the
    ten decoration argvs of a LOCAL session, restated literally. The node work
    builds the same vocabulary for tmux; a diff here means it changed psmux."""

    @pytest.mark.parametrize("code_hint", [True, False])
    def test_the_ten_argvs_are_byte_identical(self, code_hint):
        fallback = (
            "F2 opens VS Code only from a magent window on Windows"
            " (hotkey listener not running in this client)"
        )
        f2 = (
            ["psmux", "-L", "api", "bind", "-n", "F2", "display-message", fallback]
            if code_hint
            else ["psmux", "-L", "api", "unbind-key", "-n", "F2"]
        )
        hint = _EXPECTED_HINT if code_hint else _EXPECTED_HINT_F1_ONLY
        assert psmux.decoration_argv("api", "psmux", code_hint) == [
            ["psmux", "-L", "api", "bind", "-n", "F1", "detach-client"],
            ["psmux", "-L", "api", "set", "-g", "status-right", hint],
            [
                "psmux",
                "-L",
                "api",
                "set",
                "-g",
                "status-right-length",
                "40" if code_hint else "22",
            ],
            [
                "psmux",
                "-L",
                "api",
                "set",
                "-g",
                "status-left",
                "#[bold,fg=green] magent #[default]",
            ],
            ["psmux", "-L", "api", "set", "-g", "status-left-length", "10"],
            f2,
            ["psmux", "-L", "api", "rename-window", "-t", "api", "api"],
            ["psmux", "-L", "api", "set", "-g", "automatic-rename", "off"],
            ["psmux", "-L", "api", "set", "-g", "window-status-format", "#W"],
            ["psmux", "-L", "api", "set", "-g", "window-status-current-format", "#W"],
        ]


_BRAND = "#[bold,fg=green] magent #[default]"


class TestTheBrandNamesTheNode:
    """A node session's status line says where it runs: `magent @second`.
    A local session's brand is today's, byte for byte."""

    def test_a_local_session_keeps_todays_brand(self):
        assert psmux.status_brand(None) == (_BRAND, "8")

    def test_a_node_session_says_which_node_it_runs_on(self):
        assert psmux.status_brand("second") == (_BRAND + "@second ", "16")

    @pytest.mark.parametrize("nick", [None, "second", "cloud", "a", "a b"])
    def test_the_cell_count_is_exactly_the_visible_width(self, nick):
        text, cells = psmux.status_brand(nick)
        assert int(cells) == _visible_cells(text)

    @pytest.mark.parametrize("nick", [None, "second", "cloud", "a"])
    def test_the_brand_is_pure_ascii(self, nick):
        assert psmux.status_brand(nick)[0].isascii()

    @pytest.mark.parametrize("nick", ["#(x)", "é", "", "x\ny", "\t"])
    def test_a_nick_tmux_would_expand_or_mis_measure_is_refused(self, nick):
        # `#(x)` would run `x` on every redraw, `é` breaks cells == len, an
        # empty nick brands the bar with a bare `@`, and a raw newline or tab
        # is ASCII but not printable, so it also breaks cells == len.
        with pytest.raises(ValueError, match="status brand nick"):
            psmux.status_brand(nick)
        with pytest.raises(ValueError, match="status brand nick"):
            psmux.status_left(nick)

    @pytest.mark.parametrize(
        ("nick", "length"), [(None, "10"), ("second", "18"), ("cloud", "17")]
    )
    def test_status_left_is_the_brand_plus_two_cells_of_headroom(self, nick, length):
        text, cells = psmux.status_brand(nick)
        assert psmux.status_left(nick) == (text, length)
        assert int(length) == int(cells) + 2

    @pytest.mark.parametrize("code_hint", [True, False])
    def test_the_f2_binding_is_the_decorations_sixth_command(self, code_hint):
        local = psmux.decoration_argv("api", "psmux", code_hint)[5]
        assert psmux.f2_binding_argv(["psmux", "-L", "api"], code_hint) == local
        tmux = psmux.f2_binding_argv(["tmux", "-L", "magent"], code_hint)
        assert tmux[:3] == ["tmux", "-L", "magent"]
        assert tmux[3:] == local[3:]


class TestDecorateSession:
    """The status-line hints (badged `F1`/`F2` keys with spelled-out labels),
    the product-owned `bind -n F1 detach-client`, and the product-owned
    status-left brand -- each half paired with the length budget it needs. All
    are `-L <name>`-scoped so they land on that session's own server and beat
    whatever its tmux.conf set at start-up.
    """

    def _run(
        self, monkeypatch, *, boom: Exception | None = None, code_hint: bool = True
    ):
        cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            cmds.append(cmd)
            if boom is not None:
                raise boom
            return _FakeCompleted(returncode=0, stdout="")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        # Pinned, never probed: the dev box and the CI runners disagree about
        # whether `code` is on PATH, and a hint pin that reads the ambient
        # PATH pins nothing.
        monkeypatch.setattr(psmux, "code_on_path", lambda: code_hint)
        psmux.decorate_session("api", psmux="psmux")
        return cmds

    def test_binds_f1_to_detach_client(self, monkeypatch):
        cmds = self._run(monkeypatch)
        assert cmds[0] == ["psmux", "-L", "api", "bind", "-n", "F1", "detach-client"]

    def test_sets_the_status_right_hint(self, monkeypatch):
        cmds = self._run(monkeypatch)
        assert cmds[1] == [
            "psmux",
            "-L",
            "api",
            "set",
            "-g",
            "status-right",
            _EXPECTED_HINT,
        ]

    def test_sets_the_status_right_length_alongside_the_hint(self, monkeypatch):
        # Same load-bearing pairing as the brand below: the badged hint is far
        # wider than the old text, and a personal tmux.conf with a tighter
        # status-right-length would cut it mid-label.
        cmds = self._run(monkeypatch)
        assert cmds[2] == [
            "psmux",
            "-L",
            "api",
            "set",
            "-g",
            "status-right-length",
            "40",
        ]

    def test_sets_the_status_left_brand(self, monkeypatch):
        cmds = self._run(monkeypatch)
        assert cmds[3] == [
            "psmux",
            "-L",
            "api",
            "set",
            "-g",
            "status-left",
            "#[bold,fg=green] magent #[default]",
        ]

    def test_sets_the_status_left_length_alongside_the_brand(self, monkeypatch):
        # Load-bearing: a personal tmux.conf with a tighter status-left-length
        # would truncate the brand mid-word, so magent sets both or neither.
        cmds = self._run(monkeypatch)
        assert cmds[4] == [
            "psmux",
            "-L",
            "api",
            "set",
            "-g",
            "status-left-length",
            "10",
        ]

    @pytest.mark.parametrize("code_hint", [True, False])
    def test_the_argv_is_the_ten_decorations(self, code_hint):
        # The list is what every call site fans out, so its shape is contract:
        # an eleventh command (or a dropped one) has to be a deliberate edit
        # here. Gating F2 changes the hint TEXT and the F2 command's form,
        # never the `set`s -- dropping one of those would leave a personal
        # tmux.conf's value in place. Commands 7-10 own the WINDOW NAME and
        # its rendering: psmux's automatic-rename showed the pane's command
        # ("0:claude.exe.old" after a Claude self-update), so every decoration
        # pass pins the window name back to the project, turns the auto-rename
        # off, and renders the bar entry as the name alone -- no `0:` index
        # (one window per session makes it noise), verified live on 3.3.8.
        argv = psmux.decoration_argv("api", "psmux", code_hint)
        assert len(argv) == 10
        assert argv[0][3:] == ["bind", "-n", "F1", "detach-client"]
        assert [cmd[5] for cmd in argv[1:5]] == [
            "status-right",
            "status-right-length",
            "status-left",
            "status-left-length",
        ]
        assert argv[5][3] in {"bind", "unbind-key"}
        assert argv[6][3:] == ["rename-window", "-t", "api", "api"]
        assert argv[7][3:] == ["set", "-g", "automatic-rename", "off"]
        assert argv[8][3:] == ["set", "-g", "window-status-format", "#W"]
        assert argv[9][3:] == ["set", "-g", "window-status-current-format", "#W"]

    def test_a_long_name_renames_to_the_truncated_display_form(self):
        # The rename argument is the DISPLAY name; the `-t` target stays the
        # session name so a re-decoration of an already-truncated window still
        # resolves (a session target names its current window, whatever it is
        # called).
        name = "magent-multi-ai-agents-manager"
        argv = psmux.decoration_argv(name, "psmux", False)
        rename = argv[6]
        assert rename[3:6] == ["rename-window", "-t", name]
        assert rename[6] == "magent-multi-..."

    def test_window_display_name_truncates_only_past_the_budget(self):
        # <= 16 columns: untouched, including exactly 16. Past it: first 13 +
        # "..." == 16 columns, pure ASCII (the bar's cell-arithmetic law).
        assert psmux.window_display_name("api") == "api"
        assert psmux.window_display_name("a" * 16) == "a" * 16
        long_form = psmux.window_display_name("a" * 17)
        assert long_form == "a" * 13 + "..."
        assert len(long_form) == 16
        assert long_form.isascii()

    def test_status_left_length_fits_the_brand(self):
        # The number is only correct relative to the brand text; pin the
        # relationship, not just the two literals.
        text, length = psmux.status_left(None)
        assert int(length) >= _visible_cells(text)

    @pytest.mark.parametrize("code_hint", [True, False])
    def test_status_right_length_fits_the_hint(self, code_hint):
        # Same relationship on the other half. Style directives are free; count
        # cells, not characters, so a future wide glyph cannot shrink the check.
        # Both variants: the F1-only budget is a smaller number guarding a
        # shorter string, and it has to keep fitting it.
        hint, budget = psmux.status_hints(code_hint)
        assert int(budget) >= _visible_cells(hint)

    @pytest.mark.parametrize("code_hint", [True, False])
    def test_hint_is_pure_ascii(self, code_hint):
        # The load-bearing invariant behind the 3.10.3 hotfix: an East-Asian
        # AMBIGUOUS-width glyph (the U+2630 menu hamburger) made psmux and
        # Windows Terminal disagree on cell arithmetic -- a stray highlighted
        # cell inside the bar and a wrapped phantom row under it. A status bar
        # needs the renderer and the multiplexer to agree on width, so the hint
        # stays ASCII-only. This must fail before any glyph goes back in --
        # for every variant, and for each half on its own, so a glyph cannot
        # sneak into the half the default probe happens not to emit.
        assert psmux.status_hints(code_hint)[0].isascii()
        assert psmux._STATUS_HINTS_F1.isascii()
        assert psmux._STATUS_HINTS_F2.isascii()
        assert psmux._STATUS_HINTS.isascii()

    def test_hint_advertises_both_keys(self):
        # The literal is defined once; a rename must not silently drop a key.
        argv = psmux.decoration_argv("api", "psmux", True)
        assert "F1" in argv[1][-1] and "F2" in argv[1][-1]

    def test_hint_badges_each_key_name(self):
        # The readability fix: each key name is its own bold accent badge, so
        # "F1"/"F2" can't read as words in the label next to them.
        hint = psmux.decoration_argv("api", "psmux", True)[1][-1]
        assert "#[bold,fg=cyan] F1 #[default]" in hint
        assert "#[bold,fg=cyan] F2 #[default]" in hint

    def test_hint_spells_out_what_each_key_does(self):
        # The other half of the fix: " F1 picker  F2 code " told the user
        # nothing. The labels, not the styling, are what must survive.
        hint = psmux.decoration_argv("api", "psmux", True)[1][-1]
        assert "Proj. Picker" in hint
        assert "VS Code" in hint
        assert "</> VS Code" in hint

    def test_brand_names_the_product(self):
        # Same guard on the other literal: the status-left is branding, so the
        # product name is the part that must survive a restyle.
        argv = psmux.decoration_argv("api", "psmux", True)
        assert "magent" in argv[3][-1]

    def test_the_full_hint_is_the_two_halves_with_a_three_column_seam(self):
        # The split must not change what a VS-Code machine renders: the seam
        # is still exactly three columns wide, as it was when the hint was one
        # literal. Off-by-one here is invisible in review and obvious on screen.
        assert psmux._STATUS_HINTS == _EXPECTED_HINT
        assert psmux._STATUS_HINTS == (
            _EXPECTED_HINT_F1_ONLY + psmux._STATUS_HINTS_GAP + psmux._STATUS_HINTS_F2
        )
        # One trailing space on the F1 half + the two-space seam = 3 columns.
        assert psmux._STATUS_HINTS_F1.endswith(" ")
        assert not psmux._STATUS_HINTS_F1.endswith("  ")
        assert psmux._STATUS_HINTS_GAP == "  "

    def test_with_code_the_hint_is_the_full_text_and_budget(self, monkeypatch):
        cmds = self._run(monkeypatch, code_hint=True)
        assert cmds[1][-1] == _EXPECTED_HINT
        assert cmds[2][-1] == "40"

    def test_without_code_the_f2_half_is_gone_from_every_argv(self, monkeypatch):
        # The user-visible promise: on a machine with no VS Code, nothing magent
        # sends ADVERTISES the key it cannot honour. The one remaining mention
        # is the `unbind-key -n F2` that retracts a stale binding from back when
        # `code` did resolve here -- checked separately below.
        cmds = self._run(monkeypatch, code_hint=False)
        assert cmds[1][-1] == _EXPECTED_HINT_F1_ONLY
        assert cmds[2][-1] == psmux._STATUS_HINTS_F1_LEN
        flat = " ".join(arg for cmd in cmds[:5] for arg in cmd)
        assert "</>" not in flat
        assert "VS Code" not in flat
        assert "F2" not in flat
        assert cmds[5] == ["psmux", "-L", "api", "unbind-key", "-n", "F2"]

    def test_with_code_f2_falls_back_to_an_explanatory_message(self, monkeypatch):
        # The Termius story: a viewer with no magent hotkey listener would
        # otherwise lose F2 into the pane while the bar still advertises it.
        cmds = self._run(monkeypatch, code_hint=True)
        assert cmds[5][:6] == ["psmux", "-L", "api", "bind", "-n", "F2"]
        assert cmds[5][6] == "display-message"
        assert cmds[5][7] == psmux._F2_FALLBACK_MSG

    def test_the_f2_fallback_message_is_pure_ascii(self):
        # Same load-bearing invariant as the hint's: this text renders in the
        # status bar via display-message, and an ambiguous-width glyph there
        # desyncs psmux's and Windows Terminal's cell arithmetic.
        msg = psmux.decoration_argv("api", "psmux", True)[5][-1]
        assert all(ord(c) < 128 for c in msg)
        assert msg.isascii()
        assert "\n" not in msg

    def test_the_f2_fallback_message_explains_the_situation(self):
        # A message that just said "F2" would be no better than silence.
        msg = psmux._F2_FALLBACK_MSG
        assert "F2" in msg
        assert "VS Code" in msg
        assert "listener" in msg

    def test_without_code_the_budget_is_smaller_than_the_full_one(self):
        # Not just "some number": dropping half the text without dropping the
        # budget would leave the constant documenting a string it no longer
        # guards.
        assert int(psmux._STATUS_HINTS_F1_LEN) < int(psmux._STATUS_HINTS_LEN)
        assert int(psmux._STATUS_HINTS_F1_LEN) >= _visible_cells(psmux._STATUS_HINTS_F1)

    def test_f1_is_bound_either_way(self, monkeypatch):
        # F1 is magent's own psmux binding, installed right here -- it is true
        # for any viewer of the session, so no probe may gate it.
        for hint in (True, False):
            cmds = self._run(monkeypatch, code_hint=hint)
            assert cmds[0] == [
                "psmux",
                "-L",
                "api",
                "bind",
                "-n",
                "F1",
                "detach-client",
            ]

    def test_code_hint_defaults_to_probing_this_machine(self, monkeypatch):
        # `code_hint=None` means "ask here" -- the decorating machine is the
        # one whose PATH decides.
        cmds: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **k: (
                cmds.append(cmd),
                _FakeCompleted(returncode=0, stdout=""),
            )[1],
        )
        monkeypatch.setattr(psmux, "code_on_path", lambda: False)
        psmux.decorate_session("api", psmux="psmux")
        assert cmds[1][-1] == _EXPECTED_HINT_F1_ONLY

    def test_code_on_path_asks_shutil_for_code(self, monkeypatch):
        # The one owner of the probe; hotkey.py::_do_open_code resolves the
        # very same name, and the hint must not promise a different binary.
        asked: list[str] = []
        monkeypatch.setattr(
            psmux.shutil, "which", lambda n: asked.append(n) or "/usr/bin/code"
        )
        assert psmux.code_on_path() is True
        assert asked == ["code"]
        monkeypatch.setattr(psmux.shutil, "which", lambda n: None)
        assert psmux.code_on_path() is False

    def test_never_raises_when_the_subprocess_fails(self, monkeypatch):
        # A status bar is cosmetic: an unlaunchable/hung psmux is logged and
        # swallowed, never propagated into a bring-up.
        cmds = self._run(monkeypatch, boom=OSError("no psmux"))
        assert len(cmds) == 10  # all attempted; none escaped

    def test_never_raises_on_timeout(self, monkeypatch):
        self._run(monkeypatch, boom=subprocess.TimeoutExpired("psmux", 3))

    def test_no_binary_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)

        def _boom(*a, **k):
            raise AssertionError("must not shell out without a psmux binary")

        monkeypatch.setattr(subprocess, "run", _boom)
        psmux.decorate_session("api")

    def test_fan_out_covers_every_name(self, monkeypatch):
        seen: list[str] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "code_on_path", lambda: True)
        monkeypatch.setattr(
            psmux,
            "decorate_session",
            lambda n, psmux=None, code_hint=None, nick=None: seen.append(n),
        )
        assert psmux.decorate_sessions(["api", "web"]) == ["api", "web"]
        assert sorted(seen) == ["api", "web"]

    def test_fan_out_probes_for_code_exactly_once(self, monkeypatch):
        # The answer is a property of the machine, not of a session: probing
        # per name would be one filesystem sweep each for one shared answer.
        probes: list[int] = []
        hints: list[bool | None] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "code_on_path", lambda: (probes.append(1), True)[1])
        monkeypatch.setattr(
            psmux,
            "decorate_session",
            lambda n, psmux=None, code_hint=None, nick=None: hints.append(code_hint),
        )
        psmux.decorate_sessions(["api", "web", "docs"])
        assert len(probes) == 1
        assert hints == [True, True, True]

    def test_fan_out_passes_an_explicit_hint_through_without_probing(self, monkeypatch):
        hints: list[bool | None] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")

        def _boom():
            raise AssertionError("must not probe when the caller already knows")

        monkeypatch.setattr(psmux, "code_on_path", _boom)
        monkeypatch.setattr(
            psmux,
            "decorate_session",
            lambda n, psmux=None, code_hint=None, nick=None: hints.append(code_hint),
        )
        psmux.decorate_sessions(["api", "web"], code_hint=False)
        assert hints == [False, False]

    def test_fan_out_without_binary_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.decorate_sessions(["api"]) == []

    def test_a_failing_fan_out_writes_each_warning_once(self, monkeypatch):
        # Every decoration command fails, so each worker's failure path is where
        # get_logger("launch") is FIRST asked for -- by all of them at once
        # (conftest's log.reset_logging() hands every test an unconfigured
        # logger). A handler stacked per worker writes every warning that many
        # times into launch.log.
        names = [f"s{i}" for i in range(8)]
        together = threading.Barrier(len(names), timeout=10)
        started: set[str] = set()
        guard = threading.Lock()

        def _fail(cmd, **kwargs):
            with guard:
                first = cmd[2] not in started
                started.add(cmd[2])
            if first:
                together.wait()  # every worker reaches its first warning at once
            raise OSError("no psmux")

        real = log._SharedRotatingFileHandler

        def slow(*a, **kw):
            time.sleep(0.05)  # hold get_logger's first-use window open
            return real(*a, **kw)

        monkeypatch.setattr(subprocess, "run", _fail)
        monkeypatch.setattr(log, "_SharedRotatingFileHandler", slow)
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        assert logging.getLogger("magent.launch").handlers == []
        assert psmux.decorate_sessions(names, code_hint=True) == names
        assert len(logging.getLogger("magent.launch").handlers) == 1
        text = (log.LOG_DIR / "launch.log").read_text(encoding="utf-8")
        per_session = len(psmux.decoration_argv("s0", "psmux", True))
        for name in names:
            assert text.count(f"session={name}: ") == per_session


class _SpawnRecorder:
    """Records what was spawned and screams if anyone waits on it."""

    spawned: ClassVar[list[tuple[list[str], dict[str, object]]]] = []

    def __init__(self, cmd, **kwargs):
        type(self).spawned.append((cmd, kwargs))
        self.returncode = None

    def wait(self, timeout=None):
        raise AssertionError("the status path must never wait on decoration")

    def communicate(self, *args, **kwargs):
        raise AssertionError("the status path must never wait on decoration")


class TestDecorateSessionsAsync:
    """The status-path variant: `up --json` (the host side of `magent attach`)
    must never wait on a cosmetic status bar. The synchronous fan-out runs each
    session's commands under a 3s-timeout `subprocess.run`, so a busy host paid
    ~15s per session before printing any JSON -- past the attach client's 30s
    timeout, which then retried with a 120s one.
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch, tmp_path):
        # Never touch the real ~/.magent/state/decor.stamp from a unit test.
        monkeypatch.setattr(psmux, "DECOR_STAMP", tmp_path / "decor.stamp")
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "code_on_path", lambda: True)
        _SpawnRecorder.spawned = []
        monkeypatch.setattr(subprocess, "Popen", _SpawnRecorder)

    def test_fires_every_argv_for_every_session(self):
        assert psmux.decorate_sessions_async(["api", "web"]) == ["api", "web"]
        cmds = [cmd for cmd, _ in _SpawnRecorder.spawned]
        assert len(cmds) == 2 * len(psmux.decoration_argv("api", "psmux", True))
        assert ["psmux", "-L", "api", "bind", "-n", "F1", "detach-client"] in cmds
        assert ["psmux", "-L", "web", "bind", "-n", "F1", "detach-client"] in cmds

    def test_never_waits_and_detaches_every_stdio_handle(self):
        # A wait here is the whole bug; DEVNULL on all three keeps a decoration
        # from writing into the JSON the caller is about to print, or from
        # blocking on a pipe nobody drains.
        psmux.decorate_sessions_async(["api"])
        assert _SpawnRecorder.spawned
        for _cmd, kwargs in _SpawnRecorder.spawned:
            assert kwargs["stdin"] is subprocess.DEVNULL
            assert kwargs["stdout"] is subprocess.DEVNULL
            assert kwargs["stderr"] is subprocess.DEVNULL
        # _SpawnRecorder.wait() raises, so a wait anywhere above would have failed.

    def test_never_runs_the_blocking_subprocess_run(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("the status path must not block on subprocess.run")
            ),
        )
        psmux.decorate_sessions_async(["api"])

    def test_a_second_call_inside_the_ttl_fires_nothing(self):
        psmux.decorate_sessions_async(["api"])
        fired = len(_SpawnRecorder.spawned)
        assert fired > 0
        # attach polls `up --json` up to ~20 times per bring-up; without the
        # throttle each poll would spawn another full wave.
        assert psmux.decorate_sessions_async(["api"]) == []
        assert len(_SpawnRecorder.spawned) == fired

    def test_a_stamp_a_hair_in_the_future_is_still_fresh(self):
        # Not a hypothetical: this test's sibling above used to flake on
        # windows-latest/py3.10+3.11 with `assert ['api'] == []` because the
        # throttle read its own fresh stamp as future-dated. The stamp's age is
        # a difference between two readings of the same wall clock (`time.time()`
        # vs a filesystem mtime), and before CPython 3.13 -- where Windows'
        # `time.time()` was GetSystemTimeAsFileTime, 15.625ms granular -- both
        # reads land in the SAME tick and the answer is decided by float
        # rounding: `os.stat` builds st_mtime as `sec + 1e-9*nsec`, `time.time()`
        # divides an integer nanosecond count, and the two disagree by one ULP.
        # Measured on this box under 3.10: 10.2% of 3000 create-then-read cycles
        # came out at -2.384185791015625e-07s. Under 3.13 (precise clock): 0%.
        psmux.decorate_sessions_async(["api"])
        fired = len(_SpawnRecorder.spawned)
        ahead = time.time() + psmux._STAMP_FUTURE_SLOP_S / 2
        os.utime(psmux.DECOR_STAMP, (ahead, ahead))
        assert psmux.decorate_sessions_async(["api"]) == []
        assert len(_SpawnRecorder.spawned) == fired

    def test_a_stale_stamp_fires_again(self, monkeypatch):
        psmux.decorate_sessions_async(["api"])
        fired = len(_SpawnRecorder.spawned)
        stale = time.time() - (psmux.DECOR_TTL_S + 1)
        os.utime(psmux.DECOR_STAMP, (stale, stale))
        assert psmux.decorate_sessions_async(["api"]) == ["api"]
        assert len(_SpawnRecorder.spawned) > fired

    def test_the_first_call_stamps(self):
        assert not psmux.DECOR_STAMP.exists()
        psmux.decorate_sessions_async(["api"])
        assert psmux.DECOR_STAMP.is_file()

    def test_a_future_dated_stamp_is_not_treated_as_fresh(self, monkeypatch):
        psmux.decorate_sessions_async(["api"])
        ahead = time.time() + 10 * psmux.DECOR_TTL_S
        os.utime(psmux.DECOR_STAMP, (ahead, ahead))
        # A bad clock must not be able to switch decoration off indefinitely.
        # "Ahead" here has to stay well past `_STAMP_FUTURE_SLOP_S` -- inside
        # that slop a future date is measurement noise, not a bad clock.
        assert psmux.decorate_sessions_async(["api"]) == ["api"]

    def test_an_unstampable_home_still_decorates(self, monkeypatch):
        # Read-only home: the throttle degrades to "always fire", never to an
        # error out of a status query.
        def _boom(*a, **k):
            raise OSError("read-only")

        monkeypatch.setattr(psmux.Path, "mkdir", _boom)
        assert psmux.decorate_sessions_async(["api"]) == ["api"]

    def test_a_spawn_failure_is_swallowed_and_the_rest_continue(self, monkeypatch):
        seen: list[str] = []

        def _picky(cmd, **kwargs):
            if cmd[2] == "api":
                raise OSError("cannot spawn")
            seen.append(cmd[2])
            return _SpawnRecorder(cmd, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", _picky)
        assert psmux.decorate_sessions_async(["api", "web"]) == ["web"]
        assert set(seen) == {"web"}

    def test_probes_for_code_exactly_once_for_the_batch(self, monkeypatch):
        probes: list[int] = []
        monkeypatch.setattr(psmux, "code_on_path", lambda: (probes.append(1), True)[1])
        psmux.decorate_sessions_async(["api", "web", "docs"])
        assert len(probes) == 1

    def test_an_explicit_hint_skips_the_probe(self, monkeypatch):
        def _boom():
            raise AssertionError("must not probe when the caller already knows")

        monkeypatch.setattr(psmux, "code_on_path", _boom)
        psmux.decorate_sessions_async(["api"], code_hint=False)
        cmds = [cmd for cmd, _ in _SpawnRecorder.spawned]
        assert ["psmux", "-L", "api", "unbind-key", "-n", "F2"] in cmds

    def test_no_binary_or_no_names_is_a_noop(self, monkeypatch):
        assert psmux.decorate_sessions_async([]) == []
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.decorate_sessions_async(["api"]) == []
        assert _SpawnRecorder.spawned == []
        # ...and a no-op must not stamp: nothing was decorated.
        assert not psmux.DECOR_STAMP.exists()


class _LiveProbe:
    """Stand-in for one fanned-out `has-session` probe, logging when it is
    waited on so the spawn-then-wait ordering can be pinned. A ``None``
    returncode means "this probe never answers"."""

    def __init__(self, name: str, returncode: int | None, events: list[str]) -> None:
        self._name = name
        self._returncode = returncode
        self._events = events
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        self._events.append(f"wait:{self._name}")
        if self._returncode is None:
            raise subprocess.TimeoutExpired(cmd="psmux", timeout=timeout or 0)
        return self._returncode

    def kill(self) -> None:
        self.killed = True


def _fan_out(monkeypatch, results: dict[str, list[bool]]) -> list[str]:
    """Patch Popen so each `has-session` probe pops the next result for its
    session. Returns the spawn/wait event log."""
    events: list[str] = []

    def _fake_popen(cmd, **kwargs):
        name = cmd[2]
        events.append(f"spawn:{name}")
        return _LiveProbe(name, 0 if results[name].pop(0) else 1, events)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    return events


class TestLiveSessions:
    """The ONE liveness enumeration. These pins moved here from
    session_picker, which used to own the product's only retrying probe:
    `psmux_status` (and therefore `status` and `down`) ran the same fan-out
    with NO retry, so the picker and the shutdown could disagree about the same
    session at the same moment -- and the shutdown's direction of error was to
    silently skip a live one."""

    def test_retries_misses_once(self, monkeypatch):
        # First probe flaps b and c to False; the retry recovers b.
        _fan_out(monkeypatch, {"a": [True], "b": [False, True], "c": [False, False]})
        assert psmux.live_sessions(["a", "b", "c"], "psmux") == ["a", "b"]

    def test_config_order_preserved(self, monkeypatch):
        _fan_out(monkeypatch, {"z": [True], "m": [True], "a": [True]})
        assert psmux.live_sessions(["z", "m", "a"], "psmux") == ["z", "m", "a"]

    def test_no_retry_when_all_alive(self, monkeypatch):
        events = _fan_out(monkeypatch, {"a": [True], "b": [True]})
        psmux.live_sessions(["a", "b"], "psmux")
        assert [e for e in events if e.startswith("spawn:")] == ["spawn:a", "spawn:b"]

    def test_retries_zero_takes_the_first_answer(self, monkeypatch):
        # The bring-up creation verify's mode: it owns its own respawn cycle,
        # so a probe retry folded in here would only delay the respawn.
        _fan_out(monkeypatch, {"a": [False, True]})
        assert psmux.live_sessions(["a"], "psmux", retries=0) == []

    def test_a_timed_out_probe_is_not_live_and_is_killed(self, monkeypatch):
        procs: list[_LiveProbe] = []

        def _fake_popen(cmd, **kwargs):
            proc = _LiveProbe(cmd[2], None, [])
            procs.append(proc)
            return proc

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        assert psmux.live_sessions(["a"], "psmux", timeout=0.1, retries=0) == []
        assert [p.killed for p in procs] == [True]

    def test_every_probe_is_spawned_before_any_is_waited_on(self, monkeypatch):
        # The point of the fan-out: n concurrent psmux round-trips, not n
        # sequential ones (nor ceil(n/16) thread-pool batches).
        events = _fan_out(monkeypatch, {"a": [True], "b": [True], "c": [True]})
        psmux.live_sessions(["a", "b", "c"], "psmux")
        assert events == [
            "spawn:a",
            "spawn:b",
            "spawn:c",
            "wait:a",
            "wait:b",
            "wait:c",
        ]

    def test_probe_argv_is_a_per_session_has_session(self, monkeypatch):
        argvs: list[list[str]] = []

        def _fake_popen(cmd, **kwargs):
            argvs.append(cmd)
            return _LiveProbe(cmd[2], 0, [])

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        psmux.live_sessions(["a"], "psmux")
        # `-t a` is load-bearing, not decoration: a BARE has-session exits 0
        # against a socket with no server at all (psmux 3.3.6 answers from its
        # internal __warm__ spare), so this sweep listed every configured
        # session as live and the picker offered dead ones for attaching.
        assert argvs == [["psmux", "-L", "a", "has-session", "-t", "a"]]

    def test_probes_inherit_the_environment(self, monkeypatch):
        # A PROBE is not a session-creating command, and psmux's nested guard
        # only fires for `new-session` (measured against the real binary), so
        # this stays a plain inherited spawn; `-t` above is what makes the
        # answer truthful.
        envs: list[object] = []

        def _fake_popen(cmd, **kwargs):
            envs.append(kwargs.get("env"))
            return _LiveProbe(cmd[2], 0, [])

        monkeypatch.setenv("PSMUX_SESSION", "api")
        monkeypatch.setenv("TMUX", "/tmp/sock,1,0")
        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        psmux.live_sessions(["a"], "psmux")
        assert envs == [None]

    def test_an_unspawnable_probe_is_not_live_rather_than_raising(self, monkeypatch):
        def _boom(cmd, **kwargs):
            raise OSError("no fork today")

        monkeypatch.setattr(subprocess, "Popen", _boom)
        assert psmux.live_sessions(["a"], "psmux") == []

    def test_no_binary_or_no_names_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(
            subprocess, "Popen", lambda *a, **k: pytest.fail("must not probe")
        )
        assert psmux.live_sessions([], "psmux") == []
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.live_sessions(["a"]) == []


class TestPsmuxStatusLiveness:
    """`psmux_status` reads liveness through `live_sessions`, retry included --
    it used to run a private single-shot fan-out, which is how `status` could
    call a session stopped while the picker was attached to it."""

    def _cfgdir(self, tmp_path, names):
        projects = []
        for name in names:
            (tmp_path / name).mkdir()
            projects.append(ProjectConfig(path=str(tmp_path / name), tool="claude"))
        return _cfg(projects, tools={"claude": "claude"})

    def test_a_flapping_probe_is_retried_not_reported_down(self, monkeypatch, tmp_path):
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        _fan_out(monkeypatch, {"api": [True], "web": [False, True]})
        up, down, _all = psmux.psmux_status(self._cfgdir(tmp_path, ["api", "web"]))
        assert [u["name"] for u in up] == ["api", "web"]
        assert down == []

    def test_a_genuinely_dead_session_survives_the_retry(self, monkeypatch, tmp_path):
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        _fan_out(monkeypatch, {"api": [True], "web": [False, False]})
        up, down, _all = psmux.psmux_status(self._cfgdir(tmp_path, ["api", "web"]))
        assert [u["name"] for u in up] == ["api"]
        assert [d["name"] for d in down] == ["web"]


class _StopHarness:
    """Drives `stop_sessions` against a fake psmux: ``alive`` is the world, and
    ``stubborn`` names sessions that ignore their first kill (psmux 3.3.6 still
    exits 0 for those, which is why the answer comes from a re-probe)."""

    def __init__(self, monkeypatch, *, alive, stubborn=()):
        self.alive = set(alive)
        self.stubborn = set(stubborn)
        self.kills: list[str] = []
        self.probes: list[list[str]] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux.time, "sleep", lambda _s: None)
        monkeypatch.setattr(psmux, "kill_server", self._kill)
        monkeypatch.setattr(psmux, "live_sessions", self._live)

    def _kill(self, name, psmux=None):
        self.kills.append(name)
        if name in self.stubborn:
            self.stubborn.discard(name)
        else:
            self.alive.discard(name)
        return True

    def _live(self, names, psmux=None, **kwargs):
        self.probes.append(list(names))
        return [n for n in names if n in self.alive]


class TestStopSessions:
    """`down` reports the world, not the loop it ran.

    Live repro: `magent down --all` printed "Stopped 46 session(s)" while 11 of
    them were still alive and attachable, because `kill_servers` discarded
    every `kill_server` return value and answered with the full list of names
    it had tried."""

    def test_reports_only_sessions_it_proved_stopped(self, monkeypatch):
        _StopHarness(monkeypatch, alive={"api", "web"})
        assert psmux.stop_sessions(["api", "web"]) == (["api", "web"], [])

    def test_a_survivor_is_named_not_counted_as_stopped(self, monkeypatch):
        harness = _StopHarness(monkeypatch, alive={"api", "web"})
        monkeypatch.setattr(
            psmux,
            "kill_server",
            lambda name, psmux=None: (
                harness.kills.append(name),
                name != "web" and harness.alive.discard(name),
                True,
            )[-1],
        )
        assert psmux.stop_sessions(["api", "web"]) == (["api"], ["web"])

    def test_a_stubborn_session_gets_a_second_kill(self, monkeypatch):
        harness = _StopHarness(monkeypatch, alive={"api", "web"}, stubborn={"web"})
        assert psmux.stop_sessions(["api", "web"]) == (["api", "web"], [])
        assert harness.kills == ["api", "web", "web"]

    def test_a_session_that_was_never_running_is_not_claimed_as_stopped(
        self, monkeypatch
    ):
        _StopHarness(monkeypatch, alive={"api"})
        assert psmux.stop_sessions(["api", "ghost"]) == (["api"], [])

    def test_every_name_is_killed_even_ones_the_probe_called_dead(self, monkeypatch):
        # THE fix for the reported bug: a session the liveness probe missed
        # must still be killed. kill-server against a socket with no server is
        # a harmless no-op, so over-targeting costs nothing -- while skipping
        # whatever the probe missed leaves it running forever.
        harness = _StopHarness(monkeypatch, alive=set())
        psmux.stop_sessions(["api", "web"])
        assert sorted(harness.kills) == ["api", "web"]

    def test_no_binary_or_no_names_claims_nothing(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.stop_sessions(["api"]) == ([], [])
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        assert psmux.stop_sessions([]) == ([], [])

    def test_a_survivor_is_logged_as_an_error(self, monkeypatch, caplog):
        _StopHarness(monkeypatch, alive={"web"})
        monkeypatch.setattr(psmux, "kill_server", lambda name, psmux=None: True)
        with caplog.at_level(logging.ERROR, logger="magent.launch"):
            psmux.stop_sessions(["web"])
        assert "still running after two kill attempts" in caplog.text


class TestKillPrimitives:
    def test_kill_server_never_raises_out_of_a_hung_psmux(self, monkeypatch):
        def _boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="psmux", timeout=1)

        monkeypatch.setattr(subprocess, "run", _boom)
        assert psmux.kill_server("api", psmux="psmux") is False

    def test_kill_server_is_bounded(self, monkeypatch):
        seen: list[object] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _FakeCompleted(0, "")

        monkeypatch.setattr(subprocess, "run", _run)
        psmux.kill_server("api", psmux="psmux")
        # A wedged psmux server answers nothing at all; one stuck socket must
        # not hold a 46-session shutdown hostage.
        assert seen == [psmux._KILL_TIMEOUT_S]

    def test_kill_servers_attempts_every_name(self, monkeypatch):
        killed: list[str] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux, "kill_server", lambda n, psmux=None: (killed.append(n), True)[1]
        )
        assert psmux.kill_servers(["a", "b"]) == ["a", "b"]
        assert sorted(killed) == ["a", "b"]


class TestSendKeysIsBounded:
    """``send-keys`` was the one psmux call in this module with NO timeout, and
    the one an HTTP request handler ran inline. An Alt+V upload was measured
    answering 74 s after the press because of it -- by which time the listener
    had given up at 20 s and told the user the upload had failed."""

    def _timeouts(self, monkeypatch) -> list[object]:
        seen: list[object] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _FakeCompleted(0, "")

        monkeypatch.setattr(subprocess, "run", _run)
        return seen

    def test_it_asks_for_a_timeout_by_default(self, monkeypatch):
        seen = self._timeouts(monkeypatch)
        psmux.send_keys("api", "hello", psmux="psmux")
        assert seen == [psmux.SEND_KEYS_TIMEOUT_S]
        assert psmux.SEND_KEYS_TIMEOUT_S > 0

    def test_a_caller_with_its_own_budget_wins(self, monkeypatch):
        seen = self._timeouts(monkeypatch)
        psmux.send_keys("api", "hello", psmux="psmux", timeout=5.0)
        assert seen == [5.0]

    def test_a_hung_psmux_is_a_false_not_an_exception(self, monkeypatch, caplog):
        def _boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="psmux", timeout=1)

        monkeypatch.setattr(subprocess, "run", _boom)
        with caplog.at_level(logging.WARNING, logger="magent.launch"):
            assert psmux.send_keys("api", "hello", psmux="psmux") is False
        # Silence is how a paste vanishes without a trace; the give-up names
        # the project and the wait it cost.
        assert "send-keys" in caplog.text and "api" in caplog.text

    def test_an_unlaunchable_psmux_is_a_false_too(self, monkeypatch):
        def _boom(*a, **k):
            raise OSError("no such binary")

        monkeypatch.setattr(subprocess, "run", _boom)
        assert psmux.send_keys("api", "hello", psmux="psmux") is False


class TestProbeControlPlane:
    """The doctor-only responsiveness probe. Its whole job is to come back:
    the failure it looks for is a psmux that answers NOTHING, machine-wide,
    for as long as the box stays up (2026-08-18/19), so an unbounded or
    raising probe would reproduce the outage inside the tool meant to
    diagnose it."""

    def _run(self, monkeypatch, run):
        monkeypatch.setattr(subprocess, "run", run)
        return psmux.probe_control_plane(psmux="psmux")

    def test_an_answer_is_responsive_whatever_the_exit_code(self, monkeypatch):
        # "no server running on this socket" is rc != 0 and is a perfectly
        # healthy ANSWER -- the probe measures replies, not sessions.
        probe = self._run(monkeypatch, lambda cmd, **kw: _FakeCompleted(returncode=1))
        assert (probe.responsive, probe.timed_out) == (True, False)
        assert probe.elapsed_s >= 0.0

    def test_a_timeout_is_the_finding_not_an_exception(self, monkeypatch):
        def _hang(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

        probe = self._run(monkeypatch, _hang)
        assert (probe.responsive, probe.timed_out) == (False, True)

    def test_an_unlaunchable_binary_is_not_a_wedge(self, monkeypatch):
        # A psmux that will not start is a broken install, not a frozen fleet,
        # and the two repair hints could not be more different.
        def _boom(cmd, **kwargs):
            raise OSError("no such binary")

        probe = self._run(monkeypatch, _boom)
        assert (probe.responsive, probe.timed_out) == (False, False)

    def test_no_binary_at_all_answers_without_probing(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: pytest.fail("probed with no binary")
        )
        probe = psmux.probe_control_plane()
        assert (probe.responsive, probe.timed_out) == (False, False)

    def test_the_bound_is_handed_to_subprocess_and_is_short(self, monkeypatch):
        seen: list[object] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _FakeCompleted(returncode=0)

        self._run(monkeypatch, _run)
        assert seen == [psmux.CONTROL_PROBE_TIMEOUT_S]
        assert 0 < psmux.CONTROL_PROBE_TIMEOUT_S <= 10

    def test_it_never_captures_output(self, monkeypatch):
        """Measured, not stylistic: with ``capture_output=True`` the timeout is
        not a bound at all on Windows -- ``subprocess.run`` kills the direct
        child and then waits on the pipes, which a grandchild of a wedged psmux
        still holds. The first build of this probe answered a 5 s timeout in
        90 s for exactly that reason."""
        seen: list[dict] = []

        def _run(cmd, **kwargs):
            seen.append(kwargs)
            return _FakeCompleted(returncode=0)

        self._run(monkeypatch, _run)
        assert seen[0].get("capture_output") is None
        assert seen[0]["stdout"] is subprocess.DEVNULL
        assert seen[0]["stderr"] is subprocess.DEVNULL

    def test_it_probes_its_own_socket_and_enumerates_nothing(self, monkeypatch):
        """Not a fourth liveness sweep: no configured session is named, and
        the command cannot start a server on a project's socket."""
        seen: list[list[str]] = []

        def _run(cmd, **kwargs):
            seen.append(list(cmd))
            return _FakeCompleted(returncode=0)

        self._run(monkeypatch, _run)
        assert seen == [["psmux", "-L", psmux.CONTROL_PROBE_SOCKET, "list-sessions"]]
        assert "has-session" not in seen[0]
        assert "new-session" not in seen[0]


class TestEveryOneShotSpawnHidesItsConsole:
    """Every psmux control/probe spawn must carry ``creationflags=_SPAWN_FLAGS``.

    Why this is a contract and not hygiene: the fleet's supervised processes
    (``magent serve``, ``attention -d``, the hotkey listener) run with NO
    console (``launch.spawn_detached`` uses DETACHED_PROCESS|CREATE_NO_WINDOW),
    and on Windows a console-subsystem child of a console-less parent is given
    a brand-new console -- which Windows 11's default-terminal setting
    materializes as a real, empty Windows Terminal window. Observed live
    2026-08-31: one Alt+V press (three narration flashes + the paste
    ``send-keys`` + a discovery fan-out probing every configured session)
    opened dozens of empty terminals at once and froze the desktop. A single
    forgotten call site brings the storm back, so the AST is walked instead of
    trusting review to catch the fourteenth spawn.
    """

    def test_every_subprocess_call_in_psmux_carries_the_flags(self):
        offenders: list[int] = []
        tree = ast.parse(inspect.getsource(psmux))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr
                in ("run", "Popen", "call", "check_call", "check_output")
                and "creationflags" not in [k.arg for k in node.keywords]
            ):
                offenders.append(node.lineno)
        assert not offenders, (
            f"psmux.py spawns a subprocess without creationflags at line(s) "
            f"{offenders} -- from a console-less serve/daemon each such spawn "
            f"opens an empty terminal window on Windows"
        )

    def test_the_flags_hide_the_console_exactly_on_windows(self):
        """CREATE_NO_WINDOW on win32 (hand-defined -- the stdlib attribute only
        exists there), and exactly 0 elsewhere so POSIX Popen accepts it."""
        if sys.platform == "win32":
            assert psmux._SPAWN_FLAGS == subprocess.CREATE_NO_WINDOW
        else:
            assert psmux._SPAWN_FLAGS == 0


class TestANodeProjectIsNotALocalSession:
    """A project pinned to a pool node runs THERE; every local psmux path
    (bring-up, status, revive, the upload server's session list) skips it.
    Cloud projects are not pool projects and stay local (DECISION-15)."""

    def _config(self, tmp_path):
        for name in ("api", "web", "sky", "auto"):
            (tmp_path / name).mkdir()
        return MagentConfig(
            projects=[
                ProjectConfig(path=str(tmp_path / "api")),
                ProjectConfig(path=str(tmp_path / "web"), node="second"),
                ProjectConfig(path=str(tmp_path / "sky"), node="cloud"),
                ProjectConfig(path=str(tmp_path / "auto"), node="auto"),
            ]
        )

    def test_eligible_projects_skips_pinned_and_auto_node_projects(self, tmp_path):
        names = [p["name"] for p in psmux.eligible_projects(self._config(tmp_path))]
        assert names == ["api", "sky"]

    def test_config_sessions_skips_them_too(self, tmp_path):
        cfg = tmp_path / "magent.config.json"
        cfg.write_text(
            json.dumps(
                {
                    "projects": [
                        {"path": str(tmp_path / "api")},
                        {"path": str(tmp_path / "web"), "node": "second"},
                        {"path": str(tmp_path / "sky"), "node": "cloud"},
                        {"path": str(tmp_path / "auto"), "node": "auto"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert [s["name"] for s in psmux.config_sessions(str(cfg))] == ["api", "sky"]

    @pytest.mark.parametrize(
        ("node", "local"),
        [(None, True), ("cloud", True), ("auto", False), ("second", False)],
    )
    def test_the_typed_and_raw_paths_agree(self, tmp_path, node, local):
        """``eligible_projects`` (typed) and ``config_sessions`` (raw dict)
        spell the skip twice; ONE config file read both ways must list the
        same projects, or the upload server and `status` disagree."""
        from magent.config import SCHEMA_VERSION, load_config

        for name in ("api", "web"):
            (tmp_path / name).mkdir()
        web: dict[str, object] = {"path": str(tmp_path / "web")}
        if node is not None:
            web["node"] = node
        cfg = tmp_path / "magent.config.json"
        cfg.write_text(
            json.dumps(
                {
                    "version": SCHEMA_VERSION,
                    "settings": {"nodes": {"second": {"host": "box-second"}}},
                    "projects": [{"path": str(tmp_path / "api")}, web],
                }
            ),
            encoding="utf-8",
        )
        typed = [p["name"] for p in psmux.eligible_projects(load_config(str(cfg)))]
        raw = [s["name"] for s in psmux.config_sessions(str(cfg))]
        assert typed == raw
        assert typed == (["api", "web"] if local else ["api"])

    def test_the_node_skip_runs_before_the_first_wins_dedupe(self, tmp_path):
        """A node project listed FIRST must not claim the session id and hide
        the local project that shares it. ``load_config`` refuses that pair
        (config.py's session-name check); a config built in code skips it, and
        so does the raw path below."""
        for name in ("a", "b"):
            (tmp_path / name / "api").mkdir(parents=True)
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path=str(tmp_path / "a" / "api"), node="second"),
                ProjectConfig(path=str(tmp_path / "b" / "api")),
            ]
        )
        [entry] = psmux.eligible_projects(cfg)
        assert entry["path"] == str(tmp_path / "b" / "api")

    def test_the_raw_path_keeps_the_local_twin_of_a_node_project(self, tmp_path):
        # config_sessions skips validation, so the refused pair can reach it.
        for name in ("a", "b"):
            (tmp_path / name / "api").mkdir(parents=True)
        cfg = tmp_path / "magent.config.json"
        cfg.write_text(
            json.dumps(
                {
                    "projects": [
                        {"path": str(tmp_path / "a" / "api"), "node": "second"},
                        {"path": str(tmp_path / "b" / "api")},
                    ]
                }
            ),
            encoding="utf-8",
        )
        [entry] = psmux.config_sessions(str(cfg))
        assert entry["path"] == str(tmp_path / "b" / "api")

    def test_a_parsed_config_is_used_instead_of_the_file(self, tmp_path):
        raw: dict[str, object] = {
            "projects": [{"path": str(tmp_path / "api"), "group": "G"}]
        }

        [entry] = psmux.config_sessions(
            str(tmp_path / "does-not-exist.json"), detail=True, raw=raw
        )

        assert (entry["session"], entry["group"]) == ("api", "G")


class TestBoundedLivenessSweepDeadline:
    """A bounded ``live_sessions`` pass waits its fan-out out under ONE
    deadline: W wedged sockets cost one ``timeout``, not W. Driven against
    the real on-disk fake psmux, whose ``has-session`` is made to answer late,
    and measured on the wall clock -- a sequential wait would take 2x."""

    def test_two_wedged_sockets_cost_one_timeout(self, tmp_path):
        from tests.unit._fake_psmux import make_fake_psmux

        fake = make_fake_psmux(tmp_path, live=["a", "b"])
        fake.set_has_session_delay(6.0)
        started = time.monotonic()

        live = psmux.live_sessions(["a", "b"], psmux=fake.path, timeout=2.0, retries=0)

        took = time.monotonic() - started
        assert live == []
        assert took < 3.0, f"two timed-out probes took {took:.1f}s (one budget: 2s)"

    def test_the_default_pass_is_unbounded_and_sequential(self, tmp_path):
        # The status/down/picker surfaces keep waiting a slow server out.
        from tests.unit._fake_psmux import make_fake_psmux

        fake = make_fake_psmux(tmp_path, live=["a"])
        fake.set_has_session_delay(0.5)

        assert psmux.live_sessions(["a"], psmux=fake.path) == ["a"]


class TestADecorationCarriesItsNick:
    def test_no_nick_is_todays_brand_byte_for_byte(self):
        brand, length = psmux.status_left(None)
        argv = psmux.decoration_argv("api", "psmux", True)
        assert ["psmux", "-L", "api", "set", "-g", "status-left", brand] in argv
        assert ["psmux", "-L", "api", "set", "-g", "status-left-length", length] in argv
        # ...and the whole argv set is what it was before a nick existed.
        assert psmux.decoration_argv("api", "psmux", True, nick=None) == argv

    def test_the_cloud_nick_brands_at_cloud(self):
        brand, length = psmux.status_left("cloud")
        argv = psmux.decoration_argv("api", "psmux", True, nick="cloud")
        assert ["psmux", "-L", "api", "set", "-g", "status-left", brand] in argv
        assert ["psmux", "-L", "api", "set", "-g", "status-left-length", length] in argv
        assert brand != psmux.status_left(None)[0]

    def test_a_nick_changes_nothing_but_the_brand(self):
        plain = psmux.decoration_argv("api", "psmux", True)
        nicked = psmux.decoration_argv("api", "psmux", True, nick="cloud")
        differing = [p for p, n in zip(plain, nicked, strict=True) if p != n]
        assert len(plain) == len(nicked)
        assert {tuple(c[3:6]) for c in differing} == {
            ("set", "-g", "status-left"),
            ("set", "-g", "status-left-length"),
        }

    def test_decorate_session_hands_its_nick_to_the_argv(self, monkeypatch):
        ran: list[list[str]] = []
        monkeypatch.setattr(
            subprocess, "run", lambda cmd, **k: ran.append(cmd) or _FakeCompleted()
        )
        psmux.decorate_session("api", psmux="psmux", code_hint=True, nick="cloud")
        assert ran == psmux.decoration_argv("api", "psmux", True, nick="cloud")

    def test_decorate_sessions_hands_each_name_its_own_nick(self, monkeypatch):
        seen: dict[str, str | None] = {}
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux,
            "decorate_session",
            lambda n, psmux=None, code_hint=None, nick=None: seen.__setitem__(n, nick),
        )
        psmux.decorate_sessions(["api", "web"], code_hint=False, nicks={"api": "cloud"})
        assert seen == {"api": "cloud", "web": None}

    def test_the_async_variant_brands_the_nicked_session_only(self, monkeypatch):
        fired: list[list[str]] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "_decor_stamp_fresh", lambda: False)
        monkeypatch.setattr(psmux, "_touch_decor_stamp", lambda: None)
        monkeypatch.setattr(
            psmux.subprocess, "Popen", lambda cmd, **kw: fired.append(list(cmd))
        )
        psmux.decorate_sessions_async(
            ["api", "web"], code_hint=False, nicks={"api": "cloud"}
        )
        cloud_brand, _ = psmux.status_left("cloud")
        plain_brand, _ = psmux.status_left(None)
        assert ["psmux", "-L", "api", "set", "-g", "status-left", cloud_brand] in fired
        assert ["psmux", "-L", "web", "set", "-g", "status-left", plain_brand] in fired

    def test_the_async_variant_without_nicks_fires_todays_argvs(self, monkeypatch):
        fired: list[list[str]] = []
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "_decor_stamp_fresh", lambda: False)
        monkeypatch.setattr(psmux, "_touch_decor_stamp", lambda: None)
        monkeypatch.setattr(
            psmux.subprocess, "Popen", lambda cmd, **kw: fired.append(list(cmd))
        )
        psmux.decorate_sessions_async(["api"], code_hint=False)
        assert fired == psmux.decoration_argv("api", "psmux", False)


class TestAPaneThatMayRunOnlyOnceIsNeverRespawned:
    """``launch_verified``'s one respawn goes back through the full launch path,
    which types the pane's command again. For a cloud pane that is a second
    billed cloud session the CLI cannot list or stop, and the first attempt may
    already have typed it (a session that is missing now may have been wedged
    when probed, or died after the command landed). So a ``resend=False`` window
    is never respawned: it is reported down, with the reason, and the next
    ``magent up`` is the user's informed retry.
    """

    @pytest.fixture
    def slept(self, monkeypatch):
        out: list[float] = []
        monkeypatch.setattr("magent.psmux.time.sleep", out.append)
        return out

    def _verify(self, monkeypatch, windows, *, failures):
        from tests.conftest import FakePlatform

        fp = FakePlatform(supports_psmux=True, psmux_launch_failures=set(failures))
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux,
            "has_session",
            lambda name, psmux=None, timeout=None: name in fp.psmux_sessions,
        )
        return psmux.launch_verified(fp, windows), fp

    @staticmethod
    def _win(name, **kw):
        return psmux.PsmuxWindowOpts(
            window_name=name, cwd=f"/a/{name}", command="claude", **kw
        )

    def test_a_missing_never_resend_pane_is_not_respawned(self, monkeypatch, slept):
        failed, fp = self._verify(
            monkeypatch, [self._win("cl", resend=False)], failures=["cl"]
        )
        assert fp.psmux_launches == [["cl"]]
        assert list(failed) == ["cl"]

    def test_the_casualty_says_why_it_was_not_re_created(self, monkeypatch, slept):
        failed, _fp = self._verify(
            monkeypatch, [self._win("cl", resend=False)], failures=["cl"]
        )
        assert "at most once" in failed["cl"]
        assert "magent up" in failed["cl"]
        assert failed["cl"].isascii()

    def test_a_never_resend_pane_does_not_stop_its_neighbours_respawning(
        self, monkeypatch, slept
    ):
        failed, fp = self._verify(
            monkeypatch,
            [self._win("cl", resend=False), self._win("web")],
            failures=["cl", "web"],
        )
        assert fp.psmux_launches == [["cl", "web"], ["web"]]
        assert list(failed) == ["cl"]

    def test_a_live_never_resend_pane_is_not_a_casualty(self, monkeypatch, slept):
        failed, fp = self._verify(
            monkeypatch, [self._win("cl", resend=False)], failures=[]
        )
        assert failed == {}
        assert fp.psmux_launches == [["cl"]]

    def test_an_ordinary_window_is_respawned_exactly_as_before(
        self, monkeypatch, slept
    ):
        failed, fp = self._verify(monkeypatch, [self._win("web")], failures=["web"])
        assert fp.psmux_launches == [["web"], ["web"]]
        assert failed == {}
