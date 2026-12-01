"""The two things Windows Terminal does with a fragment that magent has to
answer for (measured on Windows Terminal 1.25):

* a RUNNING Terminal never sees a fragment written after it started, so a sync
  that changed the fragment bumps settings.json's timestamp (never its bytes)
  and waits, bounded, for the Terminal to record the profiles -- and ``-p`` is
  passed only for the ones it confirmed;
* loading a fragment makes the Terminal write a stub per profile into
  settings.json, which nothing removes, so magent removes the stubs of the
  profiles it drops -- exactly those, through ``wt_keys``'s writer.

Every settings.json here is a tmp file behind the ``wt_profiles.settings_path``
seam and every "Terminal" is a fake behind ``wt_profiles.terminal_running``;
the conftest guard answers None/False for both everywhere else.
"""

from __future__ import annotations

import json
import os
import zlib
from typing import TYPE_CHECKING

import pytest

from magent import cli, wt_keys, wt_profiles
from magent.cli import doctor
from magent.wt_profiles import IconSpec
from tests.conftest import FakePlatform

if TYPE_CHECKING:
    from pathlib import Path

OLD_NS = 1_600_000_000 * 1_000_000_000  # a fixed past mtime, so a bump shows


def _stub(name: str, source: str = "magent", **extra: object) -> dict[str, object]:
    return {
        "guid": f"{{00000000-0000-0000-0000-{zlib.crc32(name.encode()):012d}}}",
        "hidden": True,
        "name": name,
        "source": source,
        **extra,
    }


def _settings_doc(*stubs: dict[str, object]) -> dict[str, object]:
    return {
        "defaultProfile": "{61c54bbd-c2c6-5271-96e7-009a87ff44bf}",
        "profiles": {
            "defaults": {"font": {"face": "Cascadia Mono"}},
            "list": [
                {"name": "Windows PowerShell", "guid": "{61c54bbd}"},
                *stubs,
            ],
        },
        "actions": [],
    }


class FakeTerminal:
    """A Windows Terminal that, while ``running``, records a stub for every
    fragment profile once settings.json's timestamp has moved since it last
    looked (the reload trigger measured on the real one) -- or never, when
    ``responsive`` is False."""

    def __init__(self, path: Path, *, running: bool = True, responsive: bool = True):
        self.path = path
        self.running = running
        self.responsive = responsive
        self.sleeps = 0
        self.bytes_at_first_poll: bytes | None = None
        self.seen_mtime = path.stat().st_mtime_ns

    def poll(self, _seconds: float) -> None:
        self.sleeps += 1
        if self.bytes_at_first_poll is None:
            self.bytes_at_first_poll = self.path.read_bytes()
        mtime = self.path.stat().st_mtime_ns
        if not self.responsive or mtime == self.seen_mtime:
            return
        doc = json.loads(self.path.read_text("utf-8"))
        have = wt_keys.fragment_stub_names(doc, "magent")
        for p in wt_profiles.read_fragment():
            if p.name not in have:
                doc["profiles"]["list"].append(_stub(p.name))
        self.path.write_text(json.dumps(doc, indent=4), encoding="utf-8")
        self.seen_mtime = self.path.stat().st_mtime_ns


@pytest.fixture(autouse=True)
def _icons_on(monkeypatch):
    monkeypatch.setenv("MAGENT_WT_ICONS", "1")
    monkeypatch.setattr("magent.env._cached_env", None)


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "LocalState" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps(_settings_doc(), indent=4), encoding="utf-8")
    os.utime(path, ns=(OLD_NS, OLD_NS))
    monkeypatch.setattr("magent.wt_profiles.settings_path", lambda: path)
    return path


@pytest.fixture
def terminal(settings, monkeypatch) -> FakeTerminal:
    fake = FakeTerminal(settings)
    monkeypatch.setattr("magent.wt_profiles.terminal_running", lambda: fake.running)
    monkeypatch.setattr("magent.wt_profiles.time.sleep", fake.poll)
    monkeypatch.setattr("magent.wt_profiles.RELOAD_WAIT_S", 0.2)
    monkeypatch.setattr("magent.wt_profiles.RELOAD_POLL_S", 0.0)
    return fake


def _spec(key: str) -> IconSpec:
    return IconSpec(key, key, "#336699")


def _stubs(path: Path) -> list[dict[str, object]]:
    return json.loads(path.read_text("utf-8"))["profiles"]["list"]


# --- the reload nudge ---------------------------------------------------------


class TestNoRunningTerminal:
    def test_nothing_is_bumped_and_the_profile_is_passed(self, terminal, settings):
        terminal.running = False
        before = settings.read_bytes()
        wt_profiles.sync([_spec("api")])
        assert settings.stat().st_mtime_ns == OLD_NS
        assert settings.read_bytes() == before
        assert terminal.sleeps == 0
        # A cold start loads the fragment before it opens the tab.
        assert wt_profiles.profile_for("api") == "magent: api"

    def test_no_settings_file_means_nothing_to_wait_for(self, monkeypatch):
        monkeypatch.setattr("magent.wt_profiles.terminal_running", lambda: True)
        wt_profiles.sync([_spec("api")])
        assert wt_profiles.profile_for("api") == "magent: api"


class TestARunningTerminalIsMadeToReload:
    def test_a_changed_fragment_bumps_only_the_timestamp(self, terminal, settings):
        before = settings.read_bytes()
        wt_profiles.sync([_spec("api")])
        # What the Terminal saw when it was nudged: the same bytes, a new mtime.
        assert terminal.bytes_at_first_poll == before
        assert settings.stat().st_mtime_ns > OLD_NS

    def test_the_profile_is_passed_once_the_stub_appears(self, terminal, settings):
        wt_profiles.sync([_spec("api"), _spec("web")])
        names = {s["name"] for s in _stubs(settings)}
        assert {"magent: api", "magent: web"} <= names
        assert wt_profiles.profile_for("api") == "magent: api"
        assert wt_profiles.profile_for("web") == "magent: web"

    def test_a_stub_already_there_needs_no_wait(self, terminal, settings):
        wt_profiles.sync([_spec("api")])
        settings.write_text(settings.read_text("utf-8"), encoding="utf-8")
        os.utime(settings, ns=(OLD_NS, OLD_NS))
        sleeps = terminal.sleeps
        wt_profiles.sync([_spec("api")])  # fragment unchanged, stub present
        assert terminal.sleeps == sleeps
        assert settings.stat().st_mtime_ns == OLD_NS  # not even a bump
        assert wt_profiles.profile_for("api") == "magent: api"

    def test_an_unchanged_fragment_with_a_missing_stub_still_nudges(
        self, terminal, settings
    ):
        # Written while no Terminal ran; one has started since, without it.
        terminal.running = False
        wt_profiles.sync([_spec("api")])
        terminal.running = True
        wt_profiles.sync([_spec("api")])
        assert settings.stat().st_mtime_ns > OLD_NS
        assert "magent: api" in {s["name"] for s in _stubs(settings)}
        assert wt_profiles.profile_for("api") == "magent: api"


class TestATerminalThatNeverReloads:
    def test_times_out_and_passes_no_profile(self, terminal, settings):
        terminal.responsive = False
        before = settings.read_bytes()
        wt_profiles.sync([_spec("api")])
        assert terminal.sleeps > 0
        assert wt_profiles.profile_for("api") is None  # default icon, no -p
        assert settings.read_bytes() == before  # still only the timestamp

    def test_the_wait_is_paid_once_per_launch(self, terminal):
        terminal.responsive = False
        wt_profiles.sync([_spec("api")])
        sleeps = terminal.sleeps
        wt_profiles.sync([_spec("web")])
        assert terminal.sleeps == sleeps
        assert wt_profiles.profile_for("web") is None

    def test_a_new_launch_tries_again(self, terminal):
        terminal.responsive = False
        wt_profiles.sync([_spec("api")])
        wt_profiles.begin_launch()
        terminal.responsive = True
        wt_profiles.sync([_spec("api")])
        assert wt_profiles.profile_for("api") == "magent: api"

    def test_an_unbumpable_file_costs_only_the_icon(self, terminal, monkeypatch):
        def refuse(*_a: object, **_k: object) -> None:
            raise PermissionError("locked")

        monkeypatch.setattr("magent.wt_profiles.os.utime", refuse)
        result = wt_profiles.sync([_spec("api")])
        assert result.error is None
        assert wt_profiles.profile_for("api") is None


# --- stub cleanup: the writer -------------------------------------------------


class TestRemoveFragmentStubs:
    def test_removes_exactly_the_named_magent_stubs(self, tmp_path):
        path = tmp_path / "settings.json"
        doc = _settings_doc(
            _stub("magent: old"),
            _stub("magent: keep"),
            _stub("magent: old", source="someone-else"),
            _stub("Ubuntu", source="Windows.Terminal.Wsl"),
        )
        path.write_text(json.dumps(doc, indent=4), encoding="utf-8")
        original = path.read_bytes()

        report = wt_keys.remove_fragment_stubs(
            path, "magent", frozenset({"magent: old"}), now=0
        )

        assert report.removed == ["magent: old"]
        after = json.loads(path.read_text("utf-8"))
        expected = _settings_doc(
            _stub("magent: keep"),
            _stub("magent: old", source="someone-else"),
            _stub("Ubuntu", source="Windows.Terminal.Wsl"),
        )
        assert after == expected  # every other entry and key exactly as it was
        assert report.backup is not None
        assert report.backup.read_bytes() == original

    def test_none_removes_every_magent_stub_and_nothing_else(self, tmp_path):
        path = tmp_path / "settings.json"
        doc = _settings_doc(
            _stub("magent: a"),
            _stub("magent: b"),
            _stub("x", source="magentic"),
        )
        path.write_text(json.dumps(doc), encoding="utf-8")
        report = wt_keys.remove_fragment_stubs(path, "magent", None, now=0)
        assert sorted(report.removed) == ["magent: a", "magent: b"]
        names = {
            e["name"] for e in json.loads(path.read_text("utf-8"))["profiles"]["list"]
        }
        assert names == {"Windows PowerShell", "x"}

    def test_nothing_to_remove_writes_nothing(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(_settings_doc()), encoding="utf-8")
        before = path.read_bytes()
        report = wt_keys.remove_fragment_stubs(path, "magent", None, now=0)
        assert report.removed == [] and report.backup is None
        assert path.read_bytes() == before
        assert list(tmp_path.iterdir()) == [path]

    def test_a_jsonc_file_is_refused_untouched(self, tmp_path):
        path = tmp_path / "settings.json"
        text = (
            '{\n  // my comment\n  "profiles": {"list": ['
            '{"name": "magent: a", "source": "magent"},]}\n}\n'
        )
        path.write_text(text, encoding="utf-8")
        with pytest.raises(wt_keys.SettingsParseError) as info:
            wt_keys.remove_fragment_stubs(path, "magent", None, now=0)
        assert info.value.maybe_jsonc
        assert path.read_text("utf-8") == text
        assert list(tmp_path.iterdir()) == [path]  # no backup either

    def test_the_oldest_schema_bare_profiles_array(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(
            json.dumps({"profiles": [_stub("magent: a"), {"name": "cmd"}]}),
            encoding="utf-8",
        )
        report = wt_keys.remove_fragment_stubs(path, "magent", None, now=0)
        assert report.removed == ["magent: a"]
        assert json.loads(path.read_text("utf-8")) == {"profiles": [{"name": "cmd"}]}

    def test_two_cleanups_in_one_second_keep_both_backups(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(
            json.dumps(_settings_doc(_stub("magent: a"), _stub("magent: b"))),
            encoding="utf-8",
        )
        first = wt_keys.remove_fragment_stubs(
            path, "magent", frozenset({"magent: a"}), now=0
        )
        second = wt_keys.remove_fragment_stubs(path, "magent", None, now=0)
        assert first.backup != second.backup
        assert first.backup is not None and first.backup.is_file()
        assert "magent: a" in first.backup.read_text("utf-8")


class TestLenientRead:
    def test_reads_past_comments_and_trailing_commas(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(
            '{\n  // a comment\n  "u": "http://x//y /* not a comment */",\n'
            '  /* block */ "profiles": {"list": [{"name": "magent: a", '
            '"source": "magent",},],},\n}\n',
            encoding="utf-8",
        )
        doc = wt_keys.read_settings_lenient(path)
        assert doc is not None
        assert doc["u"] == "http://x//y /* not a comment */"
        assert wt_keys.fragment_stub_names(doc, "magent") == {"magent: a"}

    def test_unreadable_is_none(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text("{ nope", encoding="utf-8")
        assert wt_keys.read_settings_lenient(path) is None
        assert wt_keys.read_settings_lenient(tmp_path / "missing.json") is None


# --- stub cleanup: when magent drops profiles ---------------------------------


class TestDroppedProfilesLoseTheirStubs:
    def test_an_evicted_profile_loses_its_stub_and_only_it(
        self, terminal, settings, monkeypatch
    ):
        monkeypatch.setattr("magent.wt_profiles.MAX_PROFILES", 2)
        wt_profiles.sync([_spec("a"), _spec("b")])
        # Somebody else's stub that happens to share a name stays put.
        doc = json.loads(settings.read_text("utf-8"))
        doc["profiles"]["list"].append(_stub("magent: a", source="other"))
        settings.write_text(json.dumps(doc), encoding="utf-8")

        result = wt_profiles.sync([_spec("c")])

        assert result.dropped == ("magent: a",)
        stubs = _stubs(settings)
        magent = {s["name"] for s in stubs if s.get("source") == "magent"}
        assert magent == {"magent: b", "magent: c"}
        assert {"name": "magent: a", "source": "other"}.items() <= next(
            s for s in stubs if s.get("source") == "other"
        ).items()
        assert list(settings.parent.glob("settings.json.magent-*.bak"))

    def test_a_jsonc_settings_file_keeps_its_stubs(self, settings, monkeypatch):
        monkeypatch.setattr("magent.wt_profiles.MAX_PROFILES", 1)
        text = (
            '{\n  // mine\n  "profiles": {"list": ['
            '{"name": "magent: a", "source": "magent"}]}\n}\n'
        )
        settings.write_text(text, encoding="utf-8")
        wt_profiles.sync([_spec("a")])
        wt_profiles.sync([_spec("b")])  # evicts a
        assert settings.read_text("utf-8") == text
        status = wt_profiles.stub_status()
        assert status.leftover == {"magent: a"}
        assert status.refusal == wt_profiles.JSONC_REFUSAL

    def test_turning_icons_off_removes_every_magent_stub(self, settings):
        wt_profiles.sync([_spec("a")])
        doc = json.loads(settings.read_text("utf-8"))
        doc["profiles"]["list"] += [_stub("magent: a"), _stub("Ubuntu", "Wsl")]
        settings.write_text(json.dumps(doc), encoding="utf-8")

        wt_profiles.sync([], setting=False)

        names = {s["name"] for s in _stubs(settings)}
        assert names == {"Windows PowerShell", "Ubuntu"}
        assert wt_profiles.fragment_dir() is not None
        assert not wt_profiles.fragment_dir().exists()

    def test_the_kill_switch_touches_no_stub(self, settings, monkeypatch):
        settings.write_text(
            json.dumps(_settings_doc(_stub("magent: a"))), encoding="utf-8"
        )
        before = settings.read_bytes()
        monkeypatch.setenv("MAGENT_WT_ICONS", "0")
        monkeypatch.setattr("magent.env._cached_env", None)
        wt_profiles.sync([], setting=False)
        assert settings.read_bytes() == before


# --- the surfaces -------------------------------------------------------------


@pytest.fixture
def on_wt(monkeypatch):
    monkeypatch.setattr(
        "magent.platform.get_platform",
        lambda: FakePlatform(supports_wt_profiles=True, supports_wt_keybindings=True),
    )


class TestTheSurfaces:
    def test_remove_clears_the_stubs_too(self, runner, on_wt, settings):
        wt_profiles.sync([_spec("a")])
        settings.write_text(
            json.dumps(_settings_doc(_stub("magent: a"), _stub("x", "other"))),
            encoding="utf-8",
        )
        result = runner.invoke(cli.main, ["terminal", "icons", "--remove"])
        assert result.exit_code == 0
        assert "Removed 1 magent stub(s)" in result.stdout
        assert {s["name"] for s in _stubs(settings)} == {"Windows PowerShell", "x"}

    def test_remove_with_no_fragment_still_clears_leftover_stubs(
        self, runner, on_wt, settings
    ):
        settings.write_text(
            json.dumps(_settings_doc(_stub("magent: a"))), encoding="utf-8"
        )
        result = runner.invoke(cli.main, ["terminal", "icons", "--remove"])
        assert "Removed 1 magent stub(s)" in result.stdout
        assert "Nothing to remove" not in result.stdout

    def test_remove_says_why_a_jsonc_file_kept_its_stubs(self, runner, on_wt, settings):
        settings.write_text(
            '{ // c\n "profiles": {"list": [{"name": "magent: a", "source": "magent"}]}}',
            encoding="utf-8",
        )
        result = runner.invoke(cli.main, ["terminal", "icons", "--remove"])
        assert "Left the magent stubs" in result.stdout
        assert "comments or trailing commas" in result.stdout

    def test_status_counts_stubs_and_flags_leftovers(self, runner, on_wt, settings):
        wt_profiles.sync([_spec("a")])
        settings.write_text(
            json.dumps(_settings_doc(_stub("magent: a"), _stub("magent: gone"))),
            encoding="utf-8",
        )
        result = runner.invoke(cli.main, ["terminal", "icons"])
        assert "2 stub(s) Windows Terminal keeps" in result.stdout
        assert "1 stub(s) for profiles magent no longer has" in result.stdout
        assert "magent terminal icons --remove" in result.stdout

    def test_doctor_warns_only_about_stubs_magent_may_not_remove(
        self, monkeypatch, settings
    ):
        monkeypatch.setattr(
            "magent.platform.get_platform",
            lambda: FakePlatform(supports_wt_profiles=True),
        )
        wt_profiles.sync([_spec("a")])
        settings.write_text(
            json.dumps(_settings_doc(_stub("magent: gone"))), encoding="utf-8"
        )
        assert doctor._check_wt_icons(None)[0] == doctor.OK
        settings.write_text(
            '{ // c\n "profiles": {"list": [{"name": "magent: gone", "source": "magent"}]}}',
            encoding="utf-8",
        )
        level, detail = doctor._check_wt_icons(None)
        assert level == doctor.WARN
        assert "leftover magent stub" in detail
