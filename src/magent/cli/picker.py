"""The ONE type-to-filter list picker: fuzzy ranking, a key-driven state
machine, and the raw-key terminal loop that drives them.

Every interactive list magent asks you to choose from goes through here -- the
main menu, its group submenu, and the psmux session switcher -- so the three
cannot drift into three different ideas of what typing a project name means.

Three properties are load-bearing, in this order:

**The ranking is deterministic.** ``rank`` is pure, stdlib-only and total:
case-insensitive, prefix above word-boundary above substring above in-order
subsequence, and ties broken by the caller's original order and nothing else.
No timestamps, no frecency, no locale. A picker that reorders itself between
two identical keystrokes is a picker you cannot pin, and this one is pinned
exhaustively in ``tests/unit/test_picker.py``.

**The raw-key mode is gated on a REAL terminal.** ``raw_mode_available``
asks ``console.human_at_console()`` -- the one "a person is typing here" check,
which on Windows also tells a real console from the NUL device that
``isatty()`` cannot. Off a terminal -- a pipe, a script, Click's ``CliRunner`` -- callers keep
their existing line-based ``click.prompt`` untouched, byte for byte. That is
not politeness: the whole non-interactive surface of this product (and most of
its test suite) types lines, and a raw-mode read there would block on a
console that does not exist.

**An empty query is today's menu.** Nothing filters, nothing is highlighted,
the rows render through ``ui._menu_item`` exactly as they always have, digits
still address rows by their printed number, and a bare Enter still falls
through to the caller's default. Filter mode begins only when you type
something that is neither a row number nor one of the caller's single-key
commands (``q``, ``a``, ``n``, ...) -- so ``q`` is still Quit even when a
project called ``queue-worker`` is on screen. Arrow keys are the other entry
point: once you have moved the highlight, Enter takes what is highlighted
rather than the default.

Rendering is a full repaint per keystroke (``click.clear`` + rows), not a
cursor-arithmetic patch: ConPTY and every POSIX terminal agree on what a
repaint means, and the result stays plain text once ANSI is stripped -- which
is exactly what the real-PTY tier asserts against.

**The raw-key frame always fits.** A list taller than the terminal scrolls
inside a viewport that keeps the highlighted row on screen, with ``^ N more`` /
``v N more`` where rows are cut off, so a long session list never needs the
terminal zoomed out. A list that fits paints exactly as it always has. PgUp,
PgDn, Home and End move by page or to the ends; Tab and Shift+Tab jump between
the list's sections (its ``gap_before`` groups). The viewport helpers (``Line``,
``scroll_top``, ``hidden_rows``) are the same ones the ``--go`` checklist
scrolls with. The line-input path (``show``) is never cut: off a raw terminal
the user scrolls their own scrollback.

**A caller may also search behind the rows.** ``pick``'s optional ``content``
callback answers a query with rows found by something other than their label
(the session picker: what was said in the session's conversations). Those rows
come AFTER every name match, under a heading, each with a one-line snippet. It
runs only for a filtering query of ``MIN_SEARCH_CHARS`` or more, and only once
typing pauses for ``SEARCH_DEBOUNCE_S`` -- keys typed meanwhile are applied
without a repaint, so a fast typist is never held up by a search. An empty
query, a row number and a command key never reach it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import click

from magent import console
from magent.cli.ui import _menu_item
from magent.style import style

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence

# What a viewport falls back to when the terminal cannot say how big it is.
_DEFAULT_SIZE = (80, 24)
# The fewest list lines a cramped terminal still shows.
_MIN_BODY = 3
# Content search (``pick``'s ``content``): the shortest query it is asked for,
# how long typing must pause before it runs, the heading over its rows, and
# the fewest characters of snippet worth showing beside a row.
MIN_SEARCH_CHARS = 2
SEARCH_DEBOUNCE_S = 0.15
FOUND_HEADING = "said in a conversation"
_MIN_SNIPPET = 12

# -- ranking ------------------------------------------------------------------

# Match quality, best first. Values are compared, never displayed.
PREFIX = 0
BOUNDARY = 1
SUBSTRING = 2
SUBSEQUENCE = 3
NO_MATCH = 4


def _boundary_at(text: str, pos: int) -> bool:
    """True if ``pos`` starts a word in ``text``.

    A word starts at index 0, after any non-alphanumeric character (``-``,
    ``_``, ``.``, ``/``, a space) or at a lower-to-upper camelCase seam. That
    covers every shape a project name takes in a magent config.
    """
    if pos <= 0:
        return True
    prev = text[pos - 1]
    if not prev.isalnum():
        return True
    return prev.islower() and text[pos].isupper()


def _is_subsequence(needle: str, haystack: str) -> bool:
    """True if every character of ``needle`` appears in ``haystack``, in order."""
    it = iter(haystack)
    return all(ch in it for ch in needle)


def match_tier(query: str, candidate: str) -> int:
    """How well ``candidate`` matches ``query`` -- one of the tier constants.

    Case-insensitive. An empty query matches everything at the best tier, so
    ``rank`` degenerates to "the list, in order", which is the no-filter state.
    """
    q = query.strip().lower()
    if not q:
        return PREFIX
    low = candidate.lower()
    # Boundary detection reads the ORIGINAL text (camelCase needs the case),
    # which is only index-aligned with the lowered copy when lowering did not
    # change the length -- a handful of non-ASCII characters expand. Fall back
    # to the lowered text there rather than index into the wrong string.
    ref = candidate if len(low) == len(candidate) else low
    if low.startswith(q):
        return PREFIX
    best = NO_MATCH
    pos = low.find(q)
    while pos >= 0:
        best = min(best, BOUNDARY if _boundary_at(ref, pos) else SUBSTRING)
        if best == BOUNDARY:
            return BOUNDARY
        pos = low.find(q, pos + 1)
    if best < NO_MATCH:
        return best
    return SUBSEQUENCE if _is_subsequence(q, low) else NO_MATCH


def rank(query: str, candidates: Sequence[str]) -> list[int]:
    """Indices of the candidates matching ``query``, best match first.

    Sorted by ``(tier, original index)`` and by nothing else -- a tie is broken
    by the order the caller passed, so the same query over the same list always
    produces the same list.
    """
    if not query.strip():
        return list(range(len(candidates)))
    scored = [
        (tier, i)
        for i, c in enumerate(candidates)
        if (tier := match_tier(query, c)) < NO_MATCH
    ]
    scored.sort()
    return [i for _, i in scored]


# -- keys ---------------------------------------------------------------------

UP = "up"
DOWN = "down"
ENTER = "enter"
BACKSPACE = "backspace"
ESC = "esc"
# Navigation keys the single-select picker has no use for (it ignores any
# multi-character token it does not know); the multi-select checklist does.
PGUP = "pgup"
PGDN = "pgdn"
HOME = "home"
END = "end"
TAB = "tab"
BTAB = "btab"
CTRL_A = "ctrl-a"
IGNORED = ""

# The console-mode escape prefixes Windows uses for a special key: the NEXT
# read carries the key code itself. Shift+Tab is `\x00` then `\x0f`.
_WIN_PREFIXES = ("\x00", "\xe0")
_WIN_SPECIAL = {
    "H": UP,
    "P": DOWN,
    "I": PGUP,
    "Q": PGDN,
    "G": HOME,
    "O": END,
    "\x0f": BTAB,
}
# ESC [ <final> on POSIX (and anything ConPTY passes through verbatim); the
# same finals follow ESC O in application-cursor mode.
_CSI_SPECIAL = {"A": UP, "B": DOWN, "H": HOME, "F": END, "Z": BTAB}
# ESC [ <n> ~ : the VT220 numbered keys.
_CSI_TILDE = {"1": HOME, "7": HOME, "4": END, "8": END, "5": PGUP, "6": PGDN}
# Ctrl+P / Ctrl+N: the readline-shaped aliases. They are single bytes, so they
# survive every terminal layer that might swallow or re-encode an arrow's
# escape sequence -- which is why the real-PTY tier can drive navigation on
# Windows at all.
_CTRL_ALIASES = {"\x10": UP, "\x0e": DOWN}

# How long to wait for the rest of an escape sequence before calling a lone
# ESC a lone ESC. Generous for a local terminal, invisible to a human.
_ESC_TAIL_S = 0.05


def _classify(ch: str) -> str:
    """Map one plain character to a key token (or IGNORED)."""
    if ch in ("\r", "\n"):
        return ENTER
    if ch in ("\x7f", "\x08"):
        return BACKSPACE
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch in _CTRL_ALIASES:
        return _CTRL_ALIASES[ch]
    if ch == "\t":
        return TAB
    if ch == "\x01":
        return CTRL_A
    if ch == "\x1b":
        return ESC
    if ch >= " " and ch != "\x7f":
        return ch
    return IGNORED


def _read_key_windows() -> str:
    # The platform gate is the caller's; repeating it here is what lets the
    # type checker prove the win-only import away on POSIX (same shape as
    # cli/watch.py's keypress poll).
    if sys.platform != "win32":
        return IGNORED
    import msvcrt  # win-only stdlib module

    ch = msvcrt.getwch()
    if ch in _WIN_PREFIXES:
        return _WIN_SPECIAL.get(msvcrt.getwch(), IGNORED)
    if ch == "\r":
        # A pasted / programmatically-typed line arrives as CRLF, and the
        # trailing LF would otherwise land on the NEXT prompt as a second
        # Enter -- taking that prompt's default without anyone pressing a key.
        # A human's Enter is a bare CR, so nothing is waiting and nothing is
        # eaten.
        if msvcrt.kbhit():
            nxt = msvcrt.getwch()
            if nxt != "\n":
                return _pushback(nxt)
        return ENTER
    return _classify(ch)


_PENDING: list[str] = []


def _pushback(ch: str) -> str:
    """Queue a character read one too early, and answer ENTER for the CR that
    caused the over-read."""
    _PENDING.append(ch)
    return ENTER


def read_char(fd: int) -> str:
    """One character straight off ``fd`` -- unbuffered, and UTF-8 aware.

    Deliberately ``os.read`` and NOT ``sys.stdin.read``: a TextIOWrapper reads
    a whole chunk into its own buffer, so an arrow's three bytes arrive
    together, the first is returned, and ``select`` on the file descriptor then
    reports NOTHING PENDING while ``[B`` sits in Python's buffer. The escape
    would be mistaken for a lone Esc and its tail replayed as two typed
    characters. Reading the descriptor directly keeps ``select``'s answer and
    the stream's contents the same thing.

    Multi-byte input is drained by the leading byte's own length rather than by
    guessing: a project name with an accent in it must not turn into three
    keystrokes.
    """
    first = os.read(fd, 1)
    if not first:
        return ""
    lead = first[0]
    if lead < 0x80:
        return chr(lead)
    if lead < 0xC0:  # stray continuation byte -- nothing coherent to build
        return first.decode("utf-8", "replace")
    width = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    buf = bytearray(first)
    while len(buf) < width:
        more = os.read(fd, width - len(buf))
        if not more:
            break
        buf += more
    return bytes(buf).decode("utf-8", "replace")


@contextlib.contextmanager
def key_session() -> Generator[None, None, None]:
    """Hold the terminal in cbreak for a WHOLE picker run, not per keystroke.

    The input mode used to be toggled around every single read -- raw for the
    keypress, cooked again for the repaint. That put a mode transition between
    every two keystrokes, and on macOS ``tcsetattr``'s ICANON toggle DISCARDS
    input queued across it (Linux preserves it): a key landing in the repaint
    gap -- a fast typist, a paste, the pty tier pressing Enter the instant the
    frame appeared -- simply vanished. The session-switcher pty test failed on
    exactly that Enter on every macOS CI run.

    cbreak rather than raw, so the repaints need no changes: ``OPOST``/``ONLCR``
    stay on (``click.echo``'s newlines still carry their carriage returns) and
    input ``ICRNL`` maps Enter's CR to LF, which ``_classify`` already accepts.
    ``ISIG`` stays on too, so Ctrl+C arrives as the same ``KeyboardInterrupt``
    the raw path re-created by hand. TCSANOW on entry and TCSADRAIN on exit --
    never TCSAFLUSH, which throws away pending keystrokes by design.

    Windows needs no mode at all (``msvcrt`` reads keys directly), and the
    non-tty path never gets here (``raw_mode_available`` gates every caller).
    """
    if sys.platform == "win32":
        yield
        return
    import termios
    import tty

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd, termios.TCSANOW)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _read_key_posix() -> str:
    # Mirror of the guard in ``_read_key_windows``: termios/tty do not exist on
    # Windows, and this half is only ever reached off it. The terminal is
    # already in cbreak -- ``pick`` holds ``key_session`` open around the whole
    # loop -- so this is a plain read plus escape-sequence decoding.
    if sys.platform == "win32":
        return IGNORED
    import select

    fd = sys.stdin.fileno()
    ch = read_char(fd)
    if ch != "\x1b":
        return _classify(ch)
    if not select.select([fd], [], [], _ESC_TAIL_S)[0]:
        return ESC
    intro = read_char(fd)
    if intro not in ("[", "O"):
        return IGNORED
    params = ""
    while True:
        if not select.select([fd], [], [], _ESC_TAIL_S)[0]:
            return IGNORED
        nxt = read_char(fd)
        if "@" <= nxt <= "~":  # the final byte ends the sequence
            return decode_escape(intro, params, nxt)
        params += nxt


def decode_escape(intro: str, params: str, final: str) -> str:
    """Key token for ``ESC <intro> <params> <final>`` (``intro`` is ``[`` for
    CSI, ``O`` for SS3). Modifier parameters (``1;5A``) are dropped: Ctrl+Up
    is still Up."""
    if final == "~" and intro == "[":
        return _CSI_TILDE.get(params.split(";")[0], IGNORED)
    return _CSI_SPECIAL.get(final, IGNORED)


def key_waiting(timeout_s: float) -> bool:
    """True when a keypress arrives within ``timeout_s`` (it is left unread
    for ``read_key``). The debounce behind ``pick``'s content search."""
    if _PENDING:
        return True
    if sys.platform == "win32":
        import msvcrt  # win-only stdlib module

        end = time.monotonic() + timeout_s
        while not msvcrt.kbhit():
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)
        return True
    import select

    return bool(select.select([sys.stdin.fileno()], [], [], timeout_s)[0])


def read_key() -> str:
    """Block for one keypress and return its key token or its character.

    Raises ``KeyboardInterrupt`` on Ctrl+C: raw mode turns off the terminal's
    own signal generation, so the interrupt has to be re-created here or Ctrl+C
    silently becomes a control character nobody handles.
    """
    if _PENDING:
        return _classify(_PENDING.pop(0))
    if sys.platform == "win32":
        return _read_key_windows()
    return _read_key_posix()


def raw_mode_available() -> bool:
    """True when a real terminal is on stdin AND on stdout AND this OS's
    raw-read module exists. Everything else -- pipes, NUL, ``CliRunner``,
    cron, ``magent --go > log.txt`` -- keeps the line-based prompt it has
    always had. stdout matters as much as stdin: with it captured, the list
    paints into a pipe nobody reads while the loop waits on a console key
    (measured: a pytest parent that owned a console hung every child
    ``--go --dry-run`` it captured). stdin is ``console.human_at_console``:
    on Windows NUL is a "tty", and the raw ``getwch`` loop would block
    forever on it (v3.19.0's ``--go`` checklist hung every Windows CI launch)."""
    try:
        if not sys.stdout.isatty():
            return False
    except (OSError, ValueError):
        return False
    module = "msvcrt" if sys.platform == "win32" else "termios"
    try:
        if importlib.util.find_spec(module) is None:
            return False
    except (ImportError, ValueError):
        return False
    return console.human_at_console()


# -- state --------------------------------------------------------------------

SELECT = "select"
TEXT = "text"
CANCEL = "cancel"


@dataclass(frozen=True)
class PickerItem:
    """One selectable row. ``key`` is what the caller gets back -- the printed
    row number, or the menu letter -- so a filtered list still addresses rows
    by the number next to them."""

    key: str
    label: str
    extra: str = ""
    key_fg: str = "cyan"
    # Reproduces the blank lines today's menus use to group their rows. Honored
    # only in the unfiltered view; a filtered list is compact by design.
    gap_before: bool = False
    # What ranking matches against, when that is not the visible label (a
    # session row's project name, say). Empty means "use the label".
    haystack: str = ""

    def target(self) -> str:
        return self.haystack or self.label


@dataclass(frozen=True)
class PickerResult:
    """``SELECT`` + the chosen item's key, ``TEXT`` + whatever was typed (the
    caller's existing branch logic owns it), or ``CANCEL``."""

    kind: str
    value: str


@dataclass
class PickerState:
    """The whole picker as a function of keystrokes -- no terminal involved, so
    the behaviour is unit-testable without a pty."""

    items: list[PickerItem]
    commands: frozenset[str] = frozenset()
    query: str = ""
    highlight: int = 0
    # Set by an arrow key. It is what makes Enter mean "take the highlighted
    # row" while the query is still empty, without disturbing the bare-Enter
    # default nobody has touched the highlight for.
    moved: bool = False
    # First visible LINE of the raw-key viewport and how many rows PgUp/PgDn
    # move. `paint` sets both from the terminal's size; the defaults are only
    # what a unit test sees.
    top: int = 0
    page: int = 10
    # Rows a caller's content search found: ``(item index, snippet)``, best
    # first. They answer ``hits_for`` only, so any change to the query retires
    # them until the next search.
    hits: tuple[tuple[int, str], ...] = ()
    hits_for: str | None = None

    @property
    def filtering(self) -> bool:
        """True once the query is something other than a row number or one of
        the caller's single-key commands."""
        q = self.query.strip().lower()
        return bool(q) and not q.isdigit() and q not in self.commands

    def visible(self) -> list[int]:
        """Item indices on screen, in display order: the name matches, then
        the rows only the content search found."""
        if not self.filtering:
            return list(range(len(self.items)))
        named = rank(self.query, [i.target() for i in self.items])
        return named + list(self.found_only(named))

    def found_only(self, named: list[int] | None = None) -> dict[int, str]:
        """``{item index: snippet}`` for rows the content search found that
        the name ranking did not (``named``, computed when not given), best
        first. Empty unless the hits answer the current query."""
        if not self.hits or not self.filtering or self.hits_for != self.query:
            return {}
        if named is None:
            named = rank(self.query, [i.target() for i in self.items])
        taken = set(named)
        out: dict[int, str] = {}
        for idx, snippet in self.hits:
            if idx not in taken and idx not in out:
                out[idx] = snippet
        return out

    def found(self, query: str, hits: Iterable[tuple[str, str]]) -> None:
        """Record a content search's answer for ``query``: ``(item key,
        snippet)`` pairs, best first. A key no row carries is dropped."""
        index = {item.key: i for i, item in enumerate(self.items)}
        self.hits = tuple((index[key], snip) for key, snip in hits if key in index)
        self.hits_for = query

    def search_due(self) -> bool:
        """True when the query is one to search behind the rows for and has
        not been searched yet."""
        return (
            self.filtering
            and len(self.query.strip()) >= MIN_SEARCH_CHARS
            and self.hits_for != self.query
        )

    def highlighted(self) -> int | None:
        """The item index Enter would take, or None when nothing matches."""
        vis = self.visible()
        if not vis:
            return None
        return vis[min(self.highlight, len(vis) - 1)]

    def _retype(self, query: str) -> None:
        """Any change to the query re-aims at the best match: the highlight
        goes back to the top and prior arrow movement is forgotten, so the
        row Enter takes is the one the new query recommends."""
        self.query = query
        self.highlight = 0
        self.moved = False
        self.top = 0

    def section_starts(self) -> list[int]:
        """Positions that begin a section: the first row and every row with a
        ``gap_before``. Empty under a filter, whose ranked list has no
        sections."""
        if self.filtering or not self.items:
            return []
        return [0] + [
            pos for pos, item in enumerate(self.items) if pos and item.gap_before
        ]

    def _move_to(self, pos: int) -> None:
        count = len(self.visible())
        if count:
            self.highlight = max(0, min(pos, count - 1))
            self.moved = True

    def _jump_section(self, forward: bool) -> None:
        starts = self.section_starts()
        if len(starts) < 2:
            return
        at = min(self.highlight, len(self.items) - 1)
        if forward:
            later = [p for p in starts if p > at]
            self.highlight = later[0] if later else starts[0]
        else:
            earlier = [p for p in starts if p < at]
            self.highlight = earlier[-1] if earlier else starts[-1]
        self.moved = True

    def press(self, key: str) -> PickerResult | None:
        """Apply one key. Returns a result when the picker is finished, else
        None (keep looping and repaint)."""
        if key == ENTER:
            idx = self.highlighted()
            if idx is not None and (self.filtering or self.moved):
                return PickerResult(SELECT, self.items[idx].key)
            return PickerResult(TEXT, self.query.strip())
        if key == ESC:
            if self.query:
                self._retype("")
                return None
            return PickerResult(CANCEL, "")
        if key == BACKSPACE:
            self._retype(self.query[:-1])
            return None
        if key in (UP, DOWN):
            vis = self.visible()
            if vis:
                step = -1 if key == UP else 1
                self.highlight = (min(self.highlight, len(vis) - 1) + step) % len(vis)
                self.moved = True
            return None
        if key in (PGUP, PGDN):
            at = min(self.highlight, max(0, len(self.visible()) - 1))
            self._move_to(at - self.page if key == PGUP else at + self.page)
            return None
        if key == HOME:
            self._move_to(0)
            return None
        if key == END:
            self._move_to(len(self.visible()) - 1)
            return None
        if key in (TAB, BTAB):
            self._jump_section(key == TAB)
            return None
        if len(key) == 1:
            self._retype(self.query + key)
        return None


# -- viewport -----------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """One line of a scrolling list: the row at position ``pos`` of the
    visible list, or a non-row line (``pos`` None) -- a section header or a
    gap -- carrying ``text``."""

    pos: int | None
    text: str = ""


def scroll_top(lines: Sequence[Line], cursor: int, height: int, top: int) -> int:
    """The viewport's first line, moved as little as possible to keep the
    cursor's row on screen. A section's first row also pulls the line above it
    in (its header, or its gap), so a Tab jump lands under what it jumped to."""
    at = next((n for n, line in enumerate(lines) if line.pos == cursor), 0)
    want = at - 1 if at > 0 and lines[at - 1].pos is None else at
    top = min(top, want)
    if at >= top + height:
        top = at - height + 1
    return max(0, min(top, max(0, len(lines) - height)))


def hidden_rows(lines: Sequence[Line], top: int, height: int) -> tuple[int, int]:
    """Rows (not headers or gaps) scrolled off above and below the viewport."""
    above = sum(1 for line in lines[:top] if line.pos is not None)
    below = sum(1 for line in lines[top + height :] if line.pos is not None)
    return above, below


def terminal_size() -> tuple[int, int]:
    """``(rows, columns)`` of the terminal right now."""
    size = shutil.get_terminal_size(_DEFAULT_SIZE)
    return size.lines, size.columns


def printed_height(render: Callable[[], None], cols: int) -> int:
    """How many terminal lines RENDER prints at ``cols`` wide, wrapping
    included -- measured by running it into a buffer, so a caller's header
    needs no second description of itself to be budgeted for."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render()
    lines = click.unstyle(buf.getvalue()).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    width = max(1, cols)
    return sum(max(1, -(-len(line) // width)) for line in lines)


def list_lines(state: PickerState) -> list[Line]:
    """The visible rows as lines, with a gap line before every
    ``gap_before`` row of the unfiltered view (a filtered list is compact),
    and a ``FOUND_HEADING`` line over the rows only a content search found."""
    lines: list[Line] = []
    visible = state.visible()
    found = state.found_only()
    first_found = len(visible) - len(found) if found else -1
    for pos, idx in enumerate(visible):
        if state.items[idx].gap_before and not state.filtering:
            lines.append(Line(None))
        if pos == first_found:
            lines.append(Line(None, FOUND_HEADING))
        lines.append(Line(pos))
    return lines


def _with_snippet(item: PickerItem, snippet: str, cols: int) -> str:
    """``item.extra`` plus as much of ``snippet`` as fits the row's line."""
    used = 3 + len(item.key) + 3 + len(item.label) + len(click.unstyle(item.extra))
    room = cols - 1 - used - 2
    if room < _MIN_SNIPPET or not snippet:
        return item.extra
    if len(snippet) > room:
        snippet = snippet[: room - 3].rstrip() + "..."
    return f"{item.extra}  {style(snippet, dim=True)}"


# -- rendering ----------------------------------------------------------------

# ASCII only, deliberately: this line renders on legacy Windows code pages and
# inside psmux panes, and an ambiguous-width glyph has corrupted a magent status
# bar before.
HINT = "type to filter   up/down to move   enter to pick   esc to clear"


def paint(
    state: PickerState,
    render_header: Callable[[], None],
    *,
    hint: str = "",
    prompt: str = "",
    size: tuple[int, int] | None = None,
    note: str = "",
) -> None:
    """Repaint the whole list. Unhighlighted rows go through ``ui._menu_item``,
    the renderer today's menus already use, so the unfiltered first paint is
    the one users have always seen.

    ``size`` is the terminal's ``(rows, columns)``: given one, a list taller
    than what the header and footer leave scrolls in a viewport (see
    ``scroll_top``); without one -- the line-input path -- every row prints.
    ``note`` is one dim line under the hint (the caller's word on its content
    search), printed only when given."""
    click.clear()
    render_header()
    visible = state.visible()
    marked = state.highlighted() if (state.filtering or state.moved) else None
    snippets = state.found_only()
    cols = size[1] if size is not None else _DEFAULT_SIZE[0]
    lines = list_lines(state)
    top, height, below = 0, len(lines), 0
    if size is not None and visible:
        rows, cols = size
        # Under the list: the blank line, the hint, and the prompt's line
        # (which ends without a newline, so the frame never scrolls).
        tail = 1 + (1 if hint else 0) + (1 if note else 0) + 1
        room = rows - 1 - printed_height(render_header, cols) - tail
        if len(lines) > room:
            height = max(_MIN_BODY, room - 2)  # two lines for the counters
            state.page = max(1, height - 1)
            cursor = min(state.highlight, len(visible) - 1)
            state.top = top = scroll_top(lines, cursor, height, state.top)
            above, below = hidden_rows(lines, top, height)
            click.echo(f"  {style(f'^ {above} more', dim=True)}" if above else "")
    for line in lines[top : top + height]:
        if line.pos is None:
            click.echo(f"  {style(line.text, dim=True)}" if line.text else "")
            continue
        idx = visible[line.pos]
        item = state.items[idx]
        extra = item.extra
        if idx in snippets:
            extra = _with_snippet(item, snippets[idx], cols)
        if idx == marked:
            click.echo(
                f" {style('>', fg='green', bold=True)} "
                f"{style(item.key, fg=item.key_fg, bold=True)}   "
                f"{style(item.label, bold=True)}{extra}"
            )
        else:
            _menu_item(item.key, item.label, key_fg=item.key_fg, extra=extra)
    if height < len(lines):
        click.echo(f"  {style(f'v {below} more', dim=True)}" if below else "")
    if not visible:
        click.echo(
            f"   {style('no match for', dim=True)} {style(state.query, bold=True)}"
        )
    click.echo()
    if hint:
        click.echo(f"  {style(hint, dim=True)}")
    if note:
        click.echo(f"  {style(note, dim=True)}")
    if prompt:
        click.echo(f"{prompt}{state.query}", nl=False)


def show(items: Iterable[PickerItem], render_header: Callable[[], None]) -> None:
    """One unfiltered paint, for the line-input path. Same renderer as the raw
    loop's first frame, so the two input modes cannot show different lists."""
    paint(PickerState(list(items)), render_header)


def pick(
    items: Iterable[PickerItem],
    render_header: Callable[[], None],
    *,
    commands: Iterable[str] = (),
    prompt: str,
    hint: str = HINT,
    content: Callable[[str], Iterable[tuple[str, str]]] | None = None,
    note: Callable[[], str] | None = None,
) -> PickerResult:
    """Run the raw-key picker until the user commits. Callers must have checked
    ``raw_mode_available`` first.

    ``content`` searches behind the rows: given the typed query it returns
    ``(item key, snippet)`` pairs, best first, listed after the name matches.
    It is called only when ``PickerState.search_due`` and typing has paused
    for ``SEARCH_DEBOUNCE_S``, and must not raise. ``note`` is the caller's
    current word on that search, shown under the hint while filtering."""
    state = PickerState(list(items), frozenset(c.lower() for c in commands))
    # One key session for the whole run: entered BEFORE the first paint, so a
    # keystroke sent the moment that frame is visible has nowhere to be lost.
    with key_session():
        while True:
            if content is not None and state.search_due():
                if key_waiting(SEARCH_DEBOUNCE_S):
                    # Still typing: apply the key, skip this paint and search.
                    result = state.press(read_key())
                    if result is not None:
                        click.echo()
                        return result
                    continue
                state.found(state.query, content(state.query.strip()))
            size = terminal_size()
            said = note() if note is not None and state.filtering else ""
            paint(state, render_header, hint=hint, prompt=prompt, size=size, note=said)
            result = state.press(read_key())
            if result is not None:
                click.echo()
                return result
