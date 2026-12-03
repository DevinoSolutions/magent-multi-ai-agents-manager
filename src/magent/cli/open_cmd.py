"""`magent open` -- attach ONE existing local session in its own window.

The desktop app's Attach button spawns exactly this, so it is deliberately a
thin shell over the single-window launch primitive ``magent new --open``
already drives (``RunOpts(only, fill_free_slot=True)`` via
``project_cmd._open_one``): the title grammar, tab colour, tab profile, window
dedupe and free-slot tiling all stay in magent's own code, and nothing here
builds a ``wt`` line.

What it adds is the part an app click needs and ``--go`` must not have:

* the id is matched EXACTLY (case-sensitive) against this config's local
  psmux rows -- never the fuzzy resolve ``magent send`` uses, because an id the
  app took from its list a moment before the session died would otherwise
  attach a DIFFERENT session;
* a session that is not live is refused (``run_magent`` would otherwise CREATE
  a fresh agent session for it);
* a window that is already open is focused, not duplicated, and nothing is
  re-tiled;
* ``RunOpts.services=False``: no ``magent serve`` ensure, no Alt+V listener
  (re)wiring, no psmux priority sweep. A click must not change machine-wide
  state -- re-aiming the user's real keyboard hook at whatever serve the app
  happens to be pointed at is invisible until their paste stops working.

* a window it opens is VERIFIED, not assumed: spawning the terminal says
  nothing about whether the ``psmux attach`` inside it was accepted (psmux
  refuses a nested attach -- ``magent open`` run from a shell inside a psmux
  pane -- and the window closes within ~0.1s). So it snapshots psmux's own
  client list for the session before the launch and waits, bounded, for a
  client that was not in it.
  A client that never appears is a FAILURE, never "opened". The attach is
  never retried: a second spawn could double-open.

Exit codes (``--json`` prints the ``/api/v1`` envelope on stdout and ONLY that;
every other line, including the launch path's own chatter, goes to stderr):

    0  opened (a psmux client attached), or the existing window was focused
    1  the config is missing or unreadable (``details.reason`` ``invalid_config``)
    3  nothing could be opened here: not Windows, no psmux, no ``wt``, a
       non-interactive logon session, or the launch itself failed
    4  a window was launched but no psmux client attached within the deadline
       (``details.reason`` ``window_closed`` / ``attach_timeout``)
    5  not_found: ``unknown_session`` / ``not_live`` / ``cloud_pane``; nothing opened

It never exits 2. Click's own usage error is 2 (and on a magent that predates
this command, "No such command" is 2 with no envelope), so the app reads 2 as
"this magent has no ``open``".
"""

from __future__ import annotations

import contextlib
import json
import sys
from dataclasses import dataclass
from typing import NoReturn

import click

from magent import env, wire
from magent.cli.app import main
from magent.cli.project_cmd import _open_one
from magent.config import MagentConfig, load_config
from magent.log import get_logger
from magent.paths import find_config
from magent.style import style
from magent.wire import WireError

_EXIT_OK = 0
_EXIT_INVALID_CONFIG = 1
_EXIT_UNAVAILABLE = 3
_EXIT_NOT_ATTACHED = 4
_EXIT_NOT_FOUND = 5

# How long `magent open` waits for psmux to show the client its new window
# should have attached. The desktop app gives the whole command 30s, so this
# leaves it ample room; MAGENT_OPEN_ATTACH_TIMEOUT_S overrides it for a slow box
# (the first Windows Terminal launch after boot). Module constants, read at
# call time, so a test can shrink them to milliseconds.
ATTACH_VERIFY_TIMEOUT_S = 5.0
ATTACH_VERIFY_POLL_S = 0.25

# The `details.reason` values of the not-attached failure (exit 4).
_REASON_WINDOW_CLOSED = "window_closed"
_REASON_ATTACH_TIMEOUT = "attach_timeout"
_NOT_ATTACHED_REASONS = frozenset({_REASON_WINDOW_CLOSED, _REASON_ATTACH_TIMEOUT})

# Appended to the failure message when THIS process inherited psmux/tmux nesting
# markers. The attach client keeps them on purpose (attaching from inside a pane
# IS nesting), so psmux refuses and the window closes at once. Kept short: the
# desktop app clips a message at 200 characters.
_NESTED_HINT = (
    "magent was started from inside a psmux/tmux session; launch it from outside one."
)

_JSON_HELP = (
    "Print the /api/v1 envelope ({ok, data} or {ok, error}) on stdout, and "
    "nothing else there. A usage error still exits 2 with no envelope."
)


@dataclass(frozen=True)
class OpenOutcome:
    """``data`` of the success envelope. CLI-only, so it is not a wire type
    in ``api.WIRE_TYPES`` and has no entry in the golden schema."""

    opened: bool
    already_open: bool


def _exit_code(exc: WireError) -> int:
    reason = exc.details.get("reason")
    if reason == "invalid_config":
        return _EXIT_INVALID_CONFIG
    if reason in _NOT_ATTACHED_REASONS:
        return _EXIT_NOT_ATTACHED
    if exc.code == "not_found":
        return _EXIT_NOT_FOUND
    return _EXIT_UNAVAILABLE


def _unavailable(message: str, reason: str, **details: object) -> WireError:
    return WireError("unavailable", message, {"reason": reason, **details})


def _load(config_file: str) -> MagentConfig:
    """The typed config, or ``unavailable`` / ``invalid_config``.

    Not ``config_io._load_config_or_exit(as_json=True)``: that prints
    ``{"ok": false, "error": "<plain string>"}``, which is not a
    ``{code, message}`` envelope the app can read."""
    try:
        return load_config(config_file)
    except (ValueError, OSError) as exc:
        raise _unavailable(
            f"the config could not be read: {exc}", "invalid_config"
        ) from exc


def _verify_timeout_s() -> float:
    """The attach-verification deadline: the env override, else the default.
    Never below zero; zero still checks once."""
    configured = env.get_env().open_attach_timeout_s
    return max(0.0, ATTACH_VERIFY_TIMEOUT_S if configured is None else configured)


def _not_attached(*, window_present: bool, waited_s: float) -> WireError:
    """The failure for a launch psmux never showed a client for.

    Two reasons because they point at different causes: the window is GONE
    (``window_closed`` -- psmux or the terminal turned the attach away, the
    nested-session case) or it is still up with no client yet
    (``attach_timeout`` -- a slow start, or an attach that is hung)."""
    if window_present:
        reason = _REASON_ATTACH_TIMEOUT
        message = (
            "the terminal window opened but psmux showed no client for the "
            f"session within {waited_s:g} s"
        )
    else:
        reason = _REASON_WINDOW_CLOSED
        message = (
            "the terminal window closed without attaching to the session "
            f"(no psmux client within {waited_s:g} s)"
        )
    nested = bool(env.inherited_mux_nesting_markers())
    if nested:
        message = f"{message}. {_NESTED_HINT}"
    return _unavailable(
        message,
        reason,
        waited_s=waited_s,
        window_present=window_present,
        inside_multiplexer=nested,
    )


def _resolve(config_file: str, session: str) -> dict[str, object]:
    """The local psmux row whose id is EXACTLY ``session``.

    Rows are ``psmux.config_sessions``: enabled, non-IDE, no pool node. A cloud
    pane is refused by name, the way the drive verbs refuse it -- it is a
    viewer onto a cloud session, not an agent this machine hosts."""
    from magent import psmux  # heavy subsystem: in-body per policy

    rows = psmux.config_sessions(config_file)
    cloud = psmux.cloud_pane_ids(rows)
    row = next((r for r in rows if psmux.socket_id(r) == session), None)
    if row is None:
        raise WireError(
            "not_found",
            "no configured local session has this id",
            {"reason": "unknown_session"},
        )
    if session in cloud:
        raise WireError(
            "not_found",
            f"{session} is a cloud pane; it has no local window to open",
            {"reason": "cloud_pane"},
        )
    return row


def _open(config_path: str | None, session: str) -> OpenOutcome:
    """Do the work; raise ``WireError`` for every refusal. No printing of its
    own and no exit -- the shell owns both."""
    from magent import launch, psmux, tiling  # heavy subsystem: in-body per policy

    config_file = find_config(config_path)
    cfg = _load(str(config_file))

    # `launch.get_platform` on purpose: the launch path below resolves the same
    # platform object through it, so the focus here and the launch there can
    # never disagree about which machine this is.
    plat = launch.get_platform()
    if not plat.supports_psmux():
        raise _unavailable("attach windows are Windows-only", "unsupported_platform")
    # A window this process opens in a non-interactive logon session lands on
    # no desktop. The app spawns us from the user's own desktop, so reaching
    # this means a headless host: say so rather than hand off (a click never
    # starts a scheduled task).
    blocked = launch.session0_block(launch.SESSION0_REFUSAL, plat)
    if blocked:
        raise _unavailable(blocked, "session0")
    binary = psmux.find_psmux()
    if not binary:
        # `attach_psmux` returns silently without it -- a "success" with no window.
        raise _unavailable("psmux not found on PATH", "psmux_missing")

    row = _resolve(str(config_file), session)
    # One answer to "is it live", retry included (psmux.live_sessions): a
    # dropped probe must not read as "not live" and refuse a live session.
    if session not in psmux.live_sessions([session], psmux=binary):
        raise WireError(
            "not_found", f"{session} is not running", {"reason": "not_live"}
        )

    # The same expression launch.py uses to decide how a window is found.
    match_mode = "magent-name" if cfg.settings.window_title_prefix else "exact"
    handle = tiling.find_in_snapshot(plat.snapshot_windows(), session, match_mode)
    if handle is not None:
        if not plat.focus_window(handle):
            plat.flash_window(handle)
        return OpenOutcome(opened=False, already_open=True)

    if not row.get("resolved"):
        # The launch path would print "SKIP: <path> not found" and still return
        # 0: a success with no window. Refuse it instead.
        raise _unavailable(f"the folder for {session} was not found", "path_missing")
    # The clients psmux lists BEFORE the spawn. A fresh session already lists a
    # pseudo-client of its own, so an attach is a client that was not in this
    # snapshot -- not "at least one", and not a bigger count (a client that
    # leaves during the wait would cancel out one that arrives).
    baseline = psmux.list_clients(session, binary)
    try:
        rc = _open_one(cfg, config_file, str(row["name"]), services=False)
    except OSError as exc:  # a missing `wt` surfaces as Popen's FileNotFoundError
        raise _unavailable(
            f"could not start the terminal: {exc}", "launch_failed"
        ) from exc
    if rc != 0:
        raise _unavailable(f"the launch exited {rc}", "launch_failed", launch_rc=rc)
    if baseline is None:
        # psmux would not list clients even before the spawn, so there is
        # nothing to compare against: keep the launch's own verdict rather than
        # fail a window that may well be fine.
        get_logger("launch").warning(
            "open %s: psmux list-clients gave no baseline; attach not verified",
            session,
        )
        return OpenOutcome(opened=True, already_open=False)
    waited_s = _verify_timeout_s()
    if psmux.await_new_client(
        session,
        baseline,
        binary,
        timeout_s=waited_s,
        interval_s=ATTACH_VERIFY_POLL_S,
    ):
        return OpenOutcome(opened=True, already_open=False)
    # Never retried: a second spawn could double-open if the first is only late.
    window_present = (
        tiling.find_in_snapshot(plat.snapshot_windows(), session, match_mode)
        is not None
    )
    raise _not_attached(window_present=window_present, waited_s=waited_s)


def _emit(envelope: dict[str, object], code: int) -> NoReturn:
    click.echo(json.dumps(envelope))
    sys.exit(code)


@main.command("open")
@click.argument("session")
@click.option("--json", "as_json", is_flag=True, help=_JSON_HELP)
@click.pass_context
def open_cmd(ctx: click.Context, session: str, as_json: bool) -> None:
    """Open ONE running local session in its own terminal window.

    SESSION is the exact session id (the psmux socket id `magent sessions
    --json` lists), matched case-sensitively; no fuzzy match. A session that
    is not running is refused rather than created. If its window is already
    open it is focused instead of duplicated. Only the new window is tiled,
    into the first free slot; nothing else moves. Starts no server and wires
    no hotkey listener. Put `--` before an id that starts with a dash.

    A window it opens is verified: psmux must show a new client on the session
    within a few seconds, or the command fails instead of reporting "opened"
    (psmux refuses an attach made from inside another psmux/tmux session).

    Exit codes: 0 opened or focused, 1 config missing or unreadable, 3 cannot
    open here (not Windows, no psmux, no wt, non-interactive logon session,
    launch failed), 4 launched but no psmux client attached in time, 5 not
    found (unknown, not running, or a cloud pane).
    """
    config_path = ctx.obj.get("config_path") if ctx.obj else None
    # --json: stdout carries one envelope, so everything the launch path prints
    # is sent to stderr for the duration.
    sink = sys.stderr if as_json else sys.stdout
    try:
        with contextlib.redirect_stdout(sink):
            outcome = _open(config_path, session)
    except WireError as exc:
        code = _exit_code(exc)
        if as_json:
            _emit(wire.from_exc(exc), code)
        click.echo(f"  {style('x', fg='red')} {exc.message}.", err=True)
        sys.exit(code)
    if as_json:
        _emit(wire.ok(outcome), _EXIT_OK)
    if outcome.already_open:
        click.echo(f"  {style('OK', fg='green')} {session} is already open (focused)")
    else:
        click.echo(f"  {style('OK', fg='green')} opened {session}")
