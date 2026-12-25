"""Pure data + policy for running a project on a pool machine (a node).

What a node IS (``Node``), what running a project there NEEDS (``Recipe``:
repos, files to push, the auto-memory dir), and where node data lives on this
PC (``~/.magent/nodes/``). Everything that touches a node or runs git is
``remote_mux``. A leaf: never imports magent.cli, never spawns a process. Its
only I/O is files under ``NODES_DIR`` (the node map and the per-node
mirror), the map's sidecar lock, local stat()s, and nodes.log (via
``magent.log``, itself a leaf).
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import errno
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import reprlib
import socket
import stat
import stringprep
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from magent import fsutil
from magent.config import (
    _NODE_NICK_RE,
    NODE_AUTO,
    NODE_CLOUD,
    is_cloud,
    runs_on_node,
)
from magent.config_io import replace_retrying
from magent.json_depth import MAX_JSON_DEPTH, TOO_DEEP, nests_too_deep
from magent.lockfile import LockHeld, persistent_lock
from magent.log import get_logger
from magent.psmux import session_name
from magent.sessions import is_ide_tool
from magent.sessions.claude import encode_claude_project_path
from magent.titles import get_leaf_name

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Generator,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )

    from magent.config import MagentConfig, ProjectConfig

_log = get_logger("nodes")

# Everything node-shaped on this PC: the placement map, per-node snapshots and
# load history, pulled transcripts. Import-bound, so it is registered in
# tests/conftest.py's _IMPORT_BOUND_PATHS -- the env redirect is too late for it.
NODES_DIR = Path.home() / ".magent" / "nodes"
# Which node each project was placed on: {project: NodeMapEntry fields}.
# Machine state, like account-map.json -- the pin (`"node": "second"`) is
# config; where `"auto"` landed is not. Read through read_node_map (best
# effort) or load_node_map_strict (before a write); written only through PR-D's
# update_node_map (cross-process lock), which sits on write_node_map -- never a
# direct write_node_map call from a feature.
NODE_MAP_PATH = NODES_DIR / "node-map.json"


class NodeConfigError(ValueError):
    """A project cannot be resolved to a node: no pool entry, no placement, no user."""


@dataclass(frozen=True)
class Node:
    """A resolved pool machine: who magent logs in as, where, and under what root."""

    nick: str
    host: str
    user: str
    root: str
    # The aswap account every chat here runs as (None: the node's Claude
    # subscription token), and the most sessions magent starts here (None: no
    # cap). Defaulted, so every construction that predates them compiles.
    account: str | None = None
    max_chats: int | None = None

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}"


@dataclass(frozen=True)
class LocalGitState:
    """One LOCAL repo as git reports it (gathered by ``remote_mux``).

    ``ignored`` is ``git ls-files --others --ignored --exclude-standard
    --directory`` verbatim -- repo-relative, '/'-separated, a wholly ignored
    directory as one ``dir/`` entry. It is the raw material ``push_set`` picks
    from, carried here so this module never runs git itself.

    ``no_commits`` is an unborn HEAD: the branch is named but holds nothing
    yet, so there is nothing to push and nothing for the node to check out.
    Defaulted so every construction that predates it keeps compiling.
    """

    path: Path
    url: str
    branch: str
    dirty: bool
    unpushed: bool
    detached: bool
    ignored: tuple[str, ...] = ()
    no_commits: bool = False


@dataclass(frozen=True)
class RepoSpec:
    """One repo to clone-or-fetch on the node, and where."""

    url: str
    branch: str
    remote_dir: str


@dataclass(frozen=True)
class Recipe:
    """Everything needed to run one project somewhere else (master plan §3). The
    node backend consumes it; any future backend consumes the same Recipe."""

    project: str
    sid: str
    repos: tuple[RepoSpec, ...]
    push_files: tuple[Path, ...]
    memory_dir: Path | None
    remote_root: str
    warnings: tuple[str, ...] = ()
    # PR-D (C1): what the node backend needs beyond the §3 tuple. Defaulted, so
    # every construction that predates it still compiles. recipe_for sets
    # local_root: the project dir RESOLVED, and every push_files entry is
    # `relative_to` it (that relative path is where it lands under
    # remote_root). launch.node_recipe fills the command fields from
    # settings.tools, which this pure module never reads.
    local_root: Path | None = None
    tool: str = ""
    command: str = ""
    fresh_command: str | None = None
    # The aswap account the session runs as (the project's ``nodeAccount``,
    # else the node's ``account``); None runs the node's subscription token.
    account: str | None = None


@dataclass(frozen=True)
class LoadSample:
    """One ``sample.sh`` reading from a node."""

    ts: float
    nproc: int
    load1: float
    load5: float
    load15: float
    mem_total_mb: int
    mem_avail_mb: int
    my_sessions: int
    # Whether the node user holds the Claude subscription token a session
    # starts with (lib.sh's magent_claude_ready). None is unknown: a node
    # script or a load.jsonl row from before the field existed.
    claude_auth: bool | None = None


# What provisioning never copies to a node, whatever this PC's settings say
# (spec §7-8, D5). By exact name, in settings.env AND in every MCP server's env:
# a key or token would log the node in AS this PC (ANTHROPIC_CUSTOM_HEADERS can
# carry an auth header), and a non-Anthropic backend's switch or token
# (Bedrock, Vertex, Foundry) would override the node user's own login. Every
# other ANTHROPIC_* / CLAUDE_* entry (a model, a REMOTE base URL -- see
# PC_ENDPOINT_ENV for one that points at this PC) is user configuration and
# ships -- the value rule below still catches any of them that holds a
# credential.
NEVER_SHIPPED_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_VERTEX",
    }
)
# Settings that name a local credential program.
NEVER_SHIPPED_SETTINGS = ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport")
# settings.env entries that name an endpoint claude sends its requests (and so
# the node user's own bearer) through. A remote one ships as configured; one
# that points at this PC (a claude-code-router / LiteLLM on 127.0.0.1) would
# name the NODE's own port there, which any co-tenant can bind -- it stays
# behind, as does a value naming no host this can check.
PC_ENDPOINT_ENV = frozenset(
    {
        "ALL_PROXY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_FOUNDRY_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "all_proxy",
        "http_proxy",
        "https_proxy",
    }
)
# A Claude credential matched by VALUE, wherever it sits (sk-ant-api...,
# sk-ant-oat..., sk-ant-ort..., sk-ant-admin...): the name rules above cannot
# see one pasted under another name -- a hook command, an MCP server's env or
# header, an mcpOAuth entry. What holds one never ships; a note says where.
CLAUDE_CREDENTIAL_MARKER = "sk-ant-"
# This PC's own state-hook wiring (`magent hooks install`: an exe path or the
# module form). The node gets its own hook, state_hook.sh, instead.
LOCAL_STATE_HOOK_MARKERS = ("magent-state-hook", "magent.state_hook")
# ~/.claude/skills/synced holds claude.ai-managed copies; a node's claude
# syncs its own. The rest are tool droppings, never part of a skill.
SKILLS_EXCLUDED_TOP = frozenset({"synced"})
SKILLS_EXCLUDED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv"})
# Folders under the PC's home that hold keys and logins: ssh, gpg, AWS, Azure,
# gh, kubectl, docker. No skill lives in one, so nothing the skills walk
# reaches -- a folder or a single file, linked or not -- is read from inside one.
# Defence in depth, not containment: a link anywhere else still ships.
SECRET_HOME_DIRS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".config/gh",
    ".kube",
    ".docker",
)
# Secret-bearing FILE names, matched case-insensitively at any depth of the
# skills walk and on the name a link resolves to: the credential scan cannot
# see an ssh key, a TLS key or a git token, so these never ship by name.
SKILLS_SECRET_FILES = frozenset({".netrc", ".git-credentials"})
SKILLS_SECRET_FILE_PREFIXES = ("id_rsa", "id_ed25519")
SKILLS_SECRET_FILE_SUFFIXES = (".pem",)
# user_scope runs on every bring-up and holds every skill byte in memory: a
# stray asset must not be read whole ...
SKILL_FILE_MAX_BYTES = 8 * 1024 * 1024
# ... and the total is bounded too: past it a file stays behind, counted into
# one note (a later, smaller file may still fit).
SKILLS_MAX_TOTAL_BYTES = 64 * 1024 * 1024
# A link to a huge (non-home) tree must not make every bring-up walk it: the
# walk stops after this many directory entries, with one note.
SKILLS_MAX_ENTRIES = 20000


@dataclass(frozen=True)
class SkillFile:
    """One file under ~/.claude/skills: its '/'-separated relative path, its
    bytes, and whether it must stay executable on the node."""

    path: str
    data: bytes
    executable: bool


def _digest(value: object) -> str:
    """sha256 of ``value``'s canonical JSON; "" for an empty item, which
    node_apply reads as "nothing to ship"."""
    if not value:
        return ""
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class UserScope:
    """This PC's Claude Code user scope, as far as it ships to a node (spec
    §8). Built by ``user_scope`` from local files only; ``notes`` say what was
    left behind and why (never a value)."""

    settings: dict[str, object]
    mcp_servers: dict[str, object]
    mcp_oauth: dict[str, object]
    plugins: tuple[str, ...]
    marketplaces: dict[str, str]
    skills: tuple[SkillFile, ...]
    notes: tuple[str, ...] = ()
    # {node_apply step: error class} for each step fed by a PC file that did
    # not read. Unknown is not empty: the node leaves that step's item as it
    # is (U4), so the item's value above says nothing.
    unread: dict[str, str] = dataclasses.field(default_factory=dict)

    def digests(self) -> dict[str, str]:
        """One content hash per shipped item; node_apply skips an item whose
        hash matches its last successful run. Notes are not content. The
        skills digest is order-independent (sorted by path): the tarball
        sorts its members, so the same files must hash the same however the
        caller listed them."""
        skills = "".join(
            f"{f.path}\0{int(f.executable)}\0{hashlib.sha256(f.data).hexdigest()}\n"
            for f in sorted(self.skills, key=lambda f: f.path)
        )
        return {
            "settings": _digest(self.settings),
            "mcp": _digest(self.mcp_servers),
            "mcp_oauth": _digest(self.mcp_oauth),
            "plugins": _digest(
                {"plugins": list(self.plugins), "marketplaces": self.marketplaces}
                if self.plugins
                else {}
            ),
            "skills": hashlib.sha256(skills.encode("utf-8")).hexdigest()
            if skills
            else "",
        }


@dataclass(frozen=True)
class _Unread:
    """A PC file that exists but did not read as a JSON object. Unknown, never
    empty: shipped as {}, settings.json would take back everything the PC
    shipped last time. ``why`` is the error class -- all a screen may show."""

    why: str


def _read_object(
    path: Path, label: str, notes: list[str]
) -> dict[str, object] | _Unread:
    """``path`` as a JSON object; {} when it does not exist. Anything else --
    unreadable, not UTF-8, not JSON, nested deeper than ``MAX_JSON_DEPTH``
    (deepcopy and the credential scan recurse), not an object -- is
    ``_Unread``, never an exception (provisioning must not die on a PC file):
    a note naming the class, and the path and the error in the log only."""
    try:
        # utf-8-sig: a Windows tool may have written a BOM.
        text = path.read_text(encoding="utf-8-sig")
        too_deep = nests_too_deep(text)
        raw = None if too_deep else json.loads(text)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as e:
        # UnicodeDecodeError is a ValueError. RecursionError is the backstop
        # for any nesting the scan did not refuse first.
        why = type(e).__name__
        _log.warning("%s could not be read (%s): %s", path, why, e)
    else:
        if too_deep or _nests_deeper_than(raw, MAX_JSON_DEPTH):
            # Refused before json parses it, or -- the backstop -- after:
            # every later walk of it would recurse past the bound.
            why = TOO_DEEP
            _log.warning("%s is %s", path, why)
        elif isinstance(raw, dict):
            return raw
        else:
            why = "not a JSON object"
            _log.warning(
                "%s is not a JSON object (a JSON %s)", path, type(raw).__name__
            )
    notes.append(_unread_note(label, why))
    return _Unread(why)


def _unread_note(label: str, why: str) -> str:
    """The note for a PC source left unread: ``label`` names it, ``why`` is
    the class -- all a screen may show."""
    return f"{label}: could not be read ({why}), so nothing from it ships this time"


def _nests_deeper_than(value: object, limit: int) -> bool:
    """True when ``value`` nests objects/arrays more than ``limit`` levels deep.
    An explicit stack, so the check itself cannot overflow."""
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        children: list[object]
        if isinstance(item, dict):
            children = list(item.values())
        elif isinstance(item, list):
            children = list(item)
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _is_local_state_hook(hook: object) -> bool:
    if not isinstance(hook, dict):
        return False
    command = hook.get("command")
    return isinstance(command, str) and any(
        marker in command for marker in LOCAL_STATE_HOOK_MARKERS
    )


def _holds_claude_credential(value: object) -> bool:
    """True when ``value``, or any key or value nested in it, carries a Claude
    credential (``CLAUDE_CREDENTIAL_MARKER``)."""
    if isinstance(value, str):
        return CLAUDE_CREDENTIAL_MARKER in value
    if isinstance(value, dict):
        return any(
            _holds_claude_credential(k) or _holds_claude_credential(v)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_holds_claude_credential(v) for v in value)
    return False


def _named(key: object) -> str:
    """``key`` for a note -- unless the key itself holds a credential, which a
    note must never echo."""
    return "(a name holding one)" if _holds_claude_credential(key) else str(key)


def _hooks_without(hooks: object, unwanted: Callable[[object], bool]) -> object:
    """``settings.hooks`` minus every hook ``unwanted`` picks; an entry or event
    left empty disappears. A shape this does not know is kept verbatim."""
    if not isinstance(hooks, dict):
        return hooks
    kept: dict[str, object] = {}
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            kept[event] = entries
            continue
        new_entries: list[object] = []
        for entry in entries:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(entry, dict) or not isinstance(inner, list):
                new_entries.append(entry)
                continue
            rest = [h for h in inner if not unwanted(h)]
            if rest:
                new_entries.append({**entry, "hooks": rest})
        if new_entries:
            kept[event] = new_entries
    return kept


def _without_local_state_hook(hooks: object) -> object:
    """``settings.hooks`` minus this PC's state-hook wiring; an entry or event
    left empty disappears."""
    return _hooks_without(hooks, _is_local_state_hook)


def _shippable_settings(raw: dict[str, object], notes: list[str]) -> dict[str, object]:
    settings = copy.deepcopy(raw)
    for key in NEVER_SHIPPED_SETTINGS:
        if key in settings:
            del settings[key]
            notes.append(f"settings.{key}: never shipped")
    env = settings.get("env")
    if isinstance(env, dict):
        # A note names a constant from the list, never a key read from the file.
        for key in sorted(k for k in NEVER_SHIPPED_ENV if k in env):
            del env[key]
            notes.append(f"settings.env.{key}: never shipped")
        for key in sorted(k for k in PC_ENDPOINT_ENV if k in env):
            reason = _endpoint_skip_reason(env[key])
            if reason is not None:
                del env[key]
                notes.append(f"settings.env.{_named(key)}: {reason}, never shipped")
        held = [
            k
            for k, v in env.items()
            if _holds_claude_credential(k) or _holds_claude_credential(v)
        ]
        for key in held:
            del env[key]
            notes.append(
                f"settings.env.{_named(key)}: holds a Claude credential, never shipped"
            )
    if "hooks" in settings:
        hooks = _without_local_state_hook(settings["hooks"])
        if isinstance(hooks, dict):
            for event, entries in hooks.items():
                if _holds_claude_credential(entries):
                    notes.append(
                        f"settings.hooks.{_named(event)}: a hook holding a Claude"
                        " credential, never shipped"
                    )
            hooks = _hooks_without(hooks, _holds_claude_credential)
        if hooks:
            settings["hooks"] = hooks
        else:
            del settings["hooks"]
    # The catch-all: whatever still holds a credential (a statusLine command, a
    # permission rule, a hook shape _hooks_without keeps verbatim) goes whole.
    for key in [
        k
        for k, v in settings.items()
        if _holds_claude_credential(k) or _holds_claude_credential(v)
    ]:
        del settings[key]
        notes.append(
            f"settings.{_named(key)}: holds a Claude credential, never shipped"
        )
    return settings


def _endpoint_skip_reason(value: object) -> str | None:
    """Why a PC_ENDPOINT_ENV value stays behind, or None when it names a
    remote host. A scheme-less value (``host:port``, the usual proxy form) is
    read as a netloc. The reason never quotes the value -- a url can carry
    userinfo."""
    no_host = "not a url with a host"
    if not isinstance(value, str):
        return no_host
    text = value.strip()
    if "://" not in text:
        text = "//" + text
    try:
        host = _url_host(text)
    except ValueError:  # an unbalanced IPv6 bracket, say
        return no_host
    if not host:
        return no_host
    if _is_pc_local_host(host):
        return "points at this PC"
    return None


# Schemes a WHATWG url parser (Node's URL -- claude's) treats as "special":
# there a "\" is a "/", so the host ends at it. "" covers a scheme-less proxy
# value (host:port), which such a client reads as http.
_WHATWG_SPECIAL_SCHEMES = frozenset({"", "http", "https", "ws", "wss"})


def _url_host(url: str) -> str | None:
    """``url``'s host as claude's url parser reads it, not as urlsplit alone
    would: ``http://127.0.0.1\\@remote.example`` connects to 127.0.0.1, where
    urlsplit reads userinfo ``127.0.0.1\\`` and host remote.example. Raises
    ValueError for a url urlsplit cannot parse."""
    if urllib.parse.urlsplit(url).scheme in _WHATWG_SPECIAL_SCHEMES:
        url = url.replace("\\", "/")
    return urllib.parse.urlsplit(url).hostname


# A host a resolver may still read as an IPv4 address in inet_aton's short
# forms (127.1, 0x7f000001, 2130706433, 0). Checked before calling it, so a
# plain DNS name never reaches inet_aton.
_INET_ATON_SHAPE = re.compile(r"[0-9a-fx.]+")


def _is_pc_local_host(host: str) -> bool:
    """Loopback, unspecified or link-local: an address that names THIS PC (or
    its own link), never the node's view of it -- however it is spelled (a
    root-dot FQDN, an inet_aton short form, an IPv4-mapped IPv6 address, a
    percent-encoded or full-width spelling a client decodes before it
    resolves, a character IDNA maps to nothing)."""
    host = unicodedata.normalize("NFKC", urllib.parse.unquote(host))
    # RFC 3454 "mapped to nothing" characters (soft hyphen, zero-width space,
    # ...) go first, so none can hide a trailing dot from rstrip; trailing
    # dots go before IDNA, which refuses the empty label "localhost.." leaves.
    host = host.replace("。", ".")
    host = "".join(c for c in host if not stringprep.in_table_b1(c)).rstrip(".")
    # IDNA drops a soft hyphen or zero-width space the way a client's own
    # domain-to-ASCII step does. A host it refuses (an empty label, say) is
    # checked as it is.
    with contextlib.suppress(UnicodeError):
        host = host.encode("idna").decode("ascii")
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _INET_ATON_SHAPE.fullmatch(host):
            return False
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or address.is_unspecified or address.is_link_local


# A Windows drive path (C:\ or C:/) or a UNC path, at the start of a word or
# after a separator (--require=C:\x, a quote, a space). Such a command,
# argument or cwd names a file on this PC; it is never guessed down to a
# basename.
_PC_PATH = re.compile(r"(?:^|[=\s,;\"'])(?:[A-Za-z]:[\\/]|\\\\)")
# What the node's `command -v` may be asked about: a plain program name (not
# option syntax, not a bare run of dots -- `.` is a shell builtin) or an
# absolute POSIX path. Never shell syntax, and never a relative path with a
# `/`, which the node would resolve against the wrong directory.
_PLAIN_PROGRAM = re.compile(
    r"(?!\.+\Z)[A-Za-z0-9._+][A-Za-z0-9._+-]*|(?:/[A-Za-z0-9._+-]+)+"
)
_NOT_A_PROGRAM = "its command is not a plain program name"


def _kind(spec: dict[str, object]) -> str:
    kind = spec.get("type")
    if isinstance(kind, str) and kind:
        return kind
    return "stdio" if "command" in spec else "http"


def mcp_skip_reason(spec: object) -> str | None:
    """Why a user MCP server does NOT ship to a node, or None when it may
    (DECISION-12 + the transport rule):
    - http/sse with a remote url ships as it is;
    - http/sse on a loopback or link-local address is PC-local;
    - stdio whose command or any arg is a Windows path is PC-bound;
    - any other stdio server is a CANDIDATE (None): provision ships it only if
      the node resolves its program (``stdio_programs`` +
      ``without_missing_programs``), so its ``env`` never leaves this PC for a
      node that could not run it.
    The MCP relay (plan K, DECISION-16) re-adds chosen PC-bound servers as
    http entries after this filter. A reason never quotes a url or an env
    value -- either can hold a key.
    A server the transport rules would ship still stays behind when it holds a
    Claude credential anywhere (an env value, a header, an arg, its url; D5).
    That check runs LAST, so a server the transport rules already hold back
    keeps its transport reason -- the relay (plan K) keys on it."""
    reason = _transport_skip_reason(spec)
    if reason is None and (
        _holds_claude_credential(spec) or _env_names_a_credential(spec)
    ):
        return "it holds a Claude credential"
    return reason


def _env_names_a_credential(spec: object) -> bool:
    """True when an MCP server's ``env`` sets a NEVER_SHIPPED_ENV name -- a
    gateway token or a backend switch holds no sk-ant value to match."""
    env = spec.get("env") if isinstance(spec, dict) else None
    return isinstance(env, dict) and any(k in NEVER_SHIPPED_ENV for k in env)


def _transport_skip_reason(spec: object) -> str | None:
    """``mcp_skip_reason`` before the credential check: the transport rules."""
    if not isinstance(spec, dict):
        return "not an object"
    kind = _kind(spec)
    if kind == "stdio":
        command = spec.get("command")
        if not isinstance(command, str) or not command.strip():
            return "a stdio server with no command"
        args = spec.get("args")
        cwd = spec.get("cwd")
        words = [command]
        if isinstance(args, list):
            words += [a for a in args if isinstance(a, str)]
        if isinstance(cwd, str):
            words.append(cwd)
        if any(_PC_PATH.search(word.strip().lstrip("\"'")) for word in words):
            return "its command is a path on this PC"
        if not _PLAIN_PROGRAM.fullmatch(command.split()[0]):
            return _NOT_A_PROGRAM
        return None
    url = spec.get("url")
    if not isinstance(url, str) or not url:
        return f"an {kind} server with no url"
    try:
        host = (_url_host(url) or "").lower()
    except ValueError:  # an unbalanced IPv6 bracket, say
        return "its url does not parse"
    if not host:
        return "its url has no host"
    if _is_pc_local_host(host):
        return "PC-local: its url is a loopback or link-local address"
    return None


def _program(spec: object) -> str | None:
    """A stdio server's program -- the first word of its ``command`` -- or
    None for anything that is not a stdio server with a command."""
    if isinstance(spec, dict) and _kind(spec) == "stdio":
        command = spec.get("command")
        if isinstance(command, str) and command.split():
            return command.split()[0]
    return None


def stdio_programs(scope: UserScope) -> dict[str, str]:
    """{server name: program} for every stdio server left in ``scope`` -- the
    first word of its ``command``, which the node must resolve. A word that is
    not a plain program name is never offered to the node's ``command -v``;
    ``without_missing_programs`` drops that server instead."""
    programs: dict[str, str] = {}
    for name, spec in scope.mcp_servers.items():
        program = _program(spec)
        if program is not None and _PLAIN_PROGRAM.fullmatch(program):
            programs[name] = program
    return programs


def without_missing_programs(
    scope: UserScope, *, found: frozenset[str], unprobed: bool = False
) -> UserScope:
    """``scope`` minus every stdio server whose program is not in ``found``
    (what the node's ``command -v`` resolved) or is not a plain program name,
    with its mcpOAuth entries and a note per server. Runs BEFORE the payload is
    built, so a dropped server's ``env`` never leaves this PC. ``unprobed``: the
    probe failed, so the note says the program is unconfirmed -- never that
    the node lacks it."""
    dropped: dict[str, str] = {}
    for name, spec in scope.mcp_servers.items():
        program = _program(spec)
        if program is None:
            continue
        if not _PLAIN_PROGRAM.fullmatch(program):
            dropped[name] = _NOT_A_PROGRAM
        elif program not in found:
            dropped[name] = (
                f"the node's program probe failed, so `{program}` is unconfirmed"
                if unprobed
                else f"`{program}` is not on the node (command -v)"
            )
    if not dropped:
        return scope
    return replace(
        scope,
        mcp_servers={n: s for n, s in scope.mcp_servers.items() if n not in dropped},
        mcp_oauth={
            k: e
            for k, e in scope.mcp_oauth.items()
            if not (
                isinstance(e, dict)
                and isinstance(e.get("serverName"), str)
                and e.get("serverName") in dropped
            )
        },
        notes=(
            *scope.notes,
            *(
                f"mcp {_named(name)}: not shipped -- {reason}"
                for name, reason in sorted(dropped.items())
            ),
        ),
    )


def is_payload_skill_path(path: str) -> bool:
    """True when ``path`` is a relative '/'-separated name that stays under
    ``skills/`` once it is a payload member: not empty, not absolute, no
    backslash or NUL, no empty, "." or ".." segment, and UTF-8 bytes to be
    named by (a non-UTF-8 name reaches here as lone surrogates). The one rule
    both ``without_unframable_skills`` and the payload builder apply."""
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or any(seg in {"", ".", ".."} for seg in path.split("/"))
    ):
        return False
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def without_unframable_skills(scope: UserScope) -> UserScope:
    """``scope`` minus every skill file whose path cannot be a payload member
    (``is_payload_skill_path``), with a note per file. A backslash is a legal
    POSIX file name, and a scope a wrapper (plan K) built never passed the
    walk: one bad name leaves that file behind, never the whole provision."""
    bad = [f for f in scope.skills if not is_payload_skill_path(f.path)]
    if not bad:
        return scope
    return replace(
        scope,
        skills=tuple(f for f in scope.skills if is_payload_skill_path(f.path)),
        notes=(
            *scope.notes,
            *(
                f"skills/{_named(f.path)!r}: its path cannot travel to a node, "
                "not shipped"
                for f in bad
            ),
        ),
    )


# Every item ``UserScope.digests`` hashes, by the node_apply step it feeds,
# and the source its note names -- F17's words for a PC file left unread.
_ITEM_SOURCES = {
    "settings": "settings.json",
    "mcp": ".claude.json",
    "mcp_oauth": ".credentials.json",
    "plugins": "the plugin list",
}


def _no_utf8_at(value: object) -> tuple[str, ...] | None:
    """The key path to the first string in ``value``, in the item's own
    order -- a key or a value -- that has no UTF-8 form, or None when every
    one has. json reads a ``\\udXXX`` escape into a lone surrogate, which
    has none. Tested the sink's own way (``str.encode``), so this can never
    disagree with ``_digest``. The path is keys only, each through
    ``_named``: never a value. An explicit stack, like
    ``_nests_deeper_than``."""
    stack: list[tuple[object, tuple[str, ...]]] = [(value, ())]
    while stack:
        item, path = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return path
            continue
        children: list[tuple[object, tuple[str, ...]]] = []
        if isinstance(item, dict):
            for key, child in item.items():
                at = (*path, _named(key))
                children += [(key, at), (child, at)]
        elif isinstance(item, (list, tuple)):
            children = [(child, (*path, str(i))) for i, child in enumerate(item)]
        stack.extend(reversed(children))  # popped in the item's own order
    return None


def without_unsendable_items(scope: UserScope) -> UserScope:
    """``scope`` with every item ``digests`` hashes that holds text with no
    UTF-8 form (``_no_utf8_at``) left unread: marked in ``unread``, so the
    node leaves that step as it is (U4), and emptied -- the manifest carries
    the plugin list verbatim, and every member encodes its item. The rest
    still ships. One rule per step, never per entry: a settings.json short
    of one key would read as "absent" on the node and take it back.

    The note names the source and the class; the log names the step and
    where, never the value -- an env or mcpOAuth value can be a credential.
    A scope a wrapper (plan K) built never passed ``user_scope``, and is
    judged here the same."""
    items: dict[str, object] = {
        "settings": scope.settings,
        "mcp": scope.mcp_servers,
        "mcp_oauth": scope.mcp_oauth,
        "plugins": {"plugins": list(scope.plugins), "marketplaces": scope.marketplaces},
    }
    refused: list[str] = []
    for step, item in items.items():
        at = _no_utf8_at(item)
        if at is not None:
            _log.warning(
                "%s: %r holds text with no UTF-8 form; not sent", step, ".".join(at)
            )
            refused.append(step)
    if not refused:
        return scope
    unread = dict(scope.unread)
    notes = list(scope.notes)
    for step in refused:
        # A step already unread has its note, naming its own class.
        if step not in unread:
            unread[step] = UnicodeEncodeError.__name__
            notes.append(_unread_note(_ITEM_SOURCES[step], unread[step]))
    return replace(
        scope,
        settings={} if "settings" in refused else scope.settings,
        mcp_servers={} if "mcp" in refused else scope.mcp_servers,
        mcp_oauth={} if "mcp_oauth" in refused else scope.mcp_oauth,
        plugins=() if "plugins" in refused else scope.plugins,
        marketplaces={} if "plugins" in refused else scope.marketplaces,
        notes=tuple(notes),
        unread=unread,
    )


def _mcp_servers(claude_json: dict[str, object], notes: list[str]) -> dict[str, object]:
    """The user-scope MCP servers (``~/.claude.json`` → ``mcpServers``) that
    ship. Project scope (``projects.*``) and the rest of that file stay
    behind; every server left out gets a note naming why."""
    servers = claude_json.get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    shipped: dict[str, object] = {}
    for name, spec in servers.items():
        reason = mcp_skip_reason(spec)
        if reason is None and _holds_claude_credential(name):
            reason = "it holds a Claude credential"
        if reason is None:
            shipped[name] = spec
        else:
            notes.append(f"mcp {_named(name)}: not shipped -- {reason}")
    return shipped


def _mcp_oauth(
    credentials: dict[str, object], servers: dict[str, object], notes: list[str]
) -> dict[str, object]:
    """The ``mcpOAuth`` entries of servers that ship, joined on ``serverName``
    AND ``serverUrl`` (absent, or equal to the shipped server's url -- a token
    another issuer granted under the same name is stale). ``claudeAiOauth``,
    the Claude login (single-holder, D5), is read with the file but never
    copied, and an entry that holds a Claude credential stays behind."""
    raw = credentials.get("mcpOAuth")
    if not isinstance(raw, dict):
        return {}
    kept: dict[str, object] = {}
    # One note per (server, reason), counted: several stale tokens for one
    # server are one fact, not a list of identical lines.
    held: dict[str, int] = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        server = entry.get("serverName")
        spec = servers.get(server) if isinstance(server, str) else None
        if spec is None:
            continue
        if _holds_claude_credential(key) or _holds_claude_credential(entry):
            note = (
                f"mcpOAuth {_named(server)}: holds a Claude credential, never shipped"
            )
            held[note] = held.get(note, 0) + 1
            continue
        issued_for = entry.get("serverUrl")
        shipped_url = spec.get("url") if isinstance(spec, dict) else None
        if issued_for is not None and issued_for != shipped_url:
            note = f"mcpOAuth {_named(server)}: issued for another url, left out"
            held[note] = held.get(note, 0) + 1
            continue
        kept[key] = entry
    notes.extend(n if c == 1 else f"{n} ({c} entries)" for n, c in held.items())
    left = len(raw) - len(kept) - sum(held.values())
    if left:
        noun = "entry" if left == 1 else "entries"
        notes.append(f"mcpOAuth: {left} {noun} for servers not shipped left out")
    return kept


def _plugins(settings: dict[str, object], notes: list[str]) -> tuple[str, ...]:
    """Enabled plugin ids (``name@marketplace``) from ``enabledPlugins``. An id
    that holds a Claude credential stays behind with a note."""
    enabled = settings.get("enabledPlugins")
    if not isinstance(enabled, dict):
        return ()
    ids = sorted(
        pid
        for pid, on in enabled.items()
        if on is True and isinstance(pid, str) and "@" in pid
    )
    for pid in ids:
        if _holds_claude_credential(pid):
            notes.append(
                f"plugin {_named(pid)}: holds a Claude credential, never shipped"
            )
    return tuple(pid for pid in ids if not _holds_claude_credential(pid))


def _marketplace_source(entry: object) -> str | None:
    """What ``claude plugin marketplace add`` takes for a marketplace entry:
    ``owner/repo`` for github, the URL for git/url, None for a local dir."""
    source = entry.get("source") if isinstance(entry, dict) else None
    if not isinstance(source, dict):
        return None
    kind = source.get("source")
    key = "repo" if kind == "github" else "url" if kind in ("git", "url") else None
    value = source.get(key) if key is not None else None
    return value if isinstance(value, str) and value else None


def _marketplaces(
    plugins: tuple[str, ...],
    settings: dict[str, object],
    known: dict[str, object],
    notes: list[str],
) -> dict[str, str]:
    """A remote source for every marketplace an enabled plugin comes from:
    the CLI's known list first, then ``settings.extraKnownMarketplaces``. A
    source that holds a Claude credential (a token in a git URL) or any other
    URL credential stays behind with a note that never quotes it: the node
    passes the source to ``claude plugin marketplace add`` as an ARGUMENT,
    readable by every user of a shared node."""
    extra_raw = settings.get("extraKnownMarketplaces")
    extra: dict[str, object] = extra_raw if isinstance(extra_raw, dict) else {}
    found: dict[str, str] = {}
    for name in sorted({pid.rsplit("@", 1)[1] for pid in plugins}):
        source = _marketplace_source(known.get(name)) or _marketplace_source(
            extra.get(name)
        )
        if source is None:
            notes.append(
                f"marketplace {_named(name)}: no remote source on this PC; its "
                "plugins may not install on a node"
            )
            continue
        refusal = _source_refusal(source)
        if refusal is None:
            found[name] = source
        else:
            notes.append(f"marketplace {_named(name)}: {refusal}")
    return found


_CREDENTIAL_FIX = "put the credential in git's credential helper, not the URL"


def _source_refusal(source: str) -> str | None:
    """Why a marketplace source must not leave this PC, or None. A URL
    credential is judged by the rule a project's git remote is stripped by
    (``_without_credentials``), so the two can never disagree: over any scheme
    but ssh the WHOLE userinfo is one -- GitHub takes a token as the user
    name, ``https://ghp_...@github.com/o/m.git`` -- and over ssh only a
    password is (``git@host:path`` and ``ssh://git@host/...`` ship). A URL
    credential's refusal names the fix."""
    if _holds_claude_credential(source):
        return "its source holds a Claude credential, never shipped"
    if _without_credentials(source)[1]:
        what = (
            "a password"
            if _userinfo_password(source)
            else "a user name (often a token)"
        )
        return f"its source URL carries {what}, never shipped -- {_CREDENTIAL_FIX}"
    try:
        urllib.parse.urlsplit(source)
    except ValueError:  # an unbalanced IPv6 bracket, say
        return "its source URL does not parse, never shipped"
    return None


_CREDENTIAL_BYTES = CLAUDE_CREDENTIAL_MARKER.encode("ascii")
# Windows PowerShell 5.1's `>` and Out-File write UTF-16LE by default. The LE
# form also matches a UTF-16BE file: the marker's ASCII continues, so BE bytes
# read from offset 1 are the LE sequence.
_CREDENTIAL_BYTES_U16 = CLAUDE_CREDENTIAL_MARKER.encode("utf-16-le")

# How a skill file is opened: never blocking on a FIFO swapped in after its
# stat. Read off the module, so Windows (which has no O_NONBLOCK, and wants
# O_BINARY) needs no `sys.platform` branch. Unlike remote_mux's push read
# there is no O_NOFOLLOW: a linked skill file is followed on purpose.
_SKILL_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
)
# A skill file that grew after its fstat is read on in chunks of this size.
_READ_CHUNK = 64 * 1024


class _NotShipped(ValueError):
    """A skill file ``_read_skill`` will not ship; the message is the note's
    reason (never the content)."""


class _PastTotal(_NotShipped):
    """A skill file that does not fit what is left of
    ``SKILLS_MAX_TOTAL_BYTES``: counted, not noted one by one."""


def _size(n: int) -> str:
    mib = 1024 * 1024
    return f"{n // mib} MiB" if n >= mib and n % mib == 0 else f"{n} bytes"


def _check_size(size: int, room: int) -> None:
    if size > SKILL_FILE_MAX_BYTES:
        raise _NotShipped(f"larger than {_size(SKILL_FILE_MAX_BYTES)}, not shipped")
    if size > room:
        raise _PastTotal


def _read_skill(path: Path, *, room: int) -> tuple[bytes, int]:
    """The bytes and mode of ``path``, a REGULAR file of at most
    ``SKILL_FILE_MAX_BYTES`` and at most ``room`` (what the skills total has
    left: ``_PastTotal``), or ``_NotShipped``; OSError when it cannot be
    read. The same three checks as ``remote_mux._read_regular`` (which this
    leaf cannot import), because each alone has a hole: a stat before opening
    (a FIFO or a device is never opened -- reading one blocks every bring-up
    for good -- and an oversize file never read), an ``fstat`` on what was
    opened (it may have been swapped for a FIFO in between; the non-blocking
    open is what lets the walk get that far), and a bounded read (it may have
    grown). The read is sized by the ``fstat``, not the cap -- a cap-sized
    read allocates the cap for every tiny file -- and one byte past that size
    shows a file that grew; it is then read on, a chunk at a time, only until
    it is past the cap."""
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise _NotShipped("not a regular file, not shipped")
    _check_size(before.st_size, room)
    fd = os.open(path, _SKILL_READ_FLAGS)
    with os.fdopen(fd, "rb") as f:
        opened = os.fstat(f.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise _NotShipped("not a regular file, not shipped")
        size = min(opened.st_size, SKILL_FILE_MAX_BYTES)
        data = f.read(size + 1)
        if len(data) > size:
            grown = bytearray(data)  # linear growth, one copy at the end
            while len(grown) <= SKILL_FILE_MAX_BYTES:
                chunk = f.read(_READ_CHUNK)
                if not chunk:
                    break
                grown += chunk
            data = bytes(grown)
    _check_size(len(data), room)
    return data, opened.st_mode


def _real(path: str | Path) -> str:
    """``path`` with every link resolved, in the case the OS compares by."""
    return os.path.normcase(os.path.realpath(path))


def _within(parent: str, child: str) -> bool:
    """``child`` is ``parent`` or below it (both absolute), compared by path
    component -- ``C:\\Users\\alice2`` is not inside ``C:\\Users\\alice`` --
    and by case where the OS ignores it. Paths on different Windows drives
    share nothing."""
    parent, child = os.path.normcase(parent), os.path.normcase(child)
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:
        return False


def _above(parent: str, child: str) -> bool:
    """``parent`` is a strict ancestor of ``child`` (see ``_within``)."""
    return os.path.normcase(parent) != os.path.normcase(child) and _within(
        parent, child
    )


def _in_secret_dir(
    rel_path: str, target: str, secrets: Sequence[str], notes: list[str]
) -> bool:
    """``target`` (resolved) is inside one of ``secrets``: noted, WARNING
    logged, and True so the caller skips it."""
    if not any(_within(s, target) for s in secrets):
        return False
    name = _named(rel_path)
    notes.append(f"skills/{name}: resolves into a secrets folder, not followed")
    _log.warning(
        "skills/%s resolves to %s, a secrets folder: not followed", name, target
    )
    return True


@dataclass(frozen=True)
class _Fences:
    """Where the skills walk never reads, every path resolved: ``home``'s
    ``SECRET_HOME_DIRS``, and ``claude`` (``~/.claude``) outside ``root``
    (the skills folder)."""

    secrets: tuple[str, ...]
    claude: str
    root: str


def _fenced(rel_path: str, target: str, fences: _Fences, notes: list[str]) -> bool:
    """``target`` (resolved) is behind one of ``fences``: noted, WARNING
    logged, and True so the caller skips it. ``~/.claude`` outside the skills
    folder holds the session transcripts (``projects/``), the history and the
    login -- never a skill."""
    if _in_secret_dir(rel_path, target, fences.secrets, notes):
        return True
    if not _within(fences.claude, target) or _within(fences.root, target):
        return False
    name = _named(rel_path)
    notes.append(
        f"skills/{name}: links into ~/.claude outside the skills folder, not followed"
    )
    _log.warning(
        "skills/%s resolves to %s, in ~/.claude outside the skills folder: "
        "not followed",
        name,
        target,
    )
    return True


def _secret_file_name(name: str) -> bool:
    low = name.lower()
    return (
        low in SKILLS_SECRET_FILES
        or low.startswith(SKILLS_SECRET_FILE_PREFIXES)
        or low.endswith(SKILLS_SECRET_FILE_SUFFIXES)
    )


@dataclass
class _SkillsTally:
    """What one skills walk has spent: entries listed, bytes kept, and the
    files the total cap turned away -- counted into ONE note, since a big
    tree past the cap would otherwise bury every other note."""

    entries: int = 0
    total: int = 0
    past_total: int = 0


def _skill_file(
    path: Path,
    rel_path: str,
    fences: _Fences,
    tally: _SkillsTally,
    notes: list[str],
) -> SkillFile | None:
    """``path`` (at ``rel_path`` under skills) as a SkillFile, or None with a
    note (or a count in ``tally``) saying why it stays behind."""
    target = _real(path)
    if _fenced(rel_path, target, fences, notes):
        return None
    if _secret_file_name(path.name) or _secret_file_name(os.path.basename(target)):
        notes.append(f"skills/{_named(rel_path)}: a secret-bearing name, never shipped")
        return None
    if _holds_claude_credential(rel_path):
        notes.append(
            f"skills/{_named(rel_path)}: holds a Claude credential, never shipped"
        )
        return None
    try:
        data, mode = _read_skill(path, room=SKILLS_MAX_TOTAL_BYTES - tally.total)
    except _PastTotal:
        # A later, smaller file may still fit.
        tally.past_total += 1
        return None
    except _NotShipped as e:
        notes.append(f"skills/{_named(rel_path)}: {e}")
        return None
    except OSError as e:
        # Same rule as an unlistable folder: the class on screen, the OS's
        # text (and the path it may carry) in the log only.
        notes.append(
            f"skills/{_named(rel_path)}: cannot be read ({type(e).__name__}); "
            "not shipped"
        )
        _log.warning("skills/%s: %s", _named(rel_path), e)
        return None
    if _CREDENTIAL_BYTES in data or _CREDENTIAL_BYTES_U16 in data:
        notes.append(
            f"skills/{_named(rel_path)}: holds a Claude credential, never shipped"
        )
        return None
    tally.total += len(data)
    shebang = data.startswith(b"#!")
    # Shipped verbatim either way: a note, never a rewrite of the user's file.
    if shebang and data.split(b"\n", 1)[0].endswith(b"\r"):
        notes.append(
            f"skills/{_named(rel_path)}: CRLF line endings; will not run on a node"
        )
    # The credential scan knows only Claude's keys; an env file may hold any.
    if _is_env_file(path.name) or _is_env_file(os.path.basename(target)):
        notes.append(
            f"skills/{_named(rel_path)}: an env file, shipped -- make sure it "
            "holds no secret"
        )
        _log.warning("skills/%s is the env file %s: shipped", _named(rel_path), target)
    return SkillFile(
        path=rel_path,
        data=data,
        executable=bool(mode & stat.S_IXUSR) or shebang,
    )


def _skills(root: Path, home: Path, notes: list[str]) -> tuple[SkillFile, ...]:
    """Every file under ``~/.claude/skills``, symlinks followed once, sorted by
    path. A file is executable if its mode says so OR it starts with ``#!`` --
    a Windows PC has no exec bit to read. A file whose bytes (ASCII or
    UTF-16) or path hold a Claude credential stays behind, and so does one
    whose name, or the name its link resolves to, is a secret file's
    (``SKILLS_SECRET_FILES`` and kin: an ssh or TLS key, a git token the
    scan cannot see); a note names the path, never the content. Two files
    ship with a caution instead: a ``#!`` line ending in CR (it will not run
    on a node) and an env file by either name (the scan cannot vouch for
    it). A Windows junction is followed exactly like a symlink, on
    purpose: a link in ``skills`` is one the user made (a repo checked out
    elsewhere is the main case), so it is not contained to the root.

    Three kinds of target are never followed, each pruned with a note and a
    WARNING naming the link. A folder ABOVE the skills folder -- ``~/.claude``,
    ``~``, ``/`` -- is no skill: it is the walk reading the whole home. Above
    where it is named, where it resolves, or where ``~/.claude`` resolves --
    so a home reached through a link, or a ``~/.claude`` kept in a dotfiles
    repo that skills links back to, is above it too. Nothing inside one of
    ``home``'s ``SECRET_HOME_DIRS`` is read, folder or single file, however
    it was reached. And nothing in ``~/.claude`` outside the skills folder
    is read either -- the session transcripts, the history, the login. Both
    sides of every comparison are resolved first, so a
    ``~/.ssh`` or ``~/.claude`` that is itself a junction elsewhere
    (cloud-synced profile setups) is still recognised. A skills folder that
    is itself such a link ships nothing -- one resolving elsewhere in
    ~/.claude (a ``skills-v2``) with a note of its own; the path is in the
    log only.

    That is defence in depth, NOT containment: a link to any other folder
    (``~/private-notes``) ships what it holds, deliberately -- the user put
    it there. One real directory linked under two names ships once, under
    the name the sorted, depth-first walk reaches first.

    Bounded, because it runs on every bring-up: only regular files are read
    (``_read_skill``), each at most ``SKILL_FILE_MAX_BYTES`` and all of them
    at most ``SKILLS_MAX_TOTAL_BYTES``, and the walk stops after
    ``SKILLS_MAX_ENTRIES`` listed entries. A skills folder it may not reach,
    a folder it may not list, or a file it may not read, is one note naming
    the error's class (the log has the rest), and the walk goes on -- never
    read as a PC with no skills."""
    # One stat, asked directly: Path.is_dir raises what it cannot ignore on
    # 3.13 and swallows it on 3.14 -- the walk's end, or "no skills" on a PC
    # that has them. Only a skills folder that is not there is absent.
    try:
        found = os.stat(root)
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except OSError as e:
        notes.append(f"skills: cannot be read ({type(e).__name__}); not shipped")
        _log.warning("skills: %s", e)
        return ()
    if not stat.S_ISDIR(found.st_mode):
        return ()
    real_root = _real(root)
    fences = _Fences(
        secrets=tuple(_real(home / d) for d in SECRET_HOME_DIRS),
        claude=_real(home / ".claude"),
        root=real_root,
    )
    # ~/.claude/skills resolved where ~/.claude resolves: anywhere else in
    # ~/.claude (the transcripts, say) is no skills folder.
    own = os.path.normcase(os.path.join(fences.claude, "skills"))
    # Where the skills folder sits, by every spelling: as the user sees it,
    # as it resolves, and where ~/.claude resolves. A home reached through a
    # link (/home -> usr/home) or a ~/.claude kept in a dotfiles repo puts a
    # link to that home or that repo above only the third.
    anchors = (os.path.normcase(os.path.abspath(root)), real_root, own)
    if any(_above(real_root, anchor) for anchor in anchors) or any(
        _within(s, real_root) for s in fences.secrets
    ):
        notes.append("skills: links to a folder it must not read, not followed")
        _log.warning("%s links to %s: not followed", root, real_root)
        return ()
    if _within(fences.claude, real_root) and real_root != own:
        notes.append(
            "skills: resolves into ~/.claude outside ~/.claude/skills, not shipped"
        )
        _log.warning(
            "%s resolves to %s, in ~/.claude outside ~/.claude/skills: not shipped",
            root,
            real_root,
        )
        return ()
    files: list[SkillFile] = []
    seen: set[str] = set()
    tally = _SkillsTally()

    def unreadable(exc: OSError) -> None:
        # A folder it may not list is neither fatal nor silent: one note with
        # the error's class only, the whole error in the log, and the walk
        # goes on without it.
        rel = Path(exc.filename or root).relative_to(root).as_posix()
        name = "skills" if rel == "." else f"skills/{_named(rel)}"
        notes.append(f"{name}: cannot be read ({type(exc).__name__}); not shipped")
        _log.warning("%s: %s", name, exc)

    for dirpath, dirnames, filenames in os.walk(
        root, onerror=unreadable, followlinks=True
    ):
        here = Path(dirpath)
        real = os.path.realpath(here)
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        rel = here.relative_to(root)
        # Read off the root's own listing: a stat of root/synced is one more
        # call that a folder it may not search raises from.
        if rel == Path() and SKILLS_EXCLUDED_TOP.intersection(dirnames):
            notes.append("skills/synced: claude.ai-managed copies, not shipped")
        # Every entry a folder lists counts, folders first, each list sorted;
        # past the cap the rest of this folder is dropped and the walk stops.
        room = SKILLS_MAX_ENTRIES - tally.entries
        tally.entries += len(dirnames) + len(filenames)
        listed_dirs = sorted(dirnames)[:room]
        listed_files = sorted(filenames)[: max(room - len(dirnames), 0)]
        kept: list[str] = []
        for d in listed_dirs:
            if d in SKILLS_EXCLUDED_DIRS or (
                rel == Path() and d in SKILLS_EXCLUDED_TOP
            ):
                continue
            target = _real(here / d)
            if any(_above(target, anchor) for anchor in anchors):
                name = _named((rel / d).as_posix())
                notes.append(
                    f"skills/{name}: links to a folder above the skills folder, "
                    "not followed"
                )
                _log.warning(
                    "skills/%s links to %s, above the skills folder: not followed",
                    name,
                    target,
                )
                continue
            if _fenced((rel / d).as_posix(), target, fences, notes):
                continue
            kept.append(d)
        dirnames[:] = kept
        for name in listed_files:
            rel_path = (rel / name).as_posix()
            skill = _skill_file(here / name, rel_path, fences, tally, notes)
            if skill is not None:
                files.append(skill)
        if tally.entries > SKILLS_MAX_ENTRIES:
            notes.append(
                f"skills: more than {SKILLS_MAX_ENTRIES} entries; the walk "
                "stopped there and the rest is not shipped"
            )
            break
    if tally.past_total:
        noun = "file" if tally.past_total == 1 else "files"
        notes.append(
            f"skills: {tally.past_total} {noun} past the "
            f"{_size(SKILLS_MAX_TOTAL_BYTES)} total, not shipped"
        )
    return tuple(sorted(files, key=lambda f: f.path))


def user_scope(home: Path) -> UserScope:
    """What provisioning ships from the PC whose home is ``home`` (spec §8).
    Reads ONLY ``~/.claude/settings.json``, ``~/.claude.json`` (mcpServers),
    ``~/.claude/.credentials.json`` (mcpOAuth), the plugin marketplace list and
    ``~/.claude/skills`` -- and runs nothing. A file that exists but does not
    read marks every step it feeds ``unread`` (``_Unread``)."""
    notes: list[str] = []
    unread: dict[str, str] = {}

    def read(path: Path, label: str, *steps: str) -> dict[str, object]:
        found = _read_object(path, label, notes)
        if isinstance(found, _Unread):
            for step in steps:
                unread.setdefault(step, found.why)
            return {}
        return found

    claude = home / ".claude"
    raw_settings = read(
        claude / "settings.json", "settings.json", "settings", "plugins"
    )
    settings = _shippable_settings(raw_settings, notes)
    servers = _mcp_servers(
        read(home / ".claude.json", ".claude.json", "mcp", "mcp_oauth"), notes
    )
    credentials = read(claude / ".credentials.json", ".credentials.json", "mcp_oauth")
    # Against an unknown server list, no entry is "for a server not in
    # mcpServers": nothing is filtered, and nothing noted.
    oauth = {} if "mcp_oauth" in unread else _mcp_oauth(credentials, servers, notes)
    plugins = _plugins(raw_settings, notes)
    known = read(
        claude / "plugins" / "known_marketplaces.json",
        "plugins/known_marketplaces.json",
        "plugins",
    )
    return UserScope(
        settings=settings,
        mcp_servers=servers,
        mcp_oauth=oauth,
        plugins=plugins,
        # Nor is a marketplace "without a remote source" when the list that
        # names the sources is unknown.
        marketplaces={}
        if "plugins" in unread
        else _marketplaces(plugins, raw_settings, known, notes),
        skills=_skills(claude / "skills", home, notes),
        notes=tuple(notes),
        unread=unread,
    )


@dataclass(frozen=True)
class NodeMapEntry:
    """Where one project runs: ``node-map.json``'s value for that project.

    Any field added later MUST have a default, and ``_map_entry`` must read it
    with that default -- an older file (and an older magent reading a newer
    file) has to keep working."""

    nick: str
    sid: str
    placed_ts: float
    attached_existing: bool
    remote_root: str
    # PR-D: how to reach the session again without re-resolving the config --
    # the ssh target it was started through, and the node's ABSOLUTE folder
    # (bring_up.sh reports it). F2 and `sessions --json` read these.
    target: str = ""
    cwd: str = ""


# What ships besides git (spec §8, D3): a session can't start without its
# secrets and its local Claude settings, and none of them are in the clone.
# Matched against git's OWN ignored listing, so a tracked file (`.env.example`)
# can never be pushed over the clone's copy.
_PUSH_FIXED = (".claude/settings.local.json", "CLAUDE.local.md", ".mcp.json")
# Never pushed, whatever `push` says (spec §8 "Not transferred, ever"): this
# PC's keys, ccswap's account backups, the Claude login itself, and the usual
# credential files of other tools -- refusing one is cheap. Home-relative; a
# trailing '/' names a directory (everything under it), anything else one
# file. Matched case-insensitively on every OS (`_is_forbidden`).
_NEVER_PUSHED = (
    ".ssh/",
    ".claude-swap-backup/",
    ".claude/.credentials.json",
    ".aws/credentials",
    ".netrc",
    ".gnupg/",
    ".config/gh/hosts.yml",
    ".docker/config.json",
    ".kube/config",
)


def encoded_project_dir(path: str) -> str:
    """The directory NAME under ~/.claude/projects/ for a session whose cwd is
    the absolute path ``path``, on this PC or on a node. A ``~``-relative path
    names the wrong directory; expand it first. The rule is the CLI's, not the
    OS's: this delegates to the one encoder, never a second copy."""
    return encode_claude_project_path(path)


def _epoch(value: object) -> float | None:
    """A timestamp read back from JSON, as a finite float, or None. bool is an
    int subclass (`"ts": true` is corruption, not 1.0); json.loads accepts
    NaN/Infinity and arbitrarily long integers, and neither is a time --
    float() of a 309+-digit int raises instead of saturating."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _shown(value: object) -> str:
    """A bad field's value as nodes.log shows it: a bounded repr, so a torn or
    hostile value can neither flood the log nor put a raw escape in it."""
    return reprlib.repr(value)


def _map_text(raw: Mapping[str, object], field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str):
        raise ValueError(f"{field} is {_shown(value)}, not a string")  # noqa: TRY004  # reason: a malformed entry is corrupt DATA, the same family as a torn file's JSONDecodeError; callers catch one type for every bad map
    return value


def _map_entry(raw: object) -> NodeMapEntry:
    """One node-map value as an entry, or ValueError saying why it is not one
    -- the reason ``_load_node_map`` names with the entry's key."""
    if not isinstance(raw, dict):
        raise ValueError(f"not a JSON object but {_shown(raw)}")  # noqa: TRY004  # reason: corrupt DATA, as in _map_text
    nick, sid = _map_text(raw, "nick"), _map_text(raw, "sid")
    root = _map_text(raw, "remote_root")
    # The nick becomes a path under NODES_DIR and a word on the screen: one
    # config's own rule refuses ("../x", an escape sequence) is corruption.
    if not _NODE_NICK_RE.fullmatch(nick):
        raise ValueError(f"nick {_shown(nick)} is not a node nick")
    ts, attached = raw.get("placed_ts"), raw.get("attached_existing")
    placed_ts = _epoch(ts)
    if placed_ts is None:
        raise ValueError(f"placed_ts {_shown(ts)} is not a finite number")
    if not isinstance(attached, bool):
        raise ValueError(f"attached_existing {_shown(attached)} is not true or false")  # noqa: TRY004  # reason: corrupt DATA, as in _map_text
    target, cwd = raw.get("target", ""), raw.get("cwd", "")
    return NodeMapEntry(
        nick=nick,
        sid=sid,
        placed_ts=placed_ts,
        attached_existing=attached,
        remote_root=root,
        # Optional fields degrade to their default rather than dropping an
        # entry that still says where a session runs.
        target=target if isinstance(target, str) else "",
        cwd=cwd if isinstance(cwd, str) else "",
    )


# A reader racing write_node_map's os.replace on Windows gets PermissionError
# for the instant the rename holds the file. Measured: one writer + one reader
# thread read a FULL 200-entry map as unreadable 15 times. Retry briefly rather
# than report "no placements".
_BUSY_RETRIES = 5
_BUSY_SLEEP_S = 0.02


def load_node_map_strict() -> dict[str, NodeMapEntry]:
    """``node-map.json`` keyed by project name, or an error -- never a guess.

    ``{}`` means exactly one thing here: the file does not exist. A file that
    is momentarily locked (``PermissionError``: the Windows reader racing an
    ``os.replace``) is retried ``_BUSY_RETRIES`` times ``_BUSY_SLEEP_S`` apart,
    then re-raised; any other ``OSError``, and a torn, non-object or too
    deeply nested file (``ValueError``), propagate. So does ONE malformed
    entry: a ``ValueError`` naming the file, the entry's key and why
    (``malformed_entry`` reads the key back off it). An
    entry that cannot be read is a hand edit or corruption, the same class as
    a torn file -- dropped, it read as "not placed" to every caller of this
    read, and the next ``update_node_map`` wrote the map back without it.

    PR-D's ``update_node_map`` MUST read through this for its
    read-modify-write: an unreadable map read as ``{}`` and written back would
    erase every placement. Code that only needs a best-effort answer calls
    ``read_node_map``."""
    return _load_node_map(strict=True)


# G-MERGE: MalformedMapEntry carries a refused entry's key for status's "node sync paused" (round-2 ruling 3); keep it at the K/F merges
class MalformedMapEntry(ValueError):
    """Why ONE node-map entry could not be read, carrying its key. It is the
    ``__cause__`` of the ``ValueError`` ``load_node_map_strict`` raises for
    that entry, never the error itself: every surface names that refusal
    ``ValueError``, the torn file's family, and a surface that shows the entry
    asks ``malformed_entry`` for the key. The key is the file's, anything at
    all: a screen shows it only through ``node_sync.printable``."""

    def __init__(self, project: str, why: str) -> None:
        super().__init__(why)
        self.project = project


def _load_node_map(*, strict: bool) -> dict[str, NodeMapEntry]:
    """The one parse behind both readers. A whole-file failure raises either
    way -- a file nested deeper than ``MAX_JSON_DEPTH`` among them, refused by
    ``nests_too_deep`` before ``json.loads`` walks it, with a
    ``RecursionError`` out of the parse as the backstop; a malformed entry
    raises when ``strict`` -- a ``ValueError`` whose cause, a
    ``MalformedMapEntry``, carries the key -- and otherwise is dropped alone
    with one nodes.log WARNING naming its key and why."""
    for attempt in range(_BUSY_RETRIES + 1):
        try:
            text = NODE_MAP_PATH.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return {}
        except PermissionError:
            if attempt == _BUSY_RETRIES:
                raise
            time.sleep(_BUSY_SLEEP_S)
    # Refused before json parses it, the same on every stack: the ValueError
    # every caller already catches for a bad file.
    if nests_too_deep(text):
        raise ValueError(f"{NODE_MAP_PATH}: {TOO_DEEP}")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        # Name the file, as the non-object branch does: "Expecting value: line
        # 1 column 1" alone does not say WHICH file is refusing every write.
        raise ValueError(f"{NODE_MAP_PATH}: {exc}") from exc
    except RecursionError as e:
        # The backstop for any nesting the scan did not refuse.
        raise ValueError(f"{NODE_MAP_PATH}: {TOO_DEEP}") from e
    if not isinstance(raw, dict):
        raise ValueError(f"{NODE_MAP_PATH}: not a JSON object")  # noqa: TRY004  # reason: a non-object file is corrupt DATA, the same family as the JSONDecodeError (a ValueError) a torn file raises; callers catch one type for every bad file
    out: dict[str, NodeMapEntry] = {}
    for project, value in raw.items():
        try:
            entry = _map_entry(value)
        except ValueError as exc:
            why = f"{NODE_MAP_PATH}: entry {project!r} is malformed: {exc}"
            if strict:
                cause = MalformedMapEntry(str(project), str(exc))
                cause.__cause__ = exc
                raise ValueError(why) from cause
            get_logger("nodes").warning(
                "node map: %s; skipped by a best-effort read", why
            )
            continue
        # A key out of json.loads is always str: this isinstance narrows the
        # type for ty, it does not tolerate anything.
        if isinstance(project, str):
            out[project] = entry
    return out


def read_node_map() -> dict[str, NodeMapEntry]:
    """``node-map.json`` keyed by project name, tolerantly: whatever makes
    the whole file unreadable -- a map still busy after its retries, a torn
    write, a file that is not a JSON object, one nested deeper than
    ``MAX_JSON_DEPTH`` (refused by a scan before ``json.loads`` walks it) --
    reads as ``{}``. A malformed entry is dropped alone, and nodes.log gets
    one WARNING per dropped key. The map is a record of where things landed,
    and a bad one must never stop a launch or an F2 press. Never write back
    what this returns; see ``load_node_map_strict``."""
    try:
        return _load_node_map(strict=False)
    except (OSError, ValueError, RecursionError):
        return {}


# What every surface says for a map ``load_node_map_strict`` refused.
MAP_UNREAD = "the node map could not be read"


def map_unread_text(exc: BaseException) -> str:
    """``MAP_UNREAD`` naming what refused the map by its CLASS only: the
    error's own text names the map's path and the parser's words, which go
    to nodes.log, never the screen."""
    return f"{MAP_UNREAD} ({type(exc).__name__})"


# G-MERGE: malformed_entry names the entry status's "node sync paused" line shows (round-2 ruling 3); keep it at the K/F merges
def malformed_entry(exc: BaseException) -> str | None:
    """The key of the one entry that made a strict read refuse the map (the
    error's cause is a ``MalformedMapEntry``), or None for any other refusal:
    a torn, busy or non-object file names no entry."""
    cause = exc.__cause__
    return cause.project if isinstance(cause, MalformedMapEntry) else None


def write_node_map(entries: Mapping[str, NodeMapEntry]) -> None:
    """Replace ``node-map.json`` with ``entries`` atomically: a sibling temp
    file unique to this call (``tempfile.mkstemp``), then one ``os.replace``
    (atomic only within a filesystem, hence the sibling -- the
    ``config_io._save_raw_config_atomic`` idiom). A replace a Windows reader
    blocks (``PermissionError``) is retried ``_REPLACE_RETRIES`` times
    ``_REPLACE_SLEEP_S`` apart. A failed write leaves the previous map
    untouched and no temp file behind.

    The PRIMITIVE: atomic, but not serialized against another process's
    read-modify-write. Callers go through ``update_node_map``, which holds the
    cross-process lock around ``load_node_map_strict`` + this write
    (DECISION-13)."""
    payload = {project: dataclasses.asdict(e) for project, e in sorted(entries.items())}
    # allow_nan=False: a non-finite placed_ts would otherwise go to disk as a
    # bare NaN/Infinity literal, which is not JSON.
    text = json.dumps(payload, indent=2, allow_nan=False) + "\n"
    NODE_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Not a pid-derived name: threads share a pid, and a shared temp name made
    # 229 of 300 writes from two writer threads fail.
    fd, tmp_name = tempfile.mkstemp(
        dir=NODE_MAP_PATH.parent, prefix=NODE_MAP_PATH.name + ".", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            # On disk BEFORE the rename: a crash between an unsynced write and
            # the replace can leave a zero-length node-map.json, which the
            # strict reader (rightly) refuses forever after.
            fh.flush()
            os.fsync(fh.fileno())
        _replace_retrying(tmp, NODE_MAP_PATH)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


# Readers take no lock, so on Windows one holding node-map.json makes the
# writer's os.replace fail with PermissionError for as long as it reads --
# the mirror of load_node_map_strict's busy retry. Bounded: ~0.5 s outlasts
# any one read_text; a map held for good still surfaces as the error.
_REPLACE_RETRIES = 20
_REPLACE_SLEEP_S = 0.025


def _replace_retrying(src: Path, dst: Path) -> None:
    replace_retrying(src, dst, retries=_REPLACE_RETRIES, sleep_s=_REPLACE_SLEEP_S)


# The sidecar every map writer holds (DECISION-13): ~/.magent/node-map.lock,
# through lockfile.persistent_lock. NOT lockfile.exclusive_lock -- that one
# never waits and unlinks its file on exit, so a waiter could lock a file the
# holder is about to delete and run beside it. This one waits (bounded) and
# its file is never deleted.
MAP_LOCK_NAME = "node-map"
# Far longer than one read-modify-write. A writer still waiting after this is
# stuck behind a hung process, and says so (LockHeld) rather than hanging.
MAP_LOCK_WAIT_S = 10.0

# Threads of ONE process queue here first, so a fan-out's writers wait on a
# cheap lock instead of polling the file lock against each other.
_MAP_LOCK = threading.Lock()


@contextlib.contextmanager
def map_lock(wait_s: float = MAP_LOCK_WAIT_S) -> Generator[None, None, None]:
    """Hold the node map exclusively across threads AND processes, waiting up
    to ``wait_s`` in all for it. Raises LockHeld (an OSError) when it stays
    taken. ``update_node_map`` is the one production holder; a test holds it
    through here too, so both take the very same lock."""
    deadline = time.monotonic() + wait_s
    if not _MAP_LOCK.acquire(timeout=max(wait_s, 0.0)):
        raise LockHeld("the node map is held by another writer in this process")
    try:
        remaining = max(deadline - time.monotonic(), 0.0)
        with persistent_lock(MAP_LOCK_NAME, wait_s=remaining):
            yield
    finally:
        _MAP_LOCK.release()


def _sweep_stale_temps() -> None:
    """Delete ``node-map.json.*.tmp`` siblings (``write_node_map``'s
    ``mkstemp`` names). Called only under ``map_lock``: every writer holds it
    from mkstemp to replace, so any temp still there belongs to a writer that
    was killed mid-write."""
    for stale in NODE_MAP_PATH.parent.glob(f"{NODE_MAP_PATH.name}.*.tmp"):
        with contextlib.suppress(OSError):
            stale.unlink()


def update_node_map(
    project: str,
    entry: NodeMapEntry | None,
    *,
    expect: NodeMapEntry | None = None,
    wait_s: float = MAP_LOCK_WAIT_S,
) -> dict[str, NodeMapEntry]:
    """Set ``project``'s entry (or remove it, with None), keeping every other
    project's, and return the map as it now stands. The ONE writer entry point
    (DECISION-13): the read and the write happen under ``map_lock``, so `up`,
    `down`, placement and recall running at once each keep the others'
    entries.

    With ``expect``, the change is a compare-and-set: it applies only while
    ``project``'s entry is still exactly ``expect``, checked under the lock.
    `down` clearing the placement it just killed passes the entry it read, so
    a placement a concurrent `up` recorded meanwhile survives.

    Reads through ``load_node_map_strict``: a torn or unreadable map, or one
    holding a malformed entry, raises (ValueError / OSError) and is left as it
    is, never read as ``{}`` -- or without that entry -- and written back over
    every placement. Raises LockHeld when another writer holds the map for
    longer than ``wait_s``."""
    with map_lock(wait_s):
        _sweep_stale_temps()
        current = load_node_map_strict()
        if expect is not None and current.get(project) != expect:
            return current
        if entry is None:
            if project not in current:
                return current
            del current[project]
        else:
            current[project] = entry
        write_node_map(current)
        return current


def open_target(
    project: str, entries: Mapping[str, NodeMapEntry]
) -> tuple[str, str] | None:
    """``(ssh target, folder)`` for opening ``project`` -- a window's name, so
    either a project name or its session id -- in an editor over Remote-SSH.
    None for a project no node holds, a cloud placement (it has no ssh
    target), or an entry with no recorded target or absolute folder -- the
    caller falls through to /api/sessions. Never ``remote_root`` as the
    folder: it keeps its ``~`` (DECISION-11) and a Remote-SSH folder URI
    does not expand one.

    Both values land in an editor argv, so a value the bring-up writer would
    never have recorded is None too (a tampered or buggy map): a folder that
    is not absolute or carries a control character (the writer's
    ``remote_mux._clean_absolute`` rule; ``-`` can't lead an absolute path, so
    no VS Code flag either), and a target that would read as an ssh option or
    has no host after its ``@`` (a hostless authority degrades to a LOCAL
    open of a node path)."""
    entry = entries.get(project) or next(
        (e for e in entries.values() if e.sid == project), None
    )
    if entry is None or entry.nick == NODE_CLOUD:
        return None
    target, cwd = entry.target, entry.cwd
    if not cwd.startswith("/") or any(unicodedata.category(ch) == "Cc" for ch in cwd):
        return None
    if target.startswith("-") or not target.rpartition("@")[2]:
        return None
    return target, cwd


def placement_of(
    proj: ProjectConfig, entries: Mapping[str, NodeMapEntry]
) -> tuple[str, NodeMapEntry] | None:
    """``(map key, entry)`` recording where ``proj`` was placed, or None: by
    its project name first, else by its session id -- a title edited since the
    bring-up can keep its sid, and the session it names still runs. The order
    ``open_target`` reads in. `down` asks this both to decide where to act and
    what to kill, so the two answers cannot diverge."""
    name = project_name(proj)
    if name in entries:
        return name, entries[name]
    sid = node_sid(proj)
    return next(((k, e) for k, e in entries.items() if e.sid == sid), None)


# A portable Unix login (useradd's default NAME_REGEX, minus the trailing-$
# machine-account form). Checked only on the DERIVED user: an explicit
# settings.nodes.<nick>.user is the operator's word.
_NODE_LOGIN = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


def node_for_nick(
    config: MagentConfig, nick: str, *, local_user: str, label: str | None = None
) -> Node:
    """The pool node ``nick``, fully resolved -- the D4 user rule in its one
    home. Raises NodeConfigError.

    ``label`` (a project path) prefixes the unknown-nick error only: it is the
    one that is about the caller's reference. The other two name
    ``settings.nodes.<nick>``, the thing to fix. A nick read from the node map
    may have left ``settings.nodes`` since it was written; such a caller must
    catch NodeConfigError and re-place, never surface it.
    """
    prefix = f"{label}: " if label else ""
    pool = config.settings.nodes
    entry = pool.get(nick)
    if entry is None:
        known = ", ".join(sorted(pool)) or "none"
        raise NodeConfigError(
            f"{prefix}node {nick!r} is not in settings.nodes; known nodes: {known}"
        )
    user = entry.user if entry.user is not None else local_user.lower()
    if not user:
        raise NodeConfigError(
            f"settings.nodes.{nick}.user is not set and the local username is "
            "unknown; set it explicitly"
        )
    if entry.user is None and not _NODE_LOGIN.fullmatch(user):
        raise NodeConfigError(
            f"settings.nodes.{nick}.user is not set and the local username "
            f"{local_user!r} is not a node login ({user!r} does not match "
            f"{_NODE_LOGIN.pattern}); set it explicitly"
        )
    if entry.user is None and user == "root":
        raise NodeConfigError(
            f"settings.nodes.{nick}: magent is running as root and would run "
            'sessions as root on the node; write "user": "root" to mean it (D4)'
        )
    return Node(
        nick=nick,
        host=entry.host,
        user=user,
        root=entry.root,
        account=entry.account,
        max_chats=entry.max_chats,
    )


def resolve(
    config: MagentConfig,
    proj: ProjectConfig,
    *,
    local_user: str,
    placed: str | None = None,
) -> Node:
    """The node ``proj`` runs on, fully resolved. Raises NodeConfigError.

    ``placed`` is the nick placement chose for a ``"node": "auto"`` project; a
    pinned project ignores it. ``local_user`` is ``env.local_username()``,
    passed in so this stays pure. A node with no ``user`` runs as the local
    user, lowercased to match the per-person node account convention (D4). That
    derived name must be a login ssh can use (a Windows ``USERNAME`` such as
    ``"Alice Example"`` is not), and it may never be root -- running sessions as
    root has to be written down.
    """
    if proj.node is None:
        raise NodeConfigError(f"{proj.path}: not a node project")
    if is_cloud(proj):
        raise NodeConfigError(
            f'{proj.path}: "node": "cloud" runs on the cloud backend, not a pool '
            "machine; it has no Node to resolve"
        )
    nick = placed if proj.node == NODE_AUTO else proj.node
    if nick is None:
        raise NodeConfigError(
            f'{proj.path}: "node": "auto" needs a placement before it can resolve'
        )
    pool = config.settings.nodes
    if proj.node == NODE_AUTO and nick not in pool:
        known = ", ".join(sorted(pool)) or "none"
        raise NodeConfigError(
            f"{proj.path}: placement chose {nick!r}, which is no longer in "
            f"settings.nodes; re-place (known nodes: {known})"
        )
    return node_for_nick(config, nick, local_user=local_user, label=proj.path)


# --- The per-node mirror (written by node_sync, read by status/recall) -------
#   <nick>/sessions.json        {"ts": <PC epoch>, "sessions": [...]}: liveness
#   <nick>/load.jsonl           one LoadSample per line, ts on the PC's clock
#   <nick>/pull.json            {sid: {"since": <node epoch>, "realpath": ...}}
#   <nick>/<sid>/transcripts/   the node's ~/.claude/projects/<dir>/ contents
#   <nick>/<sid>/state/         that session's ~/.magent/state records
# Every path reads NODES_DIR at CALL time (never a second import-bound Path),
# so the test-isolation redirect of NODES_DIR covers all of them.

# A session directory sits beside these per-node files; no sid may take a name.
_RESERVED_NAMES = frozenset(
    {"sessions.json", "load.jsonl", "pull.json", "node-map.json"}
)
# Every path part must be a legal file name on THIS PC, which may be Windows.
_UNSAFE_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
# ntpath's reserved set on 3.13 (ntpath.isreserved is 3.13+, so it is copied):
# the superscript digits count as COM/LPT numbers too.
_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{c}" for c in "123456789¹²³"),
        *(f"LPT{c}" for c in "123456789¹²³"),
    }
)


def _safe_part(part: str) -> bool:
    # A part ending in "." or " " is refused outright (Windows drops them), so
    # the device check needs only ntpath's: the stem before the FIRST dot,
    # trailing spaces dropped -- "CON .jsonl" opens the console.
    return (
        part not in ("", ".", "..")
        and _UNSAFE_CHARS.search(part) is None
        and not part.endswith((".", " "))
        and part.split(".", 1)[0].rstrip(" ").upper() not in _DEVICE_NAMES
    )


# A sid is printed as well as joined: DEL and the C1 controls are refused
# with C0 (node_sync._CONTROL's range) -- 0x9b is a CSI to a terminal.
_DEL_OR_C1 = re.compile(r"[\x7f-\x9f]")


def pullable_sid(sid: str) -> bool:
    """Can ``sid`` name a directory under ``~/.magent/nodes/<nick>/`` here?"""
    return (
        _safe_part(sid)
        and sid not in _RESERVED_NAMES
        and _DEL_OR_C1.search(sid) is None
    )


def node_dir(nick: str, *, nodes_dir: Path | None = None) -> Path:
    return (nodes_dir if nodes_dir is not None else NODES_DIR) / nick


def transcripts_dir(nick: str, sid: str, *, nodes_dir: Path | None = None) -> Path:
    """Where the daemon mirrors a node session's Claude project directory:
    its CONTENTS (``<uuid>.jsonl``, ``<uuid>/subagents/``, ``memory/``).
    ``sid`` is joined VERBATIM: ``psmux.session_name`` keeps ``/`` and ``\\``,
    so a node-map sid like ``/etc`` would resolve outside the node dir --
    callers (the attention reader, recall) pass it through
    ``pullable_sid`` first."""
    return node_dir(nick, nodes_dir=nodes_dir) / sid / "transcripts"


def state_dir(nick: str, sid: str, *, nodes_dir: Path | None = None) -> Path:
    """Where the daemon mirrors a node session's agent-state records.
    ``sid`` is joined VERBATIM, exactly as in ``transcripts_dir``: callers
    pass a node-map sid through ``pullable_sid`` first."""
    return node_dir(nick, nodes_dir=nodes_dir) / sid / "state"


def sessions_path(nick: str, *, nodes_dir: Path | None = None) -> Path:
    return node_dir(nick, nodes_dir=nodes_dir) / "sessions.json"


def load_path(nick: str, *, nodes_dir: Path | None = None) -> Path:
    return node_dir(nick, nodes_dir=nodes_dir) / "load.jsonl"


def pull_marks_path(nick: str, *, nodes_dir: Path | None = None) -> Path:
    return node_dir(nick, nodes_dir=nodes_dir) / "pull.json"


def write_text_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` in one ``os.replace`` from a sibling temp
    file (atomic only within a filesystem, hence the sibling). The temp name
    comes from ``tempfile.mkstemp`` -- unique across processes AND threads (the
    daemon writes several nodes at once) -- and ends in ``.tmp``, never
    ``.json``: readers glob ``*.json`` in a mirror dir and must never see a
    half-written file. A failed write leaves the old file and no temp behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            # fdopen never took ownership: close the raw fd here, or it leaks
            # (and on Windows an open handle also blocks the unlink below).
            os.close(fd)
            raise
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def write_json_atomic(path: Path, data: object) -> None:
    """``write_text_atomic`` of ``data`` as JSON. A NaN or infinity raises
    ValueError before any file is touched -- ``NaN`` is not JSON, and a
    non-finite timestamp would make every staleness check lie."""
    write_text_atomic(path, json.dumps(data, indent=2, allow_nan=False) + "\n")


@dataclass(frozen=True)
class NodeSessions:
    """A node's tmux session list as of the last successful pull (``ts`` is
    this PC's clock). The daemon rewrites it every tick the node answers, so
    an old ``ts`` means unreachable, never dead."""

    ts: float
    sessions: tuple[str, ...]


def read_sessions(nick: str, *, nodes_dir: Path | None = None) -> NodeSessions | None:
    """``<nick>/sessions.json``, or None when it is missing or not a snapshot.
    A non-finite ``ts`` is not a snapshot: it would read as fresh forever.
    Neither is a ``sessions`` list holding any non-string: that is corruption,
    and silently dropping the odd entry would report a live session dead."""
    try:
        text = sessions_path(nick, nodes_dir=nodes_dir).read_text(encoding="utf-8")
        # Nested past the bound is no snapshot, refused before json parses it.
        raw = None if nests_too_deep(text) else json.loads(text)
    # RecursionError: the backstop for any nesting the scan did not refuse.
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    ts, names = raw.get("ts"), raw.get("sessions")
    # bool is an int subclass: `"ts": true` is corruption, not 1.0.
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    # float() of a 309-digit int raises OverflowError: not a snapshot either.
    try:
        ts_f = float(ts)
    except OverflowError:
        return None
    if not math.isfinite(ts_f) or not isinstance(names, list):
        return None
    if not all(isinstance(n, str) for n in names):
        return None
    return NodeSessions(ts=ts_f, sessions=tuple(names))


def sessions_stale(
    snap: NodeSessions | None, *, pull_interval_s: float, now: float
) -> bool:
    """Spec §7: a snapshot more than two pull intervals older OR newer than
    ``now`` reads ``stale``; a wall clock that jumped backwards therefore
    reads stale for at most one tick, never fresh forever."""
    return snap is None or abs(now - snap.ts) > 2 * pull_interval_s


def _is_env_file(name: str) -> bool:
    return name == ".env" or name.startswith(".env.")


def _from_git_listing(repo: Path, ignored: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for entry in ignored:
        if entry.endswith("/"):
            # A wholly ignored directory is never descended (node_modules is
            # not a push); only a fixed path that lives inside it can ship.
            # Listed unlooked-at: _push judges it like any git hit (the
            # credential stores first), so one file has one outcome however
            # git listed it -- an unreadable one warns, a missing one is none.
            found += [repo / fixed for fixed in _PUSH_FIXED if fixed.startswith(entry)]
        elif _is_env_file(entry.rsplit("/", 1)[-1]) or entry in _PUSH_FIXED:
            # git emits '/' on every OS, like the _PUSH_FIXED literals.
            found.append(repo / entry)
    return found


# What Path.resolve raises when a path cannot be resolved: a symlink loop
# (RuntimeError before Python 3.13, OSError from 3.13 on), an OS error, or a
# name the OS rejects (ValueError: an embedded NUL). The one list; both
# resolve helpers catch exactly this.
_RESOLVE_ERRORS = (OSError, RuntimeError, ValueError)


def _try_resolve(path: Path) -> Path | None:
    """``path`` resolved (symlinks followed), or None when it cannot be
    (``_RESOLVE_ERRORS``). Each caller states its own policy for None."""
    try:
        return path.resolve()
    except _RESOLVE_ERRORS:
        return None


def _resolved(path: Path) -> Path:
    """``path`` resolved, or a NodeConfigError naming it, chained to the OS's
    own error: a recipe cannot place a repo it cannot locate. The message
    reaches the screen, so it names that error by class; its words (another
    path among them) are the chained cause's, for nodes.log."""
    try:
        return path.resolve()
    except _RESOLVE_ERRORS as exc:
        raise NodeConfigError(
            f"{path}: cannot be resolved ({type(exc).__name__})"
        ) from exc


# The stat errors that mean "nothing is there": no such entry, a parent that
# is a file, a symlink loop, or a name Windows cannot hold (ERROR_INVALID_NAME,
# ERROR_CANT_RESOLVE_FILENAME). Every other OSError -- a folder this user may
# not read, a drive that is not ready -- is unknown, and unknown is never
# absent: ``path_mode`` raises it.
_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})
_ABSENT_WINERRORS = frozenset({123, 1921})


def path_mode(path: Path) -> int | None:
    """``path``'s ``st_mode`` (symlinks followed); None when nothing is there.
    Raises OSError when that cannot be told. The one existence check on the
    node path: from Python 3.14 ``Path.is_dir``/``is_file``/``exists`` answer
    False for EVERY OSError (on Windows they no longer stat at all), where
    3.10-3.13 raised -- an unreadable folder would read "not there" on one
    version and fail on another. ``os.stat`` answers alike on all of them."""
    try:
        return os.stat(path).st_mode
    except ValueError:
        return None  # a name the OS cannot hold (an embedded NUL)
    except OSError as exc:
        if (
            exc.errno in _ABSENT_ERRNOS
            or getattr(exc, "winerror", None) in _ABSENT_WINERRORS
        ):
            return None
        raise


def path_exists(path: Path) -> bool:
    """``Path.exists`` that raises when it cannot tell (``path_mode``)."""
    return path_mode(path) is not None


def path_is_dir(path: Path) -> bool:
    """``Path.is_dir`` that raises when it cannot tell (``path_mode``)."""
    mode = path_mode(path)
    return mode is not None and stat.S_ISDIR(mode)


def path_is_file(path: Path) -> bool:
    """``Path.is_file`` that raises when it cannot tell (``path_mode``)."""
    mode = path_mode(path)
    return mode is not None and stat.S_ISREG(mode)


def _workspace_root_files(project_dir: Path) -> list[Path]:
    # A workspace root is not a repo, so git lists nothing there -- its own env
    # files and local Claude settings would otherwise never leave this PC.
    try:
        entries = list(project_dir.iterdir())
    except (OSError, ValueError) as exc:
        # By class, chained, as ``_resolved`` does.
        raise NodeConfigError(
            f"{project_dir}: cannot be listed ({type(exc).__name__})"
        ) from exc
    found = [p for p in entries if _is_env_file(p.name) and path_is_file(p)]
    found += [project_dir / f for f in _PUSH_FIXED if path_is_file(project_dir / f)]
    return found


def _inside_a_repo(project_dir: Path, states: Sequence[LocalGitState]) -> bool:
    """Is ``project_dir`` one of ``states``' repos, or inside one? Judged on
    RESOLVED paths: a project configured as a junction/symlink to its repo, or
    as a monorepo subdirectory, is still inside it -- and the root listing,
    which cannot tell a tracked ``.env.example`` from an ignored ``.env``,
    must not run there. (``recipe_for`` refuses a project inside a larger repo;
    ``push_set`` stays safe for one regardless.) A path that will not resolve
    counts as inside: the fail-safe direction ships less."""
    root = _try_resolve(project_dir)
    repos = [_try_resolve(state.path) for state in states]
    if root is None or None in repos:
        return True
    return any(repo is not None and root.is_relative_to(repo) for repo in repos)


def _forbidden_roots(home: Path) -> list[tuple[PurePath, bool]]:
    """Each ``_NEVER_PUSHED`` entry under ``home``, resolved (a store that is
    itself a symlink is judged where it lands), paired with "is a directory".
    A store that will not resolve is judged at its own lexical place -- under
    the RESOLVED home, so a home reached through a symlink still matches the
    resolved targets ``_is_forbidden`` is handed (fail toward shipping less)."""
    base = _try_resolve(home) or home
    stores = [
        (base / entry.rstrip("/"), entry.endswith("/")) for entry in _NEVER_PUSHED
    ]
    return [(_try_resolve(store) or store, is_dir) for store, is_dir in stores]


def _folded(path: PurePath) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


def _is_forbidden(target: PurePath, forbidden: Sequence[tuple[PurePath, bool]]) -> bool:
    """``target`` (already resolved) is a credential file, or lies under a
    credential directory. Casefolded on EVERY OS: a PosixPath compares
    case-sensitively, but APFS does not, so ``.SSH/id_ed25519`` IS the key
    there. On a case-sensitive filesystem the refusal is merely cautious --
    the fail-safe direction."""
    parts = _folded(target)
    for store, is_dir in forbidden:
        store_parts = _folded(store)
        if parts == store_parts or (
            is_dir and parts[: len(store_parts)] == store_parts
        ):
            return True
    return False


def _shippable_git_target(
    path: Path, forbidden: Sequence[tuple[PurePath, bool]]
) -> Path | None:
    """A path git's listing reported is a snapshot claim: its resolved target
    (symlinks followed) when it is a regular file now and not a credential
    store's, else None -- gone since the listing included. Raises OSError when
    whether it is a file cannot be told (``path_mode``): the caller skips it
    too, but says so."""
    target = _try_resolve(path)
    if target is None or _is_forbidden(target, forbidden):
        return None
    mode = path_mode(target)
    return target if mode is not None and stat.S_ISREG(mode) else None


def _listed_name(hit: Path, repo: Path, root: Path) -> str:
    """How a warning names a git hit: as git listed it, under its repo's place
    in the project (``api/cfg/.env`` in a workspace), or absolute when the repo
    is not under the project."""
    base = _try_resolve(repo)
    if base is not None and base.is_relative_to(root):
        return (base.relative_to(root) / hit.relative_to(repo)).as_posix()
    return str(hit)


def _classify_extras(
    project_dir: Path,
    extras: Sequence[str],
    forbidden: Sequence[tuple[PurePath, bool]],
) -> tuple[list[Path], list[str]]:
    shipped: list[Path] = []
    warnings: list[str] = []
    # Both sides resolved: a symlink inside the project that points out of it
    # is outside, and so is a project reached through a symlinked parent.
    root = _resolved(project_dir)
    for extra in extras:
        target = _try_resolve(project_dir / extra)
        if target is None:
            warnings.append(f"push: {extra} cannot be resolved; skipped")
        elif not target.is_relative_to(root):
            warnings.append(f"push: {extra} is outside the project; skipped")
        elif _is_forbidden(target, forbidden):
            warnings.append(f"push: {extra} is never pushed (credentials); skipped")
        elif (mode := path_mode(target)) is not None and stat.S_ISDIR(mode):
            warnings.append(f"push: {extra} is a directory; list its files; skipped")
        elif mode is None or not stat.S_ISREG(mode):
            warnings.append(f"push: {extra} does not exist; skipped")
        else:
            shipped.append(_named_path(project_dir, extra, target, root))
    return shipped, warnings


def _named_path(project_dir: Path, extra: str, target: Path, root: Path) -> Path:
    """Where a validated extra ships: the path the user WROTE, normalized
    (``./a//b`` is ``a/b``), so a symlink ships under its own name rather than
    its target's. Only when that name still lands on ``target`` and lies
    lexically inside ``project_dir``; otherwise (a ``..`` through a symlinked
    directory, which POSIX resolves differently from the lexical collapse)
    the validated target's own place."""
    named = Path(os.path.normpath(project_dir / extra))
    if named.is_relative_to(project_dir) and _try_resolve(named) == target:
        return named
    return project_dir / target.relative_to(root)


def _one_per_file(found: Sequence[Path], project_dir: Path) -> tuple[Path, ...]:
    """``found`` with each file once, sorted. A file is its NAME in its resolved
    directory: a linked project reaches ``repo/.env`` through git's listing and
    ``link/.env`` through an extra, and that is one push, kept under the path
    lexically inside ``project_dir``.

    Two names for one target both ship only when the link is a FILE symlink
    (``a.json -> b.json``: two names in one directory, and the node needs
    both). Through a DIRECTORY symlink (``cfg -> shared``) an extra's
    ``cfg/.env`` and git's ``shared/.env`` share a resolved directory and a
    name, so they collapse to one entry.

    On Windows ``WindowsPath`` equality is case-insensitive, so ``.ENV`` and
    ``.env`` dedupe there. ``PosixPath`` equality is not: two genuinely
    different files on a case-sensitive filesystem rightly both ship, but one
    file reached under two casings on a case-insensitive one (macOS APFS)
    double-ships (pre-existing, deliberately not fixed here)."""
    kept: dict[Path, Path] = {}
    for path in found:
        key = (_try_resolve(path.parent) or path.parent) / path.name
        held = kept.get(key)
        if held is None or (
            path.is_relative_to(project_dir) and not held.is_relative_to(project_dir)
        ):
            kept[key] = path
    return tuple(sorted(kept.values(), key=str))


def _under_root(path: Path, root: Path, project_dir: Path) -> Path:
    """A push entry re-spelled under the RESOLVED project ``root``, so the
    Recipe can promise ``path.relative_to(local_root)``. One lexically under
    the configured ``project_dir`` (an extra or a workspace-root file named
    through a link) keeps its tail -- its own name -- and swaps the prefix,
    which resolves to ``root``. One already under ``root`` is kept. Otherwise
    (a git hit listed under a repo reached through a link) its directory is
    resolved, as ``_one_per_file`` keys it. A file under none of these would
    land outside the node folder: a NodeConfigError, never a push. ``_push``
    already drops every entry whose target resolves outside ``root``, so this
    is a guard that should never fire."""
    if path.is_relative_to(project_dir):
        return root / path.relative_to(project_dir)
    if path.is_relative_to(root):
        return path
    parent = _try_resolve(path.parent)
    if parent is not None and parent.is_relative_to(root):
        return parent / path.name
    raise NodeConfigError(f"{path}: would ship from outside the project {root}")


def _push(
    project_dir: Path,
    states: Sequence[LocalGitState],
    *,
    home: Path,
    extras: Sequence[str],
) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """``push_set`` and ``push_warnings`` in one pass: each extra resolved once,
    the credential stores resolved once."""
    forbidden = _forbidden_roots(home)
    root = _resolved(project_dir)
    found: list[Path] = []
    warnings: list[str] = []
    for state in states:
        for hit in _from_git_listing(state.path, state.ignored):
            try:
                target = _shippable_git_target(hit, forbidden)
            except OSError as exc:
                # Still skipped -- a listed file is a snapshot claim -- but
                # never silently: the class on screen, the rest in the log.
                name = _listed_name(hit, state.path, root)
                get_logger("nodes").warning("push file %s: %s", hit, exc)
                warnings.append(
                    f"push: {name} cannot be read ({type(exc).__name__}); skipped"
                )
                continue
            if target is None:
                continue
            # git DESCENDS a junction/directory link (Git for Windows lists
            # `cfg/.env` when `cfg` is a junction out of the project), so a
            # hit is held to the same rule as an extra: resolved, inside.
            if not target.is_relative_to(root):
                name = _listed_name(hit, state.path, root)
                warnings.append(f"push: {name} is outside the project; skipped")
                continue
            found.append(hit)
    if not _inside_a_repo(project_dir, states):
        found += _workspace_root_files(project_dir)
    shipped, extra_warnings = _classify_extras(project_dir, extras, forbidden)
    warnings += extra_warnings
    return _one_per_file([*found, *shipped], project_dir), tuple(warnings)


def push_set(
    project_dir: Path,
    states: Sequence[LocalGitState],
    *,
    home: Path,
    extras: Sequence[str] = (),
) -> tuple[Path, ...]:
    """The local files a bring-up ships beside the clone (spec §8).

    Per repo, from git's ignored listing: ``.env``/``.env.*`` at any depth,
    ``.claude/settings.local.json``, ``CLAUDE.local.md``, an ignored
    ``.mcp.json``. A workspace root's own copies. Then ``extras`` (a project's
    ``push``). Tracked files never ship, ignored directories are never
    descended, nothing under ``home``'s credential stores ever ships, and an
    extra must resolve (symlinks followed) inside ``project_dir``. A git hit
    ships only while it is a regular file, and -- like an extra -- only when it
    resolves inside ``project_dir`` (git descends a junction or directory link
    that leads out of the project). The workspace-root listing runs only
    when ``project_dir`` -- resolved -- is inside none of ``states``' repos
    (``_inside_a_repo``). Sorted, one entry per file (``_one_per_file``),
    absolute."""
    return _push(project_dir, states, home=home, extras=extras)[0]


def push_warnings(
    project_dir: Path, extras: Sequence[str], *, home: Path
) -> tuple[str, ...]:
    """Why an entry in a project's ``push`` will not ship -- missing, outside
    the project, a directory, a credential store, or a path that will not
    resolve. Warnings, never errors (spec §8)."""
    return tuple(_classify_extras(project_dir, extras, _forbidden_roots(home))[1])


# A URL with a scheme (RFC 3986's scheme grammar, so `git+https` counts), split
# into scheme, authority (up to the first '/', '?' or '#') and the rest.
_SCHEME_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)(.*)", re.DOTALL)
# git's remote-helper form `<transport>::<address>` (same scheme grammar as
# git's is_urlschemechar), split into the transport and the address.
_TRANSPORT_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)::(.*)", re.DOTALL)
# Schemes whose login is an ssh user (`git@`), not a secret.
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})


def _without_credentials(url: str) -> tuple[str, bool]:
    """``url`` without the credentials its userinfo carries, and whether any
    were stripped. They would otherwise land in the node's ``.git/config``,
    the Recipe's repr and every log line.

    A ``<transport>::<address>`` URL (git's remote-helper form, e.g.
    ``https::https://u:pw@h``) is peeled layer by layer -- a stacked prefix
    included -- and its address judged by the rules below; every transport
    prefix is re-attached byte-for-byte. An address that is no URL (``ext::``
    carries a command) therefore passes through untouched.

    Only a ``scheme://`` URL is inspected; scp-like ``git@host:org/repo`` and
    anything schemeless pass through byte-for-byte, as does a URL whose
    authority has no '@'. The userinfo is everything before the authority's
    LAST '@' (an IPv6 ``[...]`` host holds none). An ssh-family scheme keeps
    its login and loses only the password (``ssh://user:pw@h`` ->
    ``ssh://user@h``; ``ssh://git@h`` is untouched; an empty login goes with
    its password, ``ssh://:pw@h`` -> ``ssh://h``). Every other scheme loses
    the WHOLE userinfo: a token-only login (``https://ghp_...@h``) is the
    credential. A userinfo holding nothing but ':' (or an ssh password that
    is empty) is no credential: the URL is left byte-for-byte and not
    reported as stripped. A stripped URL's scheme is lowercased."""
    peeled = _peeled(url)
    if peeled is None:
        return url, False
    prefix, address = peeled
    stripped = _without_userinfo_secret(address)
    if stripped is None:
        return url, False
    return f"{prefix}{stripped}", True


def _peeled(url: str) -> tuple[str, str] | None:
    """``url``'s stacked ``<transport>::`` prefix and the ``scheme://``
    address under it (see ``_without_credentials``), or None when there is no
    such address."""
    prefix = ""
    address = url
    while _SCHEME_URL.fullmatch(address) is None:
        transport = _TRANSPORT_URL.fullmatch(address)
        if transport is None:
            return None
        prefix += f"{transport.group(1)}::"
        address = transport.group(2)
    return prefix, address


def _userinfo_password(url: str) -> str:
    """The password in ``url``'s userinfo (the part after its first ':'), ""
    when it has none. Read by the rules of ``_without_credentials``."""
    peeled = _peeled(url)
    match = _SCHEME_URL.fullmatch(peeled[1]) if peeled is not None else None
    if match is None:
        return ""
    return match.group(2).rpartition("@")[0].partition(":")[2]


def _without_userinfo_secret(url: str) -> str | None:
    """A ``scheme://`` ``url`` with its credential removed (the rules of
    ``_without_credentials``), or None when it carries no credential."""
    match = _SCHEME_URL.fullmatch(url)
    if match is None:
        return None
    scheme, authority, rest = match.groups()
    userinfo, at, host = authority.rpartition("@")
    if not at or not userinfo.replace(":", ""):
        return None
    scheme = scheme.lower()
    if scheme in _SSH_SCHEMES:
        login, _colon, password = userinfo.partition(":")
        if not password:
            return None
        if not login:
            return f"{scheme}://{host}{rest}"
        return f"{scheme}://{login}@{host}{rest}"
    return f"{scheme}://{host}{rest}"


def project_name(proj: ProjectConfig) -> str:
    """The name a project goes by: its title, else its folder's leaf name. The
    node map's key, and -- sanitized -- its session id. One function, so the
    map, the sid and ``recipe_for`` can never disagree about a project."""
    return proj.title or get_leaf_name(proj.path)


def node_sid(proj: ProjectConfig) -> str:
    """The tmux session id of ``proj`` on its node: the same sanitizer every
    local session uses, so a node session and its window share one name."""
    return session_name(project_name(proj))


def node_projects(
    config: MagentConfig, group: str | None = None
) -> list[ProjectConfig]:
    """The enabled projects that run on a pool node (pinned or ``auto``), in
    config order, one per session id. Cloud projects are not pool projects, and
    an IDE project stays on this PC (there is no agent to host). The group
    filter matches ``psmux.eligible_projects``': case-insensitive."""
    out: list[ProjectConfig] = []
    seen: set[str] = set()
    for proj in config.projects:
        if not proj.enabled or not runs_on_node(proj):
            continue
        if group and (not proj.group or proj.group.lower() != group.lower()):
            continue
        if is_ide_tool(proj.tool or config.settings.default_tool):
            continue
        sid = node_sid(proj)
        if sid in seen:
            continue
        seen.add(sid)
        out.append(proj)
    return out


def _not_a_folder_name(name: str) -> bool:
    """``name`` cannot be the node folder: ``.``/``..`` (``..`` climbs to the
    node user's HOME), a control character, or a trailing dot or space --
    Windows opens ``api.`` as ``api``, so the local and remote names would
    diverge."""
    return (
        name in {".", ".."}
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name)
        or name.endswith((".", " "))
    )


def remote_root_for(node: Node, project_dir: Path) -> str:
    """Where ``project_dir`` lives on ``node``: the node's root plus the local
    folder's NAME (never its path). A folder with no name -- a drive root such
    as ``C:\\`` or ``/`` -- is refused: it would land AT the node's root, among
    every other project's folder. So is a name that is not a folder name
    (``_not_a_folder_name``): refused, never rewritten.

    The result is UNQUOTED and may start with ``~``, which stays unexpanded. A
    placement caller must run it through ``absolute_remote()`` BEFORE any
    ``shlex.quote`` -- a quoted ``~`` is never expanded by the node's shell."""
    return _remote_root_under(node.root, project_dir)


# The root spelled for a folder whose node nobody can tell -- an ``auto``
# project while the map is unreadable (D17's "(node unknown)").
UNKNOWN_NODE_ROOT = "(node unknown)"


def unknown_node_remote_root(project_dir: Path) -> str:
    """``remote_root_for`` when the node is UNKNOWN, not absent: the same
    folder-name refusals, under ``UNKNOWN_NODE_ROOT``. Only for the fleet
    folder check, which compares leaves alone -- nothing is dialed with it."""
    return _remote_root_under(UNKNOWN_NODE_ROOT, project_dir)


def on_unknown_node(recipe: Recipe) -> bool:
    """Whether ``recipe``'s folder came from ``unknown_node_remote_root``."""
    return recipe.remote_root.startswith(f"{UNKNOWN_NODE_ROOT}/")


def _remote_root_under(root: str, project_dir: Path) -> str:
    name = project_dir.name
    if not name:
        raise NodeConfigError(f"{project_dir}: a drive root cannot be a node project")
    if _not_a_folder_name(name):
        raise NodeConfigError(f"{project_dir}: {name!r} cannot name a node folder")
    return f"{root.rstrip('/')}/{name}"


def folder_leaf(recipe: Recipe) -> str:
    """The node folder NAME ``recipe`` lands in: what the leaf rule keys on."""
    return recipe.remote_root.rstrip("/").rsplit("/", 1)[-1]


def remote_root_collisions(recipes: Sequence[Recipe]) -> list[tuple[Recipe, ...]]:
    """Every group of two or more ``recipes`` that would share a node folder
    NAME -- the one statement of that rule. Groups come in the order their
    first member appears, members in input order; the same Recipe object
    given twice is one member, not a collision.

    ``remote_root_for`` keys on the local folder's leaf name, so ``C:/a/api``
    and ``C:/b/api`` both become ``<root>/api`` -- one clone would overwrite
    the other. The key is the LEAF (the last ``/`` segment of
    ``remote_root``) across the whole fleet, not the full path and not the
    node: ``auto`` placement may later co-locate any two projects on one
    node, and two projects with one leaf under different roots would then
    collide. So a caller checks the whole fleet's recipes, never one node's.
    Pure."""
    groups: dict[str, list[Recipe]] = {}
    for recipe in recipes:
        group = groups.setdefault(folder_leaf(recipe), [])
        if not any(member is recipe for member in group):
            group.append(recipe)
    return [tuple(group) for group in groups.values() if len(group) > 1]


def remote_root_collision_text(group: Sequence[Recipe]) -> str:
    """Why ``group`` (one of ``remote_root_collisions``) cannot run: names
    every project and every folder in it, and the fix."""
    names = [repr(recipe.project) for recipe in group]
    who = f"{', '.join(names[:-1])} and {names[-1]}"
    folders = ", ".join(recipe.remote_root for recipe in group)
    return (
        f"projects {who} would share the node folder name "
        f"{folder_leaf(group[0])!r} ({folders}); a node folder is named after "
        "the local folder and any two projects may land on one node, so rename "
        "one of them"
    )


def assert_distinct_remote_roots(recipes: Sequence[Recipe]) -> None:
    """Raise NodeConfigError, naming the whole group, for the first of
    ``remote_root_collisions(recipes)``; do nothing when there is none. A
    caller that must refuse only the colliding projects (a bring-up batch)
    reads ``remote_root_collisions`` itself. Pure."""
    collisions = remote_root_collisions(recipes)
    if collisions:
        raise NodeConfigError(remote_root_collision_text(collisions[0]))


def absolute_remote(path: str, home: str) -> str:
    """``path`` with a leading ``~`` expanded against the node's ``home`` (what
    ``printenv HOME`` said there). The node's shell would expand it too, but a
    path that crosses as an argument or into JSON must already be absolute.
    ``home``'s trailing slashes are dropped once, so ``~`` and ``~/x`` spell
    the home alike (``/`` stays ``/``)."""
    base = home.rstrip("/")
    if path == "~":
        return base or "/"
    if path.startswith("~/"):
        return f"{base}/{path[2:]}"
    return path


def refusal_for(
    state: LocalGitState, *, allow_dirty: bool = False, cloud: bool = False
) -> str | None:
    """Why ``state``'s repo cannot be reproduced on a node, naming the fix; or
    None. D7: magent never runs the fix. ``allow_dirty`` accepts a dirty or
    unpushed tree (the node gets origin's copy); it cannot conjure an origin,
    a branch or a first commit, so those three are refused regardless. A
    whitespace-only url is no origin; an empty branch is refused as a detached
    HEAD (there is no branch to push or check out); a branch with no commits
    never names ``git push``, which would fail ("src refspec does not match
    any"). ``cloud`` words the three structural refusals for a cloud session
    (it clones from GitHub) instead of a node (it clones from origin)."""
    who = "the cloud session" if cloud else "the node"
    source = "GitHub" if cloud else "origin"
    if not state.url.strip():
        return (
            f"{state.path}: no 'origin' remote; {who} clones from {source} -- "
            "add one and push"
        )
    if state.detached or not state.branch:
        return (
            f"{state.path}: HEAD is detached; {who} checks out a branch -- "
            "run git switch <branch> first"
        )
    if state.no_commits:
        return (
            f"{state.path}: branch {state.branch} has no commits yet; {who} "
            f"checks out a branch from {source} -- make a first commit and push"
        )
    if allow_dirty:
        return None
    if state.dirty:
        return (
            f"{state.path}: uncommitted changes (dirty tree) would not be on the "
            "node; commit and push them, or pass --allow-dirty"
        )
    if state.unpushed:
        return (
            f"{state.path}: branch {state.branch} has commits not on origin; run "
            f"git push -u origin {state.branch}, or pass --allow-dirty"
        )
    return None


# How a vetted file is opened -- by the payload (``remote_mux._read_regular``)
# and by ``_memory_state``'s look at each memory file, so what the recipe
# finds it cannot open is what the payload cannot read: never through a
# final-component link, never blocking on a FIFO. Read off the module, so
# Windows (which has neither flag, and wants O_BINARY) needs no
# `sys.platform` branch.
READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def _memory_is_link(memory: Path) -> bool:
    """Is the memory folder ``memory`` itself a link? Decided by ``realpath``:
    resolving it must change nothing but its parent's own resolution -- so a
    link ABOVE it (a dotfiles ``~/.claude``) is not one, and a Windows
    junction, which is no symlink to pathlib, is."""
    real = Path(os.path.realpath(memory))
    return real != Path(os.path.realpath(memory.parent)) / memory.name


def walk_memory(
    memory: Path, unreadable: Callable[[Path, OSError], None] | None = None
) -> Iterator[Path]:
    """Every REGULAR file under the memory folder ``memory`` that may ship, in
    walk order. THE memory walk: the payload's (``remote_mux._memory_files``)
    and the recipe's (``_memory_state``) are this one, so the recipe can only
    ever name what the payload walks. A link is never followed -- not a file
    link, not a folder link, and not ``memory`` itself being one (nothing is
    walked): the folder is Claude's, and a link in it can name ``~/.ssh``.

    "A link" is decided by ``realpath``, not ``is_symlink``: a Windows
    junction -- which any standard user can make -- is not a symlink to
    pathlib, and ``os.walk(followlinks=False)`` descends into one (a junction
    back to ``memory`` would keep it from ever returning). A subfolder is kept
    only when resolving it changes nothing but its parent's own resolution:
    then it is no link and, folder by folder, lies inside ``memory``'s
    realpath. Every file must resolve inside the resolved folder too.

    What is skipped is logged, never raised: a bring-up never fails because
    of memory. What cannot be READ -- a folder that cannot be listed, a file
    that cannot be stat-ed -- is also handed to ``unreadable``, with its
    error."""
    log = get_logger("nodes")
    if _memory_is_link(memory):
        log.warning("memory folder %s is a link; no memory shipped", memory)
        return
    real_mem = Path(os.path.realpath(memory))

    def cannot_list(exc: OSError) -> None:
        # os.walk's default is to skip a folder it cannot list in silence.
        where = Path(exc.filename) if exc.filename else memory
        log.warning("memory folder %s cannot be read; skipped: %s", where, exc)
        if unreadable is not None:
            unreadable(where, exc)

    for dirpath, dirnames, filenames in os.walk(memory, onerror=cannot_list):
        base = Path(dirpath)
        real_base = Path(os.path.realpath(base))
        kept: list[str] = []
        for name in dirnames:
            if Path(os.path.realpath(base / name)) == real_base / name:
                kept.append(name)
            else:
                log.warning("memory link %s skipped", base / name)
        dirnames[:] = kept  # os.walk descends only into what is left
        for name in filenames:
            path = base / name
            try:
                regular = not path.is_symlink() and path_is_file(path)
            except OSError as exc:
                # Named, not taken for "not a file" (Python 3.14's is_file).
                log.warning("memory file %s cannot be read; skipped: %s", path, exc)
                if unreadable is not None:
                    unreadable(path, exc)
                continue
            if not regular:
                log.warning("memory entry %s is not a regular file; skipped", path)
                continue
            if not Path(os.path.realpath(path)).is_relative_to(real_mem):
                log.warning("memory entry %s resolves outside memory; skipped", path)
                continue
            yield path


def _memory_state(memory: Path) -> tuple[bool, tuple[str, ...]]:
    """Whether the memory folder ``memory`` ships, and one warning per part of
    it that cannot be read. Never raises: a bring-up never fails because of
    memory, and nor does an unreadable folder pass for none -- each is named,
    class only, with the path and the full error in nodes.log. The walk IS
    the payload's (``walk_memory``), so nothing the payload never walks --
    behind a link, or ``memory`` being one -- is ever named; run here, its
    warnings reach the screen with the recipe's. Each file it yields is
    also opened the payload's way (``READ_FLAGS``) and closed at once:
    stat-able is not readable -- a Windows deny-read ACL leaves the stat
    working -- and the payload's own read failure is logged, not shown."""

    def none_shipped(exc: OSError) -> tuple[bool, tuple[str, ...]]:
        return False, (
            f"memory: cannot be read ({type(exc).__name__}); no memory shipped",
        )

    log = get_logger("nodes")
    try:
        if not path_is_dir(memory):
            return False, ()
    except OSError as exc:
        log.warning("memory folder %s cannot be read; skipped: %s", memory, exc)
        return none_shipped(exc)
    unread: list[tuple[Path, OSError]] = []
    for path in walk_memory(memory, lambda where, exc: unread.append((where, exc))):
        try:
            os.close(os.open(path, READ_FLAGS))
        except OSError as exc:
            log.warning("memory file %s cannot be read; skipped: %s", path, exc)
            unread.append((path, exc))
    warned: list[str] = []
    for where, exc in unread:
        if where == memory:
            return none_shipped(exc)
        # walk_memory names every folder by joining onto ``memory``.
        rel = (
            where.relative_to(memory).as_posix()
            if where.is_relative_to(memory)
            else where.name
        )
        warned.append(f"memory: {rel} cannot be read ({type(exc).__name__}); skipped")
    return True, tuple(warned)


def recipe_for(
    proj: ProjectConfig,
    node: Node,
    states: Sequence[LocalGitState],
    *,
    home: Path,
    project_dir: Path,
) -> Recipe:
    """Everything a bring-up of ``proj`` on ``node`` needs (spec §7c).

    ``project_dir`` is the resolved LOCAL project directory (a config path may
    be baseDir-relative, so the caller resolves it). The node mirrors its NAME,
    not its path: a repo project lands at ``<root>/<name>``, a workspace's
    child repos at ``<root>/<name>/<child>``. Remote paths keep the root's
    ``~`` unexpanded -- the node's shell owns that expansion, and bring_up.sh
    reports the absolute paths back. The sid is ``psmux.session_name`` of the
    same label every local session uses, so a node session and its window
    share one name. Repo placement is judged on RESOLVED paths, like
    ``push_set``: a project configured as a junction/symlink to its repo is
    still that repo; a path that will not resolve is a NodeConfigError."""
    project = project_name(proj)
    remote_root = remote_root_for(node, project_dir)
    root = _resolved(project_dir)
    repos: list[RepoSpec] = []
    repo_warnings: list[str] = []
    seen: set[Path] = set()
    for state in states:
        repo = _resolved(state.path)
        if repo in seen:
            continue
        seen.add(repo)
        if repo == root:
            remote_dir = remote_root
        elif repo.parent == root:
            remote_dir = f"{remote_root}/{state.path.name}"
        elif root.is_relative_to(repo):
            # A monorepo subdirectory: push_set is safe for it, but a node
            # clones whole repos -- the project cannot be placed on its own.
            raise NodeConfigError(
                f"{state.path}: the project is inside a larger repo; a node "
                "project is one repo, or a folder of repos"
            )
        else:
            raise NodeConfigError(
                f"{state.path} is neither the project nor a direct child of it; "
                "a node project is one repo, or a folder of repos"
            )
        url, stripped = _without_credentials(state.url)
        if stripped:
            repo_warnings.append(
                f"repo {remote_dir}: origin URL carried credentials; stripped "
                "-- the node authenticates with its own gh token"
            )
        repos.append(RepoSpec(url=url, branch=state.branch, remote_dir=remote_dir))
    if not repos:
        raise NodeConfigError(
            f"{project_dir}: has no git repo; a node project is one repo, "
            "or a folder of repos"
        )
    found, push_warned = _push(
        project_dir, states, home=home, extras=tuple(proj.push or ())
    )
    push_files = tuple(
        sorted((_under_root(p, root, project_dir) for p in found), key=str)
    )
    memory = (
        home / ".claude" / "projects" / encoded_project_dir(str(project_dir)) / "memory"
    )
    has_memory, memory_warned = _memory_state(memory)
    return Recipe(
        project=project,
        sid=session_name(project),
        repos=tuple(repos),
        push_files=push_files,
        memory_dir=memory if has_memory else None,
        remote_root=remote_root,
        warnings=(*repo_warnings, *push_warned, *memory_warned),
        local_root=root,
    )


# What a chat folder never ships: dependency trees, build output and caches a
# node rebuilds, and git's own store (a repo travels as a clone, never a copy).
CHAT_SKIP_DIRS = frozenset(
    {
        ".git",
        ".next",
        ".turbo",
        ".cache",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        "graphify-out",
    }
)
CHAT_FILE_MAX_BYTES = 16 * 1024 * 1024
CHAT_TOTAL_MAX_BYTES = 40 * 1024 * 1024
_CHAT_SECRET_SUFFIXES = (".cred", ".credentials.json", ".pem", ".key")


# Windows reparse tags that make a directory a LINK to somewhere else: a
# symlink and a junction (mount point). ``os.path.islink`` is False for a
# junction, and ``os.path.isjunction`` is 3.12+. Other reparse points (a
# cloud-drive folder is one) are ordinary folders and are walked.
_LINK_REPARSE_TAGS = frozenset({0xA000000C, 0xA0000003})


def _is_dir_link(path: str) -> bool:
    """True when ``path`` is a symlink or a Windows junction -- a folder whose
    files live outside the tree being walked. Unreadable counts as a link:
    what cannot be examined is not descended."""
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def chat_folder_files(project_dir: Path) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """The files of a folder that is NOT a git repo, for ``magent move``: every
    regular file under it except ``CHAT_SKIP_DIRS`` (dependency and tool
    folders, left out without a word), linked folders (symlinks and Windows
    junctions, never descended), credential-shaped names, a file over
    ``CHAT_FILE_MAX_BYTES`` and whatever would take the whole past
    ``CHAT_TOTAL_MAX_BYTES``. Linked folders, credential files and files left
    out for size are each one warning with a count. Paths are under the
    RESOLVED folder, sorted. Raises OSError when the folder cannot be walked."""
    root = _resolved(project_dir)
    found: list[Path] = []
    big = secret = over = linked = 0
    total = 0

    def _raise(err: OSError) -> None:
        raise err

    for here, dirs, names in os.walk(root, onerror=_raise):
        keep: list[str] = []
        for d in sorted(dirs):
            if d in CHAT_SKIP_DIRS:
                continue
            if _is_dir_link(os.path.join(here, d)):
                linked += 1
                continue
            keep.append(d)
        dirs[:] = keep
        for name in sorted(names):
            path = Path(here) / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if name.lower().endswith(_CHAT_SECRET_SUFFIXES):
                secret += 1
            elif info.st_size > CHAT_FILE_MAX_BYTES:
                big += 1
            elif total + info.st_size > CHAT_TOTAL_MAX_BYTES:
                over += 1
            else:
                total += info.st_size
                found.append(path)
    warnings = [
        text
        for count, text in (
            (big, f"file(s) over {CHAT_FILE_MAX_BYTES // 2**20} MB not copied"),
            (secret, "credential file(s) (.cred, .key, .pem) not copied"),
            (linked, "linked folder(s) (symlink or junction) not followed"),
            (
                over,
                f"file(s) past the {CHAT_TOTAL_MAX_BYTES // 2**20} MB total not copied",
            ),
        )
        if count
        for text in (f"{count} {text}",)
    ]
    return tuple(sorted(found, key=str)), tuple(warnings)


def chat_recipe(
    proj: ProjectConfig,
    node: Node,
    *,
    home: Path,
    project_dir: Path | None,
    files: Sequence[Path] = (),
) -> Recipe:
    """The recipe of a project with NO git repo -- a chat: a folder of notes,
    or a conversation whose folder is not on this PC at all. Nothing is cloned;
    the node folder is ``<root>/<folder name>`` (the project's name when there
    is no folder) and ``files`` -- ``chat_folder_files``, passed by ``magent
    move`` only -- land in it. A plain bring-up passes none, so files the chat
    wrote on the node are never overwritten from here. Raises NodeConfigError
    for a name that cannot be a node folder."""
    project = project_name(proj)
    sid = session_name(project)
    remote_root = remote_root_for(node, project_dir or Path(sid))
    memory_dir: Path | None = None
    warned: tuple[str, ...] = ()
    root: Path | None = None
    if project_dir is not None:
        root = _resolved(project_dir)
        memory = (
            home
            / ".claude"
            / "projects"
            / encoded_project_dir(str(project_dir))
            / "memory"
        )
        has_memory, warned = _memory_state(memory)
        memory_dir = memory if has_memory else None
    return Recipe(
        project=project,
        sid=sid,
        repos=(),
        push_files=tuple(files),
        memory_dir=memory_dir,
        remote_root=remote_root,
        warnings=warned,
        local_root=root,
    )


# A node session's state as this PC knows it: from the sync daemon's last
# pull, never from a live ssh call (status must stay fast and offline-safe).
NODE_SESSION_STATES = ("live", "stale", "dead")


def node_session_state(
    sid: str, snap: NodeSessions | None, *, pull_interval_s: float, now: float
) -> str:
    """``live`` if the last fresh pull listed ``sid``, ``dead`` if it did
    not, ``stale`` when there is no fresh pull -- an unreachable node says
    nothing about its sessions, so it never reads dead (spec §7)."""
    if snap is None or sessions_stale(snap, pull_interval_s=pull_interval_s, now=now):
        return "stale"
    return "live" if sid in snap.sessions else "dead"


# G-MERGE: on_unreadable hands status the map's error for "node sync paused" (round-2 ruling 3); keep it at the K/F merges
def session_rows(
    config: MagentConfig,
    *,
    now: float,
    on_unreadable: Callable[[OSError | ValueError], None] | None = None,
) -> list[dict[str, object]]:
    """One row per node project, config order: ``name``, ``session``,
    ``node`` (the nick; None for an ``auto`` project not yet placed, or whose
    placement cannot be read) and ``state`` (``NODE_SESSION_STATES``). An
    unplaced project is ``dead``.
    The map's recorded sid wins over the derived one: it is the id the
    session was started under.

    The map is read STRICTLY: the tolerant reader's ``{}`` for a torn, busy or
    non-object map would read as "nothing was ever placed" and turn a live
    session dead. A map this PC cannot read says nothing about any row -- the
    node AND the sid come from it -- so every row reads ``stale``, the same
    law as an unreachable node, and the reason goes to nodes.log.
    ``on_unreadable``, when given, is handed that error too: ``status``
    names a paused node sync with it."""
    try:
        entries: dict[str, NodeMapEntry] | None = load_node_map_strict()
    except (OSError, ValueError) as exc:
        get_logger("nodes").warning(
            "node map unreadable; every node session reads stale: %s", exc
        )
        if on_unreadable is not None:
            on_unreadable(exc)
        entries = None
    interval = config.settings.node_sync.pull_interval_s
    rows: list[dict[str, object]] = []
    for proj in node_projects(config):
        name = project_name(proj)
        pinned = None if proj.node == NODE_AUTO else proj.node
        if entries is None:
            nick, sid, state = pinned, node_sid(proj), "stale"
        else:
            entry = entries.get(name)
            nick = entry.nick if entry else pinned
            sid = entry.sid if entry and entry.sid else node_sid(proj)
            state = (
                "dead"
                if nick is None
                else node_session_state(
                    sid, read_sessions(nick), pull_interval_s=interval, now=now
                )
            )
        rows.append({"name": name, "session": sid, "node": nick, "state": state})
    return rows


# --- placement for "node": "auto" (spec §11) -----------------------------------

# The auto sentinel is config.NODE_AUTO (B, DECISION-10/22); nodes has no copy.
# "cloud" is never a candidate: config refuses a pool entry named "cloud", so
# `place`, which only walks settings.nodes, cannot reach it.
PLACEMENT_WINDOW_S = 30 * 60
MIN_WINDOW_SAMPLES = 5
SPIKE_WEIGHT = 0.5
SPIKE_RATIO = 1.5
MEM_WEIGHT = 0.5
MEM_FLOOR = 0.15
# DECISION-11: under 10 % free (newest sample) a node is not eligible at all
# while any other node is above it -- the soft MEM term alone is at most 0.075.
MEM_HARD_FLOOR = 0.10
SESSION_WEIGHT = 0.05


@dataclass(frozen=True)
class NodeScore:
    """One node's §11 score and the terms it is made of (``node plan`` prints
    every one of them). ``live`` marks a score taken from a live sample;
    ``below_floor`` a node under ``MEM_HARD_FLOOR`` free memory; ``no_token``
    a node whose newest sample says it has no Claude subscription token."""

    nick: str
    samples: int
    p75: float
    spike: float
    mem: float
    my_sessions: int
    score: float
    live: bool = False
    below_floor: bool = False
    no_token: bool = False


def _finite(value: object) -> float:
    """``value`` as a float. Three refusals:

    - TypeError for a non-number. A bool and a numeric string both count:
      json's ``true`` is a Python bool (an int subclass), and ``sample.sh``
      prints bare numbers, so ``"1.5"`` is not a reading. The isinstance
      guard is also what narrows ``object`` for ty.
    - ValueError for NaN or an infinity: json accepts them, the snapshot
      writer does not.
    - OverflowError for an int too large for a float (json has no bound on
      an integer's digits)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"not a number: {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite reading: {number}")
    return number


def _integral(value: object) -> int:
    """``value`` as an int, as strict as ``_finite``: TypeError for a
    non-number (a bool and a str included), ValueError for a float that is
    not finite or not whole (``16.9``), OverflowError for an int too large
    for a float. A whole float (``16.0``) is taken.

    The overflow bound is the scorer's: every count ends up in float
    arithmetic (load per core, the free-memory fraction), so a count json
    parsed as a 401-digit int is refused HERE, where every caller already
    catches OverflowError, rather than crashing ``score_node`` later."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"not a number: {value!r}")
    if isinstance(value, int):
        float(value)  # OverflowError past a float's range; the value stays exact
        return value
    if not math.isfinite(value) or not value.is_integer():
        raise ValueError(f"not a whole reading: {value}")
    return int(value)


def _load_sample(raw: object) -> LoadSample:
    """``magent_sample``'s JSON object as a LoadSample -- the ONE parse, shared
    by ``remote_mux.sample()``, ``remote_mux.parse_pull`` and
    ``read_load_history``. KeyError, TypeError, ValueError or OverflowError
    when it is not one: a JSON list or string is a TypeError, and every field
    goes through ``_finite``/``_integral``, whose refusals (non-number, bool,
    string, NaN, infinity, fractional count, an integer too large for a
    float) are those exceptions.

    ``claude_auth`` is the one lenient field: anything but a JSON bool --
    absent included, which every older node script and load.jsonl row is --
    reads as None (unknown), never as a refusal of the whole reading."""
    if not isinstance(raw, dict):
        raise TypeError(f"expected an object, got {type(raw).__name__}")
    ready = raw.get("claude_auth")
    return LoadSample(
        ts=_finite(raw["ts"]),
        nproc=_integral(raw["nproc"]),
        load1=_finite(raw["load1"]),
        load5=_finite(raw["load5"]),
        load15=_finite(raw["load15"]),
        mem_total_mb=_integral(raw["mem_total_mb"]),
        mem_avail_mb=_integral(raw["mem_avail_mb"]),
        my_sessions=_integral(raw["my_sessions"]),
        claude_auth=ready if isinstance(ready, bool) else None,
    )


def parse_load_lines(lines: Iterable[str]) -> list[LoadSample]:
    """LoadSamples out of ``load.jsonl`` lines, through the one strict parse.
    A line it refuses is skipped, never fatal: the daemon appends while a
    reader reads, so a torn last line is normal, and one bad reading must not
    take the whole placement pass down with it."""
    samples: list[LoadSample] = []
    for line in lines:
        # Nested past the bound is no sample, skipped before json walks it --
        # node_sync's reader of the same file (``_row_ts``) skips it too.
        if nests_too_deep(line):
            continue
        try:
            samples.append(_load_sample(json.loads(line)))
        # RecursionError: json.loads' answer to deep nesting, which is not a
        # ValueError -- a corrupt line like any other.
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            continue
    return samples


def read_load_history(nick: str, *, nodes_dir: Path | None = None) -> list[LoadSample]:
    """Every sample the daemon kept for ``nick`` (``<nick>/load.jsonl``), or
    [] when it never sampled that node -- the file does not exist. A file
    that is there and cannot be read (any other OSError, or bytes that are
    not UTF-8: UnicodeDecodeError, a ValueError) raises: that is unknown,
    not "never sampled"."""
    path = load_path(nick, nodes_dir=nodes_dir)  # E's (DECISION-19): one layout owner
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return parse_load_lines(text.splitlines())


def in_window(samples: Iterable[LoadSample], *, now: float) -> list[LoadSample]:
    """The samples placement may use: the last ``PLACEMENT_WINDOW_S``. No
    upper bound: every ts is stamped on THIS PC's clock (node_sync), so a
    sample past ``now`` is only ever a few seconds ahead of the caller's own
    reading of the clock (tests seed at ``time.time() + 30`` for that
    reason), never a node's clock drifting."""
    start = now - PLACEMENT_WINDOW_S
    return [s for s in samples if s.ts >= start]


def _p75(values: Sequence[float]) -> float:
    """75th percentile, linear between the closest ranks (what
    ``statistics.quantiles(method="inclusive")`` returns -- written out because
    that needs two points and one live sample is a legitimate window)."""
    ordered = sorted(values)
    pos = 0.75 * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def score_node(
    nick: str,
    window: Sequence[LoadSample],
    *,
    extra_sessions: int = 0,
    live: bool = False,
) -> NodeScore | None:
    """Spec §11 over one node's window; None when there is nothing to score.

    Load is per core (``load1``, spec §11's ``u``), so a 32-core box at load 8
    reads as quiet. Memory, my session count and the Claude token come from
    the NEWEST sample: they are levels, not rates. Only a sample that SAYS
    there is no token marks ``no_token``; unknown (an older node script) is
    not held against a node. Two samples sharing the newest ts resolve to
    the worse one (less free memory, then more of my sessions), so the score
    never depends on the order they were read in. ``extra_sessions`` counts
    projects this same pass already put here.

    A negative reading is clamped to zero -- load per core, the free-memory
    fraction and my session count alike -- so a broken sampler can make a
    node look idle at best, never better than idle, and never win placement
    on an impossible number.
    """
    if not window:
        return None
    usage = [max(0.0, s.load1 / max(s.nproc, 1)) for s in window]
    p75 = _p75(usage)
    spike = SPIKE_WEIGHT * max(0.0, max(usage) - SPIKE_RATIO * p75)
    latest = max(window, key=lambda s: (s.ts, -s.mem_avail_mb, s.my_sessions))
    mem = 0.0
    below_floor = False
    if latest.mem_total_mb > 0:
        free = max(0.0, latest.mem_avail_mb / latest.mem_total_mb)
        mem = MEM_WEIGHT * max(0.0, MEM_FLOOR - free)
        below_floor = free < MEM_HARD_FLOOR
    mine = max(0, latest.my_sessions) + extra_sessions
    return NodeScore(
        nick=nick,
        samples=len(window),
        p75=p75,
        spike=spike,
        mem=mem,
        my_sessions=mine,
        score=p75 + spike + mem + SESSION_WEIGHT * mine,
        live=live,
        below_floor=below_floor,
        no_token=latest.claude_auth is False,
    )


# Why a placement came out the way it did -- a closed vocabulary, printed by
# `magent node plan` and the launch notes.
PLACE_REASONS: dict[str, str] = {
    "kept": "already placed there (node-map.json)",
    "re-placed": "its node left settings.nodes; placed again by load",
    "placed": "lowest load score over the last 30 minutes",
    "no-data": "no node has load samples to score",
    "unknown": f"{MAP_UNREAD}, so where it runs is unknown",
}


@dataclass(frozen=True)
class Placement:
    """Where an ``auto`` project goes, why, and every score behind it.
    ``nick`` is None only for ``no-data`` and ``unknown`` (the map could not
    be read). ``note`` is a line to print."""

    nick: str | None
    reason: str
    scores: tuple[NodeScore, ...] = ()
    note: str | None = None


# Why a scored node was not a candidate -- `magent node plan`'s chosen column.
SKIP_NO_TOKEN = "no token"
SKIP_FLOOR = "floor"


def placement_skips(scores: Sequence[NodeScore]) -> dict[str, str]:
    """Each scored node ``place`` would not pick from, and why: ``SKIP_NO_TOKEN``
    while any node has its Claude subscription token, then ``SKIP_FLOOR``
    under ``MEM_HARD_FLOOR`` while any remaining node is above it. A rule that
    would skip every node skips none -- then the score alone decides. The one
    rule ``place`` and ``node plan`` both read, so the table cannot disagree
    with the choice."""
    ready = [s for s in scores if not s.no_token]
    skips = {s.nick: SKIP_NO_TOKEN for s in scores if ready and s.no_token}
    pool = ready or list(scores)
    if any(not s.below_floor for s in pool):
        skips.update({s.nick: SKIP_FLOOR for s in pool if s.below_floor})
    return skips


def place(
    config: MagentConfig,
    samples: Mapping[str, Sequence[LoadSample]],
    *,
    now: float,
    map_entry: str | None,
    placed: Mapping[str, int] | None = None,
    live: frozenset[str] = frozenset(),
) -> Placement:
    """Spec §11: the lowest score over the last 30 minutes wins; ties go to
    the node listed first in ``settings.nodes``. A node whose newest sample
    says it has no Claude subscription token is not a candidate while any
    scored node has one -- a session there would stop at Claude's login --
    and when none has one the placement says so, naming ``magent node setup``.
    Then a node under ``MEM_HARD_FLOOR`` free memory is not a candidate while
    any other is above it; when all are below, the score alone decides
    (``placement_skips``).

    Pure: it never talks to a node (``placement_samples`` owns the one live
    reading a sparse node gets). ``map_entry`` is the nick node-map.json already
    holds for the project -- it wins while that nick is still configured.
    ``placed`` counts projects this same pass already put on a node, so a batch
    spreads instead of piling onto one box before its next sample. ``live``
    names the nodes whose only sample is a live one.
    """
    nicks = list(config.settings.nodes)
    extra = placed or {}
    scored = tuple(
        score
        for nick in nicks
        if (
            score := score_node(
                nick,
                in_window(samples.get(nick, ()), now=now),
                extra_sessions=extra.get(nick, 0),
                live=nick in live,
            )
        )
        is not None
    )
    if map_entry is not None and map_entry in config.settings.nodes:
        return Placement(map_entry, "kept", scored)
    vanished = (
        f"{map_entry!r} is no longer in settings.nodes"
        if map_entry is not None
        else None
    )
    if not scored:
        return Placement(None, "no-data", scored, vanished)
    order = {nick: index for index, nick in enumerate(nicks)}
    skips = placement_skips(scored)
    candidates = [s for s in scored if s.nick not in skips]
    # round(..., 9): scores equal up to float noise from summing the terms tie
    # exactly, so config order decides, not the last bit.
    best = min(candidates, key=lambda s: (round(s.score, 9), order[s.nick]))
    notes = [] if vanished is None else [f"{vanished}; re-placed on {best.nick!r}"]
    if best.no_token:
        # Only reachable when no scored node has a token: place as before, but
        # say what the session will meet and the one command that fixes it.
        notes.append(
            f"@{best.nick} has no Claude subscription token (no node has one)"
            f" -- run: magent node setup {best.nick}"
        )
    return Placement(
        best.nick,
        "placed" if vanished is None else "re-placed",
        scored,
        "; ".join(notes) or None,
    )


def placement_samples(
    config: MagentConfig,
    *,
    now: float,
    live_sample: Callable[[str], LoadSample | None] | None,
    nodes_dir: Path | None = None,
    on_unreadable: Callable[[str, OSError | ValueError], None] | None = None,
) -> tuple[dict[str, list[LoadSample]], frozenset[str]]:
    """Each configured node's window, ready for ``place``, plus which nodes
    were read live.

    Spec §11's sparse rule: a node with fewer than ``MIN_WINDOW_SAMPLES`` in
    the window gets exactly ONE live reading, and that reading is its only
    sample -- three quiet samples from before someone started a build must not
    win. ``live_sample`` is the caller's seam to ``remote_mux.sample`` (this
    module never talks to a node); None -- a dry run -- scores a thin node on
    what it has. A failed live reading leaves the node unscored.

    The sparse nodes are probed at once, one thread each, so a pool where
    every node is thin (a fresh install, the sync daemon off) costs one probe
    timeout before launch, not one per node. ``live_sample`` signals an
    unreachable node by returning None, which leaves that node unscored; it
    must not raise for that. Anything it does raise propagates (the caller's
    wrapper is where a transport error becomes None). The live reading is
    deliberately NOT appended to ``load.jsonl``: the sync daemon owns sampling
    and that file has one writer, so a second placement pass inside the
    window probes the node again.

    A history that cannot be read is an empty window, so the sparse rule
    applies to it; it is logged in full to nodes.log and handed to
    ``on_unreadable`` so the caller can SAY so -- unknown, never read as
    "the daemon never sampled this node".
    """
    windows: dict[str, list[LoadSample]] = {}
    for nick in config.settings.nodes:
        try:
            history = read_load_history(nick, nodes_dir=nodes_dir)
        except (OSError, ValueError) as exc:
            get_logger("nodes").warning(
                "load history for node %s is unreadable: %s", nick, exc
            )
            if on_unreadable is not None:
                on_unreadable(nick, exc)
            history = []
        windows[nick] = in_window(history, now=now)
    sparse = [nick for nick, w in windows.items() if len(w) < MIN_WINDOW_SAMPLES]
    readings: dict[str, LoadSample | None] = {}
    if live_sample is not None and sparse:
        with ThreadPoolExecutor(max_workers=len(sparse)) as executor:
            readings = dict(zip(sparse, executor.map(live_sample, sparse), strict=True))
    samples: dict[str, list[LoadSample]] = {}
    sampled: set[str] = set()
    for nick, window in windows.items():
        if nick not in readings:
            samples[nick] = window
            continue
        reading = readings[nick]
        if reading is None:
            samples[nick] = []
            continue
        samples[nick] = [replace(reading, ts=now)]
        sampled.add(nick)
    return samples, frozenset(sampled)


# --- resume (spec §12) ----------------------------------------------------------

# A top-level conversation's file is named by its session id (a UUID); the
# subagent logs beside it are ``agent-<hex>.jsonl`` and are not resumable.
# Always ``fullmatch``: the id lands on a ``claude --resume`` line, and ``$``
# (or ``match``) would let a trailing newline -- an Enter -- ride along.
_SESSION_STEM = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def latest_transcript_id(
    nick: str, sid: str, *, nodes_dir: Path | None = None
) -> str | None:
    """The newest pulled conversation's id, or None when nothing was pulled:
    no folder, or none of its files is a conversation.

    A folder that is there but cannot be listed (no access, a file where the
    folder should be) RAISES its ``OSError``: that is unknown, never "nothing
    was pulled" (inv-unknown) -- recall would start the session fresh on it
    and leave the conversation behind.

    The file stem IS the session id (verified: every record's ``sessionId``
    equals it). "Newest" means most recently active ON THE NODE: tar keeps the
    node's mtimes, so the pulled file carries them. A member stored without a
    usable mtime gets the local pull time instead and can win -- rare, and
    still a valid id. A tie breaks by name, so the answer never depends on
    directory order.

    Only a regular file whose stem is a whole UUID counts. Each candidate is
    stat'ed on its own: one file vanishing mid-pull is skipped, it does not
    blank the answer for the whole folder.
    """
    folder = transcripts_dir(nick, sid, nodes_dir=nodes_dir)
    try:
        # iterdir, not glob: glob answers an unreadable folder with nothing.
        paths = [path for path in folder.iterdir() if path.suffix == ".jsonl"]
    except FileNotFoundError:
        return None
    candidates: list[tuple[float, str, str]] = []
    for path in paths:
        if _SESSION_STEM.fullmatch(path.stem) is None:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            candidates.append((info.st_mtime, path.name, path.stem))
    newest = max(candidates, default=None)
    return None if newest is None else newest[2]


# --- what a node's repos looked like (spec §12 step 2) --------------------------


@dataclass(frozen=True)
class RepoStatus:
    """One repo on a node at last contact. ``head == ""`` means no repo was
    found there; ``dirty``/``unpushed`` None means unknown."""

    remote_dir: str
    head: str
    branch: str
    dirty: bool | None
    unpushed: int | None


@dataclass(frozen=True)
class RepoRecord:
    """The last known state of a node session's repos, and where it came from
    (``bring-up`` or ``recall``) -- so a recall from a node that no longer
    answers can still say which commit the work was at."""

    ts: float
    source: str
    repos: tuple[RepoStatus, ...]


# repo_status.sh's stdout is the node's words, so it is bounded here: a session
# root is one repo or a workspace of a handful, and no field needs more than a
# path's length. A line past either bound is dropped, never truncated.
REPO_STATUS_MAX_LINES = 256
REPO_STATUS_MAX_FIELD = 4096
# An unpushed count wider than this is not a count git produced for a repo.
_COUNT_MAX_DIGITS = 9
# C0, DEL and C1: nothing a node reports may drive the terminal it is shown on.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _count(text: str) -> int | None:
    # str.isdigit() is true for U+00B2 SUPERSCRIPT TWO (which int() refuses)
    # and for full-width digits, and int() of thousands of digits is slow and
    # raises on 3.11+: every one of those reads as unknown.
    if text.isascii() and text.isdigit() and len(text) <= _COUNT_MAX_DIGITS:
        return int(text)
    return None


def parse_repo_status(text: str) -> list[RepoStatus]:
    """``repo_status.sh``'s lines. A line that is not five tab-separated
    fields, or has a field longer than ``REPO_STATUS_MAX_FIELD``, is not a
    status line and is dropped; at most ``REPO_STATUS_MAX_LINES`` lines are
    read. Control characters are stripped from every field. A ``dirty`` token
    other than ``true``/``false`` (``unknown``, ``missing``) and a count that
    is not a small ASCII number both mean unknown (None)."""
    out: list[RepoStatus] = []
    for line in text.split("\n")[:REPO_STATUS_MAX_LINES]:
        fields = line.split("\t")
        if len(fields) != 5 or any(len(f) > REPO_STATUS_MAX_FIELD for f in fields):
            continue
        remote_dir, head, branch, dirty, unpushed = (
            _CONTROL_CHARS.sub("", f) for f in fields
        )
        state = {"true": True, "false": False}.get(dirty)
        out.append(RepoStatus(remote_dir, head, branch, state, _count(unpushed)))
    return out


def repo_record_path(nick: str, sid: str, *, nodes_dir: Path | None = None) -> Path:
    """``<nick>/<sid>/repos.json``. An unsafe ``sid`` raises NodeConfigError
    here rather than trusting every caller to have run ``pullable_sid``: the
    sid comes from the node map, and ``../../x`` must never name a file
    outside the node's own directory."""
    if not pullable_sid(sid):
        raise NodeConfigError(f"not a safe session id for a repo record: {sid!r}")
    return node_dir(nick, nodes_dir=nodes_dir) / sid / "repos.json"  # E's layout owner


def write_repo_record(
    nick: str, sid: str, record: RepoRecord, *, nodes_dir: Path | None = None
) -> bool:
    """Replace ``<nick>/<sid>/repos.json`` through ``write_json_atomic`` (a
    unique temp file, one replace, no temp left behind). False, with a log
    line, when nothing was written: an OSError, a non-finite ``ts``
    (ValueError, since NaN is not JSON), or an unsafe ``sid``
    (NodeConfigError, also a ValueError). A failed write keeps the old
    record."""
    body = {
        "ts": record.ts,
        "source": record.source,
        "repos": [dataclasses.asdict(r) for r in record.repos],
    }
    try:
        write_json_atomic(repo_record_path(nick, sid, nodes_dir=nodes_dir), body)
    except (OSError, ValueError):
        get_logger("nodes").warning(
            "could not write the repo record for %s/%r", nick, sid, exc_info=True
        )
        return False
    return True


def _repo_status(row: object) -> RepoStatus | None:
    if not isinstance(row, dict):
        return None
    remote_dir, head, branch = row.get("remote_dir"), row.get("head"), row.get("branch")
    if not (
        isinstance(remote_dir, str)
        and isinstance(head, str)
        and isinstance(branch, str)
    ):
        return None
    dirty, unpushed = row.get("dirty"), row.get("unpushed")
    return RepoStatus(
        remote_dir=remote_dir,
        head=head,
        branch=branch,
        dirty=dirty if isinstance(dirty, bool) else None,
        unpushed=unpushed
        if isinstance(unpushed, int) and not isinstance(unpushed, bool)
        else None,
    )


def read_repo_record(
    nick: str, sid: str, *, nodes_dir: Path | None = None
) -> RepoRecord | None:
    """The stored record, or an error -- never a guess. None means exactly
    one thing: there is no record file. A file that cannot be read raises
    its OSError; one that is torn or not UTF-8, is not a record -- not an
    object, a ``ts`` that is not a finite number (the node map's rule,
    ``_epoch``), a bad ``source`` or ``repos`` -- or an unsafe ``sid``
    (NodeConfigError) raises a ValueError, and so does a file nested deeper
    than ``MAX_JSON_DEPTH``, refused by ``nests_too_deep`` before
    ``json.loads`` walks it, with a ``RecursionError`` out of the parse as the
    backstop (``_load_node_map``'s rule). Unknown is never read as "no record
    was ever written". A malformed row is dropped on its own."""
    path = repo_record_path(nick, sid, nodes_dir=nodes_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    # Refused before json parses it, the same on every stack: the ValueError
    # every caller already catches for a bad file.
    if nests_too_deep(text):
        raise ValueError(f"{path}: {TOO_DEEP}")
    try:
        body = json.loads(text)
    except json.JSONDecodeError as exc:
        # Name the file, as the non-object branch does.
        raise ValueError(f"{path}: {exc}") from exc
    except RecursionError as e:
        # The backstop for any nesting the scan did not refuse.
        raise ValueError(f"{path}: {TOO_DEEP}") from e
    if not isinstance(body, dict):
        raise ValueError(f"{path}: not a JSON object")  # noqa: TRY004  # reason: corrupt DATA, the same family as a torn file's JSONDecodeError; callers catch one type for every bad file
    ts, source, rows = _epoch(body.get("ts")), body.get("source"), body.get("repos")
    if ts is None or not isinstance(source, str) or not isinstance(rows, list):
        raise ValueError(f"{path}: not a repo record")
    repos = tuple(s for s in (_repo_status(r) for r in rows) if s is not None)
    return RepoRecord(ts=ts, source=source, repos=repos)


# --- the cloud backend (spec §18) ------------------------------------------

# A GitHub remote, by HOST: https/ssh/git URLs (with an optional user and port)
# and scp-style `git@github.com:owner/repo`. The host must END at `/` (or a
# port), so `github.com.evil.example` and `gitlab.com/github.com-x` fail.
# `ssh.github.com` (GitHub's ssh-over-443 host, which a firewalled network
# needs) is GitHub too, but it only serves ssh, so only the two ssh forms
# accept it.
_GITHUB_REMOTE = re.compile(
    r"^(?:(?:https?|git)://(?:[^@/\s]+@)?github\.com(?::\d+)?/"
    r"|ssh://(?:[^@/\s]+@)?(?:ssh\.)?github\.com(?::\d+)?/"
    r"|(?:[^@/\s]+@)?(?:ssh\.)?github\.com:)",
    re.IGNORECASE,
)


def cloud_git_refusal(state: LocalGitState) -> str | None:
    """Why ``claude --cloud`` must not start from this checkout, or None.

    The VM clones the GitHub remote at the checkout's branch and the work
    comes home by push + teleport (spec §18.3), so anything the clone would
    not contain, or could not push back to, is refused here. The structural
    checks (no origin, a detached HEAD, no commits) are ``refusal_for``'s
    (worded for the cloud session); the dirty and unpushed checks are re-worded for the
    cloud, because ``refusal_for`` would offer ``--allow-dirty``, which a
    cloud create never accepts."""
    structural = refusal_for(state, allow_dirty=True, cloud=True)
    if structural is not None:
        return structural
    # The same `{path}: ` lead as the structural refusals above: a create over
    # several projects prints one refusal each, and each must say whose.
    where = state.path
    if _GITHUB_REMOTE.match(state.url.strip()) is None:
        return (
            f"{where}: its remote is not on GitHub: a cloud session clones from "
            "and pushes back to GitHub only"
        )
    branch = state.branch
    if state.dirty:
        return (
            f"{where}: {branch} has uncommitted or untracked changes: the cloud "
            f"clones {branch} from GitHub and never receives them, so commit and "
            "push first"
        )
    if state.unpushed:
        return (
            f"{where}: {branch} has unpushed commits: the cloud clones {branch} "
            "from GitHub, so push first"
        )
    return None


# The ONE grammar of a ``NAME=value`` line: optional blanks, an optional
# ``export``, the name, ``=``; group 2 is everything after the ``=``, its
# leading blanks included (an inline comment is blanks followed by ``#``).
# Horizontal whitespace only (`[ \t]`, not `\s`): the only blanks a .env allows
# around a name, and a line it is matched against never holds a newline.
_DOTENV_LINE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$"
)
# An unquoted value ends where blanks followed by ``#`` begin. The lookbehind
# pins a match to the START of a run of blanks: without it ``.sub`` retries from
# every blank of a long run that no ``#`` follows, which is quadratic (60k
# blanks took seconds). The match is otherwise identical.
_DOTENV_COMMENT = re.compile(r"(?<![ \t])[ \t]+#.*$")
# The characters that open a quoted value. Backtick is Node dotenv's multi-line
# form.
_DOTENV_QUOTES = ('"', "'", "`")
# The longest NAME that is printed. A variable name is a word; a run of
# letters longer than this before an ``=`` is a slice of a secret (a base64
# body line that ends in ``=``), and is never shown.
_DOTENV_NAME_MAX = 128
# PEM-style armor. No .env reader joins an unquoted value across lines, but a
# pasted key or certificate is exactly that, and its body lines end in ``=``
# often enough to read as variables: so the lines from an opening to its
# matching close are ONE value, wherever the opening sits.
_ARMOR_OPEN = "-----BEGIN"
_ARMOR_CLOSE = "-----END"
_ARMOR_LABEL = re.compile(r"-----BEGIN ([^-\n]+)-----")


def _dotenv_text(path: Path) -> str:
    """The text of a ``.env`` file, decoded the one way everything that shows
    or hands off its contents reads it. OSError when it cannot be read.

    A UTF-8 BOM would hide the first name from the line-start match (and land
    mid-file in a hand-off), and Windows PowerShell 5.1's ``>`` writes UTF-16
    (a NUL between every character), so both byte-order marks are honoured and
    neither reaches the text. Undecodable bytes become U+FFFD, never an error.
    The DIGEST hashes bytes and never decodes, so it needs none of this."""
    raw = path.read_bytes()
    codec = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return raw.decode(codec, errors="replace")


def _value_extent(first: str, lines: list[str], at: int) -> tuple[int, int, bool]:
    """The length of the raw text between the quotes of a value that opens with
    one, the index of the last line the value occupies, and whether its quote
    closed. ``first`` is the rest of the line ``lines[at]`` from the opening
    quote; when the value runs on, its further lines are TAKEN, so the caller
    never parses them.

    The value is one SHELL WORD, so ``'a''b'`` and ``"a"'b'`` are one value: a
    quote that follows a closing one (directly, or after unquoted text with no
    blank between) opens the next run, and that run may itself run over lines.
    A blank outside the quotes ends the word and what follows it is ignored, so
    the ``# it's`` of a trailing comment opens nothing.

    A run's closing quote is the first one of the SAME type (``"``, ``'`` or a
    backtick) that does not directly follow a backslash. That holds in every
    quote type, and whether or not the backslash is itself escaped (``"x\\\\"``
    does not close): python-dotenv and Node dotenv read ``\\"`` as an escaped
    quote however many backslashes precede it, and do it inside ``'`` too, while
    bash does neither. Where readers disagree the parser takes the rule that
    closes LATER, because the lines it swallows are never printed (under-listing
    is the safe direction; the cost is that ``LOG='C:\\logs\\'`` swallows the
    rest of the file). A newline inside a run counts as one character. An
    unterminated quote swallows every remaining line."""
    length = 0
    chunk = first
    quote = ""
    i = 0
    while True:
        while i < len(chunk):
            char = chunk[i]
            if quote:
                if char == quote:
                    quote = ""
                    i += 1
                    continue
                # A backslash and the quote it escapes are one step (two characters).
                step = 2 if char == "\\" and chunk[i + 1 : i + 2] == quote else 1
                length += step
                i += step
            elif char in _DOTENV_QUOTES:
                quote = char
                i += 1
            elif char in " \t":
                return length, at, True
            else:
                i += 1
        if not quote or at + 1 >= len(lines):
            return length, at, not quote
        at += 1
        length += 1
        chunk = lines[at]
        i = 0


def _armored_extent(first: str, lines: list[str], at: int) -> tuple[int, int, bool]:
    """The length of an armored block (a PEM key or certificate), the index of
    the line it ends on, and whether it closed. ``first`` is the text of
    ``lines[at]`` from its ``-----BEGIN``; the block runs to the first line
    holding the MATCHING ``-----END <label>-----`` (any ``-----END`` when the
    opening names no label), the matching one because a body that quotes
    another block's marker is still one value. An unterminated block swallows
    every remaining line, like an unterminated quote."""
    label = _ARMOR_LABEL.match(first)
    close = f"-----END {label[1]}-----" if label else _ARMOR_CLOSE
    chunk = first
    length = len(first)
    while close not in chunk and at + 1 < len(lines):
        at += 1
        chunk = lines[at]
        length += 1 + len(chunk)
    return length - (len(chunk) - len(chunk.rstrip(" \t"))), at, close in chunk


def _unshown(lines: list[str], first: int, last: int) -> int:
    """How many of ``lines[first..last]`` hold anything: the count behind
    ``(N line(s) not shown)``. A blank line has nothing to hide (and a file's
    final newline leaves an empty last element)."""
    return sum(1 for line in lines[first : last + 1] if line.strip())


def _dotenv_scan(text: str) -> tuple[list[tuple[str, int]], int]:
    """``(entries, withheld)`` for a ``.env`` text: ``(name, value length)`` per
    variable it defines, in file order, and how many lines were NOT accounted
    for -- the ONE parser behind ``dotenv_names`` and ``masked_lines``.

    The names are PRINTED, so this is quote-aware, and under-lists rather than
    over-lists: a line inside a multi-line value (a PEM key's body, in quotes or
    in ``-----BEGIN``/``-----END`` armor, which may also stand on its own lines)
    is a slice of a secret, and never comes back as a name or a length. A name
    is printed only when it is an identifier (``_DOTENV_LINE``), no longer than
    ``_DOTENV_NAME_MAX``, and not followed by a value that starts with ``=``
    (``abc123==`` is a base64 body's last line, not a variable). When in doubt
    the line is WITHHELD: counted here, never shown. Blank lines and comment
    lines are neither. One line model: a line ends at ``\\n`` only
    (``str.splitlines`` also splits on form feeds and U+2028, which no .env
    reader does, and would turn the rest of ``SECRET=abc<U+2028>FOO=bar`` into a
    second variable), minus one trailing ``\\r``.

    Doubt spreads forward. A line that is not blank, not a comment and not an
    assignment (raw base64 is one: a body line has no ``=`` before its end) is
    withheld, and so is an unquoted EMPTY value straight after a withheld line:
    the last line of a base64 body (``AAA=``) reads as a variable with no
    value, and is not one. Every withheld line hands the doubt on; a blank
    line, a comment line or a shown entry ends it, so ``DEBUG=`` after a
    comment is still listed. (An entry whose unquoted value carries a
    ``-----BEGIN`` glued after text, ``A=x-----BEGIN X-----``, is shown but
    does not end it: its body may follow.) A ``-----BEGIN`` ANYWHERE in a line
    that is not an
    assignment (a JSON string with real newlines carries one mid-line) opens an
    armored block too. The lines a value that never closes swallows (an unmatched
    quote or ``-----BEGIN``) are counted as well, so the count line says the
    rest of the file went unread. KNOWN RESIDUAL, deliberately not guarded: a
    two-line unquoted value (``KEY=AAAA`` then ``bbbb=``) shows ``bbbb``, with
    no marker and no doubt before it; a length or case heuristic would hide
    real names.

    A value that opens with ``"``, ``'`` or a backtick (after blanks) runs to
    its close (see ``_value_extent``); one that opens with ``-----BEGIN`` runs
    to its matching end (see ``_armored_extent``); any other value ends at an
    inline comment and trailing blanks. A name defined twice appears twice: a
    caller that keeps one keeps the LAST, which is the value an env-file reader
    ends with. Cost is linear in the text."""
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    entries: list[tuple[str, int]] = []
    withheld = 0
    doubt = False
    at = 0
    while at < len(lines):
        line = lines[at]
        match = _DOTENV_LINE.match(line)
        if match is None:
            stripped = line.lstrip(" \t")
            if not stripped or stripped.startswith("#"):
                doubt = False
            elif _ARMOR_OPEN in stripped:
                opening = stripped[stripped.index(_ARMOR_OPEN) :]
                end = _armored_extent(opening, lines, at)[1]
                withheld += _unshown(lines, at, end)
                at = end
                doubt = True
            else:
                withheld += 1
                doubt = True
            at += 1
            continue
        name, rest = match.groups()
        value = rest.lstrip(" \t")
        first = at
        quoted = value[:1] in _DOTENV_QUOTES
        closed = True
        if quoted:
            length, at, closed = _value_extent(value, lines, at)
        elif value.startswith(_ARMOR_OPEN):
            length, at, closed = _armored_extent(value, lines, at)
        else:
            length = len(_DOTENV_COMMENT.sub("", rest).strip(" \t"))
        if not closed:
            withheld += _unshown(lines, first + 1, at)
        at += 1
        hold = (
            len(name) > _DOTENV_NAME_MAX
            or value.startswith("=")
            or (doubt and not quoted and length == 0)
        )
        if hold:
            withheld += 1
        else:
            entries.append((name, length))
        # An opener glued after unquoted text (`A=x-----BEGIN X-----`) is shown
        # like any value, but no reader joins what follows it and its body may
        # be the very next line.
        doubt = hold or (not quoted and _ARMOR_OPEN in value)
    return entries, withheld


def _dotenv_entries(text: str) -> list[tuple[str, int]]:
    """``(name, value length)`` per variable a ``.env`` text defines, in file
    order (``_dotenv_scan`` without its count of withheld lines)."""
    return _dotenv_scan(text)[0]


def dotenv_names(path: Path) -> tuple[str, ...]:
    """The variable NAMES a ``.env`` file defines, sorted -- never a value, and
    never a slice of one: the names are printed, so a continuation line of a
    multi-line value, an over-long name or a body line's padding is not a name
    (``_dotenv_scan``). That means a malformed file can under-list; an
    unreadable one names nothing."""
    try:
        text = _dotenv_text(path)
    except OSError:
        return ()
    return tuple(sorted({name for name, _ in _dotenv_entries(text)}))


@dataclass(frozen=True)
class CloudPushSet:
    """B's push set, read for a cloud project (spec §18.10-11).

    ``files`` sit inside the project and travel (sealed, or by hand for the
    ``.env*`` ones); ``outside`` files never reach a cloud session. Paths and
    names only: no field ever holds a value."""

    project_dir: Path
    files: tuple[Path, ...]
    outside: tuple[Path, ...]
    names: tuple[str, ...]

    @property
    def env_files(self) -> tuple[Path, ...]:
        return tuple(p for p in self.files if _is_env_file(p.name))

    @property
    def empty(self) -> bool:
        return not self.files and not self.outside

    def rel(self, path: Path) -> str:
        return path.relative_to(self.project_dir).as_posix()


def _spelled_inside(path: Path, project_dir: Path, root: Path) -> Path | None:
    """``path`` spelled under ``project_dir`` when the file is inside the
    project, else None. ``_push`` judges "inside" against the RESOLVED root, so
    a hit git lists under the real path of a project configured as a link (or
    a relative one) is inside, though not lexically; it is re-spelled under
    ``project_dir`` the way ``_under_root`` re-spells one under the root."""
    if path.is_relative_to(project_dir):
        return path
    parent = _try_resolve(path.parent)
    if parent is not None and parent.is_relative_to(root):
        return project_dir / parent.relative_to(root) / path.name
    return None


def cloud_push_set(
    project_dir: Path,
    states: Sequence[LocalGitState],
    *,
    home: Path,
    extras: Sequence[str] = (),
) -> CloudPushSet:
    """Split the push set into what travels and what cannot (spec §18.11)."""
    root = _try_resolve(project_dir) or project_dir
    inside: list[Path] = []
    outside: list[Path] = []
    for path in push_set(project_dir, states, home=home, extras=extras):
        spelled = _spelled_inside(path, project_dir, root)
        if spelled is None:
            outside.append(path)
        else:
            inside.append(spelled)
    inside.sort(key=lambda p: p.relative_to(project_dir).as_posix())
    names: set[str] = set()
    for path in inside:
        if _is_env_file(path.name):
            names.update(dotenv_names(path))
    return CloudPushSet(
        project_dir=project_dir,
        files=tuple(inside),
        outside=tuple(sorted(outside)),
        names=tuple(sorted(names)),
    )


def _cloud_dir() -> Path:
    # ``node_dir`` reads NODES_DIR at CALL time, so a test's monkeypatched
    # NODES_DIR is honoured. "cloud" is a reserved nick, so no pool node can
    # own this directory. Every file kept here is named `cloud-<x>.<ext>`: the
    # dot means it can never be a `<sid>/` dir (psmux.session_name turns "."
    # into "-"), and none of the names is in _RESERVED_NAMES (sessions.json,
    # load.jsonl, pull.json, node-map.json).
    return node_dir(NODE_CLOUD)


def _read_key(path: Path) -> bytes | None:
    """The key at ``path``, or None when it is missing, is not exactly 32
    bytes, or cannot be opened. Opened with ``READ_FLAGS`` (no final-component
    link followed where the OS has O_NOFOLLOW, no blocking on a FIFO)."""
    try:
        fd = os.open(path, READ_FLAGS)
    except OSError:
        return None
    try:
        data = os.read(fd, 33)
    except OSError:
        data = b""
    finally:
        os.close(fd)
    return data if len(data) == 32 else None


def _digest_key() -> bytes:
    """A random per-machine key, so a recorded digest is never a plain --
    and for a short secret, guessable -- hash of the file. Made once, 0600
    (a POSIX mode; on Windows the profile's own ACL is what protects it).

    An intact key is never rewritten: a rewrite would change every recorded
    digest at once. A missing one is made COMPLETE in a ``mkstemp`` sibling and
    hard-linked into place, so a reader never sees a half-written key and two
    first creators cannot both win (the loser's ``link`` fails and it returns
    the winner's key). A short or garbled key is replaced, by a rename, which
    swaps the directory entry and never writes through a link planted at the
    name."""
    path = _cloud_dir() / "cloud-digest.key"
    key = _read_key(path)
    if key is not None:
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = os.urandom(32)
    # mkstemp opens O_BINARY (a key byte of 0x0a must not become CRLF) and 0600.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(fresh)
        # An ACL-bearing home (a hosted CI runner's) can widen the creation
        # mode: chmod explicitly, as the other 0600 writers in this repo do.
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)
        except OSError:
            # Lost the race (FileExistsError), the name holds a broken key, or
            # this filesystem has no hard links.
            return _place_key(tmp, path, fresh)
        return fresh
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


# Serializes the one place a key is put in place by a rename (which clobbers):
# `_place_key`. `persistent_lock`, the waiting never-deleted sidecar, as
# `map_lock` uses it.
CLOUD_KEY_LOCK_NAME = "cloud-digest-key"
CLOUD_KEY_LOCK_WAIT_S = 10.0


def _place_key(tmp: Path, path: Path, fresh: bytes) -> bytes:
    """The key ``path`` ends up holding, when ``os.link`` could not place
    ``tmp`` there. A rename is the only other atomic way to publish a complete
    key (a reader never sees a partial one), but it overwrites, and nothing
    portable renames without clobbering. So the look and the rename happen
    under one lock: the first complete key wins, and a creator that waited
    finds it and returns it instead of replacing it."""
    with persistent_lock(CLOUD_KEY_LOCK_NAME, wait_s=CLOUD_KEY_LOCK_WAIT_S):
        winner = _read_key(path)
        if winner is not None:
            return winner
        _replace_retrying(tmp, path)
    return fresh


def _framed(*fields: bytes) -> bytes:
    """``fields`` each behind its 8-byte length, so where one ends and the next
    begins is never ambiguous: no field's bytes (a path may hold a newline) can
    pose as a boundary."""
    return b"".join(len(f).to_bytes(8, "big") + f for f in fields)


class PushSetUnreadable(OSError):
    """A file the push set names could not be read, so neither a digest of the
    set nor the by-hand hand-off can be made. ``label`` is its project-relative
    path and ``reason`` the OS error's CLASS name: no value, and not the OS's
    own words (they carry the absolute path). Both raise sites suppress the OS
    error (``from None``): chained, its text would put that path back into any
    traceback or error report of this refusal."""

    def __init__(self, label: str, reason: str) -> None:
        super().__init__(f"{label}: cannot be read ({reason})")
        self.label = label
        self.reason = reason


def _text_bytes(text: str) -> bytes:
    # surrogatepass: a path from the OS can hold a lone surrogate (an
    # undecodable POSIX byte, an unpaired Windows UTF-16 unit); every one maps
    # to its own bytes, so the digest is total and still injective.
    return text.encode("utf-8", "surrogatepass")


def _digest_input(ps: CloudPushSet, mode: str) -> bytes:
    """What ``push_set_digest`` authenticates: the ``mode``, then each
    travelling file (sorted by its project-relative path) as its path and the
    SHA-256 of its bytes, then each outside path (sorted); every field framed.
    The sort is HERE, so a hand-built set cannot change the digest by order.
    PushSetUnreadable when a file cannot be read."""
    parts = [_framed(b"mode", _text_bytes(mode))]
    for path in sorted(ps.files, key=ps.rel):
        label = ps.rel(path)
        try:
            body = hashlib.sha256(path.read_bytes()).digest()
        except OSError as exc:
            raise PushSetUnreadable(label, type(exc).__name__) from None
        parts.append(_framed(b"file", _text_bytes(label), body))
    parts.extend(
        _framed(b"outside", _text_bytes(path.as_posix()))
        for path in sorted(ps.outside, key=Path.as_posix)
    )
    return b"".join(parts)


def push_set_digest(ps: CloudPushSet, mode: str) -> str:
    """HMAC-SHA256, under the machine's key, over every travelling file's path
    AND bytes, every outside path, and the hand-off ``mode`` (an age
    recipient, or ``"manual"``).

    A changed value, a new file and a rotated key all change it; the record
    stores this and nothing else about the files. PushSetUnreadable (an
    OSError) when a file of the set cannot be read: a digest of a set with a
    hole in it would match every other such set."""
    message = _digest_input(ps, mode)
    return hmac.new(_digest_key(), message, hashlib.sha256).hexdigest()


def _records_path() -> Path:
    return _cloud_dir() / "cloud-records.json"


def _plain(value: object) -> str | None:
    """``value`` when it is a str that encodes to UTF-8, else None. JSON text
    can carry a lone surrogate (``"\\ud800"``), which parses to a str that
    raises on ``.encode()`` -- and the digest compare encodes."""
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _read_records() -> dict[str, dict[str, str]]:
    """Every well-formed record, keyed by sid. A record is exactly ``{digest,
    mode, commit}``, all plain strings (``commit`` may be absent: ``""``);
    anything else is dropped whole, never kept as a partial dict that a caller
    would index into."""
    try:
        text = _records_path().read_text(encoding="utf-8")
        # Nested past the bound is no record file, refused before json parses
        # it (read_sessions' rule); RecursionError is the backstop.
        data = None if nests_too_deep(text) else json.loads(text)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    records: dict[str, dict[str, str]] = {}
    for sid, rec in data.items():
        if _plain(sid) is None or not isinstance(rec, dict):
            continue
        digest, mode = _plain(rec.get("digest")), _plain(rec.get("mode"))
        commit = _plain(rec.get("commit", ""))
        if digest is None or mode is None or commit is None:
            continue
        records[sid] = {"digest": digest, "mode": mode, "commit": commit}
    return records


def read_cloud_record(sid: str) -> dict[str, str] | None:
    """``{digest, mode, commit}`` of the last hand-off for ``sid``, or None."""
    return _read_records().get(sid)


# The record file is one read-modify-write shared by every project, so two
# writers (a fan-out's threads; `magent node push` beside a create) would each
# read the old file and the second to land would drop the first's record. The
# same shape as the node map, so the same seam: `map_lock`'s -- a thread lock,
# then `persistent_lock` (a waiting, never-deleted sidecar). NOT
# `exclusive_lock`: it never waits, so contention would be an error, and it
# deletes its file. A lost record would only have failed safe (the next create
# asks for the hand-off again), but a wait is cheaper than a repeat hand-off.
CLOUD_RECORDS_LOCK_NAME = "cloud-records"
CLOUD_RECORDS_LOCK_WAIT_S = 10.0
_CLOUD_RECORDS_LOCK = threading.Lock()


@contextlib.contextmanager
def _records_lock(wait_s: float) -> Generator[None, None, None]:
    deadline = time.monotonic() + wait_s
    if not _CLOUD_RECORDS_LOCK.acquire(timeout=max(wait_s, 0.0)):
        raise LockHeld("the cloud records are held by another writer in this process")
    try:
        remaining = max(deadline - time.monotonic(), 0.0)
        with persistent_lock(CLOUD_RECORDS_LOCK_NAME, wait_s=remaining):
            yield
    finally:
        _CLOUD_RECORDS_LOCK.release()


def write_cloud_record(
    sid: str,
    *,
    digest: str,
    mode: str,
    commit: str = "",
    wait_s: float = CLOUD_RECORDS_LOCK_WAIT_S,
) -> None:
    """Record a hand-off, through the module's one atomic JSON writer, under
    the records lock (LockHeld, an OSError, after ``wait_s``). ``mode`` is
    ``"manual"`` or the age recipient the set was sealed to: this file is
    plain text, so nothing else may ever be written into it."""
    if mode != "manual" and not _is_recipient(mode):
        raise ValueError("a cloud record's mode is 'manual' or an age recipient")
    with _records_lock(wait_s):
        records = _read_records()
        records[sid] = {"digest": digest, "mode": mode, "commit": commit}
        write_json_atomic(_records_path(), records)


_AGE_RECIPIENT = re.compile(r"age1[0-9a-z]+")


def _is_recipient(text: str) -> bool:
    """One age PUBLIC key: ``age1`` then lowercase letters and digits, and
    nothing else. No whitespace is allowed, so no second line can ride along
    behind it -- an ``AGE-SECRET-KEY-1...`` identity pasted under the right
    line must never come back as the recipient. The one predicate both
    ``read_recipient`` and ``write_recipient`` use."""
    return _AGE_RECIPIENT.fullmatch(text) is not None


def read_recipient() -> str | None:
    """The age recipient ``magent node cloud-setup`` recorded, or None.

    Anything that is not one ``age1…`` public key -- above all an identity
    pasted into the wrong file, or a file that is not text -- reads as no
    recipient. Phase 1 never writes one, so it always answers None there."""
    try:
        text = (
            (_cloud_dir() / "cloud-recipient.txt").read_text(encoding="utf-8").strip()
        )
    except (OSError, ValueError):
        return None
    return text if _is_recipient(text) else None


def write_recipient(recipient: str) -> None:
    """Record the recipient. ValueError (never quoting what it refused) unless
    it is one public key: the value is stored in plain text and copied into
    records."""
    if not _is_recipient(recipient):
        raise ValueError("the recipient must be one age public key (age1...)")
    write_text_atomic(_cloud_dir() / "cloud-recipient.txt", recipient + "\n")


def _record_current(
    rec: dict[str, str], ps: CloudPushSet, recipient: str | None
) -> bool:
    """Does ``rec`` describe the CURRENT push set: sealed to the current
    recipient, or handed off by hand, and unchanged since? PushSetUnreadable
    when the set cannot be read."""
    mode = rec["mode"]
    if mode != "manual" and (recipient is None or mode != recipient):
        return False
    # Bytes both sides: compare_digest refuses a non-ASCII str.
    return hmac.compare_digest(
        rec["digest"].encode("utf-8"), push_set_digest(ps, mode).encode("utf-8")
    )


def cloud_env_refusal(
    sid: str, name: str, ps: CloudPushSet, recipient: str | None
) -> str | None:
    """Why the create must wait for ``magent node push``, or None (spec §18.11).

    Passes when nothing needs handing off, or when the record matches the
    CURRENT push set: sealed to the current recipient, or handed off by hand.
    A push-set file that cannot be read is a refusal that names it (its
    project-relative path, never a value)."""
    if ps.empty:
        return None
    rec = read_cloud_record(sid)
    try:
        if rec is not None and _record_current(rec, ps, recipient):
            return None
    except PushSetUnreadable as exc:
        return (
            f"the push set cannot be checked: {exc.label} cannot be read "
            f"({exc.reason}); fix or remove it, then run: magent node push {name}"
        )
    shown = [*ps.names, *(ps.rel(p) for p in ps.files if not _is_env_file(p.name))]
    if not ps.names:
        # Env files that define no name (an empty one) are still files the
        # user must hand off: name them by path, never "0 file(s) outside".
        shown = [ps.rel(p) for p in ps.env_files] + shown
    what = ", ".join(shown) or f"{len(ps.outside)} file(s) outside the project"
    return (
        f"the push set ({what}) has not reached the cloud since it last "
        f"changed; run: magent node push {name}"
    )


def masked_lines(ps: CloudPushSet) -> list[str]:
    """``NAME  ******** (n chars)`` per variable, sorted by name, for the
    terminal (spec §18.11c): a length, never a value.

    The names and lengths come from ``_dotenv_scan``, which never reads a
    multi-line value's continuation lines as variables. A name defined twice
    shows once, with the LAST definition's length (files in ``env_files``
    order, then the order within a file).

    Lines the scan would not vouch for are not listed, only counted: ONE
    ``(N line(s) not shown)`` line follows the names, with no fragment of any of
    them. An env file that cannot be read is listed after that as ``<path>
    (could not be read)`` -- by its project-relative path, never skipped: the
    user would paste an environment that silently lacks it."""
    lengths: dict[str, int] = {}
    unreadable: list[str] = []
    withheld = 0
    for path in ps.env_files:
        try:
            text = _dotenv_text(path)
        except OSError:
            unreadable.append(f"{ps.rel(path)}  (could not be read)")
            continue
        entries, held_back = _dotenv_scan(text)
        lengths.update(entries)
        withheld += held_back
    shown = [f"{name}  ******** ({lengths[name]} chars)" for name in sorted(lengths)]
    if withheld:
        shown.append(f"({withheld} line(s) not shown)")
    return shown + unreadable


# A file only this user can open is fsutil's to make (a protected DACL at
# CreateFile on Windows, which ``os.chmod`` cannot be; a verified 0600 on POSIX),
# and its refusal is a hand-off's here: ``reason`` is an error CLASS name or
# "not-private", never a path.
HandoffNotPrivate = fsutil.PrivateFileRefused


def _open_private(prefix: str, suffix: str) -> tuple[int, Path]:
    """A new EMPTY file only this user can open, and a write descriptor on it.
    HandoffNotPrivate when that cannot be had; nothing is left behind then. The
    one seam a test replaces to make "cannot be had" happen."""
    return fsutil.create_private_temp(prefix, suffix)


def write_private_temp(text: str, *, prefix: str, suffix: str = ".txt") -> Path:
    """``text`` in a fresh temp file only this user can read, as UTF-8 with LF
    endings. The file is made private BEFORE any byte is written
    (``_open_private``), and when it cannot be, HandoffNotPrivate: the secret
    is never put in a file that is not.

    A failure part-way deletes the file before it is re-raised: a half-written
    secret must not outlive the error that interrupted it."""
    # Encoded first: text that cannot be encoded (a lone surrogate) raises with
    # no file made.
    data = text.encode("utf-8")
    fd, path = _open_private(prefix, suffix)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            # fdopen never took the descriptor: close it, or the file stays
            # open (and, on Windows, undeletable) behind the error.
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(data)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    return path


# What a hand-off file is called, and how long one may sit before the next
# ``node push`` clears it: a terminal closed at the prompt skips the ``finally``
# that deletes it, and ``--yes`` keeps it on purpose. An hour is long enough
# that a file being pasted from, or a prompt another terminal is waiting at, is
# not pulled out from under the user.
HANDOFF_PREFIX = "magent-cloud-env-"
HANDOFF_SUFFIX = ".env"
HANDOFF_STALE_S = 3600.0


def sweep_handoff_leftovers(
    *, older_than_s: float = HANDOFF_STALE_S, now: float | None = None
) -> tuple[int, int]:
    """Delete the hand-off files an earlier push left in the temp dir:
    ``(removed, could_not_delete)``. Only OUR files -- the prefix and suffix
    ``write_manual_handoff`` uses, a plain file (never a link), this user's
    (POSIX: a shared /tmp can hold another account's), and older than
    ``older_than_s``. Reads no file's content and names none."""
    cutoff = (time.time() if now is None else now) - older_than_s
    try:
        found = list(
            Path(tempfile.gettempdir()).glob(f"{HANDOFF_PREFIX}*{HANDOFF_SUFFIX}")
        )
    except OSError:
        return 0, 0
    removed = stuck = 0
    for path in found:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_mtime > cutoff:
            continue
        if not fsutil.owned_by_current_user(st):
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            stuck += 1
        else:
            removed += 1
    return removed, stuck


def write_manual_handoff(ps: CloudPushSet) -> Path:
    """Every ``.env*`` file's text, decoded, in ONE private temp file for
    pasting into the environment dialog. Only the line endings change: CRLF
    becomes LF, so a file that mixes the two cannot paste as a mix. The caller
    deletes the file on confirm.

    PushSetUnreadable (an OSError: the file's project-relative label and the
    error's class, as ``push_set_digest`` raises it) when an env file cannot be
    read -- before any temp file exists, so a refused hand-off leaves nothing
    behind and is never pasted as if whole."""
    parts = [
        "# magent: paste into claude.ai/code > environment settings > Environment variables\n",
        "# Only these variables travel: untracked files never reach a cloud session.\n",
    ]
    for path in ps.env_files:
        label = ps.rel(path)
        try:
            text = _dotenv_text(path)
        except OSError as exc:
            raise PushSetUnreadable(label, type(exc).__name__) from None
        parts.append(f"# from {label}\n")
        parts.append(text.replace("\r\n", "\n").rstrip("\n") + "\n")
    return write_private_temp(
        "".join(parts), prefix=HANDOFF_PREFIX, suffix=HANDOFF_SUFFIX
    )
