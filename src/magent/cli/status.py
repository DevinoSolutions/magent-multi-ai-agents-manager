"""Status / down: `_render_status` (shared by `status` and the menu's
`_menu_status`) and the shutdown commands. Carries E3's `_gather_status`/
`_upload_state`/`_listener_state`/`_health_check` observability additions and
the `status --json`/exit-3 contract, plus E4's remaining 2 supports_hotkey()
gates (_listener_state, down_cmd). NF-S3-001 resolved (pass-2): _menu_down
now branches on stop_server()'s return value like down_cmd; and status --json
routes an invalid-config load through _load_config_or_exit's as_json mode, so
it emits a JSON error envelope instead of a stderr line (NF-S3-005).

`_psmux_sessions` adds the missing half of "what's running": the psmux
sessions the agents actually live in (and that an SSH client attaches to),
with each one's foreground app and agent state. It is pure data -- rendered
by `_render_status`, published additively under `status --json`'s
`psmux_sessions` key, and made actionable (attach / revive) by
`_session_actions` off the interactive status menu.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn
from urllib.error import URLError
from urllib.request import urlopen

import click

from magent import pidfile
from magent.cli.app import main
from magent.cli.background import _maybe_start_upload_server, _probe_port
from magent.cli.config_io import _as_str, _load_config_or_exit
from magent.cli.ui import (
    _banner,
    _divider,
    _grouped,
    _menu_item,
    _print_names,
    _print_session_overview,
)
from magent.log import get_logger, heartbeat_age, heartbeat_fresh
from magent.paths import find_config
from magent.procs import pid_alive, predates_boot, session0_residents
from magent.psmux import session0_message, session0_server_pids
from magent.style import style

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from magent.config import MagentConfig
    from magent.link import LinkServe, LinkStatus
    from magent.node_auth import TokenHealth


# The one repair instruction for a dead/stale Alt+V listener, shared by
# `status` and `doctor`'s hotkey check so the two can never drift into telling
# the user different things. It must never send anyone through `down`: that
# kills the agent in every configured session, and a dead hotkey is not worth
# a fleet. Nothing here asks the user to end a process either: serve owns the
# listener (`upload_server._supervise_hotkey`) -- a MISSING one is respawned
# within HOTKEY_SUPERVISE_INTERVAL_S, and a WEDGED one (pid alive, heartbeat
# silent past `launch.WEDGED_LISTENER_GRACE_S`, twice confirmed) is ended by an
# identity-verified kill and replaced at the same target. The only manual step
# left is serve itself not running; this line is shown for listener states that
# need serve up, so it is the fallback for "it never comes back".
LISTENER_REPAIR_HINT = (
    "`magent serve` restores it on its own (a dead listener within 30s, a wedged "
    "one after ~2 min of silence); if serve is not running, start it with "
    "`magent serve --ensure`"
)

# Offered only when the upload server is DEAD and nothing is watching it: the
# attention daemon is the upload server's supervisor, so with it off a dead
# server stays dead until a human notices -- which is precisely the failure
# that supervision exists to end.
UPLOAD_WATCHDOG_HINT = "magent attention -d  (it revives a dead upload server)"

# A stale node sync daemon still holds its lock, so nothing replaces it:
# `serve` leaves a wedged one for the user (launch.ensure_node_sync says the
# same), and starts a fresh one once it is stopped.
NODE_SYNC_REPAIR_HINT = "magent node sync --stop  (magent serve starts a fresh one)"
# Expected (serve would spawn one) but not running: not degraded, but named.
NODE_SYNC_STOPPED_LINE = "node sync daemon stopped  (magent serve starts one)"


def _health_check(port: int) -> bool:
    """HTTP GET /health -- proves the upload server is actually SERVING, not
    just that something is bound to the port or that a pid is alive."""
    try:
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5) as resp:
            data = json.loads(resp.read())
            return bool(data.get("ok"))
    except (URLError, OSError, json.JSONDecodeError):
        return False


def _upload_state(port: int) -> str:
    """ "on" (serving) / "dead" (port open or pid alive but not serving --
    the "reports ON while dead" bug, now surfaced) / "off"."""
    if _health_check(port):
        return "on"
    from magent.upload_server import (
        server_pid,  # heavy subsystem: in-body per policy
    )

    if _probe_port(port) or pid_alive(server_pid(port)):
        return "dead"
    return "off"


def _listener_state(upload_state: str) -> str:
    """Liveness of the Alt+V listener, judged against whether one is EXPECTED.

    Four states, and the distinction between the last two is the point:

    * "on"    -- pid alive, heartbeat fresh.
    * "stale" -- pid alive, heartbeat expired (the message loop is wedged).
    * "dead"  -- no listener, on a hotkey-capable platform, while the upload
      server is SERVING and allowed to supervise one. The upload server owns
      the listener (``upload_server._supervise_hotkey``), so a healthy server
      with no listener is a real fault: Alt+V does nothing, and until this
      state existed that was reported as a benign "off  (starts with `magent
      attach`)" with exit 0 -- the observability hole this closes.
    * "off"   -- nobody promised a listener: a platform without hotkey support,
      no upload server running, or supervision turned off.

    ``upload_state`` comes from ``_upload_state`` rather than being re-probed
    here, so one status pass makes one health request. Only a genuinely
    *serving* server ("on") implies a listener -- when the server itself is
    "dead" its own line already says so, and a second red line for the
    downstream symptom would be noise. And only a server *permitted* to
    supervise implies one: reporting DEAD to somebody who set
    MAGENT_HOTKEY_SUPERVISOR=0 would invent a promise nobody made.
    """
    from magent.platform import get_platform  # heavy subsystem: in-body per policy

    if not get_platform().supports_hotkey():
        return "off"
    from magent.hotkey import (
        listener_pid,  # ImportError off-Windows (hotkey.py guards); must stay lazy
    )

    pid = listener_pid()
    if not pid:
        return "dead" if upload_state == "on" and _supervised() else "off"
    return "on" if heartbeat_fresh("hotkey") else "stale"


def _supervised() -> bool:
    """Is `serve` allowed to keep an Alt+V listener alive? (the one owner of
    that question is ``upload_server``; this is only the in-body import)."""
    from magent.upload_server import (
        supervision_enabled,  # heavy subsystem: in-body per policy
    )

    return supervision_enabled()


def _upload_supervised() -> bool:
    """Is `attention -d` allowed to keep the upload server alive? (the one owner
    of that question is ``launch``; this is only the in-body import)."""
    from magent.launch import (
        upload_supervision_enabled,  # heavy subsystem: in-body per policy
    )

    return upload_supervision_enabled()


def _attention_state() -> str:
    """ "on" (pid + fresh heartbeat) / "stale" (pid alive, heartbeat expired) /
    "crashed" (no pid but a heartbeat file lingers -- the daemon died without a
    clean stop while the machine stayed up) / "off-since-restart" (the same
    leftover heartbeat, but its last pulse predates the boot) / "off" (neither).

    A clean stop removes the heartbeat file (attention_cmd), so a leftover one
    with no live pid means the daemon was killed rather than stopped -- surfaced
    loudly rather than swept under "off" (P6-01). A restart kills it that way
    too, and calling THAT a crash sent the user to the logs for a failure that
    never happened. When the boot time is unknown the old verdict stands."""
    from magent.cli.attention_cmd import daemon_pid

    if daemon_pid():
        return "on" if heartbeat_fresh("attention") else "stale"
    age = heartbeat_age("attention")
    if age is None:
        return "off"
    return "off-since-restart" if predates_boot(time.time() - age) else "crashed"


def _attention_supervised() -> bool:
    """Is `serve` allowed to keep the attention daemon alive? (the one owner of
    that question is ``attention_cmd``; this is only the import)."""
    from magent.cli.attention_cmd import attention_supervision_enabled

    return attention_supervision_enabled()


# The images magent's own daemons run under: ``sys.executable`` (python.exe /
# pythonw.exe) or a console-script shim. A pid file outlives its process, and
# Session 0 is full of services a recycled pid could now name.
_DAEMON_IMAGE_PREFIXES = ("python", "magent")


def _read_pid(path: Path) -> int | None:
    """The pid a daemon's pid file records, read-only (a diagnostic never
    clears). A file written before the last boot records nothing: its pid is
    free for any process now, and Session 0 is full of python-hosted services."""
    return pidfile.recorded(path)


def _recorded_daemons() -> list[tuple[str, int]]:
    """``(what, pid)`` for every magent daemon a pid file under ~/.magent names.

    The pid files are the only record of WHICH process is which daemon: a
    Session-0 process runs at a higher integrity level than this desktop's
    shell, so its command line cannot be read from here.
    """
    from magent.cli.attention_cmd import _PID_PATH as attention_pid_path
    from magent.platform import get_platform  # heavy subsystem: in-body per policy

    recorded: list[tuple[str, int]] = []
    for f in sorted((Path.home() / ".magent").glob("upload_server-*.pid")):
        m = re.fullmatch(r"upload_server-(\d+)\.pid", f.name)
        pid = _read_pid(f)
        if m and pid:
            recorded.append((f"upload server :{m.group(1)}", pid))
    if get_platform().supports_hotkey():
        from magent.hotkey import (
            _PID_PATH as hotkey_pid_path,  # ImportError off-Windows; must stay lazy
        )

        pid = _read_pid(hotkey_pid_path)
        if pid:
            recorded.append(("Alt+V listener", pid))
    pid = _read_pid(attention_pid_path)
    if pid:
        recorded.append(("attention daemon", pid))
    return recorded


def session0_daemons() -> list[tuple[str, int]]:
    """magent's own daemons running in logon Session 0 while a desktop exists.

    The diagnostic half of the daemon spawn seams' refusal, as
    ``psmux.session0_server_pids`` is for psmux: the seams stop magent from
    creating these, this finds the ones an older magent -- or a foreground
    command typed over ssh -- already left there. A Session-0 upload server
    holds the loopback port this desktop's Alt+V needs; none of them can be
    seen or stopped from here.
    """
    recorded = _recorded_daemons()
    residents = session0_residents(pid for _what, pid in recorded)
    return [
        (what, pid)
        for what, pid in recorded
        if residents.get(pid, "").casefold().startswith(_DAEMON_IMAGE_PREFIXES)
    ]


def session0_daemons_message(found: list[tuple[str, int]]) -> str:
    """The one wording `doctor` and `status` both report stranded daemons in."""
    named = ", ".join(f"{what} (pid {pid})" for what, pid in found)
    pids = " ".join(f"/PID {pid}" for _what, pid in found)
    restart = []
    if any(not what.startswith("attention") for what, _pid in found):
        restart.append("magent serve --ensure")  # its supervisor starts Alt+V
    if any(what.startswith("attention") for what, _pid in found):
        restart.append("magent attention -d")
    return (
        f"{named} run(s) in logon Session 0 (started over ssh?) — invisible to "
        "this desktop, and a Session-0 upload server holds the port this "
        f"desktop's Alt+V needs; stop them from an elevated shell (taskkill /F "
        f"{pids}), then run {' and '.join(restart)} here"
    )


def _node_sync_state(cfg: MagentConfig) -> str:
    """The node sync daemon, judged against whether one is EXPECTED: "off" when
    serve would not spawn one, else ``node_cmd._daemon_state``'s "ok" /
    "stale" / "stopped". "Would serve spawn one" is serve's OWN predicate,
    ``launch.node_sync_enabled`` -- the ``MAGENT_NODE_SYNC`` switch AND
    ``node_sync.expected`` -- so a leftover heartbeat under a switched-off
    daemon is not a daemon anyone expects, and the repair hint's "serve starts
    a fresh one" is only ever shown when serve will. One exception: a daemon
    alive inside its idle grace (nothing placed on a node, so not expected)
    is still "ok" -- it is running, and winds itself down.

    Two node conditions degrade (``_is_degraded``), each because every node
    row is then frozen until a human repairs something: "stale" -- a pull
    nobody refreshes -- and a sync paused on a node map it cannot read
    (``_node_sync_pause``, which this state does not carry: it comes from
    the map read, not the heartbeat; the Q1 ruling on the round-2
    report-back). "stopped" does not -- `serve` starts a daemon within its
    supervise interval, and with serve off the upload-server line already
    says so.
    """
    from magent import launch  # heavy subsystem: in-body per policy
    from magent.cli.node_cmd import _daemon_state  # DECISION-17's one reader

    if not launch.node_sync_enabled(cfg):
        from magent import node_sync  # heavy subsystem: in-body per policy

        winding_down = (
            launch.node_sync_env_enabled()
            and node_sync.wanted(cfg)
            and _daemon_state() == "ok"
        )
        return "ok" if winding_down else "off"
    return _daemon_state()


# G-MERGE: "node sync paused" is status's own strict read of the map every sync tick reads first (round-2 ruling 3); keep it at the K/F merges -- F's `node doctor` can report it through _node_sync_pause and _node_sync_pause_lines
NODE_SYNC_PAUSED = "node sync paused"


def _node_sync_pause(
    sync_state: str, errors: Sequence[OSError | ValueError]
) -> OSError | ValueError | None:
    """Why the node sync pulls nothing, or None. Every sync tick reads the
    node map strictly first, and a map it cannot read -- torn, or one
    malformed entry in it -- makes the tick dial no node and write nothing
    (node_sync's ``_map_unreadable``) until the map reads again. That
    daemon's memory is not status's to read, so status reports its OWN
    strict read of the same file (``errors``, handed over by
    ``nodes.session_rows``): the same reader, so the same verdict.

    None when no daemon is expected (``"off"``), when the map read, and when
    it was only busy: a ``PermissionError`` past the reader's retries is
    another process's write in flight, which the next tick retries -- a
    moment, not a pause -- and its rows already read stale."""
    if sync_state == "off" or not errors:
        return None
    exc = errors[-1]
    return None if isinstance(exc, PermissionError) else exc


def _node_sync_pause_lines(exc: OSError | ValueError) -> tuple[str, str]:
    """The pause and its repair, in our words and the error's CLASS: the
    parser's or the OS's words are nodes.log's, where ``session_rows``
    logged them. A malformed entry is named by its key, through
    ``node_sync.printable``: the key is whatever the file holds. No magent
    command rewrites the map, so the repair is the user's -- fix it or move
    it aside, never delete it: it is the only record of where each project
    runs."""
    from magent import node_sync, nodes  # heavy subsystem: in-body per policy

    what = nodes.map_unread_text(exc)
    key = nodes.malformed_entry(exc)
    if key is None:
        return (
            f"({what}; nothing is pulled from any node)",
            (
                f"fix {nodes.NODE_MAP_PATH}, or move it aside"
                "  (nodes.log says what is wrong)"
            ),
        )
    entry = f"entry '{node_sync.printable(key)}'"
    return (
        f"({what}: {entry} is malformed; nothing is pulled from any node)",
        (
            f"fix {entry} in {nodes.NODE_MAP_PATH}, or move the file aside"
            "  (nodes.log says what is wrong)"
        ),
    )


def _node_sync_pause_json(
    exc: OSError | ValueError | None,
) -> dict[str, object] | None:
    """``status --json``'s additive ``node_sync_paused``: None, or the
    error's class and the malformed entry's printable key (None for a
    whole-file refusal)."""
    if exc is None:
        return None
    from magent import node_sync, nodes  # heavy subsystem: in-body per policy

    key = nodes.malformed_entry(exc)
    return {
        "error": type(exc).__name__,
        "entry": None if key is None else node_sync.printable(key),
    }


def _agents_snapshot(cfg: MagentConfig) -> list[dict[str, object]]:
    """One-shot engine poll — the scripting face of `magent watch`. Builds
    the engine via the shared config-driven builder so `status` ages states
    with settings.attention staleness/debounce, not the module defaults."""
    from magent import fleetview  # heavy subsystem: in-body per policy

    engine = fleetview.engine_from_config(cfg)
    return [
        {"name": v.name, "state": v.state, "age_s": round(v.age_s, 1)}
        for v in engine.poll()
    ]


def _agents_attention_rollup(cfg: MagentConfig) -> None:
    """Print a one-line 'N agents need you' summary when any session is blocked
    on the user (needs-input) or errored — the human counterpart to `status
    --json`'s agents array. Silent when nothing needs attention (WIN, P6)."""
    from magent import agent_state  # heavy subsystem: in-body per policy

    waiting = [
        a
        for a in _agents_snapshot(cfg)
        if a.get("state") in (agent_state.NEEDS_INPUT, agent_state.ERROR)
    ]
    if not waiting:
        return
    names = ", ".join(str(a.get("name")) for a in waiting)
    click.echo(
        f"  {style(f'{len(waiting)} agent(s) need you', fg='yellow', bold=True)}"
        f"  {style('(' + names + ')', dim=True)}"
    )


def _psmux_sessions(
    up: list[dict[str, object]],
    projects: list[dict[str, object]],
    staleness: dict[str, float],
) -> list[dict[str, object]]:
    """One row per LIVE psmux session: ``{name, app, idle, state}``.

    The agents themselves live inside these sessions -- they are what an SSH
    client attaches to -- so a report that stops at the daemons says nothing
    about the actual work. Liveness is already settled by ``psmux_status``'s
    fan-out; the added cost is one ``#{pane_current_command}`` probe per live
    session, sent as a single fan-out -- every probe at once, one shared
    deadline (``psmux.pane_current_commands``) -- so 40 sessions stay ~one
    psmux round-trip. ``idle`` is the verdict revive acts on (``psmux.idle_sessions``,
    handed those same readings), which adds one pane-pid fan-out and one
    process snapshot only when some pane reads as a bare shell, plus one
    console-helper spawn (~50-80 ms) only when some pane also passes the
    process-tree stages -- a shell in
    the foreground is often a live agent's tool, so the reading alone never
    says idle. Agent states come from the same store the picker reads, so the
    two surfaces can never disagree -- which is why ``staleness`` is a required
    argument and not a default: the same config windows the `agents` array ages
    with (``_agents_snapshot`` -> ``engine_from_config``) must age this column,
    or the two halves of one report contradict each other about one record.
    A CLOUD pane (a ``node: "cloud"`` up entry, or a project row that says so)
    is only a viewer onto a cloud session: its foreground is a bare shell once
    ``claude --cloud`` has handed the work off, so it is NEVER ``idle`` -- that
    verdict is what a revive acts on, and a revive would type a second, billed
    ``claude --cloud``. It is left out of the idle probe altogether and its row
    carries ``node: "cloud"`` (the key exists on cloud rows only, so every
    other row's shape is untouched). A cloud pane whose screen still shows
    ``claude --cloud``'s "Created cloud session: <title>" line also carries
    ``cloud_session: {title, id}`` (``id`` "" when none was printed): one
    capture per cloud pane, read for that marker line ONLY -- it never makes
    the pane idle or busy.
    Pure data: the shell decides how to print it and what to exit with.
    """
    from magent import fleet  # leaf over psmux: the marker parse lives there
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy
    from magent.cli.session_picker import _session_cwds, _session_states

    sids = [psmux_mod.socket_id(u) for u in up]
    if not sids:
        return []
    cloud = psmux_mod.cloud_pane_ids(projects) | {
        psmux_mod.socket_id(u) for u in up if u.get("node") == "cloud"
    }
    drivable = [s for s in sids if s not in cloud]
    binary = psmux_mod.find_psmux() or ""
    apps = psmux_mod.pane_current_commands(sids, psmux=binary or None)
    idle = (
        psmux_mod.idle_sessions(drivable, psmux=binary or None, foreground=apps)
        if drivable
        else set()
    )
    resolved = {psmux_mod.socket_id(p): _as_str(p.get("resolved")) for p in projects}
    states = _session_states(_session_cwds(binary, sids, resolved), staleness)
    rows: list[dict[str, object]] = []
    for sid in sids:
        app = apps.get(sid, "")
        state, _age = states.get(sid, (None, None))
        row: dict[str, object] = {
            "name": sid,
            "app": app,
            "idle": sid in idle,
            # "" (never None) when the store has no record, so a JSON
            # consumer treats it as a plain string field -- the same
            # convention psmux.config_sessions uses for "resolved".
            "state": state or "",
        }
        if sid in cloud:
            row["node"] = "cloud"
            created = (
                fleet.read_cloud_created(sid, psmux_bin=binary) if binary else None
            )
            if created is not None:
                row["cloud_session"] = {"title": created[0], "id": created[1] or ""}
        rows.append(row)
    return rows


def _cloud_app_label(app: str, created: object = None) -> str:
    """How a live cloud pane's foreground reads in the session list.

    ``claude --cloud`` hands the work to the cloud and RETURNS, so a healthy
    pane sits at a bare shell -- and so does one the command never reached
    (``new-session`` made the pane, the first type failed). The foreground
    alone cannot tell the two apart, and no record says what was typed (the
    hand-off records hold a digest, not a send). What can is the pane's own
    text: a create that worked printed "Created cloud session: <title>"
    (``created``, the row's ``cloud_session``), so a shell under that line
    reads "cloud, created: <title> (<id>)". Without it a shell reads "start
    unconfirmed" -- neither "idle" (nothing is idle about it) nor healthy;
    the cloud session itself is only on claude.ai/code."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    if psmux_mod.is_idle_command(app):
        if isinstance(created, dict):
            title = _as_str(created.get("title")) or "(untitled)"
            sid = _as_str(created.get("id"))
            return f"cloud, created: {title}" + (f" ({sid})" if sid else "")
        return "cloud, start unconfirmed"
    return f"cloud ({app})" if app else "cloud"


def _print_session_row(idx: int, row: dict[str, object]) -> None:
    """One live-session line: pick index, socket id, foreground app, agent state."""
    from magent.cli.session_picker import (
        _status_label,  # sibling module: one label vocabulary for both surfaces
    )

    sid = _as_str(row.get("name"))
    idle = bool(row.get("idle"))
    if row.get("node") == "cloud":
        # A cloud pane is a viewer, never an idle agent: name it for what it is
        # and, at a bare shell, say what that reading cannot (see
        # `_cloud_app_label`).
        app = _cloud_app_label(_as_str(row.get("app")), row.get("cloud_session"))
        app_txt = style(app, fg="magenta", dim=True)
    else:
        app = "idle" if idle else (_as_str(row.get("app")) or "?")
        app_txt = (
            style(app, fg="yellow", bold=True)
            if idle
            else style(app, fg="cyan", dim=True)
        )
    extra = f"{' ' * max(2, 26 - len(sid))}{app_txt}"
    label = _status_label(_as_str(row.get("state")) or None)
    if label:
        extra += f"{' ' * max(2, 14 - len(app))}{label}"
    _menu_item(str(idx), sid, extra=extra)


def _cloud_down_line(entry: dict[str, object]) -> str:
    """The one line for a cloud pane `psmux_status` reports down: its reason
    when nothing would start it, else the fact that matters -- the pane being
    gone says nothing about the cloud session behind it."""
    sid = _as_str(entry.get("session")) or _as_str(entry.get("name"))
    reason = _as_str(entry.get("reason"))
    if reason:
        return f"{sid} (cloud pane) not running: {reason}"
    return (
        f"{sid} (cloud pane) not running here; its cloud session may still be "
        "running -- see claude.ai/code"
    )


def _shadowed_cloud(cfg: MagentConfig) -> list[dict[str, str]]:
    """The enabled cloud projects `up` will never start because another enabled
    project owns their session name -- ``[{session, path, why}]``, empty when
    none (the common case). `eligible_projects` keeps the first of a duplicate
    id and the create gate reads the first enabled project by name, so a
    ``[local, cloud]`` pair for one folder silently drops the cloud entry;
    this is where it is said out loud, with the fix."""
    from magent.launch import (  # heavy subsystem: in-body per policy
        shadowed_cloud_projects,
        twin_session_refusal,
    )

    return [
        {"session": sid, "path": proj.path, "why": twin_session_refusal(sid)}
        for proj, sid in shadowed_cloud_projects(cfg)
    ]


def _shadowed_local(cfg: MagentConfig) -> list[dict[str, str]]:
    """The mirror of ``_shadowed_cloud``: the enabled LOCAL projects `up` will
    never start because a cloud project owns their session name -- ``[{session,
    path, why}]``. In ``[cloud, local]`` the first-wins dedupe keeps the cloud
    row and drops the local one in silence; same fix text as the cloud half."""
    from magent.launch import (  # heavy subsystem: in-body per policy
        shadowed_local_projects,
        twin_session_refusal,
    )

    return [
        {"session": sid, "path": proj.path, "why": twin_session_refusal(sid)}
        for proj, sid in shadowed_local_projects(cfg)
    ]


def _echo_cloud_notes(cfg: MagentConfig, down: list[dict[str, object]]) -> None:
    """What `status` says about cloud panes beyond the session list. A cloud
    pane that is not there is not simply "down": its cloud session lives on
    (billed, listed only on claude.ai/code), and when nothing will start the
    pane the reason is the news -- one line per such entry. Then one line per
    project `up` will never start because the other half of a cloud/local pair
    for one folder won the name (``_shadowed_cloud``, ``_shadowed_local``)."""
    for entry in down:
        if entry.get("node") == "cloud":
            click.echo(f"  {style(_cloud_down_line(entry), dim=True)}")
    for kind, shadows in (
        ("cloud", _shadowed_cloud(cfg)),
        ("local", _shadowed_local(cfg)),
    ):
        for shadow in shadows:
            click.echo(
                f"  {style('!', fg='yellow')} {kind} project {shadow['path']} is "
                f"never started: {shadow['why']}"
            )


def _gather_status(cfg: MagentConfig) -> dict[str, str]:
    upload = _upload_state(cfg.settings.upload_port)
    return {
        "upload_server": upload,
        "listener": _listener_state(upload),
        "attention": _attention_state(),
        "node_sync": _node_sync_state(cfg),
    }


LINK_NOT_RUN = (
    "magent serve is up but is not running the link; see ~/.magent/logs/link.log"
)
LINK_LOCK_UNREADABLE = (
    "the link lock (~/.magent/link.lock) cannot be probed, so which serve runs "
    "the link is not known; see ~/.magent/logs/link.log"
)


class LinkReport(NamedTuple):
    """What status, doctor and `magent link --status` say about the link:
    the C8 words, facts about who runs it, and the warnings (each a WARN in
    doctor): a serve running it that reads another config file, a lock that
    cannot be probed."""

    status: LinkStatus
    notes: tuple[str, ...]
    warnings: tuple[str, ...]


def _same_file(a: str, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them does not exist (yet)
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(
            os.path.abspath(b)
        )


def _config_mismatch(owner: LinkServe, config_file: Path) -> str | None:
    """The line saying the serve running the link reads remote control from
    another file than ``config_file`` (the one this command resolved), or
    None. Serve resolves its own ``--config`` from its own directory, so the
    two can differ. A serve that recorded no config file found none when it
    took the link, and reads remote control as off while it finds none."""
    if not owner.held:
        return None
    if owner.config is None:
        if owner.pid is None:  # no record to compare with
            return None
        return (
            "remote control: the magent serve running the link found no config "
            "file when it started the link; remote control is off there until "
            "it finds one"
        )
    if _same_file(owner.config, config_file):
        return None
    return (
        f"remote control: the magent serve running the link reads "
        f"{owner.config}, not {config_file}"
    )


def _link_report(
    upload_on: Callable[[], bool], *, port: int | None, config_file: Path | None
) -> LinkReport:
    """The relay link (`magent link`, contract C8 words). Whether a serve
    runs it is the link lock's answer (``link.link_serve``): the serve that
    runs the link holds it, a serve that stands by does not.
    ``upload_on`` (the configured port's serve answers) is asked only when
    that matters: when the lock cannot be probed, to tell "no serve" from "a
    serve whose link thread is not running", and to say a serve stands by.
    Never part of the degraded verdict -- a link waiting to reconnect is not
    a dead daemon."""
    from magent import link  # in-body: link.py pulls in http.client and ssl

    probed: list[LinkServe] = []
    answers: list[bool] = []

    def serve_up() -> bool:
        if not answers:
            answers.append(upload_on())
        return answers[0]

    def serving() -> bool | str:
        owner = link.link_serve()
        probed.append(owner)
        if owner.held is None:
            return serve_up()
        if owner.held:
            return True
        return LINK_NOT_RUN if serve_up() else False

    status = link.describe_link(serving=serving)
    notes: list[str] = []
    warnings: list[str] = []
    owner = probed[0] if probed else None
    if owner is not None and owner.held is None:
        warnings.append(LINK_LOCK_UNREADABLE)
    if owner is not None and owner.held:
        if owner.port is not None and port is not None and owner.port != port:
            line = f"the magent serve on port {owner.port} runs the link"
            if serve_up():
                line += f"; the one on port {port} stands by"
            notes.append(line)
        mismatch = None if config_file is None else _config_mismatch(owner, config_file)
        if mismatch is not None:
            warnings.append(mismatch)
    return LinkReport(status, tuple(notes), tuple(warnings))


_LINK_TINT = {
    "online": "green",
    "connecting": "yellow",
    "offline": "yellow",
    "revoked": "red",
}


def _render_link(report: LinkReport) -> None:
    status = report.status
    tint = _LINK_TINT.get(status.state)
    label = (
        style(status.detail, fg=tint)
        if tint is not None
        else style(status.detail, dim=True)
    )
    click.echo(f"  {style('Link', bold=True)}             {label}")
    for line in (*report.notes, status.hint):
        if line:
            click.echo(f"  {style(line, dim=True)}")
    for warning in report.warnings:
        click.echo(f"  {style('!', fg='yellow')} {style(warning, fg='yellow')}")


# G-MERGE: a paused node sync degrades too (Q1 ruling on the round-2 report-back); keep it at the K/F merges
def _is_degraded(status: dict[str, str], *, sync_paused: bool = False) -> bool:
    """Exit 3's verdict. ``sync_paused`` is the node sync pulling nothing
    because the node map cannot be read (``_node_sync_pause``): not a
    ``status`` field, since it comes from the map read, not a daemon's
    liveness."""
    return (
        status["upload_server"] == "dead"
        or status["listener"] in ("stale", "dead")
        or status["attention"] in ("stale", "crashed")
        or status["node_sync"] == "stale"
        or sync_paused
    )


class StatusReport(NamedTuple):
    """What ``_render_status`` just printed, for a caller that acts on it.

    ``sessions`` are the live psmux rows in the exact on-screen order, so the
    interactive menu's pick numbers line up with the printed ones without
    re-probing psmux (and without the list drifting between paint and pick).
    """

    degraded: bool
    sessions: list[dict[str, object]]


def _node_token(cfg: MagentConfig) -> TokenHealth | None:
    """How the Claude token nodes sign in with stands -- None when no node is
    configured. Reads the file; never mints (status is not a person's
    approval)."""
    if not cfg.settings.nodes:
        return None
    from magent import node_auth

    return node_auth.token_health()


def _render_status(config_file: Path) -> StatusReport:
    """Prints the status report; reports whether any daemon is degraded
    (dead/stale) plus the live psmux sessions it listed, in display order.
    Never exits -- shared with the menu's _menu_status."""
    from magent import fleetview  # heavy subsystem: in-body per policy
    from magent.launch import psmux_status  # heavy subsystem: in-body per policy

    cfg = _load_config_or_exit(config_file)
    up, down, projects = psmux_status(cfg)
    rows = {
        _as_str(r.get("name")): r
        for r in _psmux_sessions(up, projects, fleetview.staleness_from_config(cfg))
    }
    listed: list[dict[str, object]] = []
    # Node sessions (PR-D): read from the sync daemon's last pull, never over
    # ssh -- a stale row is a node this PC has not heard from, not a dead one.
    # heavy subsystem: in-body per policy
    from magent import node_sync, nodes

    # G-MERGE: the map's error comes back for the pause line (round-2 ruling 3)
    map_errors: list[OSError | ValueError] = []
    node_rows = nodes.session_rows(
        cfg, now=time.time(), on_unreadable=map_errors.append
    )
    # The headline counts where the agents run, not only this PC's psmux
    # (psmux_status leaves node projects out). A stale row is neither: this
    # PC has not heard whether it runs.
    live_nodes = sum(1 for r in node_rows if r["state"] == "live")
    stopped = [
        *(_as_str(d.get("session")) or _as_str(d.get("name")) for d in down),
        *(str(r["name"]) for r in node_rows if r["state"] == "dead"),
    ]

    _banner()
    click.echo(
        f"  {style('Status', bold=True)}   "
        f"{style(str(len(up) + live_nodes), fg='green', bold=True)} running  {style('/', dim=True)}  "
        f"{style(str(len(stopped)), fg='yellow', bold=True)} stopped"
    )
    _divider()
    if up:
        order, buckets = _grouped(up)
        for g in order:
            click.echo(
                f"  {style(g, fg='green', bold=True)}  {style(f'({len(buckets[g])})', dim=True)}"
            )
            for sid in buckets[g]:
                row = rows.get(
                    sid, {"name": sid, "app": "", "idle": False, "state": ""}
                )
                listed.append(row)
                _print_session_row(len(listed), row)
    elif live_nodes:
        click.echo(
            f"  {style('No local sessions running; node sessions below.', dim=True)}"
        )
    else:
        click.echo(
            f"  {style('No sessions running.', dim=True)}  "
            f"{style('Bring some up from the menu or `magent up`.', dim=True)}"
        )
    if stopped:
        preview = ", ".join(stopped[:6]) + ("..." if len(stopped) > 6 else "")
        click.echo(
            f"\n  {style(str(len(stopped)), fg='yellow', bold=True)} not running  {style('(' + preview + ')', dim=True)}"
        )
    _echo_cloud_notes(cfg, down)
    status = _gather_status(cfg)
    # The daemon behind those rows: stale freezes every one of them, which is
    # why it degrades, as a paused sync does (_node_sync_state). Named
    # even with no rows -- a node-pinned IDE project has none, yet serve still
    # runs the daemon for it. A stopped one is named too (dim, not degraded):
    # the JSON says so, and every row will drift to stale until serve starts it.
    sync_stale = status["node_sync"] == "stale"
    sync_stopped = status["node_sync"] == "stopped"
    paused = _node_sync_pause(status["node_sync"], map_errors)
    # A daemon a `--config` bring-up started re-reads THAT file until it winds
    # down: named here, never a silent pin on a config this read is not.
    follows = node_sync.follows_other(config_file)
    if (
        node_rows
        or sync_stale
        or sync_stopped
        or paused is not None
        or follows is not None
    ):
        click.echo(f"\n  {style('Nodes', bold=True)}")
    tint = {"live": "green", "stale": "yellow", "dead": "red"}
    for node_row in node_rows:
        state = str(node_row["state"])
        # No node is "not placed" only when that is KNOWN (dead); a stale row
        # without one is an auto project behind an unreadable node map.
        unplaced = "(not placed)" if state == "dead" else "(node unknown)"
        node = f"@{node_row['node']}" if node_row["node"] else unplaced
        # The sid is the node map's, whatever the file holds: printable
        # ASCII only on this screen, as recall shows it.
        sid = node_sync.printable(str(node_row["session"]))
        click.echo(
            f"    {sid}  {style(node, fg='blue')}  {style(state, fg=tint[state])}"
        )
    if paused is not None:
        # Degraded (exit 3), like a stale daemon: every row above is frozen
        # until a human repairs the map.
        what, repair = _node_sync_pause_lines(paused)
        click.echo(
            f"  {style(NODE_SYNC_PAUSED, fg='yellow', bold=True)}  {style(what, dim=True)}"
        )
        click.echo(f"  {style('Repair:', dim=True)} {style(repair, bold=True)}")
    if sync_stale:
        click.echo(
            f"  {style('node sync daemon stale  (heartbeat expired)', fg='red', bold=True)}"
        )
        click.echo(
            f"  {style('Repair:', dim=True)} {style(NODE_SYNC_REPAIR_HINT, bold=True)}"
        )
    if sync_stopped:
        click.echo(f"  {style(NODE_SYNC_STOPPED_LINE, dim=True)}")
    if follows is not None:
        click.echo(
            f"  {style('node sync follows', fg='yellow')} {follows}  "
            + style(
                "(another config; it stops once idle or once that file is gone)",
                dim=True,
            )
        )
    token = _node_token(cfg)
    if token is not None and token.warning is not None:
        # Advice, not the degraded verdict: nothing is down yet, and the
        # renewal is one browser Approve the next node command offers.
        click.echo(f"  {style('!', fg='yellow')} {style(token.warning, fg='yellow')}")
    _divider()

    upload_labels = {
        "on": style(f"ON  port {cfg.settings.upload_port}", fg="green", bold=True),
        "dead": style(
            f"DEAD  port {cfg.settings.upload_port} (not responding)",
            fg="red",
            bold=True,
        ),
        "off": style("off", dim=True),
    }
    click.echo(
        f"  {style('Upload server', bold=True)}   {upload_labels[status['upload_server']]}"
    )
    if (
        status["upload_server"] == "dead"
        and status["attention"] in ("off", "off-since-restart")
        and cfg.settings.upload_server
        and _upload_supervised()
    ):
        # Same doctrine as the listener's Repair line: a red line the user
        # cannot act on is half an answer. The attention daemon is what watches
        # the upload server -- with it off, nothing will bring this one back.
        # Suggested only when it WOULD supervise: offering the daemon to
        # somebody who set MAGENT_UPLOAD_SUPERVISOR=0, or whose config has no
        # upload server at all, would be advice that does nothing.
        click.echo(
            f"  {style('Repair:', dim=True)} {style(UPLOAD_WATCHDOG_HINT, bold=True)}"
        )

    listener_labels = {
        "on": style("ON", fg="green", bold=True),
        "stale": style("STALE  (heartbeat expired)", fg="red", bold=True),
        "dead": style(
            "DEAD  (upload server is up but no listener — Alt+V does nothing)",
            fg="red",
            bold=True,
        ),
        # Two ways to be off, and they have different truths behind them:
        # normally the upload server would start one, but not if the user took
        # ownership with MAGENT_HOTKEY_SUPERVISOR=0.
        "off": style(
            "off  (starts with the upload server)"
            if _supervised()
            else "off  (supervision disabled by MAGENT_HOTKEY_SUPERVISOR)",
            dim=True,
        ),
    }
    click.echo(
        f"  {style('Alt+V listener', bold=True)}   {listener_labels[status['listener']]}"
    )
    if status["listener"] in ("dead", "stale"):
        # A red line the user cannot act on is only half an answer. The repair
        # is non-destructive either way, and mostly automatic: the upload
        # server supervises the listener and replaces a dead or wedged one
        # itself, so this line says when to expect it and what to do if not.
        click.echo(
            f"  {style('Repair:', dim=True)} {style(LISTENER_REPAIR_HINT, bold=True)}"
        )

    # A serving upload server that is allowed to supervise brings the daemon
    # back on its own within its interval -- after a restart and after a crash
    # alike -- and telling the user to do that by hand would be busywork.
    revived = status["upload_server"] == "on" and _attention_supervised()
    attention_labels = {
        "on": style("ON", fg="green", bold=True),
        "stale": style("STALE  (heartbeat expired)", fg="red", bold=True),
        "crashed": style(
            "CRASHED  (daemon died — see logs"
            + ("; the upload server restarts it)" if revived else ")"),
            fg="red",
            bold=True,
        ),
        # Not red and not degraded: a restart is not a failure.
        "off-since-restart": style(
            "not running since the last restart  "
            + (
                "(the upload server restarts it)"
                if revived
                else "(start with `magent attention -d`)"
            ),
            fg="yellow",
        ),
        "off": style("off  (start with `magent attention -d`)", dim=True),
    }
    click.echo(
        f"  {style('Attention', bold=True)}        {attention_labels[status['attention']]}"
    )

    _render_link(
        _link_report(
            lambda: status["upload_server"] == "on",
            port=cfg.settings.upload_port,
            config_file=config_file,
        )
    )

    _agents_attention_rollup(cfg)

    # stderr, and deliberately NOT part of the degraded verdict: these servers
    # are nothing this magent started or can stop, so they must not change the
    # 0/1/3 exit contract -- but they ARE the reason a name refuses to come up,
    # and this is the surface the user is already looking at when that happens.
    session0 = session0_server_pids()
    if session0:
        click.echo(
            f"  {style('!', fg='yellow')} {session0_message(len(session0))}",
            err=True,
        )
    stranded = session0_daemons()
    if stranded:
        click.echo(
            f"  {style('!', fg='yellow')} {session0_daemons_message(stranded)}",
            err=True,
        )

    return StatusReport(_is_degraded(status, sync_paused=paused is not None), listed)


def _status_payload(cfg: MagentConfig) -> tuple[dict[str, object], bool]:
    """The ``status --json`` payload without its ``ok`` key, and whether it
    is degraded (exit 3). Shared by ``status --json``, ``status --v1`` and
    serve's ``GET /api/v1/status`` (handed down as ``status_provider``)."""
    from magent import fleetview  # heavy subsystem: in-body per policy
    from magent.launch import psmux_status  # heavy subsystem: in-body per policy

    status = _gather_status(cfg)
    payload: dict[str, object] = dict(status)
    payload["agents"] = _agents_snapshot(cfg)
    # Additive (P3-04): a new key alongside the existing envelope, never a
    # change to its shape or to the 0/1/3 exit contract -- a dead psmux
    # session is a "not running" row, not a degraded daemon.
    up, _down, projects = psmux_status(cfg)
    payload["psmux_sessions"] = _psmux_sessions(
        up, projects, fleetview.staleness_from_config(cfg)
    )
    # Additive too, and present only when there is one: a cloud project
    # `up` will never start because another project owns its session name.
    shadowed = _shadowed_cloud(cfg)
    if shadowed:
        payload["shadowed_cloud"] = shadowed
    # ...and its mirror: a local project a cloud one's name shadows.
    shadowed_here = _shadowed_local(cfg)
    if shadowed_here:
        payload["shadowed_local"] = shadowed_here
    # Additive too, and for the same reason the human line is on stderr and
    # not in the verdict: a count of psmux servers stranded in logon
    # Session 0 is a fact about the machine, not about magent's daemons, so
    # it changes neither the envelope's shape nor the exit contract.
    payload["psmux_session0"] = len(session0_server_pids())
    # Additive, like psmux_sessions: a dead or stale node session is a row
    # state, never a degraded daemon; only the sync daemon can degrade
    # (exit 3): its own `node_sync` field, or `node_sync_paused` below.
    from magent import nodes  # heavy subsystem: in-body per policy

    map_errors: list[OSError | ValueError] = []
    payload["node_sessions"] = nodes.session_rows(
        cfg, now=time.time(), on_unreadable=map_errors.append
    )
    # Additive too: a paused sync says why (round-2 ruling 3), and is
    # degraded like a stale daemon (Q1): every row is frozen until the
    # map is repaired.
    paused = _node_sync_pause(status["node_sync"], map_errors)
    payload["node_sync_paused"] = _node_sync_pause_json(paused)
    # Additive, as psmux_session0 is: never the verdict, never the exit code.
    payload["daemons_session0"] = len(session0_daemons())
    # Additive: the token nodes sign in with, null when no node is
    # configured (nobody's business then). Never part of the verdict.
    token = _node_token(cfg)
    payload["claude_token"] = None if token is None else token.state
    # Additive: the relay link's state (C8), never part of the verdict.
    payload["link"] = _link_report(
        lambda: status["upload_server"] == "on",
        port=cfg.settings.upload_port,
        config_file=None,
    ).status.as_json()
    return payload, _is_degraded(status, sync_paused=paused is not None)


def _status_v1(config_file: Path) -> NoReturn:
    """``status --v1``: the ``/api/v1/status`` envelope, same exit codes.

    A missing or broken config is the same ``unavailable`` envelope (same
    ``config:`` text) ``GET /api/v1/status`` answers, with ``status``'s
    legacy exit 1 rather than the fleet shells' 3."""
    from magent import wire
    from magent.config import load_config

    try:
        cfg = load_config(str(config_file))
    except (ValueError, OSError) as e:
        click.echo(json.dumps(wire.error("unavailable", f"config: {e}")))
        sys.exit(1)
    payload, degraded = _status_payload(cfg)
    click.echo(json.dumps(wire.ok(payload)))
    sys.exit(3 if degraded else 0)


@main.command("status")
@click.option("--json", "as_json", is_flag=True, help="Print daemon status as JSON")
@click.option(
    "--v1",
    "v1",
    is_flag=True,
    help=(
        "Print the /api/v1/status envelope ({ok, data}); --json keeps its shape "
        "until 4.0. An unreadable config is an unavailable envelope, exit 1."
    ),
)
@click.pass_context
def status_cmd(ctx: click.Context, as_json: bool, v1: bool) -> None:
    """Show which psmux sessions and services are currently running."""
    config_file = find_config(ctx.obj.get("config_path"))
    if v1:
        _status_v1(config_file)
    if not config_file.exists():
        if as_json:
            # P3-04: one error envelope shape across every CLI JSON surface.
            click.echo(json.dumps({"ok": False, "error": "No config found."}))
        else:
            click.echo("No config found. Run magent first.", err=True)
        sys.exit(1)

    if as_json:
        cfg = _load_config_or_exit(config_file, as_json=True)
        payload, degraded = _status_payload(cfg)
        # P3-04: `ok: true` is the success discriminator (only errors carry
        # ok: false); degraded is still signalled by the state fields + exit 3.
        click.echo(json.dumps({"ok": True, **payload}))
        sys.exit(3 if degraded else 0)

    if _render_status(config_file).degraded:
        sys.exit(3)


def _down_host(explicit: str | None, local_targets: list[str]) -> str | None:
    """Which machine this `down` should act on -- None meaning "this one".

    An explicit ``--host`` always wins. Otherwise the auto rule: when nothing
    local matched AND this machine has attached to a host before, act there.
    That is the reported bug -- on the attach CLIENT there are no local psmux
    sessions, so `magent down --all` stopped the local Alt+V listener and
    nothing else, while `attach`'s own goodbye line advertises that exact
    command for stopping the sessions it just opened. On the host itself local
    sessions match, so the auto path never fires there.

    ``local_targets`` counts the node sessions this PC's map placed. A map
    that could not be read cannot say whether there are any, so ``down_cmd``
    holds back the auto answer it gets here and acts locally (never an
    explicit ``--host``).
    """
    if explicit:
        return explicit
    if local_targets:
        return None
    from magent.cli.attach import (
        _read_last_host,  # sibling module: one last-attach-host store
    )

    return _read_last_host()


def _cloud_panes(config_file: Path, up: list[dict[str, object]]) -> set[str]:
    """The session ids a shutdown may be stopping cloud panes under: the config's
    cloud ids (first project per name decides, as everywhere -- a ``[local,
    cloud]`` pair's pane is a local agent's) plus every live entry
    `psmux_status` marked ``node: "cloud"`` (a local twin that a group filter
    left standing on a live cloud pane's name)."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    return psmux_mod.cloud_pane_ids(psmux_mod.config_sessions(str(config_file))) | {
        psmux_mod.socket_id(u) for u in up if u.get("node") == "cloud"
    }


def _report_shutdown(
    stopped: Sequence[str],
    still: Sequence[str],
    node_stopped: Sequence[str] = (),
    node_still: Sequence[str] = (),
    cloud: Collection[str] = (),
) -> None:
    """Say what was PROVED stopped, and say the survivors loudly.

    The old line was ``Stopped {len(targets)} session(s)`` off the list the
    command had *tried* -- printed verbatim on a machine where 11 of the 46 it
    claimed were still alive and attachable. A shutdown report that cannot be
    wrong about the world is not a report.

    ``node_stopped``/``node_still`` are a node project's other half (PR-D):
    its session ON THE NODE, beside the local one the same id may have left
    here (D9, in ``stopped``/``still``). Two sessions, one name, one report:
    a name is claimed stopped only when neither half kept it running, and
    "nothing to stop" is said only when neither half found anything.

    ``cloud`` is the session ids that are cloud panes. Stopping one closes the
    local VIEW only: the cloud session it started keeps running (and billing)
    and the CLI can neither list nor stop it, so each one stopped here says so
    and where to look. A cloud pane that survived claims nothing.
    """
    survivors = {*still, *node_still}
    claimed = [
        s for s in dict.fromkeys([*stopped, *node_stopped]) if s not in survivors
    ]
    if claimed:
        click.echo(
            f"  {style('+', fg='green')} Stopped {style(str(len(claimed)), fg='green', bold=True)}"
            f" session(s): {style(', '.join(claimed), dim=True)}"
        )
        for sid in (s for s in claimed if s in cloud):
            click.echo(
                f"  {style('!', fg='yellow')} {sid} was a cloud pane: only its "
                "local view stopped -- the cloud session keeps running; manage it "
                "at claude.ai/code"
            )
    elif not survivors:
        click.echo(f"  {style('-', dim=True)} No running sessions to stop.")
    if still:
        click.echo(
            f"  {style('x', fg='red')} {style(str(len(still)), fg='red', bold=True)}"
            f" session(s) would NOT stop: {style(', '.join(still), fg='red')}"
            f" {style('(two kill attempts each -- see ~/.magent/logs/launch.log)', dim=True)}"
        )
    if node_still:
        click.echo(
            f"  {style('x', fg='red')} {style(str(len(node_still)), fg='red', bold=True)}"
            f" session(s) would NOT stop: {style(', '.join(node_still), fg='red')}"
            f" {style('(not confirmed on its node -- see ~/.magent/logs/nodes.log)', dim=True)}"
        )


def _select_targets(pool: list[str], names: tuple[str, ...]) -> list[str]:
    """``names`` filtered out of ``pool`` (case-insensitively), or all of it."""
    if not names:
        return list(pool)
    wanted = {n.lower() for n in names}
    return [n for n in pool if n.lower() in wanted]


def _node_orphan_targets(
    cfg: MagentConfig, group: str | None, names: tuple[str, ...]
) -> list[str]:
    """The in-scope node projects' session ids, for a LOCAL `down` to kill.

    A node project runs on its node, so ``psmux_status`` never lists it. But a
    project that ran HERE before it gained a ``node`` left its local psmux
    session behind, and no other surface can reach that session any more.
    ``nodes.node_sid`` is the derivation ``eligible_projects`` uses, so the id
    cannot drift; ``config.py`` refuses a local project sharing it, so this
    never kills a local project's session. A socket with no server is a no-op
    kill and the re-probe claims nothing for it.
    """
    from magent import nodes  # leaf, in-body: keeps `magent --help` off its imports

    return _select_targets(
        [nodes.node_sid(p) for p in nodes.node_projects(cfg, group)], names
    )


def _placed_here(
    cfg: MagentConfig, node_targets: list[str]
) -> tuple[list[str], OSError | ValueError | None]:
    """The node targets this PC's node map says it placed, and -- when the map
    could not be read -- what refused it. Like a live local
    session, placed targets are work only a LOCAL `down` can reach, so they
    keep the shutdown off the remembered attach host. A node project that is
    merely CONFIGURED does not: an attach client sharing the host's config
    would otherwise never forward `down --all` to the host again.

    ``nodes.placement_of`` is the lookup ``stop_node_sessions`` kills by, so
    "placed here" and "killed there" name the same sessions. The map is read
    STRICTLY: read as "nothing placed", a busy or torn map forwarded `down` to
    the attach host -- stopping the host's fleet while a node session this PC
    placed kept running. ``down_cmd`` keeps an unreadable map's shutdown here.
    """
    if not node_targets:
        return [], None
    from magent import nodes  # leaf, in-body: keeps `magent --help` off its imports

    try:
        entries = nodes.load_node_map_strict()
    except (OSError, ValueError) as exc:
        # The screen gets the class (``_echo_map_unread_hint``); the whole
        # error goes to nodes.log HERE, as the node half's own read may find
        # the map whole again a moment later and log nothing.
        get_logger("nodes").warning(
            "down: node map unreadable, placement here unknown: %s", exc
        )
        return [], exc
    return [
        nodes.node_sid(p)
        for p in nodes.node_projects(cfg)
        if nodes.node_sid(p) in node_targets and nodes.placement_of(p, entries)
    ], None


def _echo_map_unread_hint(last: str, exc: OSError | ValueError) -> None:
    """One line when an unreadable node map is the only reason `down` stayed
    here: it may have placed node sessions that only a local `down` reaches,
    so the remembered attach host was not acted on. Names the map's failure
    by class only and the command that does reach the host."""
    from magent import nodes  # leaf, in-body: keeps `magent --help` off its imports

    click.echo(
        f"  {style('!', fg='yellow')} "
        f"Acted here, not on {last}: {nodes.map_unread_text(exc)}."
        f" For the sessions on {last}: magent down --host {last}"
    )


def _echo_attach_host_hint(live: list[str], placed: list[str]) -> None:
    """One dim line when node sessions THIS PC placed are the only reason
    `down` stayed local: without them it would have acted on the remembered
    attach host, so name the command that still does. Called on the local
    branch only (an explicit ``--host`` never gets here); ``not placed`` just
    spares a second read of the last-host store that already said None."""
    if live or not placed:
        return
    from magent.cli.attach import (
        _read_last_host,  # sibling module: one last-attach-host store
    )

    last = _read_last_host()
    if last:
        click.echo(
            f"  {style('-', dim=True)} "
            + style(
                # Never "Stopped": this line follows the report whatever it
                # said, survivors and "nothing to stop" included.
                f"Acted here, not on {last} (this PC placed node sessions)."
                f" For the sessions on {last}: magent down --host {last}",
                dim=True,
            )
        )


@main.command("down")
@click.argument("names", nargs=-1)
@click.option("-g", "--group", default=None, help="Only sessions in this group")
@click.option(
    "--all",
    "do_all",
    is_flag=True,
    help="Stop EVERY psmux session (killing the agent running in each), plus"
    " the upload server and the Alt+V listener",
)
@click.option("--server", "stop_srv", is_flag=True, help="Also stop the upload server")
@click.option(
    "--host",
    default=None,
    help="Stop the sessions on this SSH target instead of locally (default: the"
    " host you last attached to, when nothing matches on this machine)",
)
@click.pass_context
def down_cmd(
    ctx: click.Context,
    names: tuple[str, ...],
    group: str | None,
    do_all: bool,
    stop_srv: bool,
    host: str | None,
) -> None:
    """Shut down psmux sessions (and optionally the upload server).

    Stops every configured session in scope -- not just the ones a liveness
    probe happens to see -- then re-probes and reports only what it PROVED
    stopped, naming any survivor.
    """
    config_file = find_config(ctx.obj.get("config_path"))
    cfg = _load_config_or_exit(config_file)

    from magent.launch import (  # heavy subsystem: in-body per policy
        psmux_status,
        stop_node_sessions,
        stop_psmux,
    )

    up, _, projects = psmux_status(cfg, group=group)
    # Two lists, on purpose. Kill keys off the psmux socket id (P3-01); `status`
    # shows the same ids.
    #
    # `targets` (what gets killed) is CONFIGURED, not live: `--all` promises to
    # stop every psmux session and used to deliver "stop whatever one un-retried
    # has-session fan-out called up", so a session the probe missed was neither
    # stopped nor mentioned -- the reported "these stay always" survivors.
    # kill-server against a socket with no server is a harmless no-op, so
    # over-targeting costs nothing and under-targeting costs the whole feature.
    #
    # `live` (what decides local-vs-remote) stays live: on an attach CLIENT
    # nothing is RUNNING locally, and that -- not "config lists no projects" --
    # is what makes `down --all` act on the remembered host.
    live = _select_targets(
        [_as_str(u.get("session")) or _as_str(u.get("name")) for u in up], names
    )
    targets = _select_targets(
        [_as_str(p.get("session")) or _as_str(p.get("name")) for p in projects], names
    )
    # Only a LOCAL down reaches them: the remote branch forwards the command,
    # and the host runs this same rule against its own config. The `not in`
    # is belt-and-braces: load_config refuses a node sid shared with a local one.
    node_targets = _node_orphan_targets(cfg, group, names)
    targets += [s for s in node_targets if s not in targets]

    placed, map_unread = _placed_here(cfg, node_targets)
    remote = _down_host(host, [*live, *placed])
    # The auto host a forward was held back from, and what refused the map.
    held_back: tuple[str, OSError | ValueError] | None = None
    if remote and not host and map_unread is not None:
        # The auto rule forwards only when nothing here needs a local `down`.
        # An unreadable map cannot say that: act here, where a node session
        # this PC placed is reachable, and name the host's command instead.
        held_back, remote = (remote, map_unread), None
    remote_rc = 0
    # heavy subsystem: in-body per policy
    from magent import nodes
    from magent.cli.node_cmd import DownSyncStop

    # From the first node sync stop to the last, serve's supervisor lock is
    # held (the ExitStack), so serve cannot restart the daemon in between.
    with contextlib.ExitStack() as sync_hold:
        # A config with no node projects never had a daemon to mention --
        # unless one is running, which is always said.
        sync = (
            DownSyncStop(sync_hold, say_absent=bool(nodes.node_projects(cfg)))
            if do_all
            else None
        )
        if remote:
            from magent.cli.attach import (
                _remote_down,  # sibling module: every SSH invocation lives in attach
            )

            remote_rc = _remote_down(remote, names, group, do_all, stop_srv)
        elif targets:
            # A node target is two sessions under one name (PR-D): the local one
            # it may have left here, which `stop_psmux` kills with the rest of
            # `targets`, and the one on its node, which only `stop_node_sessions`
            # dials. Each has exactly one killer; the report folds both halves.
            stopped, still = stop_psmux(targets)
            node_stopped: list[str] = []
            node_still: list[str] = []
            if node_targets:
                if sync is not None:
                    # Before the pulls: a sync tick mid-pull holds
                    # node-pull-<nick>, which down's own final pull would wait
                    # out. Killing the daemon mid-tick is safe -- the OS drops
                    # its locks, and marks and pulled files are replaced
                    # atomically. `down --all` only: a partial down leaves the
                    # daemon to the nodes it still serves.
                    sync.before_pulls()
                node_stopped, node_still = stop_node_sessions(cfg, node_targets)
            _report_shutdown(
                stopped,
                still,
                node_stopped,
                node_still,
                cloud=_cloud_panes(config_file, up),
            )
            if held_back is not None:
                _echo_map_unread_hint(*held_back)
            else:
                _echo_attach_host_hint(live, placed)
        else:
            click.echo(f"  {style('-', dim=True)} No matching sessions in config.")

        # Each supervisor is stopped before what it supervises, or it undoes the
        # stop behind our back: `attention -d` revives serve, and serve revives
        # the listener. (serve also revives the daemon, but only while its
        # heartbeat lingers, and stop_daemon withdraws that before the kill.)
        if do_all:
            from magent.cli.attention_cmd import stop_daemon

            if stop_daemon():
                click.echo(f"  {style('+', fg='green')} Stopped the attention daemon.")
            else:
                click.echo(
                    f"  {style('-', dim=True)} Attention daemon was not running."
                )

        if do_all or stop_srv:
            from magent.upload_server import (
                stop_server,  # heavy subsystem: in-body per policy
            )

            if stop_server(cfg.settings.upload_port):
                click.echo(
                    f"  {style('+', fg='green')} Stopped upload server on port {cfg.settings.upload_port}."
                )
            else:
                click.echo(
                    f"  {style('-', dim=True)} Upload server not running, or could not be stopped (see logs)."
                )

        from magent.platform import get_platform  # heavy subsystem: in-body per policy

        if do_all and get_platform().supports_hotkey():
            from magent.hotkey import (
                stop_listener,  # ImportError off-Windows (hotkey.py guards); must stay lazy
            )

            if stop_listener():
                click.echo(f"  {style('+', fg='green')} Stopped the Alt+V listener.")
            else:
                click.echo(f"  {style('-', dim=True)} Alt+V listener was not running.")

        if sync is not None:
            # Again, now that serve (whose supervisor restarts the daemon) and
            # attention -d (whose watchdog restarts serve) are down.
            sync.at_end()

    # Last, so the local daemons still stop when the host is unreachable -- but
    # never zero: a failed remote shutdown that exits 0 is the silent no-op this
    # whole path exists to remove.
    if remote_rc:
        sys.exit(remote_rc)


def _open_session(sid: str) -> None:
    """Attach this terminal to a live session -- the picker's own attach path
    (retry + surfaced failure + terminal reset), not a second copy of it."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy
    from magent.cli.session_picker import _attach_session, _reset_terminal

    binary = psmux_mod.find_psmux()
    if not binary:
        click.echo(
            f"  {style('x', fg='red')} psmux not found on PATH. Install: choco install psmux"
        )
        return
    _attach_session(binary, sid, _reset_terminal)


def _revive_session(config_file: Path, sid: str) -> None:
    """Re-launch the agent in a live session whose pane fell back to a shell.
    The one caller that resumes a session the idle reaper parked: a human
    asked for this pane back."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    cfg = _load_config_or_exit(config_file)
    why: dict[str, str] = {}
    if psmux_mod.revive_sessions(cfg, only=[sid], resume_parked=True, vetoed=why):
        click.echo(f"  {style('+', fg='green')} Revived {style(sid, bold=True)}.")
    else:
        reason = why.get(sid, "no reason was reported")
        click.echo(f"  {style('-', dim=True)} Did not revive {sid}: {reason}.")


def _session_actions(config_file: Path, sessions: list[dict[str, object]]) -> None:
    """Act on one of the psmux sessions `_render_status` just listed.

    Its own prompt rather than more branches inside `_menu_status`: the menu
    handlers in this module stay thin shells and the complexity ceilings in
    pyproject.toml ratchet DOWN only. Indices are the printed ones, so what
    you see is what you act on.
    """
    click.echo(
        f"  {style('Session', bold=True)}   "
        f"{style('1-' + str(len(sessions)), fg='cyan', bold=True)}=attach   "
        f"{style('r<n>', fg='cyan', bold=True)}=revive a stopped agent   "
        f"{style('q', fg='cyan', bold=True)}=back"
    )
    choice = (
        click.prompt(
            f"  {style('>', fg='cyan', bold=True)}",
            default="q",
            show_default=False,
            prompt_suffix=" ",
        )
        .strip()
        .lower()
    )
    if choice in ("", "q", "n", "no", "back"):
        return
    revive = choice.startswith("r")
    digits = choice[1:].strip() if revive else choice
    if not digits.isdigit() or not 1 <= int(digits) <= len(sessions):
        click.echo(f"  {style('x', fg='red')} Invalid choice.")
        return
    sid = _as_str(sessions[int(digits) - 1].get("name"))
    if not revive:
        _open_session(sid)
        return
    _revive_session(config_file, sid)
    click.pause(info=f"  {style('press any key to return', dim=True)}")


def _menu_status(config_file: Path) -> None:
    report = _render_status(config_file)
    click.echo()
    if report.sessions:
        _session_actions(config_file, report.sessions)
        return
    click.pause(info=f"  {style('press any key to return', dim=True)}")


def _menu_up(config_file: Path) -> None:
    from magent.launch import (  # heavy subsystem: in-body per policy
        SESSION0_UP_TIMEOUT_S,
        bring_up_psmux,
        cloud_session_trust_notes,
        handoff_argv,
        psmux_status,
        relay_handoff,
        report_bring_up_casualties,
        report_cloud_trust_notes,
        session0_gate,
    )

    cfg = _load_config_or_exit(config_file)
    up, down, projects = psmux_status(cfg)
    _banner()
    click.echo(
        f"  {style('Bring up sessions in background', bold=True)}  {style('(no windows)', dim=True)}"
    )
    _divider()
    if not projects:
        click.echo(f"  {style('!', fg='yellow')} No psmux-eligible projects in config.")
    elif not down:
        click.echo(
            f"  {style('+', fg='green')} All {len(up)} session(s) already running."
        )
    else:
        _dn_order, dn_buckets = _grouped(down)
        pickable = _print_session_overview("this machine", up, down)
        opts = [f"{style('a', fg='cyan', bold=True)}=all {len(down)}"]
        if pickable:
            opts.append(
                f"{style('1-' + str(len(pickable)), fg='cyan', bold=True)}=one group"
            )
        opts.append(f"{style('n', fg='cyan', bold=True)}=cancel")
        click.echo(f"  {style('Bring up', bold=True)}   " + "   ".join(opts))
        choice = (
            click.prompt(
                f"  {style('>', fg='cyan', bold=True)}",
                default="a",
                show_default=False,
                prompt_suffix=" ",
            )
            .strip()
            .lower()
        )
        if choice in ("n", "no", "cancel", "q"):
            return
        group_sel: str | None = None
        if choice in ("a", "all", "y", ""):
            only = [_as_str(d.get("session")) or _as_str(d.get("name")) for d in down]
        elif choice.isdigit() and 1 <= int(choice) <= len(pickable):
            group_sel = pickable[int(choice) - 1]
            only = dn_buckets[group_sel]
        else:
            group_sel = next((g for g in pickable if g.lower() == choice), None)
            if not group_sel:
                click.echo(f"  {style('?', fg='yellow')} cancelled.")
                return
            only = dn_buckets[group_sel]
        # The choice above is a group or "everything that is down", both of
        # which `magent up` says natively -- so in Session 0 the menu hands THAT
        # to the desktop (the hand-off `up` itself makes) instead of tripping
        # the psmux choke point's refusal on every session.
        from magent.platform import get_platform  # heavy subsystem: in-body per policy

        plat = get_platform()
        disposition = session0_gate(plat)
        if disposition != "run":
            if disposition == "handoff":
                relay_handoff(
                    plat,
                    handoff_argv(
                        str(config_file),
                        "up",
                        *(["-g", group_sel] if group_sel else []),
                    ),
                    timeout_s=SESSION0_UP_TIMEOUT_S,
                )
            click.echo()
            click.pause(info=f"  {style('press any key to return', dim=True)}")
            return
        created, failed = bring_up_psmux(cfg, only=only)
        click.echo(
            f"  {style('+', fg='green')} Brought up {style(str(len(created)), fg='green', bold=True)} "
            f"session(s) headlessly {style('(switch with the session switcher)', dim=True)}."
        )
        report_cloud_trust_notes(cloud_session_trust_notes(cfg, created))
        # The casualties `launch_verified` already logged, said out loud. This
        # menu used to report every attempted session as brought up, so a wave
        # that half-failed looked identical to one that worked. A Session-0 launch
        # was handed off (or refused) above, so what reaches here ran on a
        # desktop (or under `allow`) and the note names any other cause.
        report_bring_up_casualties(failed)
        if cfg.settings.upload_server:
            _maybe_start_upload_server(cfg.settings.upload_port, str(config_file))
    click.echo()
    click.pause(info=f"  {style('press any key to return', dim=True)}")


def _menu_down(config_file: Path) -> None:
    from magent.launch import (  # heavy subsystem: in-body per policy
        psmux_status,
        stop_psmux,
    )

    cfg = _load_config_or_exit(config_file)
    up, _, _ = psmux_status(cfg)
    _banner()
    click.echo(f"  {style('Shut down sessions', bold=True)}")
    _divider()
    if not up:
        click.echo(f"  {style('-', dim=True)} Nothing is running.")
    else:
        order, buckets = _grouped(up)
        # Said BEFORE the confirm, not only after it: stopping a cloud pane
        # closes the local view and nothing else (see `_report_shutdown`).
        cloud = _cloud_panes(config_file, up)
        cloud_notes = dict.fromkeys(
            cloud, "cloud pane: its cloud session keeps running"
        )
        for g in order:
            click.echo(
                f"  {style(g, fg='green', bold=True)}  {style(f'({len(buckets[g])})', dim=True)}"
            )
            _print_names(buckets[g], reasons=cloud_notes)
        pickable = [g for g in order if g != "(no group)"]
        srv_on = _probe_port(cfg.settings.upload_port)
        click.echo()
        opts = [f"{style('a', fg='cyan', bold=True)}=all {len(up)}"]
        if pickable:
            opts.append(
                f"{style('1-' + str(len(pickable)), fg='cyan', bold=True)}=one group"
            )
        if srv_on:
            opts.append(f"{style('x', fg='cyan', bold=True)}=all + server")
        opts.append(f"{style('n', fg='cyan', bold=True)}=cancel")
        click.echo(f"  {style('Shut down', bold=True)}   " + "   ".join(opts))
        choice = (
            click.prompt(
                f"  {style('>', fg='cyan', bold=True)}",
                default="n",
                show_default=False,
                prompt_suffix=" ",
            )
            .strip()
            .lower()
        )
        also_server = False
        if choice in ("n", "no", "cancel", "q", ""):
            return
        if choice in ("a", "all", "y"):
            targets = [_as_str(u.get("session")) or _as_str(u.get("name")) for u in up]
        elif choice == "x":
            targets = [_as_str(u.get("session")) or _as_str(u.get("name")) for u in up]
            also_server = True
        elif choice.isdigit() and 1 <= int(choice) <= len(pickable):
            targets = buckets[pickable[int(choice) - 1]]
        else:
            sel = next((g for g in pickable if g.lower() == choice), None)
            if not sel:
                click.echo(f"  {style('?', fg='yellow')} cancelled.")
                return
            targets = buckets[sel]
        # Same verified report the `down` command gives: the menu used to
        # print the length of the list it had tried, which is the half of
        # NF-S3-001 that survived pass-2 (the server line was fixed then).
        _report_shutdown(*stop_psmux(targets), cloud=cloud)
        if also_server:
            from magent.upload_server import (
                stop_server,  # heavy subsystem: in-body per policy
            )

            if stop_server(cfg.settings.upload_port):
                click.echo(
                    f"  {style('+', fg='green')} Stopped upload server on port {cfg.settings.upload_port}."
                )
            else:
                click.echo(
                    f"  {style('-', dim=True)} Upload server not running, or could not be stopped (see logs)."
                )
    click.echo()
    click.pause(info=f"  {style('press any key to return', dim=True)}")
