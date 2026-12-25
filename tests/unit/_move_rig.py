"""A fake world for ``magent move`` tests: a config with one pool node and one
non-git chat folder, a local conversation, and every call that would reach a
node or a local terminal replaced by a recorder.

No ssh, no psmux: ``remote_mux.sample/list_sessions/account_check/
install_transcripts/capture_pane/send_keys/send_text/has_session/kill_session/
repo_status/push_repo``, ``launch.bring_up_node_project``,
``launch._keep_node_sync``, ``node_sync.final_pull`` and ``psmux.find_psmux``
are patched. Every effect lands in ``Rig.calls`` in the order it happened;
everything else (config reads and writes, the node map, ``moves.json``, the
conversation copy) is the real code on the tmp home.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from magent import launch, node_sync, nodes, psmux, remote_mux
from magent.config import SCHEMA_VERSION
from magent.nodes import LoadSample, NodeMapEntry, RepoStatus
from magent.sessions import claude

CONV_ID = "5f0c2a4e-8b1d-4c3e-9a7f-1234567890ab"
OLDER_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
NAME = "notes"
NICK = "second"

# What a mutation looks like in ``Rig.calls``: a refusal leaves none of them.
MUTATING = frozenset(
    {"install", "bring_up", "settle", "stop", "kill", "push", "final_pull"}
)


def healthy(**changes: Any) -> LoadSample:
    base: dict[str, Any] = {
        "ts": 1.0,
        "nproc": 4,
        "load1": 0.5,
        "load5": 0.5,
        "load15": 0.5,
        "mem_total_mb": 16000,
        "mem_avail_mb": 8000,
        "my_sessions": 0,
        "claude_auth": True,
    }
    base.update(changes)
    return LoadSample(**base)


def remote_error(text: str = "ssh: connect refused") -> remote_mux.RemoteError:
    return remote_mux.RemoteError(255, text, ("ssh", "box-second"))


@dataclass
class Rig:
    cfg: Path
    folder: Path
    store: Path
    transcript: Path
    calls: list[tuple[str, Any]] = field(default_factory=list)
    sample: LoadSample | Exception = field(default_factory=healthy)
    live: list[str] | None = field(default_factory=list)
    account: remote_mux.AccountCheck | None = None
    bring_up: launch.NodeBringUpOutcome | None = None
    pull: object | Exception = "pulled"
    killed: bool | None = True
    repos: list[RepoStatus] = field(default_factory=list)
    pushed: tuple[bool, str] = (True, "pushed")
    installed_names: list[str] = field(default_factory=list)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def mutations(self) -> list[str]:
        return [name for name in self.names() if name in MUTATING]

    def config(self) -> dict[str, Any]:
        return json.loads(self.cfg.read_text(encoding="utf-8"))

    def project(self) -> dict[str, Any]:
        return self.config()["projects"][0]

    def place_on_node(self, nick: str = NICK) -> NodeMapEntry:
        """Record the chat as running on ``nick`` the way a bring-up does."""
        held = NodeMapEntry(
            nick=nick,
            sid=NAME,
            placed_ts=1.0,
            attached_existing=False,
            remote_root=f"~/magent/{NAME}",
            target=f"demo@box-{nick}",
            cwd=f"/home/demo/magent/{NAME}",
        )
        nodes.update_node_map(NAME, held)
        return held

    def mirror(self, *, conv_id: str = CONV_ID, body: str = "{}\n") -> Path:
        """A pulled copy of the node's conversation, where the sync daemon
        mirrors it."""
        folder = nodes.transcripts_dir(NICK, NAME)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{conv_id}.jsonl").write_text(body, encoding="utf-8")
        return folder


def write_config(
    path: Path,
    folder: Path,
    *,
    node: dict[str, Any] | None = None,
    project: dict[str, Any] | None = None,
    nodes_block: dict[str, Any] | None = None,
) -> None:
    pool = nodes_block or {NICK: {"host": "box-second", "user": "demo", **(node or {})}}
    body = {
        "version": SCHEMA_VERSION,
        "settings": {"nodes": pool},
        "projects": [{"path": str(folder), **(project or {})}],
    }
    path.write_text(json.dumps(body, indent=2), encoding="utf-8")


def make_rig(
    tmp_path: Path,
    monkeypatch: Any,
    *,
    node: dict[str, Any] | None = None,
    project: dict[str, Any] | None = None,
    nodes_block: dict[str, Any] | None = None,
) -> Rig:
    folder = tmp_path / "work" / NAME
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("hello", encoding="utf-8")
    store = (
        claude.default_config_dir()
        / "projects"
        / claude.encode_claude_project_path(str(folder))
    )
    store.mkdir(parents=True)
    transcript = store / f"{CONV_ID}.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")
    cfg = tmp_path / "magent.config.json"
    write_config(cfg, folder, node=node, project=project, nodes_block=nodes_block)
    rig = Rig(cfg=cfg, folder=folder, store=store, transcript=transcript)
    _install(rig, monkeypatch)
    return rig


def _install(rig: Rig, monkeypatch: Any) -> None:
    def note(name: str, detail: Any = None) -> None:
        rig.calls.append((name, detail))

    def sample(node):
        note("sample", node.nick)
        if isinstance(rig.sample, Exception):
            raise rig.sample
        return rig.sample

    def list_sessions(node):
        note("list_sessions", node.nick)
        return rig.live

    def account_check(node, account):
        note("account_check", account)
        return rig.account or remote_mux.AccountCheck(
            account, "ready", detail="2.1.358 (Claude Code)"
        )

    def install(node, remote_root, source, *, timeout_s):
        rig.installed_names = sorted(p.name for p in Path(source).iterdir())
        note("install", {"remote_root": remote_root, "files": rig.installed_names})
        return remote_mux.InstalledTranscripts(landed="~/.claude/projects/x")

    def bring_up(config, proj, **kwargs):
        note("bring_up", kwargs)
        return rig.bring_up or launch.NodeBringUpOutcome(
            ok=True, sid=NAME, node=NICK, title=NAME
        )

    def final_pull(config, name, **kwargs):
        note("final_pull", name)
        if isinstance(rig.pull, Exception):
            raise rig.pull
        return rig.pull

    def kill_session(node, sid):
        note("kill", sid)
        return rig.killed

    def repo_status(node, remote_root, *, timeout_s):
        note("repo_status", remote_root)
        return list(rig.repos)

    def push_repo(node, remote_dir):
        note("push", remote_dir)
        return rig.pushed

    monkeypatch.setattr(remote_mux, "sample", sample)
    monkeypatch.setattr(remote_mux, "list_sessions", list_sessions)
    monkeypatch.setattr(remote_mux, "account_check", account_check)
    monkeypatch.setattr(remote_mux, "install_transcripts", install)
    monkeypatch.setattr(remote_mux, "kill_session", kill_session)
    monkeypatch.setattr(remote_mux, "repo_status", repo_status)
    monkeypatch.setattr(remote_mux, "push_repo", push_repo)
    monkeypatch.setattr(launch, "bring_up_node_project", bring_up)
    monkeypatch.setattr(launch, "_keep_node_sync", lambda *a, **k: note("keep_sync"))
    monkeypatch.setattr(node_sync, "final_pull", final_pull)
    monkeypatch.setattr(psmux, "find_psmux", lambda: None)
    monkeypatch.setattr("magent.env.local_username", lambda: "demo")


def age(path: Path, seconds_ago: float) -> None:
    import time

    when = time.time() - seconds_ago
    os.utime(path, (when, when))


def repo(
    remote_dir: str,
    *,
    unpushed: int | None = 0,
    dirty: bool | None = False,
    head: str = "0123456789abcdef",
    branch: str = "main",
) -> RepoStatus:
    return RepoStatus(
        remote_dir=remote_dir, head=head, branch=branch, dirty=dirty, unpushed=unpushed
    )
