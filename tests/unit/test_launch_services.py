"""`RunOpts.services` -- the switch that keeps `magent open` from changing
machine-wide state.

After it attaches a window, the launch path runs three side effects: ensure
`magent serve`, (re)aim the system-wide Alt+V keyboard-hook listener at it
(`start_hotkey_listener` KILLS AND RESPAWNS a live listener whose target
differs), and sweep psmux process priorities by image name. A launch the user
asked for wants all three. One click on a desktop app's Attach button must run
NONE of them: re-aiming the real hotkey listener at whatever serve the app is
pointed at is invisible until the user's paste stops working.

These tests drive the REAL `run_magent` against a `FakePlatform` and put a spy
on each of the three seams, so a fourth side effect added to the phase without
the switch is the only thing that can get past them -- and the default-True
tests prove every pre-existing caller still gets all three.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from magent import launch, psmux
from magent.config import MagentConfig, ProjectConfig, Settings
from magent.launch import RunOpts, run_magent
from tests.conftest import FakePlatform

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def seams(monkeypatch):
    """Spies on the three side-effect seams, plus a psmux that "exists"."""
    calls: dict[str, list[object]] = {"serve": [], "hotkey": [], "boost": []}
    monkeypatch.setattr(
        launch, "ensure_upload_server", lambda *a, **k: calls["serve"].append(a)
    )
    monkeypatch.setattr(
        launch,
        "start_hotkey_listener",
        lambda *a, **k: calls["hotkey"].append(a) or 4242,
    )
    monkeypatch.setattr(psmux, "boost_priority", lambda: calls["boost"].append(1) or 0)
    monkeypatch.setattr(launch.tailnet, "ip4", lambda: None)
    monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return calls


def _cfg(tmp_path: Path) -> MagentConfig:
    for name in ("a", "fresh"):
        (tmp_path / name).mkdir(exist_ok=True)
    return MagentConfig(
        projects=[
            ProjectConfig(path=str(tmp_path / n), tool="claude", title=n)
            for n in ("a", "fresh")
        ],
        settings=Settings(
            tools={"claude": "claude"},
            default_tool="claude",
            psmux=True,
            upload_server=True,
            upload_port=9911,
        ),
    )


def _plat(monkeypatch, windows=None) -> FakePlatform:
    fp = FakePlatform(windows=windows or {}, supports_psmux=True, supports_hotkey=True)
    monkeypatch.setattr("magent.launch.get_platform", lambda: fp)
    real_attach = fp.attach_psmux

    def _attach(session_name, title, *rest, **kw):
        # What a real `wt` does a moment later: the window shows up.
        real_attach(session_name, title, *rest, **kw)
        fp._register_window(title)

    monkeypatch.setattr(fp, "attach_psmux", _attach)
    monkeypatch.setattr(
        psmux,
        "has_session",
        lambda name, psmux=None, timeout=None: name in fp.psmux_sessions,
    )
    return fp


class TestServicesDefaultIsUnchanged:
    def test_a_plain_launch_still_runs_all_three(self, monkeypatch, tmp_path, seams):
        fp = _plat(monkeypatch)
        rc = run_magent(_cfg(tmp_path), RunOpts(only=frozenset({"fresh"})))
        assert rc == 0
        assert [len(seams[k]) for k in ("serve", "hotkey", "boost")] == [1, 1, 1]
        assert [c[0] for c in fp.attached_psmux] == ["fresh"]

    def test_the_new_project_open_still_runs_all_three(
        self, monkeypatch, tmp_path, seams
    ):
        """`magent new --open` shares `_open_one` with `magent open`; only the
        latter passes services=False, so the former keeps every behaviour."""
        from magent.cli.project_cmd import _open_one

        _plat(monkeypatch)
        cfg = _cfg(tmp_path)
        rc = _open_one(cfg, tmp_path / "magent.config.json", "fresh")
        assert rc == 0
        assert [len(seams[k]) for k in ("serve", "hotkey", "boost")] == [1, 1, 1]


class TestServicesOffRunsNoneOfThem:
    def test_a_fresh_attach_starts_no_server_no_listener_no_sweep(
        self, monkeypatch, tmp_path, seams
    ):
        fp = _plat(monkeypatch)
        rc = run_magent(
            _cfg(tmp_path),
            RunOpts(only=frozenset({"fresh"}), fill_free_slot=True, services=False),
        )
        assert rc == 0
        assert seams == {"serve": [], "hotkey": [], "boost": []}
        # ... and the part that IS the feature still ran: attach + tile.
        assert [c[0] for c in fp.attached_psmux] == ["fresh"]
        assert [h for h, _ in fp.moved] == [fp._windows["magent:fresh"]]

    def test_the_open_wrapper_passes_the_switch_through(
        self, monkeypatch, tmp_path, seams
    ):
        from magent.cli.project_cmd import _open_one

        fp = _plat(monkeypatch)
        rc = _open_one(
            _cfg(tmp_path), tmp_path / "magent.config.json", "fresh", services=False
        )
        assert rc == 0
        assert seams == {"serve": [], "hotkey": [], "boost": []}
        assert [c[0] for c in fp.attached_psmux] == ["fresh"]

    def test_the_session0_refusal_line_is_not_printed_either(
        self, monkeypatch, tmp_path, seams, capsys
    ):
        """The serve/listener advertisement (and its Session-0 refusal) belongs
        to the serve block; with the switch off none of it is said."""
        _plat(monkeypatch)
        run_magent(
            _cfg(tmp_path),
            RunOpts(only=frozenset({"fresh"}), fill_free_slot=True, services=False),
        )
        out = capsys.readouterr().out
        assert "upload server" not in out
        assert "hotkey listener" not in out
