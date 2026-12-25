"""projects + config_io: validated, backed-up, atomic config writes."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

import pytest

from magent import config_io, control, launch, projects, psmux
from magent.lockfile import LockHeld, persistent_lock
from tests.unit._fake_psmux import make_fake_psmux


class _OneInstant(datetime):
    """A clock stuck on one microsecond, as Windows' can be between calls."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 10, 15, 12, 0, 0, tzinfo=tz)


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "magent.config.json"
    path.write_text(
        json.dumps(
            {
                "version": 4,
                "projects": [
                    {"path": "work/api", "group": "WORK"},
                    {"path": "work/web", "title": "Site", "enabled": False},
                ],
                "settings": {"someFutureKey": {"kept": True}},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


class TestConfigIo:
    def test_save_round_trips_unknown_keys(self, cfg):
        data = config_io.load_raw(cfg)
        config_io.save(cfg, data)
        assert config_io.load_raw(cfg)["settings"] == {"someFutureKey": {"kept": True}}

    def test_invalid_content_leaves_the_file_byte_identical(self, cfg):
        before = cfg.read_bytes()
        with pytest.raises(config_io.ConfigWriteError):
            config_io.save(cfg, {"projects": "not a list"})
        assert cfg.read_bytes() == before
        assert not list(config_io.backups_dir().glob("config-*.json"))

    def test_a_crash_before_the_swap_leaves_the_old_file(self, cfg, monkeypatch):
        before = cfg.read_bytes()

        def _crash(_src, _dst):
            raise OSError("power cut")

        monkeypatch.setattr(os, "replace", _crash)
        with pytest.raises(OSError, match="power cut"):
            config_io.write_atomic(cfg, {"version": 4, "projects": []})
        assert cfg.read_bytes() == before
        assert not list(cfg.parent.glob("*.tmp"))

    def test_every_save_backs_up_the_previous_file(self, cfg):
        before = cfg.read_bytes()
        config_io.save(cfg, config_io.load_raw(cfg))
        [backup] = config_io.backups_dir().glob("config-*.json")
        assert backup.read_bytes() == before

    def test_backups_keep_only_the_newest(self, cfg):
        for _ in range(5):
            config_io.backup(cfg, keep=3)
        assert len(list(config_io.backups_dir().glob("config-*.json"))) == 3

    def test_backups_sort_in_the_order_they_were_made(self, cfg):
        made = [config_io.backup(cfg, keep=10) for _ in range(5)]
        assert made == sorted(made)
        assert sorted(config_io.backups_dir().glob("config-*.json")) == made

    def test_one_clock_tick_never_overwrites_a_backup(self, cfg, monkeypatch):
        # Windows' clock can return the same microsecond twice in a row; the
        # second backup used to land on the first one's name and replace it.
        monkeypatch.setattr(config_io, "datetime", _OneInstant)
        made = []
        for n in range(5):
            cfg.write_text(json.dumps({"version": 4, "n": n}), encoding="utf-8")
            made.append(config_io.backup(cfg, keep=10))
        assert len(set(made)) == 5
        assert made == sorted(made)
        assert sorted(config_io.backups_dir().glob("config-*.json")) == made
        written = [json.loads(p.read_text(encoding="utf-8"))["n"] for p in made]
        assert written == [0, 1, 2, 3, 4]

    def test_a_name_another_process_took_is_stepped_past(self, cfg, monkeypatch):
        # The exclusive create is the cross-process half: a file that appears
        # between the newest-stamp read and the write is never replaced.
        monkeypatch.setattr(config_io, "datetime", _OneInstant)
        monkeypatch.setattr(config_io, "_newest_stamp", lambda folder, prefix: None)
        folder = config_io.backups_dir()
        folder.mkdir(parents=True)
        taken = folder / f"{config_io.backup_prefix(cfg)}20261015T120000000000Z.json"
        taken.write_bytes(b"theirs")
        made = config_io.backup(cfg, keep=10)
        assert made is not None
        assert made.name == f"{config_io.backup_prefix(cfg)}20261015T120000000001Z.json"
        assert taken.read_bytes() == b"theirs"
        assert made.read_bytes() == cfg.read_bytes()

    def test_each_config_file_keeps_its_own_backups(self, cfg, tmp_path):
        other = tmp_path / "other.json"
        other.write_bytes(cfg.read_bytes())
        for _ in range(4):
            config_io.backup(cfg, keep=2)
        config_io.backup(other, keep=2)
        folder = config_io.backups_dir()
        assert len(list(folder.glob(config_io.backup_prefix(cfg) + "*.json"))) == 2
        assert len(list(folder.glob(config_io.backup_prefix(other) + "*.json"))) == 1
        assert config_io.backup_prefix(cfg) != config_io.backup_prefix(other)

    def test_a_reader_holding_the_file_is_waited_out(self, cfg, monkeypatch):
        # Windows: os.replace onto a file another process is reading raises
        # PermissionError for as long as the read holds it.
        real_replace = os.replace
        refusals = [PermissionError(13, "held by a reader")] * 2
        sleeps: list[float] = []

        def flaky(src, dst):
            if refusals:
                raise refusals.pop()
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", flaky)
        monkeypatch.setattr(time, "sleep", sleeps.append)
        config_io.save(cfg, {"version": 4, "projects": []})
        assert config_io.load_raw(cfg) == {"version": 4, "projects": []}
        assert sleeps == [config_io.REPLACE_SLEEP_S] * 2
        assert not list(cfg.parent.glob("*.tmp"))

    def test_a_file_held_past_every_retry_raises_and_keeps_the_old_one(
        self, cfg, monkeypatch
    ):
        before = cfg.read_bytes()
        attempts: list[object] = []

        def refuse(src, dst):
            attempts.append(src)
            raise PermissionError(13, "held by a reader")

        monkeypatch.setattr(os, "replace", refuse)
        monkeypatch.setattr(time, "sleep", lambda s: None)
        with pytest.raises(PermissionError):
            config_io.write_atomic(cfg, {"version": 4, "projects": []})
        assert len(attempts) == config_io.REPLACE_RETRIES + 1
        assert cfg.read_bytes() == before

    def test_load_raw_refuses_a_non_object(self, tmp_path):
        bad = tmp_path / "c.json"
        bad.write_text("[]", encoding="utf-8")
        with pytest.raises(TypeError):
            config_io.load_raw(bad)


class TestLocked:
    def test_writers_in_one_process_queue_instead_of_refusing(self, cfg):
        # Two API requests on two serve threads: both land, neither is a 409.
        errors: list[BaseException] = []
        started = threading.Barrier(2)

        def add(path):
            try:
                started.wait(timeout=5)
                projects.add(str(cfg), path)
            except BaseException as exc:  # noqa: BLE001  # reason: any failure in a thread must reach the assertion
                errors.append(exc)

        threads = [threading.Thread(target=add, args=(p,)) for p in ("a/one", "b/two")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []
        names = [p.name for p in projects.list_projects(str(cfg))]
        assert names == ["api", "Site", "one", "two"] or names == [
            "api",
            "Site",
            "two",
            "one",
        ]

    def test_another_process_s_writer_is_waited_for(self, cfg):
        # The file lock taken on its own, as another magent process holds it,
        # released shortly after: the write waits for it rather than refusing.
        acquired = threading.Event()
        released = threading.Event()

        def hold():
            with persistent_lock(config_io.LOCK_NAME, wait_s=0.0):
                acquired.set()
                released.wait(timeout=5)

        holder = threading.Thread(target=hold)
        holder.start()
        assert acquired.wait(timeout=5)
        timer = threading.Timer(0.1, released.set)
        timer.start()
        try:
            assert projects.add(str(cfg), "work/cli").name == "cli"
        finally:
            released.set()
            holder.join(timeout=5)

    def test_a_lock_that_stays_held_is_a_conflict(self, cfg, monkeypatch):
        monkeypatch.setattr(config_io, "LOCK_WAIT_S", 0.05)
        before = cfg.read_bytes()
        with (
            persistent_lock(config_io.LOCK_NAME, wait_s=0.0),
            pytest.raises(projects.ProjectError) as err,
        ):
            projects.add(str(cfg), "work/cli")
        assert err.value.code == "conflict"
        assert cfg.read_bytes() == before

    def test_locked_raises_lock_held_itself(self, monkeypatch):
        with (
            persistent_lock(config_io.LOCK_NAME, wait_s=0.0),
            pytest.raises(LockHeld),
            config_io.locked(wait_s=0.05),
        ):
            pass


class TestList:
    def test_lists_every_project_with_its_shape(self, cfg):
        api, site = projects.list_projects(str(cfg))
        assert api == projects.Project(
            name="api",
            session="api",
            path="work/api",
            group="WORK",
            tool=None,
            enabled=True,
            node=None,
            windows=1,
        )
        assert (site.name, site.session, site.enabled) == ("Site", "Site", False)

    def test_a_missing_config_is_not_found(self, tmp_path):
        with pytest.raises(projects.ProjectError) as err:
            projects.list_projects(str(tmp_path / "absent.json"))
        assert err.value.code == "not_found"


class TestAdd:
    def test_appends_and_returns_the_project(self, cfg):
        added = projects.add(str(cfg), "work/cli", group="WORK", tool="codex")
        assert (added.name, added.group, added.tool) == ("cli", "WORK", "codex")
        assert config_io.load_raw(cfg)["projects"][-1] == {
            "path": "work/cli",
            "group": "WORK",
            "tool": "codex",
        }

    def test_a_duplicate_session_is_a_conflict_and_nothing_changes(self, cfg):
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.add(str(cfg), "elsewhere/api")
        assert (err.value.code, err.value.details) == (
            "conflict",
            {"reason": "duplicate_session"},
        )
        assert cfg.read_bytes() == before

    def test_a_config_that_would_not_load_is_refused(self, cfg):
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.add(str(cfg), "work/cli", node="nosuchnode")
        assert (err.value.code, err.value.details) == (
            "invalid_request",
            {"reason": "invalid_config"},
        )
        assert cfg.read_bytes() == before

    def test_an_unwritable_backups_dir_is_unavailable_and_nothing_changes(
        self, cfg, tmp_path, monkeypatch
    ):
        blocker = tmp_path / "backups-is-a-file"
        blocker.write_text("", encoding="utf-8")
        monkeypatch.setattr(config_io, "backups_dir", lambda: blocker)
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.add(str(cfg), "work/cli")
        assert (err.value.code, err.value.details) == (
            "unavailable",
            {"reason": "write_failed"},
        )
        assert cfg.read_bytes() == before

    def test_an_empty_path_is_invalid(self, cfg):
        with pytest.raises(projects.ProjectError) as err:
            projects.add(str(cfg), "  ")
        assert err.value.code == "invalid_request"

    def test_a_missing_config_is_not_found_unless_create_is_asked(self, tmp_path):
        missing = tmp_path / "none.config.json"
        with pytest.raises(projects.ProjectError) as err:
            projects.add(str(missing), "alpha")
        assert err.value.code == "not_found"
        assert not missing.exists()
        projects.add(str(missing), "alpha", create=True)
        assert config_io.load_raw(missing)["projects"] == [{"path": "alpha"}]

    def test_base_dir_is_set_in_the_same_write_only_when_unset(self, cfg):
        projects.add(str(cfg), "alpha", base_dir="D:\\code")
        assert config_io.load_raw(cfg)["baseDir"] == "D:/code"
        projects.add(str(cfg), "beta", base_dir="E:/other")
        assert config_io.load_raw(cfg)["baseDir"] == "D:/code"


class TestRemove:
    def test_removes_by_leaf_name(self, cfg):
        result = projects.remove(str(cfg), "api")
        assert result == projects.RemoveResult(removed=["api"], stopped=[])
        assert [p.name for p in projects.list_projects(str(cfg))] == ["Site"]

    def test_removes_by_title(self, cfg):
        assert projects.remove(str(cfg), "Site").removed == ["Site"]

    def test_a_match_rule_replaces_the_query_rule(self, cfg):
        """`magent remove` brings its own exact, case-insensitive rule: the
        query string alone would match nothing here."""
        result = projects.remove(
            str(cfg), "SITE", match=lambda p: p.get("title") == "Site"
        )
        assert result.removed == ["Site"]
        assert [p.name for p in projects.list_projects(str(cfg))] == ["api"]

    def test_no_match_is_not_found_and_nothing_changes(self, cfg):
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.remove(str(cfg), "ghost")
        assert err.value.code == "not_found"
        assert cfg.read_bytes() == before

    def test_stop_stops_the_session_first(self, cfg, monkeypatch):
        seen = []

        def _stop(names, psmux=None):
            seen.append(list(names))
            return list(names), []

        monkeypatch.setattr(psmux, "stop_sessions", _stop)
        result = projects.remove(str(cfg), "api", stop=True)
        assert seen == [["api"]]
        assert result.stopped == ["api"]

    def test_a_stop_that_fails_is_unavailable_and_nothing_is_removed(
        self, cfg, monkeypatch
    ):
        def _stop(names, psmux=None):
            raise OSError("psmux: socket gone")

        monkeypatch.setattr(psmux, "stop_sessions", _stop)
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.remove(str(cfg), "api", stop=True)
        assert (err.value.code, err.value.details) == (
            "unavailable",
            {"reason": "stop_failed"},
        )
        assert cfg.read_bytes() == before

    def test_a_session_that_survives_the_stop_refuses_the_removal(
        self, cfg, monkeypatch
    ):
        # The verified shutdown names its survivors; a removal that went
        # ahead anyway would drop the project from the config while its
        # session kept running, unreachable by every config-driven verb.
        monkeypatch.setattr(
            psmux, "stop_sessions", lambda names, psmux=None: ([], list(names))
        )
        before = cfg.read_bytes()
        with pytest.raises(projects.ProjectError) as err:
            projects.remove(str(cfg), "api", stop=True)
        assert (err.value.code, err.value.details) == (
            "unavailable",
            {"reason": "still_running", "still_running": ["api"]},
        )
        assert "api" in err.value.message
        assert cfg.read_bytes() == before

    def test_a_start_during_a_stop_and_remove_never_leaves_an_orphan(
        self, tmp_path, monkeypatch
    ):
        """A removal paused between its verified stop and its config write,
        and an API start for the same project meanwhile: the start must not
        bring the session back up, or the removal deletes a project whose
        session runs on, out of reach of every config-driven verb. The stop
        waits (bounded) for the start's bring-up: unserialised they meet and
        the orphan is made; serialised the wait runs out, and the start reads
        the config only once the project is gone."""
        (tmp_path / "api").mkdir()
        fake = make_fake_psmux(tmp_path, live=[])
        monkeypatch.setattr(psmux, "find_psmux", lambda: fake.path)
        path = tmp_path / "magent.config.json"
        path.write_text(
            json.dumps({"version": 4, "projects": [{"path": str(tmp_path / "api")}]}),
            encoding="utf-8",
        )
        paused = threading.Event()
        brought_up = threading.Event()
        live: set[str] = set()

        def _stop(names, psmux=None):
            live.difference_update(names)
            paused.set()
            brought_up.wait(timeout=1.0)
            return list(names), []

        def _bring_up(_cfg, only=None, **_kw):
            live.update(only or [])
            brought_up.set()
            return launch.BringUp(
                created=list(only or []), local_failed={}, node_outcomes=[]
            )

        monkeypatch.setattr(psmux, "stop_sessions", _stop)
        monkeypatch.setattr(launch, "bring_up_psmux_quiet", _bring_up)
        removed: list[projects.RemoveResult] = []
        started: list[control.StartResult] = []
        remover = threading.Thread(
            target=lambda: removed.append(projects.remove(str(path), "api", stop=True))
        )
        remover.start()
        assert paused.wait(timeout=30)
        starter = threading.Thread(
            target=lambda: started.append(control.start(str(path), ["api"]))
        )
        starter.start()
        remover.join(timeout=30)
        starter.join(timeout=30)
        assert removed == [projects.RemoveResult(removed=["api"], stopped=["api"])]
        assert projects.list_projects(str(path)) == []
        assert live == set()
        assert started == [
            control.StartResult(
                failed=[control.StartFailure("api", "not a configured session")]
            )
        ]


class TestSetEnabled:
    def test_disables_and_enables(self, cfg):
        assert projects.set_enabled(str(cfg), "api", False).enabled is False
        assert config_io.load_raw(cfg)["projects"][0]["enabled"] is False
        assert projects.set_enabled(str(cfg), "Site", True).enabled is True

    def test_no_match_is_not_found(self, cfg):
        with pytest.raises(projects.ProjectError) as err:
            projects.set_enabled(str(cfg), "ghost", True)
        assert err.value.code == "not_found"


class TestSetNode:
    @pytest.fixture
    def nodecfg(self, tmp_path):
        path = tmp_path / "magent.config.json"
        path.write_text(
            json.dumps(
                {
                    "version": 4,
                    "settings": {
                        "nodes": {
                            "second": {"host": "box-second", "user": "demo"},
                            "third": {"host": "box-third", "user": "demo"},
                        }
                    },
                    "projects": [
                        {"path": "work/api", "group": "WORK"},
                        {"path": "work/web", "title": "Site"},
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return path

    @staticmethod
    def _project(path, index=0):
        return json.loads(path.read_text(encoding="utf-8"))["projects"][index]

    def test_it_records_the_node(self, nodecfg):
        projects.set_node(str(nodecfg), "api", "second")
        assert self._project(nodecfg)["node"] == "second"
        assert "nodeAccount" not in self._project(nodecfg)

    def test_it_returns_the_project_and_leaves_the_others_alone(self, nodecfg):
        shown = projects.set_node(str(nodecfg), "Site", "second")
        assert (shown.name, shown.node) == ("Site", "second")
        assert "node" not in self._project(nodecfg, 0)
        assert self._project(nodecfg, 1)["node"] == "second"

    def test_it_records_an_account_with_the_node(self, nodecfg):
        projects.set_node(str(nodecfg), "api", "second", account="7")
        entry = self._project(nodecfg)
        assert (entry["node"], entry["nodeAccount"]) == ("second", "7")

    def test_no_account_keeps_the_one_already_there(self, nodecfg):
        projects.set_node(str(nodecfg), "api", "second", account="7")
        projects.set_node(str(nodecfg), "api", "third")
        entry = self._project(nodecfg)
        assert (entry["node"], entry["nodeAccount"]) == ("third", "7")

    def test_none_removes_the_node_and_its_account(self, nodecfg):
        projects.set_node(str(nodecfg), "api", "second", account="7")
        projects.set_node(str(nodecfg), "api", None)
        entry = self._project(nodecfg)
        assert "node" not in entry
        assert "nodeAccount" not in entry
        assert entry["group"] == "WORK"

    def test_clearing_a_project_that_has_none_is_fine(self, nodecfg):
        projects.set_node(str(nodecfg), "api", None)
        assert self._project(nodecfg) == {"path": "work/api", "group": "WORK"}

    def test_an_unknown_project_is_not_found_and_writes_nothing(self, nodecfg):
        before = nodecfg.read_bytes()
        with pytest.raises(projects.ProjectError) as info:
            projects.set_node(str(nodecfg), "nope", "second")
        assert info.value.code == "not_found"
        assert nodecfg.read_bytes() == before

    def test_an_unknown_nick_is_refused_and_writes_nothing(self, nodecfg):
        before = nodecfg.read_bytes()
        with pytest.raises(projects.ProjectError) as info:
            projects.set_node(str(nodecfg), "api", "ghost")
        assert info.value.code == "invalid_request"
        assert nodecfg.read_bytes() == before

    def test_a_bad_account_is_refused_and_writes_nothing(self, nodecfg):
        before = nodecfg.read_bytes()
        with pytest.raises(projects.ProjectError) as info:
            projects.set_node(str(nodecfg), "api", "second", account="-x")
        assert info.value.code == "invalid_request"
        assert nodecfg.read_bytes() == before

    def test_a_node_beside_needs_local_browser_is_refused(self, nodecfg):
        data = json.loads(nodecfg.read_text(encoding="utf-8"))
        data["projects"][0]["needsLocalBrowser"] = True
        nodecfg.write_text(json.dumps(data), encoding="utf-8")
        before = nodecfg.read_bytes()
        with pytest.raises(projects.ProjectError):
            projects.set_node(str(nodecfg), "api", "second")
        assert nodecfg.read_bytes() == before
