"""Move a chat to a pool node and back, with its history (``magent move``).

A move out is the node bring-up every ``--go`` makes, plus the three things a
bring-up alone does not do: the conversation this PC holds is installed on
the node first and resumed there by id, the chat is told where it now runs,
and the project's ``node`` is written to the config once the session is up.
A move back is the reverse: one last pull, the node's trees reported (and
pushed on request), the session stopped, the conversation installed where the
local Claude reads it, and ``node`` removed again.

Subsystem rules: returns data or raises ``MoveError`` (a ``WireError``, whose
``details["next"]`` is the command that gets the caller further); no printing
beyond the ``say`` callback, no ``sys.exit``. Every node subprocess goes
through ``remote_mux``; nothing here signs in anywhere -- an account is a name
handed to ``aswap run`` on the node.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import shutil
import socket
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from magent import fleet
from magent.config import is_cloud, runs_on_node
from magent.lockfile import LockHeld
from magent.log import get_logger
from magent.wire import WireError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from magent.config import MagentConfig, ProjectConfig
    from magent.nodes import LoadSample, Node, NodeMapEntry, RepoStatus
    from magent.wire import ErrorCode

# A node this loaded is not given another chat: its 1-minute load per core,
# and the share of memory still available (nodes.MEM_HARD_FLOOR's figure).
# ``--force`` places it anyway.
LOAD_PER_CORE_MAX = 2.0
MEM_FREE_MIN = 0.10

# How long a started session gets to reach its prompt (dialogs answered on
# the way) before the handoff message is left for the user to send.
SETTLE_TIMEOUT_S = 150.0
SETTLE_POLL_S = 4.0
SENT, UNSENT, EXITED = "sent", "unsent", "exited"
_DIALOG_PRESSES_MAX = 8


class MoveError(WireError):
    """A refused or failed move. ``details["next"]`` names the next command."""


def _refuse(
    code: ErrorCode, message: str, *, next_cmd: str | None = None, **details: object
) -> MoveError:
    body: dict[str, object] = dict(details)
    if next_cmd:
        body["next"] = next_cmd
    return MoveError(code, message, body)


@dataclass(frozen=True)
class Step:
    """One thing a move did (``ok``), did with a caveat (``warn``) or left
    out (``skip``), in the order it happened."""

    name: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class NodeLoad:
    """What the node said about itself just before the chat was placed."""

    nproc: int
    load1: float
    mem_total_mb: int
    mem_avail_mb: int
    chats: int
    max_chats: int | None


@dataclass
class MoveOut:
    chat: str
    session: str
    node: str
    target: str
    remote_root: str
    account: str | None
    conversation: str | None
    load: NodeLoad | None
    dry_run: bool = False
    handoff_sent: bool = False
    window: str | None = None
    watch: str = ""
    steps: list[Step] = field(default_factory=list)


@dataclass(frozen=True)
class NodeRepo:
    """One working tree left on the node. ``unpushed`` None is unknown."""

    remote_dir: str
    branch: str
    head: str
    dirty: bool | None
    unpushed: int | None
    pushed: bool = False
    push_said: str = ""


@dataclass
class MoveBack:
    chat: str
    session: str
    node: str
    conversation: str | None
    installed: list[str] = field(default_factory=list)
    repos: list[NodeRepo] = field(default_factory=list)
    started: bool = False
    resume: str = ""
    steps: list[Step] = field(default_factory=list)


# --- lookups -------------------------------------------------------------------


def load_config(config_path: str | None) -> MagentConfig:
    from magent import fleetview  # in-body: pulls the attention engine in

    try:
        cfg = fleetview.load_typed(config_path)
    except (ValueError, FileNotFoundError) as exc:
        raise _refuse(
            "unavailable", f"config: {exc}", next_cmd="magent doctor"
        ) from exc
    if cfg is None:
        raise _refuse("unavailable", "no config found", next_cmd="magent --init")
    return cfg


def find_project(cfg: MagentConfig, query: str) -> ProjectConfig:
    """The project ``query`` names: its name, session id or folder name
    (case-insensitive), else the one project whose name starts with it."""
    from magent import nodes  # in-body: nodes is heavy

    wanted = query.strip().lower()
    if not wanted:
        raise _refuse("invalid_request", "name a chat", next_cmd="magent status")
    for proj in cfg.projects:
        names = {
            nodes.project_name(proj).lower(),
            nodes.node_sid(proj).lower(),
            Path(proj.path.replace("\\", "/")).name.lower(),
        }
        if wanted in names:
            return proj
    starts = [
        proj
        for proj in cfg.projects
        if nodes.project_name(proj).lower().startswith(wanted)
    ]
    if len(starts) == 1:
        return starts[0]
    if starts:
        shown = ", ".join(nodes.project_name(p) for p in starts[:6])
        raise _refuse(
            "invalid_request",
            f"{query!r} matches {len(starts)} chats: {shown}",
            next_cmd="magent status",
        )
    raise _refuse(
        "not_found", f"no chat named {query!r} in the config", next_cmd="magent status"
    )


def _node(cfg: MagentConfig, nick: str) -> Node:
    from magent import env, nodes  # in-body: nodes is heavy

    try:
        return nodes.node_for_nick(cfg, nick, local_user=env.local_username())
    except nodes.NodeConfigError as exc:
        raise _refuse(
            "not_found",
            str(exc),
            next_cmd="magent node list",
        ) from exc


# --- this PC's conversation ----------------------------------------------------


@dataclass(frozen=True)
class LocalConversation:
    """A conversation on this PC: its id, its transcript, and the project
    folder of the store it was found in (where a move back installs it)."""

    session_id: str
    transcript: Path
    folder: Path


def local_stores(home: Path) -> list[Path]:
    """Every ``projects`` folder Claude Code may have filed a conversation
    under on this PC: Claude's own store, then each aswap account profile's
    (a chat started through ``aswap run`` keeps its history in the profile)."""
    from magent.sessions import claude  # in-body: beside its siblings

    stores = [claude.default_config_dir() / "projects"]
    profiles = home / ".claude-swap-backup" / "sessions"
    with contextlib.suppress(OSError):
        stores += sorted(p / "projects" for p in profiles.iterdir())
    return [store for store in stores if store.is_dir()]


def _is_conversation(path: Path) -> bool:
    from magent.sessions.live import SESSION_ID_RE  # in-body: a leaf, kept local

    try:
        regular = stat.S_ISREG(path.stat().st_mode)
    except OSError:
        return False
    return regular and SESSION_ID_RE.fullmatch(path.stem) is not None


def find_conversation(
    proj: ProjectConfig, local_dir: Path | None, *, home: Path
) -> LocalConversation | None:
    """The conversation a move carries: the one the project's window names
    (``--resume <id>``), wherever a store holds it, else the newest one filed
    under the project's folder. None when this PC has none."""
    from magent import launch  # in-body: launch is heavy
    from magent.sessions.claude import encode_claude_project_path

    wanted = launch.window_resume_id(proj)
    found: list[Path] = []
    for store in local_stores(home):
        if wanted is not None:
            found += [p for p in store.glob(f"*/{wanted}.jsonl") if _is_conversation(p)]
        elif local_dir is not None:
            folder = store / encode_claude_project_path(str(local_dir))
            try:
                found += [p for p in folder.iterdir() if p.suffix == ".jsonl"]
            except OSError:
                continue
    found = [p for p in found if _is_conversation(p)]
    if not found:
        return None
    newest = max(found, key=lambda p: (p.stat().st_mtime, str(p)))
    return LocalConversation(newest.stem, newest, newest.parent)


def _stage(conv: LocalConversation, into: Path) -> None:
    """Copy ONE conversation (its transcript and the folder of the same name
    that holds its subagents' transcripts) into ``into``, the mirror
    ``remote_mux.install_transcripts`` sends."""
    shutil.copy2(conv.transcript, into / conv.transcript.name)
    side = conv.folder / conv.session_id
    if side.is_dir() and not side.is_symlink():
        shutil.copytree(side, into / conv.session_id, symlinks=False)


# --- the moves record ----------------------------------------------------------


def _moves_path() -> Path:
    from magent import nodes  # in-body: nodes is heavy

    return nodes.NODE_MAP_PATH.parent / "moves.json"


def read_moves() -> dict[str, dict[str, str]]:
    """``{chat: {"store": <folder the conversation came from>, "session":
    <id>, "node": <nick>}}``: where a move back installs. Unreadable = empty:
    the record is a convenience, and the default store is the fallback."""
    try:
        raw = json.loads(_moves_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): {str(k): str(v) for k, v in entry.items()}
        for name, entry in raw.items()
        if isinstance(entry, dict)
    }


def _write_moves(moves: dict[str, dict[str, str]]) -> None:
    from magent import nodes  # in-body: nodes is heavy

    try:
        nodes.write_json_atomic(_moves_path(), moves)
    except OSError as exc:
        get_logger("nodes").warning("moves.json not written: %s", exc)


# --- move out ------------------------------------------------------------------


def node_load(node: Node, sample: LoadSample, live: Sequence[str] | None) -> NodeLoad:
    return NodeLoad(
        nproc=sample.nproc,
        load1=sample.load1,
        mem_total_mb=sample.mem_total_mb,
        mem_avail_mb=sample.mem_avail_mb,
        chats=len(live) if live is not None else sample.my_sessions,
        max_chats=node.max_chats,
    )


def load_refusal(load: NodeLoad) -> str | None:
    """Why a node this busy takes no new chat, or None."""
    if load.nproc > 0 and load.load1 / load.nproc > LOAD_PER_CORE_MAX:
        return (
            f"load {load.load1:.0f} on {load.nproc} cores (over"
            f" {LOAD_PER_CORE_MAX:g} per core)"
        )
    if load.mem_total_mb > 0 and load.mem_avail_mb / load.mem_total_mb < MEM_FREE_MIN:
        return (
            f"{load.mem_avail_mb} MB of {load.mem_total_mb} MB memory free (under"
            f" {MEM_FREE_MIN:.0%})"
        )
    return None


def handoff_text(
    *, name: str, node: Node, cwd: str, has_repos: bool, from_host: str
) -> str:
    """What a moved chat is told, as ONE line (a newline would submit early)."""
    repos = (
        "Your repo is cloned here at the branch you had pushed; commit and push"
        " as usual."
        if has_repos
        else (
            "Clone the repos you need as direct children of this folder (gh is"
            " signed in), so magent can report unpushed work when you move back."
        )
    )
    return (
        f"{name}: magent moved you from {from_host} to the Linux machine"
        f" {node.host}, where you run as {node.user}. Your history came with you;"
        " background agents, shells and timers from before the move are gone, and"
        f" so are the old machine's files, paths and browser. Your folder is {cwd}."
        f" {repos} First check which of your tools work here and say plainly what"
        " is missing, then restart what you need and continue your open work."
        f" Anything that needs a browser: write it to {cwd}/NEEDS-BROWSER.md and"
        " go on."
    )


# What a freshly resumed session may ask before it reaches its prompt, and
# the keys that answer it. Checked in order against the pane's text; each is
# a dialog nobody is at the node to answer. Anything else on screen is left
# alone and reported.
# ``(text that names the dialog, the option to choose, keys when the option or
# the cursor cannot be found)``. An empty option means the keys are the whole
# answer. The trust prompt opens on "No, exit": a bare Enter closes the chat.
_DIALOG_ANSWERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("esc to continue without", "", ("Escape",)),
    ("Resume from summary", "full session", ("Down", "Enter")),
    ("trust this folder", "Yes, I trust", ("Down", "Enter")),
    ("Do you trust the files", "Yes", ("Enter",)),
    ("Make auto mode your default", "", ("Down", "Enter")),
)
_CURSOR = "\u276f"
_CURSOR_REACH = 6


def option_keys(pane: str, option: str) -> tuple[str, ...] | None:
    """The keys that move a menu's cursor onto the line holding ``option``
    and confirm it, or None when the option or the cursor is not on screen."""
    lines = pane.splitlines()
    wanted = [i for i, line in enumerate(lines) if option.lower() in line.lower()]
    if not wanted:
        return None
    target = wanted[-1]
    near = range(
        max(0, target - _CURSOR_REACH), min(len(lines), target + _CURSOR_REACH + 1)
    )
    cursor = [i for i in near if lines[i].lstrip().startswith(_CURSOR)]
    if not cursor:
        return None
    at = min(cursor, key=lambda i: abs(i - target))
    step = "Down" if target > at else "Up"
    return (*([step] * abs(target - at)), "Enter")


def dialog_answer(pane: str) -> tuple[str, tuple[str, ...]] | None:
    """``(what it is, keys)`` for a known start-up dialog on ``pane``."""
    low = pane.lower()
    for needle, option, fallback in _DIALOG_ANSWERS:
        if needle.lower() in low:
            keys = option_keys(pane, option) if option else None
            return needle, keys or fallback
    return None


def settle(
    node: Node,
    sid: str,
    message: str,
    *,
    timeout_s: float = SETTLE_TIMEOUT_S,
    poll_s: float = SETTLE_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, list[str]]:
    """Answer the start-up dialogs of the session just started, then type
    ``message`` once its prompt is idle. ``(SENT / UNSENT / EXITED, what was
    answered)``: EXITED when the session is gone from the node (its command
    ended), UNSENT when its prompt never came up in time. Never raises for a
    node that stops answering: the caller names the command that sends the
    message."""
    from magent import remote_mux  # in-body: ssh

    seen: list[str] = []
    presses = 0
    deadline = clock() + timeout_s
    idle_reads = 0
    while clock() < deadline:
        sleep(poll_s)
        pane = remote_mux.capture_pane(node, sid)
        if pane is None:
            # No pane: the session ended, or the node did not answer. Only a
            # node that says "no such session" is an exit.
            if remote_mux.has_session(node, sid) is False:
                return EXITED, seen
            continue
        answer = dialog_answer(pane)
        if answer is not None and presses < _DIALOG_PRESSES_MAX:
            what, keys = answer
            presses += 1
            idle_reads = 0
            if remote_mux.send_keys(node, sid, list(keys)):
                seen.append(f"answered: {what}")
            continue
        state = fleet.classify_state(pane)
        if state != "idle":
            idle_reads = 0
            continue
        # Two idle reads in a row: a pane between two dialogs reads idle once.
        idle_reads += 1
        if idle_reads < 2:
            continue
        if not remote_mux.send_text(node, sid, message):
            return UNSENT, seen
        sleep(1.0)
        return (SENT if remote_mux.send_keys(node, sid, ["Enter"]) else UNSENT), seen
    return UNSENT, seen


def _local_session_state(sid: str) -> str | None:
    """The local pane's state (``idle``/``busy``/``dialog``/...), or None when
    no local session of that name is live."""
    from magent import psmux  # in-body: a leaf, kept beside its use

    binary = psmux.find_psmux()
    if not binary or sid not in psmux.live_sessions([sid], binary):
        return None
    capture = psmux.read_pane(sid, psmux=binary)
    return "unknown" if capture.timed_out else fleet.classify_state(capture.text)


def move_out(
    config_path: str | None,
    query: str,
    nick: str,
    *,
    account: str | None = None,
    allow_dirty: bool = False,
    force: bool = False,
    dry_run: bool = False,
    window: bool = True,
    say: Callable[[str], None] | None = None,
) -> MoveOut:
    """Move the chat ``query`` from this PC to node ``nick``. See the module
    docstring for the order; every refusal comes before anything is stopped,
    copied or written."""
    from magent import launch, nodes, projects, psmux, remote_mux
    from magent.config import account_refusal
    from magent.sessions import is_ide_tool

    tell = say or (lambda _text: None)
    cfg = load_config(config_path)
    proj = find_project(cfg, query)
    name = nodes.project_name(proj)
    sid = nodes.node_sid(proj)
    back = f"magent move {name} --to local"
    if is_cloud(proj):
        raise _refuse(
            "conflict", f"{name} is a cloud session; it has no node to move to"
        )
    if runs_on_node(proj):
        raise _refuse(
            "conflict",
            f"{name} already runs on @{proj.node}; bring it home first",
            next_cmd=back,
        )
    if proj.host:
        raise _refuse("conflict", f"{name} is an ssh-host project (host {proj.host})")
    if is_ide_tool(proj.tool or cfg.settings.default_tool):
        raise _refuse("conflict", f"{name} opens an editor, not an agent")
    if proj.needs_local_browser:
        raise _refuse(
            "conflict",
            f"{name} needs this PC's browser (needsLocalBrowser), and a node has"
            " none; it stays here",
            reason="needs_local_browser",
        )
    bad = account_refusal("--account", account)
    if bad:
        raise _refuse("invalid_request", bad)
    node = _node(cfg, nick)
    use_account = account or proj.node_account or node.account
    moved = dataclasses.replace(
        proj, node=node.nick, node_account=account or proj.node_account
    )
    check = f"magent node check {node.nick}"

    # What the node says, before anything here changes.
    try:
        sample = remote_mux.sample(node)
    except remote_mux.RemoteError as exc:
        raise _refuse(
            "unavailable",
            f"@{node.nick} ({node.target}) did not answer: {launch._node_error_text(exc)}",
            next_cmd=check,
        ) from exc
    live = remote_mux.list_sessions(node)
    load = node_load(node, sample, live)
    tell(
        f"@{node.nick}: load {load.load1:.1f} on {load.nproc} cores,"
        f" {load.mem_avail_mb // 1024} of {load.mem_total_mb // 1024} GB free,"
        f" {load.chats} chat(s)"
        + (f" of {load.max_chats}" if load.max_chats is not None else "")
    )
    full = launch.node_cap_refusal(node, sid, live)
    if full is not None:
        raise _refuse("conflict", full, next_cmd="magent node list", reason="node_full")
    loaded = load_refusal(load)
    if loaded is not None and not force:
        raise _refuse(
            "conflict",
            f"@{node.nick} is too busy for another chat: {loaded}",
            next_cmd=f"magent move {name} --to {node.nick} --force",
            reason="node_busy",
        )
    if use_account:
        ready = remote_mux.account_check(node, use_account)
        if ready.state != "ready":
            raise _refuse(
                "unavailable",
                f"account {use_account} cannot start a chat on @{node.nick}:"
                f" {ready.detail or ready.state}",
                next_cmd=ready.fix or check,
                reason=f"account_{ready.state}",
            )
    elif sample.claude_auth is False:
        raise _refuse(
            "unavailable",
            f"@{node.nick} has no Claude sign-in: no account is set for it and it"
            " holds no subscription token",
            next_cmd=f"magent node account {node.nick} <account>",
            reason="no_account",
        )

    # What this PC holds.
    local_dir = launch._node_project_dir(cfg, proj)
    conv = find_conversation(proj, local_dir, home=Path.home())
    if local_dir is None and conv is None:
        raise _refuse(
            "not_found",
            f"{name}: its folder is not on this PC and no conversation of it was"
            " found, so there is nothing to move",
        )
    try:
        states = launch.node_git_states(cfg, moved)
        files: tuple[Path, ...] = ()
        notes: tuple[str, ...] = ()
        if not states and local_dir is not None:
            files, notes = nodes.chat_folder_files(local_dir)
        recipe = launch.node_recipe(cfg, moved, node, states, chat_files=files)
    except (OSError, ValueError, remote_mux.RemoteError) as exc:
        raise _refuse("invalid_request", f"{name} cannot be placed: {exc}") from exc
    refusals = [
        why
        for state in states
        if (why := nodes.refusal_for(state, allow_dirty=allow_dirty))
    ]
    if refusals:
        raise _refuse(
            "conflict",
            "; ".join(refusals),
            next_cmd=f"magent move {name} --to {node.nick} --allow-dirty",
            reason="tree_not_pushed",
        )
    clash = launch.node_folder_refusal(cfg, moved)
    if clash is not None:
        raise _refuse("conflict", clash)
    state = _local_session_state(sid)
    if state == "busy" and not force:
        raise _refuse(
            "conflict",
            f"{name} is in the middle of a turn here; moving now would cut it",
            next_cmd=f"magent move {name} --to {node.nick} --force",
            reason="busy",
        )

    out = MoveOut(
        chat=name,
        session=sid,
        node=node.nick,
        target=node.target,
        remote_root=recipe.remote_root,
        account=use_account,
        conversation=conv.session_id if conv else None,
        load=load,
        dry_run=dry_run,
        watch=f"ssh -t {node.target} tmux -L {remote_mux.SOCKET} attach -t '={sid}'",
    )
    for note in (*notes, *recipe.warnings):
        out.steps.append(Step("copy", "warn", note))
    if dry_run:
        out.steps.append(
            Step(
                "plan",
                "ok",
                f"{len(recipe.repos)} repo(s) cloned, {len(recipe.push_files)}"
                f" file(s) copied, conversation {out.conversation or 'none (starts fresh)'}",
            )
        )
        return out

    # From here on things change. The local session first: one conversation
    # must never be written from two machines.
    if state is not None:
        tell(f"stopping {sid} on this PC")
        _stopped, still = psmux.stop_sessions([sid])
        if still:
            raise _refuse(
                "unavailable",
                f"{sid} is still running here after the stop; nothing was moved",
                next_cmd=f"magent down {name}",
            )
        out.steps.append(Step("stop-local", "ok", sid))
    if conv is not None:
        tell(
            f"copying conversation {conv.session_id} ({conv.transcript.stat().st_size // 2**20} MB)"
        )
        with tempfile.TemporaryDirectory(prefix="magent-move-") as tmp:
            try:
                _stage(conv, Path(tmp))
                installed = remote_mux.install_transcripts(
                    node,
                    recipe.remote_root,
                    Path(tmp),
                    timeout_s=remote_mux.BRING_UP_TIMEOUT_S,
                )
            except (OSError, ValueError, remote_mux.RemoteError) as exc:
                raise _refuse(
                    "unavailable",
                    f"the conversation did not reach @{node.nick}:"
                    f" {launch._node_error_text(exc)}; {name} was stopped here and"
                    " is otherwise untouched",
                    next_cmd=f"magent up {name}",
                ) from exc
        out.steps.append(Step("conversation", "ok", installed.landed))
        if installed.note:
            out.steps.append(Step("conversation", "warn", installed.note))
    else:
        out.steps.append(
            Step("conversation", "skip", "none found on this PC; the chat starts fresh")
        )

    tell(f"starting {sid} on @{node.nick}")
    outcome = launch.bring_up_node_project(
        cfg,
        moved,
        allow_dirty=allow_dirty,
        window=window,
        resume_id=conv.session_id if conv else None,
        chat_files=files,
    )
    if not outcome.ok:
        raise _refuse(
            "unavailable",
            f"{name} did not start on @{node.nick}: {outcome.error or 'see nodes.log'};"
            " the config is unchanged, so it still runs here",
            next_cmd=f"magent up {name}",
        )
    out.window = outcome.title
    for warning in outcome.warnings:
        out.steps.append(Step("start", "warn", warning))
    out.steps.append(
        Step(
            "start",
            "ok",
            "attached to the session already running there"
            if outcome.attached_existing
            else f"{sid} on @{node.nick}"
            + (f" as account {use_account}" if use_account else ""),
        )
    )
    if not outcome.attached_existing:
        entry = nodes.read_node_map().get(name)
        cwd = (entry.cwd if entry else "") or recipe.remote_root
        message = handoff_text(
            name=name,
            node=node,
            cwd=cwd,
            has_repos=bool(recipe.repos),
            from_host=socket.gethostname(),
        )
        tell("waiting for its prompt (answering start-up dialogs)")
        result, seen = settle(node, sid, message)
        for what in seen:
            out.steps.append(Step("dialog", "ok", what))
        if result == EXITED:
            # Nothing runs there: drop the placement the bring-up recorded, so
            # the chat is where the (unchanged) config says it is -- here.
            with contextlib.suppress(OSError, ValueError):
                nodes.update_node_map(name, None)
            raise _refuse(
                "unavailable",
                f"{name} started on @{node.nick} and exited at once (its command"
                " ended); the config is unchanged, so it still runs here",
                next_cmd=f"magent node check {node.nick}",
                reason="exited",
            )
        out.handoff_sent = result == SENT
        out.steps.append(
            Step("handoff", "ok", "the chat was told it moved")
            if out.handoff_sent
            else Step(
                "handoff",
                "warn",
                f"its prompt did not come up in {SETTLE_TIMEOUT_S:.0f}s, so it was"
                f" not told it moved; look with `magent peek {name}`, then tell it"
                f" with `magent send {name} ...`",
            )
        )
    try:
        projects.set_node(
            config_path, name, node.nick, account=account or proj.node_account
        )
        out.steps.append(Step("config", "ok", f'"node": "{node.nick}"'))
    except WireError as exc:
        out.steps.append(
            Step(
                "config",
                "warn",
                f'{name} runs on @{node.nick} but "node" was not written'
                f" ({exc.message}); run: magent config set {name} node {node.nick}",
            )
        )
    if conv is not None:
        moves = read_moves()
        moves[name] = {
            "store": str(conv.folder),
            "session": conv.session_id,
            "node": node.nick,
        }
        _write_moves(moves)
    launch._keep_node_sync(load_config(config_path), config_path)
    return out


# --- move back -----------------------------------------------------------------


def _held(cfg: MagentConfig, proj: ProjectConfig) -> tuple[str, NodeMapEntry]:
    from magent import nodes  # in-body: nodes is heavy

    name = nodes.project_name(proj)
    try:
        entries = nodes.load_node_map_strict()
    except (OSError, ValueError) as exc:
        raise _refuse(
            "unavailable",
            f"the node map cannot be read ({type(exc).__name__}); nothing was touched",
            next_cmd=f"magent move {name} --to local",
        ) from exc
    found = nodes.placement_of(proj, entries)
    if found is None:
        raise _refuse(
            "not_found",
            f"{name} is not placed on a node (nothing in the node map)",
            next_cmd=f"magent config set {name} node none",
            reason="not_placed",
        )
    return found


def _repos(node: Node, held: NodeMapEntry, *, push: bool) -> list[NodeRepo]:
    from magent import remote_mux  # in-body: ssh

    try:
        statuses: Sequence[RepoStatus] = remote_mux.repo_status(
            node, held.remote_root, timeout_s=remote_mux.PROBE_TIMEOUT_S * 3
        )
    except (ValueError, remote_mux.RemoteError):
        return []
    repos: list[NodeRepo] = []
    for status in statuses:
        if not status.head:
            continue
        pushed, said = False, ""
        # Unknown (no upstream to count against) is tried too: git's own
        # answer is the report.
        if push and status.unpushed != 0:
            pushed, said = remote_mux.push_repo(node, status.remote_dir)
        repos.append(
            NodeRepo(
                remote_dir=status.remote_dir,
                branch=status.branch,
                head=status.head[:12],
                dirty=status.dirty,
                unpushed=0 if pushed else status.unpushed,
                pushed=pushed,
                push_said=said,
            )
        )
    return repos


def move_back(
    config_path: str | None,
    query: str,
    *,
    push: bool = False,
    start: bool = False,
    force: bool = False,
    say: Callable[[str], None] | None = None,
) -> MoveBack:
    """Bring the chat ``query`` home from its node. Nothing is stopped or
    cleared until the last pull came back; ``force`` goes on with what was
    already pulled when the node does not answer."""
    from magent import control, env, launch, node_sync, nodes, projects, remote_mux
    from magent.sessions import claude

    tell = say or (lambda _text: None)
    cfg = load_config(config_path)
    proj = find_project(cfg, query)
    name = nodes.project_name(proj)
    again = f"magent move {name} --to local"
    if (
        not runs_on_node(proj)
        and nodes.placement_of(proj, nodes.read_node_map()) is None
    ):
        raise _refuse("conflict", f"{name} already runs on this PC", reason="local")
    key, held = _held(cfg, proj)
    back = MoveBack(chat=name, session=held.sid, node=held.nick, conversation=None)
    try:
        node: Node | None = nodes.node_for_nick(
            cfg, held.nick, local_user=env.local_username()
        )
    except nodes.NodeConfigError:
        node = None

    tell(f"pulling {held.sid} from @{held.nick} one last time")
    try:
        pulled = node_sync.final_pull(cfg, key, local_user=env.local_username())
        if pulled is None:
            raise _refuse(
                "conflict",
                f"{name}'s placement changed under the pull; nothing was touched",
                next_cmd=again,
            )
        back.steps.append(Step("pull", "ok", f"@{held.nick}"))
    except MoveError:
        raise
    except (LockHeld, OSError, ValueError, remote_mux.RemoteError) as exc:
        text = (
            launch._node_error_text(exc)
            if isinstance(exc, remote_mux.RemoteError)
            else type(exc).__name__
        )
        if not force:
            raise _refuse(
                "unavailable",
                f"the last pull from @{held.nick} failed ({text}); nothing was"
                " stopped or cleared",
                next_cmd=f"{again} --force",
                reason="pull_failed",
            ) from exc
        back.steps.append(
            Step("pull", "warn", f"failed ({text}); using what was already pulled")
        )
    try:
        back.conversation = nodes.latest_transcript_id(held.nick, held.sid)
    except OSError as exc:
        raise _refuse(
            "unavailable",
            f"the pulled conversations cannot be listed ({type(exc).__name__});"
            " nothing was stopped or cleared",
            next_cmd=again,
        ) from exc

    if node is not None:
        back.repos = _repos(node, held, push=push)
        for repo in back.repos:
            if repo.pushed:
                back.steps.append(
                    Step("push", "ok", f"{repo.remote_dir}: {repo.push_said}")
                )
            elif push and repo.push_said:
                back.steps.append(
                    Step("push", "warn", f"{repo.remote_dir}: {repo.push_said}")
                )
        killed = remote_mux.kill_session(node, held.sid)
        if killed is None and not force:
            raise _refuse(
                "unavailable",
                f"{held.sid} could not be stopped on @{held.nick}; nothing was cleared",
                next_cmd=f"{again} --force",
                reason="stop_failed",
            )
        back.steps.append(
            Step(
                "stop",
                "ok" if killed is not None else "warn",
                {
                    True: "stopped",
                    False: "was not running",
                    None: "may still be running",
                }[killed]
                + f" on @{held.nick}",
            )
        )
    else:
        back.steps.append(
            Step(
                "stop",
                "warn",
                f"@{held.nick} is no longer in settings.nodes; not stopped",
            )
        )

    mirror = nodes.transcripts_dir(held.nick, held.sid)
    local_dir = launch._node_project_dir(cfg, proj)
    dests: list[Path] = []
    recorded = read_moves().get(name, {}).get("store")
    if recorded and Path(recorded).is_dir():
        # Where the conversation was read from when it left (an aswap
        # profile's store, for a chat started through `aswap run`).
        dests.append(Path(recorded))
    elif local_dir is not None:
        dests.append(claude._projects_dir(None, str(local_dir)))
    if mirror.is_dir() and dests:
        for dest in dests:
            try:
                replaced = remote_mux.copy_mirror(mirror, dest)
            except OSError as exc:
                raise _refuse(
                    "unavailable",
                    f"the conversation could not be installed into {dest}"
                    f" ({type(exc).__name__}); {name} is stopped on @{held.nick} and"
                    " still placed there",
                    next_cmd=again,
                ) from exc
            back.installed.append(str(dest))
            back.steps.append(
                Step("install", "ok", f"{dest} ({len(replaced)} file(s) updated)")
            )
    else:
        back.steps.append(
            Step(
                "install",
                "skip",
                "nothing was pulled from the node"
                if not mirror.is_dir()
                else "no local folder or store to install into",
            )
        )
    try:
        nodes.update_node_map(key, None)
    except (OSError, ValueError) as exc:
        raise _refuse(
            "unavailable",
            f"{name}'s placement could not be cleared ({type(exc).__name__})",
            next_cmd=again,
        ) from exc
    if runs_on_node(proj):
        try:
            projects.set_node(config_path, name, None)
            back.steps.append(Step("config", "ok", '"node" removed'))
        except WireError as exc:
            back.steps.append(
                Step(
                    "config",
                    "warn",
                    f'"node" was not removed ({exc.message}); run:'
                    f" magent config set {name} node none",
                )
            )
    moves = read_moves()
    if moves.pop(name, None) is not None:
        _write_moves(moves)

    back.resume = (
        f"claude --resume {back.conversation}" if back.conversation else "claude"
    )
    left = [
        r for r in back.repos if r.dirty or (r.unpushed or 0) > 0 or r.unpushed is None
    ]
    if left and node is not None:
        back.steps.append(
            Step(
                "work-left",
                "warn",
                f"{len(left)} tree(s) on @{held.nick} hold work that is not on"
                " origin (listed below); it stays on the node until it is"
                " committed and pushed there: "
                f"ssh -t {node.target}",
            )
        )
    if start:
        try:
            started = control.start(config_path, [held.sid])
        except WireError as exc:
            back.steps.append(
                Step("start", "warn", f"{exc.message}; run: magent up {name}")
            )
        else:
            back.started = bool(started.started or started.already_live)
            why = "; ".join(f.reason for f in started.failed)
            back.steps.append(
                Step("start", "ok", "running on this PC")
                if back.started
                else Step(
                    "start", "warn", f"{why or 'not started'}; run: magent up {name}"
                )
            )
    return back
