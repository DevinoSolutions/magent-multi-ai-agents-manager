"""control: the fleet verbs as data, against the real on-disk fake psmux."""

from __future__ import annotations

import threading
import time

import pytest

from magent import control, fleetview, launch, nodes, psmux, remote_mux
from magent import fleet as fleet_mod
from tests.unit._fake_psmux import make_fake_psmux

MID = "·"
CARET = chr(0x276F)
IDLE = f"done.\n{CARET} \nFable 5.1 {MID} high"
DIALOG = f"Do you want to proceed?\n{CARET} 1. Yes\n  2. No\nFable 5.1 {MID} high"
BUSY = f"* Working (3s {MID} esc to interrupt)\nFable 5.1 {MID} high"


def _node_row(session: str, nick: str, state: str) -> fleetview.SessionRow:
    """A pool-node row as ``fleetview.rows`` reports one from the sync
    daemon's last pull (no ssh is dialled to build it)."""
    return fleetview.SessionRow(
        session=session,
        name=session,
        path="",
        cwd=None,
        group=None,
        tool=None,
        enabled=True,
        node=nick,
        live=state == "live",
        hook_state=None,
        hook_state_ts=None,
        hook_state_age_s=None,
        hook_state_stale=False,
        pane_state=None,
        pane_state_ts=None,
        node_state=fleetview.NODE_STATES[state],
        model=None,
        effort=None,
        session_id=None,
    )


class _FakeNode:
    """``remote_mux``'s three pane functions, recorded: what the node was
    typed (``events``: ``("text", ...)`` / ``("keys", [...])``) and a pane
    scripted per read. ``panes`` is consumed one read at a time, the last one
    sticking; pressing Enter swaps in ``after_enter`` (the agent reacting)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []
        self.panes: list[str | None] = [IDLE]
        self.after_enter: str | None = None
        self.accept_text = True
        self.accept_keys = True

    def capture(self, _node, _sid) -> str | None:
        return self.panes.pop(0) if len(self.panes) > 1 else self.panes[0]

    def text(self, _node, _sid, text) -> bool:
        self.events.append(("text", text))
        return self.accept_text

    def keys(self, _node, _sid, keys) -> bool:
        self.events.append(("keys", list(keys)))
        if self.accept_keys and "Enter" in keys and self.after_enter is not None:
            self.panes = [self.after_enter]
        return self.accept_keys


def _slow_pane(fake, monkeypatch) -> None:
    """Make every capture outrun the clock (the recorder sleeps for real: the
    in-process ``time.sleep`` stub does not reach the child)."""
    fake.set_capture_delay(1.5)
    monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def _patient_capture(monkeypatch):
    monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 60.0)


@pytest.fixture
def fleet(tmp_config, tmp_path, monkeypatch):
    fake = make_fake_psmux(tmp_path, pane=IDLE, live=["caramel"])
    monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
    cfg = tmp_config(
        {
            "version": 4,
            "projects": [
                {"path": str(tmp_path / "caramel"), "title": "caramel"},
                {"path": str(tmp_path / "upup"), "title": "upup"},
                {"path": str(tmp_path / "sky"), "title": "sky", "node": "cloud"},
            ],
        }
    )
    return fake, cfg


@pytest.fixture
def node(fleet, monkeypatch):
    """A LIVE pool-node session ``remote1`` on node ``box``: its row comes
    from the sync daemon's last pull and every ssh call is the ``_FakeNode``'s."""
    _fake, cfg = fleet
    fake = _FakeNode()
    monkeypatch.setattr(
        fleetview, "row_for", lambda *_a, **_k: _node_row("remote1", "box", "live")
    )
    monkeypatch.setattr(nodes, "node_for_nick", lambda *_a, **_k: "the-node")
    monkeypatch.setattr(remote_mux, "capture_pane", fake.capture)
    monkeypatch.setattr(remote_mux, "send_text", fake.text)
    monkeypatch.setattr(remote_mux, "send_keys", fake.keys)
    return fake, cfg


class TestTargets:
    def test_an_unknown_session_is_not_found(self, fleet):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "ghost")
        assert err.value.code == "not_found"

    def test_fuzzy_names_are_not_resolved_here(self, fleet):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "cara")
        assert err.value.code == "not_found"

    def test_a_configured_session_that_is_down_is_not_found(self, fleet):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "upup")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )

    def test_a_cloud_session_is_a_conflict(self, fleet):
        fake, cfg = fleet
        fake.set_live(["caramel", "sky"])
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "sky", "hello there friend")
        assert (err.value.code, err.value.details) == (
            "conflict",
            {"reason": "cloud", "cloud_session_id": None, "cloud_session_title": None},
        )
        assert fake.send_key_calls() == []

    def test_no_psmux_is_unavailable(self, fleet, monkeypatch):
        _fake, cfg = fleet
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: None)
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "caramel")
        assert err.value.code == "unavailable"

    def test_set_model_still_refuses_a_pool_node_session(self, fleet, monkeypatch):
        fake, cfg = fleet
        monkeypatch.setattr(
            fleetview, "row_for", lambda *_a, **_k: _node_row("remote1", "box", "live")
        )
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "remote1", "opus")
        assert (err.value.code, err.value.details) == ("conflict", {"reason": "node"})
        assert "node box" in err.value.message
        assert fake.send_key_calls() == []

    def test_the_target_alone_is_probed_with_a_bounded_wait(self, fleet, monkeypatch):
        # Every verb starts with one row: one `has-session` for the target
        # (not the fleet's fan-out), bounded by the capture budget so a
        # wedged psmux cannot park the request, and no pane read before the
        # verb's own.
        fake, cfg = fleet
        seen: list[tuple[list[str], float | None, int]] = []
        real = psmux.live_sessions

        def _live(names, psmux=None, *, timeout=None, retries=1):
            seen.append((list(names), timeout, retries))
            return real(names, psmux, timeout=timeout, retries=retries)

        monkeypatch.setattr(psmux, "live_sessions", _live)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 7.5)

        row = control._row(cfg, "caramel")

        assert (row.session, row.live, row.pane_state) == ("caramel", True, None)
        # No retry: the three-state re-probe below is the verb's retry.
        assert seen == [(["caramel"], 7.5, 0)]
        assert [c for c in fake.calls() if "capture-pane" in c] == []

    def test_a_probe_that_runs_out_never_makes_the_session_not_found(
        self, fleet, monkeypatch
    ):
        # The bounded sweep folds a late `has-session` into "not live"; a
        # verb may not (not_found points a client at `start`). The verb goes
        # ahead: the prompt and its Enter reach the pane. (The read-back after
        # the send shares the 0.3s budget, which the Python shim cannot
        # promise on a loaded box, so its outcome is not pinned here.)
        fake, cfg = fleet
        fake.set_has_session_delay(1.0)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)

        result = control.send(cfg, "caramel", "hello there friend")

        assert result.session == "caramel"
        assert [s[-1] for s in fake.send_key_calls()] == ["hello there friend", "Enter"]

    def test_an_unknown_liveness_reads_live_with_the_pane_unread(
        self, fleet, monkeypatch
    ):
        fake, cfg = fleet
        fake.set_has_session_delay(1.0)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)

        row = control._row(cfg, "caramel")

        # Not the sweep's `dead`: no pane was read, and the verb reads its own.
        assert (row.live, row.pane_state, row.pane_state_ts) == (True, None, None)

    def test_a_session_psmux_calls_absent_is_not_found_at_once(self, fleet):
        fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "upup")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )
        # The sweep (no retry) and the one three-state re-probe: every probe
        # named the target alone, and nothing was sent.
        assert [c[c.index("-t") + 1] for c in fake.calls() if "has-session" in c] == [
            "upup",
            "upup",
        ]
        assert fake.send_key_calls() == []

    def test_a_row_lookup_never_loads_the_typed_config(self, fleet, monkeypatch):
        from magent import config as config_mod

        _fake, cfg = fleet

        def _boom(_path):
            raise AssertionError("load_config called")

        monkeypatch.setattr(config_mod, "load_config", _boom)

        assert control._row(cfg, "caramel").live is True


class TestSend:
    def test_pastes_literally_then_presses_enter(self, fleet):
        fake, cfg = fleet
        result = control.send(cfg, "caramel", "Refactor the parser thoroughly")
        assert result == control.SendResult("caramel", True, "idle")
        sends = fake.send_key_calls()
        assert sends[0][-1] == "Refactor the parser thoroughly"
        assert "-l" in sends[0]
        assert sends[1][-1] == "Enter"
        assert "-l" not in sends[1]

    def test_two_sends_to_one_session_never_interleave(self, fleet, monkeypatch):
        """Two overlapping sends (two API requests) must land as paste, Enter,
        paste, Enter -- never paste, paste, Enter, Enter, which submits ONE
        merged prompt while both report confirmed. After its paste, each
        send waits (bounded) for the other to paste too: unserialised that
        rendezvous meets and forces the interleave; serialised it times out,
        because the other send cannot paste until this one's Enter is in."""
        fake, cfg = fleet
        real = psmux.send_keys
        order: list[str] = []
        guard = threading.Lock()
        both_pasted = threading.Condition(guard)
        pasted = [0]

        def _recorded(session, keys, *, literal=False, **kw):
            ok = real(session, keys, literal=literal, **kw)
            with both_pasted:
                order.append("paste" if literal else keys)
                if literal:
                    pasted[0] += 1
                    both_pasted.notify_all()
                    both_pasted.wait_for(lambda: pasted[0] >= 2, timeout=1.0)
            return ok

        monkeypatch.setattr(psmux, "send_keys", _recorded)
        results: list[control.SendResult] = []
        threads = [
            threading.Thread(
                target=lambda t=text: results.append(control.send(cfg, "caramel", t))
            )
            for text in ("first prompt here", "second prompt here")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(results) == 2
        assert order == ["paste", "Enter", "paste", "Enter"]
        assert len(fake.send_key_calls()) == 4

    def test_two_waiting_sends_never_both_land_in_one_turn(self, fleet, monkeypatch):
        """Two ``wait_idle`` sends to one idle session (two API requests):
        the first prompt starts a turn, so the second must NOT be pasted into
        it -- it waits again and, the turn outlasting its deadline, refuses
        with nothing typed. Each send's idle wait, once it says idle, waits
        (bounded) for the other's to say so too: both have then seen idle
        before either pasted, which is exactly when a check made only outside
        the session lock lets both through."""
        fake, cfg = fleet
        fake.set_pane_after_send(BUSY)
        real = fleet_mod.wait_for_idle
        both_idle = threading.Condition()
        saw_idle = [0]

        def _rendezvous(*args, **kwargs):
            idle = real(*args, **kwargs)
            with both_idle:
                if idle and saw_idle[0] < 2:
                    saw_idle[0] += 1
                    both_idle.notify_all()
                    both_idle.wait_for(lambda: saw_idle[0] >= 2, timeout=1.0)
            return idle

        monkeypatch.setattr(fleet_mod, "wait_for_idle", _rendezvous)
        results: list[control.SendResult | control.ControlError] = []

        def _send(text: str) -> None:
            try:
                results.append(
                    control.send(cfg, "caramel", text, wait_idle=True, timeout_s=1.0)
                )
            except control.ControlError as exc:
                results.append(exc)

        threads = [
            threading.Thread(target=_send, args=(t,))
            for t in ("first prompt here", "second prompt here")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert saw_idle[0] == 2  # both waits really did see idle first
        sent = [r for r in results if isinstance(r, control.SendResult)]
        refused = [r for r in results if isinstance(r, control.ControlError)]
        assert [(r.confirmed, r.pane_state_after) for r in sent] == [(True, "busy")]
        assert [(r.code, r.details) for r in refused] == [
            ("timeout", {"reason": "not_idle"})
        ]
        assert [c[-1] for c in fake.send_key_calls()][1:] == ["Enter"]
        assert len(fake.send_key_calls()) == 2

    def test_compact_then_prompt_rechecks_idle_before_the_prompt(
        self, fleet, monkeypatch
    ):
        """The post-compact idle wait said idle, then the pane went busy
        (another sender's turn) before the prompt's paste: the prompt waits
        again under the same deadline instead of landing in that turn."""
        fake, cfg = fleet
        real = fleet_mod.wait_for_idle
        calls = [0]

        def _then_busy(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                fake.set_pane(BUSY)
                return True
            return real(*args, **kwargs)

        monkeypatch.setattr(fleet_mod, "wait_for_idle", _then_busy)
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "next prompt", compact=True, timeout_s=0.5)
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "not_idle"},
        )
        assert "after /compact" in err.value.message
        assert [s[-1] for s in fake.send_key_calls()] == ["/compact", "Enter"]

    def test_a_prompt_still_on_the_input_line_is_not_confirmed(self, fleet):
        fake, cfg = fleet
        fake.set_pane(
            f"x\n{CARET} Refactor the parser thoroughly\nFable 5.1 {MID} high"
        )
        result = control.send(cfg, "caramel", "Refactor the parser thoroughly")
        assert result.confirmed is False

    def test_empty_text_is_invalid(self, fleet):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "   ")
        assert err.value.code == "invalid_request"

    def test_wait_idle_that_runs_out_is_a_timeout_and_sends_nothing(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "hello there", wait_idle=True, timeout_s=0)
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "not_idle"},
        )
        assert fake.send_key_calls() == []

    def test_empty_text_is_refused_before_any_wait(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)  # a wait here would run out as ``timeout``
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", " \n ", wait_idle=True, timeout_s=0)
        assert err.value.code == "invalid_request"
        assert fake.calls() == []

    @pytest.mark.parametrize(
        "timeout_s", [float("inf"), float("nan"), -1, control.SEND_TIMEOUT_MAX_S + 1]
    )
    def test_a_timeout_outside_the_bound_is_invalid(self, fleet, timeout_s):
        fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "hello there friend", timeout_s=timeout_s)
        assert err.value.code == "invalid_request"
        assert "timeout_s" in err.value.message
        assert fake.calls() == []

    def test_the_bound_itself_is_accepted(self, fleet):
        _fake, cfg = fleet
        result = control.send(
            cfg, "caramel", "hello there friend", timeout_s=control.SEND_TIMEOUT_MAX_S
        )
        assert result.confirmed is True

    def test_a_refused_paste_on_a_live_session_is_unavailable(self, fleet):
        fake, cfg = fleet
        fake.set_send_failure()
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "hello there friend")
        assert err.value.code == "unavailable"
        assert "psmux send failed" in err.value.message
        # Exactly one paste was attempted, then the liveness re-probe.
        assert len(fake.send_key_calls()) == 1
        assert [c for c in fake.calls() if "has-session" in c][-1][-1] == "caramel"

    def test_a_refused_paste_on_a_session_that_died_is_not_found(self, fleet):
        fake, cfg = fleet
        fake.set_send_failure(gone=True)  # dies between liveness read and paste
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "hello there friend")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )
        assert len(fake.send_key_calls()) == 1

    def test_a_refused_paste_with_a_probe_that_runs_out_is_unavailable(
        self, fleet, monkeypatch
    ):
        """A frozen-but-live agent answers neither the send nor the re-probe
        in time: that is ``unavailable`` with the liveness unknown, never
        ``not_found`` (which would send a client to ``start``)."""
        fake, cfg = fleet
        fake.set_send_failure()
        fake.set_has_session_delay(1.0)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "caramel", "hello there friend")
        assert (err.value.code, err.value.details) == (
            "unavailable",
            {"session_state": "unknown"},
        )

    def test_compact_then_prompt_is_two_pastes_each_with_enter(self, fleet):
        fake, cfg = fleet
        result = control.send(
            cfg, "caramel", "Refactor the parser thoroughly", compact=True
        )
        assert result == control.SendResult("caramel", True, "idle")
        sends = fake.send_key_calls()
        assert [s[-1] for s in sends] == [
            "/compact",
            "Enter",
            "Refactor the parser thoroughly",
            "Enter",
        ]
        assert "-l" in sends[0] and "-l" in sends[2]

    def test_compact_only_reports_the_pane_state_it_read(self, fleet):
        fake, cfg = fleet
        result = control.send(cfg, "caramel", "", compact=True, timeout_s=0)
        assert result == control.SendResult("caramel", True, "idle")
        assert [s[-1] for s in fake.send_key_calls()] == ["/compact", "Enter"]

    def test_compact_that_never_settles_sends_no_prompt(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        with pytest.raises(control.ControlError) as err:
            control.send(
                cfg, "caramel", "hello there friend", compact=True, timeout_s=0
            )
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "not_idle"},
        )
        assert [s[-1] for s in fake.send_key_calls()] == ["/compact", "Enter"]


class TestChoose:
    def test_presses_the_digit_alone_in_a_dialog(self, fleet):
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        fake.set_pane_after_send(IDLE)
        result = control.choose(cfg, "caramel", 2)
        assert result == control.ChooseResult("caramel", 2, True, "idle")
        [call] = fake.send_key_calls()
        assert call[-1] == "2"
        assert "-l" in call
        assert "Enter" not in call

    def test_refuses_outside_a_dialog_and_types_nothing(self, fleet):
        fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "caramel", 1)
        assert err.value.code == "conflict"
        assert err.value.details == {"reason": "not_in_dialog", "pane_state": "idle"}
        assert fake.send_key_calls() == []

    def test_a_dialog_still_up_is_not_confirmed(self, fleet):
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        assert control.choose(cfg, "caramel", 1).confirmed is False

    def test_two_chooses_on_one_dialog_press_one_digit(self, fleet, monkeypatch):
        """Two overlapping chooses (two API requests) on ONE dialog: exactly
        one digit goes in, and the other choose sees the dialog gone and
        refuses -- it never types into the prompt, never reports confirmed.
        After its dialog check, each choose waits (bounded) for the other to
        check too: unserialised that rendezvous meets, both see the dialog and
        both press; serialised it times out, because the other check cannot
        run until this choose's digit and read-back are done."""
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        fake.set_pane_after_send(IDLE)
        real = control._pane_state
        checked = threading.Condition()
        checks = [0]

        def _rendezvous(session, binary, *, delivered=False):
            state = real(session, binary, delivered=delivered)
            if not delivered:
                with checked:
                    checks[0] += 1
                    checked.notify_all()
                    checked.wait_for(lambda: checks[0] >= 2, timeout=1.0)
            return state

        monkeypatch.setattr(control, "_pane_state", _rendezvous)
        results: list[control.ChooseResult | control.ControlError] = []

        def _choose(option: int) -> None:
            try:
                results.append(control.choose(cfg, "caramel", option))
            except control.ControlError as exc:
                results.append(exc)

        threads = [threading.Thread(target=_choose, args=(n,)) for n in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(results) == 2
        chosen = [r for r in results if isinstance(r, control.ChooseResult)]
        refused = [r for r in results if isinstance(r, control.ControlError)]
        assert [r.confirmed for r in chosen] == [True]
        assert [(r.code, r.details) for r in refused] == [
            ("conflict", {"reason": "not_in_dialog", "pane_state": "idle"})
        ]
        assert [c[-1] for c in fake.send_key_calls()] == [str(chosen[0].option)]

    @pytest.mark.parametrize("option", [0, 10, -1])
    def test_option_out_of_range_is_invalid(self, fleet, option):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "caramel", option)
        assert err.value.code == "invalid_request"

    def test_a_pane_that_does_not_answer_is_a_timeout_and_types_nothing(
        self, fleet, monkeypatch
    ):
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        _slow_pane(fake, monkeypatch)
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "caramel", 2)
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "pane_timeout", "delivered": False},
        )
        assert fake.send_key_calls() == []

    def test_a_refused_digit_on_a_live_session_is_unavailable(self, fleet):
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        fake.set_send_failure()
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "caramel", 2)
        assert err.value.code == "unavailable"
        assert len(fake.send_key_calls()) == 1

    def test_a_refused_digit_on_a_session_that_died_is_not_found(self, fleet):
        fake, cfg = fleet
        fake.set_pane(DIALOG)
        fake.set_send_failure(gone=True)
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "caramel", 2)
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )


class TestInterrupt:
    def test_presses_escape_as_a_key(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        fake.set_pane_after_send(IDLE)
        result = control.interrupt(cfg, "caramel")
        assert result == control.InterruptResult("caramel", "Escape", "idle")
        [call] = fake.send_key_calls()
        assert call[-1] == "Escape"
        assert "-l" not in call
        assert call[call.index("-t") + 1] == "caramel"

    def test_a_pane_that_does_not_answer_after_the_key_says_it_was_delivered(
        self, fleet, monkeypatch
    ):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        _slow_pane(fake, monkeypatch)
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "caramel")
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "pane_timeout", "delivered": True},
        )
        assert len(fake.send_key_calls()) == 1

    def test_a_refused_key_on_a_live_session_is_unavailable(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        fake.set_send_failure()
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "caramel")
        assert err.value.code == "unavailable"
        [call] = fake.send_key_calls()
        assert call[-1] == "Escape"

    def test_a_refused_key_on_a_session_that_died_is_not_found(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        fake.set_send_failure(gone=True)
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "caramel")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )

    def test_a_refused_key_with_a_probe_that_runs_out_is_unavailable(
        self, fleet, monkeypatch
    ):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        fake.set_send_failure()
        fake.set_has_session_delay(1.0)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "caramel")
        assert (err.value.code, err.value.details) == (
            "unavailable",
            {"session_state": "unknown"},
        )
        [call] = fake.send_key_calls()
        assert call[-1] == "Escape"


class TestSetModel:
    def test_switches_an_idle_session_and_verifies_the_footer(self, fleet):
        fake, cfg = fleet
        fake.set_pane_after_send(f"x\n{CARET} \nOpus 5 {MID} high")
        result = control.set_model(cfg, "caramel", "opus")
        assert result == control.ModelResult("caramel", "Opus 5", "high", True)
        assert fake.send_key_calls()[0][-1] == "/model opus"

    def test_model_and_effort_are_two_pastes_verified_together(self, fleet):
        fake, cfg = fleet
        fake.set_pane_after_send(f"x\n{CARET} \nOpus 5 {MID} max")
        result = control.set_model(cfg, "caramel", "opus", "max")
        assert result == control.ModelResult("caramel", "Opus 5", "max", True)
        assert [s[-1] for s in fake.send_key_calls()] == [
            "/model opus",
            "Enter",
            "/effort max",
            "Enter",
        ]

    def test_an_effort_the_footer_does_not_show_is_unverified(self, fleet):
        fake, cfg = fleet
        fake.set_pane_after_send(f"x\n{CARET} \nOpus 5 {MID} high")
        result = control.set_model(cfg, "caramel", "opus", "max")
        assert result == control.ModelResult("caramel", "Opus 5", "high", False)

    def test_a_busy_session_is_a_conflict(self, fleet):
        fake, cfg = fleet
        fake.set_pane(BUSY)
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", "opus")
        assert err.value.details == {"reason": "busy", "pane_state": "busy"}

    def test_the_idle_check_runs_after_waiting_on_the_session_lock(
        self, fleet, monkeypatch
    ):
        """Another verb holds the session's lock and turns the pane busy
        before letting go: the switch, queued behind it, must check the pane
        THEN -- not before it queued -- and refuse without typing."""
        fake, cfg = fleet
        lock = control._keys_lock("caramel")
        asked = threading.Event()

        class _Watched:
            def __enter__(self) -> None:
                asked.set()
                lock.acquire()

            def __exit__(self, *_exc: object) -> None:
                lock.release()

        monkeypatch.setattr(control, "_keys_lock", lambda _session: _Watched())
        errors: list[control.ControlError] = []

        def _switch() -> None:
            try:
                control.set_model(cfg, "caramel", "opus")
            except control.ControlError as exc:
                errors.append(exc)

        lock.acquire()
        try:
            worker = threading.Thread(target=_switch)
            worker.start()
            assert asked.wait(timeout=30)
            fake.set_pane(BUSY)
        finally:
            lock.release()
        worker.join(timeout=30)
        assert [(e.code, e.details) for e in errors] == [
            ("conflict", {"reason": "busy", "pane_state": "busy"})
        ]
        assert fake.send_key_calls() == []

    def test_an_unknown_effort_is_invalid(self, fleet):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", "opus", "turbo")
        assert err.value.code == "invalid_request"

    @pytest.mark.parametrize("model", ["opus\n/quit", "opus sonnet", "-opus", "a;b"])
    def test_a_model_name_with_whitespace_or_punctuation_is_invalid(self, fleet, model):
        fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", model)
        assert err.value.code == "invalid_request"
        assert fake.send_key_calls() == []

    @pytest.mark.parametrize("model", ["opus", "claude-opus-5-5", "opus[1m]", "o4.1"])
    def test_real_model_spellings_pass(self, fleet, model):
        fake, cfg = fleet
        control.set_model(cfg, "caramel", model)
        assert fake.send_key_calls()[0][-1] == f"/model {model}"

    def test_a_switch_that_was_not_delivered_is_unavailable(self, fleet):
        fake, cfg = fleet
        fake.set_send_failure()
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", "opus")
        assert err.value.code == "unavailable"
        assert "psmux send failed" in err.value.message
        # One paste was refused, then the re-probe found the session alive.
        assert [s[-1] for s in fake.send_key_calls()] == ["/model opus"]
        assert [c for c in fake.calls() if "has-session" in c][-1][-1] == "caramel"

    def test_a_switch_on_a_session_that_died_is_not_found(self, fleet):
        fake, cfg = fleet
        fake.set_send_failure(gone=True)
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", "opus")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )

    def test_a_pane_that_does_not_answer_is_a_timeout(self, fleet, monkeypatch):
        fake, cfg = fleet
        _slow_pane(fake, monkeypatch)
        with pytest.raises(control.ControlError) as err:
            control.set_model(cfg, "caramel", "opus")
        assert err.value.code == "timeout"
        assert fake.send_key_calls() == []


class TestNodeSessions:
    """send / choose / interrupt on a LIVE node session are typed over ssh
    into the node's tmux pane (``remote_mux``), never through local psmux."""

    def test_send_types_the_text_then_presses_enter_on_its_own(self, node, fleet):
        fake_node, cfg = node
        local, _cfg = fleet
        result = control.send(cfg, "remote1", "Refactor the parser thoroughly")
        assert result == control.SendResult("remote1", True, "idle")
        assert fake_node.events == [
            ("text", "Refactor the parser thoroughly"),
            ("keys", ["Enter"]),
        ]
        assert local.send_key_calls() == []

    def test_send_flattens_newlines_as_the_local_paste_does(self, node):
        fake_node, cfg = node
        control.send(cfg, "remote1", "first line here\nsecond line here\n")
        assert fake_node.events[0] == ("text", "first line here second line here")

    def test_a_prompt_still_on_the_input_line_is_not_confirmed(self, node):
        fake_node, cfg = node
        fake_node.after_enter = (
            f"{CARET} Refactor the parser thoroughly\nFable 5.1 {MID} high"
        )
        result = control.send(cfg, "remote1", "Refactor the parser thoroughly")
        assert result.confirmed is False

    def test_an_unreadable_read_back_is_unconfirmed_with_a_timeout_state(self, node):
        fake_node, cfg = node
        fake_node.after_enter = None
        fake_node.panes = [None]
        result = control.send(cfg, "remote1", "Refactor the parser thoroughly")
        assert result == control.SendResult("remote1", False, fleet_mod.TIMEOUT_STATE)
        assert [e[0] for e in fake_node.events] == ["text", "keys"]

    def test_text_the_node_did_not_take_is_unavailable_and_no_enter_follows(self, node):
        fake_node, cfg = node
        fake_node.accept_text = False
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "remote1", "Refactor the parser thoroughly")
        assert err.value.code == "unavailable"
        assert fake_node.events == [("text", "Refactor the parser thoroughly")]

    def test_an_enter_the_node_did_not_take_is_unavailable(self, node):
        fake_node, cfg = node
        fake_node.accept_keys = False
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "remote1", "Refactor the parser thoroughly")
        assert err.value.code == "unavailable"

    def test_text_with_a_nul_is_refused_before_anything_is_typed(self, node):
        fake_node, cfg = node
        with pytest.raises(control.ControlError) as err:
            control.send(cfg, "remote1", "bad\0text here")
        assert err.value.code == "invalid_request"
        assert fake_node.events == []

    def test_wait_idle_polls_the_node_pane_until_it_is_idle(self, node):
        fake_node, cfg = node
        fake_node.panes = [BUSY, BUSY, IDLE]
        result = control.send(
            cfg, "remote1", "Refactor the parser thoroughly", wait_idle=True
        )
        assert result.confirmed is True
        assert fake_node.events == [
            ("text", "Refactor the parser thoroughly"),
            ("keys", ["Enter"]),
        ]

    def test_wait_idle_that_never_comes_types_nothing(self, node):
        fake_node, cfg = node
        fake_node.panes = [BUSY]
        with pytest.raises(control.ControlError) as err:
            control.send(
                cfg, "remote1", "Refactor the parser thoroughly",
                wait_idle=True, timeout_s=0.05,
            )  # fmt: skip
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "not_idle"},
        )
        assert fake_node.events == []

    def test_compact_is_typed_the_same_way_then_the_prompt_follows(self, node):
        fake_node, cfg = node
        result = control.send(
            cfg, "remote1", "Refactor the parser thoroughly", compact=True
        )
        assert result.confirmed is True
        assert fake_node.events == [
            ("text", "/compact"),
            ("keys", ["Enter"]),
            ("text", "Refactor the parser thoroughly"),
            ("keys", ["Enter"]),
        ]

    def test_compact_alone_reports_whether_it_finished(self, node):
        fake_node, cfg = node
        result = control.send(cfg, "remote1", "", compact=True)
        assert result == control.SendResult("remote1", True, "idle")
        assert fake_node.events == [("text", "/compact"), ("keys", ["Enter"])]

    def test_choose_presses_the_digit_alone_in_a_dialog(self, node):
        fake_node, cfg = node
        fake_node.panes = [DIALOG, IDLE]
        result = control.choose(cfg, "remote1", 2)
        assert result == control.ChooseResult("remote1", 2, True, "idle")
        assert fake_node.events == [("text", "2")]

    def test_choose_never_types_a_digit_outside_a_dialog(self, node):
        fake_node, cfg = node
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "remote1", 1)
        assert (err.value.code, err.value.details["reason"]) == (
            "conflict",
            "not_in_dialog",
        )
        assert fake_node.events == []

    def test_choose_on_an_unreadable_pane_is_a_timeout_with_nothing_typed(self, node):
        fake_node, cfg = node
        fake_node.panes = [None]
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "remote1", 1)
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "pane_timeout", "delivered": False},
        )
        assert fake_node.events == []

    def test_choose_that_is_still_in_the_dialog_is_unconfirmed(self, node):
        fake_node, cfg = node
        fake_node.panes = [DIALOG]
        result = control.choose(cfg, "remote1", 1)
        assert (result.confirmed, result.pane_state_after) == (False, "dialog")

    def test_choose_a_digit_the_node_did_not_take_is_unavailable(self, node):
        fake_node, cfg = node
        fake_node.panes = [DIALOG]
        fake_node.accept_text = False
        with pytest.raises(control.ControlError) as err:
            control.choose(cfg, "remote1", 1)
        assert err.value.code == "unavailable"

    def test_interrupt_presses_escape_and_reads_back(self, node):
        fake_node, cfg = node
        fake_node.panes = [IDLE]
        result = control.interrupt(cfg, "remote1")
        assert result == control.InterruptResult("remote1", "Escape", "idle")
        assert fake_node.events == [("keys", ["Escape"])]

    def test_interrupt_an_escape_the_node_did_not_take_is_unavailable(self, node):
        fake_node, cfg = node
        fake_node.accept_keys = False
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "remote1")
        assert err.value.code == "unavailable"

    def test_interrupt_that_cannot_read_back_is_a_timeout_after_delivery(self, node):
        fake_node, cfg = node
        fake_node.panes = [None]
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "remote1")
        assert (err.value.code, err.value.details) == (
            "timeout",
            {"reason": "pane_timeout", "delivered": True},
        )

    @pytest.mark.parametrize("state", ["stale", "dead"])
    @pytest.mark.parametrize(
        "verb",
        [
            lambda cfg: control.send(cfg, "remote1", "Refactor the parser thoroughly"),
            lambda cfg: control.choose(cfg, "remote1", 1),
            lambda cfg: control.interrupt(cfg, "remote1"),
        ],
        ids=["send", "choose", "interrupt"],
    )
    def test_a_node_session_that_is_not_live_is_not_found_without_dialling(
        self, node, monkeypatch, state, verb
    ):
        fake_node, cfg = node
        monkeypatch.setattr(
            fleetview, "row_for", lambda *_a, **_k: _node_row("remote1", "box", state)
        )
        with pytest.raises(control.ControlError) as err:
            verb(cfg)
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": f"node_{state}"},
        )
        assert err.value.message == f"remote1 is {state} on node box"
        assert fake_node.events == []

    def test_a_node_the_config_no_longer_names_is_unavailable(self, node, monkeypatch):
        fake_node, cfg = node

        def _gone(*_a, **_k):
            raise nodes.NodeConfigError("no node named box")

        monkeypatch.setattr(nodes, "node_for_nick", _gone)
        with pytest.raises(control.ControlError) as err:
            control.interrupt(cfg, "remote1")
        assert err.value.code == "unavailable"
        assert fake_node.events == []

    def test_a_cloud_row_is_still_refused_by_every_node_verb(self, fleet, monkeypatch):
        fake, cfg = fleet
        monkeypatch.setattr(
            fleetview, "row_for", lambda *_a, **_k: _node_row("sky", "cloud", "live")
        )
        for verb in (
            lambda: control.send(cfg, "sky", "hello there friend"),
            lambda: control.choose(cfg, "sky", 1),
            lambda: control.interrupt(cfg, "sky"),
        ):
            with pytest.raises(control.ControlError) as err:
                verb()
            assert err.value.details["reason"] == "cloud"
        assert fake.send_key_calls() == []


class TestReadPane:
    def test_returns_the_last_lines(self, fleet):
        fake, cfg = fleet
        fake.set_pane("one\ntwo\nthree\nfour\n")
        result = control.read_pane(cfg, "caramel", lines=2)
        assert (result.text, result.timed_out) == ("three\nfour", False)
        assert result.captured_at > 0

    def test_a_slow_capture_reports_timed_out(self, fleet, monkeypatch):
        fake, cfg = fleet
        fake.set_capture_delay(1.5)
        monkeypatch.setattr(psmux, "CAPTURE_PANE_TIMEOUT_S", 0.3)
        assert control.read_pane(cfg, "caramel").timed_out is True

    @pytest.mark.parametrize("lines", [0, 2001])
    def test_lines_out_of_range_is_invalid(self, fleet, lines):
        _fake, cfg = fleet
        with pytest.raises(control.ControlError) as err:
            control.read_pane(cfg, "caramel", lines=lines)
        assert err.value.code == "invalid_request"

    @pytest.mark.parametrize("state", ["stale", "dead"])
    def test_a_node_session_that_is_not_live_is_not_found_without_dialling(
        self, fleet, monkeypatch, state
    ):
        _fake, cfg = fleet
        monkeypatch.setattr(
            fleetview, "row_for", lambda *_a, **_k: _node_row("remote1", "box", state)
        )

        def _no_ssh(*_a, **_k):
            raise AssertionError("dialled the node")

        monkeypatch.setattr(control, "_node_pane", _no_ssh)
        with pytest.raises(control.ControlError) as err:
            control.read_pane(cfg, "remote1")
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"reason": "not_live"},
        )
        assert state in err.value.message

    def test_a_live_node_session_is_read_on_its_node(self, fleet, monkeypatch):
        _fake, cfg = fleet
        monkeypatch.setattr(
            fleetview, "row_for", lambda *_a, **_k: _node_row("remote1", "box", "live")
        )
        monkeypatch.setattr(control, "_node_pane", lambda *_a, **_k: "one\ntwo\n")
        result = control.read_pane(cfg, "remote1", lines=1)
        assert (result.text, result.timed_out) == ("two", False)


class TestStartStop:
    @pytest.fixture
    def typed(self, tmp_config, tmp_path, monkeypatch):
        for name in ("caramel", "upup"):
            (tmp_path / name).mkdir()
        fake = make_fake_psmux(tmp_path, live=["caramel"])
        monkeypatch.setattr("magent.psmux.find_psmux", lambda: fake.path)
        cfg = tmp_config(
            {
                "version": 4,
                "projects": [
                    {"path": str(tmp_path / "caramel"), "group": "sweet"},
                    {"path": str(tmp_path / "upup"), "group": "sky"},
                ],
            }
        )
        return fake, cfg

    def test_a_named_session_outside_the_group_is_reported_as_such(
        self, typed, monkeypatch
    ):
        _fake, cfg = typed
        called = []
        monkeypatch.setattr(
            launch, "bring_up_psmux_quiet", lambda *a, **k: called.append((a, k))
        )
        result = control.start(cfg, ["caramel", "upup", "ghost"], group="sweet")
        assert called == []
        assert result == control.StartResult(
            started=[],
            already_live=["caramel"],
            failed=[
                control.StartFailure("upup", "not in group sweet"),
                control.StartFailure("ghost", "not a configured session"),
            ],
        )

    def test_start_and_stop_never_overlap(self, typed, monkeypatch):
        """A start and a stop released together: their lifecycle side
        effects (the bring-up, the verified shutdown) must never run at the
        same time. Each, once inside, waits (bounded) for the other to be
        inside too: unserialised they meet and both are in at once;
        serialised each wait runs out alone, because the other is still
        queued on the lock."""
        _fake, cfg = typed
        inside = [0]
        peak = [0]
        guard = threading.Condition()

        def _inside() -> None:
            with guard:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
                guard.notify_all()
                guard.wait_for(lambda: inside[0] >= 2, timeout=1.0)
                inside[0] -= 1

        def _quiet(config, only=None, group=None, **_kw):
            _inside()
            return launch.BringUp(
                created=list(only or []), local_failed={}, node_outcomes=[]
            )

        def _stop(names, psmux=None):
            _inside()
            return list(names), []

        monkeypatch.setattr(launch, "bring_up_psmux_quiet", _quiet)
        monkeypatch.setattr(psmux, "stop_sessions", _stop)
        go = threading.Barrier(2)
        results: list[object] = []

        def _run(verb) -> None:
            go.wait(timeout=30)
            results.append(verb())

        threads = [
            threading.Thread(target=_run, args=(lambda: control.start(cfg, ["upup"]),)),
            threading.Thread(
                target=_run, args=(lambda: control.stop(cfg, ["caramel"]),)
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert peak[0] == 1
        assert sorted(results, key=repr) == sorted(
            [
                control.StartResult(started=["upup"]),
                control.StopResult(stopped=["caramel"]),
            ],
            key=repr,
        )

    def test_start_reports_live_sessions_and_brings_up_the_rest(
        self, typed, monkeypatch
    ):
        _fake, cfg = typed
        seen = {}

        def _quiet(config, only=None, group=None, **_kw):
            seen["only"] = only
            return launch.BringUp(created=["upup"], local_failed={}, node_outcomes=[])

        monkeypatch.setattr(launch, "bring_up_psmux_quiet", _quiet)
        result = control.start(cfg, ["caramel", "upup", "ghost"])
        assert seen["only"] == ["upup"]
        assert result == control.StartResult(
            started=["upup"],
            already_live=["caramel"],
            failed=[control.StartFailure("ghost", "not a configured session")],
        )

    def test_a_session_that_cannot_be_launched_here_is_a_failure(
        self, typed, tmp_path, monkeypatch
    ):
        # psmux_status names why an unprobeable project is down; bring_up
        # skips exactly those, so dropping the reason answered a start with
        # started, already_live and failed all empty.
        _fake, cfg = typed
        (tmp_path / "upup").rmdir()
        called = []
        monkeypatch.setattr(
            launch, "bring_up_psmux_quiet", lambda *a, **k: called.append((a, k))
        )
        result = control.start(cfg, ["caramel", "upup"])
        assert called == []
        assert result == control.StartResult(
            started=[],
            already_live=["caramel"],
            failed=[control.StartFailure("upup", "folder not found")],
        )

    def test_a_node_session_found_running_is_already_live(self, typed, monkeypatch):
        # No remote liveness is read before the bring-up, so every node
        # session reaches it; the node outcome is the only place that says
        # the session was attached to, not started.
        _fake, cfg = typed
        monkeypatch.setattr(
            launch, "node_session_ids", lambda *_a, **_k: ["remote1", "remote2"]
        )

        def _quiet(config, only=None, group=None, **_kw):
            return launch.BringUp(
                created=["upup", "remote1", "remote2"],
                local_failed={},
                node_outcomes=[
                    launch.NodeBringUpOutcome(
                        ok=True, sid="remote1", node="box", attached_existing=True
                    ),
                    launch.NodeBringUpOutcome(ok=True, sid="remote2", node="box"),
                ],
            )

        monkeypatch.setattr(launch, "bring_up_psmux_quiet", _quiet)
        result = control.start(cfg, ["caramel", "upup", "remote1", "remote2"])
        assert result == control.StartResult(
            started=["upup", "remote2"],
            already_live=["caramel", "remote1"],
            failed=[],
        )

    def test_start_needs_names_or_a_group(self, typed):
        _fake, cfg = typed
        with pytest.raises(control.ControlError) as err:
            control.start(cfg)
        assert err.value.code == "invalid_request"

    def test_stop_goes_through_the_verifying_shutdown(self, typed, monkeypatch):
        _fake, cfg = typed
        monkeypatch.setattr(
            psmux, "stop_sessions", lambda names, psmux=None: (list(names), [])
        )
        assert control.stop(cfg, ["caramel"]) == control.StopResult(["caramel"], [])

    def test_stop_refuses_an_unconfigured_name(self, typed):
        _fake, cfg = typed
        with pytest.raises(control.ControlError) as err:
            control.stop(cfg, ["caramel", "ghost"])
        assert (err.value.code, err.value.details) == (
            "not_found",
            {"unknown": ["ghost"]},
        )


class TestSendKey:
    def test_refuses_a_key_outside_the_closed_set(self):
        with pytest.raises(ValueError, match="not a key"):
            psmux.send_key("caramel", "C-c")

    def test_escape_is_sent_as_a_key_name(self, tmp_path):
        fake = make_fake_psmux(tmp_path)
        assert psmux.send_key("caramel", "Escape", psmux=fake.path) is True
        assert fake.send_key_calls() == [
            ["-L", "caramel", "send-keys", "-t", "caramel", "--", "Escape"]
        ]
