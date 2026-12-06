"""Claude Code's folder-trust prompt and a cloud create.

`claude --cloud "<task>"` in a folder Claude Code has never trusted first shows
"Quick safety check: ... trust this folder?" and waits, and magent never types
into a cloud pane. So every create path says so, read-only, from Claude Code's
global config -- and says NOTHING when that file cannot be read.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from magent import cli, fleet, launch
from magent.config import SCHEMA_VERSION, load_config
from magent.launch import RunOpts
from magent.sessions import claude

if TYPE_CHECKING:
    from pathlib import Path


def _write_trust(path: Path, projects: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"numStartups": 3, "projects": projects}), "utf-8")
    return path


def _key(folder: Path | str) -> str:
    """A folder as Claude Code writes its key: forward slashes."""
    return str(folder).replace("\\", "/")


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


class TestTheTrustReader:
    def test_a_trusted_folder_is_trusted(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json",
            {"C:/Users/you/proj": {"hasTrustDialogAccepted": True}},
        )
        assert claude.untrusted_folders(["C:/Users/you/proj"], cfg) == []

    def test_a_trusted_ancestor_trusts_every_folder_under_it(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json",
            {"C:/Users/you": {"hasTrustDialogAccepted": True}},
        )
        assert claude.untrusted_folders(["C:/Users/you/work/proj"], cfg) == []

    def test_a_posix_root_trusts_everything(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json", {"/": {"hasTrustDialogAccepted": True}}
        )
        assert claude.untrusted_folders(["/home/you/proj"], cfg, fold_case=False) == []

    def test_an_untrusted_folder_is_named(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json",
            {
                "C:/Users/you/other": {"hasTrustDialogAccepted": True},
                "C:/Users/you/proj": {"hasTrustDialogAccepted": False},
                "C:/Users/you/seen": {"allowedTools": []},
            },
        )
        folders = ["C:/Users/you/proj", "C:/Users/you/seen", "C:/Users/you/other"]
        assert claude.untrusted_folders(folders, cfg) == folders[:2]

    def test_a_sibling_with_a_shared_prefix_is_not_an_ancestor(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json",
            {"C:/Users/you/pro": {"hasTrustDialogAccepted": True}},
        )
        assert claude.untrusted_folders(["C:/Users/you/proj"], cfg) == [
            "C:/Users/you/proj"
        ]

    @pytest.mark.parametrize(
        ("key", "folder"),
        [
            ("c:/Users/you/proj", "C:\\Users\\you\\proj"),
            ("C:/Users/you/proj", "c:\\users\\YOU\\proj\\"),
            ("C:/Users/you/proj/", "C:/Users/you/proj"),
            ("c:/Users/you", "C:\\Users\\you\\proj"),
        ],
    )
    def test_slashes_and_drive_case_are_one_folder_on_windows(
        self, tmp_path, key, folder
    ):
        cfg = _write_trust(
            tmp_path / ".claude.json", {key: {"hasTrustDialogAccepted": True}}
        )
        assert claude.untrusted_folders([folder], cfg, fold_case=True) == []

    def test_case_counts_where_the_os_says_it_does(self, tmp_path):
        cfg = _write_trust(
            tmp_path / ".claude.json",
            {"/home/You/proj": {"hasTrustDialogAccepted": True}},
        )
        assert claude.untrusted_folders(["/home/you/proj"], cfg, fold_case=False) == [
            "/home/you/proj"
        ]

    @pytest.mark.parametrize(
        "content",
        [
            None,  # no file at all
            "",
            "{not json",
            "[]",
            '{"numStartups": 1}',
            '{"projects": []}',
            '{"projects": "C:/Users/you/proj"}',
        ],
        ids=[
            "missing",
            "empty",
            "malformed",
            "not-an-object",
            "no-projects",
            "projects-a-list",
            "projects-a-string",
        ],
    )
    def test_an_unknown_trust_table_names_nothing(self, tmp_path, content):
        cfg = tmp_path / ".claude.json"
        if content is not None:
            cfg.write_text(content, "utf-8")
        assert claude.trusted_folders(cfg) is None
        assert claude.untrusted_folders(["C:/Users/you/proj"], cfg) == []

    def test_an_undecodable_file_names_nothing(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_bytes(b"\xff\xfe\x00{")
        assert claude.untrusted_folders(["C:/Users/you/proj"], cfg) == []

    def test_reading_never_writes_the_file(self, tmp_path):
        cfg = _write_trust(tmp_path / ".claude.json", {})
        before = (cfg.read_bytes(), cfg.stat().st_mtime_ns)
        claude.untrusted_folders(["C:/Users/you/proj"], cfg)
        assert (cfg.read_bytes(), cfg.stat().st_mtime_ns) == before


class TestWhichFileIsRead:
    def test_the_default_is_the_global_config_in_home(self, tmp_path):
        # conftest redirects HOME and clears CLAUDE_CONFIG_DIR: never the
        # developer's real ~/.claude.json.
        from pathlib import Path

        assert claude.global_config_file() == Path.home() / ".claude.json"
        assert str(claude.global_config_file()).startswith(str(tmp_path.parent))

    def test_claude_config_dir_is_honoured(self, tmp_path, monkeypatch):
        profile = tmp_path / "profile"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
        assert claude.global_config_file() == profile / ".claude.json"
        _write_trust(
            profile / ".claude.json",
            {_key(tmp_path / "a"): {"hasTrustDialogAccepted": True}},
        )
        folders = [str(tmp_path / "a"), str(tmp_path / "b")]
        assert claude.untrusted_folders(folders) == [str(tmp_path / "b")]

    def test_an_empty_claude_config_dir_is_unset(self, monkeypatch):
        from pathlib import Path

        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "  ")
        assert claude.global_config_file() == Path.home() / ".claude.json"


class TestTheNoteNamesTheRightAnswer:
    def test_it_says_to_choose_yes_the_second_option(self):
        note = launch.CLOUD_TRUST_NOTE
        assert "Yes, I trust this folder" in note
        assert "second option" in note
        assert "No, exit" in note


# ---------------------------------------------------------------------------
# The bring-up notes
# ---------------------------------------------------------------------------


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


@pytest.fixture
def trust_file(tmp_path, monkeypatch):
    """Claude Code's global config, in a tmp CLAUDE_CONFIG_DIR. Call it with
    the folders to trust (or None to leave the file missing)."""
    profile = tmp_path / "claude-profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))

    def make(*trusted: Path) -> Path:
        return _write_trust(
            profile / ".claude.json",
            {_key(f): {"hasTrustDialogAccepted": True} for f in trusted},
        )

    return make


def _dispatch(monkeypatch, fake_platform, cfg_path, **opts):
    cfg = load_config(cfg_path)
    windows: list = []
    monkeypatch.setattr("magent.launch.cloud_refusal", lambda config, sid: None)
    monkeypatch.setattr("magent.psmux.live_sessions", lambda names, *a, **kw: [])
    running = opts.pop("running", False)
    launch._dispatch_cli_agent_project(
        fake_platform,
        cfg,
        RunOpts(**opts),
        cfg.projects[0],
        "claude",
        False,
        None,
        cfg.settings.tools,
        True,
        lambda key, mode: running,
        [],
        windows,
        {},
    )
    return windows


class TestGoSaysWhenTheTrustPromptBlocksTheCreate:
    def test_an_untrusted_folder_gets_a_note_on_its_result_line(
        self, monkeypatch, fake_platform, tmp_config, tmp_path, trust_file, capsys
    ):
        trust_file()  # a readable table that trusts nothing
        windows = _dispatch(
            monkeypatch, fake_platform, _cloud_cfg(tmp_config, tmp_path)
        )
        out = capsys.readouterr().out
        assert len(windows) == 1  # the pane is still created, never pre-accepted
        assert "has not trusted" in out and str(tmp_path / "api") in out
        assert "open this project's pane once" in out
        assert "the cloud session is created after that" in out
        # On the line right after the project's own result line.
        lines = out.splitlines()
        result = next(i for i, ln in enumerate(lines) if "[@cloud]" in ln)
        assert "has not trusted" in lines[result + 1]

    def test_a_trusted_folder_gets_no_note(
        self, monkeypatch, fake_platform, tmp_config, tmp_path, trust_file, capsys
    ):
        trust_file(tmp_path / "api")
        _dispatch(monkeypatch, fake_platform, _cloud_cfg(tmp_config, tmp_path))
        assert "has not trusted" not in capsys.readouterr().out

    def test_a_trusted_ancestor_counts(
        self, monkeypatch, fake_platform, tmp_config, tmp_path, trust_file, capsys
    ):
        trust_file(tmp_path)
        _dispatch(monkeypatch, fake_platform, _cloud_cfg(tmp_config, tmp_path))
        assert "has not trusted" not in capsys.readouterr().out

    def test_no_readable_trust_table_means_no_note(
        self, monkeypatch, fake_platform, tmp_config, tmp_path, trust_file, capsys
    ):
        _dispatch(monkeypatch, fake_platform, _cloud_cfg(tmp_config, tmp_path))
        assert "has not trusted" not in capsys.readouterr().out

    @pytest.mark.parametrize(
        "opts",
        [{"dry_run": True}, {"tile_only": True}, {"running": True}],
        ids=["dry-run", "tile-only", "already-open"],
    )
    def test_nothing_created_means_no_note(
        self,
        monkeypatch,
        fake_platform,
        tmp_config,
        tmp_path,
        trust_file,
        capsys,
        opts,
    ):
        trust_file()
        _dispatch(monkeypatch, fake_platform, _cloud_cfg(tmp_config, tmp_path), **opts)
        assert "has not trusted" not in capsys.readouterr().out


class TestUpSaysWhenTheTrustPromptBlocksTheCreate:
    def _up(self, runner, monkeypatch, cfg_path, created):
        row = {
            "name": "api",
            "session": "api",
            "path": "x",
            "tool": "claude",
            "group": None,
            "resolved": "x",
            "cmd": "c",
            "node": "cloud",
        }
        monkeypatch.setattr(
            "magent.launch.psmux_status",
            lambda cfg, group=None: ([], [{"session": "api", "name": "api"}], [row]),
        )
        monkeypatch.setattr("magent.launch.revive_psmux", lambda *a, **k: [])
        monkeypatch.setattr(
            "magent.launch.bring_up_psmux", lambda *a, **k: (list(created), {})
        )
        monkeypatch.setattr(
            "magent.launch.decorate_psmux_sessions", lambda names, **kw: list(names)
        )
        return runner.invoke(cli.main, ["--config", cfg_path, "up"])

    def test_a_created_cloud_pane_in_an_untrusted_folder_is_named(
        self, runner, monkeypatch, tmp_config, tmp_path, trust_file
    ):
        trust_file()
        result = self._up(
            runner, monkeypatch, _cloud_cfg(tmp_config, tmp_path), ["api"]
        )
        assert "Brought up" in result.stdout
        assert "api: Claude Code has not trusted" in result.stdout
        assert str(tmp_path / "api") in result.stdout

    def test_a_trusted_folder_or_nothing_created_says_nothing(
        self, runner, monkeypatch, tmp_config, tmp_path, trust_file
    ):
        trust_file(tmp_path / "api")
        cfg = _cloud_cfg(tmp_config, tmp_path)
        assert (
            "has not trusted" not in self._up(runner, monkeypatch, cfg, ["api"]).stdout
        )
        trust_file()
        assert "has not trusted" not in self._up(runner, monkeypatch, cfg, []).stdout

    def test_the_menus_bring_up_says_it_too(
        self, monkeypatch, fake_platform, tmp_config, tmp_path, trust_file, capsys
    ):
        from pathlib import Path

        import click

        from magent.cli import status as status_mod

        trust_file()
        cfg = _cloud_cfg(tmp_config, tmp_path)
        monkeypatch.setattr("magent.platform.get_platform", lambda: fake_platform)
        monkeypatch.setattr(
            "magent.launch.psmux_status",
            lambda cfg, group=None: (
                [],
                [{"session": "api", "name": "api", "group": None}],
                [{"session": "api", "name": "api", "group": None, "node": "cloud"}],
            ),
        )
        monkeypatch.setattr(
            "magent.launch.bring_up_psmux", lambda *a, **k: (["api"], {})
        )
        monkeypatch.setattr(click, "prompt", lambda *a, **k: "a")
        monkeypatch.setattr(click, "pause", lambda *a, **k: None)
        status_mod._menu_up(Path(cfg))
        assert "api: Claude Code has not trusted" in capsys.readouterr().out


class TestTheSessionNotes:
    def test_only_cloud_sessions_are_asked(self, tmp_config, tmp_path, trust_file):
        trust_file()
        (tmp_path / "web").mkdir()
        cfg = load_config(
            tmp_config(
                {
                    "version": SCHEMA_VERSION,
                    "projects": [
                        {
                            "path": str(tmp_path / "api"),
                            "node": "cloud",
                            "cloudTask": "Fix the login bug",
                        },
                        {"path": str(tmp_path / "web")},
                    ],
                }
            )
        )
        (tmp_path / "api").mkdir()
        notes = launch.cloud_session_trust_notes(cfg, ["api", "web", "nope"])
        assert list(notes) == ["api"]
        assert notes["api"] == launch.CLOUD_TRUST_NOTE.format(
            folder=str(tmp_path / "api")
        )


# ---------------------------------------------------------------------------
# The "Created cloud session" marker
# ---------------------------------------------------------------------------

_CREATED = (
    'PS C:\\Users\\you\\api> claude --cloud "Summarize the README"\n'
    "Created cloud session: Magent README summary\n"
    "View: https://claude.ai/code/session_014uxWoQk2NpPzwfYkFmeGtq?from=cli&m=0\n"
    "Resume with: claude --teleport session_014uxWoQk2NpPzwfYkFmeGtq\n"
    "PS C:\\Users\\you\\api> \n"
)


class TestTheCreatedMarker:
    def test_title_and_id_are_read(self):
        assert fleet.parse_cloud_created(_CREATED) == (
            "Magent README summary",
            "session_014uxWoQk2NpPzwfYkFmeGtq",
        )

    def test_the_id_comes_from_the_view_url_alone(self):
        text = (
            "Created cloud session: Fix it\n"
            "View: https://claude.ai/code/session_abc123?from=cli\n"
        )
        assert fleet.parse_cloud_created(text) == ("Fix it", "session_abc123")

    def test_a_marker_without_an_id(self):
        assert fleet.parse_cloud_created("Created cloud session: Fix it\n") == (
            "Fix it",
            None,
        )

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "PS C:\\Users\\you\\api> \n",
            "Resume with: claude --teleport session_abc\n",
            "Quick safety check: Is this a project you created or one you trust?\n",
        ],
    )
    def test_no_marker_is_none(self, text):
        assert fleet.parse_cloud_created(text) is None

    def test_the_last_create_wins(self):
        text = (
            "Created cloud session: First\nResume with: claude --teleport session_a1\n"
            "Created cloud session: Second\nResume with: claude --teleport session_b2\n"
        )
        assert fleet.parse_cloud_created(text) == ("Second", "session_b2")

    def test_an_id_before_the_last_marker_is_not_borrowed(self):
        text = (
            "Resume with: claude --teleport session_old\n"
            "Created cloud session: New one\n"
        )
        assert fleet.parse_cloud_created(text) == ("New one", None)

    def test_a_timed_out_capture_reads_nothing(self, monkeypatch):
        from magent.psmux import PaneCapture

        monkeypatch.setattr(
            "magent.psmux.read_pane",
            lambda name, psmux=None: PaneCapture(text=_CREATED, timed_out=True),
        )
        assert fleet.read_cloud_created("api", psmux_bin="psmux") is None
