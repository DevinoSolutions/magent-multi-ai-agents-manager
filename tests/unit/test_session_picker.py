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

import contextlib
import json
import sys
import time
from pathlib import Path

import pytest

from magent import agent_state, attention
from magent import psmux as psmux_mod
from magent.cli import picker, session_picker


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
        # The sweep, then the picker's one retry of its misses (it asks for
        # `retries=0` and re-probes only what an earlier sweep saw live; with
        # no earlier sweep that is every miss) -- both through the seam.
        assert seen == [(["api", "web"], "psmux"), (["api", "web"], "psmux")]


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


class TestSessionStatuses:
    def test_state_is_looked_up_by_the_config_resolved_path(self, monkeypatch):
        seen: list[str] = []

        def _fake_state_for(cwd, max_age=None, session=None):
            seen.append(cwd)
            return {"state": "done", "ts": time.time()}

        monkeypatch.setattr("magent.agent_state.state_for", _fake_state_for)
        statuses = session_picker._session_statuses({"api": "C:/proj/api"})
        assert seen == ["C:/proj/api"]
        assert "done" in statuses["api"]

    def test_empty_cwd_is_never_looked_up(self, monkeypatch):
        def _boom(cwd, max_age=None, session=None):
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
    `fleetview.staleness_from_config`.
    """

    def _working_record(self, monkeypatch, age_s: float) -> None:
        monkeypatch.setattr(
            "magent.agent_state.state_for",
            lambda cwd, max_age=None, session=None: {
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

        assert [r.label for r in rows] == ["api", "Back"]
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
            lambda rows, url: (painted.append(rows), "q")[1],
        )

        session_picker._run_sessions_picker(Path(cfgpath))

        assert len(painted) == 1
        return painted[0]


class TestAttachSession:
    def _run(self, monkeypatch, rcs, envs=None):
        seq = iter(rcs)
        calls: list[list[str]] = []
        seen = [] if envs is None else envs
        monkeypatch.setattr(
            session_picker.subprocess,
            "call",
            lambda cmd, env=None: (calls.append(cmd), seen.append(env), next(seq))[2],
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


class TestAttachSessionOverSsh:
    """An attach from an SSH login pins psmux's mouse reporting off.

    psmux's SSH input route splits SGR mouse reports at its 50 ms escape wait
    and types their tails (``5;73;39M``) into the pane, plus a bare Escape that
    interrupts the agent. ``PSMUX_FORCE_MOUSE=0`` is psmux's own off switch.
    """

    _SSH_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")

    def _attach(self, monkeypatch, *, ssh: bool, force: str | None = None):
        for name in self._SSH_VARS:
            monkeypatch.delenv(name, raising=False)
        if ssh:
            monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 50000 10.0.0.1 22")
        if force is None:
            monkeypatch.delenv("PSMUX_FORCE_MOUSE", raising=False)
        else:
            monkeypatch.setenv("PSMUX_FORCE_MOUSE", force)
        envs: list[dict[str, str] | None] = []
        TestAttachSession()._run(monkeypatch, [1, 0], envs)
        return envs

    def test_an_ssh_login_attaches_with_mouse_off_on_every_try(self, monkeypatch):
        envs = self._attach(monkeypatch, ssh=True)
        assert len(envs) == 2
        for env in envs:
            assert env is not None
            assert env["PSMUX_FORCE_MOUSE"] == "0"
            # Everything else is still inherited: only the one switch is added.
            assert env["SSH_CONNECTION"] == "10.0.0.2 50000 10.0.0.1 22"

    def test_a_local_terminal_keeps_the_plain_environment(self, monkeypatch):
        assert self._attach(monkeypatch, ssh=False) == [None, None]

    def test_a_value_the_human_exported_wins(self, monkeypatch):
        assert self._attach(monkeypatch, ssh=True, force="1") == [None, None]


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
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: dict.fromkeys(cwds, ""),
        )
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(
            session_picker, "_attach_session", lambda b, t, r: attached.append(t)
        )
        monkeypatch.setattr(session_picker.click, "clear", lambda: None)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

        def _prompt(text, **kwargs):
            if record_prompt is not None:
                record_prompt.append(kwargs.get("default"))
            return next(seq)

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


class _FakeFinder:
    def __init__(self, hits=()):
        self.hits = list(hits)
        self.refreshes = 0
        self.asked: list[tuple[str, dict[str, str]]] = []

    def refresh(self):
        self.refreshes += 1

    def note(self):
        return ""

    def find(self, query, folders):
        from magent.chat_search import RowHit

        self.asked.append((query, dict(folders)))
        return [RowHit(row, snippet, 0.0) for row, snippet in self.hits]


class TestContentSearchInThePicker:
    def test_a_hit_becomes_its_rows_printed_number(self):
        finder = _FakeFinder([("web", "said web"), ("gone", "x"), ("api", "said api")])
        search = session_picker._content_search(
            finder, ["api", "web"], {"api": "/p/api", "web": "/p/web", "old": "/p/old"}
        )
        assert search.content("stripe") == [("2", "said web"), ("1", "said api")]
        assert finder.asked == [("stripe", {"api": "/p/api", "web": "/p/web"})]
        assert search.note == finder.note

    def _drive(self, monkeypatch, tmp_config, finder, *, raw):
        shown: list[object] = []
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod, "live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: dict.fromkeys(cwds, ""),
        )
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(picker, "raw_mode_available", lambda: raw)
        monkeypatch.setattr(session_picker, "_chat_search", lambda: finder)
        answers = iter(["q"])

        def _read(rows, url, search=None):
            shown.append(search)
            return next(answers)

        monkeypatch.setattr(session_picker, "_read_choice", _read)
        cfg = tmp_config({"projects": [{"path": "api"}, {"path": "web"}]})
        session_picker._run_sessions_picker(Path(cfg))
        return shown

    def test_a_terminal_picker_searches_and_refreshes_when_shown(
        self, monkeypatch, tmp_config
    ):
        finder = _FakeFinder()
        shown = self._drive(monkeypatch, tmp_config, finder, raw=True)
        assert finder.refreshes == 1
        assert len(shown) == 1 and shown[0] is not None

    def test_the_line_input_path_never_builds_a_search(self, monkeypatch, tmp_config):
        def _never():
            raise AssertionError("no content search off a terminal")

        shown = self._drive(monkeypatch, tmp_config, _never, raw=False)
        assert shown == [None]


class TestFindingASessionByWhatWasSaid:
    """The whole chain in process: a real index over tmp transcripts, the real
    session picker loop, and the real raw-key ``pick`` fed scripted keys."""

    def test_a_content_match_is_listed_after_name_matches_and_attaches(
        self, monkeypatch, tmp_config, tmp_path, capsys
    ):
        from magent import chat_search

        work = tmp_path / "work"
        for name in ("api", "stripe-sync", "billing"):
            (work / name).mkdir(parents=True)
        root = tmp_path / "claude" / "projects"
        transcript = root / "enc-billing" / "11111111-2222-3333-4444-555555555555.jsonl"
        transcript.parent.mkdir(parents=True)
        line = {
            "type": "user",
            "cwd": str(work / "billing"),
            "message": {"role": "user", "content": "why does the stripe webhook 400"},
        }
        transcript.write_text(json.dumps(line) + "\n", encoding="utf-8")
        db = tmp_path / "index" / "chats.db"
        assert chat_search.update(db=db, root=root) is not None

        cfg = tmp_config(
            {
                "baseDir": str(work),
                "projects": [
                    {"path": "api"},
                    {"path": "stripe-sync"},
                    {"path": "billing"},
                ],
            }
        )
        attached: list[str] = []
        keys = iter(
            ["s", "t", "r", "i", "p", "e", picker.DOWN, picker.ENTER, "q", picker.ENTER]
        )
        monkeypatch.setattr(psmux_mod, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux_mod, "live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        monkeypatch.setattr(
            session_picker,
            "_session_statuses",
            lambda cwds, staleness=None: dict.fromkeys(cwds, ""),
        )
        monkeypatch.setattr(session_picker, "_consume_focus_target", lambda: None)
        monkeypatch.setattr(session_picker, "_running_upload_port", lambda: None)
        monkeypatch.setattr(
            session_picker, "_attach_session", lambda b, t, r: attached.append(t)
        )
        finder = chat_search.ChatSearch(
            db=db, root=root, config_dir=tmp_path / "claude"
        )
        monkeypatch.setattr(session_picker, "_chat_search", lambda: finder)
        monkeypatch.setattr(picker, "raw_mode_available", lambda: True)
        monkeypatch.setattr(picker, "read_key", lambda: next(keys))
        monkeypatch.setattr(picker, "key_waiting", lambda timeout_s: False)
        # key_session reads sys.stdin.fileno() on POSIX; pytest's captured
        # stdin has none.
        monkeypatch.setattr(picker, "key_session", contextlib.nullcontext)
        monkeypatch.setattr(picker, "terminal_size", lambda: (40, 120))
        monkeypatch.setattr(picker.click, "clear", lambda: None)
        monkeypatch.setattr(session_picker, "_banner", lambda: None)

        try:
            session_picker._run_sessions_picker(Path(cfg))
        finally:
            finder.wait(30)
            finder.close()

        assert attached == ["billing"]
        frames = capsys.readouterr().out.split("attach to")
        found = next(f for f in frames if picker.FOUND_HEADING in f)
        name_row = found.index("stripe-sync")
        heading = found.index(picker.FOUND_HEADING)
        content_row = found.index("billing")
        assert name_row < heading < content_row
        assert "stripe webhook 400" in found[content_row:]
