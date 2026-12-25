"""`magent move`, `magent node list` and `magent node check`.

`move` carries a chat to a pool node and back with its history; `node list`
and `node check` are what an agent reads before it places one. Every command
here takes `--json` (the `/api/v1` envelope, `wire.py`) and never asks a
question; a refusal names the next command to run (`error.details.next` in
JSON, a `next:` line on a terminal). The work is in `magent.node_move`,
`nodes` and `remote_mux`, imported in-body: the registration hub imports
every command module, and `magent --help` must not pay for ssh.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, NoReturn

import click

from magent import env, wire
from magent.cli.app import main
from magent.cli.config_io import _load_config_or_exit
from magent.cli.fleet_cmd import _stdout_safe
from magent.cli.node_cmd import node_group
from magent.paths import find_config
from magent.style import style

if TYPE_CHECKING:
    from collections.abc import Callable

    from magent.config import MagentConfig
    from magent.node_move import MoveBack, MoveOut, Step
    from magent.wire import WireError

LOCAL = "local"

_EXIT_FAILED = 1
_EXIT_REFUSED = 2
# A request that was understood and turned down: nothing changed.
_REFUSALS = frozenset({"invalid_request", "not_found", "conflict"})

_MARKS = {
    "ok": ("+", "green"),
    "warn": ("!", "yellow"),
    "skip": ("-", "white"),
    "fail": ("x", "red"),
}


def _emit(envelope: dict[str, object], code: int = 0) -> NoReturn:
    click.echo(json.dumps(envelope))
    sys.exit(code)


def _fail(exc: WireError, *, as_json: bool) -> NoReturn:
    code = _EXIT_REFUSED if exc.code in _REFUSALS else _EXIT_FAILED
    if as_json:
        _emit(wire.from_exc(exc), code)
    click.echo(f"  {style('x', fg='red', bold=True)} {exc.message}", err=True)
    nxt = exc.details.get("next")
    if nxt:
        click.echo(f"    next: {nxt}", err=True)
    sys.exit(code)


def _row(status: str, item: str, detail: str) -> None:
    mark, color = _MARKS.get(status, ("?", "white"))
    click.echo(
        f"  {style(mark, fg=color, bold=True)} {item:<12}  "
        f"{style(_stdout_safe(detail), dim=status in ('ok', 'skip'))}"
    )


def _print_steps(steps: list[Step]) -> None:
    for step in steps:
        _row(step.status, step.name, step.detail)


def _progress(as_json: bool) -> Callable[[str], None] | None:
    """Progress lines go to stderr, and only on a terminal run: stdout stays
    the result (one JSON object under --json)."""
    if as_json:
        return None

    def tell(text: str) -> None:
        click.echo(f"  {style('.', dim=True)} {_stdout_safe(text)}", err=True)

    return tell


def _print_out(out: MoveOut) -> None:
    head = "would move" if out.dry_run else "moved"
    click.echo(
        f"  {style(f'{head} {out.chat}', bold=True)} -> @{out.node} "
        f"{style(f'({out.target}:{out.remote_root})', dim=True)}"
    )
    _print_steps(out.steps)
    if out.dry_run:
        return
    click.echo()
    click.echo(f"  watch:  {out.watch}")
    click.echo(f"  read:   magent peek {out.chat}")
    click.echo(f"  push:   magent send {out.chat} <text>")
    click.echo(f"  back:   magent move {out.chat} --to {LOCAL}")


def _print_back(back: MoveBack) -> None:
    click.echo(f"  {style(f'{back.chat} is home', bold=True)} from @{back.node}")
    _print_steps(back.steps)
    for repo in back.repos:
        left = bool(repo.dirty) or repo.unpushed != 0
        state = ", ".join(
            part
            for part in (
                "uncommitted changes" if repo.dirty else "",
                "not known whether pushed"
                if repo.unpushed is None
                else (f"{repo.unpushed} commit(s) not pushed" if repo.unpushed else ""),
            )
            if part
        )
        _row(
            "warn" if left else "ok",
            "tree",
            f"{repo.remote_dir} at {repo.branch or '(detached)'} {repo.head}"
            + (f": {state}" if state else ": clean and pushed"),
        )
    if not back.started:
        click.echo()
        click.echo(f"  start:  magent up {back.chat}   (resumes with: {back.resume})")


@main.command("move")
@click.argument("chat")
@click.option(
    "--to",
    "dest",
    required=True,
    metavar="NICK|local",
    help="A node from settings.nodes, or 'local' to bring the chat home.",
)
@click.option(
    "--account",
    help="The aswap account the chat runs as on the node (default: the "
    "project's nodeAccount, else the node's account).",
)
@click.option(
    "--allow-dirty", is_flag=True, help="Move a git project with uncommitted work."
)
@click.option(
    "--force",
    is_flag=True,
    help="Move a chat mid-turn or onto a busy node; --to local: go on when the "
    "node does not answer.",
)
@click.option("--dry-run", is_flag=True, help="Check and plan; change nothing.")
@click.option("--no-window", is_flag=True, help="Do not open a terminal window.")
@click.option("--push", is_flag=True, help="--to local: git push the node's trees.")
@click.option("--start", is_flag=True, help="--to local: start the chat here after.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON envelope.")
@click.pass_context
def move_cmd(
    ctx: click.Context,
    chat: str,
    dest: str,
    account: str | None,
    *,
    allow_dirty: bool,
    force: bool,
    dry_run: bool,
    no_window: bool,
    push: bool,
    start: bool,
    as_json: bool,
) -> None:
    """Move CHAT to a node, or back here, with its history.

    To a node: the conversation on this PC is copied there and resumed by id,
    start-up dialogs are answered, the chat is told where it now runs, and the
    project's "node" is written to the config. Refused, with nothing changed,
    for a chat that needs this PC's browser (needsLocalBrowser), a node at its
    maxChats, a busy node, or an account the node cannot start (magent never
    signs in: the refusal names the `aswap login` command).

    --to local: one last pull, the session is stopped, the conversation is
    installed where Claude Code reads it here, and every working tree left on
    the node is listed with what is uncommitted or unpushed (--push pushes).

    Exit 0 done, 1 failed part-way (the output says what state things are in),
    2 refused with nothing changed.
    """
    from magent import node_move  # heavy subsystem: in-body per policy

    config_path = ctx.obj.get("config_path")
    tell = _progress(as_json)
    try:
        if dest == LOCAL:
            if account or allow_dirty or dry_run:
                raise node_move.MoveError(
                    "invalid_request",
                    "--account, --allow-dirty and --dry-run apply to a move to a node",
                )
            back = node_move.move_back(
                config_path,
                chat,
                push=push,
                start=start,
                force=force,
                say=tell,
            )
        else:
            if push or start:
                raise node_move.MoveError(
                    "invalid_request", "--push and --start apply to --to local"
                )
            out = node_move.move_out(
                config_path,
                chat,
                dest,
                account=account,
                allow_dirty=allow_dirty,
                force=force,
                dry_run=dry_run,
                window=not no_window,
                say=tell,
            )
    except wire.WireError as exc:
        _fail(exc, as_json=as_json)
    if dest == LOCAL:
        if as_json:
            _emit(wire.ok(back))
        _print_back(back)
        return
    if as_json:
        _emit(wire.ok(out))
    _print_out(out)


# --- node list / node check ------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class NodeSummary:
    """One pool node as `node list` reports it. ``chats`` are the sessions
    live on it now; every load field is None when it did not answer."""

    nick: str
    target: str
    os: str
    account: str | None
    max_chats: int | None
    reachable: bool
    chats: list[str]
    nproc: int | None = None
    load1: float | None = None
    mem_total_mb: int | None = None
    mem_avail_mb: int | None = None
    error: str = ""


def _summary(cfg: MagentConfig, nick: str) -> NodeSummary:
    from magent import launch, nodes, remote_mux  # heavy subsystem: in-body per policy

    entry = cfg.settings.nodes[nick]
    try:
        node = nodes.node_for_nick(cfg, nick, local_user=env.local_username())
    except nodes.NodeConfigError as exc:
        return NodeSummary(
            nick,
            entry.host,
            "linux",
            entry.account,
            entry.max_chats,
            False,
            [],
            error=str(exc),
        )
    base = NodeSummary(
        nick, node.target, "linux", node.account, node.max_chats, False, []
    )
    try:
        sample = remote_mux.sample(node)
    except remote_mux.RemoteError as exc:
        return dataclasses.replace(base, error=launch._node_error_text(exc))
    return dataclasses.replace(
        base,
        reachable=True,
        chats=sorted(remote_mux.list_sessions(node) or []),
        nproc=sample.nproc,
        load1=sample.load1,
        mem_total_mb=sample.mem_total_mb,
        mem_avail_mb=sample.mem_avail_mb,
    )


def _summaries(cfg: MagentConfig, nicks: list[str]) -> list[NodeSummary]:
    if not nicks:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(nicks))) as pool:
        return list(pool.map(lambda n: _summary(cfg, n), nicks))


@node_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON envelope.")
@click.pass_context
def node_list_cmd(ctx: click.Context, as_json: bool) -> None:
    """Every node: its ssh target, account, live chats against its cap, and
    its load and free memory right now (one ssh call per node)."""
    cfg = _load_config_or_exit(find_config(ctx.obj.get("config_path")), as_json=as_json)
    rows = _summaries(cfg, list(cfg.settings.nodes))
    if as_json:
        _emit(wire.ok(rows))
    if not rows:
        click.echo(
            "  no nodes -- add one: magent node add <host> --user <user> --no-setup"
        )
        return
    for row in rows:
        cap = f"/{row.max_chats}" if row.max_chats is not None else ""
        if row.reachable:
            state = (
                f"{len(row.chats)}{cap} chat(s)  load {row.load1:.1f}/{row.nproc}"
                f"  {(row.mem_avail_mb or 0) // 1024}/{(row.mem_total_mb or 0) // 1024}"
                " GB free"
            )
        else:
            state = style(f"no answer: {_stdout_safe(row.error)}", fg="red")
        click.echo(
            f"  {style('@' + row.nick, bold=True):<8} {row.target:<28} "
            f"{'account ' + row.account if row.account else 'token':<14} {state}"
        )
        for sid in row.chats:
            click.echo(f"      {style(sid, dim=True)}")


def _check_rows(cfg: MagentConfig, nick: str) -> list[dict[str, str]]:
    """`node check`'s rows for one node: `node doctor`'s, then the aswap
    account and the room for another chat. Every row that is not ok carries
    ``next``, the command that fixes it, when there is one to name."""
    # heavy subsystem: in-body per policy
    from magent import node_move, nodes, remote_mux
    from magent.cli import node_cmd

    rows: list[dict[str, str]] = []

    def add(status: str, item: str, detail: str, nxt: str = "") -> None:
        row = {"status": status, "item": item, "detail": detail}
        if nxt:
            row["next"] = nxt
        rows.append(row)

    try:
        node = nodes.node_for_nick(cfg, nick, local_user=env.local_username())
    except nodes.NodeConfigError as exc:
        add(
            "fail",
            "config",
            str(exc),
            "magent node add <host> --user <user> --no-setup",
        )
        return rows
    account = node.account
    for line in node_cmd._doctor_rows(node):
        if line.item == "reach":
            add("fail", "ssh", line.detail, f"ssh {node.target} true")
            return rows
        if line.item == "claude-auth" and account and line.status == "fail":
            add(
                "skip",
                line.item,
                f"no token file; chats run as aswap account {account}",
            )
            continue
        nxt = f"magent node setup {nick}" if line.status == "fail" else ""
        if line.item == "claude-auth" and line.status == "fail":
            nxt = f"magent node account {nick} <account>"
        add(line.status, line.item, line.detail, nxt)
    if account:
        check = remote_mux.account_check(node, account)
        add(
            "ok" if check.state == "ready" else "fail",
            "account",
            f"aswap account {account}: {check.detail or check.state}",
            "" if check.state == "ready" else check.fix,
        )
    else:
        add(
            "skip",
            "account",
            "none set; chats use the node's Claude token",
            f"magent node account {nick} <account>",
        )
    try:
        sample = remote_mux.sample(node)
    except remote_mux.RemoteError:
        return rows
    live = remote_mux.list_sessions(node)
    load = node_move.node_load(node, sample, live)
    busy = node_move.load_refusal(load)
    add(
        "warn" if busy else "ok",
        "load",
        f"{load.load1:.1f} on {load.nproc} cores, {load.mem_avail_mb // 1024} of"
        f" {load.mem_total_mb // 1024} GB free" + (f" -- {busy}" if busy else ""),
    )
    full = load.max_chats is not None and load.chats >= load.max_chats
    add(
        "warn" if full else "ok",
        "chats",
        f"{load.chats} running"
        + (
            f" of {load.max_chats} (maxChats)"
            if load.max_chats is not None
            else ", no cap"
        )
        + (" -- full" if full else ""),
        "magent move <chat> --to local" if full else "",
    )
    return rows


@node_group.command("check")
@click.argument("nick", required=False)
@click.option("--json", "as_json", is_flag=True, help="Print one JSON envelope.")
@click.pass_context
def node_check_cmd(ctx: click.Context, nick: str | None, as_json: bool) -> None:
    """Can NICK (or every node) take a chat: ssh, tmux, claude, git, the aswap
    account, load, memory and the chat cap.

    Read-only. Every failing row names the command that fixes it. Exit 0 when
    nothing failed, 1 when a check failed, 2 when NICK is not a node.
    """
    cfg = _load_config_or_exit(find_config(ctx.obj.get("config_path")), as_json=as_json)
    if nick is not None and nick not in cfg.settings.nodes:
        exc = wire.WireError(
            "not_found",
            f"no node {nick!r} in settings.nodes",
            {"next": "magent node list"},
        )
        _fail(exc, as_json=as_json)
    nicks = [nick] if nick is not None else list(cfg.settings.nodes)
    report: dict[str, list[dict[str, str]]] = {}
    if nicks:
        with ThreadPoolExecutor(max_workers=min(8, len(nicks))) as pool:
            report = dict(
                zip(nicks, pool.map(lambda n: _check_rows(cfg, n), nicks), strict=True)
            )
    failures = sum(1 for rows in report.values() for r in rows if r["status"] == "fail")
    if as_json:
        _emit(
            wire.ok({"failures": failures, "nodes": report}),
            _EXIT_FAILED if failures else 0,
        )
    if not nicks:
        click.echo(
            "  no nodes -- add one: magent node add <host> --user <user> --no-setup"
        )
        return
    for name, rows in report.items():
        click.echo(f"  {style('@' + name, bold=True)}")
        for row in rows:
            _row(row["status"], row["item"], row["detail"])
            if row.get("next") and row["status"] in ("fail", "warn"):
                click.echo(f"      next: {row['next']}")
    if failures:
        sys.exit(_EXIT_FAILED)
