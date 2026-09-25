"""Session-picker load hardening and first-paint cost: per-session cwds come
from config rather than a psmux probe per paint, direct-name attach resolves
from config (no sweep dependency), and a failed attach is surfaced + retried
instead of being wiped by the redraw.

The liveness sweep itself is no longer this module's -- it is
`psmux.live_sessions`, pinned by `test_psmux.py::TestLiveSessions`. The picker
owning the product's only retrying probe is exactly how `status`/`down` came to
disagree with it about which sessions exist.
"""

from __future__ import annotations

import dataclasses
import re
import sys
import time
from pathlib import Path

import pytest

from magent import agent_state, attention, nodes
from magent import psmux as psmux_mod
from magent.cli import picker, session_picker
from magent.config import NODE_LOCAL

# What a scripted driver hands back once its script has run out. Never `None`:
# `None` is a real answer to the picker ("Back"), so an exhausted script that
# answered `None` would end the picker quietly instead of failing the test.
_END = object()


@pytest.fixture(autouse=True)
def _snapshot_in_tmp(monkeypatch, tmp_path):
    """The node mirror, and with it the local session snapshot, lives in tmp.

    `tests/conftest.py::_isolate_magent_home` redirects `nodes.NODES_DIR`
    through its `_IMPORT_BOUND_PATHS` table, but only CONDITIONALLY: that whole
    layer is skipped for any test `_keeps_real_home` answers True for (a
    `real_home` marker, or a directory kept on the real home). This file must
    not lean on one entry in a table another module owns, under a condition
    another module decides, so it pins the directory itself: no test here can
    ever read a real snapshot."""
    monkeypatch.setattr(nodes, "NODES_DIR", tmp_path / "nodes")


class TestPickerSweepIsTheSharedSeam:
    def test_the_picker_sweeps_through_psmux_live_sessions(
        self, monkeypatch, tmp_config
    ):
        # A pin on the seam, not on the probe: whatever the shared enumeration
        # answers is what the picker lists, so the picker can never again be
        # the one surface that sees a session `down` will skip.
        seen: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod,
            "live_sessions",
            lambda names, psmux=None, **kw: (seen.append((list(names), psmux)), [])[1],
        )
        cfgpath = tmp_config({"projects": [{"path": "api"}, {"path": "web"}]})
        session_picker._run_sessions_picker(Path(cfgpath))
        assert seen == [(["api", "web"], "psmux")]


class TestSessionCwds:
    def test_config_paths_are_used_without_probing_psmux(self, monkeypatch):
        # The whole perf fix: at 40 sessions the pane_cwd sweep was ~3.4s of a
        # ~4.8s first paint, and only restated what config already knew.
        probed: list[str] = []

        def _fake_pane_cwd(name, psmux=None):
            probed.append(name)
            return "/probed"

        monkeypatch.setattr("magent.psmux.pane_cwd", _fake_pane_cwd)
        cwds = session_picker._session_cwds(
            "psmux", ["a", "b"], {"a": "/proj/a", "b": "/proj/b"}
        )
        assert cwds == {"a": "/proj/a", "b": "/proj/b"}
        assert probed == []

    def test_only_an_unresolved_session_falls_back_to_a_probe(self, monkeypatch):
        probed: list[str] = []

        def _fake_pane_cwd(name, psmux=None):
            probed.append(name)
            return "/live/b"

        monkeypatch.setattr("magent.psmux.pane_cwd", _fake_pane_cwd)
        cwds = session_picker._session_cwds(
            "psmux", ["a", "b"], {"a": "/proj/a", "b": ""}
        )
        assert cwds == {"a": "/proj/a", "b": "/live/b"}
        assert probed == ["b"]

    def test_session_missing_from_the_map_falls_back_too(self, monkeypatch):
        monkeypatch.setattr("magent.psmux.pane_cwd", lambda n, psmux=None: "/live")
        assert session_picker._session_cwds("psmux", ["ghost"], {}) == {
            "ghost": "/live"
        }


class TestThePickerLoopHandsItsConfigCwdsToEveryPaint:
    """`TestSessionCwds` pins `_session_cwds` alone; this pins the loop's call.

    Every other loop-driving test here fakes `_session_cwds`, so a loop that
    stopped passing its config-built `resolved` map (say, `{}`) would leave the
    file green while every paint probed psmux once per session again -- ~3.4s
    of first paint, and a real binary spawn against this machine's live fleet.
    """

    def test_a_paint_reads_the_config_paths_and_never_probes_psmux(
        self, monkeypatch, tmp_path, tmp_config
    ):
        for n in ("api", "web"):
            (tmp_path / n).mkdir()

        def _probe(name, psmux=None):
            pytest.fail(f"probed psmux for the cwd of {name!r}")

        painted_cwds: list[dict[str, str]] = []
        monkeypatch.setattr(psmux_mod, "pane_cwd", _probe)
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod, "live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: (
                painted_cwds.append(dict(cwds)),
                dict.fromkeys(cwds, ""),
            )[1],
        )
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(session_picker, "_read_choice", lambda rows, url, **kw: "q")
        cfg = tmp_config(
            {
                "baseDir": str(tmp_path),
                "projects": [{"path": "api"}, {"path": "web"}],
            }
        )

        session_picker._run_sessions_picker(Path(cfg))

        # `_session_cwds` stayed REAL: the cwds reached the paint from config.
        assert painted_cwds == [
            {"api": str(tmp_path / "api"), "web": str(tmp_path / "web")}
        ]


class TestSessionStatuses:
    def test_state_is_looked_up_by_the_config_resolved_path(self, monkeypatch):
        seen: list[str] = []

        def _fake_state_for(cwd, max_age=None):
            seen.append(cwd)
            return {"state": "done", "ts": time.time()}

        monkeypatch.setattr("magent.agent_state.state_for", _fake_state_for)
        statuses = session_picker._session_statuses({"api": "C:/proj/api"})
        assert seen == ["C:/proj/api"]
        assert "done" in statuses["api"]

    def test_empty_cwd_is_never_looked_up(self, monkeypatch):
        def _boom(cwd, max_age=None):
            raise AssertionError(f"state_for called with {cwd!r}")

        monkeypatch.setattr("magent.agent_state.state_for", _boom)
        assert session_picker._session_statuses({"api": ""}) == {"api": ""}


class TestPickerStalenessComesFromConfig:
    """`settings.attention.stalenessWorkingS` / `stalenessNeedsInputS` decide
    what the picker calls stale -- not `attention.STALENESS_S`.

    The picker used to import the module default outright, so a user who widened
    the window got it honored by the attention daemon, `watch` and `status`'s
    agents array, and silently ignored by `magent sessions` (and by `status`'s
    psmux-session table, which reads these same helpers). The window map now
    arrives as a plain argument, built once by
    `attention_cmd.staleness_from_config`.
    """

    def _working_record(self, monkeypatch, age_s: float) -> None:
        monkeypatch.setattr(
            "magent.agent_state.state_for",
            lambda cwd, max_age=None: {
                "state": agent_state.WORKING,
                "ts": time.time() - age_s,
            },
        )

    def test_a_configured_window_ages_a_working_record(self, monkeypatch):
        # 120s old: far younger than the 1800s module default, well past a 10s
        # configured window -- so which map is in force decides the answer.
        self._working_record(monkeypatch, 120.0)

        states = session_picker._session_states(
            {"api": "/proj/api"}, {agent_state.WORKING: 10.0}
        )

        assert states["api"][0] is None

    def test_no_staleness_argument_falls_back_to_the_module_default(self, monkeypatch):
        # Named behaviour, not an accident: `_session_states` stays callable
        # without a config, and then the shipped defaults apply -- never a crash
        # and never a blank state column.
        default = attention.STALENESS_S[agent_state.WORKING]

        self._working_record(monkeypatch, default / 2)
        assert (
            session_picker._session_states({"api": "/proj/api"})["api"][0]
            == agent_state.WORKING
        )

        self._working_record(monkeypatch, default + 60)
        assert session_picker._session_states({"api": "/proj/api"})["api"][0] is None

    def test_the_picker_paints_the_configured_window_not_the_default(
        self, monkeypatch, tmp_config
    ):
        # The pin that fails on the shipped code: a `staleness` parameter nobody
        # threads through is still the bug, so this drives the real picker loop
        # and reads the LABEL it drew.
        self._working_record(monkeypatch, 120.0)
        rows = self._paint(
            monkeypatch,
            tmp_config(
                {
                    "projects": [{"path": "api"}],
                    "settings": {"attention": {"stalenessWorkingS": 10}},
                }
            ),
        )

        assert [r.label for r in rows] == ["api", "Refresh (live sweep)", "Back"]
        assert rows[0].extra == ""

    def test_the_default_config_still_paints_a_live_working_session(
        self, monkeypatch, tmp_config
    ):
        # Control for the above: the same 120s-old record under an untouched
        # config keeps its "still going..." label, so the blank column there is
        # genuinely config-driven aging and not a broken lookup.
        self._working_record(monkeypatch, 120.0)
        rows = self._paint(monkeypatch, tmp_config({"projects": [{"path": "api"}]}))

        assert "still going" in rows[0].extra

    def _paint(self, monkeypatch, cfgpath: str) -> list[picker.PickerItem]:
        """Run one picker iteration and return the rows it painted."""
        painted: list[list[picker.PickerItem]] = []
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod, "live_sessions", lambda names, psmux=None, **kw: ["api"]
        )
        monkeypatch.setattr(
            session_picker, "_session_cwds", lambda *a: {"api": "/proj/api"}
        )
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(
            session_picker,
            "_read_choice",
            lambda rows, url, **kw: (painted.append(rows), "q")[1],
        )

        session_picker._run_sessions_picker(Path(cfgpath))

        assert len(painted) == 1
        return painted[0]


class TestAttachSession:
    @staticmethod
    def _rc_script(rcs):
        """Hand out `rcs` one per attach; one attach too many fails the test
        by name instead of escaping as a bare StopIteration."""
        seq = iter(rcs)

        def _next_rc():
            rc = next(seq, _END)
            if rc is _END:
                pytest.fail(f"attached past the {len(rcs)} scripted exit codes")
            return rc

        return _next_rc

    def _run(self, monkeypatch, rcs):
        next_rc = self._rc_script(rcs)
        calls: list[list[str]] = []
        monkeypatch.setattr(
            session_picker.subprocess,
            "call",
            lambda cmd: (calls.append(cmd), next_rc())[1],
        )
        monkeypatch.setattr(session_picker.time, "sleep", lambda s: None)
        resets: list[bool] = []
        session_picker._attach_session("psmux", "sess", lambda: resets.append(True))
        return calls, resets

    def test_success_attaches_once(self, monkeypatch, capsys):
        calls, resets = self._run(monkeypatch, [0])
        assert len(calls) == 1 and calls[0] == ["psmux", "-L", "sess", "attach"]
        assert resets == [True]
        assert "failed" not in capsys.readouterr().out

    def test_failure_is_surfaced_and_retried(self, monkeypatch, capsys):
        calls, resets = self._run(monkeypatch, [1, 0])
        assert len(calls) == 2
        assert len(resets) == 2
        assert "retrying" in capsys.readouterr().out

    def test_double_failure_reports_overload(self, monkeypatch, capsys):
        calls, _ = self._run(monkeypatch, [1, 1])
        assert len(calls) == 2
        out = capsys.readouterr().out
        assert "failed twice" in out and "overloaded" in out

    def _outcome(self, monkeypatch, rcs):
        next_rc = self._rc_script(rcs)
        monkeypatch.setattr(session_picker.subprocess, "call", lambda cmd: next_rc())
        monkeypatch.setattr(session_picker.time, "sleep", lambda s: None)
        return session_picker._attach_session("psmux", "sess", lambda: None)

    def test_a_clean_attach_reports_success(self, monkeypatch):
        assert self._outcome(monkeypatch, [0]) is True

    def test_a_retried_attach_that_lands_reports_success(self, monkeypatch):
        assert self._outcome(monkeypatch, [1, 0]) is True

    def test_an_attach_that_fails_twice_reports_failure(self, monkeypatch):
        # The picker's cue that the row it offered may be a dead session.
        assert self._outcome(monkeypatch, [1, 1]) is False


@pytest.fixture
def fake_fleet(monkeypatch, tmp_config):
    """Drive `_run_sessions_picker` over a fake fleet with scripted typed lines.

    Characterization: stdin is NOT a terminal here, which is exactly the path a
    pipe / `CliRunner` / a script takes. The raw-key type-to-filter picker is
    gated on a real tty, so everything pinned through this fixture must stay
    byte-for-byte identical forever.
    """

    def _run(names, *answers, record_prompt=None):
        attached: list[str] = []
        seq = iter(answers)
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod, "live_sessions", lambda live, psmux=None, **kw: list(names)
        )
        # The tmp config's project paths do not resolve, so the real
        # `_session_cwds` would fall back to a `pane_cwd` probe per session --
        # spawning the machine's real psmux on every paint. Nothing pinned
        # here reads a cwd; `_read_choice` stays real.
        monkeypatch.setattr(
            session_picker,
            "_session_cwds",
            lambda _bin, sessions, _resolved: dict.fromkeys(sessions, ""),
        )
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: dict.fromkeys(cwds, ""),
        )
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(
            session_picker,
            "_attach_session",
            lambda b, t, r: (attached.append(t), True)[1],
        )
        monkeypatch.setattr(session_picker.click, "clear", lambda: None)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

        def _prompt(text, **kwargs):
            if record_prompt is not None:
                record_prompt.append(kwargs.get("default"))
            nxt = next(seq, _END)
            if nxt is _END:
                pytest.fail(
                    f"prompted past the {len(answers)} scripted answers;"
                    f" attached so far: {attached}"
                )
            return nxt

        monkeypatch.setattr(session_picker.click, "prompt", _prompt)
        cfg = tmp_config({"projects": [{"path": n} for n in names]})
        session_picker._run_sessions_picker(Path(cfg))
        return attached

    return _run


class TestPickerLineInputIsUnchanged:
    def test_a_digit_attaches_to_that_row(self, fake_fleet):
        assert fake_fleet(["api", "web", "docs"], "2", "q") == ["web"]

    def test_q_returns_without_attaching(self, fake_fleet):
        assert fake_fleet(["api", "web"], "q") == []

    def test_a_substring_attaches_to_the_first_match(self, fake_fleet):
        assert fake_fleet(["api", "webapp", "web-docs"], "web", "q") == ["webapp"]

    def test_an_unmatchable_choice_reports_and_reprompts(self, fake_fleet, capsys):
        assert fake_fleet(["api"], "zzz", "q") == []
        assert "Invalid choice" in capsys.readouterr().out

    def test_out_of_range_digit_is_invalid(self, fake_fleet, capsys):
        assert fake_fleet(["api"], "9", "q") == []
        assert "Invalid choice" in capsys.readouterr().out

    def test_the_prompt_declares_1_as_its_default(self, fake_fleet):
        defaults: list[object] = []
        fake_fleet(["api"], "q", record_prompt=defaults)
        assert defaults == ["1"]


@dataclasses.dataclass
class _PickerRun:
    events: list[str]
    paints: list[dict[str, object]]


@pytest.fixture
def drive_picker(monkeypatch, tmp_config):
    """Run `_run_sessions_picker` over a scripted fleet, recording in order
    every sweep (`sweep`), paint (`paint`) and attach (`attach:<name>`).

    - `live`: what the fake `psmux.live_sessions` answers.
    - `answers`: what each paint returns.
    - `attach_ok`: what each attach reports (a bool, or a list or tuple
      consumed in order).
    - `focus`: handed out by the focus-target file exactly once.
    - `sweep_raises`: turns any sweep into a test failure. The sweep is still
      recorded first, and the failure is `pytest.fail` -- a `BaseException`
      that no `except Exception` in the picker can swallow -- so a pin on
      `run.events` can tell "never swept" from "swept and the error was eaten".

    Running out of script is a failure, never a quiet default: a paint past
    the last answer, or an attach past the last outcome, fails the test with
    the events so far.

    Each paint records its row labels and its header inputs."""

    def _run(
        configured,
        live,
        *answers,
        attach_ok=True,
        focus=None,
        name=None,
        sweep_raises=False,
    ):
        run = _PickerRun(events=[], paints=[])
        replies = iter(answers)
        focus_once = iter([focus])
        outcomes = list(attach_ok) if isinstance(attach_ok, (list, tuple)) else None

        def _sweep(names, psmux=None, **kw):
            run.events.append("sweep")
            if sweep_raises:
                pytest.fail("the picker swept psmux")
            return [n for n in names if n in live]

        def _attach(_bin, target, _reset):
            run.events.append(f"attach:{target}")
            if outcomes is None:
                return attach_ok
            if not outcomes:
                pytest.fail(
                    f"attached past the {len(attach_ok)} scripted attach"
                    f" outcomes; events: {run.events}"
                )
            return outcomes.pop(0)

        def _read_choice(rows, url, **kw):
            run.events.append("paint")
            run.paints.append({"labels": [r.label for r in rows], **kw})
            nxt = next(replies, _END)
            if nxt is _END:
                pytest.fail(
                    f"painted past the {len(answers)} scripted answers;"
                    f" events: {run.events}"
                )
            return nxt

        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux_mod, "live_sessions", _sweep)
        monkeypatch.setattr(
            session_picker,
            "_session_cwds",
            lambda _bin, names, _resolved: dict.fromkeys(names, ""),
        )
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: dict.fromkeys(cwds, ""),
        )
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(
            session_picker, "_consume_focus_target", lambda: next(focus_once, None)
        )
        monkeypatch.setattr(session_picker, "_attach_session", _attach)
        monkeypatch.setattr(session_picker, "_read_choice", _read_choice)
        cfg = tmp_config({"projects": [{"path": n} for n in configured]})
        session_picker._run_sessions_picker(Path(cfg), name)
        return run

    return _run


class TestWithoutASnapshotEveryPaintSweeps:
    """Characterization, green on the picker before PR-L and after it.

    With no snapshot on disk (serve not running), every paint asks
    `psmux.live_sessions`, exactly as it always has."""

    def test_the_first_paint_sweeps_once(self, drive_picker):
        run = drive_picker(["api", "web"], ["api", "web"], "q")
        assert run.events == ["sweep", "paint"]

    def test_the_paint_after_an_attach_sweeps_again(self, drive_picker):
        run = drive_picker(["api", "web"], ["api", "web"], "1", "q")
        assert run.events == ["sweep", "paint", "attach:api", "sweep", "paint"]

    def test_a_focus_target_attaches_without_painting(self, drive_picker):
        run = drive_picker(["api", "web"], ["api", "web"], "q", focus="web")
        assert run.events == ["sweep", "attach:web", "sweep", "paint"]

    def test_no_live_session_ends_the_picker_before_any_paint(
        self, drive_picker, capsys
    ):
        run = drive_picker(["api"], [])
        assert run.events == ["sweep"]
        assert "No active psmux sessions." in capsys.readouterr().out

    def test_a_named_attach_resolves_from_config_before_any_sweep(self, drive_picker):
        run = drive_picker(["api", "web"], ["api", "web"], "q", name="we")
        assert run.events == ["attach:web", "sweep", "paint"]


def _write_snapshot(names, *, age_s=0.0, swept=None):
    """A local snapshot in the node-mirror shape (E's {ts, sessions}). Serve
    also writes ``swept``, the candidates it probed; left None the key is
    omitted, which a reader takes as "this listing is complete"."""
    payload: dict[str, object] = {"ts": time.time() - age_s, "sessions": list(names)}
    if swept is not None:
        payload["swept"] = list(swept)
    nodes.write_json_atomic(nodes.sessions_path(NODE_LOCAL), payload)


class TestThePickerPaintsFromTheSnapshot:
    def test_a_fresh_snapshot_paints_with_zero_sweeps(self, drive_picker):
        # DECISION-20's latency target: no sweep at all. The fake records
        # "sweep" before it fails, so `["paint"]` alone proves none ran.
        _write_snapshot(["api", "web"], swept=["api", "web"])
        run = drive_picker(["api", "web"], ["api", "web"], "q", sweep_raises=True)
        assert run.events == ["paint"]

    def test_the_paint_after_an_attach_reads_the_snapshot_again(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(["api", "web"], [], "1", "q", sweep_raises=True)
        assert run.events == ["paint", "attach:api", "paint"]

    def test_the_snapshot_is_filtered_to_configured_sessions_in_config_order(
        self, drive_picker
    ):
        # A second serve on another config writes the same file; a row this
        # config does not own is never offered, and row numbers follow config.
        _write_snapshot(["docs", "ghost", "api"])
        run = drive_picker(["api", "web", "docs"], [], "q")
        assert run.paints[0]["labels"] == [
            "api",
            "docs",
            "Refresh (live sweep)",
            "Back",
        ]

    def test_the_header_says_how_old_the_snapshot_is(self, drive_picker):
        _write_snapshot(["api"], age_s=4.0)
        run = drive_picker(["api"], ["api"], "q")
        assert re.fullmatch(r"\(snapshot [45]s ago\)", run.paints[0]["source"])

    def test_a_live_sweep_says_live(self, drive_picker):
        run = drive_picker(["api"], ["api"], "q")
        assert run.paints[0]["source"] == "(live)"

    @pytest.mark.parametrize("stale", [True, False], ids=["stale", "missing"])
    def test_no_fresh_snapshot_sweeps_and_names_serve_once(self, drive_picker, stale):
        if stale:
            _write_snapshot(["api"], age_s=25.0)
        run = drive_picker(["api"], ["api"], "1", "q")
        assert run.events == ["sweep", "paint", "attach:api", "sweep", "paint"]
        assert [p["hint"] for p in run.paints] == [session_picker._SERVE_HINT, None]

    def test_an_empty_snapshot_defers_to_a_live_sweep(self, drive_picker):
        _write_snapshot([])
        run = drive_picker(["api"], ["api"], "q")
        assert run.events == ["sweep", "paint"]
        assert run.paints[0]["hint"] is None

    def test_a_snapshot_of_only_foreign_sessions_defers_to_a_live_sweep(
        self, drive_picker
    ):
        _write_snapshot(["someone-elses"])
        run = drive_picker(["api"], ["api"], "q")
        assert run.events == ["sweep", "paint"]

    def test_no_active_sessions_is_said_only_after_a_live_sweep(
        self, drive_picker, capsys
    ):
        _write_snapshot([])
        run = drive_picker(["api"], [])
        assert run.events == ["sweep"]
        assert "No active psmux sessions." in capsys.readouterr().out

    def test_a_fresh_snapshot_never_ends_the_picker_on_its_own(
        self, drive_picker, capsys
    ):
        # api already died but the snapshot is 0 s old: the row is offered (the
        # accepted 20 s trade-off) and the picker does NOT exit.
        _write_snapshot(["api"])
        run = drive_picker(["api"], [], "q")
        assert run.events == ["paint"]
        assert "No active psmux sessions." not in capsys.readouterr().out

    def test_a_focus_target_in_the_snapshot_attaches_without_a_sweep(
        self, drive_picker
    ):
        _write_snapshot(["api", "web"])
        run = drive_picker(["api", "web"], [], "q", focus="web", sweep_raises=True)
        assert run.events == ["attach:web", "paint"]

    def test_a_named_attach_then_paints_from_the_snapshot(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(["api", "web"], [], "q", name="web", sweep_raises=True)
        assert run.events == ["attach:web", "paint"]


class TestASnapshotMustCoverThePickersConfig:
    """Serve sweeps only ITS config's candidates. A picker on a bigger config
    (serve on {api, web}, picker on {api, web, docs}) must not read "docs is
    absent" as "docs is not running" -- serve never asked."""

    def test_a_snapshot_that_did_not_probe_a_candidate_sweeps_live(self, drive_picker):
        _write_snapshot(["api", "web"], swept=["api", "web"])
        run = drive_picker(["api", "web", "docs"], ["api", "web", "docs"], "q")
        assert run.events == ["sweep", "paint"]
        assert run.paints[0]["labels"][:3] == ["api", "web", "docs"]
        assert run.paints[0]["source"] == "(live)"

    def test_serve_on_another_config_is_named_once_not_the_serve_hint(
        self, drive_picker
    ):
        # The snapshot IS fresh -- serve is up, on another config. "no fresh
        # snapshot ... magent serve makes this instant" would be false here,
        # but silence would leave every paint paying a live sweep unexplained.
        _write_snapshot(["api"], swept=["api"])
        run = drive_picker(["api", "docs"], ["api", "docs"], "1", "q")
        assert run.events == ["sweep", "paint", "attach:api", "sweep", "paint"]
        hints = [p["hint"] for p in run.paints]
        assert hints == [session_picker._UNCOVERED_HINT, None]
        assert session_picker._SERVE_HINT not in hints

    def test_coverage_is_by_exact_session_id_not_substring(self, drive_picker):
        # serve probed `api-v2`, not `api`: a name containing ours is not ours.
        _write_snapshot(["api-v2", "web"], swept=["api-v2", "web"])
        run = drive_picker(["api", "web"], ["api", "web"], "q")
        assert run.events == ["sweep", "paint"]
        assert run.paints[0]["hint"] == session_picker._UNCOVERED_HINT

    def test_a_snapshot_that_probed_every_candidate_is_trusted(self, drive_picker):
        # docs was probed and found dead: not listed, and no sweep.
        _write_snapshot(["api", "web"], swept=["api", "web", "docs", "other"])
        run = drive_picker(["api", "web", "docs"], [], "q", sweep_raises=True)
        assert run.events == ["paint"]
        assert run.paints[0]["labels"][:2] == ["api", "web"]

    def test_the_helper_falls_back_on_an_uncovered_snapshot(self):
        _write_snapshot(["api", "web"], swept=["api", "web"])
        listing = session_picker._list_sessions(
            ["api", "web", "docs"],
            lambda: ["api", "web", "docs"],
            live=False,
            interval_s=10.0,
        )
        assert listing.sessions == ["api", "web", "docs"]
        assert listing.age_s is None
        assert listing.fell_back

    def test_a_snapshot_without_a_swept_set_is_trusted_as_complete(self):
        _write_snapshot(["api", "web"])
        listing = session_picker._list_sessions(
            ["api", "web", "docs"],
            lambda: pytest.fail("swept"),
            live=False,
            interval_s=10.0,
        )
        assert listing.sessions == ["api", "web"]
        assert not listing.fell_back


class TestTheListingHelpers:
    def test_a_forced_live_listing_never_reads_the_snapshot(self, monkeypatch):
        monkeypatch.setattr(
            nodes, "read_sessions", lambda nick, **kw: pytest.fail("read the snapshot")
        )
        listing = session_picker._list_sessions(
            ["api"], lambda: ["api"], live=True, interval_s=10.0
        )
        assert listing == session_picker._Listing(["api"], None)

    def test_a_snapshot_exactly_two_intervals_old_is_still_used(self):
        nodes.write_json_atomic(
            nodes.sessions_path(NODE_LOCAL), {"ts": 100.0, "sessions": ["api"]}
        )
        listing = session_picker._list_sessions(
            ["api"],
            lambda: pytest.fail("swept"),
            live=False,
            interval_s=10.0,
            now=120.0,
        )
        assert listing == session_picker._Listing(["api"], 20.0)

    def test_a_snapshot_past_two_intervals_sweeps_and_says_it_fell_back(self):
        nodes.write_json_atomic(
            nodes.sessions_path(NODE_LOCAL), {"ts": 100.0, "sessions": ["api"]}
        )
        listing = session_picker._list_sessions(
            ["api"], lambda: ["api"], live=False, interval_s=10.0, now=120.5
        )
        assert listing == session_picker._Listing(["api"], None, fell_back=True)

    def test_a_snapshot_stamped_in_the_future_is_not_trusted(self):
        # A wall clock that jumped back: a ts 30 s ahead (interval 10) must
        # sweep, or the picker would believe that file until `now` caught up.
        nodes.write_json_atomic(
            nodes.sessions_path(NODE_LOCAL), {"ts": 130.0, "sessions": ["api"]}
        )
        swept: list[int] = []
        listing = session_picker._list_sessions(
            ["api", "web"],
            lambda: (swept.append(1), ["api", "web"])[1],
            live=False,
            interval_s=10.0,
            now=100.0,
        )
        assert swept == [1]
        assert listing == session_picker._Listing(["api", "web"], None, fell_back=True)

    def test_the_source_label_counts_whole_seconds(self):
        assert session_picker._source_label(None) == "(live)"
        assert session_picker._source_label(4.9) == "(snapshot 4s ago)"

    def test_the_serve_hint_names_magent_serve_in_ascii(self):
        # ASCII only: it renders inside psmux panes and legacy code pages.
        assert "magent serve" in session_picker._SERVE_HINT
        assert session_picker._SERVE_HINT.isascii()

    def test_the_serve_hint_fits_a_narrow_tiled_pane(self):
        # Printed with a 2-space indent; tiled panes are often under 80 wide.
        assert len("  " + session_picker._SERVE_HINT) < 80

    def test_the_uncovered_hint_names_another_config_in_ascii(self):
        assert "--config" in session_picker._UNCOVERED_HINT
        assert session_picker._UNCOVERED_HINT.isascii()

    def test_the_uncovered_hint_fits_a_narrow_tiled_pane(self):
        # Same 2-space indent, and under 78 columns with it.
        assert len("  " + session_picker._UNCOVERED_HINT) < 78


class TestTheHeaderSaysWhereTheListCameFrom:
    def _render(self, monkeypatch, capsys, source="(live)", **kw) -> str:
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
        monkeypatch.setattr(session_picker.click, "clear", lambda: None)
        monkeypatch.setattr(session_picker.click, "prompt", lambda text, **k: "q")
        session_picker._read_choice(
            session_picker._session_rows(["api"], {}), None, source=source, **kw
        )
        return capsys.readouterr().out

    def test_the_title_carries_the_snapshot_age(self, monkeypatch, capsys):
        out = self._render(monkeypatch, capsys, source="(snapshot 3s ago)")
        assert "psmux sessions" in out
        assert "(snapshot 3s ago)" in out
        assert "synced with desktop" not in out

    def test_the_serve_hint_is_printed_when_given(self, monkeypatch, capsys):
        out = self._render(monkeypatch, capsys, hint=session_picker._SERVE_HINT)
        assert session_picker._SERVE_HINT in out

    def test_no_hint_is_printed_by_default(self, monkeypatch, capsys):
        out = self._render(monkeypatch, capsys)
        assert "magent serve" not in out


class TestRForcesALiveSweep:
    def test_the_rows_end_with_refresh_then_back(self):
        rows = session_picker._session_rows(["api", "web"], {})
        assert [r.key for r in rows] == ["1", "2", "r", "q"]
        assert rows[2].label == "Refresh (live sweep)"
        assert rows[2].gap_before
        assert not rows[3].gap_before

    def test_r_is_a_command_not_a_search(self):
        # A session named `refresh-api` must not swallow the key.
        state = picker.PickerState(
            session_picker._session_rows(["refresh-api"], {}),
            commands=session_picker._PICKER_COMMANDS,
        )
        state.press("r")
        assert state.press(picker.ENTER) == picker.PickerResult(picker.TEXT, "r")

    def test_r_sweeps_live_and_says_so(self, drive_picker):
        _write_snapshot(["api"])
        run = drive_picker(["api"], ["api"], "r", "q")
        assert run.events == ["paint", "sweep", "paint"]
        assert run.paints[1]["source"] == "(live)"
        assert run.paints[1]["hint"] is None

    def test_the_paint_after_a_refresh_returns_to_the_snapshot(self, drive_picker):
        _write_snapshot(["api"])
        run = drive_picker(["api"], ["api"], "r", "1", "q")
        assert run.events == ["paint", "sweep", "paint", "attach:api", "paint"]

    def test_a_refresh_that_finds_nothing_live_ends_the_picker(
        self, drive_picker, capsys
    ):
        _write_snapshot(["api"])
        run = drive_picker(["api"], [], "r")
        assert run.events == ["paint", "sweep"]
        assert "No active psmux sessions." in capsys.readouterr().out


class TestAFailedAttachForcesALiveSweep:
    """A row from the snapshot may be a session that died since it was taken:
    a failed attach must never be offered the same dead row twice."""

    def test_the_paint_after_a_failed_attach_sweeps(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(["api", "web"], ["web"], "1", "q", attach_ok=False)
        assert run.events == ["paint", "attach:api", "sweep", "paint"]
        assert run.paints[1]["labels"][0] == "web"

    def test_only_the_next_paint_is_forced(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(
            ["api", "web"], ["api", "web"], "1", "1", "q", attach_ok=[False, True]
        )
        assert run.events == [
            "paint",
            "attach:api",
            "sweep",
            "paint",
            "attach:api",
            "paint",
        ]

    def test_a_failed_named_attach_makes_the_first_paint_live(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(
            ["api", "web"], ["api", "web"], "q", name="api", attach_ok=False
        )
        assert run.events == ["attach:api", "sweep", "paint"]

    def test_a_failed_focus_attach_makes_the_next_paint_live(self, drive_picker):
        _write_snapshot(["api", "web"])
        run = drive_picker(
            ["api", "web"], ["api", "web"], "q", focus="web", attach_ok=False
        )
        assert run.events == ["attach:web", "sweep", "paint"]

    def test_a_failed_substring_attach_makes_the_next_paint_live(self, drive_picker):
        # The fourth row path: a typed fragment, not a digit, name or focus.
        _write_snapshot(["api", "web"])
        run = drive_picker(["api", "web"], ["api", "web"], "we", "q", attach_ok=False)
        assert run.events == ["paint", "attach:web", "sweep", "paint"]

    def test_a_forced_sweep_says_live_and_repeats_no_hint(
        self, drive_picker, monkeypatch
    ):
        # Paint 1 fell back on a stale snapshot and carried the serve hint;
        # the forced paint 2 is live, says so, and carries none. The snapshot
        # is still stale on paint 2, so the `live` flag is what proves the
        # sweep was forced rather than another fallback.
        real = session_picker._list_sessions
        forced: list[bool] = []

        def _spy(candidates, sweep, *, live, **kw):
            forced.append(live)
            return real(candidates, sweep, live=live, **kw)

        monkeypatch.setattr(session_picker, "_list_sessions", _spy)
        _write_snapshot(["api", "web"], age_s=25.0)
        run = drive_picker(["api", "web"], ["api", "web"], "1", "q", attach_ok=False)
        assert run.events == ["sweep", "paint", "attach:api", "sweep", "paint"]
        assert forced == [False, True]
        assert run.paints[0]["hint"] == session_picker._SERVE_HINT
        assert run.paints[1]["source"] == "(live)"
        assert run.paints[1]["hint"] is None
