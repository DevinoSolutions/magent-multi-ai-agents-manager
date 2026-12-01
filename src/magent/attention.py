"""Attention engine + renderers — turns the agent_state store into operator signals.

``agent_state`` receives per-session lifecycle states from agent hooks
(Claude Code hooks, Codex notify). This module is the read side: the engine
polls the store, applies staleness (a "working" record from yesterday is not
working), maps session cwds onto configured project names, sorts by how
urgently each session needs the user, and reports *transitions*. Renderers
turn those into signals: window-title badges and taskbar flashes (via the
platform's attention primitives), Windows toasts (optional winotify extra),
and ntfy pushes (stdlib urllib, topic from MAGENT_NTFY_TOPIC).

The engine is pure logic (fake store + fake clock in tests); renderers take
a Platform instance and are tested against recording fakes. A renderer that
raises a non-environmental error crashes the loop on purpose — the loudness
doctrine: a broken daemon must page (log + stale heartbeat in `status`),
never limp silently.
"""

from __future__ import annotations

import contextlib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, Protocol

from magent import agent_state
from magent.log import get_logger
from magent.titles import make_title, parse_title

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from magent.platform import Platform

# Default staleness windows — overridable via settings.attention config keys.
STALENESS_S: dict[str, float] = {
    agent_state.WORKING: 1800.0,
    agent_state.NEEDS_INPUT: 3600.0,
}

_URGENCY: dict[str, int] = {
    agent_state.NEEDS_INPUT: 0,
    agent_state.ERROR: 1,
    agent_state.DONE: 2,
    agent_state.WORKING: 3,
    agent_state.IDLE: 4,
    agent_state.PARKED: 5,
}

DEBOUNCE_S = 300.0


class AgentStatus(NamedTuple):
    """What the agent in a session says about itself, right now: ``status``
    in its own words (claude: ``busy``/``idle``/``waiting``) and when it last
    changed (epoch seconds). ``session_ids`` are the agent session ids
    running there (several when a lead has teammates), when known."""

    status: str
    ts: float
    session_ids: frozenset[str] = frozenset()


def is_foreign(
    session_id: object,
    agent: AgentStatus | None,
    *,
    session: str | None = None,
    owners: dict[str, str] | None = None,
) -> bool:
    """Is a FOLDER record carrying ``session_id`` some other agent's than
    the one in ``session``, the session asking? Sessions that share a folder
    share its record, and it holds whichever of them wrote last. Two things
    can say so: ``owners`` (``agent_state.session_owners``) names another
    session as the one this agent writes from, or ``agent``, live in the
    session asking, runs under other ids. With nothing to tell them apart by
    the record stands."""
    if not isinstance(session_id, str) or not session_id:
        return False
    owner = (owners or {}).get(session_id)
    if owner is not None and session is not None and owner != session:
        return True
    if agent is None or not agent.session_ids:
        return False
    return session_id not in agent.session_ids


# An agent missing from one read of the registry (its file caught mid-write)
# keeps its last status this long, so a settled state does not flap back to
# the raw record for a tick and notify twice.
AGENT_HOLD_S = 30.0

# A hook record this much newer than the agent's `idle` is a turn that has
# just begun (the hook fires before the agent updates its own status).
_HOOK_LEAD_S = 2.0


def settle(
    state: str | None, ts: float | None, agent: AgentStatus | None
) -> tuple[str | None, float | None, bool]:
    """One session's hook state settled against its live agent, as ``(state,
    ts, proven)``. ``proven`` means the agent itself vouches for the state
    right now, so it does not age out.

    Hooks report EVENTS and some endings fire none: an interrupted turn has
    no ``Stop``, so its record says ``working`` for as long as it is believed.
    The agent's own status is the tie-breaker:

    * ``busy`` -- it is working, whatever the last event said. A newer
      ``needs-input`` stands: a subagent's prompt blocks a busy session.
    * ``waiting`` -- it is blocked on the user.
    * ``idle`` -- the turn is over. A ``working``/``needs-input`` record that
      is not newer than that is a turn that ended without saying so: done.

    No live agent (None): the record is all there is."""
    if agent is None:
        return state, ts, False
    if agent.status == "busy":
        if state == agent_state.NEEDS_INPUT and ts is not None and ts >= agent.ts:
            return state, ts, True
        if state == agent_state.WORKING and ts is not None:
            return state, ts, True
        return agent_state.WORKING, agent.ts, True
    if agent.status == "waiting":
        if state == agent_state.NEEDS_INPUT and ts is not None:
            return state, ts, True
        return agent_state.NEEDS_INPUT, agent.ts, True
    if state in (agent_state.WORKING, agent_state.NEEDS_INPUT) and (
        ts is None or ts <= agent.ts + _HOOK_LEAD_S
    ):
        return agent_state.DONE, agent.ts, True
    return state, ts, False


# The node-store failure source for the listing itself (a root's is its path).
_LISTING = "<listing>"


@dataclass
class SessionView:
    """One session as the user should see it right now."""

    name: str  # configured project name, or the cwd leaf as fallback
    cwd: str  # normalized cwd (the store key)
    state: str  # effective state (staleness applied)
    ts: float  # when the record was written
    age_s: float  # seconds since ts, at poll time
    raw_state: str  # the record's own state: differs from ``state`` when stale
    session_id: str | None  # the record's agent session id, when it has one
    # The multiplexer session the record was written from, when the hook knew
    # one. None: a folder record, which is all a hook outside a session writes.
    session: str | None = None

    @property
    def key(self) -> str:
        """What this view IS, for transitions and debounce: its session when
        it has one (two sessions can share a folder), else its cwd."""
        return self.cwd if self.session is None else f"session:{self.session}"


@dataclass
class Transition:
    """A session entering a new effective state since the previous poll."""

    view: SessionView
    prev_state: str | None  # None = session first seen by this engine


def name_map_from_projects(projects: list[tuple[str, str]]) -> dict[str, str]:
    """Build the {normalized cwd: display name} map from (name, path) pairs.

    Callers derive the pairs from config: the project's title (or path leaf)
    and its path. Kept as plain tuples so this module needs no config import.
    """
    return {agent_state.norm_cwd(path): name for name, path in projects if path}


def _record_ts(rec: dict[str, object]) -> float:
    """A record's ``ts`` as a float; anything that is not a number is 0."""
    ts = rec.get("ts", 0)
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    return 0.0


def _leaf(cwd: str) -> str:
    return cwd.rsplit("/", 1)[-1] if "/" in cwd else cwd


class AttentionEngine:
    def __init__(
        self,
        name_by_cwd: dict[str, str] | None = None,
        now: Callable[[], float] = time.time,
        staleness: dict[str, float] | None = None,
        debounce_s: float = DEBOUNCE_S,
        extra_stores: Callable[[], Iterable[tuple[str, str, Path]]] | None = None,
        name_by_session: dict[str, str] | None = None,
        agents: Callable[[], dict[str, AgentStatus]] | None = None,
    ) -> None:
        self._name_by_cwd = dict(name_by_cwd or {})
        self._name_by_session = dict(name_by_session or {})
        # Each session's live agent status, read once per poll. None: nobody
        # to ask, and every record stands on its own.
        self._agents = agents
        # What the last poll read, for ``for_session``.
        self._polled_agents: dict[str, AgentStatus] = {}
        self._polled_at = 0.0
        # Every local folder record's view as of the last poll, by cwd --
        # the ones ``poll`` dropped as a session's duplicate included.
        self._folder_views: dict[str, SessionView] = {}
        # Each session's last seen agent status and when (``AGENT_HOLD_S``).
        self._held_agents: dict[str, tuple[AgentStatus, float]] = {}
        # Which session each agent writes from, as of the last poll.
        self._owners: dict[str, str] = {}
        self._now = now
        self._staleness = staleness if staleness is not None else dict(STALENESS_S)
        self._debounce_s = debounce_s
        self._extra_stores = extra_stores
        self._last_state: dict[str, str] = {}
        self._last_fired: dict[tuple[str, str], float] = {}
        # The last good RAW records per node root, as (label, key, root,
        # records): a failing tick re-views them at the current clock.
        self._last_node_records: list[
            tuple[str, str, str, list[dict[str, object]]]
        ] = []
        # Every node-store failure source in a streak: a root's path, or
        # _LISTING for the listing itself.
        self._failing_sources: set[str] = set()

    def poll(self) -> list[SessionView]:
        """Read the store -- and every ``extra_stores`` store: node sessions'
        mirrored states -- and return the current views, most-urgent first.

        A session's own record comes first and is settled against its live
        agent (``settle``). The folder record a session-aware hook wrote
        beside it is the same event twice, so it is dropped; a folder record
        NEWER than every session record for that folder came from an agent
        outside any session, and stays. An agent that works across folders
        leaves a record in each while its session record follows it: those
        carry its id and are not newer than its session record, so they are
        dropped as well, wherever they are."""
        now = self._now()
        views: list[SessionView] = []
        agents = self._live_agents(now)
        self._polled_agents, self._polled_at = agents, now
        # The folder store is READ first and written last (``write_state``),
        # so a write landing mid-poll cannot show a folder record newer than
        # its own session record.
        folder_records = agent_state.all_states()
        covered: dict[str, float] = {}
        # When each agent last wrote from a session, by agent session id.
        wrote: dict[str, float] = {}
        session_records = agent_state.all_session_states()
        self._owners = agent_state.session_owners(session_records)
        for rec in session_records:
            session = rec.get("session")
            if not isinstance(session, str) or not session:
                continue
            view = self._view(rec, now, session=session, agent=agents.get(session))
            if view is not None:
                views.append(view)
                written = _record_ts(rec)
                covered[view.cwd] = max(covered.get(view.cwd, written), written)
                if view.session_id is not None:
                    wrote[view.session_id] = max(
                        wrote.get(view.session_id, written), written
                    )
        folder_views: dict[str, SessionView] = {}
        for rec in folder_records:
            view = self._view(rec, now)
            if view is None:
                continue
            folder_views[view.cwd] = view
            written = _record_ts(rec)
            if written <= covered.get(view.cwd, -1.0):
                continue
            if view.session_id is not None and written <= wrote.get(
                view.session_id, -1.0
            ):
                continue
            views.append(view)
        self._folder_views = folder_views
        if self._extra_stores is not None:
            for label, key, _root, records in self._read_node_stores(
                self._extra_stores
            ):
                for rec in records:
                    view = self._view(rec, now, label=label, key=key)
                    if view is not None:
                        views.append(view)
        views.sort(key=lambda v: (_URGENCY.get(v.state, 99), -v.ts))
        return views

    def _live_agents(self, now: float) -> dict[str, AgentStatus]:
        """This poll's agent statuses: what the registry says now, and for a
        session it does not name, what it last said within ``AGENT_HOLD_S``."""
        seen = self._agents() if self._agents is not None else {}
        held = {
            name: (status, at)
            for name, (status, at) in self._held_agents.items()
            if name not in seen and now - at <= AGENT_HOLD_S
        }
        held.update({name: (status, now) for name, status in seen.items()})
        self._held_agents = held
        return {name: status for name, (status, _at) in held.items()}

    def _read_node_stores(
        self, list_roots: Callable[[], Iterable[tuple[str, str, Path]]]
    ) -> list[tuple[str, str, str, list[dict[str, object]]]]:
        """This tick's node records, root by root. An unreadable node store
        must never take the daemon down: a root that raises contributes its
        LAST GOOD records while every other root is read fresh, and a listing
        that raises (no roots to go on) holds every root's last good records.
        They are records, not views, so ``poll`` re-views them at the current
        clock and a held needs-input decays to idle exactly like a fresh one.
        A root the listing no longer names is dropped. Each root is read
        STRICT: the tolerant read would call an unreadable mirror an empty
        store, and that node's rows would vanish for the tick instead."""
        failures: dict[str, str] = {}
        try:
            roots = list(list_roots())
        except (OSError, ValueError) as exc:
            failures[_LISTING] = f"listing node stores: {exc}"
            # No roots were read, so a root already failing stays failing.
            for source in self._failing_sources - {_LISTING}:
                failures[source] = ""
            held = self._last_node_records
        else:
            previous = {
                root: records for _l, _k, root, records in self._last_node_records
            }
            held = []
            for label, key, root_path in roots:
                root = str(root_path)
                try:
                    records = agent_state.read_store(root_path, strict=True)
                except (OSError, ValueError) as exc:
                    failures[root] = f"{root}: {exc}"
                    records = previous.get(root, [])
                held.append((label, key, root, records))
        self._last_node_records = held
        self._note_node_store_health(failures)
        return held

    def _note_node_store_health(self, failures: dict[str, str]) -> None:
        """One WARNING per failure SOURCE (a root, or the listing) when it
        starts failing -- naming only the newly failing ones -- and one INFO
        when no source fails any more. A store stuck down doesn't spam the
        log every tick, and a second root going down later is still named."""
        new = [failures[s] for s in failures if s not in self._failing_sources]
        if new:
            get_logger("attention").warning(
                "node stores unavailable this tick (%s)", "; ".join(new)
            )
        elif self._failing_sources and not failures:
            get_logger("attention").info("node stores readable again")
        self._failing_sources = set(failures)

    def _view(
        self,
        rec: dict[str, object],
        now: float,
        *,
        label: str | None = None,
        key: str | None = None,
        session: str | None = None,
        agent: AgentStatus | None = None,
    ) -> SessionView | None:
        """One record as a view, or None when it is unusable. A node record
        (``key`` set, ``@<nick>``) is named by its project (``label``) and its
        cwd becomes ``<key>:<cwd>``: two nodes can hold the same directory, and
        transitions and debounce are keyed by cwd. Its ts is the node's clock.
        A session's own record (``session`` set) is settled against ``agent``,
        that session's live agent: what the agent vouches for is the record's
        state and does not age out.
        The view is the ONE read of the record: it also carries the raw state
        and the session id, so no row builder re-reads the store."""
        raw_state = rec.get("state")
        raw_cwd = rec.get("cwd")
        if not isinstance(raw_state, str) or not isinstance(raw_cwd, str):
            return None
        ts = _record_ts(rec)
        proven = False
        if session is not None:
            settled, settled_ts, proven = settle(raw_state, ts, agent)
            raw_state = settled or raw_state
            ts = ts if settled_ts is None else settled_ts
        age = max(0.0, now - ts)
        state = raw_state
        stale_after = self._staleness.get(state)
        if not proven and stale_after is not None and age > stale_after:
            # Past its window nobody believes the record. An agent that is
            # there and idle says what happened instead: the turn is over.
            ended = agent is not None and agent.status == "idle"
            state = agent_state.DONE if ended else agent_state.IDLE
        sid = rec.get("session_id")
        session_id = sid if isinstance(sid, str) and sid else None
        if session is not None:
            name = (
                self._name_by_session.get(session)
                or self._name_by_cwd.get(raw_cwd)
                or session
            )
            cwd = raw_cwd
        elif key is None:
            name = self._name_by_cwd.get(raw_cwd, _leaf(raw_cwd))
            cwd = raw_cwd
        else:
            name = label if label is not None else _leaf(raw_cwd)
            cwd = f"{key}:{raw_cwd}"
        return SessionView(
            name=name,
            cwd=cwd,
            state=state,
            ts=ts,
            age_s=age,
            raw_state=raw_state,
            session_id=session_id,
            session=session,
        )

    def for_session(self, session: str, cwd: str) -> SessionView | None:
        """The FOLDER record of ``cwd`` (normalized) as ``session`` should
        read it, as of the last poll; None when there is none. A session that
        has written no record of its own (its hooks predate session records,
        or have not fired yet) is joined to its folder's -- also when ``poll``
        dropped that record as another session's duplicate; the record is still
        settled against the session's own live agent, as of the last poll, so
        two sessions sharing a folder do not both read the last writer's
        state. A record another agent wrote (``is_foreign``) says nothing
        about this session: its agent's own word is all there is, and an
        idle one has none (None). No live agent for it: the folder view,
        unchanged."""
        view = self._folder_views.get(cwd)
        if view is None:
            return None
        agent = self._polled_agents.get(session)
        foreign = is_foreign(
            view.session_id, agent, session=session, owners=self._owners
        )
        if agent is None:
            return None if foreign else view
        rec: dict[str, object] = {
            "state": view.raw_state,
            "ts": view.ts,
            "cwd": view.cwd,
            "session_id": view.session_id,
        }
        if foreign:
            state, ts, _proven = settle(None, None, agent)
            if state is None:
                return None
            rec = {"state": state, "ts": ts, "cwd": view.cwd, "session_id": None}
        settled = self._view(rec, self._polled_at, session=session, agent=agent)
        return view if settled is None else settled

    def transitions(self, views: list[SessionView]) -> list[Transition]:
        """Diff ``views`` against the previous poll; report entered states.

        Call once per poll with that poll's views. Sessions that vanished
        from the store are forgotten (their next appearance is a fresh
        transition again).
        """
        out: list[Transition] = []
        seen: dict[str, str] = {}
        for v in views:
            seen[v.key] = v.state
            prev = self._last_state.get(v.key)
            if prev != v.state:
                out.append(Transition(view=v, prev_state=prev))
        self._last_state = seen
        # Evict debounce entries for cwds no longer in the store, so a daemon
        # watching ephemeral (git-worktree) sessions doesn't accumulate a dead
        # (cwd, kind) key per vanished session forever (P6-07). _last_state is
        # already rebuilt each poll; _last_fired must be pruned to match.
        live = set(seen)
        self._last_fired = {
            key: ts for key, ts in self._last_fired.items() if key[0] in live
        }
        return out

    def should_fire(self, cwd: str, state: str) -> bool:
        """Debounce gate for push renderers (toast/ntfy): at most one firing
        per (session, state) every debounce_s seconds."""
        key = (cwd, state)
        now = self._now()
        last = self._last_fired.get(key)
        if last is not None and (now - last) < self._debounce_s:
            return False
        self._last_fired[key] = now
        return True


# --- Renderers ---------------------------------------------------------------

# States that always warrant an interruption (flash/toast/ntfy). done is
# deliberately excluded here: taskbar flash stays needs-input/error only
# ("your turn" is worth a glance, not a page). The toast/ntfy push channels can
# opt in to done via settings.attention.notifyOnDone (see push_states).
PUSH_STATES = frozenset({agent_state.NEEDS_INPUT, agent_state.ERROR})


def push_states(notify_on_done: bool) -> frozenset[str]:
    """The states the toast/ntfy renderers fire on. needs-input/error always
    page; ``done`` joins the set only when ``notifyOnDone`` is on — "an agent
    finished" is the fleet signal most worth a phone push, but off by default so
    a busy fleet isn't a stream of completion pings. Flash/badge are unaffected;
    this widens only the two push channels, and only when they're enabled."""
    return PUSH_STATES | {agent_state.DONE} if notify_on_done else PUSH_STATES


class Renderer(Protocol):
    def render(
        self, views: list[SessionView], transitions: list[Transition]
    ) -> None: ...


def magent_windows_by_name(plat: Platform) -> dict[str, object]:
    """One snapshot pass -> {parsed name: handle} for magent-owned windows.
    Shared by FlashRenderer and the watch TUI's focus action."""
    out: dict[str, object] = {}
    for title, handle in plat.snapshot_windows().items():
        parsed = parse_title(title)
        if parsed is not None:
            out[parsed[0]] = handle
    return out


class BadgeRenderer:
    """Keeps every magent: window's title badge in sync with its session state,
    and repairs a title some program inside the window rewrote away.

    Only rewrites when the desired title differs, so a quiet tick makes zero
    Win32 calls. Windows whose parsed name matches no session (e.g. "proj-2"
    secondary windows) are left alone — unless this renderer badged them
    earlier, in which case the badge is restored to a clean title when the
    session leaves the store (P6-06).

    Title reassertion: the spawn-side lock (``--suppressApplicationTitle``, and
    the per-emulator POSIX equivalents) is the primary defense, but it is not
    universal — some emulators have no such lever, a window can be adopted from
    a spawn magent did not make, and the flag is a Windows Terminal feature
    rather than a guarantee. A title rewritten out of the ``magent:`` grammar is
    catastrophic rather than cosmetic: ``parse_title`` stops recognizing it, so
    the window disappears from tiling's ``magent-name`` resolution, attach's
    already-open dedupe, corpse pairing, the Alt+V hotkey — and from this
    renderer, which used to skip it forever. So each handle resolved to a magent
    window is remembered by HANDLE (identity that survives a title rewrite), and
    a remembered handle whose title stops parsing is retitled back. This rides
    the snapshot pass that already runs every tick: no new poller, and still
    zero writes on a quiet tick."""

    def __init__(self, plat: Platform) -> None:
        self._plat = plat
        # Handles we have put a badge on, {handle: name}. Lets us clear a
        # frozen glyph both when a session leaves the store mid-run and when
        # the daemon stops (inverse-transience — P6-06).
        self._badged: dict[object, str] = {}
        # Every handle we have seen carrying a magent: title, {handle: name} —
        # the title-independent identity the reassertion pass needs.
        self._known: dict[object, str] = {}

    def _forget_closed(self, live: set[object]) -> None:
        """Drop bookkeeping for handles no longer in the window list.

        Bounds both maps to the live window set (they would otherwise grow for
        the daemon's whole lifetime), and — the reason it must happen every tick
        — bounds the window in which the OS could recycle a closed window's
        handle onto an unrelated one and have us retitle a stranger."""
        for tracker in (self._known, self._badged):
            for handle in [h for h in tracker if h not in live]:
                del tracker[handle]

    def render(self, views: list[SessionView], transitions: list[Transition]) -> None:
        # views are most-urgent-first; setdefault keeps the FIRST (most urgent)
        # state when two sessions collapse to one display name, so a needs-input
        # session sharing a name with an idle one still badges (P6-05). A plain
        # dict comprehension would keep the LAST — the least-urgent — and hide
        # the glyph. The window boundary is name-keyed (titles carry the name,
        # not the cwd), so urgency-wins de-aliasing is the fix available here.
        desired: dict[str, str] = {}
        for v in views:
            desired.setdefault(v.name, v.state)
        # Materialize first: the ABC doesn't promise a fresh dict, and
        # retitling mid-iteration would mutate a live snapshot under us.
        snap = list(self._plat.snapshot_windows().items())
        self._forget_closed({handle for _title, handle in snap})
        for title, handle in snap:
            parsed = parse_title(title)
            if parsed is not None:
                name = parsed[0]
                self._known[handle] = name
            else:
                # Not magent's grammar. Repair it only if we have watched this
                # exact handle carry a magent: title AND its session is still
                # live: those two together are what make "the program in the
                # pane renamed our window" the overwhelmingly likelier reading
                # than "this is somebody else's window". Anything weaker would
                # risk stamping a magent: title onto a stranger — which would
                # then get TILED, a far worse failure than a lost badge.
                known = self._known.get(handle)
                if known is None or known not in desired:
                    continue
                name = known
            if name not in desired:
                # Session gone but we badged this window earlier: restore the
                # clean title instead of freezing a stale glyph (P6-06).
                if handle in self._badged:
                    self._retitle(handle, title, make_title(name))
                    del self._badged[handle]
                continue
            want = make_title(name, desired[name])
            self._retitle(handle, title, want)
            if want == make_title(name):
                self._badged.pop(handle, None)
            else:
                self._badged[handle] = name

    def _retitle(self, handle: object, current: str, want: str) -> None:
        if want != current:
            self._plat.set_window_title(handle, want)

    def clear_badges(self) -> None:
        """Restore a clean (badge-less) title on every window this renderer
        badged. Called on daemon shutdown so a stopped daemon never leaves a
        [!]/[x]/[+] glyph frozen on a window that then misrepresents state for
        hours (P6-06). Best-effort — a window that has since vanished is
        skipped. (A win32 detached daemon killed via ``taskkill /F`` never runs
        its ``finally``, so this covers Ctrl+C / foreground stop, not a forced
        kill — an inherent limit noted in DESIGN.md.)"""
        for handle, name in list(self._badged.items()):
            with contextlib.suppress(OSError):
                self._plat.set_window_title(handle, make_title(name))
            del self._badged[handle]


class FlashRenderer:
    """Flashes the taskbar button when a session ENTERS needs-input/error."""

    def __init__(self, plat: Platform) -> None:
        self._plat = plat

    def render(self, views: list[SessionView], transitions: list[Transition]) -> None:
        names = [t.view.name for t in transitions if t.view.state in PUSH_STATES]
        if not names:
            return
        by_name = magent_windows_by_name(self._plat)
        for name in names:
            handle = by_name.get(name)
            if handle is not None:
                self._plat.flash_window(handle)


class ToastRenderer:
    """Windows toast on push-state transitions (needs-input/error, plus done
    when ``notifyOnDone`` widens ``states``). winotify is the optional [toast]
    extra — enabled-but-missing logs one install tip and stays quiet after
    (same optional-dep doctrine as qrcode)."""

    def __init__(
        self, engine: AttentionEngine, states: frozenset[str] = PUSH_STATES
    ) -> None:
        self._engine = engine
        self._states = states
        self._tip_logged = False

    def render(self, views: list[SessionView], transitions: list[Transition]) -> None:
        for t in transitions:
            v = t.view
            if v.state not in self._states:
                continue
            if not self._engine.should_fire(v.key, f"toast:{v.state}"):
                continue
            try:
                from winotify import (  # ty: ignore[import-not-found]  # reason: optional dep, guarded by try/except (the [toast] extra)
                    Notification,
                )
            except ImportError:
                if not self._tip_logged:
                    get_logger("attention").warning(
                        "attention.toast is on but winotify is not installed; "
                        'pip install "magent-multi-ai-agents-manager[toast]"'
                    )
                    self._tip_logged = True
                return
            try:
                Notification(
                    app_id="magent",
                    title=f"magent: {v.name}",
                    msg=f"{v.state} — waiting on you",
                ).show()
            except Exception as exc:  # noqa: BLE001  # reason: winotify shells to COM/PowerShell; a transient toast fault (Focus Assist, COM hiccup, quota) must not page-kill the daemon — logged WARNING and swallowed, mirroring NtfyRenderer
                get_logger("attention").warning("toast failed for %s: %s", v.name, exc)


class NtfyRenderer:
    """POSTs push-state transitions (needs-input/error, plus done when
    ``notifyOnDone`` widens ``states``) to an ntfy topic URL (from
    MAGENT_NTFY_TOPIC). Failures are logged WARNINGs — an unreachable
    notification host must not take the attention loop down."""

    def __init__(
        self,
        engine: AttentionEngine,
        topic_url: str,
        states: frozenset[str] = PUSH_STATES,
    ) -> None:
        self._engine = engine
        self._topic = topic_url
        self._states = states

    def render(self, views: list[SessionView], transitions: list[Transition]) -> None:
        for t in transitions:
            v = t.view
            if v.state not in self._states:
                continue
            if not self._engine.should_fire(v.key, f"ntfy:{v.state}"):
                continue
            req = urllib.request.Request(
                self._topic,
                data=f"{v.name}: {v.state}".encode(),
                headers={"Title": f"magent: {v.name}"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=3):
                    pass
            except (urllib.error.URLError, OSError) as exc:
                get_logger("attention").warning(
                    "ntfy push failed for %s: %s", v.name, exc
                )


# --- Loop --------------------------------------------------------------------


def run_attention_loop(
    engine: AttentionEngine,
    renderers: list[Renderer],
    *,
    poll_interval: float = 2.0,
    max_ticks: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_tick: Callable[[list[SessionView]], None] | None = None,
) -> None:
    """Poll -> diff -> render, forever (or ``max_ticks`` times — test seam /
    one-shot). ``on_tick`` is the daemon's heartbeat hook. Renderer errors
    beyond each renderer's own handled set propagate on purpose."""
    log = get_logger("attention")
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        views = engine.poll()
        transitions = engine.transitions(views)
        # Audit trail: one INFO line per state change (project, old -> new), so
        # the "attention" log records exactly when each session flipped state.
        for t in transitions:
            log.info(
                "state %s: %s -> %s",
                t.view.name,
                t.prev_state or "new",
                t.view.state,
            )
        for r in renderers:
            r.render(views, transitions)
        if on_tick is not None:
            on_tick(views)
        ticks += 1
        if max_ticks is None or ticks < max_ticks:
            sleep(poll_interval)
