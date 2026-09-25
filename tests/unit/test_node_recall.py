"""Recall (spec §12) and the transcript facts it rests on.

Encoded-dir vectors: the ASCII ones are real entries under this PC's
~/.claude/projects (verified 2026-09-24; plan-B verified the same rule over 297
dirs). The non-ASCII and >200 vectors come from claude.exe's own encoder:
``replace(/[^a-zA-Z0-9]/g, "-")`` runs over UTF-16 units, and a name over 200
units is cut to 200 + "-" + base36(|Java hashCode of the path|). The file stem
of a transcript IS its session id; subagent logs (agent-*.jsonl, anything under
<uuid>/) are not resumable conversations.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from magent import nodes
from tests.unit._node_fixtures import (
    NOW,
    OLDER_SESSION_ID,
    SESSION_ID,
    write_transcript,
)


class TestTheEncodedDirIsClaudeCodesOwnRule:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            (
                r"C:\Users\amind\OneDrive\Desktop\Projects\CUSTOM MCPs & PRODUCTIVITY\magent-multi-ai-agents-manager",
                "C--Users-amind-OneDrive-Desktop-Projects-CUSTOM-MCPs---PRODUCTIVITY-magent-multi-ai-agents-manager",
            ),
            (
                r"C:\p\stealth-chrome-devtools-mcp\.claude\worktrees\agent-a0ed696fa523ab8f6",
                "C--p-stealth-chrome-devtools-mcp--claude-worktrees-agent-a0ed696fa523ab8f6",
            ),
            (
                r"c:\Users\amind\OneDrive\Desktop\Projects\INTERNAL\devino-landing-page",
                "c--Users-amind-OneDrive-Desktop-Projects-INTERNAL-devino-landing-page",
            ),
            ("/home/amin/magent/my_repo.v2", "-home-amin-magent-my-repo-v2"),
        ],
    )
    def test_every_ascii_character_outside_letters_and_digits_becomes_a_dash(
        self, path, expected
    ):
        assert nodes.encoded_project_dir(path) == expected

    def test_a_non_ascii_character_costs_one_dash_per_utf16_unit(self):
        # é is one UTF-16 unit (one dash); the emoji is a surrogate pair (two).
        assert (
            nodes.encoded_project_dir("/home/amin/café \U0001f600")
            == "-home-amin-caf----"
        )

    def test_a_name_over_200_units_is_cut_and_suffixed_with_the_paths_hash(self):
        path = "/home/amin/magent/" + "a" * 250

        encoded = nodes.encoded_project_dir(path)

        assert encoded == "-home-amin-magent-" + "a" * 182 + "-d43su2"
        assert len(encoded) == 207

    def test_a_name_of_exactly_200_units_is_left_whole(self):
        path = "/" + "b" * 199

        assert nodes.encoded_project_dir(path) == "-" + "b" * 199

    def test_the_cut_suffix_uses_the_hash_of_the_whole_original_path(self):
        path = "/" + "b" * 300

        assert nodes.encoded_project_dir(path) == "-" + "b" * 199 + "-km8bov"


class TestTheResumeId:
    def test_the_resume_id_is_the_stem_of_the_newest_transcript(self):
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW - 600)
        write_transcript("second", "api", SESSION_ID, mtime=NOW)

        assert nodes.latest_transcript_id("second", "api") == SESSION_ID

    def test_subagent_logs_and_memory_are_never_a_resume_id(self):
        write_transcript("second", "api", SESSION_ID, mtime=NOW - 600)
        folder = nodes.transcripts_dir("second", "api")
        (folder / "agent-a1b2c3.jsonl").write_text("{}\n", encoding="utf-8")
        nested = folder / SESSION_ID / "subagents"
        nested.mkdir(parents=True)
        (nested / f"{OLDER_SESSION_ID}.jsonl").write_text("{}\n", encoding="utf-8")
        (folder / "memory").mkdir()
        (folder / "memory" / "MEMORY.md").write_text("- a\n", encoding="utf-8")

        assert nodes.latest_transcript_id("second", "api") == SESSION_ID

    def test_equal_mtimes_break_the_tie_by_name(self):
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW)
        write_transcript("second", "api", SESSION_ID, mtime=NOW)

        # "5f.." > "0a..": the name decides when the mtimes agree.
        assert nodes.latest_transcript_id("second", "api") == SESSION_ID

    def test_nothing_pulled_means_no_resume_id(self):
        assert nodes.latest_transcript_id("second", "api") is None

    def test_a_trailing_newline_is_never_part_of_a_resume_id(self):
        # The id lands on a `claude --resume` line, where a newline is an
        # Enter. Windows cannot put one in a file name, so the pattern itself
        # is pinned, on every OS.
        assert nodes._SESSION_STEM.fullmatch(SESSION_ID + "\n") is None
        assert nodes._SESSION_STEM.fullmatch(SESSION_ID) is not None

    def test_a_newline_suffixed_name_never_comes_back_as_the_resume_id(
        self, monkeypatch
    ):
        # The same law through the real call site: a listing that yields
        # "<uuid>\n.jsonl" (legal on a POSIX node, impossible to create on
        # Windows, hence the patched listing) must not win, even as the
        # newest regular file in the folder.
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW - 600)
        folder = nodes.transcripts_dir("second", "api")
        stand_in = folder / "stand-in.txt"
        stand_in.write_text("{}\n", encoding="utf-8")
        os.utime(stand_in, (NOW, NOW))
        smuggled = folder / f"{SESSION_ID}\n.jsonl"
        real_glob, real_stat = Path.glob, Path.stat

        def glob(self, pattern, *args, **kwargs):
            yield from real_glob(self, pattern, *args, **kwargs)
            if self == folder:
                yield smuggled

        def stat(self, *args, **kwargs):
            target = stand_in if self == smuggled else self
            return real_stat(target, *args, **kwargs)

        monkeypatch.setattr(Path, "glob", glob)
        monkeypatch.setattr(Path, "stat", stat)

        assert nodes.latest_transcript_id("second", "api") == OLDER_SESSION_ID

    def test_an_overlong_stem_is_never_a_resume_id(self):
        # 300 + ".jsonl" is past the 255-character name limit of NTFS and
        # ext4 alike, so it can only be pinned against the pattern.
        assert nodes._SESSION_STEM.fullmatch("x" * 300) is None
        assert nodes._SESSION_STEM.fullmatch(SESSION_ID * 2) is None

    @pytest.mark.parametrize(
        "hostile",
        [
            "$(id)",
            "a;b",
            "-x",
            "a b",
            SESSION_ID + " --dangerously-skip-permissions",
            SESSION_ID.upper(),
            SESSION_ID[:-1],
            "x" * 200,
        ],
        ids=[
            "subst",
            "semicolon",
            "dash",
            "space",
            "uuid-plus-flag",
            "uppercase",
            "short",
            "long",
        ],
    )
    def test_a_stem_that_is_not_a_whole_uuid_is_never_a_resume_id(self, hostile):
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW - 600)
        write_transcript("second", "api", hostile, mtime=NOW)

        assert nodes.latest_transcript_id("second", "api") == OLDER_SESSION_ID

    def test_one_vanished_file_does_not_blank_the_whole_folder(self, monkeypatch):
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW - 600)
        gone = write_transcript("second", "api", SESSION_ID, mtime=NOW)
        real_stat = Path.stat

        def stat(self, *args, **kwargs):
            if self.name == gone.name:
                raise FileNotFoundError(str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)

        assert nodes.latest_transcript_id("second", "api") == OLDER_SESSION_ID

    def test_a_directory_named_like_a_transcript_never_counts(self):
        write_transcript("second", "api", OLDER_SESSION_ID, mtime=NOW - 600)
        impostor = nodes.transcripts_dir("second", "api") / f"{SESSION_ID}.jsonl"
        impostor.mkdir()
        os.utime(impostor, (NOW, NOW))

        assert nodes.latest_transcript_id("second", "api") == OLDER_SESSION_ID
