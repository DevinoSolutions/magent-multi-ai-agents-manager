"""Only the session picker reads the local session snapshot; only serve writes it.

DECISION-20 rule 4. The snapshot (~/.magent/nodes/local/sessions.json) can be
up to 20 s behind the truth. That is fine for a list you pick from, and wrong
for anything that decides a kill or reports state: `status`, `down`, the menu
and `sessions --json` stay on `psmux.live_sessions`. A second reader would be a
second answer to "which sessions are live", the exact drift the one-sweep law
exists to prevent.

The scan is an AST walk over src/, so a call inside a function body counts,
and so does a call through an import alias (`from magent.nodes import
read_sessions as rs; rs(NODE_LOCAL)`). Its blind spots are the nick passed
through a variable (`nick = NODE_LOCAL; read_sessions(nick)`), the function
reached by name at run time (`getattr(nodes, "read_sessions")`), and a module
alias's function bound to a second name (`rs = nodes.read_sessions`);
test_the_scan_is_not_vacuous pins every spelling it does catch.
"""

from __future__ import annotations

import ast
from pathlib import Path

import magent

_SRC = Path(magent.__file__).resolve().parent


def _is_local_nick(node: ast.expr) -> bool:
    """`NODE_LOCAL`, `config.NODE_LOCAL`, or the literal it stands for."""
    if isinstance(node, ast.Name):
        return node.id == "NODE_LOCAL"
    if isinstance(node, ast.Attribute):
        return node.attr == "NODE_LOCAL"
    return isinstance(node, ast.Constant) and node.value == "local"


def _calls_with_local_nick(source: str, func: str) -> int:
    """How many calls to ``func`` in ``source`` name the local nick -- under its
    own name or any name an ``import ... as`` gave it."""
    tree = ast.parse(source)
    names = {func}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(
                a.asname for a in node.names if a.name == func and a.asname is not None
            )
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if isinstance(callee, ast.Attribute):
            name = callee.attr
        elif isinstance(callee, ast.Name):
            name = callee.id
        else:
            continue
        if name not in names:
            continue
        nicks = [*node.args[:1], *(k.value for k in node.keywords if k.arg == "nick")]
        count += sum(_is_local_nick(n) for n in nicks)
    return count


def _modules_calling(func: str) -> set[str]:
    return {
        path.relative_to(_SRC).as_posix()
        for path in sorted(_SRC.rglob("*.py"))
        if _calls_with_local_nick(path.read_text(encoding="utf-8"), func)
    }


def test_the_session_picker_is_the_only_reader_of_the_local_snapshot():
    assert _modules_calling("read_sessions") == {"cli/session_picker.py"}


def test_serve_is_the_only_writer_of_the_local_snapshot():
    """Strictly: only upload_server NAMES the local snapshot's path. That is
    wider than "writes": a raw `sessions_path(NODE_LOCAL).read_text()` reader
    that bypasses `read_sessions` is caught here too."""
    assert _modules_calling("sessions_path") == {"upload_server.py"}


def test_the_scan_is_not_vacuous():
    # Every direct spelling of a local read is caught...
    assert (
        _calls_with_local_nick("nodes.read_sessions(NODE_LOCAL)", "read_sessions") == 1
    )
    assert (
        _calls_with_local_nick(
            "nodes.read_sessions(config.NODE_LOCAL)", "read_sessions"
        )
        == 1
    )
    assert _calls_with_local_nick("read_sessions('local')", "read_sessions") == 1
    assert (
        _calls_with_local_nick("read_sessions(nick=NODE_LOCAL)", "read_sessions") == 1
    )
    aliased = "from magent.nodes import read_sessions as rs\nrs(NODE_LOCAL)\n"
    assert _calls_with_local_nick(aliased, "read_sessions") == 1
    # ...and so is a raw read through the path, which the writer pin covers.
    raw = "nodes.sessions_path(NODE_LOCAL).read_text(encoding='utf-8')"
    assert _calls_with_local_nick(raw, "sessions_path") == 1
    # ...and a node's own snapshot is not.
    assert (
        _calls_with_local_nick("nodes.read_sessions(node.nick)", "read_sessions") == 0
    )
