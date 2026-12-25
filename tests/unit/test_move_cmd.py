"""`magent move`, `magent node list` and `magent node check`: the JSON envelope,
the exit codes (0 done, 1 failed, 2 refused with nothing changed) and the
`next:` line a refusal ends with. The work is node_move's; here the fake world
of ``tests/unit/_move_rig.py`` stands behind the CLI."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from magent import cli, node_move, remote_mux
from magent.cli import node_cmd
from magent.config import SCHEMA_VERSION
from magent.remote_mux import ScriptLine
from tests.unit._move_rig import (
    CONV_ID,
    NAME,
    NICK,
    Rig,
    healthy,
    make_rig,
    remote_error,
)

if TYPE_CHECKING:
    from click.testing import CliRunner, Result


@pytest.fixture
def rig(tmp_path, monkeypatch) -> Rig:
    return make_rig(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def settled(monkeypatch):
    """The prompt wait is not what these tests are about."""
    monkeypatch.setattr(
        node_move, "settle", lambda node, sid, message, **kw: (node_move.SENT, [])
    )


def _run(runner: CliRunner, rig: Rig, *args: str) -> Result:
    return runner.invoke(cli.main, ["--config", str(rig.cfg), *args])


def _json(result: Result) -> dict[str, Any]:
    return json.loads(result.stdout)


class TestMoveOutJson:
    def test_success_is_one_ok_envelope(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--json")
        assert result.exit_code == 0, result.output
        body = _json(result)
        assert body["ok"] is True
        data = body["data"]
        assert data["chat"] == NAME
        assert data["node"] == NICK
        assert data["session"] == NAME
        assert data["conversation"] == CONV_ID
        assert data["handoff_sent"] is True
        assert data["dry_run"] is False
        assert data["load"]["nproc"] == 4
        assert {s["name"] for s in data["steps"]} >= {"conversation", "start", "config"}
        assert rig.project()["node"] == NICK

    def test_json_keeps_stdout_to_the_envelope(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--json")
        assert result.stdout.strip().count("\n") == 0

    def test_a_refusal_is_the_error_envelope_with_next_and_exit_2(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", "ghost", "--json")
        assert result.exit_code == 2
        body = _json(result)
        assert body["ok"] is False
        assert body["error"]["code"] == "not_found"
        assert body["error"]["message"]
        assert body["error"]["details"]["next"]
        assert rig.mutations() == []

    def test_an_unknown_chat_is_exit_2(self, runner, rig):
        result = _run(runner, rig, "move", "nope", "--to", NICK, "--json")
        assert result.exit_code == 2
        assert _json(result)["error"]["code"] == "not_found"

    def test_a_conflict_is_exit_2(self, runner, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, project={"needsLocalBrowser": True})
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--json")
        assert result.exit_code == 2
        error = _json(result)["error"]
        assert error["code"] == "conflict"
        assert error["details"]["reason"] == "needs_local_browser"

    def test_an_unreachable_node_is_exit_1_not_2(self, runner, rig):
        rig.sample = remote_error()
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--json")
        assert result.exit_code == 1
        error = _json(result)["error"]
        assert error["code"] == "unavailable"
        assert error["details"]["next"] == f"magent node check {NICK}"

    def test_a_bring_up_that_fails_is_exit_1(self, runner, rig):
        from magent import launch

        rig.bring_up = launch.NodeBringUpOutcome(
            ok=False, sid=NAME, node=NICK, error="clone failed"
        )
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--json")
        assert result.exit_code == 1
        assert "node" not in rig.project()

    def test_dry_run_reports_the_plan_and_changes_nothing(self, runner, rig):
        before = rig.cfg.read_bytes()
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--dry-run", "--json")
        assert result.exit_code == 0
        assert _json(result)["data"]["dry_run"] is True
        assert rig.mutations() == []
        assert rig.cfg.read_bytes() == before

    def test_the_account_and_force_options_reach_the_move(
        self, runner, tmp_path, monkeypatch
    ):
        rig = make_rig(tmp_path, monkeypatch)
        rig.sample = healthy(nproc=2, load1=30.0)
        refused = _run(
            runner, rig, "move", NAME, "--to", NICK, "--account", "7", "--json"
        )
        assert refused.exit_code == 2
        assert _json(refused)["error"]["details"]["reason"] == "node_busy"
        done = _run(
            runner,
            rig,
            "move",
            NAME,
            "--to",
            NICK,
            "--account",
            "7",
            "--force",
            "--json",
        )
        assert done.exit_code == 0, done.output
        assert _json(done)["data"]["account"] == "7"

    def test_a_bad_account_is_exit_2(self, runner, rig):
        result = _run(
            runner, rig, "move", NAME, "--to", NICK, "--account", "-x", "--json"
        )
        assert result.exit_code == 2
        assert _json(result)["error"]["code"] == "invalid_request"


class TestMoveOutPlain:
    def test_success_names_the_node_and_how_to_watch_read_and_return(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", NICK)
        assert result.exit_code == 0, result.output
        out = result.output
        assert f"moved {NAME}" in out
        assert f"@{NICK}" in out
        assert "watch:" in out
        assert f"magent peek {NAME}" in out
        assert f"magent move {NAME} --to local" in out

    def test_a_dry_run_says_would_move_and_prints_no_follow_ups(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", NICK, "--dry-run")
        assert result.exit_code == 0
        assert f"would move {NAME}" in result.output
        assert "watch:" not in result.output

    def test_a_refusal_prints_a_next_line_and_exits_2(self, runner, rig):
        rig.sample = healthy(nproc=2, load1=30.0)
        result = _run(runner, rig, "move", NAME, "--to", NICK)
        assert result.exit_code == 2
        assert "too busy" in result.output
        assert f"next: magent move {NAME} --to {NICK} --force" in result.output

    def test_progress_goes_to_the_terminal_not_into_json(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", NICK)
        assert f"@{NICK}: load" in result.output


class TestMoveOptionsThatDoNotApply:
    @pytest.mark.parametrize("flag", ["--push", "--start"])
    def test_a_node_destination_refuses_the_local_only_flags(self, runner, rig, flag):
        result = _run(runner, rig, "move", NAME, "--to", NICK, flag, "--json")
        assert result.exit_code == 2
        error = _json(result)["error"]
        assert error["code"] == "invalid_request"
        assert "--to local" in error["message"]
        assert rig.names() == []

    @pytest.mark.parametrize(
        "flags", [["--account", "7"], ["--allow-dirty"], ["--dry-run"]]
    )
    def test_local_refuses_the_node_only_flags(self, runner, rig, flags):
        result = _run(runner, rig, "move", NAME, "--to", "local", *flags, "--json")
        assert result.exit_code == 2
        assert _json(result)["error"]["code"] == "invalid_request"
        assert rig.names() == []

    def test_the_destination_is_required(self, runner, rig):
        result = _run(runner, rig, "move", NAME)
        assert result.exit_code == 2
        assert "--to" in result.output


class TestMoveBackCli:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch) -> Rig:
        rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
        rig.place_on_node()
        rig.mirror()
        return rig

    def test_json_success_lists_what_came_home(self, runner, home):
        result = _run(runner, home, "move", NAME, "--to", "local", "--json")
        assert result.exit_code == 0, result.output
        data = _json(result)["data"]
        assert data["chat"] == NAME
        assert data["node"] == NICK
        assert data["conversation"] == CONV_ID
        assert data["resume"] == f"claude --resume {CONV_ID}"
        assert data["started"] is False
        assert "node" not in home.project()

    def test_plain_success_says_the_chat_is_home_and_how_to_start_it(
        self, runner, home
    ):
        result = _run(runner, home, "move", NAME, "--to", "local")
        assert result.exit_code == 0
        assert f"{NAME} is home" in result.output
        assert f"magent up {NAME}" in result.output
        assert f"claude --resume {CONV_ID}" in result.output

    def test_the_trees_left_on_the_node_are_listed(self, runner, home):
        from tests.unit._move_rig import repo

        home.repos = [
            repo("~/magent/notes/api", unpushed=2),
            repo("~/magent/notes/web"),
        ]
        result = _run(runner, home, "move", NAME, "--to", "local")
        assert "2 commit(s) not pushed" in result.output
        assert "clean and pushed" in result.output

    def test_push_pushes(self, runner, home):
        from tests.unit._move_rig import repo

        home.repos = [repo("~/magent/notes/api", unpushed=2)]
        result = _run(runner, home, "move", NAME, "--to", "local", "--push", "--json")
        assert result.exit_code == 0
        assert [d for n, d in home.calls if n == "push"] == ["~/magent/notes/api"]
        assert _json(result)["data"]["repos"][0]["pushed"] is True

    def test_a_failed_pull_is_exit_1_with_the_force_command(self, runner, home):
        home.pull = remote_error("ssh: timed out")
        result = _run(runner, home, "move", NAME, "--to", "local")
        assert result.exit_code == 1
        assert f"next: magent move {NAME} --to local --force" in result.output

    def test_a_chat_that_is_already_here_is_exit_2(self, runner, rig):
        result = _run(runner, rig, "move", NAME, "--to", "local", "--json")
        assert result.exit_code == 2
        assert _json(result)["error"]["code"] == "conflict"


def _two_nodes(tmp_path, monkeypatch, **extra) -> Rig:
    return make_rig(
        tmp_path,
        monkeypatch,
        nodes_block={
            "second": {
                "host": "box-second",
                "user": "demo",
                "account": "7",
                "maxChats": 3,
            },
            "third": {"host": "box-third", "user": "demo"},
        },
        **extra,
    )


class TestNodeList:
    def test_json_lists_each_node_with_its_load_and_chats(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        rig.live = ["b-chat", "a-chat"]
        real = remote_mux.sample

        def per_node(node):
            if node.nick == "third":
                raise remote_error("ssh: connect refused")
            return real(node)

        monkeypatch.setattr(remote_mux, "sample", per_node)
        result = _run(runner, rig, "node", "list", "--json")
        assert result.exit_code == 0, result.output
        body = _json(result)
        assert body["ok"] is True
        second, third = body["data"]
        assert second["nick"] == "second"
        assert second["target"] == "demo@box-second"
        assert second["account"] == "7"
        assert second["max_chats"] == 3
        assert second["reachable"] is True
        assert second["chats"] == ["a-chat", "b-chat"]
        assert second["nproc"] == 4
        assert third["nick"] == "third"
        assert third["reachable"] is False
        assert third["account"] is None
        assert third["error"]
        assert third["nproc"] is None

    def test_plain_output_shows_the_cap_the_account_and_who_did_not_answer(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        rig.live = ["a-chat"]
        real = remote_mux.sample
        monkeypatch.setattr(
            remote_mux,
            "sample",
            lambda node: (
                real(node)
                if node.nick == "second"
                else (_ for _ in ()).throw(remote_error("ssh: connect refused"))
            ),
        )
        result = _run(runner, rig, "node", "list")
        assert result.exit_code == 0
        assert "@second" in result.output
        assert "account 7" in result.output
        assert "1/3 chat(s)" in result.output
        assert "a-chat" in result.output
        assert "@third" in result.output
        assert "no answer" in result.output

    def test_no_nodes_says_how_to_add_one(self, runner, tmp_path):
        cfg = tmp_path / "empty.config.json"
        cfg.write_text(
            json.dumps({"version": SCHEMA_VERSION, "settings": {}, "projects": []}),
            encoding="utf-8",
        )
        plain = runner.invoke(cli.main, ["--config", str(cfg), "node", "list"])
        assert plain.exit_code == 0
        assert "node add" in plain.output
        as_json = runner.invoke(
            cli.main, ["--config", str(cfg), "node", "list", "--json"]
        )
        assert json.loads(as_json.stdout) == {"ok": True, "data": []}


def _rows(*rows: tuple[str, str, str]):
    lines = [ScriptLine(*row) for row in rows]
    return lambda node: list(lines)


GOOD = (("ok", "ssh", "reachable"), ("ok", "tmux", "tmux 3.4"))
NO_AUTH = ("fail", "claude-auth", "no Claude subscription token on this node")


class TestNodeCheck:
    def _check(self, runner, rig, monkeypatch, rows, *args):
        monkeypatch.setattr(node_cmd, "_doctor_rows", _rows(*rows))
        return _run(runner, rig, "node", "check", *args, "--json")

    def test_a_ready_node_has_every_row_ok_and_exits_0(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(runner, rig, monkeypatch, GOOD, "second")
        assert result.exit_code == 0, result.output
        data = _json(result)["data"]
        assert data["failures"] == 0
        rows = {r["item"]: r for r in data["nodes"]["second"]}
        assert rows["account"]["status"] == "ok"
        assert "aswap account 7" in rows["account"]["detail"]
        assert rows["load"]["status"] == "ok"
        assert rows["chats"]["status"] == "ok"
        assert "of 3 (maxChats)" in rows["chats"]["detail"]

    def test_a_missing_token_is_a_skip_when_the_node_has_an_account(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(runner, rig, monkeypatch, (*GOOD, NO_AUTH), "second")
        assert result.exit_code == 0
        rows = {r["item"]: r for r in _json(result)["data"]["nodes"]["second"]}
        assert rows["claude-auth"]["status"] == "skip"
        assert "aswap account 7" in rows["claude-auth"]["detail"]

    def test_a_missing_token_fails_without_an_account_and_names_the_fix(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(runner, rig, monkeypatch, (*GOOD, NO_AUTH), "third")
        assert result.exit_code == 1
        data = _json(result)["data"]
        assert data["failures"] == 1
        rows = {r["item"]: r for r in data["nodes"]["third"]}
        assert rows["claude-auth"]["status"] == "fail"
        assert rows["claude-auth"]["next"] == "magent node account third <account>"
        assert rows["account"]["status"] == "skip"

    def test_another_failing_row_points_at_setup(self, runner, tmp_path, monkeypatch):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(
            runner, rig, monkeypatch, (*GOOD, ("fail", "git", "git not found")), "third"
        )
        assert result.exit_code == 1
        rows = {r["item"]: r for r in _json(result)["data"]["nodes"]["third"]}
        assert rows["git"]["next"] == "magent node setup third"

    def test_an_unreachable_node_is_one_failing_ssh_row(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(
            runner,
            rig,
            monkeypatch,
            (("fail", "reach", "ssh: connect refused"),),
            "third",
        )
        assert result.exit_code == 1
        (row,) = _json(result)["data"]["nodes"]["third"]
        assert row["item"] == "ssh"
        assert row["status"] == "fail"
        assert row["next"] == "ssh demo@box-third true"

    def test_an_account_the_node_cannot_start_fails_with_its_fix(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        fix = "ssh -t demo@box-second aswap login 7"
        rig.account = remote_mux.AccountCheck(
            "7", "no-account", detail="no account 7", fix=fix
        )
        result = self._check(runner, rig, monkeypatch, GOOD, "second")
        assert result.exit_code == 1
        rows = {r["item"]: r for r in _json(result)["data"]["nodes"]["second"]}
        assert rows["account"]["status"] == "fail"
        assert rows["account"]["next"] == fix

    def test_a_full_node_and_a_busy_one_are_warnings_not_failures(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        rig.live = ["a", "b", "c"]
        rig.sample = healthy(nproc=2, load1=30.0)
        result = self._check(runner, rig, monkeypatch, GOOD, "second")
        assert result.exit_code == 0
        rows = {r["item"]: r for r in _json(result)["data"]["nodes"]["second"]}
        assert rows["load"]["status"] == "warn"
        assert rows["chats"]["status"] == "warn"
        assert "full" in rows["chats"]["detail"]
        assert rows["chats"]["next"] == "magent move <chat> --to local"

    def test_no_nick_checks_every_node(self, runner, tmp_path, monkeypatch):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(runner, rig, monkeypatch, GOOD)
        assert list(_json(result)["data"]["nodes"]) == ["second", "third"]

    def test_an_unknown_nick_is_exit_2(self, runner, tmp_path, monkeypatch):
        rig = _two_nodes(tmp_path, monkeypatch)
        result = self._check(runner, rig, monkeypatch, GOOD, "ghost")
        assert result.exit_code == 2
        error = _json(result)["error"]
        assert error["code"] == "not_found"
        assert error["details"]["next"] == "magent node list"

    def test_plain_output_prints_the_next_line_of_a_failing_row(
        self, runner, tmp_path, monkeypatch
    ):
        rig = _two_nodes(tmp_path, monkeypatch)
        monkeypatch.setattr(node_cmd, "_doctor_rows", _rows(*GOOD, NO_AUTH))
        result = _run(runner, rig, "node", "check", "third")
        assert result.exit_code == 1
        assert "@third" in result.output
        assert "next: magent node account third <account>" in result.output
