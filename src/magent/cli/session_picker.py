"""The psmux session picker: live-session listing (`sessions_cmd`) and the
looping attach-and-return picker (`_run_sessions_picker`). Named
session_picker (not "sessions") to avoid confusion with magent.sessions.

Liveness is never decided here. Every list comes from `psmux.live_sessions`,
the one enumeration `status`/`down`/the upload server also use -- run by this
module, or read back from serve's cached answer (below). This module used to
carry the product's only retrying probe, which made the picker the one surface
that could see a flapping session -- and `magent down` the one that skipped it.
Per-session cwds come from config rather than a psmux probe per paint,
direct-name attach resolves from config (no sweep dependency), and a failed
attach is surfaced + retried instead of being wiped by the redraw.

A paint sweeps only when it has to. `magent serve` sweeps every
`nodes.SESSION_SNAPSHOT_INTERVAL_S` and writes the answer to
`~/.magent/nodes/local/sessions.json`; a paint lists from that snapshot while
it is fresh (`nodes.sessions_stale`: at most two intervals, 20 s) and sweeps
live only when it is missing or stale, when it never probed one of this
config's sessions (serve on a smaller config), when the user presses `r`, or
after an attach failed. So the picker can list a session up to ~20 s after it
died, or miss one started in that window, while `status` -- which sweeps
live -- already disagrees. That is acceptable for a LIST and for nothing else:
the picker only offers rows, a dead row fails at attach (which forces the next
paint live), `r` is one key away, and "No active psmux sessions" is only ever
said on a live answer. Every surface that decides a kill or reports the truth
(`status`, `down`, the menu, `sessions --json`) stays on the live sweep; this
module is the snapshot's one reader (tests/unit/test_session_snapshot_readers.py).
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from collections.abc import Callable

from magent import nodes
from magent.cli import picker
from magent.cli.app import main
from magent.cli.background import _running_upload_port, _tailnet_host
from magent.cli.config_io import _load_config_or_exit
from magent.cli.ui import _banner, _divider
from magent.config import NODE_LOCAL
from magent.paths import find_config
from magent.style import style

# The answers that are commands rather than searches here, so a session
# literally named `queue` can never shadow "go back" and one named
# `refresh-api` can never shadow "sweep live now".
_PICKER_COMMANDS = frozenset({"q", "r"})


def _session_cwds(
    psmux: str, names: list[str], resolved: dict[str, str]
) -> dict[str, str]:
    """Each session's working directory -- the key we match against the
    agent-state store.

    Config is the source of truth here: magent creates every session with
    ``-c <resolved>``, so the pane cwd is already known without asking psmux.
    Probing ``pane_cwd`` per session per paint cost ~3.4s of a ~4.8s first
    paint at 40 live sessions, and matched what config already said. Only a
    session whose configured path failed to resolve falls back to a live
    probe -- normally an empty set, so the concurrency here rarely runs."""
    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    cwds = {n: resolved.get(n, "") for n in names}
    missing = [n for n in names if not cwds[n]]
    if missing:
        with ThreadPoolExecutor(max_workers=16) as pool:
            probed = list(
                pool.map(lambda n: psmux_mod.pane_cwd(n, psmux=psmux), missing)
            )
        cwds.update(zip(missing, probed, strict=True))
    return cwds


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
    }.get(state, "")


def _session_states(
    cwds: dict[str, str], staleness: dict[str, float] | None = None
) -> dict[str, tuple[str | None, float | None]]:
    """Map each session to its ``(state, age_s)`` from the agent-state store,
    which agents populate via their own lifecycle events (Claude Code hooks,
    Codex notify, ...) -- ground truth, not terminal scraping. A staleness guard
    keeps a session killed mid-turn from showing 'working...' forever.

    ``staleness`` is the ``{state: seconds}`` window map, built once by the
    caller from config (``attention_cmd.staleness_from_config``) -- passed in
    rather than read here because this function had the module default
    hardcoded, which made `magent sessions` and `status`'s psmux-session table
    the only surfaces that ignored ``settings.attention.stalenessWorkingS``.
    ``None`` keeps ``attention.STALENESS_S`` reachable as the documented
    no-config fallback: a caller without a config degrades to the shipped
    windows, never to a crash or a blank state column.

    Split out of ``_session_statuses`` so ``magent status`` can report the same
    ground truth as *data* (its ``--json`` session rows) instead of re-deriving
    it from a styled label."""
    from magent import agent_state  # heavy subsystem: in-body per policy
    from magent.attention import (
        STALENESS_S,  # heavy subsystem: in-body per policy
    )

    stale = STALENESS_S if staleness is None else staleness
    out: dict[str, tuple[str | None, float | None]] = {}
    for sock, cwd in cwds.items():
        rec = agent_state.state_for(cwd) if cwd else None
        raw_state = rec.get("state") if rec else None
        state = raw_state if isinstance(raw_state, str) else None
        age_s: float | None = None
        if rec is not None and state is not None:
            ts = rec.get("ts", 0)
            ts_num = (
                ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0
            )
            age_s = time.time() - ts_num
            if state in stale and age_s > stale[state]:
                state = None
        out[sock] = (state, age_s)
    return out


def _session_statuses(
    cwds: dict[str, str], staleness: dict[str, float] | None = None
) -> dict[str, str]:
    """The picker's display face of ``_session_states``: one styled label each."""
    return {
        sock: _status_label(state, age_s)
        for sock, (state, age_s) in _session_states(cwds, staleness).items()
    }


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


def _attach_session(psmux_bin: str, target: str, reset: Callable[[], None]) -> bool:
    """Attach to a session; surface and retry a failed attach.

    True when an attach ended cleanly (exit 0), False when both attempts
    failed. The picker reads False as "the row it offered may be a session
    that has died" and sweeps live on its next paint. `status`'s session menu
    ignores the value.

    The old flow cleared the screen the moment the attach client returned, so
    a failure (e.g. the client losing a resource race on an overloaded host)
    was invisible -- the picker appeared to 'process' the choice and silently
    bounce back to the menu."""
    rc = 0
    for attempt in (1, 2):
        _set_picker_attached(target)
        try:
            rc = subprocess.call([psmux_bin, "-L", target, "attach"])
        finally:
            _set_picker_attached(None)
            reset()
        if rc == 0:
            return True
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
    return False


# Shown once per picker run, on the first paint that had to sweep live because
# serve's snapshot was missing or stale. A hint, never an error: the picker
# keeps working with serve down -- it is just slower. ASCII only (psmux panes,
# legacy code pages), and under 80 columns with its 2-space indent: tiled panes
# are often narrower than 80.
_SERVE_HINT = "no fresh snapshot, swept live (`magent serve` makes this instant)"

# Its sibling, also once per run, for a snapshot that is fresh but never probed
# one of this config's sessions. Serve re-reads its config every sweep, so that
# persisting means serve runs on ANOTHER config file -- and every paint here
# pays a live sweep until it does not. Same ASCII rule, under 78 with indent.
_UNCOVERED_HINT = (
    "snapshot misses this config, swept live (is serve on another --config?)"
)


@dataclass(frozen=True)
class _Listing:
    """What one paint lists, and where that answer came from."""

    sessions: list[str]
    age_s: float | None  # the snapshot's age; None = a live sweep answered
    fell_back: bool = False  # the snapshot could not be trusted; swept live
    # ...because it was fresh but never probed some of our candidates: serve
    # is running, on another config, so the serve hint would be false.
    uncovered: bool = False


def _list_sessions(
    candidates: list[str],
    sweep: Callable[[], list[str]],
    *,
    live: bool,
    interval_s: float,
    now: float | None = None,
) -> _Listing:
    """The sessions one paint lists, from serve's snapshot when it can.

    ``live`` (the user pressed `r`, or the last attach failed) goes straight to
    ``sweep``. Otherwise a fresh snapshot is filtered to ``candidates`` -- in
    config order, so a row's number means what it did before, and never a
    session this config does not own (a serve on another config writes the
    same file). A snapshot is only believed about what it probed: when its
    ``swept`` set leaves out any of ``candidates`` (serve on a smaller config),
    a missing row would mean "never asked", so this sweeps live and says it
    fell back (``uncovered``). A snapshot listing NONE of the candidates is not
    believed either: empty may mean "nothing runs" or "serve reads another
    config", and only a live sweep may say the former. Missing or stale:
    sweep, and say it fell back.
    """
    if live:
        return _Listing(sweep(), None)
    snap = nodes.read_sessions(NODE_LOCAL)
    t = time.time() if now is None else now
    if snap is None or nodes.sessions_stale(snap, pull_interval_s=interval_s, now=t):
        return _Listing(sweep(), None, fell_back=True)
    if snap.swept is not None and not set(candidates) <= set(snap.swept):
        return _Listing(sweep(), None, fell_back=True, uncovered=True)
    known = set(snap.sessions)
    listed = [s for s in candidates if s in known]
    if not listed:
        return _Listing(sweep(), None)
    return _Listing(listed, max(0.0, t - snap.ts))


def _source_label(age_s: float | None) -> str:
    """The header's word on where the list came from."""
    return "(live)" if age_s is None else f"(snapshot {int(age_s)}s ago)"


def _session_rows(
    sessions: list[str], statuses: dict[str, str]
) -> list[picker.PickerItem]:
    """The picker's rows: one per live session, then Refresh and Back.

    A row's key is its PRINTED number, so filtering the list never renumbers
    what you can see -- and the caller's index math is the same one it has
    always run on a typed digit.
    """
    rows = []
    for i, sess in enumerate(sessions, 1):
        status = statuses.get(sess, "")
        extra = (" " * max(2, 26 - len(sess)) + status) if status else ""
        rows.append(picker.PickerItem(str(i), sess, extra=extra))
    rows.append(
        picker.PickerItem("r", "Refresh (live sweep)", key_fg="yellow", gap_before=True)
    )
    rows.append(picker.PickerItem("q", "Back", key_fg="yellow"))
    return rows


def _read_choice(
    rows: list[picker.PickerItem],
    upload_url: str | None,
    *,
    source: str,
    hint: str | None = None,
) -> str | None:
    """Paint the session list and return the answer, lowercased. None means the
    user escaped out, which is the same as choosing Back.

    ``source`` says where the rows came from (`_source_label`); ``hint`` is a
    one-time serve or uncovered hint. Both live in the header because the
    raw-key picker clears and repaints the header on every keystroke."""

    def _header() -> None:
        _banner()
        click.echo(f"  {style('psmux sessions', bold=True)}  {style(source, dim=True)}")
        if hint:
            click.echo(f"  {style(hint, dim=True)}")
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
    """Looping psmux session picker: list sessions, attach to a choice, repeat.

    Each paint lists from serve's session snapshot while it is fresh and sweeps
    live otherwise (``_list_sessions``; the module docstring says why the list
    may be up to 20 s behind ``status``). A focus-target file (set by the upload
    server's /focus endpoint, e.g. from a notification tap) lets the
    currently-attached session be switched remotely: /focus detaches this
    picker's client, the attach returns, and the loop jumps straight to the
    requested project."""

    from magent import psmux as psmux_mod  # heavy subsystem: in-body per policy

    # sibling module: the one config -> staleness-window translation, shared with
    # the attention daemon / watch / status so no surface ages states differently.
    from magent.cli.attention_cmd import staleness_from_config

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
    # running picker, and every redraw must age states the same way.
    staleness = staleness_from_config(cfg)
    candidates: list[str] = []
    resolved: dict[str, str] = {}
    for proj in psmux_mod.eligible_projects(cfg):
        sid = psmux_mod.socket_id(proj)
        candidates.append(sid)
        path = proj.get("resolved")
        resolved[sid] = path if isinstance(path, str) else ""

    # One-listing override of the snapshot, consumed by the next listing:
    # `r` sets it, and so does a failed attach. Bound BEFORE the direct-name
    # attach below so a failure there reaches the first listing.
    force_live = False

    def _attach(target: str) -> None:
        # A failed attach has two causes: the row was a session that died after
        # the snapshot was taken, or -- more often, per `_attach_session` -- the
        # host is overloaded. Either way the next paint sweeps live, so a dead
        # row is never offered twice from the same snapshot. That sweep (~19 s
        # on a loaded box) lands when the host is least able to take it: a
        # deliberate trade of load for correctness.
        nonlocal force_live
        if not _attach_session(psmux_bin, target, _reset_terminal):
            force_live = True

    if name:
        matches = [s for s in candidates if name.lower() in s.lower()]
        if matches:
            _attach(matches[0])

    # Tappable from a phone SSH client: one tap opens the uploader, then Add to
    # Home Screen (iOS: tap to install the Web Clip profile). Shown only when a
    # live upload server is detected, so the link always works.
    port = _running_upload_port()
    upload_url = f"http://{_tailnet_host()}:{port}/" if port else None

    def _sweep() -> list[str]:
        # The one liveness enumeration (module docstring).
        return psmux_mod.live_sessions(candidates, psmux=psmux_bin)

    hint_shown = uncovered_hint_shown = False
    while True:
        # Re-listed every redraw: sessions created or killed while the picker
        # was attached elsewhere show up within one snapshot interval, or at
        # once on a live paint. `force_live` is overloaded -- `r` and a failed
        # attach both set it -- and is consumed here, so it forces ONE paint.
        live, force_live = force_live, False
        listing = _list_sessions(
            candidates, _sweep, live=live, interval_s=nodes.SESSION_SNAPSHOT_INTERVAL_S
        )
        sessions = listing.sessions
        if not sessions:
            # Only ever a LIVE answer: _list_sessions sweeps rather than trust an
            # empty snapshot, so a stale file can never say "nothing runs".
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

        hint = None
        # The serve hint only for a missing/stale snapshot: an uncovered one
        # means serve IS running (on another config), so it gets its own hint.
        if listing.uncovered:
            if not uncovered_hint_shown:
                hint, uncovered_hint_shown = _UNCOVERED_HINT, True
        elif listing.fell_back and not hint_shown:
            hint, hint_shown = _SERVE_HINT, True
        statuses = _session_statuses(
            _session_cwds(psmux_bin, sessions, resolved), staleness
        )
        choice = _read_choice(
            _session_rows(sessions, statuses),
            upload_url,
            source=_source_label(listing.age_s),
            hint=hint,
        )
        if choice is None or choice == "q":
            return
        if choice == "r":
            force_live = True
            continue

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
@click.pass_context
def sessions_cmd(ctx: click.Context, name: str | None, as_json: bool) -> None:
    """List psmux sessions or attach to one. Usage: magent sessions [name]"""
    config_file = find_config(ctx.obj.get("config_path"))
    if as_json:
        _emit_sessions_json(ctx.obj.get("config_path"))
        return
    _run_sessions_picker(config_file, name)


def _emit_sessions_json(config_path: str | None) -> None:
    """Print each configured session with its live state, one JSON array.

    Only stdout carries the JSON: this reads config with the raw
    ``config_sessions`` loader (no `load_config` version warning), and the
    per-session pane reads fan out on a small pool so a big fleet stays quick.
    """
    import json
    from concurrent.futures import ThreadPoolExecutor

    from magent import fleet, psmux  # heavy subsystem: in-body per policy

    dicts = psmux.config_sessions(config_path)
    names = [psmux.socket_id(d) for d in dicts]
    resolved = {psmux.socket_id(d): str(d.get("resolved") or "") for d in dicts}
    binary = psmux.find_psmux()
    live = set(psmux.live_sessions(names, psmux=binary)) if binary and names else set()

    def _row(name: str) -> dict[str, object]:
        if name not in live:
            return {
                "name": name,
                "cwd": resolved.get(name, ""),
                "live": False,
                "state": "dead",
                "model": None,
                "effort": None,
            }
        st = fleet.read_state(name, psmux_bin=binary)
        return {
            "name": name,
            "cwd": resolved.get(name, ""),
            "live": True,
            "state": st["state"],
            "model": st["model"],
            "effort": st["effort"],
        }

    live_names = [n for n in names if n in live]
    read: dict[str, dict[str, object]] = {}
    if live_names:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for name, row in zip(live_names, pool.map(_row, live_names), strict=True):
                read[name] = row
    rows = [read[n] if n in read else _row(n) for n in names]
    click.echo(json.dumps(rows, indent=2))
