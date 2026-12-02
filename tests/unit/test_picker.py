"""The shared type-to-filter picker: ranking, key decoding, and the state
machine -- all of it without a terminal.

The ranking half is exhaustive on purpose. It is the only part of this feature
a user experiences as a *judgement* ("why did it pick that one?"), and a
judgement that drifts between releases is worse than no ranking at all. Every
tier boundary and every tie-break rule below is a pin, not a sample.

The state-machine half is driven by synthetic key tokens -- the same strings
``read_key`` returns -- so the raw-terminal loop is the only untested line, and
the real-PTY tier covers that.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import types

import click
import pytest

from magent.cli import picker


def _keys(state, *keys):
    """Press every key; return the first result, or None if none committed."""
    for k in keys:
        out = state.press(k)
        if out is not None:
            return out
    return None


def _state(labels, **kw):
    return picker.PickerState(
        [picker.PickerItem(key=str(i), label=n) for i, n in enumerate(labels, 1)], **kw
    )


class TestMatchTiers:
    @pytest.mark.parametrize(
        ("query", "candidate", "tier"),
        [
            # -- prefix
            ("web", "web-app", picker.PREFIX),
            ("WEB", "web-app", picker.PREFIX),
            ("web", "WEB-APP", picker.PREFIX),
            ("w", "web-app", picker.PREFIX),
            ("web-app", "web-app", picker.PREFIX),
            # -- word boundary: after a separator, or a camelCase seam
            ("app", "web-app", picker.BOUNDARY),
            ("app", "web_app", picker.BOUNDARY),
            ("app", "web app", picker.BOUNDARY),
            ("app", "web.app", picker.BOUNDARY),
            ("app", "web/app", picker.BOUNDARY),
            ("app", "webApp", picker.BOUNDARY),
            ("core", "svc-2-core", picker.BOUNDARY),
            # -- substring: present, but mid-word
            ("pp", "web-app", picker.SUBSTRING),
            ("eb", "web-app", picker.SUBSTRING),
            ("ppl", "grapple", picker.SUBSTRING),
            # -- subsequence: in order, not contiguous
            ("wp", "web-app", picker.SUBSEQUENCE),
            ("wba", "web-app", picker.SUBSEQUENCE),
            ("mgt", "magent", picker.SUBSEQUENCE),
            # -- no match
            ("z", "web-app", picker.NO_MATCH),
            ("paw", "web-app", picker.NO_MATCH),
            ("webb", "web-app", picker.NO_MATCH),
        ],
    )
    def test_tier(self, query, candidate, tier):
        assert picker.match_tier(query, candidate) == tier

    def test_an_empty_query_matches_everything_at_the_best_tier(self):
        assert picker.match_tier("", "anything") == picker.PREFIX
        assert picker.match_tier("   ", "anything") == picker.PREFIX

    def test_a_later_boundary_hit_beats_an_earlier_mid_word_one(self):
        # "app" appears mid-word first ("happy") and at a boundary second.
        # Scanning must find the BEST occurrence, not the first.
        assert picker.match_tier("app", "happy-app") == picker.BOUNDARY

    def test_prefix_wins_even_when_a_boundary_hit_exists_too(self):
        assert picker.match_tier("web", "web-web") == picker.PREFIX

    def test_surrounding_whitespace_in_the_query_is_ignored(self):
        assert picker.match_tier("  web  ", "web-app") == picker.PREFIX


class TestRankOrder:
    def test_tiers_order_the_results(self):
        # prefix, boundary, substring, subsequence -- one candidate each, fed
        # in the WRONG order so only the tiers can be doing the sorting.
        cands = ["xwxexbx", "sub-web-x", "aweb", "webby"]
        assert picker.rank("web", cands) == [3, 1, 2, 0]

    def test_ties_are_broken_by_original_order_and_nothing_else(self):
        cands = ["web-1", "web-2", "web-3"]
        assert picker.rank("web", cands) == [0, 1, 2]
        assert picker.rank("web", list(reversed(cands))) == [0, 1, 2]

    def test_a_shorter_candidate_does_not_jump_the_queue(self):
        # Deliberate: length is NOT a tie-break. Original order is the only one.
        assert picker.rank("web", ["web-application-service", "web"]) == [0, 1]

    def test_non_matches_are_dropped(self):
        assert picker.rank("web", ["web", "nope", "webby"]) == [0, 2]

    def test_an_empty_query_is_the_whole_list_in_order(self):
        assert picker.rank("", ["c", "a", "b"]) == [0, 1, 2]
        assert picker.rank("   ", ["c", "a", "b"]) == [0, 1, 2]

    def test_an_empty_candidate_list_is_empty(self):
        assert picker.rank("web", []) == []

    def test_ranking_is_stable_across_repeated_calls(self):
        cands = ["alpha-web", "web-alpha", "webalpha", "wxexbx"]
        first = picker.rank("web", cands)
        assert all(picker.rank("web", cands) == first for _ in range(5))


class TestFilterModeIsEnteredDeliberately:
    def test_an_empty_query_does_not_filter(self):
        assert not _state(["api", "web"]).filtering

    def test_a_digit_query_does_not_filter(self):
        # Row numbers are how the menu has always been driven; typing "12"
        # must stay a row address, not a search for the string "12".
        st = _state(["api", "web"])
        _keys(st, "1", "2")
        assert st.query == "12"
        assert not st.filtering
        assert st.visible() == [0, 1]

    def test_a_reserved_command_does_not_filter(self):
        # ...so `q` is still Quit even with a project called `queue-worker`.
        st = _state(["queue-worker"], commands=frozenset({"q"}))
        _keys(st, "q")
        assert not st.filtering
        assert st.visible() == [0]

    def test_a_letter_enters_filter_mode(self):
        st = _state(["api", "web"])
        _keys(st, "w")
        assert st.filtering
        assert st.visible() == [1]

    def test_a_command_letter_plus_more_is_a_filter_again(self):
        st = _state(["queue-worker"], commands=frozenset({"q"}))
        _keys(st, "q", "u")
        assert st.filtering
        assert st.visible() == [0]


class TestEnterKeepsTheOldContract:
    def test_bare_enter_yields_the_empty_text_the_caller_defaults_from(self):
        got = _keys(_state(["api", "web"]), picker.ENTER)
        assert got == picker.PickerResult(picker.TEXT, "")

    def test_digits_then_enter_yield_that_text(self):
        got = _keys(_state(["api", "web"]), "1", "2", picker.ENTER)
        assert got == picker.PickerResult(picker.TEXT, "12")

    def test_a_command_then_enter_yields_that_text(self):
        got = _keys(
            _state(["queue-worker"], commands=frozenset({"q"})), "q", picker.ENTER
        )
        assert got == picker.PickerResult(picker.TEXT, "q")

    def test_a_filter_then_enter_selects_the_best_match(self):
        got = _keys(_state(["api", "web-app", "webby"]), "w", "e", picker.ENTER)
        assert got == picker.PickerResult(picker.SELECT, "2")

    def test_enter_with_no_matches_falls_back_to_text(self):
        st = _state(["api", "web"])
        got = _keys(st, "z", "z", picker.ENTER)
        assert got == picker.PickerResult(picker.TEXT, "zz")
        assert st.visible() == []


class TestArrowNavigation:
    def test_down_then_enter_takes_the_second_row(self):
        got = _keys(_state(["api", "web", "docs"]), picker.DOWN, picker.ENTER)
        assert got == picker.PickerResult(picker.SELECT, "2")

    def test_up_from_the_top_wraps_to_the_bottom(self):
        got = _keys(_state(["api", "web", "docs"]), picker.UP, picker.ENTER)
        assert got == picker.PickerResult(picker.SELECT, "3")

    def test_down_past_the_end_wraps_to_the_top(self):
        got = _keys(
            _state(["api", "web"]), picker.DOWN, picker.DOWN, picker.DOWN, picker.ENTER
        )
        assert got == picker.PickerResult(picker.SELECT, "2")

    def test_arrows_move_within_the_filtered_view_only(self):
        st = _state(["api", "web-app", "docs", "webby"])
        got = _keys(st, "w", "e", "b", picker.DOWN, picker.ENTER)
        assert got == picker.PickerResult(picker.SELECT, "4")

    def test_arrows_on_an_empty_filtered_view_do_nothing(self):
        st = _state(["api"])
        _keys(st, "z", picker.DOWN)
        assert st.highlighted() is None
        assert not st.moved

    def test_typing_after_an_arrow_re_aims_at_the_new_best_match(self):
        st = _state(["api", "web-app", "webby"])
        got = _keys(st, picker.DOWN, picker.DOWN, "w", "e", "b", picker.ENTER)
        assert got == picker.PickerResult(picker.SELECT, "2")


class TestEscapeAndBackspace:
    def test_backspace_shortens_the_query(self):
        st = _state(["api", "web"])
        _keys(st, "w", "e", picker.BACKSPACE)
        assert st.query == "w"

    def test_backspace_on_an_empty_query_is_harmless(self):
        st = _state(["api"])
        _keys(st, picker.BACKSPACE)
        assert st.query == ""

    def test_backspacing_back_to_empty_restores_the_default_enter(self):
        st = _state(["api", "web"])
        got = _keys(st, "w", picker.BACKSPACE, picker.ENTER)
        assert got == picker.PickerResult(picker.TEXT, "")

    def test_escape_clears_a_query_without_committing(self):
        st = _state(["api", "web"])
        assert _keys(st, "w", "e", picker.ESC) is None
        assert st.query == "" and not st.filtering

    def test_escape_on_an_empty_query_cancels(self):
        got = _keys(_state(["api"]), picker.ESC)
        assert got == picker.PickerResult(picker.CANCEL, "")

    def test_escape_also_forgets_arrow_movement(self):
        st = _state(["api", "web"])
        _keys(st, "w", picker.DOWN, picker.ESC)
        got = _keys(st, picker.ENTER)
        assert got == picker.PickerResult(picker.TEXT, "")


class TestItemKeysAreStableUnderFiltering:
    def test_a_filtered_row_keeps_its_printed_number(self):
        # The number next to a row is its identity, so a filtered list is still
        # addressable by the digits the user can see.
        st = _state(["api", "web", "docs"])
        _keys(st, "d", "o")
        assert [st.items[i].key for i in st.visible()] == ["3"]

    def test_the_haystack_can_differ_from_the_label(self):
        st = picker.PickerState(
            [
                picker.PickerItem(key="1", label="Open the widget service"),
                picker.PickerItem(key="2", label="Something else", haystack="widget"),
            ]
        )
        _keys(st, "w", "i", "d")
        # Item 2's haystack is a prefix match; item 1's label is a boundary one.
        assert st.visible() == [1, 0]


class TestKeyDecoding:
    @pytest.mark.parametrize(
        ("char", "token"),
        [
            ("\r", picker.ENTER),
            ("\n", picker.ENTER),
            ("\x7f", picker.BACKSPACE),
            ("\x08", picker.BACKSPACE),
            ("\x1b", picker.ESC),
            ("\x10", picker.UP),
            ("\x0e", picker.DOWN),
            ("a", "a"),
            ("Z", "Z"),
            ("-", "-"),
            (" ", " "),
            ("\t", picker.TAB),
            ("\x01", picker.CTRL_A),
            ("\x00", picker.IGNORED),
        ],
    )
    def test_plain_characters_map_to_tokens(self, char, token):
        assert picker._classify(char) == token

    def test_ctrl_c_raises_keyboard_interrupt(self):
        with pytest.raises(KeyboardInterrupt):
            picker._classify("\x03")

    def test_windows_arrow_prefixes_decode_to_arrows(self):
        assert picker._WIN_SPECIAL["H"] == picker.UP
        assert picker._WIN_SPECIAL["P"] == picker.DOWN

    def test_posix_csi_finals_decode_to_arrows(self):
        assert picker._CSI_SPECIAL["A"] == picker.UP
        assert picker._CSI_SPECIAL["B"] == picker.DOWN

    def test_an_ignored_key_changes_nothing(self):
        st = _state(["api"])
        assert st.press(picker.IGNORED) is None
        assert st.query == "" and not st.moved

    @pytest.mark.parametrize("token", [picker.TAB, picker.BTAB, picker.CTRL_A])
    def test_section_and_select_all_keys_do_nothing_on_a_one_section_list(self, token):
        # Ctrl+A is the checklist's; Tab has no second section to jump to.
        st = _state(["api", "web"])
        assert st.press(token) is None
        assert st.query == "" and not st.moved and st.highlight == 0

    @pytest.mark.parametrize(
        ("intro", "params", "final", "token"),
        [
            ("[", "", "A", picker.UP),
            ("[", "", "B", picker.DOWN),
            ("[", "", "H", picker.HOME),
            ("[", "", "F", picker.END),
            ("[", "", "Z", picker.BTAB),
            ("[", "5", "~", picker.PGUP),
            ("[", "6", "~", picker.PGDN),
            ("[", "1", "~", picker.HOME),
            ("[", "4", "~", picker.END),
            ("[", "1;5", "A", picker.UP),  # Ctrl+Up is still Up
            ("[", "5;5", "~", picker.PGUP),
            ("O", "", "H", picker.HOME),  # application-cursor mode
            ("O", "", "B", picker.DOWN),
            ("[", "3", "~", picker.IGNORED),  # Delete: not bound
            ("[", "", "x", picker.IGNORED),
        ],
    )
    def test_posix_escape_sequences_decode(self, intro, params, final, token):
        assert picker.decode_escape(intro, params, final) == token

    @pytest.mark.parametrize(
        ("codes", "token"),
        [
            (["\xe0", "H"], picker.UP),
            (["\xe0", "P"], picker.DOWN),
            (["\xe0", "I"], picker.PGUP),
            (["\xe0", "Q"], picker.PGDN),
            (["\xe0", "G"], picker.HOME),
            (["\xe0", "O"], picker.END),
            (["\x00", "\x0f"], picker.BTAB),  # Shift+Tab
            (["\t"], picker.TAB),
            (["\x01"], picker.CTRL_A),
            (["\xe0", "S"], picker.IGNORED),  # Delete: not bound
        ],
    )
    def test_windows_console_codes_decode(self, monkeypatch, codes, token):
        feed = iter(codes)
        fake = types.SimpleNamespace(getwch=lambda: next(feed), kbhit=lambda: False)
        monkeypatch.setitem(sys.modules, "msvcrt", fake)
        monkeypatch.setattr(sys, "platform", "win32")

        assert picker._read_key_windows() == token


class TestReadCharIsUnbuffered:
    """`read_char` must take bytes off the DESCRIPTOR, never through a
    TextIOWrapper: the POSIX arrow decoder asks `select` whether more of an
    escape sequence is pending, and a buffered read would have already swallowed
    it -- turning an arrow into a lone Esc followed by two typed characters.
    A real pipe stands in for the terminal here (os.read behaves the same on
    both), so this runs on every OS.
    """

    def _pipe(self, payload: bytes):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, payload)
        os.close(write_fd)
        return read_fd

    def test_one_ascii_character_at_a_time(self):
        fd = self._pipe(b"ab")
        try:
            assert picker.read_char(fd) == "a"
            assert picker.read_char(fd) == "b"
        finally:
            os.close(fd)

    def test_an_escape_sequence_is_not_over_read(self):
        # The whole point: the tail must still be ON the descriptor afterwards.
        fd = self._pipe(b"\x1b[B")
        try:
            assert picker.read_char(fd) == "\x1b"
            assert os.read(fd, 2) == b"[B"
        finally:
            os.close(fd)

    def test_a_multibyte_character_is_drained_whole(self):
        fd = self._pipe("é!".encode())
        try:
            assert picker.read_char(fd) == "é"
            assert picker.read_char(fd) == "!"
        finally:
            os.close(fd)

    def test_end_of_stream_is_empty(self):
        fd = self._pipe(b"")
        try:
            assert picker.read_char(fd) == ""
        finally:
            os.close(fd)

    def test_a_stray_continuation_byte_does_not_hang(self):
        fd = self._pipe(b"\x80")
        try:
            assert picker.read_char(fd) == "�"
        finally:
            os.close(fd)


class TestRawModeGate:
    def test_a_non_tty_stdin_is_never_raw(self, monkeypatch):
        monkeypatch.setattr(picker.sys.stdin, "isatty", lambda: False, raising=False)
        assert picker.raw_mode_available() is False

    def test_a_stdin_that_cannot_answer_isatty_is_never_raw(self, monkeypatch):
        class _Broken:
            def isatty(self):
                raise ValueError("detached")

        monkeypatch.setattr(picker.sys, "stdin", _Broken())
        assert picker.raw_mode_available() is False

    def _ttys(self, monkeypatch, *, stdin=True, stdout=True, console=True):
        monkeypatch.setattr(picker.sys.stdin, "isatty", lambda: stdin, raising=False)
        monkeypatch.setattr(picker.sys.stdout, "isatty", lambda: stdout, raising=False)
        monkeypatch.setattr(picker.console, "stdin_is_console", lambda: console)

    def test_a_real_tty_with_the_os_module_present_is_raw(self, monkeypatch):
        self._ttys(monkeypatch)
        assert picker.raw_mode_available() is True

    def test_a_tty_that_is_not_a_console_is_never_raw(self, monkeypatch):
        self._ttys(monkeypatch, console=False)
        assert picker.raw_mode_available() is False

    def test_a_captured_stdout_is_never_raw(self, monkeypatch):
        self._ttys(monkeypatch, stdout=False)
        assert picker.raw_mode_available() is False

    @pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NEW_CONSOLE")
    def test_a_console_owning_parent_capturing_a_child_is_never_raw(self, tmp_path):
        """The Windows e2e shape that hung v3.19.0's ``--go``: the PARENT owns
        a console (so the child inherits a real console stdin that passes
        ``GetConsoleMode``) but captures the child's stdout."""
        out = tmp_path / "out.txt"
        parent = tmp_path / "parent.py"
        probe = "from magent.cli import picker; print(picker.raw_mode_available())"
        parent.write_text(
            "import subprocess, sys\n"
            f"r = subprocess.run([sys.executable, '-c', {probe!r}],"
            " capture_output=True, text=True, timeout=60)\n"
            f"open({str(out)!r}, 'w').write(r.stdout + r.stderr)\n",
            encoding="utf-8",
        )
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE: a real console, never a visible window
        subprocess.run(
            [sys.executable, str(parent)],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=si,
            timeout=90,
            check=True,
        )
        assert out.read_text(encoding="utf-8").strip() == "False"

    def test_a_null_device_stdin_is_never_raw(self):
        """Windows' ``isatty()`` says True for NUL; the raw loop would then
        block forever on ``getwch`` (v3.19.0 hung every Windows CI ``--go``).
        A REAL child with ``stdin=DEVNULL`` -- the exact CI/scheduler shape."""
        probe = "from magent.cli import picker; print(picker.raw_mode_available())"
        r = subprocess.run(
            [sys.executable, "-c", probe],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert r.stdout.strip() == "False"


class TestPainting:
    def _paint(self, st, **kw):
        import click.testing

        runner = click.testing.CliRunner()
        with runner.isolation() as out:
            picker.paint(st, lambda: None, **kw)
            raw = out[0].getvalue().decode("utf-8", "replace")
        return raw.replace("\r\n", "\n")

    def test_the_unfiltered_paint_carries_every_row_unmarked(self):
        text = self._paint(_state(["api", "web"]))
        assert "api" in text and "web" in text
        assert ">" not in text

    def test_a_filter_marks_the_best_match_and_drops_the_rest(self):
        st = _state(["api", "web"])
        _keys(st, "w")
        text = self._paint(st)
        assert "> 2   web" in text
        assert "api" not in text

    def test_an_arrow_marks_the_row_even_with_no_query(self):
        st = _state(["api", "web"])
        _keys(st, picker.DOWN)
        text = self._paint(st)
        assert "> 2   web" in text
        assert "api" in text  # nothing is filtered out

    def test_no_match_says_so(self):
        st = _state(["api"])
        _keys(st, "z", "z")
        assert "no match for" in self._paint(st)

    def test_gaps_render_only_in_the_unfiltered_view(self):
        st = picker.PickerState(
            [
                picker.PickerItem(key="1", label="first"),
                picker.PickerItem(key="q", label="quaxly", gap_before=True),
            ]
        )
        assert "\n\n" in self._paint(st)
        _keys(st, "q", "u")
        assert "\n\n" not in self._paint(st).rstrip("\n")

    def test_the_prompt_echoes_the_query(self):
        st = _state(["api"])
        _keys(st, "a", "p")
        assert "  > ap" in self._paint(st, prompt="  > ")


def _many(n):
    return _state([f"session-{i:02d}" for i in range(1, n + 1)])


def _sectioned():
    return picker.PickerState(
        [
            picker.PickerItem(key="1", label="api"),
            picker.PickerItem(key="2", label="web"),
            picker.PickerItem(key="e", label="edit", gap_before=True),
            picker.PickerItem(key="q", label="quit", gap_before=True),
        ]
    )


class TestPageKeys:
    def test_pgdn_and_pgup_move_by_a_page_and_clamp(self):
        st = _many(30)
        st.page = 10
        _keys(st, picker.PGDN)
        assert (st.highlight, st.moved) == (10, True)
        _keys(st, picker.PGDN, picker.PGDN, picker.PGDN)
        assert st.highlight == 29  # clamped, never wrapped
        _keys(st, picker.PGUP)
        assert st.highlight == 19
        _keys(st, picker.PGUP, picker.PGUP, picker.PGUP)
        assert st.highlight == 0

    def test_home_and_end_go_to_the_ends(self):
        st = _many(30)
        _keys(st, picker.END)
        assert (st.highlight, st.moved) == (29, True)
        _keys(st, picker.HOME)
        assert st.highlight == 0

    def test_end_then_enter_takes_the_last_row(self):
        st = _many(30)
        assert _keys(st, picker.END, picker.ENTER) == picker.PickerResult(
            picker.SELECT, "30"
        )

    def test_page_keys_walk_the_filtered_list(self):
        st = _many(30)
        _keys(st, "s", "e", "s", picker.END)
        assert st.highlighted() == 29

    def test_tab_walks_the_sections_and_wraps(self):
        st = _sectioned()
        _keys(st, picker.TAB)
        assert (st.highlight, st.moved) == (2, True)
        _keys(st, picker.TAB)
        assert st.highlight == 3
        _keys(st, picker.TAB)
        assert st.highlight == 0
        _keys(st, picker.BTAB)
        assert st.highlight == 3

    def test_a_filter_has_no_sections(self):
        st = _sectioned()
        _keys(st, "w", "e", picker.TAB)
        assert st.highlight == 0


class TestViewport:
    def _paint(self, st, rows, cols=80, header=lambda: None, **kw):
        import click.testing

        runner = click.testing.CliRunner()
        with runner.isolation() as out:
            picker.paint(st, header, size=(rows, cols), **kw)
            raw = out[0].getvalue().decode("utf-8", "replace")
        return raw.replace("\r\n", "\n")

    def test_a_list_that_fits_paints_exactly_as_without_a_size(self):
        import click.testing

        st = _sectioned()
        runner = click.testing.CliRunner()
        with runner.isolation() as out:
            picker.paint(st, lambda: None, hint="h", prompt="> ")
            plain = out[0].getvalue()
        with runner.isolation() as out:
            picker.paint(st, lambda: None, hint="h", prompt="> ", size=(40, 80))
            sized = out[0].getvalue()
        assert sized == plain

    def test_a_long_list_fits_the_terminal_and_counts_what_is_cut(self):
        st = _many(40)
        text = self._paint(st, rows=20, hint="h", prompt="> ")
        assert len(text.split("\n")) <= 19  # never the terminal's last row
        assert "session-01" in text
        assert "session-40" not in text
        assert "v " in text and " more" in text
        assert "^ " not in text

    def test_the_viewport_follows_the_highlight(self):
        st = _many(40)
        self._paint(st, rows=20)
        _keys(st, picker.END)
        text = self._paint(st, rows=20)
        assert "session-40" in text
        assert "session-01" not in text
        assert "^ " in text and "v " not in text

    def test_the_header_is_budgeted_for(self):
        def header():
            for i in range(8):
                click.echo(f"header line {i}")

        st = _many(40)
        bare = self._paint(st, rows=24)
        headed = self._paint(st, rows=24, header=header)
        assert sum("session-" in ln for ln in headed.split("\n")) == (
            sum("session-" in ln for ln in bare.split("\n")) - 8
        )
        assert len(headed.split("\n")) <= 23

    def test_a_wrapping_header_line_counts_as_the_lines_it_wraps_to(self):
        def header():
            click.echo("x" * 100)  # two lines at 60 columns

        assert picker.printed_height(header, 60) == 2
        assert picker.printed_height(header, 200) == 1

    def test_pgdn_moves_by_what_the_viewport_shows(self):
        st = _many(40)
        self._paint(st, rows=20)
        page = st.page
        assert 1 < page < 20
        _keys(st, picker.PGDN)
        assert st.highlight == page

    def test_the_line_input_path_is_never_cut(self):
        import click.testing

        st = _many(40)
        runner = click.testing.CliRunner()
        with runner.isolation() as out:
            picker.show(st.items, lambda: None)
            text = out[0].getvalue().decode("utf-8", "replace")
        assert "session-01" in text and "session-40" in text
        assert " more" not in text


class TestSharedViewport:
    def test_the_checklist_scrolls_with_the_pickers_viewport(self):
        from magent.cli import checklist

        assert checklist.Line is picker.Line
        assert checklist.scroll_top is picker.scroll_top
        assert checklist.hidden_rows is picker.hidden_rows


# -- content search behind the rows -------------------------------------------


def _paint_text(st, **kw):
    import click.testing

    runner = click.testing.CliRunner()
    with runner.isolation() as out:
        picker.paint(st, lambda: None, **kw)
        raw = out[0].getvalue().decode("utf-8", "replace")
    return raw.replace("\r\n", "\n")


class TestContentHits:
    def _typed(self, labels, query, hits):
        st = _state(labels)
        _keys(st, *query)
        st.found(st.query, hits)
        return st

    def test_found_rows_come_after_every_name_match(self):
        st = self._typed(
            ["api", "web", "webdocs", "billing"], "web", [("4", "s4"), ("2", "s2")]
        )
        # 2 and 3 match by name (prefix tier, config order); 4 only by content.
        assert st.visible() == [1, 2, 3]
        assert st.found_only() == {3: "s4"}

    def test_found_rows_keep_the_search_order(self):
        st = self._typed(["api", "web", "docs", "ops"], "zz", [("4", "a"), ("1", "b")])
        assert st.visible() == [3, 0]

    def test_a_key_no_row_carries_is_dropped(self):
        st = self._typed(["api"], "zz", [("9", "ghost"), ("1", "real")])
        assert st.visible() == [0]

    def test_changing_the_query_retires_the_hits(self):
        st = self._typed(["api", "web"], "zz", [("1", "s")])
        assert st.visible() == [0]
        _keys(st, "z")
        assert st.visible() == []
        assert st.search_due()

    def test_an_empty_query_digits_and_commands_never_search(self):
        st = picker.PickerState(
            [
                picker.PickerItem(key="1", label="api"),
                picker.PickerItem(key="q", label="Back"),
            ],
            commands=frozenset({"q"}),
        )
        assert not st.search_due()
        for typed in ("1", "12", "q", "a"):
            st = picker.PickerState(list(st.items), commands=frozenset({"q"}))
            _keys(st, *typed)
            assert not st.search_due(), typed
        _keys(st, "p")
        assert st.search_due()

    def test_enter_takes_a_found_row_like_any_other(self):
        st = self._typed(["api", "web"], "zz", [("2", "s")])
        assert _keys(st, picker.ENTER) == picker.PickerResult(picker.SELECT, "2")

    def test_hits_never_touch_the_unfiltered_list(self):
        st = _state(["api", "web"])
        before = _paint_text(st, hint="h", prompt="> ")
        st.found("", [("2", "snippet")])
        st.hits_for = st.query
        assert st.visible() == [0, 1]
        assert _paint_text(st, hint="h", prompt="> ") == before


class TestPaintingFoundRows:
    def test_a_found_row_sits_under_the_heading_with_its_snippet(self):
        st = _state(["api", "web", "billing"])
        _keys(st, "w", "e")
        st.found(st.query, [("3", "the stripe webhook keeps failing")])
        text = _paint_text(st, size=(40, 100))
        lines = text.split("\n")
        head = next(i for i, ln in enumerate(lines) if picker.FOUND_HEADING in ln)
        assert "web" in "\n".join(lines[:head])
        assert "billing" in lines[head + 1]
        assert "the stripe webhook keeps failing" in lines[head + 1]
        # A name match carries no snippet.
        assert "stripe" not in "\n".join(lines[:head])

    def test_a_long_snippet_is_cut_to_the_line(self):
        st = _state(["api", "billing"])
        _keys(st, "z", "z")
        st.found(st.query, [("2", "word " * 100)])
        text = _paint_text(st, size=(40, 60))
        row = next(ln for ln in text.split("\n") if "billing" in ln)
        assert len(row) <= 59
        assert row.endswith("...")

    def test_the_note_prints_under_the_hint(self):
        st = _state(["api"])
        text = _paint_text(st, hint="h", note="building")
        assert text.split("\n").index("  building") == text.split("\n").index("  h") + 1


class TestPickSearchesWhenTypingPauses:
    def _run(self, monkeypatch, keys, *, waiting, labels=("api", "web", "billing")):
        """Drive ``pick`` with scripted keys; ``waiting`` answers each
        ``key_waiting`` call in turn (True = the next key is already there)."""
        feed = iter(keys)
        waits = iter(waiting)
        searched: list[str] = []
        monkeypatch.setattr(picker, "read_key", lambda: next(feed))
        monkeypatch.setattr(picker, "key_waiting", lambda timeout_s: next(waits))
        monkeypatch.setattr(picker, "terminal_size", lambda: (40, 100))
        monkeypatch.setattr(picker.click, "clear", lambda: None)
        # key_session reads sys.stdin.fileno() on POSIX; pytest's captured
        # stdin has none.
        monkeypatch.setattr(picker, "key_session", contextlib.nullcontext)
        items = [picker.PickerItem(str(i), n) for i, n in enumerate(labels, 1)]

        def _content(query):
            searched.append(query)
            return [("3", f"said {query}")]

        result = picker.pick(
            items, lambda: None, prompt="> ", content=_content, note=lambda: ""
        )
        return result, searched

    def test_a_burst_of_keys_searches_once(self, monkeypatch, capsys):
        # "x" paints at once (one char never searches); "xy" finds "z" already
        # waiting; "xyz" waits out the pause, searches, paints; Enter takes
        # the one row found.
        result, searched = self._run(
            monkeypatch,
            ["x", "y", "z", picker.ENTER],
            waiting=[True, False],
        )
        assert searched == ["xyz"]
        assert result == picker.PickerResult(picker.SELECT, "3")
        assert "said xyz" in capsys.readouterr().out

    def test_no_query_means_no_search(self, monkeypatch):
        result, searched = self._run(monkeypatch, ["2", picker.ENTER], waiting=[])
        assert searched == []
        assert result == picker.PickerResult(picker.TEXT, "2")

    def test_enter_while_still_typing_commits_without_a_search(self, monkeypatch):
        result, searched = self._run(
            monkeypatch, ["w", "e", picker.ENTER], waiting=[True]
        )
        assert searched == []
        assert result == picker.PickerResult(picker.SELECT, "2")


class TestKeyWaiting:
    def test_a_pushed_back_key_is_waiting(self, monkeypatch):
        monkeypatch.setattr(picker, "_PENDING", ["x"])
        assert picker.key_waiting(0)
