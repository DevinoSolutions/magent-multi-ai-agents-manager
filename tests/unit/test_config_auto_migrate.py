"""Automatic schema migration: any magent command (but ``magent config ...``)
upgrades an old-schema config in place, keeping the file as it stood in a
``premigrate-`` copy that the 20-backup rotation never evicts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from magent import config_io
from magent.cli import main
from magent.cli.app import _auto_migrate_config
from magent.config import SCHEMA_VERSION, load_config
from magent.lockfile import LockHeld


def _premigrate_copies() -> list[Path]:
    return sorted(config_io.backups_dir().glob("premigrate-*.json"))


class TestAutoMigrate:
    def test_an_old_config_is_migrated_and_the_old_file_kept(self, tmp_config):
        path = Path(tmp_config({"version": 3, "projects": [{"path": "api"}]}))
        before = path.read_bytes()

        done = config_io.auto_migrate(path)

        assert done is not None
        assert (done.from_version, done.to_version) == (3, SCHEMA_VERSION)
        assert done.backup.read_bytes() == before
        assert done.backup.name.startswith(config_io.premigrate_prefix(path, 3))
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["version"] == SCHEMA_VERSION
        assert data["projects"][0]["color"]  # backfilled, as config migrate does
        assert load_config(str(path)).version == SCHEMA_VERSION

    def test_a_config_with_no_version_counts_as_v0(self, tmp_config):
        path = Path(tmp_config({"projects": [{"path": "api"}]}))
        done = config_io.auto_migrate(path)
        assert done is not None
        assert done.from_version == 0

    @pytest.mark.parametrize("version", [SCHEMA_VERSION, SCHEMA_VERSION + 1])
    def test_a_current_or_newer_config_is_left_alone(self, tmp_config, version):
        path = Path(tmp_config({"version": version, "projects": [{"path": "api"}]}))
        before = path.read_bytes()
        assert config_io.auto_migrate(path) is None
        assert path.read_bytes() == before
        assert not list(config_io.backups_dir().glob("*.json"))

    @pytest.mark.parametrize("text", ["{not json", "[]", '{"version": "3"}'])
    def test_a_file_the_loader_must_report_is_left_alone(self, tmp_path, text):
        path = tmp_path / "config.json"
        path.write_text(text, encoding="utf-8")
        assert config_io.auto_migrate(path) is None
        assert path.read_text(encoding="utf-8") == text

    def test_a_missing_file_is_nothing_to_do(self, tmp_path):
        assert config_io.auto_migrate(tmp_path / "absent.json") is None

    def test_a_migration_that_would_not_load_writes_nothing(self, tmp_config):
        path = Path(
            tmp_config({"version": 3, "projects": [{"path": "api", "node": "nosuch"}]})
        )
        before = path.read_bytes()
        with pytest.raises(ValueError):
            config_io.auto_migrate(path)
        assert path.read_bytes() == before
        assert not list(config_io.backups_dir().glob("*.json"))

    def test_the_premigrate_copy_outlives_the_backup_rotation(self, tmp_config):
        path = Path(tmp_config({"version": 3, "projects": [{"path": "api"}]}))
        done = config_io.auto_migrate(path)
        assert done is not None
        data = json.loads(path.read_text(encoding="utf-8"))
        for i in range(config_io.BACKUP_KEEP + 5):
            data["projects"][0]["title"] = f"t{i}"
            config_io.save(path, data)
        assert _premigrate_copies() == [done.backup]
        assert len(list(config_io.backups_dir().glob("config-*.json"))) == (
            config_io.BACKUP_KEEP
        )

    def test_a_held_lock_raises_and_leaves_the_file(self, tmp_config, monkeypatch):
        path = Path(tmp_config({"version": 3, "projects": [{"path": "api"}]}))
        before = path.read_bytes()

        def _held(*_a, **_k):
            raise LockHeld("held")

        monkeypatch.setattr(config_io, "locked", _held)
        with pytest.raises(LockHeld):
            config_io.auto_migrate(path)
        assert path.read_bytes() == before


class TestAutoMigrateAtStartup:
    def test_a_command_migrates_and_says_where_the_old_file_is(
        self, runner, tmp_config
    ):
        path = tmp_config({"version": 3, "projects": [{"path": "api"}]})

        result = runner.invoke(main, ["--config", path, "status", "--help"])

        assert result.exit_code == 0, result.output
        [kept] = _premigrate_copies()
        assert "Migrated the config from schema v3 to" in result.output
        assert str(kept) in result.output
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        assert data["version"] == SCHEMA_VERSION

    def test_config_subcommands_do_not_auto_migrate(self, runner, tmp_config):
        path = tmp_config({"version": 3, "projects": [{"path": "api"}]})
        before = Path(path).read_bytes()
        result = runner.invoke(main, ["--config", path, "config", "path"])
        assert result.exit_code == 0, result.output
        assert Path(path).read_bytes() == before
        assert not _premigrate_copies()

    def test_a_held_lock_warns_and_does_not_stop_the_command(
        self, tmp_config, monkeypatch, capsys
    ):
        path = tmp_config({"version": 3, "projects": [{"path": "api"}]})

        def _held(_p):
            raise LockHeld("held by another magent")

        monkeypatch.setattr(config_io, "auto_migrate", _held)
        _auto_migrate_config(path)
        err = capsys.readouterr().err
        assert "could not migrate the config automatically" in err
        assert "held by another magent" in err

    def test_an_unloadable_migration_is_left_to_the_loader(self, tmp_config, capsys):
        path = tmp_config({"version": 3, "projects": [{"path": "api", "node": "x"}]})
        before = Path(path).read_bytes()
        _auto_migrate_config(path)
        assert capsys.readouterr().err == ""
        assert Path(path).read_bytes() == before
