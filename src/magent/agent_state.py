"""Agent-neutral session-state store.

A small file-per-session record of what an agent is doing -- ``working``,
``done`` (your turn), ``needs-input`` (blocked on you), ``error``, ``idle``,
``parked`` (magent stopped the idle agent; written by magent alone) -- keyed by
the session's working directory. Any agent that can emit lifecycle
events (Claude Code via hooks, Codex via its ``notify`` program, ...) writes
here; the session picker reads here. That keeps status detection out of the
terminal (no scraping) and uniform across agent types.

The WRITE path opens as few files as it can: a hook process starts on every
prompt and tool call, and on a Windows PC whose antivirus is busy each module
file it opens can stall for a second or more (measured 2026-12-21: 36 module
files made 20 hooks started together take 13 s at the median, past Claude
Code's 10 s hook timeout). So this module imports only what the interpreter
has already loaded (os, sys, time); json, hashlib, pathlib and json_depth load
inside the functions that need them, and there is no ``from __future__``
import, which is a file of its own. Pinned by
tests/unit/test_state_hook.py::TestColdStart.
"""

import os
import sys
import time

TYPE_CHECKING = False  # typing.TYPE_CHECKING, without opening typing
if TYPE_CHECKING:
    from pathlib import Path

    # Resolved on first read by ``__getattr__`` below.
    STATE_DIR: Path


def _default_dir() -> str:
    return os.path.join(os.path.expanduser("~"), ".magent", "state")


def _store_dir() -> str:
    """``STATE_DIR`` as a string, without loading pathlib when nobody has
    read (or redirected) it yet."""
    known = globals().get("STATE_DIR")
    return _default_dir() if known is None else os.fspath(known)


def __getattr__(name: str) -> "Path":
    """``STATE_DIR`` is a Path to every reader, built on first read (PEP 562)
    so the hook's write path never pays for pathlib."""
    if name != "STATE_DIR":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from pathlib import Path

    resolved = Path(_default_dir())
    globals()["STATE_DIR"] = resolved
    return resolved


# Canonical state values.
WORKING = "working"  # a turn is in flight
DONE = "done"  # finished -- waiting on the user
NEEDS_INPUT = "needs-input"  # blocked on the user (permission prompt)
ERROR = "error"  # turn ended on an error
IDLE = "idle"  # session open, nothing pending
PARKED = "parked"  # magent killed an idle agent to free memory; resume by id

_VALID = {WORKING, DONE, NEEDS_INPUT, ERROR, IDLE, PARKED}

# Schema version — bump when the on-disk record shape changes. v2 adds one
# value, "parked", to `state`; the key set and value types are unchanged, so a
# v1 record is also a valid v2 record and every v2 reader accepts v1 as-is.
# state_hook.py (the magent-state-hook console script) writes every
# hook-driven state; the idle reaper is the sole writer of `parked`. Any
# external writer should check this before writing.
# Pinned by tests/unit/test_agent_state.py::TestSchemaContract.
RECORD_VERSION = 2

# Default retention — overridable via settings.attention.stateTtlDays.
STATE_TTL_S = 14 * 24 * 60 * 60  # 14 days, in seconds

# Process-lifetime bookkeeping (a fresh interpreter resets both): the store
# grows on the daemon's multi-hour timescale, so one opportunistic sweep per
# process is plenty, and each unusable record is named once — not every poll.
_swept_this_process = False
_warned_files: set[str] = set()


def _norm(path: str) -> str:
    """Canonicalize a path so the writer's cwd and the picker's pane_current_path
    map to the same key: slashes -> '/', drop trailing '/', lowercase on
    Windows. Deliberately string-only -- no realpath -- so any external writer
    (e.g. a JS hook) can produce byte-identical keys without OS calls."""
    s = (path or "").replace("\\", "/").rstrip("/")
    if sys.platform == "win32":
        s = s.lower()
    return s


def _sha16(text: str) -> str:
    # _sha1 is what hashlib falls back to, compiled into the interpreter on
    # Windows; hashlib itself loads the OpenSSL DLL.
    try:
        from _sha1 import sha1  # ty: ignore[import-not-found]  # reason: CPython's own module, absent from typeshed; guarded by the except
    except ImportError:
        from hashlib import sha1
    return sha1(text.encode("utf-8")).hexdigest()[:16]


def _key(path: str) -> str:
    return _sha16(_norm(path))


def _file_for(cwd: str) -> str:
    return os.path.join(_store_dir(), f"{_key(cwd)}.json")


def _path_for(cwd: str) -> "Path":
    from pathlib import Path

    return Path(_file_for(cwd))


# Records keyed by the multiplexer session they were written from live one
# level down, so every reader of the cwd store (`read_store(STATE_DIR)`, an
# older magent, a node mirror) sees exactly the files it always did.
SESSIONS_SUBDIR = "sessions"


def session_dir() -> "Path":
    """Where the session-keyed records live. Resolved from ``STATE_DIR`` at
    call time, so a redirected store moves both halves together."""
    from pathlib import Path

    return Path(_store_dir(), SESSIONS_SUBDIR)


def _session_file(session: str) -> str:
    # The name is hashed as given: one multiplexer session is one name.
    return os.path.join(_store_dir(), SESSIONS_SUBDIR, f"{_sha16(session)}.json")


class _ScanOptions:
    """What the C scanner reads off its context: json.loads' own defaults."""

    strict = True
    object_hook = None
    object_pairs_hook = None
    parse_float = float
    parse_int = int
    parse_constant = float


def loads(text: str) -> object:
    """``json.loads(text)`` through the C scanner json itself uses.

    Importing json opens a dozen files (json.decoder brings in re, enum and
    collections). Anything the scanner refuses, or an interpreter without
    it, goes to json, whose answer or error is the one that counts."""
    try:
        from _json import make_scanner

        body = text.strip(" \t\n\r")
        value, end = make_scanner(_ScanOptions)(body, 0)  # ty: ignore[invalid-argument-type]  # reason: typeshed names the scanner itself; it reads the options off any object
        if end == len(body):
            return value
    except (ImportError, AttributeError, TypeError, ValueError, StopIteration):
        pass  # json decides, just below
    import json

    return json.loads(text)


def _dumps(payload: dict[str, object]) -> str:
    """``json.dumps(payload)`` for a record: strings, finite floats and None.
    Any other value goes to json."""
    try:
        from _json import encode_basestring_ascii as quote
    except ImportError:
        quote = None
    parts: list[str] = []
    for key, value in payload.items():
        if quote is not None and isinstance(value, str):
            text = quote(value)
        elif quote is not None and value is None:
            text = "null"
        elif quote is not None and type(value) is float and value - value == 0:
            text = repr(value)
        else:
            import json

            return json.dumps(payload)
        parts.append(f"{quote(key)}: {text}")
    return "{" + ", ".join(parts) + "}"


# A reader (or another writer) holding a record on Windows makes os.replace
# fail with PermissionError for as long as it holds it. Bounded at ~0.5 s.
_REPLACE_RETRIES = 20
_REPLACE_SLEEP_S = 0.025


def _write_record(path: "str | Path", payload: dict[str, object]) -> None:
    target = os.fspath(path)
    # The process id keeps two sessions in one folder off each other's temp
    # file: with a shared name one of them renamed it away under the other,
    # whose update was then lost.
    tmp = f"{target.removesuffix('.json')}.{os.getpid()}.tmp"
    data = _dumps(payload).encode("utf-8")
    try:
        out = open(tmp, "wb")  # noqa: SIM115  # reason: closed by the with below; opened apart so a missing folder is made only when it is missing
    except FileNotFoundError:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        out = open(tmp, "wb")  # noqa: SIM115  # reason: as above
    with out:
        out.write(data)
    # Write-then-rename so a concurrent reader never sees a half-written file.
    for attempt in range(_REPLACE_RETRIES + 1):
        try:
            os.replace(tmp, target)
        except PermissionError:
            if attempt == _REPLACE_RETRIES:
                _remove(tmp)
                raise
            time.sleep(_REPLACE_SLEEP_S)
        else:
            return


def _remove(path: str) -> None:
    """Delete ``path``; one that is gone or held stays as it is."""
    try:  # noqa: SIM105  # reason: contextlib is a file the hook would have to open
        os.unlink(path)
    except OSError:
        pass


def write_state(
    cwd: str,
    state: str,
    session_id: str | None = None,
    session: str | None = None,
) -> None:
    """Record ``state`` for the agent working in ``cwd``.

    ``session`` is the multiplexer session the writer runs in, when it knows
    one. A directory is not an identity: several sessions can share one, and
    an agent that moves into a worktree reports another. So a writer that
    knows its session ALSO writes a session-keyed record (the cwd record's
    keys plus ``session``), and the readers that list sessions prefer it. The
    cwd record is written either way, unchanged, for every reader that has
    only a directory to go on."""
    if state not in _VALID or not cwd:
        return
    payload: dict[str, object] = {
        "state": state,
        "ts": time.time(),
        "cwd": _norm(cwd),
        "session_id": session_id,
    }
    # The session's record FIRST, and readers take the folder store first
    # (``AttentionEngine.poll``): whichever way a read interleaves with this
    # write, it never sees a folder record newer than the session's own.
    if session:
        _write_record(_session_file(session), {**payload, "session": session})
    _write_record(_file_for(cwd), payload)


def clear_state(cwd: str, session: str | None = None) -> None:
    if not cwd:
        return
    _remove(_file_for(cwd))
    if session:
        _remove(_session_file(session))


def sweep_stale(ttl: float = STATE_TTL_S, now: float | None = None) -> int:
    """Delete state records whose ``ts`` is more than ``ttl`` seconds behind
    ``now`` (default: the wall clock), returning the count removed.

    Best-effort: unreadable/foreign files carry no trustworthy timestamp and
    are left in place (``all_states`` surfaces them separately), and a delete
    that loses a race with a fresh write is ignored. ``now`` is injectable so
    tests exercise retention with no real clock."""
    import contextlib
    import json
    from pathlib import Path

    root = Path(_store_dir())
    ref = time.time() if now is None else now
    removed = 0
    # Temp files of hooks killed mid-write (never records, so not counted).
    for folder in (root, session_dir()):
        with contextlib.suppress(OSError):
            for leftover in folder.glob("*.tmp"):
                if (ref - leftover.stat().st_mtime) > ttl:
                    _remove(str(leftover))
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return 0
    with contextlib.suppress(OSError):
        paths += sorted(session_dir().glob("*.json"))
    for p in paths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):  # see read_record
            continue
        if not isinstance(d, dict):
            continue
        ts = d.get("ts", 0)
        ts_num = ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0
        if (ref - ts_num) <= ttl:
            continue
        cwd = d.get("cwd")
        if isinstance(cwd, str) and cwd and p.parent == root:
            clear_state(cwd)  # the store's own reclaimer — now with a prod caller
        else:
            with contextlib.suppress(OSError):
                p.unlink()
        removed += 1
    return removed


def maybe_sweep_stale(ttl: float = STATE_TTL_S) -> None:
    """Run :func:`sweep_stale` at most once per process. Called eagerly on
    attention-daemon start and opportunistically from every ``all_states``
    read, so retention holds even for a user who only ever runs
    ``watch``/``status`` and never the daemon. One sweep per interpreter is
    plenty — the store only grows on the daemon's multi-hour timescale."""
    global _swept_this_process  # noqa: PLW0603  # reason: process-once sweep guard (same module-singleton pattern as env._cached_env)
    if _swept_this_process:
        return
    _swept_this_process = True
    sweep_stale(ttl=ttl)


def read_record(
    cwd: str, session: str | None = None
) -> tuple[dict[str, object] | None, bool]:
    """The raw record for a cwd as ``(record, unreadable)``. Never raises.

    With ``session``, that session's own record answers when there is one
    (readable or not); the cwd record is the fallback for a session whose
    writer has not named it yet.

    ``(None, False)`` is ABSENT: there is no record file. ``(None, True)`` is
    UNREADABLE: a file is there but cannot be used -- not readable, not UTF-8
    JSON, not an object, or nested too deeply (``json_depth.MAX_JSON_DEPTH``,
    with ``json.loads``' RecursionError as the backstop). Unknown is not absent: a
    caller that acts on a record (the idle reaper) must refuse on it."""
    if session:
        found = _read_path(_session_file(session))
        if found != (None, False):
            return found
    return _read_path(_file_for(cwd))


def _too_deep(text: str) -> bool:
    """``json_depth.nests_too_deep``, whose pattern needs re, asked only of a
    text with enough brackets to nest that far: no record magent writes."""
    if text.count("{") + text.count("[") <= _MAX_CHEAP_BRACKETS:
        return False
    from magent.json_depth import nests_too_deep

    return nests_too_deep(text)


# json_depth.MAX_JSON_DEPTH, repeated so that reading it opens no file.
_MAX_CHEAP_BRACKETS = 64


def _read_path(p: str) -> tuple[dict[str, object] | None, bool]:
    try:
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError):  # ValueError: not UTF-8
        return None, True
    if _too_deep(text):  # refused before json parses it, as read_store does
        return None, True
    try:
        d = loads(text)
    except (ValueError, RecursionError):
        return None, True
    if not isinstance(d, dict):
        return None, True
    return d, False


def state_for(
    cwd: str, max_age: float | None = None, session: str | None = None
) -> dict[str, object] | None:
    """Return the state record for a cwd (``session``'s own record first, see
    ``read_record``), or None if absent, unusable or expired."""
    d = read_record(cwd, session)[0]
    if d is None:
        return None
    ts = d.get("ts", 0)
    ts_num = ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0
    if max_age is not None and (time.time() - ts_num) > max_age:
        return None
    return d


def norm_cwd(path: str) -> str:
    """Public path canonicalizer — how config project paths map onto the
    ``cwd`` field stored in state records (attention engine, watch)."""
    return _norm(path)


def _warn_bad_record(path: "Path", why: str) -> None:
    """Log ONE warning per offending state file per process (P6-09). Records
    arrive from hook subprocesses (state_hook.py today, possibly external
    writers tomorrow); if a writer regresses to malformed JSON or a changed
    schema, the affected sessions silently vanish from watch/attention. Naming
    the file makes that visible without spamming the log every poll."""
    key = str(path)
    if key in _warned_files:
        return
    _warned_files.add(key)
    # Lazy import so the WRITE path (the hook handler that imports this module
    # every turn) stays stdlib-only and import-cheap; only the read side logs.
    from magent.log import get_logger

    get_logger("attention").warning(
        # The FULL path: a bad local record and a bad node-mirror record for
        # the same cwd hash share a file name and must stay distinguishable.
        "skipping unusable agent-state record %s: %s",
        path,
        why,
    )


def read_store(root: "Path", *, strict: bool = False) -> list[dict[str, object]]:
    """Every readable record in the store at ``root`` -- this PC's, or a node
    session's mirror under ``~/.magent/nodes``. Corrupt, non-object and
    too deeply nested (``json_depth.MAX_JSON_DEPTH``) files are skipped and named
    once (``_warn_bad_record``). Never sweeps: a mirror
    is the node's to age, and a record deleted here would come back on the
    next pull. A missing or unreadable directory is an empty store (unreadable
    is logged once). Records are unfiltered (no TTL) and ordered by filename,
    not by ts.

    ``strict=True`` is for a caller that can do better than "empty" with a
    broken store (the attention engine holds a node's last good records).
    It re-raises a DIRECTORY-level ``OSError`` other than
    ``FileNotFoundError`` -- ``NotADirectoryError``, ``PermissionError``, or
    any other error listing ``root`` -- from an ``os.scandir`` probe or the
    glob, and logs nothing for it. A missing directory is still ``[]`` (a
    mirror not pulled yet is empty, not broken) and a torn or unparseable
    FILE is still skipped (a partial pull is normal). The probe is needed
    because ``Path.glob`` swallows these errors itself: a file globs to []."""
    import json

    from magent.json_depth import TOO_DEEP, nests_too_deep

    records: list[dict[str, object]] = []
    try:
        if strict:
            with os.scandir(root):
                pass
        paths = sorted(root.glob("*.json"))
    except OSError as exc:
        if strict:
            if isinstance(exc, FileNotFoundError):
                return records
            raise
        key = str(root)
        if key not in _warned_files:
            _warned_files.add(key)
            from magent.log import get_logger  # lazy: see _warn_bad_record

            get_logger("attention").warning(
                "agent-state: %s is unreadable (%s)", root, exc
            )
        return records
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8")
            # A mirror's files are the node's: nested past the bound is
            # refused before json parses it, the same on every stack.
            too_deep = nests_too_deep(text)
            d = None if too_deep else json.loads(text)
        # RecursionError: the backstop for any nesting the scan did not refuse.
        except (OSError, ValueError, RecursionError) as exc:
            _warn_bad_record(p, f"unreadable ({exc})")
            continue
        if too_deep:
            _warn_bad_record(p, f"unreadable ({TOO_DEEP})")
        elif isinstance(d, dict):
            records.append(d)
        else:
            _warn_bad_record(p, "not a JSON object")
    return records


def all_states() -> list[dict[str, object]]:
    """Every readable state record in the store. Corrupt or non-object files
    are skipped — a half-written or vandalized record must never take the
    attention loop down with it — but each offending file is named in one
    WARNING per process (P6-09) so a regressed external writer is visible.
    Reading also opportunistically ages out long-dead records (P6-04, see
    ``maybe_sweep_stale``)."""
    maybe_sweep_stale()
    from pathlib import Path

    return read_store(Path(_store_dir()))


def all_session_states() -> list[dict[str, object]]:
    """Every readable session-keyed record (each carries ``session``), read
    as tolerantly as ``all_states``. No session has written one: empty."""
    return read_store(session_dir())


def session_owners(records: list[dict[str, object]]) -> dict[str, str]:
    """``{agent session id: multiplexer session}`` over session-keyed
    ``records``: which session each agent has been writing from. A folder
    record carrying one of these ids is that session's, nobody else's."""
    out: dict[str, str] = {}
    for rec in records:
        sid, session = rec.get("session_id"), rec.get("session")
        if isinstance(sid, str) and sid and isinstance(session, str) and session:
            out[sid] = session
    return out
