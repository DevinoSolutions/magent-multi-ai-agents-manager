"""`magent open` -- attach ONE existing local session by its exact id.

The desktop app's Attach button spawns `magent --config <p> open --json -- <id>`.
Everything here runs on a `FakePlatform` plus a real on-disk fake `psmux`
binary (the liveness probe is a genuine subprocess); nothing opens a window,
reads a real config or touches a real `~/.magent`.

The exit codes are a contract with the app: 0 / 1 / 3 / 5, and NEVER 2 -- 2 is
Click's usage error, which on a magent that predates `open` is the only thing
an unknown command can answer, so the app reads 2 as "update magent".
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from magent import cli, env, launch, psmux
from magent.cli import open_cmd
from tests.conftest import FakePlatform
from tests.unit._fake_psmux import make_fake_psmux


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def _outside_a_multiplexer(monkeypatch):
    """A developer may run the suite from inside a psmux pane; the hint is only
    right when a test says so."""
    for name in env.inherited_mux_nesting_markers():
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _fast_verification(monkeypatch):
    """The attach verdict is a deadline; shrink it so a failing case costs
    milliseconds. A success is decided on the first poll and never waits."""
    monkeypatch.setattr(open_cmd, "ATTACH_VERIFY_TIMEOUT_S", 0.3)
    monkeypatch.setattr(open_cmd, "ATTACH_VERIFY_POLL_S", 0.01)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A config with two local projects, a cloud pane and a disabled one; a
    fake psmux where ONLY `caramel` is live; a FakePlatform that supports
    psmux; spies on the three machine-wide side effects."""
    for name in ("caramel", "other", "Mixed"):
        (tmp_path / name).mkdir()
    fake = make_fake_psmux(tmp_path, live=["caramel", "cloudy", "Mixed"])
    monkeypatch.setattr(psmux, "find_psmux", lambda: fake.path)

    plat = FakePlatform(supports_psmux=True, supports_hotkey=True)
    monkeypatch.setattr("magent.launch.get_platform", lambda: plat)
    real_attach = plat.attach_psmux
    # What psmux does with the attach the spawned window runs. "client": True
    # = it is accepted at once (a new client line), False = refused (nothing
    # changes), "late" = it lands ~0.25s after the spawn, "swap" = the LAST
    # pre-existing client leaves while the new one arrives (a count delta reads
    # that as no change), "replace" = the pseudo-client is replaced by the real
    # one, "leave" = a pre-existing client leaves and nothing arrives.
    # "window_survives": a refused attach makes the terminal close, which a test
    # reproduces by dropping the window once the launch has tiled it.
    behaviour: dict[str, object] = {"client": True, "window_survives": True}

    def _attach(session_name, title, *rest, **kw):
        real_attach(session_name, title, *rest, **kw)
        plat._register_window(title)
        mode = behaviour["client"]
        if mode is True:
            fake.add_client()
        elif mode == "late":
            threading.Timer(0.25, fake.add_client).start()
        elif mode == "swap":
            fake.set_clients(fake.clients()[:-1])
            fake.add_client()
        elif mode == "replace":
            fake.set_clients(["/dev/pts/7: real-client"])
        elif mode == "leave":
            fake.set_clients(fake.clients()[:-1])

    monkeypatch.setattr(plat, "attach_psmux", _attach)
    real_move = plat.move_window

    def _move(handle, rect):
        real_move(handle, rect)
        if not behaviour["window_survives"]:
            for title in [t for t, h in plat._windows.items() if h == handle]:
                del plat._windows[title]

    monkeypatch.setattr(plat, "move_window", _move)
    monkeypatch.setattr(
        psmux,
        "has_session",
        lambda name, psmux=None, timeout=None: (
            name in plat.psmux_sessions or name in ("caramel", "Mixed")
        ),
    )

    side_effects: dict[str, list[object]] = {"serve": [], "hotkey": [], "boost": []}
    monkeypatch.setattr(
        launch, "ensure_upload_server", lambda *a, **k: side_effects["serve"].append(a)
    )
    monkeypatch.setattr(
        launch,
        "start_hotkey_listener",
        lambda *a, **k: side_effects["hotkey"].append(a) or 4242,
    )
    monkeypatch.setattr(
        psmux, "boost_priority", lambda: side_effects["boost"].append(1) or 0
    )
    monkeypatch.setattr(launch.tailnet, "ip4", lambda: None)

    def write(**settings: object) -> str:
        cfg = {
            "version": 4,
            "projects": [
                {"path": str(tmp_path / "caramel"), "title": "caramel"},
                {"path": str(tmp_path / "other"), "title": "other"},
                {"path": str(tmp_path / "Mixed"), "title": "Mixed"},
                {"path": str(tmp_path / "gone"), "title": "gone"},
                {"path": str(tmp_path / "off"), "title": "off", "enabled": False},
                {"path": str(tmp_path / "cloudy"), "title": "cloudy", "node": "cloud"},
            ],
            "layout": {"columns": 3, "rows": 1},
            "settings": {
                "psmux": True,
                "uploadServer": True,
                "uploadPort": 9911,
                "tools": {"claude": "claude"},
                "defaultTool": "claude",
                **settings,
            },
        }
        path = tmp_path / "magent.config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)

    class Desk:
        pass

    d = Desk()
    d.plat = plat
    d.fake = fake
    d.write = write
    d.behaviour = behaviour
    d.side_effects = side_effects
    d.tmp = tmp_path
    return d


def _run(runner, cfg: str, *args: str):
    return runner.invoke(cli.main, ["--config", cfg, "open", *args])


def _envelope(result) -> dict:
    """stdout must be exactly ONE JSON document -- nothing else on it."""
    return json.loads(result.stdout)


class TestOpening:
    def test_a_live_session_without_a_window_is_opened(self, runner, desk):
        cfg = desk.write()
        result = _run(runner, cfg, "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result) == {
            "ok": True,
            "data": {"opened": True, "already_open": False},
        }
        assert [c[0] for c in desk.plat.attached_psmux] == ["caramel"]
        assert desk.plat.focused == []

    def test_the_window_is_titled_through_make_title_and_tiled_alone(
        self, runner, desk
    ):
        desk.plat._windows.update({"magent:a": 11, "magent:b": 12})
        cfg = desk.write()
        result = _run(runner, cfg, "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        # The title is the grammar's, not a hand-built string.
        assert [c[1] for c in desk.plat.attached_psmux] == ["magent:caramel"]
        # Only the new window moved, into the first free tile (2 of 3 held).
        assert [h for h, _ in desk.plat.moved] == [desk.plat._windows["magent:caramel"]]
        assert desk.plat.moved[0][1].x == 1280

    def test_the_launch_is_called_with_services_off_and_the_row_name(
        self, runner, desk, monkeypatch
    ):
        seen: list[tuple] = []

        def _spy(cfg, config_file, name, *, services=True):
            seen.append((name, services, str(config_file)))
            desk.fake.add_client()  # the attach landed
            return 0

        monkeypatch.setattr("magent.cli.open_cmd._open_one", _spy)
        cfg = desk.write()
        result = _run(runner, cfg, "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert seen == [("caramel", False, cfg)]

    def test_a_session_id_is_the_sanitized_name_but_the_project_name_launches(
        self, runner, desk, monkeypatch
    ):
        # `config_sessions` rows carry name AND the psmux-safe `session`; the id
        # the app sends is the latter, `RunOpts.only` keys on the former.
        (desk.tmp / "my.proj").mkdir()
        cfg_path = desk.write()
        raw = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        raw["projects"].append({"path": str(desk.tmp / "my.proj"), "title": "my.proj"})
        Path(cfg_path).write_text(json.dumps(raw), encoding="utf-8")
        monkeypatch.setattr(
            psmux, "live_sessions", lambda names, psmux=None, **k: list(names)
        )
        seen: list[str] = []

        def _launch(cfg, f, name, *, services=True):
            seen.append(name)
            desk.fake.add_client()  # the attach landed
            return 0

        monkeypatch.setattr("magent.cli.open_cmd._open_one", _launch)
        result = _run(runner, cfg_path, "--json", "--", "my-proj")
        assert result.exit_code == 0, result.output
        assert seen == ["my.proj"]

    def test_human_mode_says_so_on_stdout(self, runner, desk):
        result = _run(runner, desk.write(), "caramel")
        assert result.exit_code == 0, result.output
        assert "opened caramel" in result.stdout


class TestAlreadyOpenIsFocusedNeverDuplicated:
    def test_prefix_on_focuses_the_magent_window(self, runner, desk, monkeypatch):
        desk.plat._windows["magent:caramel"] = 77
        called: list[object] = []
        monkeypatch.setattr(
            "magent.cli.open_cmd._open_one", lambda *a, **k: called.append(a) or 0
        )
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": False, "already_open": True}
        assert desk.plat.focused == [77]
        assert called == []  # run_magent was never reached
        assert desk.plat.attached_psmux == []

    def test_a_badged_title_still_matches_under_the_prefix(self, runner, desk):
        desk.plat._windows["magent:[!] caramel"] = 78
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"]["already_open"] is True
        assert desk.plat.focused == [78]

    def test_prefix_off_matches_the_bare_title_exactly(self, runner, desk, monkeypatch):
        desk.plat._windows["caramel"] = 79
        called: list[object] = []
        monkeypatch.setattr(
            "magent.cli.open_cmd._open_one", lambda *a, **k: called.append(a) or 0
        )
        result = _run(
            runner, desk.write(windowTitlePrefix=False), "--json", "--", "caramel"
        )
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": False, "already_open": True}
        assert desk.plat.focused == [79]
        assert called == []

    def test_prefix_off_does_not_mistake_a_substring_title_for_the_window(
        self, runner, desk
    ):
        desk.plat._windows["caramel-notes"] = 80  # someone else's window
        result = _run(
            runner, desk.write(windowTitlePrefix=False), "--json", "--", "caramel"
        )
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": True, "already_open": False}
        assert desk.plat.focused == []

    def test_a_refused_focus_falls_back_to_flashing_the_window(
        self, runner, desk, monkeypatch
    ):
        desk.plat._windows["magent:caramel"] = 81
        monkeypatch.setattr(desk.plat, "focus_window", lambda _h: False)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert desk.plat.flashed == [81]
        assert _envelope(result)["data"]["already_open"] is True


class TestExactMatchOnly:
    @pytest.mark.parametrize("wrong", ["cara", "aramel", "Caramel", "CARAMEL", "c"])
    def test_a_substring_prefix_or_other_case_attaches_nothing(
        self, runner, desk, monkeypatch, wrong
    ):
        called: list[object] = []
        monkeypatch.setattr(
            "magent.cli.open_cmd._open_one", lambda *a, **k: called.append(a) or 0
        )
        result = _run(runner, desk.write(), "--json", "--", wrong)
        assert result.exit_code == 5
        error = _envelope(result)["error"]
        assert (error["code"], error["details"]["reason"]) == (
            "not_found",
            "unknown_session",
        )
        assert called == []
        assert desk.plat.attached_psmux == []

    def test_the_case_sensitive_id_with_capitals_opens(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "Mixed")
        assert result.exit_code == 0, result.output
        assert [c[0] for c in desk.plat.attached_psmux] == ["Mixed"]

    def test_a_disabled_project_is_unknown(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "off")
        assert result.exit_code == 5
        assert _envelope(result)["error"]["details"]["reason"] == "unknown_session"

    def test_an_id_that_looks_like_an_option_is_data_after_the_separator(
        self, runner, desk
    ):
        result = _run(runner, desk.write(), "--json", "--", "-x")
        assert result.exit_code == 5  # not Click's usage error
        assert _envelope(result)["error"]["details"]["reason"] == "unknown_session"


class TestRefusals:
    def test_a_dead_session_is_refused_and_never_created(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "other")
        assert result.exit_code == 5
        error = _envelope(result)["error"]
        assert (error["code"], error["details"]["reason"]) == ("not_found", "not_live")
        # run_magent would have CREATED a fresh agent session for it.
        assert desk.plat.launched_psmux == []
        assert desk.plat.attached_psmux == []

    def test_a_cloud_pane_is_refused_by_name(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "cloudy")
        assert result.exit_code == 5
        error = _envelope(result)["error"]
        assert (error["code"], error["details"]["reason"]) == (
            "not_found",
            "cloud_pane",
        )
        assert desk.plat.attached_psmux == []

    def test_a_missing_folder_is_not_reported_as_opened(
        self, runner, desk, monkeypatch
    ):
        # `run_magent` prints "SKIP: ... not found" and still returns 0.
        monkeypatch.setattr(
            psmux, "live_sessions", lambda names, psmux=None, **k: list(names)
        )
        result = _run(runner, desk.write(), "--json", "--", "gone")
        assert result.exit_code == 3
        assert _envelope(result)["error"]["details"]["reason"] == "path_missing"
        assert desk.plat.attached_psmux == []

    def test_not_windows_is_unavailable(self, runner, desk, monkeypatch):
        plain = FakePlatform(supports_psmux=False)
        monkeypatch.setattr("magent.launch.get_platform", lambda: plain)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        error = _envelope(result)["error"]
        assert error["code"] == "unavailable"
        assert error["details"]["reason"] == "unsupported_platform"
        assert "Windows" in error["message"]

    def test_no_psmux_is_unavailable_not_a_silent_success(
        self, runner, desk, monkeypatch
    ):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        assert _envelope(result)["error"]["details"]["reason"] == "psmux_missing"
        assert desk.plat.attached_psmux == []

    def test_a_missing_wt_is_unavailable(self, runner, desk, monkeypatch):
        def _no_wt(*_a, **_k):
            raise FileNotFoundError(2, "The system cannot find the file specified")

        monkeypatch.setattr(desk.plat, "attach_psmux", _no_wt)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        assert _envelope(result)["error"]["details"]["reason"] == "launch_failed"

    def test_a_launch_that_returns_nonzero_is_unavailable(
        self, runner, desk, monkeypatch
    ):
        monkeypatch.setattr("magent.cli.open_cmd._open_one", lambda *a, **k: 2)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        error = _envelope(result)["error"]
        assert error["code"] == "unavailable"
        assert error["details"] == {"reason": "launch_failed", "launch_rc": 2}

    def test_a_non_interactive_logon_session_is_refused_not_handed_off(
        self, runner, desk, monkeypatch
    ):
        headless = FakePlatform(
            supports_psmux=True, interactive_session=False, supports_handoff=True
        )
        monkeypatch.setattr("magent.launch.get_platform", lambda: headless)
        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "refuse")
        monkeypatch.setattr("magent.env._cached_env", None)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        assert _envelope(result)["error"]["details"]["reason"] == "session0"
        assert headless.attached_psmux == []
        assert headless.handoffs == []  # a click never starts a scheduled task


class TestBrokenConfig:
    def test_an_unreadable_config_is_exit_1_with_an_object_error(self, runner, desk):
        cfg = desk.write()
        Path(cfg).write_text("{ this is not json", encoding="utf-8")
        result = _run(runner, cfg, "--json", "--", "caramel")
        assert result.exit_code == 1
        error = _envelope(result)["error"]
        assert isinstance(error, dict)  # the app trusts {code, message}, not a string
        assert error["code"] == "unavailable"
        assert error["details"]["reason"] == "invalid_config"
        assert desk.plat.attached_psmux == []

    def test_a_missing_config_is_exit_1_too(self, runner, desk):
        result = _run(
            runner, str(desk.tmp / "nope" / "magent.config.json"), "--json", "--", "x"
        )
        assert result.exit_code == 1
        error = _envelope(result)["error"]
        assert error["details"]["reason"] == "invalid_config"

    def test_the_error_code_is_in_the_closed_wire_vocabulary(self, runner, desk):
        from magent import wire

        cfg = desk.write()
        Path(cfg).write_text("[]", encoding="utf-8")
        result = _run(runner, cfg, "--json", "--", "caramel")
        code = _envelope(result)["error"]["code"]
        assert code in wire.STATUS


class TestNeverExitsTwo:
    """2 is Click's usage error -- the app's "this magent has no `open`"."""

    @pytest.mark.parametrize(
        "session", ["caramel", "other", "cloudy", "nope", "gone", "off"]
    )
    def test_no_outcome_of_open_is_exit_2(self, runner, desk, session):
        result = _run(runner, desk.write(), "--json", "--", session)
        assert result.exit_code in (0, 1, 3, 4, 5)

    def test_a_missing_argument_is_Clicks_own_usage_error(self, runner, desk):
        result = _run(runner, desk.write(), "--json")
        assert result.exit_code == 2  # the only way to get a 2, and not ours


class TestJsonStdoutIsOneEnvelope:
    def test_the_launch_paths_chatter_goes_to_stderr(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert result.stdout.count("\n") == 1  # exactly one line: the envelope
        json.loads(result.stdout)
        # run_magent's own human text did get printed -- on the other stream.
        assert "screen(s)" in result.stderr or "tile" in result.stderr

    def test_a_failure_prints_only_the_envelope_on_stdout(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "nope")
        assert result.stdout.count("\n") == 1
        assert _envelope(result)["ok"] is False

    def test_human_mode_errors_go_to_stderr(self, runner, desk):
        result = _run(runner, desk.write(), "nope")
        assert result.exit_code == 5
        assert result.stdout == ""
        assert "no configured local session" in result.stderr


class TestOpenStartsNoServerNoListenerNoSweep:
    """The safety pin. A click must not change machine-wide state: no serve
    ensure, no Alt+V listener (re)wiring (it kills and respawns a live one
    whose target differs), no psmux priority sweep. Every one of these tests
    fails if `open` stops passing `services=False`, or if a fourth effect is
    added to the phase without the switch."""

    def _nothing(self, desk) -> None:
        assert desk.side_effects == {"serve": [], "hotkey": [], "boost": []}

    def test_a_fresh_open_runs_none_of_the_three(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"]["opened"] is True
        assert [c[0] for c in desk.plat.attached_psmux] == [
            "caramel"
        ]  # real launch ran
        self._nothing(desk)

    def test_an_already_open_open_runs_none_of_the_three(self, runner, desk):
        desk.plat._windows["magent:caramel"] = 90
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"]["already_open"] is True
        self._nothing(desk)

    def test_a_refused_open_runs_none_of_the_three(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "other")
        assert result.exit_code == 5
        self._nothing(desk)

    def test_the_same_launch_through_new_open_still_runs_all_three(self, runner, desk):
        """Control: the spies work, and `magent new --open`'s path is intact."""
        from magent.cli.project_cmd import _open_only

        assert _open_only(Path(desk.write()), "caramel") == 0
        assert [len(desk.side_effects[k]) for k in ("serve", "hotkey", "boost")] == [
            1,
            1,
            1,
        ]


class TestTheAttachIsVerifiedNotAssumed:
    """Spawning the terminal proves nothing: psmux refuses a nested attach and
    the window closes ~0.1s later while the launch still returned 0. `open`
    snapshots psmux's own client list before the spawn and fails when no client
    that was not in it shows up."""

    def _list_clients_calls(self, desk) -> int:
        return sum(1 for c in desk.fake.calls() if "list-clients" in c)

    def test_a_client_on_the_first_poll_is_opened(self, runner, desk):
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result) == {
            "ok": True,
            "data": {"opened": True, "already_open": False},
        }
        # one baseline read before the spawn, one poll after it
        assert self._list_clients_calls(desk) == 2

    def test_a_client_on_a_later_poll_is_opened(self, runner, desk, monkeypatch):
        desk.behaviour["client"] = "late"
        monkeypatch.setattr(open_cmd, "ATTACH_VERIFY_TIMEOUT_S", 10.0)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": True, "already_open": False}
        assert self._list_clients_calls(desk) >= 3  # baseline + at least two polls

    def test_the_pseudo_client_of_a_fresh_session_is_not_an_attach(self, runner, desk):
        # list-clients shows a line BEFORE any attach (a detached session's own
        # pseudo-client); "at least one client" would call this a success.
        desk.behaviour["client"] = False
        assert len(desk.fake.clients()) == 1
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output

    def test_a_client_leaving_while_the_new_one_arrives_is_opened(self, runner, desk):
        # Same COUNT before and after: a count delta called this a failure.
        desk.fake.set_clients(["/dev/pts/0: remote", "/dev/pts/1: corpse"])
        desk.behaviour["client"] = "swap"
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": True, "already_open": False}

    def test_a_replaced_pseudo_client_is_opened(self, runner, desk):
        desk.behaviour["client"] = "replace"
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": True, "already_open": False}

    def test_a_client_leaving_with_nothing_arriving_is_exit_4(self, runner, desk):
        desk.fake.set_clients(["/dev/pts/0: remote", "/dev/pts/1: corpse"])
        desk.behaviour["client"] = "leave"
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        assert _envelope(result)["error"]["details"]["reason"] == "attach_timeout"

    def test_no_client_and_a_closed_window_is_exit_4_window_closed(self, runner, desk):
        desk.behaviour.update(client=False, window_survives=False)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        envelope = _envelope(result)
        assert envelope["ok"] is False
        error = envelope["error"]
        assert error["code"] == "unavailable"
        details = error["details"]
        assert details["reason"] == "window_closed"
        assert details["window_present"] is False
        assert details["inside_multiplexer"] is False
        assert details["waited_s"] == 0.3
        assert "closed" in error["message"]
        assert "inside a psmux" not in error["message"]
        # opened is never claimed, and the attach is NEVER retried
        assert "data" not in envelope
        assert [c[0] for c in desk.plat.attached_psmux] == ["caramel"]

    def test_no_client_and_a_window_still_up_is_attach_timeout(self, runner, desk):
        desk.behaviour["client"] = False
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        error = _envelope(result)["error"]
        assert error["details"]["reason"] == "attach_timeout"
        assert error["details"]["window_present"] is True
        assert [c[0] for c in desk.plat.attached_psmux] == ["caramel"]

    def test_run_from_inside_a_multiplexer_adds_the_hint(
        self, runner, desk, monkeypatch
    ):
        # The values are session names; only the FACT may reach the output.
        monkeypatch.setenv("PSMUX_SESSION", "private-session-name")
        monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
        desk.behaviour.update(client=False, window_survives=False)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        error = _envelope(result)["error"]
        assert error["details"]["inside_multiplexer"] is True
        assert "inside a psmux/tmux session" in error["message"]
        assert "launch it from outside one" in error["message"]
        assert "private-session-name" not in result.stdout + result.stderr
        assert "/tmp/tmux-1000" not in result.stdout + result.stderr

    @pytest.mark.parametrize("window_survives", [True, False])
    def test_the_message_fits_the_apps_200_character_clip(
        self, runner, desk, monkeypatch, window_survives
    ):
        monkeypatch.setenv("PSMUX_SESSION", "x")
        desk.behaviour.update(client=False, window_survives=window_survives)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert len(_envelope(result)["error"]["message"]) <= 200

    def test_human_mode_reports_the_failure_on_stderr(self, runner, desk):
        desk.behaviour.update(client=False, window_survives=False)
        result = _run(runner, desk.write(), "caramel")
        assert result.exit_code == 4
        # the launch's own chatter is on stdout in human mode; the verdict is not
        assert "OK" not in result.stdout
        assert "without attaching" in result.stderr

    def test_a_failure_prints_one_envelope_and_nothing_else_on_stdout(
        self, runner, desk
    ):
        desk.behaviour.update(client=False, window_survives=False)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.stdout.count("\n") == 1
        assert json.loads(result.stdout)["ok"] is False

    def test_the_deadline_is_overridable_through_the_env(
        self, runner, desk, monkeypatch
    ):
        monkeypatch.setenv("MAGENT_OPEN_ATTACH_TIMEOUT_S", "0.7")
        monkeypatch.setattr("magent.env._cached_env", None)
        desk.behaviour["client"] = False
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        assert _envelope(result)["error"]["details"]["waited_s"] == 0.7

    def test_a_psmux_that_cannot_list_clients_is_not_a_failed_window(
        self, runner, desk
    ):
        # No baseline to compare against: keep the launch's own verdict, and do
        # not poll a psmux that will not answer.
        desk.fake.set_clients_unreadable()
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": True, "already_open": False}
        assert self._list_clients_calls(desk) == 1

    def test_the_already_open_path_never_asks_psmux_for_clients(self, runner, desk):
        desk.plat._windows["magent:caramel"] = 91
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 0, result.output
        assert _envelope(result)["data"] == {"opened": False, "already_open": True}
        assert self._list_clients_calls(desk) == 0

    def test_a_launch_that_fails_is_not_also_waited_on(self, runner, desk, monkeypatch):
        monkeypatch.setattr("magent.cli.open_cmd._open_one", lambda *a, **k: 2)
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 3
        assert self._list_clients_calls(desk) == 1  # the baseline only


class TestClientListPrimitives:
    """`psmux.list_clients` / `new_clients` / `await_new_client`, the first and
    last against the real fake binary."""

    def test_lists_one_entry_per_non_empty_line_stripped(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        fake.set_clients(["/dev/pts/1: a ", "", "  /dev/pts/2: b"])
        assert psmux.list_clients("s", fake.path) == ("/dev/pts/1: a", "/dev/pts/2: b")
        fake.set_clients([])
        assert psmux.list_clients("s", fake.path) == ()

    def test_a_psmux_that_cannot_answer_is_none_never_empty(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        fake.set_clients_unreadable()
        assert psmux.list_clients("s", fake.path) is None

    def test_no_binary_is_none(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: None)
        assert psmux.list_clients("s") is None

    def test_it_names_the_socket(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        psmux.list_clients("my-socket", fake.path)
        assert fake.calls() == [["-L", "my-socket", "list-clients"]]

    def test_new_clients_is_a_multiset_difference(self):
        assert psmux.new_clients(["a", "b"], ["a", "b"]) == []
        assert psmux.new_clients(["a", "b"], ["a", "c"]) == ["c"]  # b left, c came
        assert psmux.new_clients(["a"], []) == []  # a left, nothing came
        assert psmux.new_clients(["a"], ["a", "a"]) == ["a"]  # two identical lines
        assert psmux.new_clients([], ["a"]) == ["a"]

    def test_await_returns_true_at_once_for_a_new_line(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        baseline = psmux.list_clients("s", fake.path)
        assert baseline is not None
        fake.add_client()
        assert psmux.await_new_client("s", baseline, fake.path, timeout_s=5.0)

    def test_await_is_false_while_the_list_is_unchanged(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        baseline = psmux.list_clients("s", fake.path)
        assert baseline is not None
        started = time.monotonic()
        assert not psmux.await_new_client(
            "s", baseline, fake.path, timeout_s=0.2, interval_s=0.01
        )
        assert time.monotonic() - started < 5.0  # bounded

    def test_a_client_leaving_while_another_arrives_still_counts(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        fake.set_clients(["/dev/pts/0: a", "/dev/pts/1: b"])
        baseline = psmux.list_clients("s", fake.path)
        assert baseline is not None
        fake.set_clients(["/dev/pts/0: a", "/dev/pts/2: new"])  # same COUNT
        assert psmux.await_new_client("s", baseline, fake.path, timeout_s=5.0)

    def test_a_client_leaving_alone_is_not_a_new_client(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        fake.set_clients(["/dev/pts/0: a", "/dev/pts/1: b"])
        baseline = psmux.list_clients("s", fake.path)
        assert baseline is not None
        fake.set_clients(["/dev/pts/0: a"])
        assert not psmux.await_new_client(
            "s", baseline, fake.path, timeout_s=0.1, interval_s=0.01
        )

    def test_await_checks_once_even_with_no_time(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        baseline = psmux.list_clients("s", fake.path)
        assert baseline is not None
        fake.add_client()
        assert psmux.await_new_client("s", baseline, fake.path, timeout_s=0.0)

    def test_await_treats_an_unanswering_psmux_as_not_yet(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        fake.set_clients_unreadable()
        assert not psmux.await_new_client(
            "s", (), fake.path, timeout_s=0.1, interval_s=0.01
        )


class TestTheAttachTimeoutIsClamped:
    """MAGENT_OPEN_ATTACH_TIMEOUT_S rides under the desktop app's 30 s kill, so
    it is clamped (not trusted) and a non-finite value is refused."""

    def _env(self, monkeypatch, value: str | None):
        if value is None:
            monkeypatch.delenv("MAGENT_OPEN_ATTACH_TIMEOUT_S", raising=False)
        else:
            monkeypatch.setenv("MAGENT_OPEN_ATTACH_TIMEOUT_S", value)
        return env.MagentEnv()

    def test_unset_is_none(self, monkeypatch):
        assert self._env(monkeypatch, None).open_attach_timeout_s is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("5", 5.0),
            ("0.5", 0.5),
            ("25", 25.0),
            ("0", env.OPEN_ATTACH_TIMEOUT_MIN_S),
            ("0.01", env.OPEN_ATTACH_TIMEOUT_MIN_S),
            ("-3", env.OPEN_ATTACH_TIMEOUT_MIN_S),
            ("26", env.OPEN_ATTACH_TIMEOUT_MAX_S),
            ("1e9", env.OPEN_ATTACH_TIMEOUT_MAX_S),
        ],
    )
    def test_finite_values_are_clamped_into_range(self, monkeypatch, raw, expected):
        assert self._env(monkeypatch, raw).open_attach_timeout_s == expected

    @pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "Infinity"])
    def test_a_non_finite_value_is_a_validation_error(self, monkeypatch, raw):
        with pytest.raises(ValidationError):
            self._env(monkeypatch, raw)

    def test_the_command_honours_the_clamp(self, runner, desk, monkeypatch):
        monkeypatch.setenv("MAGENT_OPEN_ATTACH_TIMEOUT_S", "0.01")
        monkeypatch.setattr("magent.env._cached_env", None)
        desk.behaviour["client"] = False
        result = _run(runner, desk.write(), "--json", "--", "caramel")
        assert result.exit_code == 4, result.output
        assert (
            _envelope(result)["error"]["details"]["waited_s"]
            == env.OPEN_ATTACH_TIMEOUT_MIN_S
        )


class TestNestingMarkerNames:
    def test_names_only_sorted_and_the_tmpdir_carve_out(self, monkeypatch):
        monkeypatch.setenv("PSMUX_SESSION", "value-is-private")
        monkeypatch.setenv("TMUX", "value-is-private")
        monkeypatch.setenv("TMUX_PANE", "%1")
        monkeypatch.setenv("TMUX_TMPDIR", "/somewhere")  # configuration, not a marker
        assert env.inherited_mux_nesting_markers() == [
            "PSMUX_SESSION",
            "TMUX",
            "TMUX_PANE",
        ]

    def test_empty_outside_a_multiplexer(self):
        assert env.inherited_mux_nesting_markers() == []


class TestTheCommandIsRegistered:
    def test_help_names_the_contract(self, runner):
        result = runner.invoke(cli.main, ["open", "--help"])
        assert result.exit_code == 0
        for needle in ("exact", "--json", "0 opened", "4 launched but", "5 not found"):
            assert needle in result.output.replace("\n", " ").replace("  ", " ")
