"""The cloud session's id and title: remembered, named on refusals, cleared.

`claude --cloud` prints "Created cloud session: <title>" once and the line
scrolls away. magent keeps what it saw (``cloud_state``), names it when a verb
is refused, and forgets it when the pane goes away. Nothing here touches a
real psmux or the real magent home (conftest redirects both).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from magent import agent_state, cli, cloud_state, control, fleet, launch, psmux
from magent.config import SCHEMA_VERSION, load_config

if TYPE_CHECKING:
    from pathlib import Path

CREATED = (
    "Created cloud session: Fix the login bug\n"
    "View: https://claude.ai/code/session_01AbCdEf?from=cli&m=0\n"
    "Resume with: claude --teleport session_01AbCdEf\n"
)
SHELL = "PS C:/work/api> "


def _pane(monkeypatch, text, *, timed_out=False):
    reads: list[str] = []

    def _read(name, psmux=None):
        reads.append(name)
        return SimpleNamespace(timed_out=timed_out, text=text)

    monkeypatch.setattr("magent.psmux.read_pane", _read)
    return reads


def _cloud_cfg(tmp_config, tmp_path: Path) -> str:
    folder = tmp_path / "api"
    folder.mkdir(exist_ok=True)
    return tmp_config(
        {
            "version": SCHEMA_VERSION,
            "settings": {"psmux": True, "uploadServer": False},
            "projects": [
                {
                    "path": str(folder),
                    "node": "cloud",
                    "cloudTask": "Fix the login bug",
                }
            ],
        }
    )


class TestTheSavedRecord:
    def test_save_load_clear_round_trip(self):
        assert cloud_state.load("api") is None
        cloud_state.save("api", "Fix it", "session_A")
        assert cloud_state.load("api") == ("Fix it", "session_A")
        cloud_state.clear("api")
        assert cloud_state.load("api") is None
        cloud_state.clear("api")  # clearing nothing is fine

    def test_the_record_carries_title_id_and_when_it_was_seen(self):
        cloud_state.save("api", "Fix it", "session_A")
        [path] = (agent_state.STATE_DIR / cloud_state.SUBDIR).glob("*.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert (data["title"], data["session_id"]) == ("Fix it", "session_A")
        assert isinstance(data["seen_at"], float)

    def test_it_is_written_atomically_with_no_temp_left_behind(self):
        cloud_state.save("api", "Fix it", "session_A")
        files = list((agent_state.STATE_DIR / cloud_state.SUBDIR).iterdir())
        assert [f.suffix for f in files] == [".json"]

    def test_sessions_are_kept_apart(self):
        cloud_state.save("api", "A", "session_A")
        cloud_state.save("web", "B", "session_B")
        cloud_state.clear("api")
        assert cloud_state.load("web") == ("B", "session_B")

    def test_a_damaged_record_is_no_record(self):
        cloud_state.save("api", "A", "session_A")
        [path] = (agent_state.STATE_DIR / cloud_state.SUBDIR).glob("*.json")
        path.write_text("{not json", encoding="utf-8")
        assert cloud_state.load("api") is None

    def test_the_agent_state_listing_never_sees_it(self):
        cloud_state.save("api", "A", "session_A")
        assert agent_state.all_session_states() == []


class TestReadingThePane:
    def test_a_seen_line_is_saved(self, monkeypatch):
        _pane(monkeypatch, CREATED)
        assert fleet.read_cloud_created("api") == (
            "Fix the login bug",
            "session_01AbCdEf",
        )
        assert cloud_state.load("api") == ("Fix the login bug", "session_01AbCdEf")

    def test_the_record_answers_when_the_line_has_scrolled_off(self, monkeypatch):
        cloud_state.save("api", "Fix the login bug", "session_01AbCdEf")
        _pane(monkeypatch, SHELL)
        assert fleet.read_cloud_created("api") == (
            "Fix the login bug",
            "session_01AbCdEf",
        )

    def test_the_record_answers_when_the_pane_cannot_be_read(self, monkeypatch):
        cloud_state.save("api", "T", "session_A")
        _pane(monkeypatch, "", timed_out=True)
        assert fleet.read_cloud_created("api") == ("T", "session_A")

    def test_nothing_seen_and_nothing_saved_is_none(self, monkeypatch):
        _pane(monkeypatch, SHELL)
        assert fleet.read_cloud_created("api") is None
        assert cloud_state.load("api") is None

    def test_a_fresh_line_with_another_id_replaces_the_record(self, monkeypatch):
        cloud_state.save("api", "Old", "session_OLD")
        _pane(monkeypatch, CREATED)
        assert fleet.read_cloud_created("api") == (
            "Fix the login bug",
            "session_01AbCdEf",
        )
        assert cloud_state.load("api") == ("Fix the login bug", "session_01AbCdEf")

    def test_a_line_without_an_id_does_not_blank_a_saved_id(self, monkeypatch):
        cloud_state.save("api", "Fix the login bug", "session_01AbCdEf")
        _pane(monkeypatch, "Created cloud session: Fix the login bug\n")
        assert fleet.read_cloud_created("api") == (
            "Fix the login bug",
            "session_01AbCdEf",
        )
        assert cloud_state.load("api") == ("Fix the login bug", "session_01AbCdEf")

    def test_prefer_saved_skips_the_capture_when_an_id_is_known(self, monkeypatch):
        cloud_state.save("api", "T", "session_A")
        reads = _pane(monkeypatch, CREATED)
        assert fleet.read_cloud_created("api", prefer_saved=True) == ("T", "session_A")
        assert reads == []

    def test_prefer_saved_falls_back_to_the_pane(self, monkeypatch):
        reads = _pane(monkeypatch, CREATED)
        got = fleet.read_cloud_created("api", prefer_saved=True)
        assert got == ("Fix the login bug", "session_01AbCdEf")
        assert reads == ["api"]


class TestTheRefusalNamesTheSession:
    def test_a_known_id_is_in_the_message_and_the_details(self, monkeypatch):
        _pane(monkeypatch, CREATED)
        err = control.cloud_conflict("api")
        assert err.code == "conflict"
        assert err.details == {
            "reason": "cloud",
            "cloud_session_id": "session_01AbCdEf",
            "cloud_session_title": "Fix the login bug",
        }
        assert "(Fix the login bug, session_01AbCdEf)" in err.message
        assert "open it at https://claude.ai/code/session_01AbCdEf" in err.message

    def test_the_saved_record_is_asked_before_the_pane(self, monkeypatch):
        cloud_state.save("api", "Saved title", "session_SAVED")
        reads = _pane(monkeypatch, CREATED)
        err = control.cloud_conflict("api")
        assert err.details["cloud_session_id"] == "session_SAVED"
        assert reads == []

    def test_an_unknown_id_is_null_and_the_message_is_unchanged(self, monkeypatch):
        _pane(monkeypatch, SHELL)
        err = control.cloud_conflict("api")
        assert err.details == {
            "reason": "cloud",
            "cloud_session_id": None,
            "cloud_session_title": None,
        }
        assert err.message == (
            "api runs on a cloud session; it cannot be driven from this host"
        )

    def test_an_unreadable_pane_never_fails_the_refusal(self, monkeypatch):
        def _boom(*_a, **_k):
            raise RuntimeError("psmux fell over")

        monkeypatch.setattr("magent.fleet.read_cloud_created", _boom)
        err = control.cloud_conflict("api")
        assert err.details["cloud_session_id"] is None
        assert err.message.startswith("api runs on a cloud session;")

    def test_a_title_with_no_id_is_named_without_a_link(self, monkeypatch):
        _pane(monkeypatch, "Created cloud session: Only a title\n")
        err = control.cloud_conflict("api")
        assert "(Only a title)" in err.message
        assert "claude.ai" not in err.message
        assert err.details["cloud_session_id"] is None

    def test_json_send_carries_the_saved_id(
        self, runner, monkeypatch, tmp_config, tmp_path
    ):
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            "magent.psmux.live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        _pane(monkeypatch, SHELL)
        cloud_state.save("api", "Fix the login bug", "session_01AbCdEf")
        result = runner.invoke(
            cli.main,
            [
                "--config",
                _cloud_cfg(tmp_config, tmp_path),
                "send",
                "api",
                "hi",
                "--json",
            ],
        )
        assert result.exit_code == 2
        details = json.loads(result.stdout)["error"]["details"]
        assert details["cloud_session_id"] == "session_01AbCdEf"
        assert details["cloud_session_title"] == "Fix the login bug"

    def test_the_human_send_refusal_names_and_links_it(
        self, runner, monkeypatch, tmp_config, tmp_path
    ):
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            "magent.psmux.live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        _pane(monkeypatch, SHELL)
        cloud_state.save("api", "Fix the login bug", "session_01AbCdEf")
        result = runner.invoke(
            cli.main,
            ["--config", _cloud_cfg(tmp_config, tmp_path), "send", "api", "hi"],
        )
        assert result.exit_code == 2
        assert "(Fix the login bug, session_01AbCdEf)" in result.stderr
        assert "https://claude.ai/code/session_01AbCdEf" in result.stderr


class TestTeardownForgetsIt:
    def test_stop_sessions_clears_the_sessions_it_stopped(self, monkeypatch):
        alive = {"api", "web"}
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            psmux, "kill_server", lambda name, psmux=None: alive.discard(name) or True
        )
        monkeypatch.setattr(
            psmux,
            "live_sessions",
            lambda names, psmux=None, **kw: [n for n in names if n in alive],
        )
        cloud_state.save("api", "A", "session_A")
        cloud_state.save("web", "B", "session_B")
        cloud_state.save("other", "C", "session_C")
        assert psmux.stop_sessions(["api", "web"]) == (["api", "web"], [])
        assert cloud_state.load("api") is None
        assert cloud_state.load("web") is None
        assert cloud_state.load("other") == ("C", "session_C")

    def test_a_survivor_keeps_its_record(self, monkeypatch):
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux.time, "sleep", lambda _s: None)
        monkeypatch.setattr(psmux, "kill_server", lambda name, psmux=None: True)
        monkeypatch.setattr(
            psmux, "live_sessions", lambda names, psmux=None, **kw: list(names)
        )
        cloud_state.save("api", "A", "session_A")
        assert psmux.stop_sessions(["api"]) == ([], ["api"])
        assert cloud_state.load("api") == ("A", "session_A")

    def _bring_up(self, monkeypatch, fake_platform, cfg_path, *, live):
        monkeypatch.setattr("magent.platform.get_platform", lambda: fake_platform)
        monkeypatch.setattr("magent.launch.cloud_refusal", lambda config, sid: None)
        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(
            psmux,
            "live_sessions",
            lambda names, psmux=None, **kw: list(names) if live else [],
        )
        monkeypatch.setattr(psmux, "launch_verified", lambda plat, wins: {})
        return psmux.bring_up(load_config(cfg_path))

    def test_creating_a_new_cloud_pane_clears_the_old_record(
        self, monkeypatch, fake_platform, tmp_config, tmp_path
    ):
        cloud_state.save("api", "Old", "session_OLD")
        up, failed = self._bring_up(
            monkeypatch,
            fake_platform,
            _cloud_cfg(tmp_config, tmp_path),
            live=False,
        )
        assert (up, failed) == (["api"], {})
        assert cloud_state.load("api") is None

    def test_a_cloud_pane_that_is_already_live_keeps_its_record(
        self, monkeypatch, fake_platform, tmp_config, tmp_path
    ):
        cloud_state.save("api", "Live", "session_LIVE")
        self._bring_up(
            monkeypatch,
            fake_platform,
            _cloud_cfg(tmp_config, tmp_path),
            live=True,
        )
        assert cloud_state.load("api") == ("Live", "session_LIVE")


class TestStartReturnsTheTrustNotes:
    @pytest.fixture
    def cfg(self, tmp_config, tmp_path, monkeypatch):
        from tests.unit._fake_psmux import make_fake_psmux

        fake = make_fake_psmux(tmp_path, live=[])
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
        return _cloud_cfg(tmp_config, tmp_path)

    def _start(self, cfg, monkeypatch):
        monkeypatch.setattr(
            launch,
            "bring_up_psmux_quiet",
            lambda *a, **k: launch.BringUp(
                created=["api"], local_failed={}, node_outcomes=[]
            ),
        )
        monkeypatch.setattr(launch, "cloud_refusal", lambda config, sid: None)
        return control.start(cfg, ["api"])

    def _trust(self, tmp_path, monkeypatch, projects):
        profile = tmp_path / "claude-profile"
        profile.mkdir()
        (profile / ".claude.json").write_text(
            json.dumps({"projects": projects}), encoding="utf-8"
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
        return profile / ".claude.json"

    def test_a_never_trusted_folder_gets_a_note(self, cfg, tmp_path, monkeypatch):
        trust = self._trust(tmp_path, monkeypatch, {})
        before = trust.read_bytes()
        result = self._start(cfg, monkeypatch)
        assert result.started == ["api"]
        assert set(result.trust_notes) == {"api"}
        assert "has not trusted" in result.trust_notes["api"]
        assert trust.read_bytes() == before  # read-only

    def test_a_trusted_folder_gets_none(self, cfg, tmp_path, monkeypatch):
        key = str(tmp_path / "api").replace("\\", "/")
        self._trust(tmp_path, monkeypatch, {key: {"hasTrustDialogAccepted": True}})
        assert self._start(cfg, monkeypatch).trust_notes == {}

    def test_an_unreadable_trust_file_gives_none(self, cfg, tmp_path, monkeypatch):
        assert self._start(cfg, monkeypatch).trust_notes == {}

    def test_the_route_carries_the_notes(self, cfg, tmp_path, monkeypatch):
        from magent import wire

        self._trust(tmp_path, monkeypatch, {})
        result = self._start(cfg, monkeypatch)
        wired = wire.to_wire(result)
        assert isinstance(wired, dict)
        assert "api" in wired["trust_notes"]
