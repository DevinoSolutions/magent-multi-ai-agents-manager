"""Unit tests for magent.launch.run_magent's no-monitors error path
(F-D2-003 / F-D2-001: there was previously no test_launch.py at all).

Cross-platform: FakePlatform (tests/conftest.py) stands in for a real
Platform, so this exercises launch.py's `-> int` return-code contract without
touching any OS-specific window/monitor API.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

from magent import launch
from magent.config import MagentConfig, ProjectConfig, Settings, WindowConfig
from magent.grid import MonitorRect, Rect, compute_grid
from magent.launch import (
    RunOpts,
    _dispatch_cli_agent_project,
    _dispatch_ide_project,
    _expand_base_dir,
    _get_session_ids,
    _launch_projects,
    _LaunchResult,
    _prepare_grid,
    _select_projects,
    _start_psmux_and_upload,
    _Target,
    _tile_targets,
    eligible_psmux_projects,
    hotkey_restart_reason,
    run_magent,
)
from magent.platform import PsmuxWindowOpts, TerminalNotFoundError
from tests.conftest import FakePlatform


@pytest.fixture(autouse=True)
def _no_real_psmux_probe(monkeypatch):
    """`_start_psmux_and_upload` now runs the same creation verify the attach
    path's `bring_up` does, and that verify shells out to the host's psmux
    binary. A unit test must not depend on whether the machine running it has
    psmux installed, so the binary reads as absent (the verify's documented
    no-op) unless a test opts back in -- TestGoPathCreationVerify does."""
    monkeypatch.setattr("magent.psmux.find_psmux", lambda: None)


class TestNoMonitors:
    def test_returns_2_and_logs_error(self, monkeypatch, caplog):
        # FakePlatform's list_monitors() needs only monitors=[] and a no-op
        # set_dpi_aware() -- the no-monitors guard returns before
        # snapshot_windows or anything else on Platform is touched.
        fp = FakePlatform(monitors=[])
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(projects=[])

        with caplog.at_level("ERROR", logger="magent.launch"):
            rc = run_magent(cfg, RunOpts())

        assert rc == 2
        assert "no monitors detected" in caplog.text
        assert fp.dpi_aware_calls == 1  # set_dpi_aware still runs before the check


@pytest.fixture
def fake_sleep(monkeypatch):
    """Patches the real time.sleep function object -- launch.py's per-window
    launch_delay_ms sleep and tiling.py's retry-loop sleeps both do a
    module-level `import time`, so they share sys.modules['time'] and this
    one patch intercepts both (same convention as tests/unit/test_tiling.py's
    fake_sleep). Records each sleep's duration."""
    calls: list[float] = []

    def _sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(time, "sleep", _sleep)
    return calls


class TestRunMagentCharacterization:
    """Whole-function behavior pins for run_magent (R4), written BEFORE
    the phase extraction so every later extraction step is judged against
    locked behavior. Each test drives run_magent directly (not through
    the CLI) and asserts on the fake_platform double's call record -- never
    on full-output equality (style/spacing may drift)."""

    def test_happy_local_cli_agent_launches_then_tiles(
        self, fake_platform, tmp_path, fake_sleep
    ):
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        assert len(fake_platform.launched_terminals) == 1
        assert fake_platform.launched_terminals[0].title == "magent:proj"
        assert len(fake_platform.moved) == 1
        assert fake_platform.moved[0][1] == Rect(x=0, y=0, w=960, h=1080)

    def test_dry_run_launches_and_moves_nothing(
        self, fake_platform, tmp_path, fake_sleep, capsys
    ):
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts(dry_run=True))

        assert rc == 0
        assert fake_platform.launched_terminals == []
        assert fake_platform.launched_vscode == []
        assert fake_platform.moved == []
        assert "DRY RUN" in capsys.readouterr().out

    def test_ide_project_launches_vscode(self, fake_platform, tmp_path, fake_sleep):
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="code")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        assert len(fake_platform.launched_vscode) == 1
        assert fake_platform.launched_vscode[0].command == "code"

    def test_psmux_path_collects_and_attaches(self, monkeypatch, tmp_path, fake_sleep):
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        assert len(fp.launched_psmux) == 1
        assert len(fp.attached_psmux) == 1
        assert fp.launched_terminals == []

    def test_a_space_named_project_keys_on_the_sanitized_name(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        # The psmux window's REAL title carries the sanitized session name
        # ("GitHub Advertisment" -> "GitHub-Advertisment"; spaces, dots and
        # colons become "-"), so the session, the attach title and the tiling
        # target must all share that one key. Before this pin the raw title
        # was the key: the already-running probe hunted a title no window
        # ever carries (respawning the project on every --go) and the tile
        # pass printed "x ... not found" for it.
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[
                ProjectConfig(
                    path=str(tmp_path), tool="claude", title="GitHub Advertisment"
                )
            ],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        assert [w.window_name for w in fp.launched_psmux] == ["GitHub-Advertisment"]
        assert fp.attached_psmux[0][:2] == (
            "GitHub-Advertisment",
            "magent:GitHub-Advertisment",
        )

    def test_a_space_named_project_with_its_window_open_is_not_respawned(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        # The dedupe half: a window titled with the sanitized name IS this
        # project's window, so nothing is launched -- and under a retile it
        # is found and moved, not reported missing.
        fp = FakePlatform(
            supports_psmux=True, windows={"magent:GitHub-Advertisment": 7}
        )
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[
                ProjectConfig(
                    path=str(tmp_path), tool="claude", title="GitHub Advertisment"
                )
            ],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts(retile_all=True))

        assert rc == 0
        assert fp.launched_psmux == []
        assert [h for h, _rect in fp.moved] == [7]

    def test_empty_group_returns_zero(
        self, fake_platform, tmp_path, fake_sleep, capsys
    ):
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts(group="nope"))

        assert rc == 0
        assert fake_platform.launched_terminals == []
        assert "No projects in group" in capsys.readouterr().err

    def test_retile_all_places_running_window(self, monkeypatch, tmp_path, fake_sleep):
        # Live windows carry magent:-grammar titles (possibly badged); resolution
        # goes through parse_title, so a badge must not break retiling.
        fp = FakePlatform(windows={"magent:[!] proj": 555})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts(retile_all=True))

        assert rc == 0
        assert fp.launched_terminals == []
        assert (555, Rect(x=0, y=0, w=960, h=1080)) in fp.moved

    def test_terminal_not_found_aborts_with_hint(
        self, monkeypatch, tmp_path, fake_sleep, capsys
    ):
        # TF-W-001: when launch_terminal raises TerminalNotFoundError (e.g. wt
        # not installed), run_magent aborts cleanly -- rc 2, the actionable
        # install hint on stderr, and no tiling -- never a raw traceback.
        fp = FakePlatform()

        def _boom(_opts):
            raise TerminalNotFoundError(
                "Windows Terminal (wt) not found -- install: "
                "winget install Microsoft.WindowsTerminal, then re-run."
            )

        monkeypatch.setattr(fp, "launch_terminal", _boom)
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 2
        err = capsys.readouterr().err
        assert "winget install Microsoft.WindowsTerminal" in err
        assert fp.moved == []  # aborted before the tiling phase


class TestTileTargets:
    """Direct unit test for the extracted tile phase (R4, Step 2)."""

    def test_moves_present_and_reports_missing(self, fake_sleep, capsys):
        fp = FakePlatform(windows={"present": 42})
        slots = compute_grid(
            [MonitorRect(x=0, y=0, w=1920, h=1080, is_primary=True, scale_factor=1.0)],
            2,
            1,
        )
        targets = [
            _Target(name="present", key="present", mode="exact", is_new=True),
            _Target(name="absent", key="absent", mode="exact", is_new=True),
        ]

        _tile_targets(fp, RunOpts(), slots, targets)

        assert len(fp.moved) == 1
        assert fp.moved[0] == (42, Rect(x=0, y=0, w=960, h=1080))
        assert "not found" in capsys.readouterr().out


class TestRetileVisibleWindows:
    """`--retile-all` (and menu option 2) tiles what is ON SCREEN right now.

    Two bugs this pins shut: a `magent attach` pane -- a real magent-owned
    window whose name is the REMOTE host's session name, so it is in no local
    project -- used never to be tiled at all; and a configured window the user
    had CLOSED was still enqueued, buying a poll deadline and a red "not
    found" line for a window that (nothing launches under a retile) could
    never appear.
    """

    def _cfg(self, tmp_path, *, prefix: bool = True, psmux: bool = False):
        return MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"},
                default_tool="claude",
                psmux=psmux,
                window_title_prefix=prefix,
            ),
        )

    def _retile(self, monkeypatch, fp, cfg, **over):
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        opts = RunOpts(retile_all=True, tile_only=True, **over)
        return run_magent(cfg, opts)

    def test_attach_window_absent_from_config_is_tiled(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        # "remote-host-api" is an attach pane: magent:-grammar title, no
        # matching project. Badged, to prove discovery goes through parse_title.
        fp = FakePlatform(
            windows={"magent:proj": 111, "magent:[!] remote-host-api": 222}
        )

        rc = self._retile(monkeypatch, fp, self._cfg(tmp_path))

        assert rc == 0
        assert sorted(h for h, _ in fp.moved) == [111, 222]

    def test_configured_but_closed_window_is_not_enqueued(
        self, monkeypatch, tmp_path, fake_sleep, capsys
    ):
        fp = FakePlatform(windows={})

        rc = self._retile(monkeypatch, fp, self._cfg(tmp_path))

        assert rc == 0
        assert fp.moved == []
        out = capsys.readouterr().out
        assert "not found" not in out
        # No placement enqueued => place_windows never polls its deadline.
        assert fake_sleep == []

    def test_retile_launches_nothing(self, monkeypatch, tmp_path, fake_sleep):
        # The hard requirement: a retile may move windows and nothing else,
        # even with psmux configured and every configured window closed.
        fp = FakePlatform(
            supports_psmux=True, windows={"magent:[+] remote-host-api": 222}
        )

        rc = self._retile(monkeypatch, fp, self._cfg(tmp_path, psmux=True))

        assert rc == 0
        assert fp.launched_terminals == []
        assert fp.launched_vscode == []
        assert fp.launched_psmux == []
        assert fp.attached_psmux == []
        assert [h for h, _ in fp.moved] == [222]

    def test_go_retile_all_still_launches_missing(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        # --go --retile-all keeps its combined meaning: launch what is missing,
        # then tile everything -- including the attach pane.
        fp = FakePlatform(windows={"magent:[!] remote-host-api": 222})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)

        rc = run_magent(self._cfg(tmp_path), RunOpts(retile_all=True, tile_only=False))

        assert rc == 0
        assert [t.title for t in fp.launched_terminals] == ["magent:proj"]
        assert 222 in [h for h, _ in fp.moved]

    def test_config_order_first_then_snapshot_order(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        # Deterministic slot assignment: configured targets keep config order,
        # discovered windows follow in snapshot order.
        fp = FakePlatform(
            monitors=[
                MonitorRect(x=0, y=0, w=1920, h=1080, is_primary=True, scale_factor=1.0)
            ],
            windows={"magent:extra-b": 2, "magent:proj": 1, "magent:extra-a": 3},
        )
        cfg = self._cfg(tmp_path)
        cfg.layout.columns, cfg.layout.rows = 3, 1

        rc = self._retile(monkeypatch, fp, cfg)

        assert rc == 0
        assert [h for h, _ in fp.moved] == [1, 2, 3]

    def test_prefix_off_discovers_nothing(self, monkeypatch, tmp_path, fake_sleep):
        # windowTitlePrefix off => titles are bare project names, so an
        # on-screen window cannot be told apart from any other app's. Only the
        # configured (exact-title) windows are tiled; nothing is guessed.
        fp = FakePlatform(windows={"proj": 111, "magent:remote-host-api": 222})

        rc = self._retile(monkeypatch, fp, self._cfg(tmp_path, prefix=False))

        assert rc == 0
        assert [h for h, _ in fp.moved] == [111]

    def test_dry_run_preview_matches_the_corrected_set(
        self, monkeypatch, tmp_path, fake_sleep, capsys
    ):
        fp = FakePlatform(windows={"magent:[x] remote-host-api": 222})

        rc = self._retile(monkeypatch, fp, self._cfg(tmp_path), dry_run=True)

        assert rc == 0
        out = capsys.readouterr().out
        assert "Tiling 1 window(s)" in out
        # Only the tiling preview is in scope here; the per-project launch log
        # above it still lists every configured project.
        preview = out.split("Tiling", 1)[1]
        assert "remote-host-api" in preview
        assert "proj" not in preview  # closed, so not previewed either
        assert fp.moved == []


class TestStartPsmuxAndUpload:
    """Direct unit tests for the extracted psmux+upload-server phase (R4,
    Step 3; renamed from the plan's _bring_up_psmux -- launch.py already has
    a public bring_up_psmux for the attach-path session creator). Takes the
    explicit-args form narrowed to _LaunchResult in Step 4."""

    def test_attaches_each_window(self):
        fp = FakePlatform(supports_psmux=True)
        windows = [
            PsmuxWindowOpts(window_name="a", cwd="/tmp/a", command="claude"),
            PsmuxWindowOpts(window_name="b", cwd="/tmp/b", command="claude"),
        ]
        colors = {"a": "#111111", "b": None}
        cfg = MagentConfig(projects=[])
        result = _LaunchResult(targets=[], psmux_windows=windows, psmux_colors=colors)

        _start_psmux_and_upload(fp, cfg, RunOpts(), result)

        assert fp.launched_psmux == windows
        assert len(fp.attached_psmux) == 2
        assert fp.attached_psmux[0] == ("a", "magent:a", "#111111", None)
        assert fp.attached_psmux[1] == ("b", "magent:b", None, None)

    def test_noop_on_dry_run(self):
        fp = FakePlatform(supports_psmux=True)
        windows = [PsmuxWindowOpts(window_name="a", cwd="/tmp/a", command="claude")]
        cfg = MagentConfig(projects=[])
        result = _LaunchResult(
            targets=[], psmux_windows=windows, psmux_colors={"a": None}
        )

        _start_psmux_and_upload(fp, cfg, RunOpts(dry_run=True), result)

        assert fp.launched_psmux == []
        assert fp.attached_psmux == []


class TestTheGoPathEnsuresTheServerRatherThanSpawningOne:
    """`--go` and the menu's "u" used to spawn `magent serve` on EVERY bring-up,
    with no look at the port first. Since the exclusive bind that second serve
    only dies with "port ... is already in use" (the upload.log warnings seen
    from strange pids on 2026-09-29); before it, it was a real second server.
    The phase now goes through the one probe-then-spawn seam every other
    spawner already uses."""

    def _run(self, monkeypatch, *, answering: bool) -> list[list[str]]:
        spawned: list[list[str]] = []
        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: answering)
        monkeypatch.setattr(launch, "spawn_detached", spawned.append)
        monkeypatch.setattr("magent.launch.tailnet.ip4", lambda: None)
        monkeypatch.setattr(
            "magent.launch.start_hotkey_listener", lambda *_a, **_k: None
        )
        cfg = MagentConfig(
            projects=[],
            settings=Settings(psmux=True, upload_server=True, upload_port=9911),
        )
        result = _LaunchResult(
            targets=[],
            psmux_windows=[
                PsmuxWindowOpts(window_name="a", cwd="/tmp/a", command="claude")
            ],
            psmux_colors={"a": None},
        )
        _start_psmux_and_upload(
            FakePlatform(supports_psmux=True),
            cfg,
            RunOpts(config_path="cfg.json"),
            result,
        )
        return spawned

    def test_a_server_already_answering_is_left_alone(self, monkeypatch, capsys):
        assert self._run(monkeypatch, answering=True) == []
        # The URL is still advertised: it names the server that IS running.
        assert "localhost:9911" in capsys.readouterr().out

    def test_a_dead_port_gets_the_argv_every_other_spawner_uses(self, monkeypatch):
        assert self._run(monkeypatch, answering=False) == [
            launch.upload_server_argv(9911, "cfg.json")
        ]


class TestGoPathCreationVerify:
    """The --go path reaches psmux through the same `launch_psmux_session` the
    attach path's `bring_up` does, so it shares the creation verify: a session
    that never came up is named in the log and respawned once. Without this,
    only `magent attach`/`up` would have proof a session exists."""

    def _run(self, monkeypatch, *, missing, plat=None):
        fp = plat or FakePlatform(
            supports_psmux=True, psmux_launch_failures=set(missing)
        )
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: "psmux")
        monkeypatch.setattr("magent.psmux.time.sleep", lambda _s: None)
        monkeypatch.setattr(
            "magent.psmux.has_session",
            lambda name, psmux=None, timeout=None: name in fp.psmux_sessions,
        )
        windows = [
            PsmuxWindowOpts(window_name=n, cwd=f"/tmp/{n}", command="claude")
            for n in ("a", "b")
        ]
        result = _LaunchResult(
            targets=[], psmux_windows=windows, psmux_colors={"a": None, "b": None}
        )
        _start_psmux_and_upload(fp, MagentConfig(projects=[]), RunOpts(), result)
        return fp

    def test_a_session_that_never_came_up_is_respawned(self, monkeypatch):
        fp = self._run(monkeypatch, missing=["a"])
        assert fp.psmux_launches == [["a", "b"], ["a"]]

    def test_a_healthy_go_launch_is_never_respawned(self, monkeypatch):
        fp = self._run(monkeypatch, missing=[])
        assert fp.psmux_launches == [["a", "b"]]

    def test_attach_still_covers_every_window(self, monkeypatch):
        # The verify is additive: the respawn must not change which windows
        # get attached, nor attach the recreated one twice.
        fp = self._run(monkeypatch, missing=["a"])
        assert [c[0] for c in fp.attached_psmux] == ["a", "b"]

    def test_session_zero_fails_loudly_instead_of_creating_a_ghost_fleet(
        self, monkeypatch, capsys
    ):
        # `--go` is a local, interactive command and never hands off, so a
        # Session-0 `--go` reaches the choke point and must come back as a
        # named failure. The reason has to be ON SCREEN: last time a user read
        # 40 failed names and had to find launch.log to learn that nothing was
        # even attempted.
        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "refuse")
        monkeypatch.setattr("magent.env._cached_env", None)
        plat = FakePlatform(supports_psmux=True, interactive_session=False)
        monkeypatch.setattr("magent.launch.get_platform", lambda: plat)

        fp = self._run(monkeypatch, missing=[], plat=plat)

        assert fp.psmux_launches == []
        out = capsys.readouterr().out
        assert "2 session(s) failed to come up" in out
        assert "refusing to start psmux sessions" in out

    def test_a_refused_session_is_named_with_its_reason_and_not_respawned(
        self, monkeypatch, capsys
    ):
        # The platform left `b` alone (its has-session never answered). The
        # verify finds it missing, but a respawn would only repeat the wait
        # that failed -- so it is reported, with the platform's reason, and
        # the Session-0 note line still follows the casualty list.
        why = "could not tell whether b is running (has-session gave no answer)"
        plat = FakePlatform(supports_psmux=True, psmux_launch_failures={"b"})
        original = plat.launch_psmux_session

        def _refusing(windows):
            original(windows)
            return {"b": why} if any(w.window_name == "b" for w in windows) else {}

        plat.launch_psmux_session = _refusing
        monkeypatch.setattr("magent.launch.session0_note", lambda: "S0-NOTE")

        fp = self._run(monkeypatch, missing=[], plat=plat)

        assert fp.psmux_launches == [["a", "b"]]
        out = capsys.readouterr().out
        assert "1 session(s) failed to come up: b" in out
        assert why in out
        assert "S0-NOTE" in out

    def test_the_casualty_block_is_byte_for_byte(self, monkeypatch, capsys):
        # Characterization: the whole block, in order -- a blank line, the
        # count and names with the local log hint, one dimmed line per KNOWN
        # reason (none for an empty one), then the Session-0 note.
        why = "could not tell whether b is running (has-session gave no answer)"
        plat = FakePlatform(supports_psmux=True)
        monkeypatch.setattr(
            "magent.psmux.launch_verified", lambda _p, _w: {"a": "", "b": why}
        )
        monkeypatch.setattr("magent.launch.session0_note", lambda: "S0-NOTE")

        self._run(monkeypatch, missing=[], plat=plat)

        out = capsys.readouterr().out
        assert out.startswith(
            "\n"
            "  x 2 session(s) failed to come up: a, b"
            " (see ~/.magent/logs/launch.log)\n"
            f"    {why}\n"
            "  S0-NOTE\n"
        ), out


class TestHotkeyRestartReason:
    """The keep-or-restart decision for an already-running Alt+V/F2 listener.

    Deliberately OS-agnostic: `magent.hotkey` raises ImportError off win32, so
    the decision lives in launch.py where every runner can exercise it.
    """

    CURRENT = "9.9.9-test"

    @pytest.fixture(autouse=True)
    def _pin_version(self, monkeypatch):
        monkeypatch.setattr("magent.__version__", self.CURRENT, raising=False)
        monkeypatch.setattr("magent.launch.installed_version", lambda: self.CURRENT)

    def _manifest(self, **over):
        base = {
            "version": self.CURRENT,
            "server_url": "http://127.0.0.1:8034",
            "ssh_host": None,
        }
        base.update(over)
        return base

    def test_matching_listener_is_kept(self):
        # Idempotence: attach re-runs the starter on every attach, so an
        # identical (version, server_url, ssh_host) must never churn the
        # listener -- a restart drops the keyboard hook for a moment.
        assert (
            hotkey_restart_reason(self._manifest(), "http://127.0.0.1:8034", None)
            is None
        )

    def test_missing_manifest_is_stale(self):
        # Every pre-3.6.0 listener wrote no manifest at all; it cannot be
        # vouched for, so it gets replaced.
        reason = hotkey_restart_reason(None, "http://127.0.0.1:8034", None)
        assert reason is not None
        assert "manifest" in reason

    def test_version_skew_restarts(self):
        # The pip-upgrade bug: the OLD process keeps running OLD code (no F2
        # handler at all in some versions) until someone hand-kills it.
        reason = hotkey_restart_reason(
            self._manifest(version="3.5.0"), "http://127.0.0.1:8034", None
        )
        assert reason is not None
        assert "version skew" in reason and "3.5.0" in reason

    def test_server_url_change_restarts(self):
        # A listener wired to loopback by a local launch cannot serve the host
        # tailnet URL `magent attach` wants.
        reason = hotkey_restart_reason(
            self._manifest(), "http://host.tailnet:8034", None
        )
        assert reason is not None
        assert "server_url" in reason

    def test_ssh_host_change_restarts(self):
        # Same bug, other direction: F2 must open the folder on the machine the
        # windows are actually attached to.
        reason = hotkey_restart_reason(
            self._manifest(), "http://127.0.0.1:8034", "mdssh"
        )
        assert reason is not None
        assert "ssh_host" in reason

    def test_ssh_host_dropped_restarts(self):
        reason = hotkey_restart_reason(
            self._manifest(ssh_host="mdssh"), "http://127.0.0.1:8034", None
        )
        assert reason is not None
        assert "ssh_host" in reason

    def test_unreadable_manifest_fields_are_stale(self):
        # listener_manifest() maps a corrupt/absent field to None, which must
        # not accidentally compare equal to a real target.
        reason = hotkey_restart_reason(
            {"version": None, "server_url": None, "ssh_host": None},
            "http://127.0.0.1:8034",
            None,
        )
        assert reason is not None


class TestSupervisedHotkeyTarget:
    """The supervisor must never RE-AIM a listener, only keep one alive.

    `magent attach` deliberately points the listener at a REMOTE host so F2
    opens projects over VS Code Remote-SSH. A serve-owned supervisor that
    re-applied its own loopback URL every interval would fight attach forever:
    each pass would see a "target change", kill the remote-wired listener and
    spawn a local one, and F2 would be permanently broken on remote fleets.
    Hence a separate entry point from ``start_hotkey_listener``, and hence this
    pin.
    """

    def test_a_live_listener_keeps_its_own_url_and_ssh_host(self):
        manifest = {
            "version": "9.9.9",
            "server_url": "http://deck:8034",
            "ssh_host": "demo@deck",
        }
        assert launch.supervised_hotkey_target(manifest, "http://127.0.0.1:8034") == (
            "http://deck:8034",
            "demo@deck",
        )

    def test_a_local_listener_keeps_its_null_ssh_host(self):
        manifest = {
            "version": "9.9.9",
            "server_url": "http://127.0.0.1:8034",
            "ssh_host": None,
        }
        assert launch.supervised_hotkey_target(manifest, "http://other:1") == (
            "http://127.0.0.1:8034",
            None,
        )

    def test_no_manifest_falls_back_to_the_supervisors_own_target(self):
        # A pre-3.6.0 listener; it is being restarted anyway ("no manifest" is
        # a restart reason), and the default is the only target we can claim.
        assert launch.supervised_hotkey_target(None, "http://127.0.0.1:8034") == (
            "http://127.0.0.1:8034",
            None,
        )

    def test_a_manifest_missing_its_url_falls_back_rather_than_aiming_at_none(self):
        manifest = {"version": "9.9.9", "server_url": None, "ssh_host": "demo@deck"}
        url, ssh_host = launch.supervised_hotkey_target(manifest, "http://fallback:1")
        assert url == "http://fallback:1"
        assert ssh_host == "demo@deck"


@pytest.mark.skipif(sys.platform != "win32", reason="hotkey is Windows-only")
class TestEnsureHotkeyListener:
    """The supervision entry point: idempotent, and target-preserving."""

    def _wire(self, monkeypatch, *, pid, manifest=None):
        calls: list[tuple[str, str | None]] = []
        monkeypatch.setattr("magent.hotkey.listener_pid", lambda: pid)
        monkeypatch.setattr("magent.hotkey.listener_manifest", lambda: manifest)
        monkeypatch.setattr(
            "magent.launch.start_hotkey_listener",
            lambda url, ssh_host=None, watch=None: (
                calls.append((url, ssh_host)) or 4242
            ),
        )
        return calls

    def test_no_listener_spawns_one_at_the_supervisors_url(self, monkeypatch):
        calls = self._wire(monkeypatch, pid=None)

        assert launch.ensure_hotkey_listener("http://127.0.0.1:8034") == 4242
        assert calls == [("http://127.0.0.1:8034", None)]

    def test_a_remote_wired_listener_is_re_checked_against_its_own_target(
        self, monkeypatch
    ):
        calls = self._wire(
            monkeypatch,
            pid=777,
            manifest={
                "version": "9.9.9",
                "server_url": "http://deck:8034",
                "ssh_host": "demo@deck",
            },
        )

        launch.ensure_hotkey_listener("http://127.0.0.1:8034")

        # NOT the supervisor's own loopback URL -- that would read as a target
        # change and kill the listener `magent attach` set up.
        assert calls == [("http://deck:8034", "demo@deck")]


def _filetime(epoch: float) -> int:
    """The FILETIME ``procs.filetime_to_epoch`` maps back to ``epoch``."""
    return int((epoch + 11_644_473_600) * 10_000_000)


class TestWedgedListenerReason:
    """The proof a live-pid listener is wedged, not merely quiet or recycled.

    Pure: every input is a plain value, so the whole decision runs on every OS.
    """

    NOW = 10_000.0
    STALE = NOW - launch.WEDGED_LISTENER_GRACE_S - 5  # last pulse, past the grace

    def _ident(self, *, image="python.exe", created_epoch=None):
        from magent.procs import ProcessIdentity

        born = self.STALE - 600 if created_epoch is None else created_epoch
        return ProcessIdentity(image=image, created=_filetime(born))

    def test_a_python_older_than_its_last_pulse_and_silent_past_the_grace_is_wedged(
        self,
    ):
        reason = launch.wedged_listener_reason(self.STALE, self.NOW, self._ident())
        assert reason is not None
        assert "heartbeat" in reason

    def test_a_pulse_inside_the_grace_is_not_a_wedge(self):
        fresh = self.NOW - launch.WEDGED_LISTENER_GRACE_S + 5
        assert launch.wedged_listener_reason(fresh, self.NOW, self._ident()) is None

    def test_no_heartbeat_file_is_never_a_wedge(self):
        # Missing is what `status` calls "off"/"crashed"; a listener that never
        # pulsed gives us nothing to compare its creation time against.
        assert launch.wedged_listener_reason(None, self.NOW, self._ident()) is None

    def test_an_unreadable_identity_is_never_a_wedge(self):
        assert launch.wedged_listener_reason(self.STALE, self.NOW, None) is None

    def test_a_reused_pid_is_never_a_wedge(self):
        # Created AFTER the last pulse: this pid is not the process that pulsed,
        # it is whatever inherited the number when the listener died.
        born_later = self.STALE + 30
        ident = self._ident(created_epoch=born_later)
        assert launch.wedged_listener_reason(self.STALE, self.NOW, ident) is None

    def test_a_pid_that_is_not_python_is_never_a_wedge(self):
        for image in ("notepad.exe", "claude.exe", "explorer"):
            ident = self._ident(image=image)
            assert launch.wedged_listener_reason(self.STALE, self.NOW, ident) is None, (
                image
            )

    def test_pythonw_and_a_capitalised_image_still_count_as_python(self):
        for image in ("pythonw.exe", "Python.EXE", "python3.13.exe"):
            ident = self._ident(image=image)
            assert launch.wedged_listener_reason(self.STALE, self.NOW, ident), image

    def test_the_grace_is_a_multiple_of_the_stale_threshold_not_a_bare_number(self):
        from magent.log import HEARTBEAT_INTERVAL, HEARTBEAT_MAX_AGE

        # Comfortably past what `status` already calls stale, and many missed
        # pulses -- a wedge verdict is a kill, so it must be slower than a label.
        assert launch.WEDGED_LISTENER_GRACE_S >= 2 * HEARTBEAT_MAX_AGE
        assert launch.WEDGED_LISTENER_GRACE_S >= 6 * HEARTBEAT_INTERVAL


class TestListenerWatch:
    def test_a_wedge_needs_the_same_pid_and_pulse_on_two_ticks(self):
        watch = launch.ListenerWatch()
        assert watch.confirm(501, 100.0) is False  # first sighting: just note it
        assert watch.confirm(501, 100.0) is True  # unchanged a tick later

    def test_a_pulse_in_between_resets_the_confirm(self):
        # A machine that slept: the heartbeat is old at the first tick, then the
        # listener wakes and pulses. That is a recovery, not a wedge.
        watch = launch.ListenerWatch()
        watch.confirm(501, 100.0)
        assert watch.confirm(501, 160.0) is False

    def test_a_different_pid_resets_the_confirm(self):
        watch = launch.ListenerWatch()
        watch.confirm(501, 100.0)
        assert watch.confirm(502, 100.0) is False

    def test_cooldown_bounds_replacements(self):
        watch = launch.ListenerWatch()
        assert watch.in_cooldown(1_000.0) is False  # nothing replaced yet
        watch.last_replaced = 1_000.0
        cd = launch.WEDGED_REPLACE_COOLDOWN_S
        assert watch.in_cooldown(1_000.0 + cd - 1) is True
        assert watch.in_cooldown(1_000.0 + cd) is False

    def test_the_cooldown_outlasts_the_time_a_fresh_wedge_takes_to_prove(self):
        # A listener that wedges the instant it is born still needs the grace
        # plus one confirm tick before it can be judged; the cooldown must be a
        # real bound on top of that, not a number the natural cadence already beats.
        from magent.upload_server import HOTKEY_SUPERVISE_INTERVAL_S

        proof_s = launch.WEDGED_LISTENER_GRACE_S + HOTKEY_SUPERVISE_INTERVAL_S
        assert 2 * proof_s <= launch.WEDGED_REPLACE_COOLDOWN_S


class TestRetireWedgedListener:
    """The verdict -> kill -> forget sequence, with every process seam faked.

    ``magent.hotkey`` raises ImportError off win32, so a stand-in module is
    dropped into ``sys.modules`` -- the sequence under test runs on every OS and
    no test ever creates, signals or hooks a real listener.
    """

    PID = 501
    NOW = 10_000.0
    MONO = 50_000.0
    STALE = NOW - launch.WEDGED_LISTENER_GRACE_S - 5

    @pytest.fixture
    def rig(self, monkeypatch):
        import types

        from magent.procs import ProcessIdentity

        r = types.SimpleNamespace(
            killed=[], forgotten=[], mtime=self.STALE, identity=None, kill_result=1234
        )
        r.identity = ProcessIdentity("python.exe", _filetime(self.STALE - 600))

        def _kill(pid, expected):
            r.killed.append((pid, expected))
            return r.kill_result

        fake_hotkey = types.ModuleType("magent.hotkey")
        fake_hotkey.forget_listener = lambda: r.forgotten.append(True)
        monkeypatch.setitem(sys.modules, "magent.hotkey", fake_hotkey)
        monkeypatch.setattr("magent.launch.heartbeat_mtime", lambda name: r.mtime)
        monkeypatch.setattr("magent.launch.process_identity", lambda pid: r.identity)
        monkeypatch.setattr("magent.launch.terminate_verified", _kill)
        return r

    def _retire(self, watch, now=None, mono=None):
        return launch.retire_wedged_listener(
            self.PID,
            watch,
            now=self.NOW if now is None else now,
            mono=self.MONO if mono is None else mono,
        )

    def test_first_sighting_kills_nothing(self, rig):
        assert self._retire(launch.ListenerWatch()) is False
        assert rig.killed == [] and rig.forgotten == []

    def test_second_sighting_ends_the_verified_process_and_forgets_it(self, rig):
        watch = launch.ListenerWatch()
        self._retire(watch)

        assert self._retire(watch) is True

        assert rig.killed == [(self.PID, rig.identity)]  # the identity we proved
        assert rig.forgotten == [True]
        assert watch.last_replaced == self.MONO

    def test_a_healthy_listener_is_left_alone_and_the_confirm_resets(self, rig):
        watch = launch.ListenerWatch()
        self._retire(watch)
        rig.mtime = self.NOW - 3  # it pulsed

        assert self._retire(watch) is False
        assert watch.suspect is None
        rig.mtime = self.STALE  # and wedged again later: back to a first sighting
        assert self._retire(watch) is False
        assert rig.killed == []

    def test_a_reused_pid_is_not_killed(self, rig):
        from magent.procs import ProcessIdentity

        rig.identity = ProcessIdentity("python.exe", _filetime(self.STALE + 40))
        watch = launch.ListenerWatch()
        self._retire(watch)
        assert self._retire(watch) is False
        assert rig.killed == [] and rig.forgotten == []

    def test_a_refused_kill_forgets_nothing_and_still_starts_the_cooldown(
        self, rig, caplog
    ):
        # terminate_verified returns None when the identity moved or the handle
        # was refused. Nothing died, so nothing may be forgotten (a second
        # listener spawned over a live one is the worse failure) -- and the
        # attempt still counts, or a permanently refused kill retries forever.
        rig.kill_result = None
        watch = launch.ListenerWatch()
        self._retire(watch)

        with caplog.at_level("WARNING", logger="magent.hotkey"):
            assert self._retire(watch) is False

        assert rig.forgotten == []
        assert watch.last_replaced == self.MONO
        assert "could not end" in caplog.text

    def test_the_cooldown_stops_a_kill_storm_and_logs_once(self, rig, caplog):
        watch = launch.ListenerWatch()
        self._retire(watch)
        self._retire(watch)  # replaced at MONO
        assert len(rig.killed) == 1

        soon = self.MONO + launch.WEDGED_REPLACE_COOLDOWN_S - 1
        with caplog.at_level("WARNING", logger="magent.hotkey"):
            for _ in range(4):  # the fresh listener wedged again, four ticks running
                self._retire(watch, mono=soon)
        assert len(rig.killed) == 1
        assert caplog.text.count("cooldown") == 1  # one line, not one per tick

        later = self.MONO + launch.WEDGED_REPLACE_COOLDOWN_S
        self._retire(watch, mono=later)
        assert len(rig.killed) == 2  # and it is bounded, not banned

    def test_the_replacement_is_logged_with_the_reason(self, rig, caplog):
        watch = launch.ListenerWatch()
        self._retire(watch)
        with caplog.at_level("WARNING", logger="magent.hotkey"):
            self._retire(watch)
        assert "replacing wedged listener pid=501" in caplog.text
        assert "heartbeat" in caplog.text

    def test_no_heartbeat_file_does_not_even_read_the_identity(self, rig, monkeypatch):
        rig.mtime = None

        def _boom(pid):
            raise AssertionError("identity read for a listener that is not suspect")

        monkeypatch.setattr("magent.launch.process_identity", _boom)
        assert self._retire(launch.ListenerWatch()) is False


@pytest.mark.skipif(sys.platform != "win32", reason="hotkey is Windows-only")
class TestEnsureReplacesAWedgedListener:
    """``ensure_hotkey_listener`` wires the retire step in without ever
    re-aiming: the replacement inherits the manifest's target."""

    REMOTE: ClassVar[dict[str, str]] = {
        "version": "9.9.9",
        "server_url": "http://deck:8034",
        "ssh_host": "demo@deck",
    }

    def _wire(self, monkeypatch, *, retire_result):
        state = {"manifest": dict(self.REMOTE), "spawns": []}
        monkeypatch.setattr("magent.hotkey.listener_pid", lambda: 777)
        monkeypatch.setattr(
            "magent.hotkey.listener_manifest", lambda: state["manifest"]
        )

        def _retire(pid, watch, **kw):
            state["manifest"] = None  # forgetting the listener clears its manifest
            return retire_result

        monkeypatch.setattr("magent.launch.retire_wedged_listener", _retire)
        monkeypatch.setattr(
            "magent.launch.start_hotkey_listener",
            lambda url, ssh_host=None, watch=None: (
                state["spawns"].append((url, ssh_host)) or 4242
            ),
        )
        return state

    def test_the_replacement_keeps_the_remote_target(self, monkeypatch):
        state = self._wire(monkeypatch, retire_result=True)

        pid = launch.ensure_hotkey_listener(
            "http://127.0.0.1:8034", watch=launch.ListenerWatch()
        )

        assert pid == 4242
        # Read BEFORE the kill cleared the manifest: not the supervisor's own
        # loopback URL, which would silently un-wire `magent attach`.
        assert state["spawns"] == [("http://deck:8034", "demo@deck")]

    def test_without_a_watch_nothing_is_ever_retired(self, monkeypatch):
        def _boom(*a, **k):
            raise AssertionError("retire_wedged_listener without a watch")

        state = self._wire(monkeypatch, retire_result=True)
        monkeypatch.setattr("magent.launch.retire_wedged_listener", _boom)

        launch.ensure_hotkey_listener("http://127.0.0.1:8034")

        assert state["spawns"] == [("http://deck:8034", "demo@deck")]


class TestLocalHotkeyListener:
    """A local launch starts the Alt+V / F2 listener itself. Before this, only
    `magent attach` did -- so locally the psmux status bar advertised "F2 code"
    with no live handler behind it."""

    @pytest.fixture(autouse=True)
    def _no_real_processes(self, monkeypatch):
        # The upload server would otherwise really be spawned, and tailnet.ip4
        # would really shell out to `tailscale`.
        monkeypatch.setattr("magent.launch.spawn_detached", lambda *a, **k: None)
        monkeypatch.setattr("magent.launch.tailnet.ip4", lambda: None)

    @pytest.fixture
    def spawned(self, monkeypatch):
        """Intercept the detached spawn: the real one needs a Windows-only
        hotkey import and would leave a keyboard hook running."""
        calls: list[tuple[str, str | None]] = []

        def _fake(server_url, ssh_host=None):
            calls.append((server_url, ssh_host))
            return 4242  # the child came up and wrote its pid

        monkeypatch.setattr("magent.launch.start_hotkey_listener", _fake)
        return calls

    def _run(self, fp, spawned, **opts):
        cfg = MagentConfig(
            projects=[],
            settings=Settings(psmux=True, upload_server=True, upload_port=9911),
        )
        result = _LaunchResult(
            targets=[],
            psmux_windows=[
                PsmuxWindowOpts(window_name="a", cwd="/tmp/a", command="claude")
            ],
            psmux_colors={"a": None},
        )
        _start_psmux_and_upload(fp, cfg, RunOpts(**opts), result)

    def test_starts_the_listener_pointed_at_loopback(self, spawned, capsys):
        fp = FakePlatform(supports_psmux=True, supports_hotkey=True)

        self._run(fp, spawned)

        # Loopback, never the tailnet IP: a local listener must not depend on
        # Tailscale being up to reach its own upload server.
        assert spawned == [("http://127.0.0.1:9911", None)]
        out = capsys.readouterr().out
        assert "hotkey listener" in out
        assert "Alt+V" in out and "F2" in out

    def test_skipped_when_the_platform_has_no_hotkey_support(self, spawned, capsys):
        fp = FakePlatform(supports_psmux=True, supports_hotkey=False)

        self._run(fp, spawned)

        assert spawned == []
        assert "hotkey listener" not in capsys.readouterr().out

    def test_skipped_without_an_upload_server(self, spawned, capsys):
        # F2 resolves its folder through the server's /api/sessions -- with no
        # server there is nothing for the listener to do.
        fp = FakePlatform(supports_psmux=True, supports_hotkey=True)
        cfg = MagentConfig(projects=[], settings=Settings(psmux=True))
        result = _LaunchResult(
            targets=[],
            psmux_windows=[
                PsmuxWindowOpts(window_name="a", cwd="/tmp/a", command="claude")
            ],
            psmux_colors={"a": None},
        )

        _start_psmux_and_upload(fp, cfg, RunOpts(), result)

        assert spawned == []
        assert "hotkey listener" not in capsys.readouterr().out

    def test_skipped_on_dry_run(self, spawned, capsys):
        fp = FakePlatform(supports_psmux=True, supports_hotkey=True)

        self._run(fp, spawned, dry_run=True)

        assert spawned == []
        assert "hotkey listener" not in capsys.readouterr().out

    def test_no_echo_when_the_listener_never_confirms(self, monkeypatch, capsys):
        # start_hotkey_listener returns None when the child never wrote a pid;
        # claiming it's up would be a lie.
        monkeypatch.setattr("magent.launch.start_hotkey_listener", lambda *a, **k: None)
        fp = FakePlatform(supports_psmux=True, supports_hotkey=True)

        self._run(fp, None)

        assert "hotkey listener" not in capsys.readouterr().out


class TestLaunchProjects:
    """Direct unit tests for the extracted per-project dispatch loop (R4,
    Step 4), which returns the typed _LaunchResult the downstream phases
    consume."""

    def test_builds_targets_and_psmux(self, tmp_path, fake_sleep):
        fp = FakePlatform(supports_psmux=True)
        projects = [ProjectConfig(path=str(tmp_path), tool="claude", title="proj")]
        cfg = MagentConfig(
            projects=projects,
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        result = _launch_projects(fp, cfg, RunOpts(), projects, None)

        assert result.targets == [
            _Target(name="proj", key="proj", mode="magent-name", is_new=True)
        ]
        assert len(result.psmux_windows) == 1
        assert result.psmux_windows[0].window_name == "proj"

    def test_ide_populates_targets(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        projects = [ProjectConfig(path=str(tmp_path), tool="code")]
        cfg = MagentConfig(
            projects=projects,
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        result = _launch_projects(fp, cfg, RunOpts(), projects, None)

        assert len(result.targets) == 1
        assert result.targets[0].mode == "contains"
        assert result.targets[0].is_new is True
        assert len(fp.launched_vscode) == 1


class TestTheRemoteSshWarningAsksTheClientRule:
    """The "ssh not on PATH" warning asks attach_client's rule, the one the
    remote panes dial through -- so Windows' own OpenSSH with nothing on PATH
    is not a missing client, and nothing found anywhere still warns."""

    def _launch(self):
        fp = FakePlatform()
        projects = [ProjectConfig(path="/srv/api", tool="claude", host="u@host")]
        cfg = MagentConfig(
            projects=projects,
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )
        _launch_projects(fp, cfg, RunOpts(), projects, None)

    def test_the_system_client_alone_is_not_a_missing_client(
        self, monkeypatch, capsys, fake_sleep
    ):
        from magent import attach_client

        monkeypatch.setattr(
            attach_client, "find_ssh", lambda: r"C:\Windows\System32\OpenSSH\ssh.exe"
        )
        monkeypatch.setattr("shutil.which", lambda _name: None)
        self._launch()
        assert "no ssh client found" not in capsys.readouterr().out

    def test_no_client_anywhere_still_warns(self, monkeypatch, capsys, fake_sleep):
        from magent import attach_client

        monkeypatch.setattr(attach_client, "find_ssh", lambda: None)
        monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
        self._launch()
        out = capsys.readouterr().out
        # The rule looks past PATH (Windows' own OpenSSH first).
        assert "Remote projects configured but no ssh client found." in out
        assert "PATH" not in out


class TestPrepareGrid:
    """Direct unit tests for the extracted grid phase (R4, Step 5)."""

    def test_returns_none_without_monitors(self, capsys):
        fp = FakePlatform(monitors=[])
        cfg = MagentConfig(projects=[])

        result = _prepare_grid(fp, cfg, RunOpts())

        assert result is None
        assert fp.dpi_aware_calls == 1
        # the no-monitors echo/log stays in the shell, not in this phase
        assert capsys.readouterr().out == ""

    def test_returns_slots(self, capsys):
        fp = FakePlatform()
        cfg = MagentConfig(projects=[])

        result = _prepare_grid(fp, cfg, RunOpts())

        assert result is not None
        assert len(result) > 0
        assert "screen(s)" in capsys.readouterr().out


class TestSelectProjects:
    """Direct unit tests for the extracted project-selection phase (R4, Step 6)."""

    def test_filters_group(self):
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path="/a", group="a"),
                ProjectConfig(path="/b", group="b"),
            ]
        )

        result = _select_projects(cfg, RunOpts(group="a"))

        assert result is not None
        assert [p.path for p in result] == ["/a"]

    def test_empty_group_returns_none(self, capsys):
        cfg = MagentConfig(projects=[ProjectConfig(path="/a", group="a")])

        result = _select_projects(cfg, RunOpts(group="nope"))

        assert result is None
        err = capsys.readouterr().err
        assert "No projects in group" in err
        assert "a" in err

    def test_only_narrows_to_the_checked_names(self):
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path="/alpha"),
                ProjectConfig(path="/beta"),
                ProjectConfig(path="/gamma", title="renamed"),
            ]
        )

        result = _select_projects(cfg, RunOpts(only=frozenset({"beta", "renamed"})))

        assert result is not None
        # Matched by the name every other surface shows: the title when there is
        # one, the path's leaf otherwise.
        assert [p.path for p in result] == ["/beta", "/gamma"]

    def test_only_applies_after_the_group_narrowing(self):
        # A name checked in another group cannot widen `-g` back out.
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path="/alpha", group="a"),
                ProjectConfig(path="/beta", group="b"),
            ]
        )

        result = _select_projects(
            cfg, RunOpts(group="a", only=frozenset({"alpha", "beta"}))
        )

        assert result is not None
        assert [p.path for p in result] == ["/alpha"]

    def test_only_none_is_every_enabled_project(self):
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path="/alpha"),
                ProjectConfig(path="/beta", enabled=False),
            ]
        )

        result = _select_projects(cfg, RunOpts(only=None))

        assert result is not None
        assert [p.path for p in result] == ["/alpha"]

    def test_only_matching_nothing_returns_none(self):
        cfg = MagentConfig(projects=[ProjectConfig(path="/alpha")])

        assert _select_projects(cfg, RunOpts(only=frozenset({"nope"}))) is None


class TestDispatchIdeProject:
    """Direct unit tests for the IDE-branch dispatch helper (R4, C7) split
    out of _launch_projects along the seam the loop already marked with
    `continue`. targets is a caller-owned accumulator appended to in place;
    the new_count delta is returned (ints can't be mutated via a parameter)."""

    def test_launches_and_returns_delta_one(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="code")
        cfg = MagentConfig(projects=[proj])
        targets: list[_Target] = []

        delta = _dispatch_ide_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "code",
            False,
            None,
            lambda key, mode: False,
            targets,
        )

        assert delta == 1
        assert len(targets) == 1
        assert targets[0].mode == "contains"
        assert targets[0].is_new is True
        assert len(fp.launched_vscode) == 1
        assert fp.launched_vscode[0].command == "code"

    def test_running_skips_launch_and_returns_delta_zero(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="code")
        cfg = MagentConfig(projects=[proj])
        targets: list[_Target] = []

        delta = _dispatch_ide_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "code",
            False,
            None,
            lambda key, mode: True,
            targets,
        )

        assert delta == 0
        assert len(targets) == 1
        assert targets[0].is_new is False
        assert fp.launched_vscode == []


class TestDispatchCliAgentProject:
    """Direct unit tests for the CLI-agent-branch dispatch helper (R4, C7).
    E4's capability sites (_get_session_ids/_wrap_happy/multi-window gate)
    live here verbatim. targets/psmux_windows/psmux_colors are caller-owned
    accumulators appended to in place; new_count is returned."""

    def test_launches_terminal_and_returns_delta(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj], settings=Settings(tools={"claude": "claude --continue"})
        )
        targets: list[_Target] = []
        psmux_windows: list[PsmuxWindowOpts] = []
        psmux_colors: dict[str, str | None] = {}

        delta = _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            targets,
            psmux_windows,
            psmux_colors,
        )

        assert delta == 1
        assert len(fp.launched_terminals) == 1
        assert fp.launched_terminals[0].title == "magent:proj"
        assert targets == [
            _Target(name="proj", key="proj", mode="magent-name", is_new=True)
        ]
        assert psmux_windows == []

    def test_psmux_collects_instead_of_launching(self, tmp_path, fake_sleep):
        fp = FakePlatform(supports_psmux=True)
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(tools={"claude": "claude --continue"}, psmux=True),
        )
        targets: list[_Target] = []
        psmux_windows: list[PsmuxWindowOpts] = []
        psmux_colors: dict[str, str | None] = {}

        delta = _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            True,
            lambda key, mode: False,
            targets,
            psmux_windows,
            psmux_colors,
        )

        assert delta == 1
        assert fp.launched_terminals == []
        assert len(psmux_windows) == 1
        assert psmux_windows[0].window_name == "proj"

    def test_unknown_tool_skips_and_returns_delta_zero(
        self, tmp_path, fake_sleep, capsys
    ):
        proj = ProjectConfig(path=str(tmp_path), tool="ghost-tool", title="proj")
        cfg = MagentConfig(
            projects=[proj], settings=Settings(tools={"claude": "claude --continue"})
        )
        targets: list[_Target] = []

        delta = _dispatch_cli_agent_project(
            FakePlatform(),
            cfg,
            RunOpts(),
            proj,
            "ghost-tool",
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            targets,
            [],
            {},
        )

        assert delta == 0
        assert targets == []
        assert "unknown tool" in capsys.readouterr().out


class TestWindowTitlePrefixDisabled:
    """windowTitlePrefix=false: produced titles are bare project names and the
    launcher tiles by exact-title match instead of the magent-name grammar
    (the launcher knows the exact title it set, so it needs no prefix to
    resolve the window)."""

    def test_bare_title_and_exact_tiling(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(
                tools={"claude": "claude --continue"}, window_title_prefix=False
            ),
        )
        targets: list[_Target] = []

        _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            targets,
            [],
            {},
        )

        # No magent: prefix on the launched terminal title.
        assert fp.launched_terminals[0].title == "proj"
        # Tiling target uses exact-title match on the bare name.
        assert targets == [_Target(name="proj", key="proj", mode="exact", is_new=True)]

    def test_running_check_uses_exact_mode(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(
                tools={"claude": "claude --continue"}, window_title_prefix=False
            ),
        )
        seen: list[tuple[str, str]] = []

        _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: (seen.append((key, mode)), False)[1],
            [],
            [],
            {},
        )

        # The already-running probe must query by exact bare title, not the
        # magent-name grammar (which would never match a bare-titled window).
        assert seen == [("proj", "exact")]


class TestGetSessionIdsNamesTheStore:
    """The multi-window resume scan asks the registry for ids; which STORE
    answers is the caller's to name. None -- what every unrouted project
    passes -- is the tool's own default store, i.e. today's answer."""

    def test_the_config_dir_reaches_the_registry_callable(self, monkeypatch):
        seen: list[object] = []

        def _ids(project_dir, count, config_dir=None):
            seen.append(config_dir)
            return ["sid-1"] + [None] * (count - 1)

        from magent.sessions import AGENT_TOOLS, AgentTool

        # launch.py holds its own reference to the registry -- patch THAT one.
        monkeypatch.setattr(
            "magent.launch.AGENT_TOOLS",
            dict(AGENT_TOOLS, mytool=AgentTool(session_ids=_ids)),
        )
        profile = Path("profiles") / "13"
        assert _get_session_ids("mytool", "/a/api", 2) == ["sid-1", None]
        assert _get_session_ids("mytool", "/a/api", 2, profile) == ["sid-1", None]
        assert seen == [None, profile]

    def test_a_tool_with_no_probe_still_answers_nothing(self):
        assert _get_session_ids("ghost", "/a/api", 3) == [None, None, None]


class TestFreshStartInANewProjectDirectory:
    """`claude --continue` resumes the CWD's most recent conversation. In a
    project directory that never hosted one -- one just added to magent, a
    fresh machine, a cleaned ~/.claude/projects -- there is nothing to
    continue: claude errors out, the pane is left at a dead shell, the agent
    never starts, and every revive re-runs the same failing command. The
    single-window path is where the configured command reaches such a
    directory verbatim (multi-window already routes through
    build_resume_command, which strips the flag when it has no session id)."""

    def _dispatch(self, monkeypatch, proj, cfg, *, has_session, is_remote=False):
        monkeypatch.setattr(
            "magent.sessions.claude.has_claude_session",
            lambda project_dir, config_dir=None: has_session,
        )
        fp = FakePlatform()
        _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            proj.tool or "claude",
            is_remote,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            [],
            [],
            {},
        )
        return fp.launched_terminals[0].command

    def _cfg(self, proj, **tools):
        return MagentConfig(
            projects=[proj],
            settings=Settings(tools=tools or {"claude": "claude --continue"}),
        )

    def test_no_prior_conversation_drops_the_continue_flag(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cmd = self._dispatch(monkeypatch, proj, self._cfg(proj), has_session=False)
        assert cmd == "claude"

    def test_a_prior_conversation_is_still_continued(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cmd = self._dispatch(monkeypatch, proj, self._cfg(proj), has_session=True)
        assert cmd == "claude --continue"

    def test_a_remote_project_is_never_decided_from_the_local_store(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        # The command runs on the far host: this machine's ~/.claude has no
        # bearing on whether that host has a conversation to continue.
        proj = ProjectConfig(
            path=str(tmp_path), tool="claude", title="proj", host="deck"
        )
        monkeypatch.setattr(
            "magent.sessions.claude.has_claude_session",
            lambda project_dir, config_dir=None: pytest.fail(
                "probed the local session store for a remote project"
            ),
        )
        fp = FakePlatform()
        _dispatch_cli_agent_project(
            fp,
            self._cfg(proj),
            RunOpts(),
            proj,
            "claude",
            True,
            None,
            self._cfg(proj).settings.tools,
            False,
            lambda key, mode: False,
            [],
            [],
            {},
        )
        assert fp.launched_terminals[0].command == "claude --continue"

    def test_an_explicit_per_window_command_is_never_rewritten(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        # windows[i].command is the user's literal command line. Even in a
        # directory with no conversation, magent runs exactly what it says.
        proj = ProjectConfig(
            path=str(tmp_path),
            tool="claude",
            title="proj",
            windows=[WindowConfig(command="claude --continue --verbose")],
        )
        cmd = self._dispatch(monkeypatch, proj, self._cfg(proj), has_session=False)
        assert cmd == "claude --continue --verbose"

    def test_a_per_window_tool_override_gets_the_same_treatment(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        # One window, overridden to a tool whose configured command carries
        # the flag: the override runs through the same probe as the base tool.
        proj = ProjectConfig(
            path=str(tmp_path),
            tool="codex",
            title="proj",
            windows=[WindowConfig(tool="claude")],
        )
        cfg = self._cfg(proj, codex="codex", claude="claude --continue")
        cmd = self._dispatch(monkeypatch, proj, cfg, has_session=False)
        assert cmd == "claude"

    def test_a_tool_with_no_resume_flag_is_untouched(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        proj = ProjectConfig(path=str(tmp_path), tool="codex", title="proj")
        cmd = self._dispatch(
            monkeypatch, proj, self._cfg(proj, codex="codex"), has_session=False
        )
        assert cmd == "codex"


class TestPerWindowToolOverride:
    """Regression pins for the per-window ``tool`` override (P3-06 follow-up).

    Bug: resumable session ids are discovered ONCE for the project's base
    tool, but a per-window override (``windows[i].tool``) was still handed
    ``session_ids[i]`` -- so a base-claude project whose window 2 overrides to
    codex launched it as ``codex resume <claude-uuid>``, a foreign session id.
    An override window must never borrow the base tool's session ids, and an
    override naming a tool absent from ``settings.tools`` must warn and fall
    back to the base tool entirely (not silently run base_cmd while logging
    the bogus name)."""

    def _dispatch(self, fp, cfg, proj, tool, monkeypatch, session_ids):
        # Fake session discovery: the base tool's ids, one per window.
        monkeypatch.setattr(
            "magent.launch._get_session_ids",
            lambda _tool, _dir, _count: list(session_ids),
        )
        targets: list[_Target] = []
        return _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            tool,
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            targets,
            [],
            {},
        )

    def test_override_window_does_not_reuse_base_tool_session_id(
        self, tmp_path, fake_sleep, monkeypatch
    ):
        fp = FakePlatform()
        proj = ProjectConfig(
            path=str(tmp_path),
            tool="claude",
            title="proj",
            windows=[WindowConfig(), WindowConfig(tool="codex")],
        )
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(
                tools={"claude": "claude --continue", "codex": "codex"},
                default_tool="claude",
            ),
        )

        self._dispatch(
            fp,
            cfg,
            proj,
            "claude",
            monkeypatch,
            session_ids=["claude-sid-AAA", "claude-sid-BBB"],
        )

        # Window 1 (base claude): resumed on its OWN discovered session id.
        assert fp.launched_terminals[0].command == "claude --resume claude-sid-AAA"
        # Window 2 (codex override): fresh codex form, and crucially NO claude
        # session id anywhere in it (the bug shipped `codex resume <claude-uuid>`).
        assert fp.launched_terminals[1].command == "codex"
        assert "claude-sid" not in fp.launched_terminals[1].command

    def test_unknown_override_tool_warns_and_falls_back_to_base(
        self, tmp_path, fake_sleep, monkeypatch, capsys
    ):
        fp = FakePlatform()
        proj = ProjectConfig(
            path=str(tmp_path),
            tool="claude",
            title="proj",
            windows=[WindowConfig(tool="nope"), WindowConfig()],
        )
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

        self._dispatch(fp, cfg, proj, "claude", monkeypatch, session_ids=[None, None])

        out = capsys.readouterr().out
        assert "WARN:" in out
        assert "unknown tool 'nope'" in out
        assert "windows[0]" in out
        assert "using 'claude'" in out
        # The window runs the base tool (claude), never the bogus 'nope'.
        assert fp.launched_terminals[0].command == "claude"
        assert "nope" not in fp.launched_terminals[0].command


class TestPsmuxWindowDedupe:
    """Regression pins for the duplicate-window bug: a user with windows open
    picked menu option 2 ("Re-tile all open windows") and got a second window
    per already-open psmux session.

    Cause: the psmux collection block ran BEFORE (and independently of) the
    `is_running` probe, and every collected window gets an `attach_psmux` --
    which is `wt -w new ... psmux attach`, a brand-new window with no dedupe of
    its own. `launch_psmux_session`'s `has-session` probe only dedupes
    SESSIONS. The non-psmux path was already gated on `not running`; these pin
    the psmux path to the same window-level rule (the attach path's v3.4.0
    dedupe, `tiling.window_open` in cli/attach.py, is the precedent)."""

    def test_open_window_is_not_collected_or_attached(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        fp = FakePlatform(supports_psmux=True, windows={"magent:proj": 555})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        # Nothing collected => _start_psmux_and_upload no-ops entirely: no
        # session create, no attach, so the live session is left untouched.
        assert fp.launched_psmux == []
        assert fp.attached_psmux == []
        assert fp.launched_terminals == []

    def test_closed_window_is_still_collected(self, monkeypatch, tmp_path, fake_sleep):
        # The other half of the three-way rule: window closed => collected, so
        # attach reopens a window (onto the live session when has-session
        # answers, onto a freshly created one when it doesn't).
        fp = FakePlatform(supports_psmux=True)
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[ProjectConfig(path=str(tmp_path), tool="claude", title="proj")],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts())

        assert rc == 0
        assert [w.window_name for w in fp.launched_psmux] == ["proj"]
        assert len(fp.attached_psmux) == 1

    def test_only_the_closed_window_of_a_mixed_fleet_is_collected(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        open_dir = tmp_path / "alpha"
        open_dir.mkdir()
        closed_dir = tmp_path / "beta"
        closed_dir.mkdir()
        fp = FakePlatform(supports_psmux=True, windows={"magent:alpha": 555})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path=str(open_dir), tool="claude", title="alpha"),
                ProjectConfig(path=str(closed_dir), tool="claude", title="beta"),
            ],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts(retile_all=True))

        assert rc == 0
        assert [w.window_name for w in fp.launched_psmux] == ["beta"]
        assert [a[0] for a in fp.attached_psmux] == ["beta"]
        # Both windows are still tiling targets -- retile_all places the open
        # one too; only the duplicate SPAWN is suppressed.
        assert (555, Rect(x=0, y=0, w=960, h=1080)) in fp.moved

    def test_dispatch_skips_collection_when_running(self, tmp_path, fake_sleep):
        fp = FakePlatform(supports_psmux=True)
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(tools={"claude": "claude --continue"}, psmux=True),
        )
        targets: list[_Target] = []
        psmux_windows: list[PsmuxWindowOpts] = []
        psmux_colors: dict[str, str | None] = {}

        delta = _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            True,
            lambda key, mode: True,
            targets,
            psmux_windows,
            psmux_colors,
        )

        assert delta == 0
        assert psmux_windows == []
        assert psmux_colors == {}
        assert fp.launched_terminals == []
        # The window is still a tiling target, flagged as already-open.
        assert targets == [
            _Target(name="proj", key="proj", mode="magent-name", is_new=False)
        ]


class TestTileOnly:
    """`RunOpts.tile_only`: build every tiling target but launch nothing.

    Menu option 2 and a bare `--retile-all` promise a re-tile; before this they
    ran the whole launch phase, so a window the user had just closed came back
    (terminal path) or was collected and attached (psmux path)."""

    def test_no_terminal_launched(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj], settings=Settings(tools={"claude": "claude --continue"})
        )
        targets: list[_Target] = []

        _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(retile_all=True, tile_only=True),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            False,
            lambda key, mode: False,
            targets,
            [],
            {},
        )

        assert fp.launched_terminals == []
        # The target is still built, so _tile_targets can place it if it IS
        # open; a closed window simply reports "not found".
        assert targets == [
            _Target(name="proj", key="proj", mode="magent-name", is_new=True)
        ]

    def test_no_psmux_collection(self, tmp_path, fake_sleep):
        fp = FakePlatform(supports_psmux=True)
        proj = ProjectConfig(path=str(tmp_path), tool="claude", title="proj")
        cfg = MagentConfig(
            projects=[proj],
            settings=Settings(tools={"claude": "claude --continue"}, psmux=True),
        )
        targets: list[_Target] = []
        psmux_windows: list[PsmuxWindowOpts] = []

        _dispatch_cli_agent_project(
            fp,
            cfg,
            RunOpts(retile_all=True, tile_only=True),
            proj,
            "claude",
            False,
            None,
            cfg.settings.tools,
            True,
            lambda key, mode: False,
            targets,
            psmux_windows,
            {},
        )

        assert psmux_windows == []
        assert len(targets) == 1

    def test_no_vscode_launched(self, tmp_path, fake_sleep):
        fp = FakePlatform()
        proj = ProjectConfig(path=str(tmp_path), tool="code")
        cfg = MagentConfig(projects=[proj])
        targets: list[_Target] = []

        delta = _dispatch_ide_project(
            fp,
            cfg,
            RunOpts(retile_all=True, tile_only=True),
            proj,
            "code",
            False,
            None,
            lambda key, mode: False,
            targets,
        )

        assert fp.launched_vscode == []
        assert delta == 1  # bookkeeping unchanged; only the spawn is skipped
        assert len(targets) == 1

    def test_run_magent_tiles_open_windows_and_launches_nothing(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        open_dir = tmp_path / "alpha"
        open_dir.mkdir()
        closed_dir = tmp_path / "beta"
        closed_dir.mkdir()
        fp = FakePlatform(supports_psmux=True, windows={"magent:alpha": 555})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = MagentConfig(
            projects=[
                ProjectConfig(path=str(open_dir), tool="claude", title="alpha"),
                ProjectConfig(path=str(closed_dir), tool="claude", title="beta"),
            ],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude", psmux=True
            ),
        )

        rc = run_magent(cfg, RunOpts(retile_all=True, tile_only=True))

        assert rc == 0
        assert fp.launched_terminals == []
        assert fp.launched_vscode == []
        assert fp.launched_psmux == []
        assert fp.attached_psmux == []
        # The open window still gets re-tiled; the closed one stays closed.
        assert fp.moved == [(555, Rect(x=0, y=0, w=960, h=1080))]


class TestBaseDirExpansion:
    """Characterization pin (P1-08), written before the _expand_base_dir
    extraction: a configured base_dir gets env vars expanded and forward
    slashes normalized to os.sep before project paths resolve against it."""

    def test_expand_base_dir_normalizes_env_and_separators(self, monkeypatch):
        monkeypatch.setenv("MD_TEST_BASE", "base")
        assert _expand_base_dir("$MD_TEST_BASE/x") == "base" + os.sep + "x"

    def test_expand_base_dir_expands_user(self):
        assert not _expand_base_dir("~/x").startswith("~")

    def test_eligible_psmux_projects_expands_base_dir(self, tmp_path, monkeypatch):
        proj_dir = tmp_path / "sub" / "proj"
        proj_dir.mkdir(parents=True)
        monkeypatch.setenv("MD_TEST_BASE", str(tmp_path))
        cfg = MagentConfig(
            projects=[ProjectConfig(path="proj")],
            base_dir="$MD_TEST_BASE/sub",
        )

        out = eligible_psmux_projects(cfg)

        assert len(out) == 1
        assert out[0]["resolved"] == str(proj_dir)


class TestUploadServerLiveness:
    """The probe + argv the upload-server watchdog is built out of.

    Both spawn sites (the bring-up ensure and the attention daemon's
    supervisor) share one argv builder on purpose: a revived server that
    differed from the one the launch path starts -- a different interpreter, a
    dropped --config, another port -- would be a second, subtly different
    product running under the same name.
    """

    def test_the_argv_carries_the_interpreter_config_and_port(self):
        argv = launch.upload_server_argv(8099, "C:/cfg/magent.config.json")

        assert argv == [
            sys.executable,
            "-m",
            "magent",
            "--config",
            "C:/cfg/magent.config.json",
            "serve",
            "-p",
            "8099",
        ]

    def test_no_config_path_means_the_child_resolves_its_own(self):
        assert "--config" not in launch.upload_server_argv(8099, None)

    def test_ensure_spawns_when_nothing_answers(self, monkeypatch):
        spawned: list[list[str]] = []
        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: False)
        monkeypatch.setattr(launch, "spawn_detached", spawned.append)

        assert launch.ensure_upload_server(8099, "cfg.json") is True
        assert spawned and spawned[0][-2:] == ["-p", "8099"]

    def test_ensure_is_a_no_op_when_the_port_answers(self, monkeypatch):
        spawned: list[list[str]] = []
        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: True)
        monkeypatch.setattr(launch, "spawn_detached", spawned.append)

        assert launch.ensure_upload_server(8099, "cfg.json") is False
        assert spawned == []


class TestUploadSupervisionSettings:
    """The two env knobs, read through the same degrade-to-default posture the
    hotkey supervisor uses: a detached daemon must never die of an environment
    variable it doesn't use."""

    def test_supervision_is_on_by_default(self, monkeypatch):
        # The PRODUCT default, read with the var genuinely absent -- the suite's
        # own isolation fixture pins it to "0" so no unit test can spawn a real
        # server, and that must not be mistaken for the shipped behaviour.
        monkeypatch.delenv("MAGENT_UPLOAD_SUPERVISOR", raising=False)
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.upload_supervision_enabled() is True

    def test_the_env_var_turns_it_off(self, monkeypatch):
        monkeypatch.setenv("MAGENT_UPLOAD_SUPERVISOR", "0")
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.upload_supervision_enabled() is False

    def test_the_default_cooldown_is_the_module_constant(self):
        assert launch.upload_respawn_cooldown_s() == launch.UPLOAD_RESPAWN_COOLDOWN_S

    def test_the_cooldown_is_configurable(self, monkeypatch):
        monkeypatch.setenv("MAGENT_UPLOAD_RESPAWN_COOLDOWN_S", "2.5")
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.upload_respawn_cooldown_s() == 2.5

    def test_a_negative_cooldown_clamps_to_zero(self, monkeypatch):
        monkeypatch.setenv("MAGENT_UPLOAD_RESPAWN_COOLDOWN_S", "-5")
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.upload_respawn_cooldown_s() == 0.0

    def test_a_broken_environment_degrades_to_supervising(self, monkeypatch):
        # An unknown MAGENT_* var makes the closed schema raise. Every other
        # consumer has already failed loudly at CLI entry by the time a daemon
        # is running, so the supervisor keeps supervising rather than dying.
        monkeypatch.setenv("MAGENT_NOT_A_REAL_SETTING", "1")
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.upload_supervision_enabled() is True
        assert launch.upload_respawn_cooldown_s() == launch.UPLOAD_RESPAWN_COOLDOWN_S


class _FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class TestUploadServerSupervisor:
    """The decision logic behind `attention -d`'s revive of a dead `serve`.

    Detection latency is the poll interval; the RESPAWN rate is bounded by the
    cooldown. That split is the whole design -- looking is free, spawning is
    not, and a serve that crashes on startup must not be hot-respawned.
    """

    def _wire(self, monkeypatch, *, alive: list[bool]) -> list[list[str]]:
        """`alive` is consumed one entry per tick (the port probe's answer)."""
        spawned: list[list[str]] = []
        answers = iter(alive)
        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: next(answers))
        monkeypatch.setattr(launch, "spawn_detached", spawned.append)
        return spawned

    def test_a_dead_port_is_respawned_on_the_configured_port(self, monkeypatch):
        spawned = self._wire(monkeypatch, alive=[False])
        sup = launch.UploadServerSupervisor(8099, "cfg.json", now=_FakeClock())

        assert sup.tick() is True
        assert spawned == [
            [
                sys.executable,
                "-m",
                "magent",
                "--config",
                "cfg.json",
                "serve",
                "-p",
                "8099",
            ]
        ]

    def test_a_live_port_is_left_alone(self, monkeypatch):
        spawned = self._wire(monkeypatch, alive=[True])
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        assert sup.tick() is False
        assert spawned == []

    def test_the_cooldown_suppresses_a_second_spawn(self, monkeypatch):
        spawned = self._wire(monkeypatch, alive=[False, False, False])
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=60.0, now=clock)

        assert sup.tick() is True
        clock.t += 1.0
        assert sup.tick() is False
        clock.t += 58.0  # still inside the 60s window
        assert sup.tick() is False
        assert len(spawned) == 1

    def test_it_tries_again_once_the_cooldown_expires(self, monkeypatch):
        spawned = self._wire(monkeypatch, alive=[False, False])
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=60.0, now=clock)

        assert sup.tick() is True
        clock.t += 60.0
        assert sup.tick() is True
        assert len(spawned) == 2

    class _Child:
        """What `spawn_detached` hands back: a poll-able child that records
        every attempt to end it (the supervisor must never make one)."""

        def __init__(self, returncode: int | None) -> None:
            self.returncode = returncode
            self.ended: list[str] = []

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            self.ended.append("kill")

        def terminate(self) -> None:
            self.ended.append("terminate")

        def send_signal(self, _sig: int) -> None:
            self.ended.append("send_signal")

    def _wire_children(self, monkeypatch, *, alive, returncodes):
        """Like `_wire`, but each spawn returns the next `_Child`."""
        children = [self._Child(rc) for rc in returncodes]
        pending = iter(children)
        spawned: list[list[str]] = []

        def spawn(args):
            spawned.append(args)
            return next(pending)

        answers = iter(alive)
        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: next(answers))
        monkeypatch.setattr(launch, "spawn_detached", spawn)
        return spawned, children

    def test_a_serve_still_starting_is_not_doubled_after_the_cooldown(
        self, monkeypatch
    ):
        # Measured on a loaded desktop: a serve took ~4.7s to bind, the 3s
        # cooldown expired first, and the second serve bound the SAME port
        # (SO_REUSEADDR on Windows) -- two live servers, one pid file. A child
        # that is alive inside the registration window is slow, not failed.
        # A spare child for the spawn that must NOT happen, so a regression
        # fails the assertion instead of exhausting the fake's iterator.
        spawned, children = self._wire_children(
            monkeypatch, alive=[False, False, False], returncodes=[None, None]
        )
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=3.0, now=clock)

        assert sup.tick() is True
        clock.t += 3.5
        assert sup.tick() is False
        clock.t += launch.REGISTRATION_TIMEOUT_S - 3.5 - 0.1
        assert sup.tick() is False
        assert len(spawned) == 1
        assert all(c.ended == [] for c in children)

    def test_past_the_registration_window_a_live_child_no_longer_blocks(
        self, monkeypatch
    ):
        # A child alive but still not answering after the whole window is a
        # wedge; the cooldown alone decides again, and the wedge is not ended.
        spawned, children = self._wire_children(
            monkeypatch, alive=[False, False], returncodes=[None, None]
        )
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=3.0, now=clock)

        assert sup.tick() is True
        clock.t += launch.REGISTRATION_TIMEOUT_S
        assert sup.tick() is True
        assert len(spawned) == 2
        assert children[0].ended == []

    def test_a_child_that_exited_is_respawned_once_the_cooldown_expires(
        self, monkeypatch
    ):
        # Any exit -- 0 included -- means nothing of ours is still starting, so
        # a crash-on-startup is retried at the cooldown rate, as before.
        spawned, children = self._wire_children(
            monkeypatch, alive=[False, False, False], returncodes=[0, 1]
        )
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=3.0, now=clock)

        assert sup.tick() is True
        clock.t += 1.0
        assert sup.tick() is False  # the cooldown still holds
        clock.t += 2.5
        assert sup.tick() is True
        assert len(spawned) == 2
        assert all(c.ended == [] for c in children)

    def test_a_spawn_that_raises_is_not_timed_against_the_previous_child(
        self, monkeypatch
    ):
        # _last_spawn is stamped before the spawn so a raising spawn still
        # paces; the previous child must not then stand in for the attempt
        # that failed and hold the next one for the whole window.
        alive_but_unbound = self._Child(None)
        calls: list[list[str]] = []

        def spawn(args):
            calls.append(args)
            if len(calls) == 1:
                return alive_but_unbound
            if len(calls) == 2:
                raise OSError("spawn failed")
            return self._Child(None)

        monkeypatch.setattr(launch, "_probe_upload_port", lambda _p: False)
        monkeypatch.setattr(launch, "spawn_detached", spawn)
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=3.0, now=clock)

        assert sup.tick() is True
        clock.t += launch.REGISTRATION_TIMEOUT_S  # the first child's window ends
        with pytest.raises(OSError):
            sup.tick()
        clock.t += 3.5  # past the cooldown of the attempt that raised
        assert sup.tick() is True
        assert len(calls) == 3
        assert alive_but_unbound.ended == []

    def test_a_healthy_tick_inside_the_cooldown_costs_nothing(self, monkeypatch):
        # The cooldown gate is reached only when the port is dead: a server that
        # came up is never probed for a pid or judged against a timer.
        spawned = self._wire(monkeypatch, alive=[False, True])
        clock = _FakeClock()
        sup = launch.UploadServerSupervisor(8099, cooldown_s=60.0, now=clock)

        sup.tick()
        clock.t += 1.0
        assert sup.tick() is False
        assert len(spawned) == 1

    def test_the_default_cooldown_comes_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("MAGENT_UPLOAD_RESPAWN_COOLDOWN_S", "3")
        monkeypatch.setattr("magent.env._cached_env", None)

        assert launch.UploadServerSupervisor(8099).cooldown_s == 3.0

    def test_the_warning_diagnoses_the_recorded_pid(self, monkeypatch, caplog):
        # The pid is diagnostic, never decisive: run_server writes its pid file
        # AFTER the bind, so the pid can't be the earlier signal, and a recycled
        # pid number would blind the watchdog forever. What it buys is a log
        # line that tells "the process is gone" (the observed failure) apart
        # from "it's alive but not answering" (a wedge).
        self._wire(monkeypatch, alive=[False])
        monkeypatch.setattr("magent.upload_server.server_pid", lambda _p: 4321)
        monkeypatch.setattr(launch, "pid_alive", lambda _p: False)
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        with caplog.at_level("WARNING", logger="magent.attention"):
            sup.tick()

        assert "recorded pid 4321 is gone" in caplog.text
        assert "8099" in caplog.text

    def test_a_wedged_server_is_still_reported_honestly(self, monkeypatch, caplog):
        self._wire(monkeypatch, alive=[False])
        monkeypatch.setattr("magent.upload_server.server_pid", lambda _p: 4321)
        monkeypatch.setattr(launch, "pid_alive", lambda _p: True)
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        with caplog.at_level("WARNING", logger="magent.attention"):
            sup.tick()

        assert "recorded pid 4321 is alive" in caplog.text

    def test_a_live_recorded_pid_never_stops_a_respawn(self, monkeypatch):
        # The pid file is read for the LOG LINE only. A live pid on record --
        # a wedged serve, or a number the OS handed out again after a restart --
        # must not stand in for a server that does not answer.
        spawned = self._wire(monkeypatch, alive=[False])
        monkeypatch.setattr("magent.upload_server.server_pid", lambda _p: 4321)
        monkeypatch.setattr(launch, "pid_alive", lambda _p: True)
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        assert sup.tick() is True
        assert len(spawned) == 1

    def test_an_answering_port_is_left_alone_with_no_pid_on_record(self, monkeypatch):
        spawned = self._wire(monkeypatch, alive=[True])
        monkeypatch.setattr("magent.upload_server.server_pid", lambda _p: None)
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        assert sup.tick() is False
        assert spawned == []

    def test_no_pid_file_says_so(self, monkeypatch, caplog):
        self._wire(monkeypatch, alive=[False])
        monkeypatch.setattr("magent.upload_server.server_pid", lambda _p: None)
        sup = launch.UploadServerSupervisor(8099, now=_FakeClock())

        with caplog.at_level("WARNING", logger="magent.attention"):
            sup.tick()

        assert "no pid file" in caplog.text


class TestTheSupervisedSkewRestartIsBounded:
    """serve's supervisor compares the listener's manifest version to what a
    respawn would actually run (the version on disk), and a skew it cannot clear
    is restarted a bounded number of times, with one warning naming the repair.
    The fake hotkey module stands in for the win32-only listener state; nothing
    here spawns a process."""

    URL = "http://127.0.0.1:8034"

    @pytest.fixture
    def world(self, monkeypatch):
        import types

        class World:
            pid: int | None = 501
            manifest_version = "1.0.0"
            disk = "2.0.0"
            respawns_as = "2.0.0"  # the version a respawned listener reports
            stops = 0
            spawns = 0
            now = 0.0

        w = World()
        fake = types.ModuleType("magent.hotkey")
        fake.listener_pid = lambda: w.pid
        fake.listener_manifest = lambda: {
            "version": w.manifest_version,
            "server_url": self.URL,
            "ssh_host": None,
        }

        def _stop():
            w.stops += 1
            w.pid = None
            return True

        def _spawn(args, **_k):
            w.spawns += 1
            w.pid = 600 + w.spawns
            w.manifest_version = w.respawns_as

        fake.stop_listener = _stop
        fake.forget_listener = lambda: None
        monkeypatch.setitem(sys.modules, "magent.hotkey", fake)
        monkeypatch.setattr("magent.launch.spawn_detached", _spawn)
        monkeypatch.setattr(
            "magent.launch.await_registration",
            lambda _child, read, not_pid=None: read(),
        )
        monkeypatch.setattr("magent.launch.installed_version", lambda: w.disk)
        monkeypatch.setattr("magent.__version__", "1.0.0", raising=False)
        plat = FakePlatform(interactive_session=True)
        monkeypatch.setattr("magent.launch.get_platform", lambda: plat)
        monkeypatch.setattr("magent.platform.get_platform", lambda: plat)
        monkeypatch.setattr(
            "magent.launch.time",
            types.SimpleNamespace(
                monotonic=lambda: w.now, time=time.time, sleep=lambda _s: None
            ),
        )
        return w

    def _tick(self, w, watch):
        launch.ensure_hotkey_listener(self.URL, watch=watch)
        w.now += 30.0

    def test_a_genuine_skew_restarts_once_and_then_settles(self, world):
        watch = launch.ListenerWatch()
        for _ in range(6):
            self._tick(world, watch)
        assert world.stops == 1 and world.spawns == 1
        assert world.manifest_version == "2.0.0"

    def test_an_old_serve_does_not_fight_a_new_listener(self, world, caplog):
        # serve imported 1.0.0; pip put 2.0.0 on disk and a new-code CLI started
        # a 2.0.0 listener. The in-memory version must not condemn it.
        world.manifest_version = "2.0.0"
        watch = launch.ListenerWatch()
        with caplog.at_level("INFO", logger="magent.hotkey"):
            for _ in range(20):
                self._tick(world, watch)
        assert world.stops == 0 and world.spawns == 0
        assert "version skew" not in caplog.text

    def test_a_skew_that_cannot_clear_is_bounded_with_one_warning(self, world, caplog):
        # Whatever respawns reports 1.5.0 while disk says 2.0.0: no restart can
        # ever clear it. The cooldown spaces the attempts, the cap ends them.
        world.respawns_as = "1.5.0"
        watch = launch.ListenerWatch()
        with caplog.at_level("INFO", logger="magent.hotkey"):
            for _ in range(200):  # ~100 minutes of 30s ticks
                self._tick(world, watch)
        assert world.stops == launch.SKEW_RESTART_MAX
        warnings = [r for r in caplog.records if "magent serve" in r.getMessage()]
        assert len(warnings) == 1
        assert "persists" in warnings[0].getMessage()

    def test_no_second_restart_inside_the_cooldown(self, world):
        world.respawns_as = "1.5.0"
        watch = launch.ListenerWatch()
        ticks = int(launch.SKEW_RESTART_COOLDOWN_S // 30) - 1
        for _ in range(ticks):
            self._tick(world, watch)
        assert world.stops == 1

    def test_a_target_change_is_not_rate_limited_by_the_skew_budget(self, world):
        watch = launch.ListenerWatch()
        watch.skew_restarts = launch.SKEW_RESTART_MAX  # budget spent
        world.manifest_version = "2.0.0"
        # a one-shot caller (no watch) asking for another target still restarts
        launch.start_hotkey_listener("http://other:8034", None)
        assert world.stops == 1


class TestTheDecorationWrappersForwardNicks:
    """The two thin wrappers carry a brand nick down as a KEYWORD only, and a
    caller with no nick gets exactly today's behaviour."""

    @pytest.mark.parametrize(
        "name", ["decorate_psmux_sessions", "decorate_psmux_sessions_async"]
    )
    def test_a_nick_map_reaches_the_psmux_fan_out(self, monkeypatch, name):
        seen: dict[str, object] = {}
        target = name.replace("_psmux", "")
        monkeypatch.setattr(
            f"magent.psmux.{target}",
            lambda names, code_hint=None, *, nicks=None: seen.update(
                names=names, code_hint=code_hint, nicks=nicks
            ),
        )
        getattr(launch, name)(["api", "web"], nicks={"api": "cloud"})
        assert seen == {
            "names": ["api", "web"],
            "code_hint": None,
            "nicks": {"api": "cloud"},
        }

    @pytest.mark.parametrize(
        "name", ["decorate_psmux_sessions", "decorate_psmux_sessions_async"]
    )
    def test_no_nick_map_is_none_all_the_way_down(self, monkeypatch, name):
        seen: dict[str, object] = {}
        target = name.replace("_psmux", "")
        monkeypatch.setattr(
            f"magent.psmux.{target}",
            lambda names, code_hint=None, *, nicks=None: seen.update(nicks=nicks),
        )
        getattr(launch, name)(["api"])
        assert seen == {"nicks": None}

    @pytest.mark.parametrize(
        "name", ["decorate_psmux_sessions", "decorate_psmux_sessions_async"]
    )
    def test_the_nick_map_is_keyword_only(self, name):
        with pytest.raises(TypeError):
            getattr(launch, name)(["api"], None, {"api": "cloud"})


class TestFillFreeSlot:
    """`RunOpts.fill_free_slot` -- the one-new-window placement `magent new`
    uses. It must land in a slot the existing magent windows do not hold and
    must never move one of them (a plain top-up tiles from slot 0 and would
    sit on top of the first window)."""

    def _cfg(self, tmp_path):
        for n in ("a", "b", "fresh"):
            (tmp_path / n).mkdir()
        return MagentConfig(
            projects=[
                ProjectConfig(path=str(tmp_path / n), tool="claude", title=n)
                for n in ("a", "b", "fresh")
            ],
            settings=Settings(
                tools={"claude": "claude --continue"}, default_tool="claude"
            ),
        )

    def test_new_window_skips_slots_held_by_open_windows(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        fp = FakePlatform(windows={"magent:a": 11, "magent:b": 12})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = self._cfg(tmp_path)
        cfg.layout.columns, cfg.layout.rows = 3, 1

        rc = run_magent(cfg, RunOpts(only=frozenset({"fresh"}), fill_free_slot=True))

        assert rc == 0
        assert [h for h, _ in fp.moved] == [fp._windows["magent:fresh"]]
        assert fp.moved[0][1] == Rect(x=1280, y=0, w=640, h=1080)

    def test_full_grid_places_nothing_and_says_so(
        self, monkeypatch, tmp_path, fake_sleep, capsys
    ):
        fp = FakePlatform(windows={"magent:a": 11, "magent:b": 12})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = self._cfg(tmp_path)  # default grid: 2 slots, both held

        rc = run_magent(cfg, RunOpts(only=frozenset({"fresh"}), fill_free_slot=True))

        assert rc == 0
        assert fp.moved == []
        assert "No free tile" in capsys.readouterr().out

    def test_without_the_flag_a_top_up_still_starts_at_slot_zero(
        self, monkeypatch, tmp_path, fake_sleep
    ):
        """The menu's own launch path is unchanged -- a documented sibling."""
        fp = FakePlatform(windows={"magent:a": 11, "magent:b": 12})
        monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
        cfg = self._cfg(tmp_path)
        cfg.layout.columns, cfg.layout.rows = 3, 1

        run_magent(cfg, RunOpts(only=frozenset({"fresh"})))

        assert fp.moved[0][1].x == 0
