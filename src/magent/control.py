"""Drive the fleet: send, choose, interrupt, set_model, read_pane, start, stop.

The one implementation behind both the ``/api/v1`` write routes and the
``magent send/model/peek/choose/interrupt`` shells. Every function takes the
EXACT psmux socket id (fuzzy resolution stays in the CLI shells), returns a
frozen dataclass, and refuses by raising ``ControlError`` -- it never exits,
prints or prompts (MD001, CLAUDE.md "subsystems return data").

``send``, ``choose`` and ``interrupt`` also drive a LIVE pool-node session, typed
over ssh into the node's tmux pane (``remote_mux``); ``set_model`` still refuses
one. A cloud pane is refused by every verb.

A leaf over ``fleet``, ``fleetview``, ``psmux`` and ``launch``; never imports
the cli package (LS-A-001).
"""

from __future__ import annotations

import dataclasses
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from magent import fleet, fleetview, psmux
from magent.config import node_is_cloud
from magent.wire import WireError

if TYPE_CHECKING:
    from magent.config import MagentConfig
    from magent.nodes import Node

# How long a pane gets to react before it is re-read (choose / interrupt).
REACT_S = 1.0
# How long a pasted prompt gets before the input line is checked (send).
SEND_SETTLE_S = 1.5
# The beat between a node pane's pasted text and its Enter: the same 0.3s
# ``fleet.paste_and_enter`` leaves between the two psmux calls, because the
# paste and the Enter are two calls on purpose and a prompt must not take the
# Enter as a newline inside itself.
NODE_ENTER_SETTLE_S = 0.3
# How often a node pane is re-read while a send waits for it to go idle. Each
# read is an ssh call, so no tighter than ``fleet.wait_for_idle``'s poll.
NODE_IDLE_POLL_S = 2.0
# How long a model switch gets before the footer is re-read.
MODEL_SETTLE_S = 1.0
# The longest wait a caller may ask ``send`` for. A bound, not a default:
# ``json.loads`` accepts ``Infinity``, and an unbounded wait parks the serve
# thread that answers the request.
SEND_TIMEOUT_MAX_S = 600.0
PANE_LINES_MAX = 2000
CHOOSE_MAX = 9
# What a model name may look like on the ``/model`` line: an alias
# (``opus``), a versioned id (``claude-opus-5-5``), a bracketed variant
# (``opus[1m]``). No whitespace or control character ever reaches the pane.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][\w.\-\[\]]*$")

# ``start`` and ``stop`` each walk the live set and then change it; two
# overlapping calls (two API requests) would bring up or kill the same session
# twice. One lock across both bodies is enough for P1, and it deliberately
# serialises ``start`` against ``stop`` as well as against itself: the API
# layer must not add a second lock of its own around these verbs. Each loads
# the config INSIDE the lock, because ``projects.remove(stop=True)`` holds it
# too, from its first read through the config write: a start queued behind a
# stop-and-remove must see the project gone, not a snapshot from before.
# In-process only, like ``_KEYS_LOCKS``: a ``magent config remove`` or
# ``magent up`` in another process is not serialised against these.
FLEET_LOCK = threading.Lock()

# Keystrokes into one pane, one verb at a time. A send is two psmux calls
# (the literal paste, then Enter); two overlapping sends to one session landed
# as paste, paste, Enter, Enter and submitted ONE merged prompt while both
# reported confirmed. ``interrupt`` holds its session's lock for exactly its
# keystroke, and nothing holds it across a long wait (``send``'s idle wait
# runs outside it), so different sessions still run in parallel and an
# interrupt is never stuck behind a turn. ``send`` holds it from its paste
# through its read-back, and with ``wait_idle``/``compact`` re-checks idle
# under it before pasting (``_paste_and_read_back``). ``choose`` and
# ``set_model`` hold it from their pane check through the read-back that
# follows their keys: a
# digit is safe only in the dialog it was checked against and ``/model`` only
# at the idle prompt, so a check made before waiting on the lock is stale by
# the time the keys go in (two chooses on one dialog both saw it, and the
# second digit landed in the prompt reporting confirmed), and the read-back
# keeps the next verb from checking a pane that has not reacted yet.
# ``set_model``'s hold also spans ``switch_model``'s settle between
# ``/model`` and ``/effort``, so no prompt lands between the two commands.
#
# A stalled psmux holds a session's lock for as long as its own budgets:
# about 50s for a send (the literal paste's 30s, then Enter's 20s, plus its
# settle and one pane capture, and an idle-gated send's check), and for a
# choose or a model switch (twice the send-keys budget with an effort) its
# keys plus two pane captures. That is acceptable, because a concurrent verb
# would stall on the same pane anyway.
#
# Only these verbs take the lock. The ``/upload`` paste (``uploads.py``) and
# the idle reaper's post-kill reset (``reap.py``) type into panes without it,
# and an Alt+V press (``altv.py``) runs in another process, where a
# threading.Lock cannot reach; two CLI ``magent send``s at once can still
# interleave too. A cross-process lock in the ``fleet``/``psmux`` layer is the
# real follow-up.
_KEYS_LOCKS: dict[str, threading.Lock] = {}
_KEYS_LOCKS_GUARD = threading.Lock()


class ControlError(WireError):
    """A refused control action, carrying the wire error code."""


def _keys_lock(session: str) -> threading.Lock:
    with _KEYS_LOCKS_GUARD:
        return _KEYS_LOCKS.setdefault(session, threading.Lock())


@dataclass(frozen=True)
class SendResult:
    session: str
    confirmed: bool
    pane_state_after: str


@dataclass(frozen=True)
class ChooseResult:
    session: str
    option: int
    confirmed: bool
    pane_state_after: str


@dataclass(frozen=True)
class InterruptResult:
    session: str
    key: str
    pane_state_after: str


@dataclass(frozen=True)
class ModelResult:
    session: str
    model: str | None
    effort: str | None
    verified: bool


@dataclass(frozen=True)
class PaneResult:
    text: str
    timed_out: bool
    captured_at: float


@dataclass(frozen=True)
class StartFailure:
    session: str
    reason: str


@dataclass(frozen=True)
class StartResult:
    started: list[str] = field(default_factory=list)
    already_live: list[str] = field(default_factory=list)
    failed: list[StartFailure] = field(default_factory=list)
    # session id -> note, for a cloud session just created in a folder Claude
    # Code has never trusted (its create waits on Claude's trust prompt, which
    # magent never answers). Read-only; empty when none waits.
    trust_notes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StopResult:
    stopped: list[str] = field(default_factory=list)
    still_running: list[str] = field(default_factory=list)


# --- Targets ------------------------------------------------------------------


def _row(config_path: str | None, session: str) -> fleetview.SessionRow:
    """``session``'s row alone: one bounded liveness probe (no retry), no
    pane, no hook join, and no typed load for a local session (a verb needs
    ``live``/``node``/``node_state``, nothing an engine poll would add; a
    node session's row is built from the typed config, so that one loads
    it), so a wedged psmux cannot park the request.

    The sweep folds a probe that ran out into "not live", which is right for
    a status table and wrong for a verb: ``not_found`` sends a client to
    ``start``, which kill-servers a frozen-but-live session (the 2026-08-18
    wedge). So a local row the sweep called not live gets ONE three-state
    re-probe (``psmux.probe_sessions``) -- that re-probe IS the sweep's
    retry, hence ``probe_retries=0`` -- and only psmux positively answering
    ``absent`` keeps it not live; ``unknown`` proceeds as live (its pane
    state, ``dead`` from the fold, cleared to unread), because the verb's own
    send is the next probe and ``_send_failed`` classifies its refusal
    three-state too. A dead session answers both probes at once; a wedged
    one costs two capture budgets before the verb sends."""
    try:
        row = fleetview.row_for(
            config_path,
            session,
            include_pane=False,
            hooks=False,
            probe_timeout_s=psmux.CAPTURE_PANE_TIMEOUT_S,
            probe_retries=0,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise ControlError("unavailable", f"config: {exc}") from exc
    if row is None:
        raise ControlError("not_found", f"no configured session named {session!r}")
    if row.live or row.node is not None:
        return row
    binary = psmux.find_psmux()
    if not binary:
        return row
    state = psmux.probe_sessions(
        [session], binary, timeout=psmux.CAPTURE_PANE_TIMEOUT_S
    )[session]
    if state == "absent":
        return row
    return dataclasses.replace(row, live=True, pane_state=None)


def cloud_session_label(title: str | None, sid: str | None) -> str:
    """``title, session_xxx`` for the ids that are known; "" when neither is."""
    return ", ".join(part for part in (title, sid) if part)


def cloud_conflict(session: str) -> ControlError:
    """The ONE refusal for a verb that would type into a cloud pane (send,
    choose, interrupt, set_model -- here and in the CLI shells). The pane is
    only a viewer onto a cloud session; what is typed there reaches a shell,
    where the one command that works, ``claude --cloud``, starts another
    billed session.

    When the cloud session's title and id are known -- the record
    ``fleet.read_cloud_created`` keeps from the pane's "Created cloud session"
    line, else the pane itself -- the message names them with the claude.ai
    link, and ``details`` carries ``cloud_session_id`` / ``cloud_session_title``
    (null when unknown, the message unchanged). Never fails on a pane that
    cannot be read."""
    try:
        created = fleet.read_cloud_created(session, prefer_saved=True)
    except Exception:  # noqa: BLE001 reason: a refusal must never fail on a hint
        created = None
    title = (created[0] or None) if created else None
    sid = created[1] if created else None
    message = f"{session} runs on a cloud session"
    label = cloud_session_label(title, sid)
    if label:
        message += f" ({label})"
    message += "; it cannot be driven from this host"
    if sid:
        message += f"; open it at https://claude.ai/code/{sid}"
    return ControlError(
        "conflict",
        message,
        {"reason": "cloud", "cloud_session_id": sid, "cloud_session_title": title},
    )


def refuse_cloud_pane(config_path: str | None, session: str) -> None:
    """``cloud_conflict`` when ``session`` is a cloud pane, for a write that
    types into a pane without going through ``_writable`` (an upload's
    paste). Asked of the config alone, first row per id deciding
    (``psmux.cloud_pane_ids``), as ``/upload`` and ``/api/cloud-panes`` ask."""
    try:
        rows = psmux.config_sessions(config_path)
    except (ValueError, OSError) as exc:
        raise ControlError("unavailable", f"config: {exc}") from exc
    if session in psmux.cloud_pane_ids(rows):
        raise cloud_conflict(session)


def _writable(config_path: str | None, session: str) -> str:
    """The psmux binary, once ``session`` is proven a live LOCAL session.
    Node and cloud sessions are refused with ``conflict`` (they are driven
    elsewhere); a configured session that is not running is ``not_found``."""
    return _local_binary(_row(config_path, session), session)


def _local_binary(row: fleetview.SessionRow, session: str) -> str:
    """``_writable``'s verdict on an already-read ``row``."""
    if row.node is not None:
        if node_is_cloud(row.node):
            raise cloud_conflict(session)
        raise ControlError(
            "conflict",
            f"{session} runs on node {row.node}; it cannot be driven from this host",
            {"reason": "node"},
        )
    binary = psmux.find_psmux()
    if not binary:
        raise ControlError("unavailable", "psmux not found on PATH")
    if not row.live:
        raise ControlError(
            "not_found", f"{session} is not running", {"reason": "not_live"}
        )
    return binary


@dataclass(frozen=True)
class _NodePane:
    """A LIVE node session's pane, driven over ssh through ``remote_mux``:
    the three things a verb does to a pane (type text, press a key, read it).
    ``remote_mux`` is imported in-body (it pulls in ssh), so the module stays
    cheap to import and a test fakes the three functions on ``remote_mux``."""

    session: str
    nick: str
    node: Node

    def type(self, text: str) -> bool:
        from magent import remote_mux  # in-body: nodes pull in ssh

        return remote_mux.send_text(self.node, self.session, text)

    def press(self, key: str) -> bool:
        from magent import remote_mux  # in-body: nodes pull in ssh

        return remote_mux.send_keys(self.node, self.session, [key])

    def read(self) -> str | None:
        """The pane's text, or None when the node did not answer."""
        from magent import remote_mux  # in-body: nodes pull in ssh

        return remote_mux.capture_pane(self.node, self.session)


def _target(config_path: str | None, session: str) -> str | _NodePane:
    """What a verb that types into a pane drives: the psmux binary for a live
    LOCAL session (``_writable``'s answer, unchanged), or a ``_NodePane`` for a
    LIVE node session. A node session the last pull saw stale or dead is
    ``not_found`` without dialling (``read_pane``'s wording); a cloud pane is
    ``cloud_conflict`` as ever."""
    row = _row(config_path, session)
    if row.node is None or node_is_cloud(row.node):
        return _local_binary(row, session)
    if row.node_state != "live":
        state = row.node_state or "unknown"
        raise ControlError(
            "not_found",
            f"{session} is {state} on node {row.node}",
            {"reason": f"node_{state}"},
        )
    node = _node_for(_typed(config_path), row)
    return _NodePane(session, row.node, node)


def _node_state(pane: _NodePane, *, delivered: bool = False) -> str:
    """``_pane_state`` for a node pane: a read that fails is a ``timeout``
    refusal, never a made-up state."""
    text = pane.read()
    if text is None:
        raise ControlError(
            "timeout",
            f"{pane.session}'s pane on node {pane.nick} did not answer in time",
            {"reason": "pane_timeout", "delivered": delivered},
        )
    return fleet.classify_state(text)


def _node_send_failed(pane: _NodePane) -> ControlError:
    """The refusal for a node keystroke tmux did not take. ssh cannot tell a
    session that ended from a node that did not answer, so this is never
    ``not_found`` (which would point a client at ``start``)."""
    return ControlError(
        "unavailable",
        f"could not type into {pane.session} on node {pane.nick}",
        {"reason": "node_send"},
    )


def _node_paste_and_enter(pane: _NodePane, text: str) -> bool:
    """``fleet.paste_and_enter`` on a node pane: the flattened text typed
    literally, a beat, then Enter as its own call. True only if both landed."""
    flat = fleet.flatten(text)
    if not flat or not pane.type(flat):
        return False
    time.sleep(NODE_ENTER_SETTLE_S)
    return pane.press("Enter")


def _node_wait_idle(pane: _NodePane, deadline: float, *, settle: float = 0.0) -> bool:
    """``fleet.wait_for_idle`` on a node pane. A read that fails is not idle."""
    if settle > 0:
        time.sleep(settle)
    while time.monotonic() < deadline:
        text = pane.read()
        if text is not None and fleet.classify_state(text) == "idle":
            return True
        time.sleep(NODE_IDLE_POLL_S)
    text = pane.read()
    return text is not None and fleet.classify_state(text) == "idle"


def _pane_state(session: str, binary: str, *, delivered: bool = False) -> str:
    """Classify ``session``'s pane now. A capture that runs out is a
    ``timeout`` refusal, never a made-up state; ``delivered`` tells the
    caller whether a key already went in, so it never retries blindly."""
    capture = psmux.read_pane(session, psmux=binary)
    if capture.timed_out:
        raise ControlError(
            "timeout",
            f"{session}'s pane did not answer in time",
            {"reason": "pane_timeout", "delivered": delivered},
        )
    return fleet.classify_state(capture.text)


def _send_failed(session: str, binary: str) -> ControlError:
    """The refusal for a ``send-keys`` that came back False, after one bounded
    THREE-state re-probe: only psmux positively saying the session is gone
    (``absent``) is ``not_found``; ``live`` and ``unknown`` (the probe ran out
    or the client crashed) are ``unavailable``. A frozen-but-live agent does
    not answer in time either, and calling it gone would point a client at
    ``start``, which kill-servers a live session (the 2026-08-18 wedge)."""
    state = psmux.probe_sessions(
        [session], binary, timeout=psmux.CAPTURE_PANE_TIMEOUT_S
    )[session]
    if state == "absent":
        return ControlError(
            "not_found", f"{session} is no longer running", {"reason": "not_live"}
        )
    return ControlError(
        "unavailable",
        f"psmux send failed for {session}",
        {"session_state": state},
    )


def _valid_timeout(timeout_s: float) -> float:
    if not math.isfinite(timeout_s) or not 0 <= timeout_s <= SEND_TIMEOUT_MAX_S:
        raise ControlError(
            "invalid_request",
            f"timeout_s must be a number from 0 to {SEND_TIMEOUT_MAX_S:g}",
        )
    return float(timeout_s)


# --- Verbs --------------------------------------------------------------------


def send(
    config_path: str | None,
    session: str,
    text: str,
    *,
    wait_idle: bool = False,
    compact: bool = False,
    timeout_s: float = 30.0,
) -> SendResult:
    """Paste ``text`` and press Enter, then confirm it left the input line.

    ``compact`` sends ``/compact`` first and waits for idle; ``wait_idle``
    waits for idle before sending. Either wait running out is ``timeout``.
    ``confirmed`` False means the prompt may still sit unsent (or the pane
    could not be read back: ``pane_state_after`` is then ``timeout``). With
    ``compact`` and no text, ``confirmed`` is whether the compact finished.
    The arguments are checked before anything waits or is sent."""
    if not text.strip() and not compact:
        raise ControlError("invalid_request", "no prompt text")
    timeout_s = _valid_timeout(timeout_s)
    target = _target(config_path, session)
    if isinstance(target, _NodePane):
        return _node_send(
            target, text, wait_idle=wait_idle, compact=compact, timeout_s=timeout_s
        )
    binary = target
    deadline = time.monotonic() + timeout_s
    not_idle = (
        f"{session} still busy after /compact; prompt not sent"
        if compact
        else f"{session} did not go idle within {timeout_s:g}s"
    )
    if compact:
        with _keys_lock(session):
            compacted = fleet.paste_and_enter(session, "/compact", psmux_bin=binary)
        if not compacted:
            raise _send_failed(session, binary)
        idle = fleet.wait_for_idle(
            session,
            psmux_bin=binary,
            deadline=deadline,
            settle=fleet.COMMAND_SETTLE_S,
        )
        if not text.strip():
            return SendResult(
                session, idle, _pane_state(session, binary, delivered=True)
            )
        if not idle:
            raise ControlError("timeout", not_idle, {"reason": "not_idle"})
    elif wait_idle and not fleet.wait_for_idle(
        session, psmux_bin=binary, deadline=deadline
    ):
        raise ControlError("timeout", not_idle, {"reason": "not_idle"})
    capture = _paste_and_read_back(
        session,
        text,
        binary,
        deadline=deadline if compact or wait_idle else None,
        not_idle=not_idle,
    )
    if capture.timed_out:
        return SendResult(session, False, fleet.TIMEOUT_STATE)
    return SendResult(
        session,
        not fleet.looks_unsent(capture.text, text),
        fleet.classify_state(capture.text),
    )


def _paste_and_read_back(
    session: str,
    text: str,
    binary: str,
    *,
    deadline: float | None,
    not_idle: str,
) -> psmux.PaneCapture:
    """``send``'s paste, Enter, settle and read-back, as one hold of the
    session's lock. With a ``deadline`` (``wait_idle``/``compact``) the pane
    must classify as idle UNDER that lock first: the caller's idle wait ran
    outside it, so interrupt and choose stay usable through a long turn, and
    what it saw may be stale by the time the lock is ours (two waiting sends
    both saw idle, and the second landed in the turn the first started). A
    pane found busy lets go of the lock and is waited out again, against the
    same deadline. The read-back stays inside the hold because a pane that
    was just sent to still looks idle for a moment (``fleet.wait_for_idle``'s
    ``settle``): released before it, the next queued send would believe it."""
    while True:
        with _keys_lock(session):
            if deadline is None or _pane_state(session, binary) == "idle":
                if not fleet.paste_and_enter(session, text, psmux_bin=binary):
                    raise _send_failed(session, binary)
                time.sleep(SEND_SETTLE_S)
                return psmux.read_pane(session, psmux=binary)
        if time.monotonic() >= deadline or not fleet.wait_for_idle(
            session, psmux_bin=binary, deadline=deadline
        ):
            raise ControlError("timeout", not_idle, {"reason": "not_idle"})


def _node_send(
    pane: _NodePane,
    text: str,
    *,
    wait_idle: bool,
    compact: bool,
    timeout_s: float,
) -> SendResult:
    """``send`` on a live node session: the same choreography over ssh --
    ``/compact`` first and an idle wait when asked, the text typed literally
    and Enter pressed on its own, a settle, then a read-back -- with the
    same refusals. Newlines are flattened, as the local paste does."""
    session = pane.session
    if "\0" in text:
        raise ControlError("invalid_request", "prompt text cannot contain NUL")
    deadline = time.monotonic() + timeout_s
    not_idle = (
        f"{session} still busy after /compact; prompt not sent"
        if compact
        else f"{session} did not go idle within {timeout_s:g}s"
    )
    if compact:
        with _keys_lock(session):
            compacted = _node_paste_and_enter(pane, "/compact")
        if not compacted:
            raise _node_send_failed(pane)
        idle = _node_wait_idle(pane, deadline, settle=fleet.COMMAND_SETTLE_S)
        if not text.strip():
            return SendResult(session, idle, _node_state(pane, delivered=True))
        if not idle:
            raise ControlError("timeout", not_idle, {"reason": "not_idle"})
    elif wait_idle and not _node_wait_idle(pane, deadline):
        raise ControlError("timeout", not_idle, {"reason": "not_idle"})
    seen = _node_paste_and_read_back(
        pane,
        text,
        deadline=deadline if compact or wait_idle else None,
        not_idle=not_idle,
    )
    if seen is None:
        return SendResult(session, False, fleet.TIMEOUT_STATE)
    return SendResult(
        session, not fleet.looks_unsent(seen, text), fleet.classify_state(seen)
    )


def _node_paste_and_read_back(
    pane: _NodePane, text: str, *, deadline: float | None, not_idle: str
) -> str | None:
    """``_paste_and_read_back`` on a node pane: the paste, Enter, settle and
    read-back as one hold of the session's lock, the pane re-checked idle
    under it first when a ``deadline`` is given. None = the read-back failed."""
    while True:
        with _keys_lock(pane.session):
            if deadline is None or _node_state(pane) == "idle":
                if not _node_paste_and_enter(pane, text):
                    raise _node_send_failed(pane)
                time.sleep(SEND_SETTLE_S)
                return pane.read()
        if time.monotonic() >= deadline or not _node_wait_idle(pane, deadline):
            raise ControlError("timeout", not_idle, {"reason": "not_idle"})


def choose(config_path: str | None, session: str, option: int) -> ChooseResult:
    """Pick numbered option ``option`` (1-9) of the dialog on screen: the
    digit is pressed alone (no Enter -- Claude Code's menus act on the digit),
    and ONLY when the pane classifies as ``dialog``, so a digit is never typed
    into a prompt. ``confirmed`` = the dialog is gone a moment later. The
    check, the digit and that read-back are one hold of the session's lock
    (see ``_KEYS_LOCKS``)."""
    if not 1 <= option <= CHOOSE_MAX:
        raise ControlError("invalid_request", f"option must be 1-{CHOOSE_MAX}")
    target = _target(config_path, session)
    if isinstance(target, _NodePane):
        return _node_choose(target, option)
    binary = target
    with _keys_lock(session):
        before = _pane_state(session, binary)
        if before != "dialog":
            raise ControlError(
                "conflict",
                f"{session} is not showing a dialog (pane is {before})",
                {"reason": "not_in_dialog", "pane_state": before},
            )
        pressed = psmux.send_keys(
            session, str(option), target=session, literal=True, psmux=binary
        )
        if not pressed:
            raise _send_failed(session, binary)
        time.sleep(REACT_S)
        after = _pane_state(session, binary, delivered=True)
    return ChooseResult(session, option, after != "dialog", after)


def _node_choose(pane: _NodePane, option: int) -> ChooseResult:
    """``choose`` on a live node session: the same dialog check, the digit
    typed alone (a literal, no Enter) and the read-back, as one hold of the
    session's lock."""
    session = pane.session
    with _keys_lock(session):
        before = _node_state(pane)
        if before != "dialog":
            raise ControlError(
                "conflict",
                f"{session} is not showing a dialog (pane is {before})",
                {"reason": "not_in_dialog", "pane_state": before},
            )
        if not pane.type(str(option)):
            raise _node_send_failed(pane)
        time.sleep(REACT_S)
        after = _node_state(pane, delivered=True)
    return ChooseResult(session, option, after != "dialog", after)


def interrupt(config_path: str | None, session: str) -> InterruptResult:
    """Press Escape in the pane -- Claude Code's interrupt for a running
    turn -- and report the pane state a moment later."""
    target = _target(config_path, session)
    if isinstance(target, _NodePane):
        with _keys_lock(session):
            pressed = target.press("Escape")
        if not pressed:
            raise _node_send_failed(target)
        time.sleep(REACT_S)
        return InterruptResult(session, "Escape", _node_state(target, delivered=True))
    binary = target
    with _keys_lock(session):
        pressed = psmux.send_key(session, "Escape", psmux=binary)
    if not pressed:
        raise _send_failed(session, binary)
    time.sleep(REACT_S)
    return InterruptResult(
        session, "Escape", _pane_state(session, binary, delivered=True)
    )


def set_model(
    config_path: str | None, session: str, model: str, effort: str | None = None
) -> ModelResult:
    """One switch attempt: refused with ``conflict`` (reason ``busy``) unless
    the pane is idle; ``verified`` = the footer shows the new model/effort.
    The idle check, the switch and the footer read are one hold of the
    session's lock (see ``_KEYS_LOCKS``)."""
    if not model.strip():
        raise ControlError("invalid_request", "model is required")
    if not _MODEL_RE.fullmatch(model):
        raise ControlError(
            "invalid_request",
            "model must be a name like opus, claude-opus-5-5 or opus[1m]",
        )
    if effort is not None and effort not in fleet.EFFORTS:
        raise ControlError(
            "invalid_request", f"effort must be one of {', '.join(fleet.EFFORTS)}"
        )
    binary = _writable(config_path, session)
    # Held across switch_model's settles on purpose: see _KEYS_LOCKS.
    with _keys_lock(session):
        state = _pane_state(session, binary)
        if state != "idle":
            raise ControlError(
                "conflict",
                f"{session} is not idle (pane is {state})",
                {"reason": "busy", "pane_state": state},
            )
        switched = fleet.switch_model(session, model, effort, psmux_bin=binary)
        if not switched:
            raise _send_failed(session, binary)
        time.sleep(MODEL_SETTLE_S)
        pane = psmux.capture_pane(session, psmux=binary)
    footer_model, footer_effort = fleet.parse_footer(pane)
    return ModelResult(
        session, footer_model, footer_effort, fleet.verify_switch(pane, model, effort)
    )


def read_pane(config_path: str | None, session: str, lines: int = 200) -> PaneResult:
    """The last ``lines`` lines of the visible pane. A LIVE node session is
    read on its node with one bounded ssh capture; a stale or dead one is
    ``not_found`` without dialling."""
    if not 1 <= lines <= PANE_LINES_MAX:
        raise ControlError("invalid_request", f"lines must be 1-{PANE_LINES_MAX}")
    row = _row(config_path, session)
    if row.node_state is not None:
        if row.node_state != "live":
            raise ControlError(
                "not_found",
                f"{session} is {row.node_state} on node {row.node}",
                {"reason": "not_live"},
            )
        text = _node_pane(config_path, row)
        return PaneResult(_tail(text, lines), False, time.time())
    binary = psmux.find_psmux()
    if not binary:
        raise ControlError("unavailable", "psmux not found on PATH")
    if not row.live:
        raise ControlError(
            "not_found", f"{session} is not running", {"reason": "not_live"}
        )
    capture = psmux.read_pane(session, psmux=binary)
    return PaneResult(_tail(capture.text, lines), capture.timed_out, time.time())


def _tail(text: str, lines: int) -> str:
    return "\n".join(text.rstrip().splitlines()[-lines:])


def _node_pane(config_path: str | None, row: fleetview.SessionRow) -> str:
    return node_pane(_typed(config_path), row)


def node_pane(cfg: MagentConfig, row: fleetview.SessionRow) -> str:
    """``row``'s pane read on its node (one bounded ssh capture), with the
    typed config a caller already holds -- the event poller's, which must
    not load one per tick."""
    from magent import remote_mux  # in-body: nodes pulls in ssh

    node = _node_for(cfg, row)
    pane = remote_mux.capture_pane(node, row.session)
    if pane is None:
        raise ControlError(
            "unavailable", f"could not read {row.session}'s pane on node {row.node}"
        )
    return pane


def _node_for(cfg: MagentConfig, row: fleetview.SessionRow) -> Node:
    """The configured ``Node`` ``row`` runs on (``unavailable`` when the
    config no longer describes it)."""
    from magent import env, nodes  # in-body: nodes pulls in ssh

    if row.node is None:
        raise ControlError("not_found", f"{row.session} is placed on no node")
    try:
        return nodes.node_for_nick(cfg, row.node, local_user=env.local_username())
    except nodes.NodeConfigError as exc:
        raise ControlError("unavailable", str(exc)) from exc


def _typed(config_path: str | None) -> MagentConfig:
    try:
        cfg = fleetview.load_typed(config_path)
    except (ValueError, FileNotFoundError) as exc:
        raise ControlError("unavailable", f"config: {exc}") from exc
    if cfg is None:
        raise ControlError("unavailable", "no config found")
    return cfg


def start(
    config_path: str | None,
    sessions: list[str] | None = None,
    group: str | None = None,
) -> StartResult:
    """Bring up the named sessions (or every session in ``group``) headless:
    no terminal, no tiling, nothing printed -- node outcomes come back as
    data. A session already live is reported, not touched. With both
    ``sessions`` and ``group``, a named session outside the group is a
    failure of its own ("not in group"), and so is a local session this host
    cannot launch at all (no psmux, folder not found, no agent command):
    ``bring_up`` skips those, so ``psmux_status``'s reason is the answer.
    ``trust_notes`` maps each cloud session just created in a folder Claude
    Code has never trusted to its note (``launch.cloud_session_trust_notes``,
    read-only), the console-less twin of what ``up`` prints.
    Node liveness is not read before the bring-up, so a node session it found
    already running (``attached_existing``) is reported live afterwards."""
    from magent import launch  # in-body: launch is heavy

    if sessions is None and group is None:
        raise ControlError("invalid_request", "name sessions or a group")
    with FLEET_LOCK:
        cfg = _typed(config_path)
        up, down, projects = psmux.psmux_status(cfg, group)
        local = [psmux.socket_id(p) for p in projects]
        remote = launch.node_session_ids(cfg, group)
        wanted = sessions if sessions is not None else [*local, *remote]
        known = set(local) | set(remote)
        configured = known
        if group is not None:
            configured = {
                psmux.socket_id(p) for p in psmux.eligible_projects(cfg)
            } | set(launch.node_session_ids(cfg))
        live = {psmux.socket_id(u) for u in up}
        unknown = [
            StartFailure(
                s,
                f"not in group {group}"
                if s in configured
                else "not a configured session",
            )
            for s in wanted
            if s not in known
        ]
        blocked = {
            psmux.socket_id(d): str(d["reason"]) for d in down if d.get("reason")
        }
        already = [s for s in wanted if s in live]
        todo = [s for s in wanted if s in known and s not in live]
        prelaunch = [StartFailure(s, blocked[s]) for s in todo if s in blocked]
        todo = [s for s in todo if s not in blocked]
        if not todo:
            return StartResult([], already, prelaunch + unknown)
        result = launch.bring_up_psmux_quiet(
            cfg, only=todo, group=group, config_path=config_path
        )
        failed = [
            StartFailure(s, why or "see ~/.magent/logs/launch.log")
            for s, why in result.local_failed.items()
        ]
        failed += [
            StartFailure(o.sid, o.error or "see ~/.magent/logs/nodes.log")
            for o in result.node_outcomes
            if not o.ok
        ]
        attached = {o.sid for o in result.node_outcomes if o.ok and o.attached_existing}
        started = [s for s in result.created if s not in attached]
        return StartResult(
            started,
            already + [s for s in todo if s in attached],
            failed + prelaunch + unknown,
            # No console here to print them on: the notes ride in the result.
            launch.cloud_session_trust_notes(cfg, started),
        )


def stop(config_path: str | None, sessions: list[str]) -> StopResult:
    """Stop the named sessions through the one verifying shutdown path
    (``psmux.stop_sessions``; ``launch.stop_node_sessions`` for node ones).
    Every name must be configured."""
    from magent import launch  # in-body: launch is heavy

    if not sessions:
        raise ControlError("invalid_request", "name at least one session")
    with FLEET_LOCK:
        cfg = _typed(config_path)
        local = {psmux.socket_id(p) for p in psmux.eligible_projects(cfg)}
        remote = set(launch.node_session_ids(cfg))
        unknown = [s for s in sessions if s not in local and s not in remote]
        if unknown:
            raise ControlError(
                "not_found",
                f"not configured: {', '.join(unknown)}",
                {"unknown": unknown},
            )
        stopped, still = psmux.stop_sessions([s for s in sessions if s in local])
        node_names = [s for s in sessions if s in remote]
        if node_names:
            n_stopped, n_still = launch.stop_node_sessions(cfg, node_names)
            stopped += n_stopped
            still += n_still
        return StopResult(stopped, still)
