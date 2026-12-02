"""Find a Claude Code conversation by what was said in it.

The session picker ranks what you type against session NAMES. This module lets
it also match the conversations behind them: type "stripe webh" and the
session where a webhook was discussed is listed even though its name says
nothing of the sort.

The engine is the standard library's ``sqlite3`` with FTS5 -- no dependency,
no server. One index file, ``~/.magent/search/chats.db`` (``index_path``,
resolved at CALL time so a redirected home moves it), holds the user and
assistant message TEXT of every top-level transcript under Claude Code's
``<config dir>/projects/<encoded folder>/<session id>.jsonl``. Tool calls, tool
results, thinking, meta lines, sidechains and ``agent-*.jsonl`` subagent files
are left out: they are noise for "what was this chat about".

Transcripts are only ever READ (binary, decoded line by line as UTF-8 with
replacement -- the platform default codec breaks on Windows), and nothing is
written under ``~/.claude``. Live chats append to their files, so the index
resumes each file at the byte offset it last finished, keyed by size and
mtime, and a partial last line is left for the next pass.

Measured over a real store (342 transcripts, 36,000 messages): about 30s for
the first build, well under a second for a pass with nothing new, a few
milliseconds for a typical query (a two-letter prefix, the broadest one
allowed, under 200ms). Ranking is the prototype that won the evaluation:
tokenizer ``unicode61`` WITHOUT porter
(stemming broke typed prefixes such as ``billin``), prefix indexes so every
term is a prefix query, and one score per conversation -- the sum of its three
best bm25 scores, user messages weighted 1.5x.

``ChatSearch`` is the picker's handle: it refreshes the index on a background
thread when the picker opens and answers queries from whatever the index
holds. A locked index is skipped for that pass; an unreadable or corrupt one
is deleted and rebuilt. Nothing here raises into the picker.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from magent import lockfile, log
from magent.agent_state import norm_cwd
from magent.sessions.claude import (
    default_config_dir,
    projects_root,
    read_session_files,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Mapping

# Bump when the tables change shape: an index of another version is rebuilt.
SCHEMA_VERSION = 1
# A shorter query matches nearly every message and says nothing.
MIN_QUERY_CHARS = 2
# A user message is what the person typed -- the words they remember.
USER_WEIGHT = 1.5
# A conversation scores the sum of its best this-many messages.
BEST_OF = 3
# One message is cut here before indexing (a pasted log can be megabytes).
MAX_TEXT = 100_000
# Messages ranked per query before they are folded into conversations.
_MATCH_ROWS = 2000
# Transcripts indexed between commits on a long pass.
_COMMIT_EVERY = 200
# Words of context the snippet keeps around a match.
_SNIPPET_TOKENS = 12
# How long a query waits on a writer before giving up (WAL readers rarely do).
_READ_TIMEOUT_S = 1.0
_WRITE_TIMEOUT_S = 5.0

BUILDING_NOTE = "searching chats too once the first index is built - names only for now"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    cwd TEXT NOT NULL,
    cwd_key TEXT NOT NULL,
    pos INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS msgs USING fts5(
    text, file_id UNINDEXED, role UNINDEXED,
    tokenize='unicode61', prefix='2 3 4'
);
"""


def _logger() -> logging.Logger:
    return log.get_logger("search")


def index_path() -> Path:
    """``~/.magent/search/chats.db``, resolved per call."""
    return Path.home() / ".magent" / "search" / "chats.db"


# -- extraction ---------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """One transcript line's searchable part. ``text`` may be empty: the line
    still names the folder the chat ran in (``cwd``)."""

    role: str
    text: str
    cwd: str


def parse_line(line: bytes) -> Message | None:
    """A user or assistant line's plain text, or None for every other line.

    Cheap byte checks come first, because most lines of a transcript are
    tool traffic and bookkeeping and parsing them is most of the cost. They
    look for quoted words only, never a ``"key":"value"`` spelling, so they
    hold whatever spacing the writer uses (a quote inside message text is
    escaped, so text cannot fake them)."""
    if b'"tool_result"' in line:
        return None
    if b'"user"' not in line and b'"assistant"' not in line:
        return None
    try:
        rec = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(rec, dict):
        return None
    role = rec.get("type")
    if role not in ("user", "assistant"):
        return None
    if rec.get("isSidechain") or rec.get("isMeta"):
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    else:
        return None
    cwd = rec.get("cwd")
    return Message(
        role=role,
        text=text.strip()[:MAX_TEXT],
        cwd=cwd if isinstance(cwd, str) else "",
    )


def transcripts(root: Path) -> list[Path]:
    """Every top-level transcript under ``root`` (``<config dir>/projects``),
    sorted. Subagent files (``agent-*.jsonl``, and anything a level deeper)
    are not conversations a person had. A missing ``root`` is an empty store;
    one that is there and cannot be listed raises ``OSError``."""
    try:
        with os.scandir(root) as it:
            folders = sorted(e.path for e in it if e.is_dir())
    except FileNotFoundError:
        return []
    out: list[Path] = []
    for folder in folders:
        try:
            with os.scandir(folder) as it:
                names = [
                    e.path
                    for e in it
                    if e.name.endswith(".jsonl")
                    and not e.name.startswith("agent-")
                    and e.is_file()
                ]
        except OSError:
            continue  # one unreadable folder costs its own chats, not the pass
        out.extend(Path(p) for p in sorted(names))
    return out


# -- the index ----------------------------------------------------------------


@dataclass(frozen=True)
class UpdateResult:
    """One pass: transcripts read (new or grown), messages added, and how
    long it took."""

    files: int
    messages: int
    seconds: float


class _Stale(sqlite3.DatabaseError):
    """An index written by another schema version."""


def _check_version(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise _Stale(f"index schema {version}, expected {SCHEMA_VERSION}")


def _open_writer(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        # The index holds full conversation text. Hosted-runner homes carry
        # POSIX ACLs that ignore umask, so chmod explicitly.
        db.parent.chmod(0o700)
    conn = sqlite3.connect(db, timeout=_WRITE_TIMEOUT_S)
    try:
        _check_version(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
        if os.name == "posix":
            db.chmod(0o600)
    except BaseException:
        conn.close()
        raise
    return conn


def _index_file(
    conn: sqlite3.Connection,
    path: Path,
    rec: tuple[int, int, int, int, str] | None,
) -> int | None:
    """Index what ``path`` gained since ``rec`` (``id, pos, size, mtime_ns,
    cwd`` from the files table, None for a new file). The number of messages
    added, or None when the file is unchanged."""
    st = path.stat()
    if rec is not None:
        fid, pos, size, mtime_ns, cwd = rec
        if st.st_size == size and st.st_mtime_ns == mtime_ns:
            return None
        if st.st_size < pos:  # rewritten shorter: start over
            conn.execute("DELETE FROM msgs WHERE file_id = ?", (fid,))
            pos, cwd = 0, ""
    else:
        fid, pos, cwd = None, 0, ""
    rows: list[tuple[str, str]] = []
    end = pos
    with path.open("rb") as fh:
        fh.seek(pos)
        for line in fh:
            if not line.endswith(b"\n"):
                break  # a live chat's half-written line: read it next pass
            end += len(line)
            msg = parse_line(line)
            if msg is None:
                continue
            if not cwd and msg.cwd:
                cwd = msg.cwd
            if msg.text:
                rows.append((msg.text, msg.role))
    values = (cwd, norm_cwd(cwd) if cwd else "", end, st.st_size, st.st_mtime_ns)
    if fid is None:
        cur = conn.execute(
            "INSERT INTO files(cwd, cwd_key, pos, size, mtime_ns, path, session_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*values, str(path), path.stem),
        )
        fid = cur.lastrowid
    else:
        conn.execute(
            "UPDATE files SET cwd = ?, cwd_key = ?, pos = ?, size = ?, mtime_ns = ?"
            " WHERE id = ?",
            (*values, fid),
        )
    conn.executemany(
        "INSERT INTO msgs(text, file_id, role) VALUES (?, ?, ?)",
        [(text, fid, role) for text, role in rows],
    )
    return len(rows)


def _index(db: Path, root: Path) -> UpdateResult:
    start = time.monotonic()
    found = transcripts(root)
    conn = _open_writer(db)
    try:
        known = {
            path: (fid, pos, size, mtime_ns, cwd)
            for path, fid, pos, size, mtime_ns, cwd in conn.execute(
                "SELECT path, id, pos, size, mtime_ns, cwd FROM files"
            )
        }
        files = messages = pending = 0
        for path in found:
            try:
                added = _index_file(conn, path, known.get(str(path)))
            except OSError:
                continue  # vanished or unreadable: try again next pass
            if added is None:
                continue
            files += 1
            messages += added
            pending += 1
            if pending >= _COMMIT_EVERY:
                conn.commit()
                pending = 0
        listed = {str(p) for p in found}
        gone = [
            rec[0]
            for path, rec in known.items()
            if path not in listed and not Path(path).exists()
        ]
        if gone:
            marks = ",".join("?" * len(gone))
            conn.execute(f"DELETE FROM msgs WHERE file_id IN ({marks})", gone)
            conn.execute(f"DELETE FROM files WHERE id IN ({marks})", gone)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('complete', '1')")
        conn.commit()
    finally:
        conn.close()
    return UpdateResult(files, messages, time.monotonic() - start)


def _busy(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and (
        "locked" in text or "busy" in text
    )


def _discard(db: Path) -> None:
    """Delete the index and its WAL sidecars (``OSError`` if one is held)."""
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            Path(f"{db}{suffix}").unlink()


def update(*, db: Path | None = None, root: Path | None = None) -> UpdateResult | None:
    """Bring the index at ``db`` (``index_path()``) up to date with the
    transcripts under ``root`` (Claude Code's default ``projects`` folder).

    One writer at a time, through a lock file beside the index: a second
    picker opening meanwhile skips its pass and searches what is there. A
    locked database is skipped too; one that cannot be read as this schema's
    index is deleted and built again. None when nothing was done."""
    db = index_path() if db is None else db
    root = projects_root() if root is None else root
    try:
        with lockfile.persistent_lock_at(db.with_name(db.name + ".lock"), wait_s=0):
            try:
                return _index(db, root)
            except sqlite3.DatabaseError as exc:
                if _busy(exc):
                    raise
                _logger().warning(
                    "chat index %s unusable (%s: %s); rebuilding",
                    db.name,
                    type(exc).__name__,
                    exc,
                )
                _discard(db)
                return _index(db, root)
    except lockfile.LockHeld:
        return None
    except (sqlite3.Error, OSError) as exc:
        _logger().warning("chat index update skipped (%s: %s)", type(exc).__name__, exc)
        return None


# -- searching ----------------------------------------------------------------


def match_expression(query: str) -> str:
    """``query`` as an FTS5 expression: every word a quoted prefix term, all
    of them required. Punctuation separates words and is never syntax, so
    nothing a person types can break the query."""
    return " ".join(f'"{term}"*' for term in re.findall(r"\w+", query))


@dataclass(frozen=True)
class RowMap:
    """Which picker row a transcript belongs to.

    ``by_session``: transcript session id -> row, from Claude Code's live
    registry (the agent in that session is writing that transcript right
    now). ``by_folder``: normalized folder -> row, for a folder exactly one
    row runs in -- a transcript started there is that row's history. A folder
    several rows share names none of them: listing every one of them for one
    old chat would say nothing."""

    by_session: Mapping[str, str]
    by_folder: Mapping[str, str]

    @classmethod
    def build(cls, folders: Mapping[str, str], owners: Mapping[str, str]) -> RowMap:
        """``folders``: row -> its project folder; ``owners``: transcript
        session id -> the multiplexer session its live agent runs in."""
        counts: dict[str, list[str]] = {}
        for row, folder in folders.items():
            if folder:
                counts.setdefault(norm_cwd(folder), []).append(row)
        return cls(
            by_session={sid: row for sid, row in owners.items() if row in folders},
            by_folder={key: rows[0] for key, rows in counts.items() if len(rows) == 1},
        )

    def row_for(self, session_id: str, cwd_key: str) -> str | None:
        row = self.by_session.get(session_id)
        if row is not None:
            return row
        return self.by_folder.get(cwd_key) if cwd_key else None


@dataclass(frozen=True)
class RowHit:
    """A picker row found by its conversations: the best matching message's
    snippet, and its score (lower is better, as bm25's)."""

    row: str
    snippet: str
    score: float


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _clean(snippet: str) -> str:
    """One line of plain text: no control characters (an escape sequence
    from a chat must never reach the terminal), whitespace collapsed."""
    return " ".join(_CONTROL.sub(" ", snippet).split())


def search(
    conn: sqlite3.Connection, query: str, rows: RowMap, *, limit: int = 50
) -> list[RowHit]:
    """The rows whose conversations match ``query``, best first, one hit each.

    A conversation scores the sum of its ``BEST_OF`` best messages (bm25,
    user messages weighted ``USER_WEIGHT``); a row takes its best
    conversation's score and snippet."""
    expr = match_expression(query)
    if len(query.strip()) < MIN_QUERY_CHARS or not expr:
        return []
    owner: dict[int, tuple[str, str]] = {}
    for fid, sid, cwd_key in conn.execute("SELECT id, session_id, cwd_key FROM files"):
        row = rows.row_for(sid, cwd_key)
        if row is not None:
            owner[fid] = (row, sid)
    if not owner:
        return []
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS wanted(id INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM temp.wanted")
    conn.executemany("INSERT INTO temp.wanted(id) VALUES (?)", [(f,) for f in owner])
    matched = conn.execute(
        "SELECT rowid, file_id, bm25(msgs), role FROM msgs"
        " WHERE msgs MATCH ? AND file_id IN (SELECT id FROM temp.wanted)"
        " ORDER BY 3 LIMIT ?",
        (expr, _MATCH_ROWS),
    ).fetchall()
    by_session: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for rowid, fid, score, role in matched:
        weight = USER_WEIGHT if role == "user" else 1.0
        by_session.setdefault(owner[fid], []).append((score * weight, rowid))
    best: dict[str, tuple[float, int]] = {}
    for (row, _sid), scored in by_session.items():
        scored.sort()
        total = sum(s for s, _ in scored[:BEST_OF])
        if row not in best or total < best[row][0]:
            best[row] = (total, scored[0][1])
    ranked = sorted(best.items(), key=lambda kv: (kv[1][0], kv[0]))[:limit]
    out: list[RowHit] = []
    for row, (total, rowid) in ranked:
        hit = conn.execute(
            "SELECT snippet(msgs, 0, '', '', '...', ?) FROM msgs"
            " WHERE msgs MATCH ? AND rowid = ?",
            (_SNIPPET_TOKENS, expr, rowid),
        ).fetchone()
        out.append(RowHit(row, _clean(hit[0]) if hit else "", total))
    return out


def live_owners(config_dir: Path | None = None) -> dict[str, str]:
    """Transcript session id -> the multiplexer session its live agent runs
    in, from Claude Code's own registry (``read_session_files``: pid and
    creation time verified). Empty when there is nothing readable."""
    scan = read_session_files(
        config_dir if config_dir is not None else default_config_dir()
    )
    if scan is None:
        return {}
    return {
        live.session_id: live.mux_session
        for live in scan.sessions.values()
        if live.session_id and live.mux_session
    }


class ChatSearch:
    """One picker's content search.

    ``refresh`` runs ``update`` on a background thread (and reads the live
    registry there too), so opening the picker costs a thread start. ``find``
    answers from whatever the index already holds, and nothing until a first
    build has completed -- ``note`` says so while one is running. Errors are
    logged and answered with no hits; nothing raises into the picker."""

    def __init__(
        self,
        *,
        db: Path | None = None,
        root: Path | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self._db = db
        self._root = root
        self._config_dir = config_dir
        self._thread: threading.Thread | None = None
        self._owners: dict[str, str] = {}
        self._conn: sqlite3.Connection | None = None
        self._ready = False

    @property
    def db(self) -> Path:
        return index_path() if self._db is None else self._db

    def refresh(self) -> None:
        """Start a background pass unless one is already running."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._refresh, name="magent-chat-index", daemon=True
        )
        self._thread.start()

    def wait(self, timeout_s: float | None = None) -> None:
        """Block until the running pass (if any) ends. For tests and scripts;
        the picker never waits."""
        if self._thread is not None:
            self._thread.join(timeout_s)

    def _refresh(self) -> None:
        # A background thread's traceback would be painted over the picker,
        # so anything unexpected is logged instead (with its traceback).
        logger = _logger()
        try:
            self._owners = live_owners(self._config_dir)
            update(db=self._db, root=self._root)
        except Exception:
            logger.exception("chat index refresh failed")

    def ready(self) -> bool:
        """True once the index has completed a first build."""
        if self._ready:
            return True
        conn = self._connect()
        if conn is None:
            return False
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'complete'"
            ).fetchone()
        except sqlite3.Error:
            self.close()
            return False
        self._ready = row is not None
        return self._ready

    def note(self) -> str:
        """What the picker says about content search right now: the first
        build is running, or nothing."""
        if self._thread is None or not self._thread.is_alive() or self.ready():
            return ""
        return BUILDING_NOTE

    def find(self, query: str, folders: Mapping[str, str]) -> list[RowHit]:
        """``search`` over the rows ``folders`` names (row -> project folder),
        tied to transcripts by the live registry first and the folder second."""
        if len(query.strip()) < MIN_QUERY_CHARS or not self.ready():
            return []
        conn = self._connect()
        if conn is None:
            return []
        try:
            return search(conn, query, RowMap.build(folders, self._owners))
        except sqlite3.Error as exc:
            _logger().warning("chat search failed (%s: %s)", type(exc).__name__, exc)
            self.close()
            return []

    def _connect(self) -> sqlite3.Connection | None:
        """The query connection, opened on first use. ``mode=rw`` never
        creates the file: a missing index is the first-run state, and only
        ``update`` makes one."""
        if self._conn is not None:
            return self._conn
        if not self.db.is_file():
            return None
        try:
            self._conn = sqlite3.connect(
                f"{self.db.absolute().as_uri()}?mode=rw",
                uri=True,
                timeout=_READ_TIMEOUT_S,
            )
        except sqlite3.Error:
            return None
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None
