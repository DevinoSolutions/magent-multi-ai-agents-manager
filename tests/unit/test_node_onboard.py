"""`magent node add <host>` and `magent node remove <nick>`: a node joins the
pool with one command -- the ssh alias resolved, a nick derived, the config
written (created if there is none), setup run inline and one verdict -- and
leaves it with one, never touching the machine itself."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from magent import cli, env, nodes
from magent.cli import node_onboard
from magent.config import SCHEMA_VERSION
from tests.unit._node_fixtures import entry

if TYPE_CHECKING:
    from click.testing import CliRunner

PC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKEPCKEY me@pc"


def _pc_key() -> None:
    path = Path.home() / ".ssh" / "id_ed25519.pub"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PC_KEY + "\n", encoding="utf-8")


def _healthy_node(fake_ssh, host: str = "box-second", user: str = "demo") -> None:
    fake_ssh.set_reply(
        f"root@{host}", stdout=f"key\t{user}\tssh-ed25519 AAAAK magent@{host}\n"
    )
    fake_ssh.set_reply("--force", stdout="did\tstate_hook\t~/.magent/bin/x\n")
    fake_ssh.set_reply("--target", stdout="ok\ttmux\ttmux 3.4\n")


def _run(runner: CliRunner, cfg: Path, *args: str, typed: str | None = None):
    return runner.invoke(cli.main, ["--config", str(cfg), "node", *args], input=typed)


def _raw(cfg: Path) -> dict[str, object]:
    return json.loads(cfg.read_text(encoding="utf-8"))


def _pool(cfg: Path) -> dict[str, object]:
    settings = _raw(cfg)["settings"]
    assert isinstance(settings, dict)
    pool = settings.get("nodes", {})
    assert isinstance(pool, dict)
    return pool


def _write(cfg: Path, body: dict[str, object]) -> Path:
    cfg.write_text(json.dumps({"version": SCHEMA_VERSION, **body}), encoding="utf-8")
    return cfg


class TestTheNickIsDerived:
    @pytest.mark.parametrize(
        ("host", "nick"),
        [
            ("box-second", "second"),
            ("loop", "loop"),
            ("buildbox.example.com", "buildb"),
            ("Box_7", "box-7"),
            ("127.0.0.1", "ip1"),
            ("10.0.0.254", "ip254"),
        ],
    )
    def test_from_the_host(self, host, nick):
        assert node_onboard.derive_nick(host, taken=set()) == nick

    def test_a_taken_nick_gets_a_digit(self):
        assert node_onboard.derive_nick("box-second", taken={"second"}) == "secon2"
        taken = {"second", "secon2"}
        assert node_onboard.derive_nick("box-second", taken=taken) == "secon3"

    @pytest.mark.parametrize("word", ["auto", "cloud"])
    def test_a_placement_word_is_never_a_nick(self, word):
        assert node_onboard.derive_nick(word, taken=set()) == f"{word}2"

    def test_every_derived_nick_passes_config_load(self):
        for host in ("a", "-x-", "___", "x" * 40, "1.2.3.4", "UPPER-lower.io"):
            nick = node_onboard.derive_nick(host, taken=set())
            assert node_onboard.NICK_RE.fullmatch(nick), (host, nick)


class TestNodeAdd:
    def test_a_brand_new_user_gets_a_config_and_a_ready_node(
        self, runner, tmp_path, fake_ssh
    ):
        _pc_key()
        _healthy_node(fake_ssh)
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "box-second", "--user", "demo")
        assert result.exit_code == 0, result.output
        assert _pool(cfg) == {"second": {"host": "box-second", "user": "demo"}}
        assert _raw(cfg)["version"] == SCHEMA_VERSION
        argvs = [" ".join(c.argv) for c in fake_ssh.calls()]
        assert any("root@box-second" in a for a in argvs)
        assert "Ready." in result.stdout
        assert "magent config add" in result.stdout

    def test_an_ssh_alias_is_kept_and_its_real_host_named(
        self, runner, tmp_path, fake_ssh
    ):
        _pc_key()
        fake_ssh.set_reply("-G loop", stdout="user root\nhostname 127.0.0.1\nport 22\n")
        _healthy_node(fake_ssh, host="loop")
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "loop", "--user", "demo")
        assert result.exit_code == 0, result.output
        # The alias stays: every later ssh call goes through the user's config.
        assert _pool(cfg) == {"loop": {"host": "loop", "user": "demo"}}
        assert "127.0.0.1" in result.stdout

    def test_an_explicit_nick_wins(self, runner, tmp_path, fake_ssh):
        _pc_key()
        _healthy_node(fake_ssh)
        cfg = tmp_path / "magent.config.json"
        result = _run(
            runner, cfg, "add", "box-second", "--nick", "sec", "--user", "demo"
        )
        assert result.exit_code == 0, result.output
        assert list(_pool(cfg)) == ["sec"]

    def test_the_same_host_again_reuses_its_nick(self, runner, tmp_path, fake_ssh):
        _pc_key()
        _healthy_node(fake_ssh)
        cfg = _write(
            tmp_path / "magent.config.json",
            {
                "projects": [],
                "settings": {
                    "nodes": {"sec": {"host": "box-second", "user": "demo"}},
                    "future": {"kept": True},
                },
            },
        )
        result = _run(runner, cfg, "add", "box-second")
        assert result.exit_code == 0, result.output
        assert list(_pool(cfg)) == ["sec"]
        settings = _raw(cfg)["settings"]
        assert isinstance(settings, dict)
        assert settings["future"] == {"kept": True}

    def test_a_nick_taken_by_another_host_is_refused(self, runner, tmp_path, fake_ssh):
        cfg = _write(
            tmp_path / "magent.config.json",
            {"projects": [], "settings": {"nodes": {"sec": {"host": "other"}}}},
        )
        before = cfg.read_bytes()
        result = _run(runner, cfg, "add", "box-second", "--nick", "sec")
        assert result.exit_code == 2
        assert cfg.read_bytes() == before
        assert fake_ssh.calls() == []

    @pytest.mark.parametrize("nick", ["TOOLONGNICK", "auto", "a b"])
    def test_a_bad_nick_writes_nothing(self, runner, tmp_path, fake_ssh, nick):
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "box-second", "--nick", nick)
        assert result.exit_code == 2
        assert not cfg.exists()
        assert fake_ssh.calls() == []

    @pytest.mark.parametrize("host", ["root@box-second", "-oProxyCommand=x", "a b"])
    def test_a_bad_host_writes_nothing(self, runner, tmp_path, fake_ssh, host):
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", host)
        assert result.exit_code == 2
        assert not cfg.exists()
        assert fake_ssh.calls() == []

    def test_a_local_login_that_is_no_node_login_asks_for_user(
        self, runner, tmp_path, fake_ssh, monkeypatch
    ):
        monkeypatch.setattr(env, "local_username", lambda: "Alice Smith")
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "box-second")
        assert result.exit_code == 2
        assert "--user" in result.output
        assert not cfg.exists()

    def test_a_failed_setup_keeps_the_node_and_names_the_rerun(
        self, runner, tmp_path, fake_ssh
    ):
        _pc_key()
        fake_ssh.set_reply(
            "root@box-second",
            stderr="ssh: connect to host box-second port 22: Connection refused\n",
            rc=255,
        )
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "box-second", "--user", "demo")
        assert result.exit_code == 1
        assert "second" in _pool(cfg)
        assert "magent node setup second" in result.stdout

    def test_no_public_key_is_refused_before_anything_is_written(
        self, runner, tmp_path, fake_ssh
    ):
        cfg = tmp_path / "magent.config.json"
        result = _run(runner, cfg, "add", "box-second", "--user", "demo")
        assert result.exit_code == 2
        assert not cfg.exists()
        assert [c for c in fake_ssh.calls() if "-G" not in c.argv] == []


class TestNodeRemove:
    def _cfg(self, tmp_path, projects=()):
        return _write(
            tmp_path / "magent.config.json",
            {
                "projects": list(projects),
                "settings": {
                    "nodes": {
                        "second": {"host": "box-second", "user": "demo"},
                        "fifth": {"host": "box-fifth", "user": "demo"},
                    },
                    "future": {"kept": True},
                },
            },
        )

    def test_it_leaves_the_pool_and_never_touches_the_machine(
        self, runner, tmp_path, fake_ssh
    ):
        cfg = self._cfg(tmp_path)
        result = _run(runner, cfg, "remove", "second")
        assert result.exit_code == 0, result.output
        assert list(_pool(cfg)) == ["fifth"]
        settings = _raw(cfg)["settings"]
        assert isinstance(settings, dict)
        assert settings["future"] == {"kept": True}
        assert fake_ssh.calls() == []

    def test_a_placed_session_refuses_it(self, runner, tmp_path, fake_ssh):
        nodes.write_node_map({"api": entry("second")})
        cfg = self._cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "remove", "second")
        assert result.exit_code == 1
        assert "api" in result.output
        assert cfg.read_bytes() == before

    def test_a_session_on_another_node_does_not(self, runner, tmp_path):
        nodes.write_node_map({"api": entry("fifth")})
        result = _run(runner, self._cfg(tmp_path), "remove", "second")
        assert result.exit_code == 0, result.output

    def test_a_pinned_project_refuses_it_naming_the_one_command(self, runner, tmp_path):
        cfg = self._cfg(tmp_path, [{"path": "/srv/api", "node": "second"}])
        before = cfg.read_bytes()
        result = _run(runner, cfg, "remove", "second")
        assert result.exit_code == 1
        assert "api (pinned to @second)" in result.output
        assert "magent node remove second --local" in result.output
        assert "[Y/n]" not in result.output
        assert cfg.read_bytes() == before

    def test_an_unknown_nick_is_a_usage_error(self, runner, tmp_path):
        result = _run(runner, self._cfg(tmp_path), "remove", "zzz")
        assert result.exit_code == 2


class TestNodeRemoveLeavesNoProjectStranded:
    """Removing the node a project needs -- the one it is pinned to, or the
    last one an ``auto`` project could go to -- used to end in the
    validator's own words ("projects[0].node is 'auto' but settings.nodes is
    empty") and a hand-typed ``config set``. Remove now handles it: at a
    person's console it offers to run those projects on this PC in the same
    save; anywhere else it refuses naming them and the one command that does
    it (``--local``). Nothing on the machine is touched either way."""

    PROJECTS = (
        {"path": "/srv/api", "node": "auto"},
        {"path": "/srv/web", "node": "forth"},
        {"path": "/srv/cli"},
    )

    def _cfg(self, tmp_path, pool=("forth",), projects=PROJECTS):
        return _write(
            tmp_path / "magent.config.json",
            {
                "projects": list(projects),
                "settings": {
                    "nodes": {n: {"host": f"box-{n}", "user": "demo"} for n in pool},
                    "future": {"kept": True},
                },
            },
        )

    def _console(self, monkeypatch, *, human: bool) -> None:
        from magent.cli import node_cmd

        monkeypatch.setattr(node_cmd, "_can_approve", lambda: human)

    def _nodes_of(self, cfg: Path) -> list[object]:
        projects = _raw(cfg)["projects"]
        assert isinstance(projects, list)
        return [p.get("node") for p in projects]

    def test_without_a_console_it_names_the_projects_and_the_one_command(
        self, runner, tmp_path, monkeypatch, fake_ssh
    ):
        self._console(monkeypatch, human=False)
        cfg = self._cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "remove", "forth")
        assert result.exit_code == 1
        assert "[Y/n]" not in result.output
        assert "api (node: auto, no node left)" in result.output
        assert "web (pinned to @forth)" in result.output
        assert "cli" not in result.output
        assert "magent node remove forth --local" in result.output
        # Not the validator's raw words.
        assert "settings.nodes is empty" not in result.output
        assert cfg.read_bytes() == before
        assert fake_ssh.calls() == []

    def test_at_a_console_yes_runs_them_here_in_the_same_save(
        self, runner, tmp_path, monkeypatch, fake_ssh
    ):
        self._console(monkeypatch, human=True)
        cfg = self._cfg(tmp_path)
        result = _run(runner, cfg, "remove", "forth", typed="\n")  # default: yes
        assert result.exit_code == 0, result.output
        assert "[Y/n]" in result.output
        assert _pool(cfg) == {}
        assert self._nodes_of(cfg) == [None, None, None]
        assert "; api, web now run on this PC." in result.output
        assert "Nothing on the machine was touched." in result.output
        settings = _raw(cfg)["settings"]
        assert isinstance(settings, dict)
        assert settings["future"] == {"kept": True}
        assert fake_ssh.calls() == []

    def test_at_a_console_no_changes_nothing_and_names_the_command(
        self, runner, tmp_path, monkeypatch
    ):
        self._console(monkeypatch, human=True)
        cfg = self._cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "remove", "forth", typed="n\n")
        assert result.exit_code == 1
        assert "magent node remove forth --local" in result.output
        assert cfg.read_bytes() == before

    def test_local_does_it_without_a_question(self, runner, tmp_path, monkeypatch):
        self._console(monkeypatch, human=False)
        cfg = self._cfg(tmp_path)
        result = _run(runner, cfg, "remove", "forth", "--local")
        assert result.exit_code == 0, result.output
        assert "[Y/n]" not in result.output
        assert _pool(cfg) == {}
        assert self._nodes_of(cfg) == [None, None, None]

    def test_an_auto_project_is_fine_while_another_node_remains(
        self, runner, tmp_path, monkeypatch
    ):
        """Only the pinned one is affected: auto still has @box1 to go to."""
        self._console(monkeypatch, human=False)
        cfg = self._cfg(tmp_path, pool=("forth", "box1"))
        result = _run(runner, cfg, "remove", "forth")
        assert result.exit_code == 1
        assert "web (pinned to @forth)" in result.output
        assert "api" not in result.output
        result = _run(runner, cfg, "remove", "forth", "--local")
        assert result.exit_code == 0, result.output
        assert list(_pool(cfg)) == ["box1"]
        assert self._nodes_of(cfg) == ["auto", None, None]
        assert "; web now runs on this PC." in result.output

    def test_a_running_session_still_comes_first(self, runner, tmp_path, monkeypatch):
        """--local does not reach past a live session: once the node is gone
        magent could no longer reach it. The fix named is recall, not down:
        down stops the session but leaves its conversation on the node, which
        the removal would then strand; recall pulls it home and stops it."""
        self._console(monkeypatch, human=True)
        nodes.write_node_map({"web": entry("forth")})
        cfg = self._cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "remove", "forth", "--local")
        assert result.exit_code == 1
        assert "@forth still runs web -- bring it home first:" in result.output
        assert "magent node recall web --local" in result.output
        assert "magent down" not in result.output
        assert "could no longer" in result.output
        assert "[Y/n]" not in result.output
        assert cfg.read_bytes() == before

    def test_each_running_session_gets_its_own_recall(self, runner, tmp_path):
        nodes.write_node_map({"web": entry("forth"), "api": entry("forth", "api2")})
        result = _run(runner, self._cfg(tmp_path), "remove", "forth")
        assert result.exit_code == 1
        assert "@forth still runs api, web -- bring them home first:" in result.output
        assert (
            "magent node recall api --local; magent node recall web --local"
            in result.output
        )

    def test_a_session_recall_cannot_move_is_stopped_instead(self, runner, tmp_path):
        """recall moves Claude Code conversations only; a codex pane has none
        to bring home, so stopping it is the whole fix."""
        nodes.write_node_map({"web": entry("forth")})
        projects = ({"path": "/srv/web", "node": "forth", "tool": "codex"},)
        result = _run(runner, self._cfg(tmp_path, projects=projects), "remove", "forth")
        assert result.exit_code == 1
        assert "magent down web" in result.output
        assert "recall" not in result.output


def test_the_nick_rule_is_config_loads():
    from magent import config

    assert node_onboard.NICK_RE.pattern == config._NODE_NICK_RE.pattern


class TestNodeAddNoSetup:
    def _add(self, runner, cfg, *args):
        return _run(runner, cfg, "add", *args)

    def test_it_records_the_node_and_runs_nothing_remote(
        self, runner, tmp_path, fake_ssh
    ):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        result = self._add(
            runner,
            cfg,
            "box-second",
            "--user",
            "demo",
            "--no-setup",
            "--account",
            "7",
            "--max-chats",
            "3",
            "--json",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "ok": True,
            "data": {
                "nick": "second",
                "config": str(cfg),
                "next": "magent node check second",
            },
        }
        assert fake_ssh.calls() == []
        written = _pool(cfg)["second"]
        assert isinstance(written, dict)
        assert written["host"] == "box-second"
        assert written["user"] == "demo"
        assert written["account"] == "7"
        assert written["maxChats"] == 3

    def test_the_plain_output_says_it_was_not_set_up_and_what_is_next(
        self, runner, tmp_path, fake_ssh
    ):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        result = self._add(runner, cfg, "box-second", "--user", "demo", "--no-setup")
        assert result.exit_code == 0, result.output
        assert "not set up" in result.output
        assert "Next: magent node check second" in result.output
        assert fake_ssh.calls() == []

    def test_an_account_and_cap_are_optional(self, runner, tmp_path, fake_ssh):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        self._add(runner, cfg, "box-second", "--user", "demo", "--no-setup")
        written = _pool(cfg)["second"]
        assert isinstance(written, dict)
        assert "account" not in written
        assert "maxChats" not in written

    def test_a_bad_account_is_refused_and_nothing_is_written(
        self, runner, tmp_path, fake_ssh
    ):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        before = cfg.read_bytes()
        result = self._add(
            runner,
            cfg,
            "box-second",
            "--user",
            "demo",
            "--no-setup",
            "--account",
            "a b",
        )
        assert result.exit_code == 2
        assert "account" in result.output
        assert cfg.read_bytes() == before

    def test_a_cap_below_one_is_refused(self, runner, tmp_path, fake_ssh):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        result = self._add(runner, cfg, "box-second", "--no-setup", "--max-chats", "0")
        assert result.exit_code == 2

    def test_json_without_no_setup_is_a_usage_error(self, runner, tmp_path, fake_ssh):
        cfg = _write(tmp_path / "magent.config.json", {"projects": []})
        before = cfg.read_bytes()
        result = self._add(runner, cfg, "box-second", "--user", "demo", "--json")
        assert result.exit_code == 2
        assert "--no-setup" in result.output
        assert cfg.read_bytes() == before
        assert fake_ssh.calls() == []


def _account_cfg(tmp_path, *, account=None, projects=None) -> Path:
    node: dict[str, object] = {"host": "box-second", "user": "demo"}
    if account is not None:
        node["account"] = account
    return _write(
        tmp_path / "magent.config.json",
        {"settings": {"nodes": {"second": node}}, "projects": projects or []},
    )


@pytest.fixture
def account_state(monkeypatch):
    """``remote_mux.account_check`` answers what the test sets; every
    session call is recorded."""
    from magent import launch, remote_mux

    state: dict[str, object] = {
        "check": remote_mux.AccountCheck("7", "ready", detail="2.1.358 (Claude Code)"),
        "asked": [],
        "killed": [],
        "brought": [],
        "live": [],
        "up_ok": True,
    }

    def check(node, account):
        state["asked"].append((node.nick, account))
        return state["check"]

    def bring_up(cfg, proj, **kwargs):
        state["brought"].append(nodes.node_sid(proj))
        return launch.NodeBringUpOutcome(
            ok=bool(state["up_ok"]),
            sid=nodes.node_sid(proj),
            error=None if state["up_ok"] else "boom",
        )

    monkeypatch.setattr(remote_mux, "account_check", check)
    monkeypatch.setattr(remote_mux, "list_sessions", lambda node: list(state["live"]))
    monkeypatch.setattr(
        remote_mux,
        "kill_session",
        lambda node, sid: state["killed"].append(sid) or True,
    )
    monkeypatch.setattr(launch, "bring_up_node_project", bring_up)
    return state


class TestNodeAccount:
    def test_it_prints_the_current_account(self, runner, tmp_path, account_state):
        cfg = _account_cfg(tmp_path, account="7")
        result = _run(runner, cfg, "account", "second")
        assert result.exit_code == 0
        assert "@second: 7" in result.output
        assert account_state["asked"] == []

    def test_it_says_when_there_is_none(self, runner, tmp_path, account_state):
        cfg = _account_cfg(tmp_path)
        result = _run(runner, cfg, "account", "second", "--json")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "ok": True,
            "data": {"nick": "second", "account": None},
        }

    def test_an_unknown_node_is_exit_2_with_the_list_command(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path)
        result = _run(runner, cfg, "account", "ghost", "7", "--json")
        assert result.exit_code == 2
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "not_found"
        assert error["details"]["next"] == "magent node list"

    def test_a_ready_account_is_written(self, runner, tmp_path, account_state):
        cfg = _account_cfg(tmp_path)
        result = _run(runner, cfg, "account", "second", "7", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "ok": True,
            "data": {
                "nick": "second",
                "account": "7",
                "restarted": [],
            },
        }
        assert account_state["asked"] == [("second", "7")]
        assert _pool(cfg)["second"]["account"] == "7"

    def test_the_plain_output_says_running_chats_keep_the_old_account(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path)
        result = _run(runner, cfg, "account", "second", "7")
        assert result.exit_code == 0
        assert "account 7" in result.output
        assert "--restart" in result.output

    def test_an_account_the_node_cannot_start_is_refused_and_not_written(
        self, runner, tmp_path, account_state
    ):
        from magent import remote_mux

        fix = "ssh -t demo@box-second aswap login 9"
        account_state["check"] = remote_mux.AccountCheck(
            "9", "no-account", detail="no account 9", fix=fix
        )
        cfg = _account_cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "account", "second", "9", "--json")
        assert result.exit_code == 1
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "unavailable"
        assert error["details"] == {"next": fix, "reason": "account_no-account"}
        assert cfg.read_bytes() == before

    def test_the_plain_refusal_names_the_login_and_says_nothing_was_written(
        self, runner, tmp_path, account_state
    ):
        from magent import remote_mux

        fix = "ssh -t demo@box-second aswap login 9"
        account_state["check"] = remote_mux.AccountCheck(
            "9", "no-aswap", detail="aswap is not on the PATH", fix=fix
        )
        cfg = _account_cfg(tmp_path)
        result = _run(runner, cfg, "account", "second", "9")
        assert result.exit_code == 1
        assert f"next: {fix}" in result.output
        assert "nothing was written" in result.output

    def test_a_malformed_account_is_a_usage_error_before_the_node_is_asked(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path)
        before = cfg.read_bytes()
        result = _run(runner, cfg, "account", "second", "a b")
        assert result.exit_code == 2
        assert account_state["asked"] == []
        assert cfg.read_bytes() == before

    def test_clear_removes_it_without_asking_the_node(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path, account="7")
        result = _run(runner, cfg, "account", "second", "--clear", "--json")
        assert result.exit_code == 0, result.output
        assert "account" not in _pool(cfg)["second"]
        assert json.loads(result.stdout)["data"]["account"] is None
        assert account_state["asked"] == []

    def test_an_account_and_clear_together_is_a_usage_error(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path, account="7")
        before = cfg.read_bytes()
        result = _run(runner, cfg, "account", "second", "9", "--clear")
        assert result.exit_code == 2
        assert cfg.read_bytes() == before

    def test_restart_restarts_only_the_chats_running_there(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(
            tmp_path,
            projects=[
                {"path": "/work/api", "node": "second"},
                {"path": "/work/web", "node": "second"},
                {"path": "/work/local"},
            ],
        )
        account_state["live"] = ["api", "local"]
        result = _run(runner, cfg, "account", "second", "7", "--restart", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["restarted"] == ["api"]
        assert account_state["killed"] == ["api"]
        assert account_state["brought"] == ["api"]
        assert _pool(cfg)["second"]["account"] == "7"

    def test_a_restart_that_fails_is_exit_1_and_names_the_chat(
        self, runner, tmp_path, account_state
    ):
        cfg = _account_cfg(tmp_path, projects=[{"path": "/work/api", "node": "second"}])
        account_state["live"] = ["api"]
        account_state["up_ok"] = False
        result = _run(runner, cfg, "account", "second", "7", "--restart", "--json")
        assert result.exit_code == 1
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "unavailable"
        assert "api" in error["message"]
        assert error["details"] == {
            "next": "magent up api",
            "account": "7",
            "restarted": [],
            "failed": {"api": "boom"},
        }
