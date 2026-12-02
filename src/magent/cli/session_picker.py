"""The psmux session picker: live-session listing (`sessions_cmd`) and the
looping attach-and-return picker (`_run_sessions_picker`). Named
session_picker (not "sessions") to avoid confusion with magent.sessions.

Liveness is NOT decided here: the sweep is `psmux.live_sessions`, the one
enumeration `status`/`down`/the upload server also use. This module used to
carry the product's only retrying probe, which made the picker the one surface
that could see a flapping session -- and `magent down` the one that skipped it.
Per-session cwds still come from config rather than a psmux probe per paint,
direct-name attach resolves from config (no sweep dependency), and a failed
attach is surfaced + retried instead of being wiped by the redraw.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click

if TYPE_CHECKING:
    from collections.abc import Callable

    from magent.chat_search import ChatSearch
    from magent.nodes import Node

from magent.cli import picker
from magent.cli.app import main
from magent.cli.background import _running_upload_port, _tailnet_host
from magent.cli.config_io import _load_config_or_exit
from magent.cli.ui import _banner, _divider
from magent.paths import find_config
from magent.psmux import attach_argv
from magent.style import style

# The one answer that is a command rather than a search here, so a session
# literally named `queue` can never shadow "go back".
_PICKER_COMMANDS = frozenset({"q"})


def _session_cwds(
    psmux: str, names: list[str], resolved: dict[str, str]
) -> dict[str, str]:
    """Delegate to ``fleetview.session_cwds`` (config's resolved folder, a
    ``pane_cwd`` probe only for a folder that did not resolve)."""
    from magent import fleetview  # heavy subsystem: in-body per policy

    return fleetview.session_cwds(psmux, names, resolved)


def _status_label(state: str | None, age_s: float | None = None) -> str:
    from magent import agent_state  # heavy subsystem: in-body per policy

    if state == agent_state.WORKING:
        # The hook refreshes ts on every tool call, so the age here is time
        # since the agent last did something -- a live "still going" signal.
        mins = int(age_s // 60) if age_s is not None and age_s >= 60 else 0
        text = f"still going... {mins}m" if mins else "still going..."
        return style(text, fg="yellow", bold=True)
    return {
        agent_state.DONE: style("done", fg="green", bold=True),
        agent_state.NEEDS_INPUT: style("needs input", fg="red", bold=True),
        agent_state.ERROR: style("error", fg="red", bold=True),
        agent_state.PARKED: style("parked", dim=True),
    }.get(state, "")


def _session_states(
    cwds: dict[str, str], staleness: dict[str, float] | None = None
) -> dict[str, tuple[str | None, float | None]]:
    """Delegate to ``fleetview.session_states``: each session's ``(state,
    age_s)`` from the agent-state store, a stale record reported as None."""
    from magent import fleetview  # heavy subsystem: in-body per policy

    return fleetview.session_states(cwds, staleness)


def _session_statuses(
    cwds: dict[str, str], staleness: dict[str, float] | None = None
) -> dict[str, str]:
    """The picker's display face of ``_session_states``: one styled label each."""
    return {
        sock: _status_label(state, age_s)
        for sock, (state, age_s) in _session_states(cwds, staleness).items()
    }


# How long one liveness sweep answers for the picker. The sweep is a psmux
# client per configured session (about a second for 80 of them), and the picker
# repaints every time an attach returns -- so hopping between sessions paid it
# on every hop. Within this window the last sweep stands; a target is probed
# on its own before the attach, so a session that died meanwhile is noticed.
_LIVE_CACHE_TTL_S = 45.0


def _live_cache_file() -> Path:
    return Path.home() / ".magent" / "picker-live.json"


def _read_live_cache(candidates: list[str]) -> tuple[list[str], float] | None:
    """The last sweep's ``(live sessions, age in seconds)`` -- None when there
    is none, it cannot be read, or it swept a different set of sessions."""
    import json

    try:
        raw = json.loads(_live_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("candidates") != candidates:
        return None
    live, ts = raw.get("live"), raw.get("ts")
    if not isinstance(live, list) or not all(isinstance(n, str) for n in live):
        return None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    return [n for n in live if isinstance(n, str)], time.time() - ts


def _write_live_cache(candidates: list[str], live: list[str]) -> None:
    import json

    path = _live_cache_file()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"ts": time.time(), "candidates": candidates, "live": live}),
            encoding="utf-8",
        )
        tmp.replace(path)


def _drop_live_cache() -> None:
    with contextlib.suppress(OSError):
        _live_cache_file().unlink()


def _live_sessions(candidates: list[str], psmux_bin: str) -> tuple[list[str], bool]:
    """The picker's view of ``psmux.live_sessions`` as ``(live, cached)``.

    A sweep younger than ``_LIVE_CACHE_TTL_S`` that found something is reused.
    Otherwise the fleet is swept again, and only the misses that the last
    sweep saw LIVE are re-probed: the retry exists because a probe can flap
    and hide a running session, and a session that was already down last time
    is not hidden by staying down. With no earlier sweep every miss is
    re-probed, as ``live_sessions`` does by default."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    cached = _read_live_cache(candidates)
    if cached is not None and cached[0] and 0 <= cached[1] <= _LIVE_CACHE_TTL_S:
        return cached[0], True
    known = None if cached is None else set(cached[0])
    live = set(psmux_mod.live_sessions(candidates, psmux=psmux_bin, retries=0))
    misses = [n for n in candidates if n not in live and (known is None or n in known)]
    if misses:
        live |= set(psmux_mod.live_sessions(misses, psmux=psmux_bin, retries=0))
    ordered = [n for n in candidates if n in live]
    _write_live_cache(candidates, ordered)
    return ordered, False


_FOCUS_TARGET_FILE = Path.home() / ".magent" / "focus-target"


_PICKER_ATTACHED_FILE = Path.home() / ".magent" / "picker-attached"


def _consume_focus_target() -> str | None:
    """Read and clear the session a notification/web tap asked us to jump to."""
    try:
        t = _FOCUS_TARGET_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    with contextlib.suppress(OSError):
        _FOCUS_TARGET_FILE.unlink()
    return t or None


def _set_picker_attached(name: str | None) -> None:
    """Record which session this picker is attached to, so the /focus endpoint
    knows whose client to detach to trigger a switch (None = at the menu)."""
    try:
        if name:
            _PICKER_ATTACHED_FILE.parent.mkdir(parents=True, exist_ok=True)
            _PICKER_ATTACHED_FILE.write_text(name, encoding="utf-8")
        else:
            _PICKER_ATTACHED_FILE.unlink()
    except OSError:
        pass


def _reset_terminal() -> None:
    """Put the terminal back in a sane state after a psmux client detaches.

    Module level (not a closure inside the picker loop) so every attach site --
    the picker and the status menu's session actions -- shares one definition.
    """
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "cls"], shell=False, check=False)
    else:
        subprocess.run(["stty", "sane"], capture_output=True, check=False)
        subprocess.run(["tput", "reset"], capture_output=True, check=False)


def _attach_session(psmux_bin: str, target: str, reset: Callable[[], None]) -> None:
    """Attach to a session; surface and retry a failed attach.

    The old flow cleared the screen the moment the attach client returned, so
    a failure (e.g. the client losing a resource race on an overloaded host)
    was invisible -- the picker appeared to 'process' the choice and silently
    bounce back to the menu.

    The client gets ``env.in_terminal_attach_env()``: over an SSH login that
    turns psmux's mouse reporting off, because psmux splits mouse reports on
    its SSH input route and types their tails into the pane."""
    # heavy subsystem: in-body per policy (magent.env pulls pydantic in).
    from magent.env import in_terminal_attach_env

    env = in_terminal_attach_env()
    rc = 0
    for attempt in (1, 2):
        _set_picker_attached(target)
        try:
            rc = subprocess.call(attach_argv(psmux_bin, target), env=env)
        finally:
            _set_picker_attached(None)
            reset()
        if rc == 0:
            return
        if attempt == 1:
            click.echo(
                f"  {style('!', fg='yellow')} attach to {target} exited {rc} -- retrying..."
            )
            time.sleep(1)
    click.echo(
        f"  {style('x', fg='red')} attach to {target} failed twice (exit {rc})."
        f" {style('The host may be overloaded -- try again in a moment.', dim=True)}"
    )
    time.sleep(2)


def _session_rows(
    sessions: list[str], statuses: dict[str, str]
) -> list[picker.PickerItem]:
    """The picker's rows: one per live session, then Back.

    A row's key is its PRINTED number, so filtering the list never renumbers
    what you can see -- and the caller's index math is the same one it has
    always run on a typed digit.
    """
    rows = []
    for i, sess in enumerate(sessions, 1):
        status = statuses.get(sess, "")
        extra = (" " * max(2, 26 - len(sess)) + status) if status else ""
        rows.append(picker.PickerItem(str(i), sess, extra=extra))
    rows.append(picker.PickerItem("q", "Back", key_fg="yellow", gap_before=True))
    return rows


def _chat_search() -> ChatSearch:
    """The picker's search through the conversations behind its rows (the
    seam tests replace)."""
    # heavy subsystem: in-body per policy (sqlite3, and only on a terminal).
    from magent.chat_search import ChatSearch

    return ChatSearch()


def _content_search(
    finder: ChatSearch, sessions: list[str], resolved: dict[str, str]
) -> _Search:
    """``picker.pick``'s ``content``/``note`` pair over ``finder``: a hit's
    session becomes its row's printed number, so a row found by what was said
    in it is chosen exactly like one found by its name."""
    keys = {name: str(i) for i, name in enumerate(sessions, 1)}
    folders = {name: resolved.get(name, "") for name in sessions}

    def _matches(query: str) -> list[tuple[str, str]]:
        return [
            (keys[hit.row], hit.snippet)
            for hit in finder.find(query, folders)
            if hit.row in keys
        ]

    return _Search(_matches, finder.note)


class _Search(NamedTuple):
    content: Callable[[str], list[tuple[str, str]]]
    note: Callable[[], str]


def _read_choice(
    rows: list[picker.PickerItem],
    upload_url: str | None,
    search: _Search | None = None,
) -> str | None:
    """Paint the session list and return the answer, lowercased. None means the
    user escaped out, which is the same as choosing Back. ``search`` adds the
    rows found by what was said in them (raw-key picker only)."""

    def _header() -> None:
        _banner()
        click.echo(
            f"  {style('psmux sessions', bold=True)}  {style('(synced with desktop)', dim=True)}"
        )
        _divider()
        click.echo()
        if upload_url:
            click.echo(
                f"  {style('WebApp To Upload Images', bold=True)}  {style(upload_url, fg='cyan', bold=True)}"
            )
            click.echo()

    if picker.raw_mode_available():
        result = picker.pick(
            rows,
            _header,
            commands=_PICKER_COMMANDS,
            prompt=f"  {style('attach to', fg='cyan')} ",
            content=search.content if search is not None else None,
            note=search.note if search is not None else None,
        )
        if result.kind == picker.CANCEL:
            return None
        return result.value.strip().lower()
    picker.show(rows, _header)
    return (
        click.prompt(
            f"  {style('attach to', fg='cyan')}",
            default="1",
            show_default=False,
            prompt_suffix=" ",
        )
        .strip()
        .lower()
    )


def _run_sessions_picker(config_file: Path, name: str | None = None) -> None:
    """Looping psmux session picker: list live sessions, attach to a choice, repeat.

    A focus-target file (set by the upload server's /focus endpoint, e.g. from a
    notification tap) lets the currently-attached session be switched remotely:
    /focus detaches this picker's client, the attach returns, and the loop jumps
    straight to the requested project."""

    from magent import fleetview  # heavy subsystem: in-body per policy
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    psmux_bin = psmux_mod.find_psmux()
    if not psmux_bin:
        click.echo(
            f"  {style('x', fg='red')} psmux not found on PATH. Install: choco install psmux"
        )
        return

    # Candidates come from config, in config order -- liveness is NOT checked
    # here, so a direct-name attach never depends on a sweep. Each project's
    # resolved path rides along: it is the cwd magent created the session with,
    # which is what the agent-state lookup keys on.
    cfg = _load_config_or_exit(config_file)
    # Read once here rather than per paint: the windows cannot change under a
    # running picker, and every redraw must age states the same way. The one
    # config -> staleness-window translation, shared with the attention
    # daemon / watch / status so no surface ages states differently.
    staleness = fleetview.staleness_from_config(cfg)
    candidates: list[str] = []
    resolved: dict[str, str] = {}
    for proj in psmux_mod.eligible_projects(cfg):
        sid = psmux_mod.socket_id(proj)
        candidates.append(sid)
        path = proj.get("resolved")
        resolved[sid] = path if isinstance(path, str) else ""

    def _attach(target: str) -> None:
        _attach_session(psmux_bin, target, _reset_terminal)

    if name:
        matches = [s for s in candidates if name.lower() in s.lower()]
        if matches:
            _attach(matches[0])

    # Tappable from a phone SSH client: one tap opens the uploader, then Add to
    # Home Screen (iOS: tap to install the Web Clip profile). Shown only when a
    # live upload server is detected, so the link always works.
    port = _running_upload_port()
    upload_url = f"http://{_tailnet_host()}:{port}/" if port else None

    # Typing also searches what was said in each session's conversations --
    # on a real terminal only, so every line-input path stays as it was. The
    # index catches up on a background thread each time the list is shown,
    # and a query uses whatever it already holds.
    finder = _chat_search() if picker.raw_mode_available() else None

    while True:
        # A sweep every redraw, reused for `_LIVE_CACHE_TTL_S`: sessions
        # created or killed while the picker was attached elsewhere show up
        # without restarting it, and hopping between sessions does not pay
        # for the fleet's probes on every hop. The sweep is
        # `psmux.live_sessions` -- the SAME call `status` and `down` make, so
        # the picker can no longer be the only surface that sees a session
        # (this module used to own the only retrying probe in the product,
        # which is why `down` skipped what the picker was showing).
        sessions, from_cache = _live_sessions(candidates, psmux_bin)
        if not sessions:
            click.echo(f"  {style('x', fg='red')} No active psmux sessions.")
            click.echo(
                f"  {style('Run', dim=True)} {style('magent up', bold=True)} {style('or', dim=True)} "
                f"{style('magent --go', bold=True)} {style('first.', dim=True)}"
            )
            return

        # Remote switch: a notification/web tap dropped a target here -> jump to it.
        focus = _consume_focus_target()
        if focus and focus in sessions:
            _attach(focus)
            continue

        statuses = _session_statuses(
            _session_cwds(psmux_bin, sessions, resolved), staleness
        )
        rows = _session_rows(sessions, statuses)
        if finder is None:
            choice = _read_choice(rows, upload_url)
        else:
            finder.refresh()
            search = _content_search(finder, sessions, resolved)
            choice = _read_choice(rows, upload_url, search)
        if choice is None or choice == "q":
            return

        target = None
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(sessions):
                target = sessions[idx]
        except ValueError:
            matches = [s for s in sessions if choice in s.lower()]
            if matches:
                target = matches[0]

        if target:
            # A reused sweep may list a session that has since stopped: ask
            # this one before attaching, and sweep again if it is gone.
            if from_cache and not psmux_mod.has_session(target, psmux=psmux_bin):
                _drop_live_cache()
                click.echo(
                    f"  {style('!', fg='yellow')} {target} is no longer running."
                )
                continue
            _attach(target)
        else:
            click.echo(f"  {style('x', fg='red')} Invalid choice.")


@main.command("sessions")
@click.argument("name", required=False)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print live sessions as JSON (name, cwd, model, effort, state) and exit.",
)
@click.option(
    "--v1",
    "v1",
    is_flag=True,
    help=(
        "Print the /api/v1/sessions?fresh=1 envelope (every SessionRow field) and "
        "exit. A missing config is an empty list; an unreadable (broken) one is "
        "an unavailable envelope, exit 1."
    ),
)
@click.pass_context
def sessions_cmd(ctx: click.Context, name: str | None, as_json: bool, v1: bool) -> None:
    """List psmux sessions or attach to one. Usage: magent sessions [name]"""
    config_file = find_config(ctx.obj.get("config_path"))
    if v1:
        _emit_sessions_v1(ctx.obj.get("config_path"))
        return
    if as_json:
        _emit_sessions_json(ctx.obj.get("config_path"))
        return
    _run_sessions_picker(config_file, name)


def _emit_sessions_json(config_path: str | None) -> None:
    """Print each configured session with its live state, one JSON array:
    ``fleetview.rows`` in their legacy form (``SessionRow.to_legacy``).

    Only stdout carries the JSON. ``hooks=False`` keeps the local rows on the
    raw ``config_sessions`` loader (no `load_config` version warning); a
    config that names a pool node also gets a typed load for the node rows,
    and one that fails validation answers the ``{"ok": false, "error": ...}``
    envelope with exit 1 instead of an array.

    Every row carries ``node``: ``"cloud"`` for a cloud pane (``None`` for a
    local one, a node's name on a node row). A LIVE cloud pane is a shell onto a
    cloud session, so its pane is not read -- ``classify_state`` would call any
    quiet shell "idle", the one thing a cloud pane never is -- and its state is
    ``"cloud"``; the drive verbs (``send``/``model``/``choose``/``interrupt``)
    refuse it.
    """
    import json

    from magent import fleetview  # heavy subsystem: in-body per policy

    try:
        rows = fleetview.rows(config_path, hooks=False, dial_nodes=True)
    except (ValueError, FileNotFoundError) as e:
        click.echo(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)
    click.echo(json.dumps([r.to_legacy() for r in rows], indent=2))


def _emit_sessions_v1(config_path: str | None) -> None:
    """``sessions --v1``: exactly ``GET /api/v1/sessions?fresh=1``, both
    halves of every row (hook state and pane state), one envelope."""
    import json

    from magent import api, wire  # heavy subsystem: in-body per policy

    try:
        listing = api.session_list(config_path, fresh=True)
    except wire.WireError as e:
        click.echo(json.dumps(wire.from_exc(e)))
        sys.exit(1)
    click.echo(json.dumps(wire.ok(listing)))


def _raw_projects(config_file: Path) -> list[object]:
    """The raw config's ``projects`` list (``[]`` when the key is absent).
    ``OSError`` for a file that cannot be read, ``ValueError`` for one that
    is not JSON, ``TypeError`` for one that is not an object with a
    ``projects`` list."""
    import json

    raw = json.loads(config_file.read_text(encoding="utf-8"))
    projects = raw.get("projects", []) if isinstance(raw, dict) else None
    if not isinstance(projects, list):
        raise TypeError("expected a JSON object with a projects list")
    return projects


def _node_session_targets(
    config_path: str | None, *, as_json: bool = False
) -> list[tuple[dict[str, object], Node | None]]:
    """Each node project's ``sessions --json`` row (``model``/``effort`` None)
    with the Node its session runs on -- None when it is placed nowhere or
    its node has left ``settings.nodes``. Reads files only: the state is the
    sync daemon's last pull, never a dial. The fleet commands (``peek``, and
    the refusals of ``send``/``model``) share it.

    The typed config is loaded only when the raw file names a pool node, so
    every config without one keeps the raw loader's no-version-warning path;
    a failed validation exits through ``_load_config_or_exit`` -- or, with
    ``as_json``, raises the ``unavailable`` ``WireError`` that ``control``
    gives for the same config, for the ``--json`` shell to emit as its
    envelope. With ``as_json`` the raw read itself refuses the same way (a
    file that cannot be read, is not JSON, or is not an object with a
    ``projects`` list), before any node is looked for: a local-only config
    reaches it too. Text mode reads the wrong shape as no node projects."""
    from magent import env, nodes  # heavy subsystem: in-body per policy
    from magent.wire import WireError

    config_file = find_config(config_path)
    if not config_file.exists():
        return []
    try:
        projects = _raw_projects(config_file)
    except (OSError, ValueError, TypeError) as exc:
        if as_json:
            raise WireError("unavailable", f"config: {exc}") from exc
        if isinstance(exc, TypeError):
            # Text mode: a shape that is not an object with a projects list
            # names no node project, as it always has -- the local reader
            # ignores it too, so the command answers with its own diagnostic.
            return []
        raise
    # Raw dict: same rule as config_sessions' node skip (DECISION-15). A
    # deliberate SUPERSET of nodes.node_projects (it ignores enabled, IDE tools
    # and duplicate sids): it may trigger a typed load that lists nothing, but
    # it can never drop a node row. Mirroring those skips here would be a third
    # spelling of node_projects' predicate to keep in step.
    if not any(
        isinstance(p, dict) and p.get("node") not in (None, "cloud") for p in projects
    ):
        return []
    if as_json:
        from magent.config import load_config

        try:
            cfg = load_config(str(config_file))
        except (ValueError, FileNotFoundError) as exc:
            raise WireError("unavailable", f"config: {exc}") from exc
    else:
        cfg = _load_config_or_exit(config_file)
    # The state is nodes.session_rows' (the one answer `status` gives too);
    # the map is read again only for the folder, which status does not show.
    entries = nodes.read_node_map()
    out: list[tuple[dict[str, object], Node | None]] = []
    for row in nodes.session_rows(cfg, now=time.time()):
        entry = entries.get(str(row["name"]))
        state = str(row["state"])
        nick = row["node"]
        node = None
        if isinstance(nick, str):
            # A nick the map kept after settings.nodes dropped it: no node to
            # read, and the row still lists.
            with contextlib.suppress(nodes.NodeConfigError):
                node = nodes.node_for_nick(cfg, nick, local_user=env.local_username())
        out.append(
            (
                {
                    "name": row["session"],
                    "cwd": (entry.cwd or entry.remote_root) if entry else "",
                    "live": None if state == "stale" else state == "live",
                    "state": state,
                    "model": None,
                    "effort": None,
                    "node": nick,
                },
                node,
            )
        )
    return out
