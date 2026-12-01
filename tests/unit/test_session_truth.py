"""Is a session REALLY working, done or blocked -- and how fast can the picker
say so.

Three things made the picker's status column unreliable, each pinned here:

* a state record was keyed by working directory, so sessions sharing a folder
  overwrote one another and an agent that moved into a worktree reported
  somewhere nobody read -- records are now ALSO keyed by multiplexer session;
* some endings fire no ``Stop`` (a user interrupt, an API error), so a record
  said ``working`` long after the turn was over -- ``StopFailure`` is wired,
  and readers settle the record against the agent's own live status;
* every paint re-probed the whole fleet -- the picker reuses a recent sweep.
"""

from __future__ import annotations

import json
import time

import pytest

from magent import agent_state, fleetview, state_hook
from magent.cli import session_picker
from magent.fleetview import AgentStatus
from magent.sessions import claude

HOME_CWD = "C:/Users/someone"


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_state, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(agent_state, "_swept_this_process", False)
    monkeypatch.setattr(agent_state, "_warned_files", set())
    monkeypatch.delenv("PSMUX_SESSION", raising=False)


def _state(cwd: str, session: str | None = None) -> str | None:
    rec = agent_state.state_for(cwd, session=session)
    state = rec.get("state") if rec else None
    return state if isinstance(state, str) else None


class TestARecordIsKeyedBySessionToo:
    def test_two_sessions_in_one_folder_keep_their_own_state(self):
        agent_state.write_state(HOME_CWD, agent_state.WORKING, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s2", "chat-b")

        assert _state(HOME_CWD, "chat-a") == agent_state.WORKING
        assert _state(HOME_CWD, "chat-b") == agent_state.DONE

    def test_the_folder_record_is_still_written_unchanged(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")

        rec = agent_state.state_for(HOME_CWD)
        assert rec is not None
        assert set(rec) == {"state", "ts", "cwd", "session_id"}

    def test_the_session_record_names_its_session(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")

        rec = agent_state.state_for(HOME_CWD, session="chat-a")
        assert rec is not None
        assert rec["session"] == "chat-a"

    def test_a_session_with_no_record_of_its_own_reads_the_folder(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1")

        assert _state(HOME_CWD, "chat-a") == agent_state.DONE

    def test_the_folder_store_never_lists_session_records(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s2", "chat-b")

        assert len(agent_state.read_store(agent_state.STATE_DIR)) == 1

    def test_clear_removes_the_sessions_record(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")

        agent_state.clear_state(HOME_CWD, "chat-a")

        assert agent_state.read_record(HOME_CWD, "chat-a") == (None, False)

    def test_an_unreadable_session_record_is_unknown_not_absent(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")
        path = next(agent_state.session_dir().glob("*.json"))
        path.write_text("{not json", encoding="utf-8")

        assert agent_state.read_record(HOME_CWD, "chat-a") == (None, True)

    def test_retention_ages_session_records_out(self):
        agent_state.write_state(HOME_CWD, agent_state.DONE, "s1", "chat-a")

        removed = agent_state.sweep_stale(ttl=10, now=time.time() + 60)

        assert removed == 2
        assert list(agent_state.session_dir().glob("*.json")) == []


def _event(event: str, cwd: str = HOME_CWD, **extra: object) -> dict[str, object]:
    return {"hook_event_name": event, "cwd": cwd, "session_id": "sid-1", **extra}


class TestTheHookWritesForItsMultiplexerSession:
    def test_the_session_comes_from_the_pane_environment(self, monkeypatch):
        monkeypatch.setenv("PSMUX_SESSION", "chat-a")

        state_hook.handle_claude(_event("UserPromptSubmit"))

        assert _state(HOME_CWD, "chat-a") == agent_state.WORKING

    def test_an_agent_that_moved_into_a_worktree_still_reports_its_session(
        self, monkeypatch
    ):
        monkeypatch.setenv("PSMUX_SESSION", "proj")
        state_hook.handle_claude(_event("UserPromptSubmit", cwd="C:/proj"))

        state_hook.handle_claude(_event("Stop", cwd="C:/proj/.worktrees/x"))

        assert _state("C:/proj", "proj") == agent_state.DONE

    def test_outside_a_multiplexer_only_the_folder_record_is_written(self):
        state_hook.handle_claude(_event("Stop"))

        assert _state(HOME_CWD) == agent_state.DONE
        assert not agent_state.session_dir().exists()

    def test_session_end_clears_the_sessions_record(self, monkeypatch):
        monkeypatch.setenv("PSMUX_SESSION", "chat-a")
        state_hook.handle_claude(_event("Stop"))

        state_hook.handle_claude(_event("SessionEnd"))

        assert agent_state.read_record(HOME_CWD, "chat-a") == (None, False)


class TestATurnThatEndedOnAnApiErrorIsAnError:
    def test_stop_failure_writes_error(self):
        state_hook.handle_claude(_event("UserPromptSubmit"))

        state_hook.handle_claude(_event("StopFailure", error="rate_limit"))

        assert _state(HOME_CWD) == agent_state.ERROR


class TestOnlyABlockingNotificationNeedsInput:
    @pytest.mark.parametrize(
        "kind",
        [
            "permission_prompt",
            "elicitation_dialog",
            "elicitation_url_dialog",
            "agent_needs_input",
        ],
    )
    def test_a_blocking_type_flips_the_state(self, kind):
        state_hook.handle_claude(_event("Notification", notification_type=kind))

        assert _state(HOME_CWD) == agent_state.NEEDS_INPUT

    @pytest.mark.parametrize(
        "kind", ["idle_prompt", "auth_success", "agent_completed", "something_new"]
    )
    def test_any_other_type_leaves_a_finished_session_alone(self, kind):
        state_hook.handle_claude(_event("Stop"))

        state_hook.handle_claude(_event("Notification", notification_type=kind))

        assert _state(HOME_CWD) == agent_state.DONE

    def test_a_payload_without_a_type_is_judged_by_its_message(self):
        state_hook.handle_claude(_event("Notification", message="Permission needed"))

        assert _state(HOME_CWD) == agent_state.NEEDS_INPUT


class TestASubagentNeverEndsTheSession:
    @pytest.mark.parametrize("event", ["Stop", "SessionStart", "SessionEnd"])
    def test_its_lifecycle_events_are_ignored(self, event):
        state_hook.handle_claude(_event("UserPromptSubmit"))

        state_hook.handle_claude(_event(event, agent_id="agent-7"))

        assert _state(HOME_CWD) == agent_state.WORKING

    def test_its_prompt_still_blocks_the_session(self):
        state_hook.handle_claude(_event("UserPromptSubmit"))

        state_hook.handle_claude(
            _event(
                "Notification",
                agent_id="agent-7",
                notification_type="permission_prompt",
            )
        )

        assert _state(HOME_CWD) == agent_state.NEEDS_INPUT


def _session_file(**extra: object) -> str:
    return json.dumps(
        {
            "pid": 4242,
            "sessionId": "68545949-e75e-4cb4-a81e-183a5c3d004b",
            "cwd": "C:\\Users\\someone",
            "procStart": "134402623941832774",
            "kind": "interactive",
            "status": "busy",
            "statusUpdatedAt": 1795789269221,
            **extra,
        }
    )


class TestClaudeNamesItsMultiplexerSession:
    def test_the_session_is_read_from_the_tmux_field(self):
        parsed = claude._parse_session_file("4242", _session_file(tmux="chat-a:@1.%1"))

        assert parsed is not None
        assert parsed.mux_session == "chat-a"

    @pytest.mark.parametrize("tmux", [None, "", 7, ":@1.%1"])
    def test_a_file_that_names_none_is_still_usable(self, tmux):
        parsed = claude._parse_session_file("4242", _session_file(tmux=tmux))

        assert parsed is not None
        assert parsed.mux_session is None

    def test_a_file_without_the_field_is_still_usable(self):
        parsed = claude._parse_session_file("4242", _session_file())

        assert parsed is not None
        assert parsed.mux_session is None


W = agent_state.WORKING
D = agent_state.DONE
N = agent_state.NEEDS_INPUT
E = agent_state.ERROR
IDLE = agent_state.IDLE


class TestTheRecordIsSettledAgainstTheLiveAgent:
    def test_no_live_agent_leaves_the_record_alone(self):
        assert fleetview.settle(W, 100.0, None) == (W, 100.0, False)

    def test_an_interrupted_turn_is_done(self):
        # The last tool call was at 100; the agent went idle at 130 and no
        # Stop ever fired.
        assert fleetview.settle(W, 100.0, AgentStatus("idle", 130.0)) == (
            D,
            130.0,
            True,
        )

    def test_a_turn_that_just_began_is_still_working(self):
        # UserPromptSubmit at 200, the agent's own status still the old idle.
        assert fleetview.settle(W, 200.0, AgentStatus("idle", 130.0)) == (
            W,
            200.0,
            False,
        )

    def test_a_busy_agent_is_working_whatever_the_last_event_said(self):
        for state in (D, E, IDLE, None):
            got = fleetview.settle(state, 100.0, AgentStatus("busy", 90.0))
            assert got == (W, 90.0, True)

    def test_a_busy_agent_keeps_the_hooks_own_activity_time(self):
        assert fleetview.settle(W, 100.0, AgentStatus("busy", 10.0)) == (
            W,
            100.0,
            True,
        )

    def test_a_subagents_prompt_blocks_a_busy_session(self):
        assert fleetview.settle(N, 100.0, AgentStatus("busy", 90.0)) == (
            N,
            100.0,
            True,
        )

    def test_a_prompt_answered_since_is_working_again(self):
        assert fleetview.settle(N, 100.0, AgentStatus("busy", 150.0)) == (
            W,
            150.0,
            True,
        )

    def test_a_waiting_agent_needs_input(self):
        assert fleetview.settle(W, 100.0, AgentStatus("waiting", 120.0)) == (
            N,
            120.0,
            True,
        )

    def test_a_dismissed_prompt_is_done(self):
        assert fleetview.settle(N, 100.0, AgentStatus("idle", 140.0)) == (
            D,
            140.0,
            True,
        )

    @pytest.mark.parametrize("state", [D, E, IDLE, agent_state.PARKED, None])
    def test_an_idle_agent_changes_nothing_else(self, state):
        assert fleetview.settle(state, 100.0, AgentStatus("idle", 140.0)) == (
            state,
            100.0,
            False,
        )


class TestThePickersColumn:
    def test_sessions_sharing_a_folder_each_show_their_own_state(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, D, "s2", "chat-b")

        got = fleetview.session_states(
            {"chat-a": HOME_CWD, "chat-b": HOME_CWD}, agents={}
        )

        assert got["chat-a"][0] == W
        assert got["chat-b"][0] == D

    def test_a_long_running_busy_agent_never_ages_out(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        path = next(agent_state.session_dir().glob("*.json"))
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["ts"] = time.time() - 7200  # two hours since its last own tool call
        path.write_text(json.dumps(rec), encoding="utf-8")
        busy = {"chat-a": AgentStatus("busy", time.time() - 9000)}

        assert fleetview.session_states({"chat-a": HOME_CWD})["chat-a"][0] is None
        got = fleetview.session_states({"chat-a": HOME_CWD}, agents=busy)

        assert got["chat-a"][0] == W

    def test_a_stale_working_record_beside_an_idle_agent_is_done(self):
        # The record is newer than the agent's idle (so `settle` keeps it) and
        # far past its window: nobody believes it, and the agent is idle.
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        path = next(agent_state.session_dir().glob("*.json"))
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["ts"] = time.time() - 7200
        path.write_text(json.dumps(rec), encoding="utf-8")
        idle = {"chat-a": AgentStatus("idle", time.time() - 9000)}

        got = fleetview.session_states({"chat-a": HOME_CWD}, agents=idle)

        assert got["chat-a"][0] == D

    def test_a_busy_agent_with_no_record_at_all_is_working(self):
        busy = {"chat-a": AgentStatus("busy", time.time() - 30)}

        state, age = fleetview.session_states({"chat-a": HOME_CWD}, agents=busy)[
            "chat-a"
        ]

        assert state == W
        assert age is not None
        assert 25 < age < 60

    def test_an_interrupted_session_shows_done(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        idle = {"chat-a": AgentStatus("idle", time.time() + 5)}

        got = fleetview.session_states({"chat-a": HOME_CWD}, agents=idle)

        assert got["chat-a"][0] == D


class _FakePsmux:
    """Stands in for ``magent.psmux``: records every sweep it is asked for."""

    def __init__(self, live: set[str]) -> None:
        self.live = live
        self.sweeps: list[list[str]] = []

    def live_sessions(
        self, names: list[str], psmux: str | None = None, *, retries: int = 1
    ) -> list[str]:
        assert retries == 0  # the picker owns the retry: see _live_sessions
        self.sweeps.append(list(names))
        return [n for n in names if n in self.live]


@pytest.fixture
def fake_psmux(monkeypatch):
    import magent

    fake = _FakePsmux({"a", "c"})
    # `from magent import psmux` inside the picker reads the package attribute.
    monkeypatch.setattr(magent, "psmux", fake)
    return fake


class TestThePickerReusesARecentSweep:
    NAMES = ("a", "b", "c")

    def test_the_first_paint_sweeps_and_retries_every_miss(self, fake_psmux):
        live, cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert (live, cached) == (["a", "c"], False)
        assert fake_psmux.sweeps == [["a", "b", "c"], ["b"]]

    def test_a_repaint_inside_the_window_probes_nothing(self, fake_psmux):
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()

        live, cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert (live, cached) == (["a", "c"], True)
        assert fake_psmux.sweeps == []

    def test_an_expired_sweep_is_redone_without_reprobing_known_dead(
        self, fake_psmux, monkeypatch
    ):
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()
        monkeypatch.setattr(session_picker, "_LIVE_CACHE_TTL_S", -1.0)

        live, cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert (live, cached) == (["a", "c"], False)
        assert fake_psmux.sweeps == [["a", "b", "c"]]  # "b" was down before too

    def test_a_session_that_was_live_and_now_misses_is_probed_again(
        self, fake_psmux, monkeypatch
    ):
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()
        fake_psmux.live = {"a"}
        monkeypatch.setattr(session_picker, "_LIVE_CACHE_TTL_S", -1.0)

        live, _cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert live == ["a"]
        assert fake_psmux.sweeps == [["a", "b", "c"], ["c"]]

    def test_a_changed_session_list_is_swept_afresh(self, fake_psmux):
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()

        _live, cached = session_picker._live_sessions(["a", "b", "c", "d"], "psmux")

        assert cached is False
        assert fake_psmux.sweeps[0] == ["a", "b", "c", "d"]

    def test_a_sweep_that_found_nothing_is_never_reused(self, fake_psmux):
        fake_psmux.live = set()
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()

        _live, cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert cached is False
        assert fake_psmux.sweeps != []

    def test_a_dropped_cache_forces_a_sweep(self, fake_psmux):
        session_picker._live_sessions(list(self.NAMES), "psmux")
        fake_psmux.sweeps.clear()

        session_picker._drop_live_cache()
        _live, cached = session_picker._live_sessions(list(self.NAMES), "psmux")

        assert cached is False
