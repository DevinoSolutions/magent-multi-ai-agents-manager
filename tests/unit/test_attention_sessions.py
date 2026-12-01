"""The attention engine sees a session, not a folder.

``watch``, the daemon's badges and pushes, and the API's ``hook_state`` all
read the engine. It used to know one record per working directory, so two
sessions sharing a folder were one row, and a turn that ended without a
``Stop`` stayed ``working`` until it aged out. The engine now reads each
session's own record and settles it against that session's live agent.
"""

from __future__ import annotations

import json
import time

import pytest

from magent import agent_state, attention, fleetview, psmux
from magent.attention import AgentStatus
from tests.unit._fake_psmux import make_fake_psmux

HOME_CWD = "C:/Users/someone"
W, D, N = agent_state.WORKING, agent_state.DONE, agent_state.NEEDS_INPUT


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_state, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(agent_state, "_swept_this_process", False)
    monkeypatch.setattr(agent_state, "_warned_files", set())


def _engine(agents=None, **kwargs) -> attention.AttentionEngine:
    return attention.AttentionEngine(
        agents=(lambda: agents) if agents is not None else None, **kwargs
    )


def _age_session_record(session: str, by_s: float) -> None:
    """Rewrite ``session``'s own record as if it were written ``by_s`` ago."""
    for path in agent_state.session_dir().glob("*.json"):
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec["session"] == session:
            rec["ts"] -= by_s
            path.write_text(json.dumps(rec), encoding="utf-8")


def _age_every_record(by_s: float) -> None:
    """Rewrite the whole store as if every record were written ``by_s`` ago."""
    paths = [*agent_state.STATE_DIR.glob("*.json")]
    paths += agent_state.session_dir().glob("*.json")
    for path in paths:
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["ts"] -= by_s
        path.write_text(json.dumps(rec), encoding="utf-8")


def _by_session(views) -> dict[str | None, attention.SessionView]:
    return {v.session: v for v in views}


class TestEachSessionIsItsOwnView:
    def test_two_sessions_in_one_folder_are_two_views(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, D, "s2", "chat-b")

        views = _by_session(_engine().poll())

        assert set(views) == {"chat-a", "chat-b"}
        assert (views["chat-a"].state, views["chat-b"].state) == (W, D)

    def test_the_folder_record_written_beside_it_is_not_a_second_view(self):
        agent_state.write_state(HOME_CWD, D, "s1", "chat-a")

        assert [v.session for v in _engine().poll()] == ["chat-a"]

    def test_a_record_from_outside_any_session_is_still_a_view(self):
        agent_state.write_state(HOME_CWD, D, "s1")

        (view,) = _engine().poll()

        assert (view.session, view.state, view.key) == (None, D, view.cwd)

    def test_a_newer_folder_record_from_outside_the_session_stays(self):
        agent_state.write_state(HOME_CWD, D, "s1", "chat-a")
        _age_session_record("chat-a", 60)
        agent_state.write_state(HOME_CWD, W, "s2")  # a bare agent, same folder

        views = _by_session(_engine().poll())

        assert set(views) == {"chat-a", None}
        assert views[None].state == W

    def test_a_session_is_named_by_its_project(self):
        agent_state.write_state("C:/work/tree-7", D, "s1", "My-App")

        (view,) = _engine(name_by_session={"My-App": "My App"}).poll()

        assert view.name == "My App"

    def test_an_unconfigured_session_is_named_by_itself(self):
        agent_state.write_state("C:/work/tree-7", D, "s1", "scratch")

        (view,) = _engine().poll()

        assert view.name == "scratch"

    def test_a_session_record_without_a_session_is_skipped(self):
        agent_state.write_state(HOME_CWD, D, "s1", "chat-a")
        path = next(agent_state.session_dir().glob("*.json"))
        rec = json.loads(path.read_text(encoding="utf-8"))
        del rec["session"]
        path.write_text(json.dumps(rec), encoding="utf-8")

        (view,) = _engine().poll()

        assert view.session is None  # the folder record is all there is


class TestTheViewIsSettledAgainstTheLiveAgent:
    def test_an_interrupted_turn_is_done(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        idle = {"chat-a": AgentStatus("idle", time.time() + 5)}

        (view,) = _engine(idle).poll()

        assert view.state == D
        assert view.raw_state == D  # settled, not demoted: nothing is stale

    def test_a_busy_agent_keeps_a_long_turn_working(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        _age_every_record(7200)
        busy = {"chat-a": AgentStatus("busy", time.time() - 7200)}

        (view,) = _engine(busy).poll()

        assert view.state == W

    def test_a_waiting_agent_needs_input(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        waiting = {"chat-a": AgentStatus("waiting", time.time())}

        (view,) = _engine(waiting).poll()

        assert view.state == N

    def test_with_no_agent_an_old_working_record_goes_idle(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        _age_every_record(7200)

        (view,) = _engine({}).poll()

        assert (view.state, view.raw_state) == (agent_state.IDLE, W)

    def test_another_sessions_agent_settles_nothing_here(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        other = {"chat-b": AgentStatus("idle", time.time() + 5)}

        (view,) = _engine(other).poll()

        assert view.state == W

    def test_a_folder_record_is_never_settled(self):
        agent_state.write_state(HOME_CWD, W, "s1")
        idle = {"chat-a": AgentStatus("idle", time.time() + 5)}

        (view,) = _engine(idle).poll()

        assert view.state == W


class TestTransitionsAndDebounceArePerSession:
    def test_one_session_finishing_is_one_transition(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, W, "s2", "chat-b")
        engine = _engine()
        engine.transitions(engine.poll())

        agent_state.write_state(HOME_CWD, D, "s2", "chat-b")
        changed = engine.transitions(engine.poll())

        assert [(t.view.session, t.prev_state, t.view.state) for t in changed] == [
            ("chat-b", W, D)
        ]

    def test_two_sessions_in_one_folder_do_not_share_a_debounce(self):
        agent_state.write_state(HOME_CWD, N, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, N, "s2", "chat-b")
        engine = _engine()
        first, second = engine.poll()

        assert engine.should_fire(first.key, "toast:needs-input") is True
        assert engine.should_fire(second.key, "toast:needs-input") is True
        assert engine.should_fire(first.key, "toast:needs-input") is False


class TestTheRowJoinsItsOwnSession:
    def _shared_folder(self, tmp_config, tmp_path, monkeypatch):
        """Two sessions configured on ONE folder, both live."""
        (tmp_path / "shared").mkdir()
        fake = make_fake_psmux(tmp_path, live=["chat-a", "chat-b"])
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 60.0)
        folder = str(tmp_path / "shared")
        cfg = tmp_config(
            {
                "version": 4,
                "projects": [
                    {"path": folder, "title": "chat-a"},
                    {"path": folder, "title": "chat-b"},
                ],
            }
        )
        return cfg, folder

    def test_sessions_sharing_a_folder_report_their_own_state(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, folder = self._shared_folder(tmp_config, tmp_path, monkeypatch)
        agent_state.write_state(folder, W, "s1", "chat-a")
        agent_state.write_state(folder, D, "s2", "chat-b")

        a, b = fleetview.rows(cfg, include_pane=False)

        assert (a.hook_state, b.hook_state) == ("working", "done")
        assert (a.session_id, b.session_id) == ("s1", "s2")

    def test_a_session_that_wrote_nothing_does_not_borrow_its_neighbours(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, folder = self._shared_folder(tmp_config, tmp_path, monkeypatch)
        agent_state.write_state(folder, W, "s1", "chat-a")

        a, b = fleetview.rows(cfg, include_pane=False)

        assert (a.hook_state, b.hook_state) == ("working", None)

    def test_the_status_column_does_not_borrow_it_either(
        self, tmp_config, tmp_path, monkeypatch
    ):
        _cfg, folder = self._shared_folder(tmp_config, tmp_path, monkeypatch)
        agent_state.write_state(folder, W, "s1", "chat-a")

        states = fleetview.session_states(
            {"chat-a": folder, "chat-b": folder}, agents={}
        )

        assert (states["chat-a"][0], states["chat-b"][0]) == (W, None)

    def test_a_record_from_outside_any_session_still_joins_by_folder(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, folder = self._shared_folder(tmp_config, tmp_path, monkeypatch)
        agent_state.write_state(folder, D, "s1")

        a, b = fleetview.rows(cfg, include_pane=False)

        assert (a.hook_state, b.hook_state) == ("done", "done")

    def test_the_row_is_settled_against_the_live_agent(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, folder = self._shared_folder(tmp_config, tmp_path, monkeypatch)
        agent_state.write_state(folder, W, "s1", "chat-a")
        monkeypatch.setattr(
            fleetview,
            "live_agent_statuses",
            lambda: {"chat-a": AgentStatus("idle", time.time() + 5)},
        )

        a, _b = fleetview.rows(cfg, include_pane=False)

        assert (a.hook_state, a.hook_state_stale) == ("done", False)


class TestAFolderRecordAnotherAgentWrote:
    """Sessions sharing a folder share its record: whoever wrote last. A
    session whose hooks have written nothing of its own must not read it as
    its own state when the agent ids say it is somebody else's."""

    def _two_agents(self, b_status: str) -> dict[str, AgentStatus]:
        now = time.time()
        return {
            "chat-a": AgentStatus("busy", now - 5, frozenset({"s1"})),
            "chat-b": AgentStatus(b_status, now - 900, frozenset({"s2"})),
        }

    def _shared_folder(self, tmp_config, tmp_path, monkeypatch, b_status):
        (tmp_path / "shared").mkdir()
        fake = make_fake_psmux(tmp_path, live=["chat-a", "chat-b"])
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
        folder = str(tmp_path / "shared")
        cfg = tmp_config(
            {
                "version": 4,
                "projects": [
                    {"path": folder, "title": "chat-a"},
                    {"path": folder, "title": "chat-b"},
                ],
            }
        )
        agents = self._two_agents(b_status)
        monkeypatch.setattr(fleetview, "live_agent_statuses", lambda: agents)
        agent_state.write_state(folder, W, "s1")  # chat-a's agent, old hooks
        return cfg, folder, agents

    def test_an_idle_neighbour_does_not_read_as_working(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, _folder, _agents = self._shared_folder(
            tmp_config, tmp_path, monkeypatch, "idle"
        )

        a, b = fleetview.rows(cfg, include_pane=False)

        assert (a.hook_state, b.hook_state) == ("working", None)

    def test_a_busy_neighbour_is_working_on_its_agents_word(
        self, tmp_config, tmp_path, monkeypatch
    ):
        cfg, _folder, _agents = self._shared_folder(
            tmp_config, tmp_path, monkeypatch, "busy"
        )

        _a, b = fleetview.rows(cfg, include_pane=False)

        assert (b.hook_state, b.session_id) == ("working", None)

    def test_a_waiting_neighbour_needs_input(self, tmp_config, tmp_path, monkeypatch):
        cfg, _folder, _agents = self._shared_folder(
            tmp_config, tmp_path, monkeypatch, "waiting"
        )

        _a, b = fleetview.rows(cfg, include_pane=False)

        assert b.hook_state == "needs-input"

    def test_the_status_column_gives_the_same_answer(
        self, tmp_config, tmp_path, monkeypatch
    ):
        _cfg, folder, agents = self._shared_folder(
            tmp_config, tmp_path, monkeypatch, "idle"
        )

        states = fleetview.session_states(
            {"chat-a": folder, "chat-b": folder}, agents=agents
        )

        assert (states["chat-a"][0], states["chat-b"][0]) == (W, None)

    def test_a_record_with_no_agent_id_stands(self):
        agent = AgentStatus("idle", 1.0, frozenset({"s2"}))

        assert attention.is_foreign(None, agent) is False
        assert attention.is_foreign("s1", AgentStatus("idle", 1.0)) is False
        assert attention.is_foreign("s1", None) is False
        assert attention.is_foreign("s2", agent) is False
        assert attention.is_foreign("s1", agent) is True


class TestTheLiveAgentsNameTheirSessions:
    def test_every_agent_in_a_session_is_listed(self, monkeypatch):
        from magent.sessions import claude
        from magent.sessions.live import LiveSession, SessionScan

        def _live(pid: int, sid: str, status: str, mux: str) -> LiveSession:
            return LiveSession(
                pid=pid,
                created=1,
                image="claude.exe",
                session_id=sid,
                cwd=HOME_CWD,
                status=status,
                status_ts=float(pid),
                kind="interactive",
                quiet=False,
                mux_session=mux,
            )

        scan = SessionScan(
            sessions={
                1: _live(1, "lead", "idle", "chat-a"),
                2: _live(2, "mate", "busy", "chat-a"),
                3: _live(3, "solo", "idle", "chat-b"),
            },
            unusable=frozenset(),
        )
        monkeypatch.setattr(claude, "read_session_files", lambda _dir: scan)

        agents = fleetview.live_agent_statuses()

        assert agents["chat-a"] == AgentStatus("busy", 2.0, frozenset({"lead", "mate"}))
        assert agents["chat-b"].session_ids == frozenset({"solo"})


class TestASiblingReadsTheFolderRecordASessionCovered:
    """A wrote its own record, so its folder record is a duplicate in the
    views. B shares the folder and has written nothing: its row still has to
    be answered from that record and B's own agent."""

    def _rows(self, tmp_config, tmp_path, monkeypatch, b_status):
        (tmp_path / "shared").mkdir()
        fake = make_fake_psmux(tmp_path, live=["chat-a", "chat-b"])
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
        folder = str(tmp_path / "shared")
        cfg = tmp_config(
            {
                "version": 4,
                "projects": [
                    {"path": folder, "title": "chat-a"},
                    {"path": folder, "title": "chat-b"},
                ],
            }
        )
        now = time.time()
        agents = {
            "chat-a": AgentStatus("busy", now - 5, frozenset({"s1"})),
            "chat-b": AgentStatus(b_status, now - 900, frozenset({"s2"})),
        }
        monkeypatch.setattr(fleetview, "live_agent_statuses", lambda: agents)
        agent_state.write_state(folder, W, "s1", "chat-a")
        return fleetview.rows(cfg, include_pane=False)

    def test_a_busy_sibling_is_working(self, tmp_config, tmp_path, monkeypatch):
        a, b = self._rows(tmp_config, tmp_path, monkeypatch, "busy")

        assert (a.hook_state, b.hook_state) == ("working", "working")
        assert (a.session_id, b.session_id) == ("s1", None)

    def test_an_idle_sibling_is_blank(self, tmp_config, tmp_path, monkeypatch):
        _a, b = self._rows(tmp_config, tmp_path, monkeypatch, "idle")

        assert b.hook_state is None


class TestAnAgentMissingForOneReadKeepsItsStatus:
    def _flaky_engine(self, clock):
        reads = iter(
            [
                {"chat-a": AgentStatus("idle", time.time() + 5)},
                {},  # the registry file caught mid-write
                {},
            ]
        )
        return attention.AttentionEngine(agents=lambda: next(reads), now=clock)

    def test_a_settled_state_does_not_flap(self):
        agent_state.write_state(HOME_CWD, N, "s1", "chat-a")
        start = time.time()
        times = iter([start, start + 2])
        engine = self._flaky_engine(lambda: next(times))
        engine.transitions(engine.poll())

        assert engine.transitions(engine.poll()) == []

    def test_an_agent_gone_for_longer_is_gone(self):
        agent_state.write_state(HOME_CWD, N, "s1", "chat-a")
        start = time.time()
        times = iter([start, start + 2, start + 2 + attention.AGENT_HOLD_S + 1])
        engine = self._flaky_engine(lambda: next(times))
        engine.poll()
        engine.poll()

        (view,) = engine.poll()

        assert view.state == N


class TestAWriteNeverShowsAFolderRecordAhead:
    def test_the_sessions_record_is_written_first(self, monkeypatch):
        written: list[str] = []
        real = agent_state._write_record

        def _spy(path, payload):
            written.append("session" if "session" in payload else "folder")
            real(path, payload)

        monkeypatch.setattr(agent_state, "_write_record", _spy)

        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")

        assert written == ["session", "folder"]

    def test_the_folder_store_is_read_first(self, monkeypatch):
        read: list[str] = []
        monkeypatch.setattr(
            agent_state, "all_states", lambda: read.append("folder") or []
        )
        monkeypatch.setattr(
            agent_state, "all_session_states", lambda: read.append("session") or []
        )

        _engine().poll()

        assert read == ["folder", "session"]


OTHER_CWD = "C:/Users/someone/work/api"
THIRD_CWD = "C:/Users/someone/work/web"


class TestAnAgentWorkingAcrossFoldersIsOneView:
    """A session's agent reports whichever folder it is in. Its session record
    follows it; the folder records it left behind are still its own, not rows
    of their own."""

    def test_the_folders_it_left_are_not_views(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(OTHER_CWD, W, "s1", "chat-a")
        agent_state.write_state(THIRD_CWD, W, "s1", "chat-a")

        assert [v.session for v in _engine().poll()] == ["chat-a"]

    def test_moving_between_folders_is_not_a_new_row_each_time(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        engine = _engine()
        engine.transitions(engine.poll())

        changed = []
        for cwd in (OTHER_CWD, HOME_CWD, THIRD_CWD, OTHER_CWD):
            agent_state.write_state(cwd, W, "s1", "chat-a")
            changed += engine.transitions(engine.poll())

        assert [(t.view.name, t.prev_state, t.view.state) for t in changed] == []

    def test_the_same_agent_later_outside_any_session_is_a_view_again(self):
        agent_state.write_state(HOME_CWD, D, "s1", "chat-a")
        _age_session_record("chat-a", 60)
        agent_state.write_state(OTHER_CWD, W, "s1")  # resumed in a bare terminal

        views = _by_session(_engine().poll())

        assert set(views) == {"chat-a", None}
        assert (views[None].cwd, views[None].state) == (agent_state._norm(OTHER_CWD), W)

    def test_another_agents_record_in_a_folder_it_left_stays(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(OTHER_CWD, W, "s1", "chat-a")
        agent_state.write_state(HOME_CWD, D, "s2")  # a bare agent, same folder

        views = _by_session(_engine().poll())

        assert set(views) == {"chat-a", None}
        assert (views[None].cwd, views[None].state) == (agent_state._norm(HOME_CWD), D)

    def test_a_session_without_its_own_record_still_joins_the_folder(self):
        agent_state.write_state(HOME_CWD, W, "s1", "chat-a")
        agent_state.write_state(OTHER_CWD, W, "s1", "chat-a")
        engine = _engine()
        engine.poll()

        view = engine.for_session("chat-a", agent_state._norm(HOME_CWD))

        assert view is not None and view.state == W
