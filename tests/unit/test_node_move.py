"""node_move -- carrying a chat to a pool node and back (``magent move``).

Pure helpers first, then the conversation lookup, the start-up dialog
choreography (``settle``) and the two moves against a fake world
(``tests/unit/_move_rig.py``): no ssh and no local terminal multiplexer, the
real config, node map, ``moves.json`` and conversation copies on the tmp home.
"""

from __future__ import annotations

import json
import os
import types
from pathlib import Path

import pytest

from magent import node_move, nodes, remote_mux
from magent.config import ProjectConfig, WindowConfig, load_config
from magent.node_move import EXITED, SENT, UNSENT, MoveError, NodeLoad
from magent.nodes import Node
from tests.unit._move_rig import (
    CONV_ID,
    NAME,
    NICK,
    OLDER_ID,
    Rig,
    age,
    healthy,
    make_rig,
    remote_error,
    repo,
    write_config,
)

CURSOR = "\u276f"
MID = "\u00b7"
NODE = Node(nick="second", host="box-second", user="demo", root="~/magent")

IDLE = f"done.\n{CURSOR} \nFable 5.1 {MID} high"
DIALOG = f"Do you want to proceed?\n{CURSOR} 1. Yes\n  2. No\nFable 5.1 {MID} high"
TRUST_ON_NO = (
    "Do you trust this folder?\n"
    "\n"
    f"{CURSOR} 1. No, exit\n"
    "  2. Yes, I trust this folder\n"
)
TRUST_ON_YES = (
    "Do you trust this folder?\n"
    "\n"
    "  1. No, exit\n"
    f"{CURSOR} 2. Yes, I trust this folder\n"
)
MCP = "New MCP server found in .mcp.json\n\nPress esc to continue without them\n"


# --- pure helpers --------------------------------------------------------------


class TestOptionKeys:
    def test_a_cursor_above_the_option_goes_down(self):
        pane = f"{CURSOR} 1. No, exit\n  2. Yes, I trust\n"
        assert node_move.option_keys(pane, "Yes, I trust") == ("Down", "Enter")

    def test_a_cursor_two_lines_above_goes_down_twice(self):
        pane = f"{CURSOR} 1. a\n  2. b\n  3. target\n"
        assert node_move.option_keys(pane, "target") == ("Down", "Down", "Enter")

    def test_a_cursor_below_the_option_goes_up(self):
        pane = f"  1. target\n{CURSOR} 2. other\n"
        assert node_move.option_keys(pane, "target") == ("Up", "Enter")

    def test_a_cursor_on_the_option_only_confirms(self):
        pane = f"  1. other\n{CURSOR} 2. target\n"
        assert node_move.option_keys(pane, "target") == ("Enter",)

    def test_the_option_match_is_case_insensitive(self):
        pane = f"{CURSOR} 1. YES, I TRUST\n"
        assert node_move.option_keys(pane, "yes, i trust") == ("Enter",)

    def test_no_cursor_is_none(self):
        assert node_move.option_keys("  1. other\n  2. target\n", "target") is None

    def test_a_missing_option_is_none(self):
        assert node_move.option_keys(f"{CURSOR} 1. other\n", "target") is None

    def test_a_cursor_far_from_the_option_is_not_its_cursor(self):
        far = "\n".join([f"{CURSOR} 1. other", *["  filler"] * 12, "  2. target"])
        assert node_move.option_keys(far, "target") is None


class TestDialogAnswer:
    def test_the_trust_prompt_on_no_moves_down_then_confirms(self):
        what, keys = node_move.dialog_answer(TRUST_ON_NO) or ("", ())
        assert "trust" in what
        assert keys == ("Down", "Enter")

    def test_the_trust_prompt_on_yes_only_confirms(self):
        answer = node_move.dialog_answer(TRUST_ON_YES)
        assert answer is not None
        assert answer[1] == ("Enter",)

    def test_a_trust_prompt_whose_cursor_cannot_be_read_falls_back(self):
        # The prompt opens on "No, exit"; a bare Enter would close the chat.
        answer = node_move.dialog_answer("Do you trust this folder?\n  1. No\n")
        assert answer is not None
        assert answer[1] == ("Down", "Enter")

    def test_the_mcp_prompt_is_escaped(self):
        answer = node_move.dialog_answer(MCP)
        assert answer is not None
        assert answer[1] == ("Escape",)

    @pytest.mark.parametrize("pane", [IDLE, DIALOG, "", "plain text"])
    def test_any_other_pane_is_none(self, pane):
        assert node_move.dialog_answer(pane) is None


class TestLoadRefusal:
    def _load(self, **changes) -> NodeLoad:
        base = {
            "nproc": 4,
            "load1": 1.0,
            "mem_total_mb": 16000,
            "mem_avail_mb": 8000,
            "chats": 0,
            "max_chats": None,
        }
        return NodeLoad(**{**base, **changes})

    def test_a_healthy_node_is_none(self):
        assert node_move.load_refusal(self._load()) is None

    def test_load_over_two_per_core_refuses(self):
        why = node_move.load_refusal(self._load(load1=9.0))
        assert why is not None
        assert "load 9 on 4 cores" in why

    def test_exactly_two_per_core_is_still_fine(self):
        assert node_move.load_refusal(self._load(load1=8.0)) is None

    def test_memory_under_ten_percent_refuses(self):
        why = node_move.load_refusal(self._load(mem_avail_mb=1000))
        assert why is not None
        assert "memory" in why
        assert "10%" in why

    def test_exactly_ten_percent_is_still_fine(self):
        assert node_move.load_refusal(self._load(mem_avail_mb=1600)) is None

    def test_an_unreported_core_count_or_memory_never_refuses(self):
        assert node_move.load_refusal(self._load(nproc=0, load1=99.0)) is None
        assert (
            node_move.load_refusal(self._load(mem_total_mb=0, mem_avail_mb=0)) is None
        )

    def test_node_load_counts_the_live_sessions_else_the_sample(self):
        sample = healthy(my_sessions=5)
        assert node_move.node_load(NODE, sample, ["a", "b"]).chats == 2
        assert node_move.node_load(NODE, sample, None).chats == 5
        capped = Node("second", "box-second", "demo", "~/magent", max_chats=3)
        assert node_move.node_load(capped, sample, []).max_chats == 3


class TestHandoffText:
    def _text(self, **changes) -> str:
        base = {
            "name": "notes",
            "node": NODE,
            "cwd": "/home/demo/magent/notes",
            "has_repos": False,
            "from_host": "my-pc",
        }
        return node_move.handoff_text(**{**base, **changes})

    def test_it_is_one_line(self):
        assert "\n" not in self._text()
        assert "\r" not in self._text()

    def test_it_names_the_node_host_user_and_folder(self):
        text = self._text()
        assert "box-second" in text
        assert "demo" in text
        assert "/home/demo/magent/notes" in text
        assert "my-pc" in text
        assert "notes:" in text

    def test_it_points_the_chat_at_the_browser_note(self):
        assert "/home/demo/magent/notes/NEEDS-BROWSER.md" in self._text()

    def test_a_repo_chat_and_a_folder_chat_are_told_different_things(self):
        assert self._text(has_repos=True) != self._text(has_repos=False)
        assert "cloned here" in self._text(has_repos=True)
        assert "Clone the repos" in self._text(has_repos=False)


# --- lookups -------------------------------------------------------------------


def _pcfg(tmp_path: Path, projects: list[dict[str, object]]):
    from magent.config import SCHEMA_VERSION

    path = tmp_path / "find.config.json"
    path.write_text(
        json.dumps(
            {
                "version": SCHEMA_VERSION,
                "settings": {"nodes": {NICK: {"host": "box-second", "user": "demo"}}},
                "projects": projects,
            }
        ),
        encoding="utf-8",
    )
    return load_config(str(path))


class TestFindProject:
    @pytest.fixture
    def cfg(self, tmp_path):
        return _pcfg(
            tmp_path,
            [
                {"path": str(tmp_path / "api-web")},
                {"path": str(tmp_path / "api-docs")},
                {"path": str(tmp_path / "zed"), "title": "Sendly v2"},
            ],
        )

    def test_by_name(self, cfg):
        assert node_move.find_project(cfg, "api-web").path.endswith("api-web")

    def test_by_name_ignoring_case_and_padding(self, cfg):
        assert node_move.find_project(cfg, "  SENDLY V2 ").title == "Sendly v2"

    def test_by_folder_leaf_when_a_title_hides_it(self, cfg):
        assert node_move.find_project(cfg, "zed").title == "Sendly v2"

    def test_by_session_id(self, cfg):
        assert node_move.find_project(cfg, "Sendly-v2").title == "Sendly v2"

    def test_by_unique_prefix(self, cfg):
        assert node_move.find_project(cfg, "send").title == "Sendly v2"

    def test_an_ambiguous_prefix_is_refused_naming_the_matches(self, cfg):
        with pytest.raises(MoveError) as info:
            node_move.find_project(cfg, "api")
        assert info.value.code == "invalid_request"
        assert "2 chats" in info.value.message
        assert "api-web" in info.value.message
        assert "api-docs" in info.value.message
        assert info.value.details["next"] == "magent status"

    def test_an_unknown_name_is_not_found(self, cfg):
        with pytest.raises(MoveError) as info:
            node_move.find_project(cfg, "nope")
        assert info.value.code == "not_found"
        assert info.value.details["next"] == "magent status"

    def test_an_empty_name_is_refused(self, cfg):
        with pytest.raises(MoveError) as info:
            node_move.find_project(cfg, "  ")
        assert info.value.code == "invalid_request"


class TestFindConversation:
    def _conv_dir(self, root: Path, folder: Path) -> Path:
        from magent.sessions.claude import encode_claude_project_path

        path = root / "projects" / encode_claude_project_path(str(folder))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_the_newest_under_the_folders_encoded_dir_wins(self, tmp_path):
        folder = tmp_path / "chat"
        folder.mkdir()
        home = Path.home()
        store = self._conv_dir(home / ".claude", folder)
        old = store / f"{OLDER_ID}.jsonl"
        new = store / f"{CONV_ID}.jsonl"
        old.write_text("{}\n")
        new.write_text("{}\n")
        age(old, 500)
        age(new, 10)
        (store / "not a conversation.jsonl").write_text("{}\n")
        found = node_move.find_conversation(
            ProjectConfig(path=str(folder)), folder, home=home
        )
        assert found is not None
        assert found.session_id == CONV_ID
        assert found.transcript == new
        assert found.folder == store

    def test_an_aswap_profile_store_is_searched_too(self, tmp_path):
        folder = tmp_path / "chat"
        folder.mkdir()
        home = Path.home()
        default = self._conv_dir(home / ".claude", folder)
        profile = self._conv_dir(
            home / ".claude-swap-backup" / "sessions" / "a7", folder
        )
        old = default / f"{OLDER_ID}.jsonl"
        new = profile / f"{CONV_ID}.jsonl"
        old.write_text("{}\n")
        new.write_text("{}\n")
        age(old, 500)
        age(new, 10)
        found = node_move.find_conversation(
            ProjectConfig(path=str(folder)), folder, home=home
        )
        assert found is not None
        assert found.session_id == CONV_ID
        assert found.folder == profile

    def test_a_window_resume_id_is_found_in_any_encoded_dir_without_a_folder(
        self, tmp_path
    ):
        home = Path.home()
        elsewhere = self._conv_dir(home / ".claude", tmp_path / "somewhere" / "else")
        wanted = elsewhere / f"{CONV_ID}.jsonl"
        wanted.write_text("{}\n")
        newer = elsewhere / f"{OLDER_ID}.jsonl"
        newer.write_text("{}\n")
        age(wanted, 500)
        age(newer, 1)
        proj = ProjectConfig(
            path=str(tmp_path / "gone"),
            windows=[WindowConfig(command=f"claude --resume {CONV_ID.upper()}")],
        )
        found = node_move.find_conversation(proj, None, home=home)
        assert found is not None
        assert found.session_id == CONV_ID  # the named one, not the newest
        assert found.folder == elsewhere

    def test_none_when_this_pc_holds_nothing(self, tmp_path):
        folder = tmp_path / "chat"
        folder.mkdir()
        assert (
            node_move.find_conversation(
                ProjectConfig(path=str(folder)), folder, home=Path.home()
            )
            is None
        )

    def test_a_folder_that_is_missing_and_names_no_conversation_is_none(self, tmp_path):
        assert (
            node_move.find_conversation(
                ProjectConfig(path=str(tmp_path / "gone")), None, home=Path.home()
            )
            is None
        )

    def test_the_stores_are_the_default_one_then_each_profile(self):
        home = Path.home()
        (home / ".claude" / "projects").mkdir(parents=True)
        (home / ".claude-swap-backup" / "sessions" / "b" / "projects").mkdir(
            parents=True
        )
        (home / ".claude-swap-backup" / "sessions" / "a" / "projects").mkdir(
            parents=True
        )
        (home / ".claude-swap-backup" / "sessions" / "c").mkdir(parents=True)
        stores = node_move.local_stores(home)
        assert stores == [
            home / ".claude" / "projects",
            home / ".claude-swap-backup" / "sessions" / "a" / "projects",
            home / ".claude-swap-backup" / "sessions" / "b" / "projects",
        ]


class TestStage:
    def test_it_copies_the_transcript_and_its_subagent_folder_only(self, tmp_path):
        store = tmp_path / "store"
        (store / CONV_ID / "subagents").mkdir(parents=True)
        (store / CONV_ID / "subagents" / "x.jsonl").write_text("{}\n")
        (store / f"{CONV_ID}.jsonl").write_text("{}\n")
        (store / f"{OLDER_ID}.jsonl").write_text("{}\n")
        into = tmp_path / "into"
        into.mkdir()
        conv = node_move.LocalConversation(CONV_ID, store / f"{CONV_ID}.jsonl", store)
        node_move._stage(conv, into)
        assert {p.relative_to(into).as_posix() for p in into.rglob("*")} == {
            CONV_ID,
            f"{CONV_ID}/subagents",
            f"{CONV_ID}/subagents/x.jsonl",
            f"{CONV_ID}.jsonl",
        }


class TestTheMovesRecord:
    def test_it_round_trips(self):
        node_move._write_moves({"notes": {"store": "/s", "session": "x", "node": "n"}})
        assert node_move.read_moves() == {
            "notes": {"store": "/s", "session": "x", "node": "n"}
        }

    def test_a_missing_or_damaged_file_is_empty(self):
        assert node_move.read_moves() == {}
        path = node_move._moves_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        assert node_move.read_moves() == {}
        path.write_text("[1]", encoding="utf-8")
        assert node_move.read_moves() == {}

    def test_an_entry_that_is_not_an_object_is_dropped(self):
        path = node_move._moves_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"a": "x", "b": {"store": 1}}), encoding="utf-8")
        assert node_move.read_moves() == {"b": {"store": "1"}}


# --- settle --------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def pane(monkeypatch):
    """``settle``'s world: panes handed out in order (the last repeats; None is
    "no pane"), and every key and text it sends, in order."""

    class World:
        panes: list[str | None] = []  # noqa: RUF012 - reset per test below  # reason: a throwaway callback in a test
        has_session: bool | None = None
        text_ok = True
        keys_ok = True

    world = World()
    world.panes = []
    world.sent = []  # type: ignore[attr-defined]  # reason: a throwaway callback in a test
    reads = {"n": 0}

    def capture(node, sid):
        i = min(reads["n"], len(world.panes) - 1)
        reads["n"] += 1
        return world.panes[i]

    def keys(node, sid, names):
        world.sent.append(("keys", list(names)))  # type: ignore[attr-defined]  # reason: a throwaway callback in a test
        return world.keys_ok

    def text(node, sid, value):
        world.sent.append(("text", value))  # type: ignore[attr-defined]  # reason: a throwaway callback in a test
        return world.text_ok

    monkeypatch.setattr(remote_mux, "capture_pane", capture)
    monkeypatch.setattr(remote_mux, "send_keys", keys)
    monkeypatch.setattr(remote_mux, "send_text", text)
    monkeypatch.setattr(remote_mux, "has_session", lambda node, sid: world.has_session)
    return world


def _settle(timeout_s: float = 100.0):
    clk = _Clock()
    result = node_move.settle(
        NODE,
        "notes",
        "hello there",
        timeout_s=timeout_s,
        poll_s=4.0,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    return result, clk


class TestSettle:
    def test_it_answers_the_trust_prompt_then_types_once_idle_twice(self, pane):
        pane.panes = [TRUST_ON_NO, IDLE, IDLE, IDLE]
        (result, seen), _ = _settle()
        assert result == SENT
        assert seen == ["answered: trust this folder"]
        assert pane.sent == [
            ("keys", ["Down", "Enter"]),
            ("text", "hello there"),
            ("keys", ["Enter"]),
        ]

    def test_one_idle_read_between_two_dialogs_is_not_the_prompt(self, pane):
        pane.panes = [IDLE, TRUST_ON_YES, IDLE, IDLE]
        (result, seen), _ = _settle()
        assert result == SENT
        assert [s for s in pane.sent if s[0] == "text"] == [("text", "hello there")]
        assert pane.sent[0] == ("keys", ["Enter"])
        assert len(seen) == 1

    def test_the_message_is_never_pressed_with_its_enter_in_one_call(self, pane):
        pane.panes = [IDLE]
        (result, _), _ = _settle()
        assert result == SENT
        assert pane.sent == [("text", "hello there"), ("keys", ["Enter"])]

    def test_a_session_that_is_gone_is_exited(self, pane):
        pane.panes = [None]
        pane.has_session = False
        (result, seen), _ = _settle()
        assert (result, seen) == (EXITED, [])
        assert pane.sent == []

    def test_a_pane_that_will_not_come_up_in_time_is_unsent(self, pane):
        pane.panes = [DIALOG]  # a dialog nobody answers is never idle
        (result, _), clk = _settle(timeout_s=20.0)
        assert result == UNSENT
        assert pane.sent == []
        assert clk.now >= 20.0

    def test_a_node_that_does_not_answer_is_unsent_not_exited(self, pane):
        pane.panes = [None]
        pane.has_session = None
        (result, _), _ = _settle(timeout_s=20.0)
        assert result == UNSENT

    def test_a_session_that_ends_mid_way_is_exited(self, pane):
        pane.panes = [TRUST_ON_NO, None]
        pane.has_session = False
        (result, seen), _ = _settle()
        assert result == EXITED
        assert seen == ["answered: trust this folder"]

    def test_text_the_node_refuses_is_unsent(self, pane):
        pane.panes = [IDLE]
        pane.text_ok = False
        (result, _), _ = _settle()
        assert result == UNSENT
        assert pane.sent == [("text", "hello there")]

    def test_an_enter_the_node_refuses_is_unsent(self, pane):
        pane.panes = [IDLE]
        pane.keys_ok = False
        (result, _), _ = _settle()
        assert result == UNSENT

    def test_an_answer_that_did_not_land_is_not_reported_as_answered(self, pane):
        pane.panes = [TRUST_ON_NO, IDLE]
        pane.keys_ok = False
        (_, seen), _ = _settle(timeout_s=30.0)
        assert seen == []

    def test_it_sleeps_the_poll_interval_before_every_read(self, pane):
        pane.panes = [IDLE]
        _, clk = _settle()
        assert clk.slept[:2] == [4.0, 4.0]


# --- move out ------------------------------------------------------------------


@pytest.fixture
def rig(tmp_path, monkeypatch) -> Rig:
    return make_rig(tmp_path, monkeypatch)


@pytest.fixture
def settled(monkeypatch):
    """``settle`` replaced: it records the call and returns what the test set."""
    state = {"result": (SENT, []), "calls": []}

    def fake(node, sid, message, **kwargs):
        state["calls"].append((sid, message))
        return state["result"]

    monkeypatch.setattr(node_move, "settle", fake)
    return state


def _refused(rig: Rig, nick: str = NICK, **kwargs) -> MoveError:
    """``move_out`` refused it: nothing was stopped, installed, brought up or
    written."""
    before = rig.cfg.read_bytes()
    with pytest.raises(MoveError) as info:
        node_move.move_out(str(rig.cfg), NAME, nick, **kwargs)
    assert rig.mutations() == []
    assert rig.cfg.read_bytes() == before
    assert not node_move._moves_path().exists()
    assert nodes.read_node_map() == {}
    return info.value


class TestMoveOutRefuses:
    def test_a_chat_that_needs_this_pcs_browser_stays(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, project={"needsLocalBrowser": True})
        exc = _refused(rig)
        assert exc.code == "conflict"
        assert exc.details["reason"] == "needs_local_browser"
        assert "needsLocalBrowser" in exc.message
        assert rig.names() == []  # not even the node was asked

    def test_a_chat_already_on_a_node_is_sent_home_first(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
        exc = _refused(rig)
        assert exc.code == "conflict"
        assert exc.details["next"] == f"magent move {NAME} --to local"

    def test_a_cloud_chat_has_no_node(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, project={"node": "cloud"})
        assert _refused(rig).code == "conflict"

    def test_an_unknown_chat_is_not_found(self, rig):
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), "nope", NICK)
        assert info.value.code == "not_found"
        assert rig.mutations() == []

    def test_an_unknown_nick_is_not_found_and_names_a_node_command(self, rig):
        exc = _refused(rig, "ghost")
        assert exc.code == "not_found"
        assert str(exc.details["next"]).startswith("magent node")
        assert rig.names() == []

    def test_a_bad_account_is_refused_before_the_node_is_asked(self, rig):
        exc = _refused(rig, account="-x")
        assert exc.code == "invalid_request"
        assert "--account" in exc.message
        assert rig.names() == []

    def test_a_node_at_its_cap_is_full(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, node={"maxChats": 1})
        rig.live = ["other-chat"]
        exc = _refused(rig)
        assert exc.code == "conflict"
        assert exc.details["reason"] == "node_full"
        assert exc.details["next"] == "magent node list"
        assert "maxChats" in exc.message

    def test_a_node_under_its_cap_takes_another(self, tmp_path, monkeypatch, settled):
        rig = make_rig(tmp_path, monkeypatch, node={"maxChats": 2})
        rig.live = ["other-chat"]
        node_move.move_out(str(rig.cfg), NAME, NICK)
        assert "bring_up" in rig.names()

    def test_a_busy_node_is_refused_without_force(self, rig):
        rig.sample = healthy(nproc=2, load1=20.0)
        exc = _refused(rig)
        assert exc.code == "conflict"
        assert exc.details["reason"] == "node_busy"
        assert exc.details["next"] == f"magent move {NAME} --to {NICK} --force"
        assert "load 20 on 2 cores" in exc.message

    def test_a_node_short_of_memory_is_busy(self, rig):
        rig.sample = healthy(mem_avail_mb=100)
        assert _refused(rig).details["reason"] == "node_busy"

    def test_force_places_a_chat_on_a_busy_node_anyway(self, rig, settled):
        rig.sample = healthy(nproc=2, load1=20.0)
        out = node_move.move_out(str(rig.cfg), NAME, NICK, force=True)
        assert out.node == NICK
        assert rig.project()["node"] == NICK

    def test_an_account_the_node_cannot_start_is_refused_with_its_fix(
        self, tmp_path, monkeypatch
    ):
        rig = make_rig(tmp_path, monkeypatch, node={"account": "7"})
        fix = "ssh -t demo@box-second aswap login 7"
        rig.account = remote_mux.AccountCheck(
            "7",
            "no-account",
            detail="aswap on demo@box-second has no account 7",
            fix=fix,
        )
        exc = _refused(rig)
        assert exc.code == "unavailable"
        assert exc.details["next"] == fix
        assert exc.details["reason"] == "account_no-account"
        assert ("account_check", "7") in rig.calls

    def test_an_account_check_with_no_fix_names_node_check(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, node={"account": "7"})
        rig.account = remote_mux.AccountCheck("7", "unknown", detail="no answer")
        assert _refused(rig).details["next"] == f"magent node check {NICK}"

    def test_the_account_option_overrides_the_nodes(
        self, tmp_path, monkeypatch, settled
    ):
        rig = make_rig(tmp_path, monkeypatch, node={"account": "7"})
        out = node_move.move_out(str(rig.cfg), NAME, NICK, account="9")
        assert out.account == "9"
        assert ("account_check", "9") in rig.calls
        assert rig.project()["nodeAccount"] == "9"

    def test_a_project_account_beats_the_nodes(self, tmp_path, monkeypatch, settled):
        rig = make_rig(
            tmp_path,
            monkeypatch,
            node={"account": "7"},
            project={"nodeAccount": "3"},
        )
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert out.account == "3"

    def test_no_token_and_no_account_is_refused_naming_the_account_command(self, rig):
        rig.sample = healthy(claude_auth=False)
        exc = _refused(rig)
        assert exc.code == "unavailable"
        assert exc.details["reason"] == "no_account"
        assert exc.details["next"] == f"magent node account {NICK} <account>"

    def test_an_account_makes_a_tokenless_node_acceptable(
        self, tmp_path, monkeypatch, settled
    ):
        rig = make_rig(tmp_path, monkeypatch, node={"account": "7"})
        rig.sample = healthy(claude_auth=False)
        assert node_move.move_out(str(rig.cfg), NAME, NICK).account == "7"

    def test_an_unreachable_node_is_unavailable_and_names_the_check(self, rig):
        rig.sample = remote_error("ssh: connect refused")
        exc = _refused(rig)
        assert exc.code == "unavailable"
        assert exc.details["next"] == f"magent node check {NICK}"
        assert "demo@box-second" in exc.message

    def test_a_chat_with_nothing_to_move_is_not_found(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch)
        write_config(rig.cfg, tmp_path / "gone")
        before = rig.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), "gone", NICK)
        assert info.value.code == "not_found"
        assert rig.mutations() == []
        assert rig.cfg.read_bytes() == before


class TestMoveOutHappyPath:
    def test_the_order_is_install_then_bring_up_then_settle_then_config(
        self, rig, settled
    ):
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        names = [n for n in rig.names() if n in ("install", "bring_up", "keep_sync")]
        assert names == ["install", "bring_up", "keep_sync"]
        assert len(settled["calls"]) == 1
        assert rig.project()["node"] == NICK
        assert out.node == NICK
        assert out.session == NAME
        assert out.conversation == CONV_ID
        assert out.handoff_sent is True

    def test_the_conversation_is_staged_and_resumed_by_id(self, rig, settled):
        node_move.move_out(str(rig.cfg), NAME, NICK)
        assert rig.installed_names == [f"{CONV_ID}.jsonl"]
        kwargs = dict(rig.calls)["bring_up"]
        assert kwargs["resume_id"] == CONV_ID
        assert [p.name for p in kwargs["chat_files"]] == ["a.txt"]
        assert kwargs["window"] is True

    def test_the_folder_lands_under_the_nodes_root(self, rig, settled):
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert out.remote_root == "~/magent/notes"
        assert out.target == "demo@box-second"
        assert out.watch == "ssh -t demo@box-second tmux -L magent attach -t '=notes'"
        install = dict(rig.calls)["install"]
        assert install["remote_root"] == "~/magent/notes"

    def test_moves_json_records_where_the_conversation_came_from(self, rig, settled):
        node_move.move_out(str(rig.cfg), NAME, NICK)
        assert node_move.read_moves() == {
            NAME: {"store": str(rig.store), "session": CONV_ID, "node": NICK}
        }

    def test_the_handoff_is_typed_into_the_chat(self, rig, settled):
        node_move.move_out(str(rig.cfg), NAME, NICK)
        ((sid, message),) = settled["calls"]
        assert sid == NAME
        assert "box-second" in message
        assert "\n" not in message

    def test_the_progress_callback_hears_the_node_first(self, rig, settled):
        said: list[str] = []
        node_move.move_out(str(rig.cfg), NAME, NICK, say=said.append)
        assert said[0].startswith("@second: load")
        assert any("starting notes" in s for s in said)

    def test_no_window_is_passed_through(self, rig, settled):
        node_move.move_out(str(rig.cfg), NAME, NICK, window=False)
        assert dict(rig.calls)["bring_up"]["window"] is False

    def test_a_chat_with_no_conversation_starts_fresh(self, rig, settled):
        rig.transcript.unlink()
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert out.conversation is None
        assert "install" not in rig.names()
        assert dict(rig.calls)["bring_up"]["resume_id"] is None
        assert node_move.read_moves() == {}
        assert rig.project()["node"] == NICK

    def test_an_unsent_handoff_is_a_warning_not_a_failure(self, rig, settled):
        settled["result"] = (UNSENT, [])
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert out.handoff_sent is False
        handoff = [s for s in out.steps if s.name == "handoff"]
        assert [s.status for s in handoff] == ["warn"]
        assert f"magent send {NAME}" in handoff[0].detail
        assert rig.project()["node"] == NICK

    def test_answered_dialogs_are_listed(self, rig, settled):
        settled["result"] = (SENT, ["answered: trust this folder"])
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert ("dialog", "ok", "answered: trust this folder") in [
            (s.name, s.status, s.detail) for s in out.steps
        ]

    def test_attaching_to_a_session_already_there_is_not_told_it_moved(
        self, rig, settled
    ):
        from magent import launch

        rig.bring_up = launch.NodeBringUpOutcome(
            ok=True, sid=NAME, node=NICK, attached_existing=True
        )
        out = node_move.move_out(str(rig.cfg), NAME, NICK)
        assert settled["calls"] == []
        assert out.handoff_sent is False
        assert rig.project()["node"] == NICK

    def test_dry_run_plans_and_changes_nothing(self, rig, settled):
        before = rig.cfg.read_bytes()
        out = node_move.move_out(str(rig.cfg), NAME, NICK, dry_run=True)
        assert out.dry_run is True
        assert rig.mutations() == []
        assert settled["calls"] == []
        assert rig.cfg.read_bytes() == before
        assert not node_move._moves_path().exists()
        assert nodes.read_node_map() == {}
        plan = [s for s in out.steps if s.name == "plan"]
        assert len(plan) == 1
        assert CONV_ID in plan[0].detail

    def test_a_bring_up_that_fails_leaves_the_config_alone(self, rig, settled):
        from magent import launch

        rig.bring_up = launch.NodeBringUpOutcome(
            ok=False, sid=NAME, node=NICK, error="clone failed"
        )
        before = rig.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), NAME, NICK)
        assert info.value.code == "unavailable"
        assert "clone failed" in info.value.message
        assert info.value.details["next"] == f"magent up {NAME}"
        assert rig.cfg.read_bytes() == before
        assert "node" not in rig.project()
        assert settled["calls"] == []
        assert not node_move._moves_path().exists()

    def test_a_chat_that_exits_at_once_leaves_the_config_alone(self, rig, settled):
        rig.place_on_node()  # the placement the bring-up recorded
        settled["result"] = (EXITED, [])
        before = rig.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), NAME, NICK)
        assert info.value.code == "unavailable"
        assert info.value.details["reason"] == "exited"
        assert info.value.details["next"] == f"magent node check {NICK}"
        assert rig.cfg.read_bytes() == before
        assert "node" not in rig.project()
        assert nodes.read_node_map() == {}  # the placement was dropped
        assert not node_move._moves_path().exists()

    def test_a_failed_conversation_install_is_unavailable_and_changes_no_config(
        self, rig, settled, monkeypatch
    ):
        def boom(*args, **kwargs):
            raise remote_error("tar: broken pipe")

        monkeypatch.setattr(remote_mux, "install_transcripts", boom)
        before = rig.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), NAME, NICK)
        assert info.value.code == "unavailable"
        assert "bring_up" not in rig.names()
        assert rig.cfg.read_bytes() == before

    def test_a_busy_local_session_is_not_cut_without_force(
        self, rig, settled, monkeypatch
    ):
        from magent import psmux

        monkeypatch.setattr(psmux, "find_psmux", lambda: "psmux")
        monkeypatch.setattr(psmux, "live_sessions", lambda names, binary: list(names))
        monkeypatch.setattr(node_move, "_local_session_state", lambda sid: "busy")
        before = rig.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), NAME, NICK)
        assert info.value.details["reason"] == "busy"
        assert rig.mutations() == []
        assert rig.cfg.read_bytes() == before

    def test_an_idle_local_session_is_stopped_before_anything_is_copied(
        self, rig, settled, monkeypatch
    ):
        from magent import psmux

        monkeypatch.setattr(node_move, "_local_session_state", lambda sid: "idle")

        def stop(names):
            rig.calls.append(("stop", list(names)))
            return list(names), []

        monkeypatch.setattr(psmux, "stop_sessions", stop)
        node_move.move_out(str(rig.cfg), NAME, NICK)
        names = [n for n in rig.names() if n in ("stop", "install", "bring_up")]
        assert names == ["stop", "install", "bring_up"]

    def test_a_local_session_that_will_not_stop_aborts_the_move(
        self, rig, settled, monkeypatch
    ):
        from magent import psmux

        monkeypatch.setattr(node_move, "_local_session_state", lambda sid: "idle")
        monkeypatch.setattr(psmux, "stop_sessions", lambda names: ([], list(names)))
        with pytest.raises(MoveError) as info:
            node_move.move_out(str(rig.cfg), NAME, NICK)
        assert info.value.code == "unavailable"
        assert "install" not in rig.names()
        assert "node" not in rig.project()


# --- move back -----------------------------------------------------------------


@pytest.fixture
def on_node(tmp_path, monkeypatch) -> Rig:
    rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
    rig.place_on_node()
    rig.mirror()
    return rig


class TestMoveBack:
    def test_a_chat_that_is_not_on_a_node_is_a_conflict(self, rig):
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(rig.cfg), NAME)
        assert info.value.code == "conflict"
        assert info.value.details["reason"] == "local"
        assert rig.mutations() == []

    def test_a_chat_the_map_does_not_hold_is_not_found(self, tmp_path, monkeypatch):
        rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(rig.cfg), NAME)
        assert info.value.code == "not_found"
        assert info.value.details["reason"] == "not_placed"
        assert rig.mutations() == []

    def test_a_failed_pull_refuses_and_touches_nothing(self, on_node):
        on_node.pull = remote_error("ssh: timed out")
        before = on_node.cfg.read_bytes()
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(on_node.cfg), NAME)
        assert info.value.code == "unavailable"
        assert info.value.details["reason"] == "pull_failed"
        assert info.value.details["next"] == f"magent move {NAME} --to local --force"
        assert "kill" not in on_node.names()
        assert on_node.cfg.read_bytes() == before
        assert NAME in nodes.read_node_map()

    def test_force_goes_on_with_what_was_already_pulled(self, on_node):
        on_node.pull = remote_error("ssh: timed out")
        back = node_move.move_back(str(on_node.cfg), NAME, force=True)
        assert [s.status for s in back.steps if s.name == "pull"] == ["warn"]
        assert back.conversation == CONV_ID
        assert "node" not in on_node.project()

    def test_a_lock_held_pull_also_refuses(self, on_node):
        from magent.lockfile import LockHeld

        on_node.pull = LockHeld("busy")
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(on_node.cfg), NAME)
        assert info.value.details["reason"] == "pull_failed"

    def test_a_placement_that_changed_under_the_pull_refuses(self, on_node):
        on_node.pull = None
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(on_node.cfg), NAME)
        assert info.value.code == "conflict"
        assert "kill" not in on_node.names()

    def test_the_happy_path_stops_installs_clears_and_unplaces(self, on_node):
        back = node_move.move_back(str(on_node.cfg), NAME)
        assert on_node.names().index("final_pull") < on_node.names().index("kill")
        assert dict(on_node.calls)["kill"] == NAME
        installed = Path.home() / ".claude" / "projects" / on_node.store.name
        assert (installed / f"{CONV_ID}.jsonl").is_file()
        assert back.installed == [str(installed)]
        assert NAME not in nodes.read_node_map()
        assert "node" not in on_node.project()
        assert back.conversation == CONV_ID
        assert back.resume == f"claude --resume {CONV_ID}"
        assert back.started is False
        assert back.node == NICK

    def test_the_conversation_returns_to_the_store_it_left(self, on_node, tmp_path):
        profile = tmp_path / "profile-store" / "enc"
        profile.mkdir(parents=True)
        node_move._write_moves(
            {NAME: {"store": str(profile), "session": CONV_ID, "node": NICK}}
        )
        back = node_move.move_back(str(on_node.cfg), NAME)
        assert back.installed == [str(profile)]
        assert (profile / f"{CONV_ID}.jsonl").is_file()
        assert node_move.read_moves() == {}  # the record is spent

    def test_a_recorded_store_that_is_gone_falls_back_to_the_default(
        self, on_node, tmp_path
    ):
        node_move._write_moves(
            {NAME: {"store": str(tmp_path / "vanished"), "session": CONV_ID}}
        )
        back = node_move.move_back(str(on_node.cfg), NAME)
        assert back.installed and ".claude" in back.installed[0]

    def test_a_node_that_is_gone_from_the_pool_is_not_stopped_but_comes_home(
        self, tmp_path, monkeypatch
    ):
        rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
        rig.place_on_node("gone")
        rig.mirror()
        back = node_move.move_back(str(rig.cfg), NAME)
        assert "kill" not in rig.names()
        assert [s.status for s in back.steps if s.name == "stop"] == ["warn"]
        assert NAME not in nodes.read_node_map()
        assert "node" not in rig.project()

    def test_the_repos_are_listed_and_only_those_with_work_to_push_are_pushed(
        self, on_node
    ):
        on_node.repos = [
            repo("~/magent/notes/api", unpushed=2),
            repo("~/magent/notes/web", unpushed=0),
            repo("~/magent/notes/odd", unpushed=None),
            repo("~/magent/notes/empty", head=""),
        ]
        back = node_move.move_back(str(on_node.cfg), NAME, push=True)
        pushed = [d for n, d in on_node.calls if n == "push"]
        # A count of 0 is nothing to push; unknown (no upstream) is tried.
        assert pushed == ["~/magent/notes/api", "~/magent/notes/odd"]
        by_dir = {r.remote_dir: r for r in back.repos}
        assert set(by_dir) == {
            "~/magent/notes/api",
            "~/magent/notes/web",
            "~/magent/notes/odd",
        }
        assert by_dir["~/magent/notes/api"].pushed is True
        assert by_dir["~/magent/notes/api"].unpushed == 0
        assert by_dir["~/magent/notes/odd"].pushed is True
        assert by_dir["~/magent/notes/web"].pushed is False
        assert by_dir["~/magent/notes/api"].head == "0123456789ab"

    def test_without_push_nothing_is_pushed_and_the_work_left_is_warned(self, on_node):
        on_node.repos = [repo("~/magent/notes/api", unpushed=2)]
        back = node_move.move_back(str(on_node.cfg), NAME)
        assert "push" not in on_node.names()
        assert back.repos[0].unpushed == 2
        left = [s for s in back.steps if s.name == "work-left"]
        assert [s.status for s in left] == ["warn"]
        assert "not on origin" in left[0].detail
        assert "demo@box-second" in left[0].detail

    def test_a_failed_push_is_a_warning_and_the_tree_stays_unpushed(self, on_node):
        on_node.repos = [repo("~/magent/notes/api", unpushed=3)]
        on_node.pushed = (False, "! [rejected] main -> main")
        back = node_move.move_back(str(on_node.cfg), NAME, push=True)
        assert back.repos[0].pushed is False
        assert back.repos[0].unpushed == 3
        assert any(s.name == "push" and s.status == "warn" for s in back.steps)

    def test_clean_pushed_trees_leave_no_work_left_warning(self, on_node):
        on_node.repos = [repo("~/magent/notes/api")]
        back = node_move.move_back(str(on_node.cfg), NAME)
        assert [s for s in back.steps if s.name == "work-left"] == []

    def test_a_session_that_cannot_be_stopped_refuses_unless_forced(self, on_node):
        on_node.killed = None
        with pytest.raises(MoveError) as info:
            node_move.move_back(str(on_node.cfg), NAME)
        assert info.value.details["reason"] == "stop_failed"
        assert NAME in nodes.read_node_map()
        assert on_node.project()["node"] == NICK
        back = node_move.move_back(str(on_node.cfg), NAME, force=True)
        assert [s.status for s in back.steps if s.name == "stop"] == ["warn"]
        assert NAME not in nodes.read_node_map()

    def test_nothing_pulled_installs_nothing_but_still_comes_home(
        self, tmp_path, monkeypatch
    ):
        rig = make_rig(tmp_path, monkeypatch, project={"node": NICK})
        rig.place_on_node()
        back = node_move.move_back(str(rig.cfg), NAME)
        assert back.installed == []
        assert [s.status for s in back.steps if s.name == "install"] == ["skip"]
        assert back.conversation is None
        assert back.resume == "claude"
        assert NAME not in nodes.read_node_map()

    def test_start_runs_the_session_here(self, on_node, monkeypatch):
        from magent import control

        started = []

        result = types.SimpleNamespace(started=["notes"], already_live=[], failed=[])
        monkeypatch.setattr(
            control, "start", lambda path, names: started.append(names) or result
        )
        back = node_move.move_back(str(on_node.cfg), NAME, start=True)
        assert started == [[NAME]]
        assert back.started is True


def test_the_tmp_home_is_what_the_tests_write_under():
    assert os.fspath(Path.home()) in os.fspath(node_move._moves_path())
