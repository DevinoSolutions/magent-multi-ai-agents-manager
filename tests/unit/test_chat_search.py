"""Content search behind the session picker (`magent.chat_search`).

Every transcript here is built under tmp_path: the real Claude Code store is
never read and the real index is never written (conftest redirects HOME, and
every call below names its own `db` and `root` anyway).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from magent import chat_search, lockfile
from magent.agent_state import norm_cwd
from magent.sessions.live import LiveSession, SessionScan

SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"
SID_C = "cccccccc-0000-0000-0000-000000000003"


def _user(text: str, cwd: str = "/work/api", **extra: object) -> dict:
    return {
        "type": "user",
        "cwd": cwd,
        "message": {"role": "user", "content": text},
        **extra,
    }


def _assistant(blocks: list[dict], cwd: str = "/work/api") -> dict:
    return {
        "type": "assistant",
        "cwd": cwd,
        "message": {"role": "assistant", "content": blocks},
    }


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _line(rec: dict) -> bytes:
    return (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def _write(root: Path, folder: str, sid: str, *recs: dict, tail: bytes = b"") -> Path:
    path = root / folder / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(_line(r) for r in recs) + tail)
    return path


def _append(path: Path, data: bytes) -> None:
    with path.open("ab") as fh:
        fh.write(data)


def _texts(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT text FROM msgs ORDER BY rowid")]
    finally:
        conn.close()


@pytest.fixture
def store(tmp_path):
    """``(root, db)``: an empty projects folder and where its index goes."""
    root = tmp_path / "claude" / "projects"
    root.mkdir(parents=True)
    return root, tmp_path / "index" / "chats.db"


def _find(db: Path, query: str, folders: dict[str, str], owners=None):
    conn = sqlite3.connect(db)
    try:
        return chat_search.search(
            conn, query, chat_search.RowMap.build(folders, owners or {})
        )
    finally:
        conn.close()


class TestExtraction:
    def test_user_text_is_kept(self):
        msg = chat_search.parse_line(_line(_user("fix the billing page")))
        assert msg == chat_search.Message("user", "fix the billing page", "/work/api")

    def test_only_text_blocks_of_an_assistant_line_are_kept(self):
        line = _line(
            _assistant(
                [
                    {"type": "thinking", "thinking": "secret plan"},
                    _text("Looking at the webhook."),
                    {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                    _text("Done."),
                ]
            )
        )
        msg = chat_search.parse_line(line)
        assert msg is not None
        assert msg.text == "Looking at the webhook.\nDone."
        assert "secret" not in msg.text and "Bash" not in msg.text

    def test_tool_results_and_other_events_are_skipped(self):
        tool_result = _user("")
        tool_result["message"]["content"] = [
            {"type": "tool_result", "tool_use_id": "x", "content": "file listing"}
        ]
        for rec in (
            tool_result,
            {"type": "system", "content": "compacted"},
            {"type": "summary", "summary": "a chat"},
            _user("injected", isMeta=True),
            _user("subagent says", isSidechain=True),
        ):
            assert chat_search.parse_line(_line(rec)) is None
        assert chat_search.parse_line(b"not json at all\n") is None
        assert chat_search.parse_line(b"[1, 2]\n") is None

    def test_any_json_spacing_parses(self):
        pretty = (json.dumps(_user("spaced out")) + "\n").encode("utf-8")
        assert b'"type": "user"' in pretty
        msg = chat_search.parse_line(pretty)
        assert msg is not None and msg.text == "spaced out"

    def test_utf8_survives_and_bad_bytes_do_not_raise(self):
        msg = chat_search.parse_line(_line(_user("café naïve 日本語 ✓")))
        assert msg is not None and msg.text == "café naïve 日本語 ✓"
        broken = _line(_user("price 10 EUR")).replace(b"EUR", b"\xff\xfe")
        assert chat_search.parse_line(broken) is not None

    def test_only_top_level_session_files_are_transcripts(self, store):
        root, _ = store
        keep = _write(root, "C--work-api", SID_A, _user("hi"))
        _write(root, "C--work-api", "agent-1234", _user("subagent"))
        nested = root / "C--work-api" / SID_A / "subagents" / "agent-x.jsonl"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(_line(_user("deep")))
        (root / "C--work-api" / "notes.txt").write_text("x", encoding="utf-8")
        assert chat_search.transcripts(root) == [keep]

    def test_a_missing_store_has_no_transcripts(self, tmp_path):
        assert chat_search.transcripts(tmp_path / "nope") == []

    def test_a_partial_last_line_waits_for_the_next_pass(self, store):
        root, db = store
        half = _line(_user("second message about invoices"))[:-10]
        path = _write(root, "C--work-api", SID_A, _user("first message"), tail=half)

        chat_search.update(db=db, root=root)
        assert _texts(db) == ["first message"]

        _append(path, _line(_user("second message about invoices"))[-10:])
        chat_search.update(db=db, root=root)
        assert _texts(db) == ["first message", "second message about invoices"]


class TestIncrementalResume:
    def test_an_append_indexes_only_the_new_lines(self, store):
        root, db = store
        path = _write(root, "C--work-api", SID_A, _user("one"), _user("two"))
        first = chat_search.update(db=db, root=root)
        assert first is not None and (first.files, first.messages) == (1, 2)

        _append(path, _line(_user("three")))
        again = chat_search.update(db=db, root=root)
        assert again is not None and (again.files, again.messages) == (1, 1)
        assert _texts(db) == ["one", "two", "three"]

    def test_nothing_new_reads_nothing(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("one"))
        chat_search.update(db=db, root=root)
        idle = chat_search.update(db=db, root=root)
        assert idle is not None and (idle.files, idle.messages) == (0, 0)

    def test_a_rewritten_shorter_file_is_indexed_again(self, store):
        root, db = store
        path = _write(root, "C--work-api", SID_A, _user("one"), _user("two"))
        chat_search.update(db=db, root=root)
        path.write_bytes(_line(_user("fresh")))
        chat_search.update(db=db, root=root)
        assert _texts(db) == ["fresh"]

    def test_a_deleted_transcript_leaves_the_index(self, store):
        root, db = store
        gone = _write(root, "C--work-api", SID_A, _user("old chat"))
        _write(root, "C--work-api", SID_B, _user("kept chat"))
        chat_search.update(db=db, root=root)
        gone.unlink()
        chat_search.update(db=db, root=root)
        assert _texts(db) == ["kept chat"]

    def test_transcripts_are_never_written(self, store):
        root, db = store
        path = _write(root, "C--work-api", SID_A, _user("one"))
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        chat_search.update(db=db, root=root)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


class TestRanking:
    def test_a_typed_prefix_matches_the_whole_word(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("the stripe webhook keeps failing"))
        chat_search.update(db=db, root=root)
        hits = _find(db, "stripe webh", {"api": "/work/api"})
        assert [h.row for h in hits] == ["api"]
        assert "webhook" in hits[0].snippet

    def test_no_stemming_so_a_partial_word_still_matches(self, store):
        # porter would index "billing" as "bill", and "billin" would miss it.
        root, db = store
        _write(root, "C--work-api", SID_A, _user("the billing portal"))
        chat_search.update(db=db, root=root)
        assert [h.row for h in _find(db, "billin", {"api": "/work/api"})] == ["api"]

    def test_every_word_is_required(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("stripe checkout"))
        chat_search.update(db=db, root=root)
        assert _find(db, "stripe webhook", {"api": "/work/api"}) == []

    def test_what_the_user_typed_outranks_what_the_agent_said(self, store):
        root, db = store
        text = "the refund flow needs a retry"
        _write(root, "C--work-api", SID_A, _assistant([_text(text)], cwd="/work/api"))
        _write(root, "C--work-web", SID_B, _user(text, cwd="/work/web"))
        chat_search.update(db=db, root=root)
        hits = _find(db, "refund retry", {"api": "/work/api", "web": "/work/web"})
        assert [h.row for h in hits] == ["web", "api"]

    def test_a_short_or_empty_query_finds_nothing(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("a b c"))
        chat_search.update(db=db, root=root)
        for q in ("", " ", "a", "--", '"'):
            assert _find(db, q, {"api": "/work/api"}) == []

    def test_punctuation_is_never_query_syntax(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("stripe and webhook NEAR done"))
        chat_search.update(db=db, root=root)
        for q in ('stripe "webh', "stripe-webh", "stripe AND webh*", "(stripe) ^webh"):
            assert [h.row for h in _find(db, q, {"api": "/work/api"})] == ["api"]

    def test_one_hit_per_row_from_its_best_chat(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("deploy notes"))
        _write(root, "C--work-api", SID_B, _user("deploy deploy deploy rollout"))
        chat_search.update(db=db, root=root)
        hits = _find(db, "deploy", {"api": "/work/api"})
        assert [h.row for h in hits] == ["api"]

    def test_a_snippet_is_one_line_of_plain_text(self, store):
        root, db = store
        _write(
            root,
            "C--work-api",
            SID_A,
            _user("line one\nthe \x1b[31m webhook \x1b[0m\tfails"),
        )
        chat_search.update(db=db, root=root)
        (hit,) = _find(db, "webhook", {"api": "/work/api"})
        assert "\n" not in hit.snippet and "\x1b" not in hit.snippet
        assert "webhook" in hit.snippet


class TestMappingHitsToRows:
    def test_a_transcript_belongs_to_the_row_of_its_folder(self, store):
        root, db = store
        _write(root, "C--work-web", SID_A, _user("css grid bug", cwd="/work/web"))
        chat_search.update(db=db, root=root)
        assert [
            h.row
            for h in _find(db, "css grid", {"api": "/work/api", "web": "/work/web"})
        ] == ["web"]

    def test_folders_compare_normalized(self):
        rows = chat_search.RowMap.build({"web": "/work/web/"}, {})
        assert rows.row_for("x", norm_cwd("/work/web")) == "web"
        rows = chat_search.RowMap.build({"web": "C:\\work\\web"}, {})
        assert rows.row_for("x", norm_cwd("C:/work/web")) == "web"

    def test_the_live_registry_ties_a_chat_to_its_session(self, store):
        # The agent moved into a worktree: its transcript's folder is no
        # row's, but the registry says which session it runs in.
        root, db = store
        _write(
            root,
            "C--wt-feature",
            SID_A,
            _user("payment retry logic", cwd="/wt/feature"),
        )
        chat_search.update(db=db, root=root)
        folders = {"api": "/work/api", "web": "/work/web"}
        assert _find(db, "payment retry", folders) == []
        hits = _find(db, "payment retry", folders, owners={SID_A: "web"})
        assert [h.row for h in hits] == ["web"]

    def test_the_registry_wins_over_the_folder(self):
        rows = chat_search.RowMap.build(
            {"api": "/work/api", "web": "/work/web"}, {SID_A: "web"}
        )
        assert rows.row_for(SID_A, norm_cwd("/work/api")) == "web"
        assert rows.row_for(SID_B, norm_cwd("/work/api")) == "api"

    def test_a_registry_session_that_is_no_row_falls_back_to_the_folder(self):
        rows = chat_search.RowMap.build({"api": "/work/api"}, {SID_A: "gone"})
        assert rows.row_for(SID_A, norm_cwd("/work/api")) == "api"

    def test_a_folder_shared_by_several_rows_names_none_of_them(self):
        rows = chat_search.RowMap.build(
            {"one": "/home/me", "two": "/home/me", "api": "/work/api"}, {SID_A: "two"}
        )
        assert rows.row_for(SID_B, norm_cwd("/home/me")) is None
        assert rows.row_for(SID_A, norm_cwd("/home/me")) == "two"

    def test_an_old_chat_no_row_claims_is_not_listed(self, store):
        root, db = store
        _write(root, "C--old", SID_A, _user("legacy migration", cwd="/old"))
        chat_search.update(db=db, root=root)
        assert _find(db, "legacy migration", {"api": "/work/api"}) == []

    def test_live_owners_reads_the_registry(self, monkeypatch, tmp_path):
        def _live(pid, sid, mux):
            return LiveSession(
                pid, 1, "claude", sid, "/w", "idle", 0.0, "interactive", True, mux
            )

        scan = SessionScan(
            {1: _live(1, SID_A, "web"), 2: _live(2, SID_B, None)}, frozenset()
        )
        seen: list[Path] = []
        monkeypatch.setattr(
            chat_search, "read_session_files", lambda d: (seen.append(d), scan)[1]
        )
        assert chat_search.live_owners(tmp_path) == {SID_A: "web"}
        assert seen == [tmp_path]
        monkeypatch.setattr(chat_search, "read_session_files", lambda d: None)
        assert chat_search.live_owners(tmp_path) == {}


class TestABrokenIndexIsRebuilt:
    def test_a_corrupt_file_is_rebuilt(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("ledger export"))
        db.parent.mkdir(parents=True)
        db.write_bytes(b"this is not a database" * 100)
        assert chat_search.update(db=db, root=root) is not None
        assert [h.row for h in _find(db, "ledger", {"api": "/work/api"})] == ["api"]

    def test_another_schema_version_is_rebuilt(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("ledger export"))
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE files(x)")
        conn.execute("PRAGMA user_version=999")
        conn.commit()
        conn.close()
        assert chat_search.update(db=db, root=root) is not None
        assert [h.row for h in _find(db, "ledger", {"api": "/work/api"})] == ["api"]

    def test_a_held_index_is_skipped_not_rebuilt(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("ledger export"))
        chat_search.update(db=db, root=root)
        with lockfile.persistent_lock_at(db.with_name(db.name + ".lock"), wait_s=0):
            assert chat_search.update(db=db, root=root) is None
        assert _texts(db) == ["ledger export"]

    def test_a_locked_database_is_skipped_not_rebuilt(self, store, monkeypatch):
        root, db = store
        path = _write(root, "C--work-api", SID_A, _user("ledger export"))
        chat_search.update(db=db, root=root)
        monkeypatch.setattr(chat_search, "_WRITE_TIMEOUT_S", 0.05)
        _append(path, _line(_user("more")))
        holder = sqlite3.connect(db)
        holder.execute("BEGIN EXCLUSIVE")
        try:
            assert chat_search.update(db=db, root=root) is None
        finally:
            holder.rollback()
            holder.close()
        assert _texts(db) == ["ledger export"]


class TestChatSearch:
    def test_first_run_finds_nothing_until_the_index_is_built(self, store):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("ledger export"))
        finder = chat_search.ChatSearch(db=db, root=root, config_dir=root.parent)
        folders = {"api": "/work/api"}
        assert not finder.ready()
        assert finder.find("ledger", folders) == []
        assert not db.exists()  # a query never creates the index
        finder.refresh()
        finder.wait(30)
        assert finder.ready()
        assert [h.row for h in finder.find("ledger", folders)] == ["api"]
        finder.close()

    def test_the_note_names_a_first_build_while_it_runs(self, store, monkeypatch):
        root, db = store
        release = threading.Event()
        real = chat_search.update

        def _slow(**kw):
            release.wait(30)
            return real(**kw)

        monkeypatch.setattr(chat_search, "update", _slow)
        finder = chat_search.ChatSearch(db=db, root=root, config_dir=root.parent)
        assert finder.note() == ""
        finder.refresh()
        assert finder.note() == chat_search.BUILDING_NOTE
        release.set()
        finder.wait(30)
        assert finder.note() == ""
        assert finder.ready()
        finder.close()

    def test_a_refresh_failure_is_logged_never_raised(self, store, monkeypatch):
        root, db = store

        def _boom(**kw):
            raise RuntimeError("bug")

        monkeypatch.setattr(chat_search, "update", _boom)
        finder = chat_search.ChatSearch(db=db, root=root, config_dir=root.parent)
        finder.refresh()
        finder.wait(30)
        assert finder.find("anything", {"api": "/work/api"}) == []

    def test_a_corrupt_index_answers_nothing_instead_of_raising(self, store):
        root, db = store
        db.parent.mkdir(parents=True)
        db.write_bytes(b"garbage" * 1000)
        finder = chat_search.ChatSearch(db=db, root=root, config_dir=root.parent)
        assert finder.find("ledger", {"api": "/work/api"}) == []
        assert not finder.ready()
        finder.close()

    def test_a_relative_index_path_still_answers(self, store, monkeypatch):
        root, db = store
        _write(root, "C--work-api", SID_A, _user("ledger export"))
        monkeypatch.chdir(db.parent.parent)
        rel = Path(db.parent.name) / db.name
        assert chat_search.update(db=rel, root=root) is not None
        finder = chat_search.ChatSearch(db=rel, root=root, config_dir=root.parent)
        assert [h.row for h in finder.find("ledger", {"api": "/work/api"})] == ["api"]
        finder.close()

    def test_the_index_lives_under_magent_home_resolved_per_call(self, tmp_path):
        assert (
            chat_search.index_path() == Path.home() / ".magent" / "search" / "chats.db"
        )
        assert str(chat_search.index_path()).startswith(str(Path.home()))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_index_is_private_to_the_user(tmp_path):
    # The index holds full conversation text: dir 0700, file 0600, set
    # explicitly because hosted-runner homes carry ACLs that ignore umask.
    import stat

    db = tmp_path / "search" / "chats.db"
    root = tmp_path / "claude" / "projects"
    root.mkdir(parents=True)
    chat_search.update(db=db, root=root)
    assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
