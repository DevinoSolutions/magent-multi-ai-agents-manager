"""Drift-pin: .env.example keys ⇔ MagentEnv fields.

Same pattern as test_config_factory.py::TestExampleConfigMatchesFactory.
A new env var without an .env.example update = red gate.
"""

from __future__ import annotations

import codecs
import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from magent import cli, log, psmux
from magent import env as env_module
from magent.env import MagentEnv

if TYPE_CHECKING:
    from collections.abc import Iterator

_ROOT = Path(__file__).resolve().parents[2]
_ENV_EXAMPLE = _ROOT / ".env.example"


def _clear_magent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip every ambient MAGENT_* process var so tests start from a
    known-empty schema (conftest already isolates ENV_FILE to tmp_path)."""
    for key in list(os.environ):
        if key.upper().startswith("MAGENT_"):
            monkeypatch.delenv(key, raising=False)


def _example_keys() -> set[str]:
    """Parse commented-out MAGENT_* keys from .env.example."""
    keys: set[str] = set()
    for line in _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"#?\s*(MAGENT_\w+)\s*=", line)
        if m:
            keys.add(m.group(1))
    return keys


def _schema_keys() -> set[str]:
    """MAGENT_* env-var names implied by MagentEnv fields."""
    prefix = "MAGENT_"
    return {f"{prefix}{name.upper()}" for name in MagentEnv.model_fields}


class TestEnvExampleMatchesSchema:
    def test_example_keys_match_schema(self) -> None:
        example = _example_keys()
        schema = _schema_keys()
        assert example == schema, (
            f"Drift detected between .env.example and MagentEnv.\n"
            f"  In example but not schema: {example - schema}\n"
            f"  In schema but not example: {schema - example}"
        )

    def test_example_file_exists(self) -> None:
        assert _ENV_EXAMPLE.is_file(), ".env.example must be committed"

    @pytest.mark.parametrize("key", sorted(_schema_keys()))
    def test_each_schema_key_in_example(self, key: str) -> None:
        assert key in _example_keys(), f"{key} missing from .env.example"


class TestPsmuxChildEnv:
    """`spawn_child_env` strips the multiplexer's nesting markers.

    Live repro: running the menu inside a magent psmux window put
    PSMUX_SESSION/PSMUX_TARGET_SESSION/TMUX/TMUX_PANE in every child's
    environment, and psmux answered `new-session` with "sessions should be
    nested with care, unset PSMUX_SESSION to force" -- then exited 0 having
    created nothing. magent's sessions are siblings, never nested.
    """

    @pytest.mark.parametrize(
        "key",
        [
            "PSMUX_SESSION",
            "PSMUX_TARGET_SESSION",
            "PSMUX_CLAUDE_TEAMMATE_MODE",
            "TMUX",
            "TMUX_PANE",
        ],
    )
    def test_every_nesting_marker_is_removed(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        monkeypatch.setenv(key, "whatever")
        assert key not in env_module.spawn_child_env()

    @pytest.mark.parametrize("key", ["TMUX_TMPDIR", "PSMUX_TMPDIR"])
    def test_the_socket_dir_survives(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        """``*_TMPDIR`` is where the server's sockets live -- configuration for
        REACHING a server, not a claim to be running inside one.

        Caught by CI, not by review: the first cut stripped every ``TMUX*`` key,
        which took ``TMUX_TMPDIR`` with it. The browser-upload tier confines its
        real-tmux shim to a private socket dir, so every probe then looked in
        the default one, found no server, and answered dead -- the upload page
        rendered an empty project list and all three tests failed on locators.
        The same breaks any user who relocates their sockets.
        """
        monkeypatch.setenv(key, "/tmp/private-sockets")
        assert env_module.spawn_child_env()[key] == "/tmp/private-sockets"

    def test_a_lowercase_marker_is_removed_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows env keys are case-insensitive; POSIX ones are not. Match on
        # the upper-cased name so neither host can smuggle a marker through.
        monkeypatch.setenv("tmux", "/tmp/sock,1,0")
        assert not [k for k in env_module.spawn_child_env() if k.lower() == "tmux"]

    def test_a_lowercase_tmpdir_survives_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Looked up case-insensitively: Windows upper-cases env keys on set,
        # POSIX keeps them verbatim, and the accessor must keep the var under
        # whichever name the host chose.
        monkeypatch.setenv("tmux_tmpdir", "/tmp/private-sockets")
        child = env_module.spawn_child_env()
        assert [v for k, v in child.items() if k.upper() == "TMUX_TMPDIR"] == [
            "/tmp/private-sockets"
        ]

    def test_an_unrelated_tmux_prefixed_var_is_left_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Only TMUX and TMUX_PANE are tmux's in-a-session markers; the strip is
        # an exact match on that family, not a prefix sweep over it.
        monkeypatch.setenv("TMUXP_CONFIGDIR", "/home/u/.tmuxp")
        assert env_module.spawn_child_env()["TMUXP_CONFIGDIR"] == "/home/u/.tmuxp"

    def test_everything_else_survives(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The child still needs PATH to find psmux, HOME for its socket dir...
        monkeypatch.setenv("PATH", os.environ.get("PATH", "/usr/bin"))
        monkeypatch.setenv("MDTEST_UNRELATED", "keep-me")
        child = env_module.spawn_child_env()
        assert child["MDTEST_UNRELATED"] == "keep-me"
        assert child["PATH"]

    def test_a_clean_environment_is_passed_through_whole(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for key in list(os.environ):
            upper = key.upper()
            if (
                upper in ("TMUX", "TMUX_PANE")
                or upper.startswith("PSMUX")
                or upper in env_module.SCRUBBED_INHERITED_VARS
            ):
                monkeypatch.delenv(key, raising=False)
        assert env_module.spawn_child_env() == dict(os.environ)

    def test_psmux_module_re_exports_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Every psmux spawn site reaches the accessor through psmux.child_env,
        # so the module that owns psmux subprocess behaviour owns this too.
        from magent import psmux

        monkeypatch.setenv("PSMUX_SESSION", "api")
        assert "PSMUX_SESSION" not in psmux.child_env()


class TestInheritedMarkerScrub:
    """The scrub list a magent-spawned pane starts WITHOUT, pinned by name.

    Two live incidents, one mechanism, same day. `magent up` was run from a
    shell that was itself inside a Claude Code session, so every one of the 45
    psmux sessions it created inherited the launching session's block:

    1. Session identity. Every `claude` in those panes printed "Transcript
       saving is off -- inherited CLAUDE_CODE_CHILD_SESSION marker" and stopped
       writing transcripts for a day, which silently breaks `claude --continue`
       -- the resume magent's whole session model is built on.
    2. Presentation. That same shell carried NO_COLOR=1, so the 35 sessions it
       created rendered monochrome while the 10 from an interactive shell had
       colour.

    The list is asserted through `SCRUBBED_INHERITED_VARS` rather than retyped:
    a test that restates the list can drift from the list.
    """

    @pytest.mark.parametrize(
        "key",
        [
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_CODE_CHILD_SESSION",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ENTRYPOINT",
            "NO_COLOR",
            "FORCE_COLOR",
            "CLICOLOR",
            "CLICOLOR_FORCE",
        ],
    )
    def test_every_scrubbed_var_is_removed(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        assert key in env_module.SCRUBBED_INHERITED_VARS
        monkeypatch.setenv(key, "1")
        assert key not in env_module.spawn_child_env()

    def test_the_scrub_list_is_exactly_these_names(self) -> None:
        # The whole list, in one assertion: adding a name is a deliberate act
        # that updates this pin, and so is removing one.
        expected = {
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_CODE_CHILD_SESSION",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ENTRYPOINT",
            "NO_COLOR",
            "FORCE_COLOR",
            "CLICOLOR",
            "CLICOLOR_FORCE",
        }
        assert expected == env_module.SCRUBBED_INHERITED_VARS

    @pytest.mark.parametrize(
        "key",
        [
            # The deliberate NARROW strip: the CLAUDE_CODE_* namespace is
            # overwhelmingly user configuration, so it is an exact-name list and
            # not a prefix sweep. A blanket strip would log the agent out
            # (OAUTH_TOKEN), silently move it off its provider (USE_BEDROCK), or
            # disable a screen reader (CLAUDE_AX_SCREEN_READER) -- all worse
            # than the bug being fixed. Same lesson as TMUX_TMPDIR.
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_AX_SCREEN_READER",
            "ANTHROPIC_API_KEY",
            # The tuning vars observed in the incident alongside the markers:
            # indistinguishable from a machine-wide user preference, and none of
            # them changes who the child thinks it is.
            "CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY",
            "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING",
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",
            "CLAUDE_CODE_NO_FLICKER",
            # ...and an unrelated var that merely LOOKS like the family.
            "CLAUDE_LIKE_USER_VAR",
        ],
    )
    def test_user_configuration_survives(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        monkeypatch.setenv(key, "keep-me")
        assert env_module.spawn_child_env()[key] == "keep-me"

    def test_term_is_never_touched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Neither removed nor invented. psmux sets the pane's own TERM from
        # `default-terminal` and the POSIX emulators set it for the shell they
        # spawn, so the launcher never gets to decide it -- but a launcher that
        # HAS one must not have it taken away either.
        monkeypatch.setenv("TERM", "xterm-256color")
        assert env_module.spawn_child_env()["TERM"] == "xterm-256color"

    def test_a_missing_term_is_not_fabricated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TERM", raising=False)
        assert "TERM" not in env_module.spawn_child_env()

    def test_a_lowercase_marker_is_removed_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows env keys are case-insensitive; POSIX ones are not. Matched on
        # the upper-cased name so neither host can smuggle a marker through.
        monkeypatch.setenv("no_color", "1")
        assert not [k for k in env_module.spawn_child_env() if k.lower() == "no_color"]

    def test_the_psmux_creation_seam_scrubs_them_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # psmux `new-session` is the spawn that gives a session the server that
        # hosts the agent, and it reaches the seam through psmux.child_env.
        from magent import psmux

        monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
        monkeypatch.setenv("NO_COLOR", "1")
        child = psmux.child_env()
        assert "CLAUDE_CODE_CHILD_SESSION" not in child
        assert "NO_COLOR" not in child


def _clean_human_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """A human's shell: no agent-harness marker anywhere in the environment."""
    for key in list(os.environ):
        if key.upper() in env_module._AGENT_SESSION_VARS:
            monkeypatch.delenv(key, raising=False)


class TestAttachClientEnv:
    """The ATTACH client's environment: only a LEAKED colour override goes.

    Third incident, same mechanism, one layer up (2026-09-13): `magent --go`
    was run from a Claude Code tool shell, which puts NO_COLOR=1 in every
    subprocess it spawns. The 57 sessions it CREATED were fine -- they go
    through `spawn_child_env` -- but every attach window inherited NO_COLOR and
    rendered monochrome around a perfectly colourful agent, because the psmux
    client is the attach pane's renderer and honours NO_COLOR.

    The rule this pins is a product decision, not an oversight: for an attach
    client the inherited environment is the only one the renderer ever gets, so
    a human who exports NO_COLOR in their own shell must KEEP colourless attach
    windows. An agent-harness session marker is what separates the two cases --
    the harness set NO_COLOR for its own tool output, never for the human's
    windows. And the psmux/tmux nesting markers survive either way: attaching
    from inside a pane really is nesting, and psmux's guard is right to fire.
    """

    def test_a_humans_no_color_survives_as_plain_inheritance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv("NO_COLOR", "1")
        # None, not a dict: the caller passes it straight to Popen(env=...), so
        # "no harness marker" is byte-for-byte the historical plain inheritance.
        assert env_module.attach_client_env() is None

    @pytest.mark.parametrize("marker", sorted(env_module._AGENT_SESSION_VARS))
    @pytest.mark.parametrize(
        "presentation", ["NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE"]
    )
    def test_a_leaked_presentation_override_is_removed(
        self, monkeypatch: pytest.MonkeyPatch, marker: str, presentation: str
    ) -> None:
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv(marker, "1")
        for key in env_module._PRESENTATION_VARS:
            monkeypatch.setenv(key, "1")
        child = env_module.attach_client_env()
        assert child is not None
        assert presentation not in child
        # Every member, not just the parametrized one: all four go together.
        assert not env_module._PRESENTATION_VARS & set(child)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            # The nesting markers -- the documented attach exception. psmux's
            # own guard is the right authority on whether a nested attach is a
            # mistake, so magent must not silence it.
            ("PSMUX_SESSION", "api"),
            ("TMUX", "/tmp/tmux-1000/default,123,0"),
            ("TMUX_PANE", "%7"),
            ("TMUX_TMPDIR", "/tmp/private-sockets"),
            # Presentation is the ONLY family this seam touches.
            ("TERM", "xterm-256color"),
            ("CLAUDE_CODE_OAUTH_TOKEN", "sk-keep-me"),
            # Identity is for a CREATED agent; an attach client creates none,
            # so the marker that gated the strip is itself left in place.
            ("CLAUDECODE", "1"),
        ],
    )
    def test_everything_else_survives_with_its_value(
        self, monkeypatch: pytest.MonkeyPatch, key: str, value: str
    ) -> None:
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv(key, value)
        child = env_module.attach_client_env()
        assert child is not None
        assert child[key] == value

    def test_a_lowercase_override_is_removed_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows env keys are case-insensitive; matched on the upper-cased
        # name so neither host can smuggle one through.
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setenv("no_color", "1")
        child = env_module.attach_client_env()
        assert child is not None
        assert not [k for k in child if k.lower() == "no_color"]

    def test_a_lowercase_marker_gates_the_strip_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv("claudecode", "1")
        monkeypatch.setenv("NO_COLOR", "1")
        child = env_module.attach_client_env()
        assert child is not None
        assert "NO_COLOR" not in child

    def test_a_marker_with_nothing_to_strip_still_returns_the_whole_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate is the MARKER, not "would anything change?".

        Pinned as a dict equal to os.environ rather than None so there is one
        decision point, not two: the seam asks "did a harness spawn us?" and
        nothing else. The spawn is identical either way -- a full copy of the
        environment and inheriting it are the same child -- so collapsing this
        case to None would buy nothing and add a second branch to reason about.
        """
        _clean_human_shell(monkeypatch)
        for key in env_module._PRESENTATION_VARS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CLAUDECODE", "1")
        assert env_module.attach_client_env() == dict(os.environ)

    def test_the_creation_seam_is_unchanged_by_all_of_this(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A created session is the OTHER rule: there the launching shell is
        # always the wrong authority, marker or no marker, because the pane's
        # own shell sources the profile that should win.
        _clean_human_shell(monkeypatch)
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("PSMUX_SESSION", "api")
        child = env_module.spawn_child_env()
        assert "NO_COLOR" not in child
        assert "PSMUX_SESSION" not in child


class TestClosedSchemaRejectsUnknownVars:
    """R2-01: extra="forbid" alone never sees env-sourced keys — the
    _no_unknown_magent_vars validator is what actually closes the schema."""

    def test_unknown_var_is_a_hard_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_TOTALLY_UNKNOWN", "1")
        with pytest.raises(ValidationError):
            MagentEnv(_env_file=None)

    def test_known_vars_still_validate_fine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_LOG_LEVEL", "DEBUG")
        env = MagentEnv(_env_file=None)
        assert env.log_level == "DEBUG"


class TestCliFailsFastOnBadEnv:
    """R2-02: a malformed/unknown MAGENT_* var must exit 1 with a plain
    stderr message naming the variable — never a raw pydantic traceback."""

    def test_bad_log_level_exits_nonzero_naming_the_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_LOG_LEVEL", "BOGUS")
        monkeypatch.setattr(env_module, "_cached_env", None)

        result = CliRunner().invoke(cli.main, [])

        assert result.exit_code == 1
        assert "MAGENT_LOG_LEVEL" in result.output
        assert "Traceback" not in result.output

    def test_unknown_var_exits_nonzero_without_a_traceback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_TOTALLY_UNKNOWN", "1")
        monkeypatch.setattr(env_module, "_cached_env", None)

        result = CliRunner().invoke(cli.main, [])

        assert result.exit_code == 1
        assert "MAGENT_TOTALLY_UNKNOWN" in result.output
        assert "Traceback" not in result.output

    def test_unknown_var_in_own_env_file_names_it_exactly_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5-01: an ENV_FILE extra_forbidden error carries the full
        MAGENT_* key in loc (unlike field errors, which carry the bare
        field name) — the formatter must not double the prefix."""
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_text("MAGENT_FOO=1\n", encoding="utf-8")

        result = CliRunner().invoke(cli.main, [])

        assert result.exit_code == 1
        assert "MAGENT_FOO: " in result.output
        assert "MAGENT_MAGENT" not in result.output
        assert "Traceback" not in result.output


class TestEnvFileIsMagentsOwn:
    """Field incident (2026-07-07): magent is a launcher run from arbitrary
    project directories. It must read only its own ~/.magent/.env
    (env.ENV_FILE) — a CWD .env belongs to whatever project lives there, and
    with extra="forbid" its innocent keys (eBay tokens, in the original
    report) hard-failed magent's startup under a fabricated MAGENT_
    name."""

    def test_foreign_dotenv_in_cwd_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)

        runner = CliRunner()
        with runner.isolated_filesystem():
            Path(".env").write_text(
                "EBAY_APP_ACCESS_TOKEN=x\nSUPER=y\n", encoding="utf-8"
            )
            # --config to a missing path: proves the run got PAST env
            # validation (config resolution errors, not the env layer) and
            # keeps the test off any real config on the host machine.
            result = runner.invoke(cli.main, ["--config", "nope.json"])

        assert "Extra inputs are not permitted" not in result.output
        assert "EBAY_APP_ACCESS_TOKEN" not in result.output
        assert "No config found" in result.output
        assert "Traceback" not in result.output

    def test_extra_key_in_own_env_file_names_raw_key_and_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown entry in ENV_FILE errors under its raw name — no
        fabricated MAGENT_ prefix — and the hint names the file."""
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_text("EBAY_APP_ACCESS_TOKEN=x\n", encoding="utf-8")

        result = CliRunner().invoke(cli.main, [])

        assert result.exit_code == 1
        assert "EBAY_APP_ACCESS_TOKEN: " in result.output
        assert "MAGENT_EBAY_APP_ACCESS_TOKEN" not in result.output
        assert str(env_module.ENV_FILE) in result.output

    def test_known_var_in_own_env_file_is_loaded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_text("MAGENT_LOG_LEVEL=DEBUG\n", encoding="utf-8")

        assert env_module.get_env().log_level == "DEBUG"


_NOT_UTF8 = b"MAGENT_LOG_LEVEL=\xff\xfe\n"
# A secret in a .env that fails to decode, to prove none of the file rides out
# on the error: the decode error's ``.object`` is the whole file, and the codec
# frames on its traceback hold it as locals.
_SECRET = b"sentinel-secret-5c1e"
_SECRET_NOT_UTF8 = (
    b"MAGENT_SENTRY_DSN=https://" + _SECRET + b"@sentry.invalid/1\n" + _NOT_UTF8
)


def _everything_the_error_carries(exc: ValidationError) -> list[object]:
    """Each value a serializer could reach from ``exc``: its inputs, then every
    link of its chain -- __cause__ AND __context__, suppressed or not -- with
    that link's args, its decode ``object``, and each local of each frame on
    its traceback."""
    found: list[object] = [error["input"] for error in exc.errors()]
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        link = pending.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        found += [*link.args, getattr(link, "object", None)]
        tb = link.__traceback__
        while tb is not None:
            found += list(tb.tb_frame.f_locals.values())
            tb = tb.tb_next
        pending += [link.__cause__, link.__context__]
    return found


def _assert_nothing_of_the_file_travels(exc: ValidationError) -> None:
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    # Raised outside the except block, so nothing was being handled to chain.
    assert exc.__context__ is None
    leaked = [
        value
        for value in _everything_the_error_carries(exc)
        if (isinstance(value, bytes) and _SECRET in value)
        or (isinstance(value, str) and _SECRET.decode() in value)
    ]
    assert leaked == []


@contextlib.contextmanager
def _read_denied(path: Path) -> Iterator[None]:
    """A REAL PermissionError on reading ``path``, on every OS the unit tier
    runs on: a byte-range lock held by another handle on Windows (where a mode
    bit does not stop a read), mode 000 elsewhere."""
    size = path.stat().st_size
    if sys.platform == "win32":
        import msvcrt

        with path.open("r+b") as holder:
            msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, size)
            try:
                yield
            finally:
                holder.seek(0)
                msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, size)
    else:
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file regardless")
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(0o600)


class TestAnUnusableEnvFile:
    """An ENV_FILE that is not valid UTF-8, or that cannot be read at all,
    raised UnicodeDecodeError / PermissionError out of the dotenv read, which
    no caller catches: every magent command died with a traceback. Each is an
    invalid environment like any other, so it fails the same clean way."""

    def test_not_utf8_raises_the_error_every_caller_already_catches(self) -> None:
        # Every get_env() call site catches ValidationError, several of them to
        # degrade to a default (logging must never crash the process it
        # observes). A new exception type would be a traceback at each one.
        env_module.ENV_FILE.write_bytes(_SECRET_NOT_UTF8)

        with pytest.raises(ValidationError) as caught:
            env_module.get_env()

        assert env_module.validation_error_items(caught.value) == [
            (
                "",
                (
                    f"{env_module.ENV_FILE} is not valid UTF-8 "
                    "(UnicodeDecodeError); re-save it as UTF-8"
                ),
            )
        ]
        _assert_nothing_of_the_file_travels(caught.value)

    def test_an_unreadable_file_raises_it_too(self) -> None:
        env_module.ENV_FILE.write_bytes(
            b"MAGENT_SENTRY_DSN=https://" + _SECRET + b"@sentry.invalid/1\n"
        )

        with (
            _read_denied(env_module.ENV_FILE),
            pytest.raises(ValidationError) as caught,
        ):
            env_module.get_env()

        assert env_module.validation_error_items(caught.value) == [
            (
                "",
                (
                    f"{env_module.ENV_FILE} could not be read (PermissionError); "
                    "close any program holding it open and check you can read it"
                ),
            )
        ]
        _assert_nothing_of_the_file_travels(caught.value)

    def test_a_directory_is_skipped_like_a_missing_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # pydantic-settings reads an env file only when it is_file() --
        # measured, and pinned so an upgrade that changes it shows up here.
        env_module.ENV_FILE.mkdir()
        monkeypatch.setenv("MAGENT_LOG_LEVEL", "DEBUG")

        assert env_module.get_env().log_level == "DEBUG"

    def test_a_directory_lets_every_command_run(self) -> None:
        # The same silent skip at the CLI: no refusal, no warning.
        env_module.ENV_FILE.mkdir()

        result = CliRunner().invoke(cli.main, ["docs"])

        assert result.exit_code == 0
        assert result.stderr == ""

    def test_the_refusal_is_exactly_our_words(self) -> None:
        # The whole of stderr: one item line -- no stray ": " from the empty
        # loc, and never the offending bytes or the decode position -- then
        # app.py's trailer, which every invalid environment shares.
        env_module.ENV_FILE.write_bytes(_NOT_UTF8)
        path = env_module.ENV_FILE

        # `docs` only prints: had the env gate let it through, it would have
        # written markdown to stdout and touched nothing else.
        result = CliRunner().invoke(cli.main, ["docs"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert result.stdout == ""
        assert result.stderr == (
            f"{path} is not valid UTF-8 (UnicodeDecodeError); re-save it as UTF-8\n"
            f"Fix the environment variable(s) above (see .env.example; "
            f"env file: {path}).\n"
        )

    def test_an_unreadable_file_is_refused_the_same_way(self) -> None:
        env_module.ENV_FILE.write_text("MAGENT_LOG_LEVEL=DEBUG\n", encoding="utf-8")
        path = env_module.ENV_FILE

        with _read_denied(path):
            result = CliRunner().invoke(cli.main, ["docs"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert result.stdout == ""
        assert result.stderr == (
            f"{path} could not be read (PermissionError); close any program "
            "holding it open and check you can read it\n"
            f"Fix the environment variable(s) above (see .env.example; "
            f"env file: {path}).\n"
        )

    def test_doctor_is_refused_at_the_door_too(self) -> None:
        # Today `magent doctor` cannot run under an invalid environment at
        # all: the group callback refuses before the command is reached, so
        # its own env check never gets to report. Pinned as it stands, with
        # the refusal's exact words.
        env_module.ENV_FILE.write_bytes(_NOT_UTF8)
        path = env_module.ENV_FILE

        result = CliRunner().invoke(cli.main, ["doctor"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert result.stdout == ""
        assert result.stderr == (
            f"{path} is not valid UTF-8 (UnicodeDecodeError); re-save it as UTF-8\n"
            f"Fix the environment variable(s) above (see .env.example; "
            f"env file: {path}).\n"
        )

    @pytest.mark.parametrize("unusable", ["not-utf8", "unreadable"])
    def test_the_readers_degrade_exactly_as_for_an_invalid_variable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        unusable: str,
    ) -> None:
        # The "same clean failure" contract at the readers that must never
        # crash: logging, and a supervisor gate. conftest pins
        # MAGENT_PSMUX_BOOST=0, so boost_enabled() is True only when degraded.
        def degraded() -> tuple[tuple[int, bool], list[str]]:
            monkeypatch.setattr(env_module, "_cached_env", None)
            caplog.clear()
            with caplog.at_level("WARNING", logger="magent.launch"):
                outcome = (log._configured_level(), psmux.boost_enabled())
            return outcome, [r.getMessage() for r in caplog.records]

        monkeypatch.setenv("MAGENT_LOG_LEVEL", "NOT-A-LEVEL")
        invalid_variable = degraded()
        monkeypatch.delenv("MAGENT_LOG_LEVEL")

        if unusable == "not-utf8":
            env_module.ENV_FILE.write_bytes(_NOT_UTF8)
            unusable_file = degraded()
        else:
            env_module.ENV_FILE.write_text("MAGENT_LOG_LEVEL=DEBUG\n", "utf-8")
            with _read_denied(env_module.ENV_FILE):
                unusable_file = degraded()

        assert unusable_file == invalid_variable
        assert invalid_variable == (
            (logging.INFO, True),
            ["psmux boost: environment did not validate; boosting anyway"],
        )


class TestTheEnvFileEncoding:
    """Notepad and PowerShell 7's ``-Encoding utf8BOM`` save UTF-8 with a
    byte-order mark. Read as plain UTF-8, the mark became part of the first
    key, so a valid ``MAGENT_LOG_LEVEL`` was refused as an unknown variable
    named ``\\ufeffMAGENT_LOG_LEVEL``."""

    _LINE = "MAGENT_LOG_LEVEL=DEBUG\n"

    def test_a_byte_order_mark_is_not_part_of_the_first_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_bytes(codecs.BOM_UTF8 + self._LINE.encode())

        assert env_module.get_env().log_level == "DEBUG"

    def test_utf16_is_refused_as_not_utf8(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows PowerShell 5.1's `Out-File` (and `>`) default: UTF-16 LE with
        # its own mark, which is no UTF-8 mark and must not be read as one.
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_bytes(
            codecs.BOM_UTF16_LE + self._LINE.encode("utf-16-le")
        )

        with pytest.raises(ValidationError) as caught:
            env_module.get_env()

        assert env_module.validation_error_items(caught.value) == [
            (
                "",
                (
                    f"{env_module.ENV_FILE} is not valid UTF-8 "
                    "(UnicodeDecodeError); re-save it as UTF-8"
                ),
            )
        ]

    def test_a_file_without_the_mark_reads_as_before(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_magent_env(monkeypatch)
        env_module.ENV_FILE.write_bytes(self._LINE.encode())

        assert env_module.get_env().log_level == "DEBUG"


class TestSession0Policy:
    """MAGENT_SESSION0_POLICY -- what a session-creating magent does when it
    finds itself in a logon session nobody can see."""

    def test_the_default_is_handoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The default has to be the SAFE answer for the machine the incident
        # happened on: a Windows desktop reached over ssh, where running the
        # bring-up in place is what stranded 82 psmux servers.
        _clear_magent_env(monkeypatch)
        assert MagentEnv(_env_file=None).session0_policy == "handoff"

    @pytest.mark.parametrize("value", ["handoff", "allow", "refuse"])
    def test_every_documented_value_parses(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_SESSION0_POLICY", value)
        assert MagentEnv(_env_file=None).session0_policy == value

    def test_an_unknown_policy_is_a_hard_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A typo must not degrade to the default: "hand-off" silently meaning
        # "handoff" is how a headless host that asked for `allow` ends up
        # creating scheduled tasks nobody is there to see.
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_SESSION0_POLICY", "maybe")
        with pytest.raises(ValidationError):
            MagentEnv(_env_file=None)


class TestIsSshLogin:
    """The environment half of "am I in a non-interactive logon session?".
    sshd exports these; nobody configures them."""

    @pytest.mark.parametrize("var", ["SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"])
    def test_any_one_of_them_is_the_login(
        self, monkeypatch: pytest.MonkeyPatch, var: str
    ) -> None:
        # Any ONE, because a command run over ssh with no pty (which is exactly
        # how `magent attach` drives a host) has SSH_CONNECTION and no SSH_TTY.
        for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(var, "1.2.3.4 1 5.6.7.8 22")
        assert env_module.is_ssh_login() is True

    def test_a_local_shell_is_not_a_login(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            monkeypatch.delenv(name, raising=False)
        assert env_module.is_ssh_login() is False

    def test_an_empty_value_is_not_a_login(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An exported-but-empty var is how a careless wrapper "clears" one;
        # treating it as a login would send every local launch to the desktop
        # hand-off it is already sitting on.
        for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            monkeypatch.setenv(name, "")
        assert env_module.is_ssh_login() is False


class TestInTerminalAttachEnv:
    """The picker's attach client: psmux mouse off over SSH, untouched locally."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "PSMUX_FORCE_MOUSE"):
            monkeypatch.delenv(name, raising=False)

    def test_local_is_plain_inheritance(self) -> None:
        assert env_module.in_terminal_attach_env() is None

    @pytest.mark.parametrize("var", ["SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"])
    def test_an_ssh_login_pins_mouse_off(
        self, monkeypatch: pytest.MonkeyPatch, var: str
    ) -> None:
        monkeypatch.setenv(var, "1.2.3.4 1 5.6.7.8 22")
        child = env_module.in_terminal_attach_env()
        assert child is not None
        assert child[env_module.PSMUX_FORCE_MOUSE] == "0"
        assert {k: v for k, v in child.items() if k != "PSMUX_FORCE_MOUSE"} == {
            k: v for k, v in os.environ.items() if k != "PSMUX_FORCE_MOUSE"
        }

    @pytest.mark.parametrize("value", ["1", "0", "on"])
    def test_an_exported_value_wins(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 1 5.6.7.8 22")
        monkeypatch.setenv("PSMUX_FORCE_MOUSE", value)
        assert env_module.in_terminal_attach_env() is None

    def test_it_is_not_built_on_spawn_child_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # PSMUX_FORCE_MOUSE wears the psmux nesting-marker prefix, so the
        # agent-spawn seam strips it. The attach env must keep building from
        # the plain environment, or the fix vanishes without a test failing.
        monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 1 5.6.7.8 22")
        monkeypatch.setenv("PSMUX_SESSION", "outer")
        assert env_module._is_mux_nesting_marker(env_module.PSMUX_FORCE_MOUSE)
        child = env_module.in_terminal_attach_env()
        assert child is not None
        assert child["PSMUX_SESSION"] == "outer"
        assert child[env_module.PSMUX_FORCE_MOUSE] == "0"

    def test_an_empty_export_does_not_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # psmux reads an empty value as unset, so it would turn mouse back on.
        monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 1 5.6.7.8 22")
        monkeypatch.setenv("PSMUX_FORCE_MOUSE", "")
        child = env_module.in_terminal_attach_env()
        assert child is not None and child["PSMUX_FORCE_MOUSE"] == "0"


class TestNodeSync:
    """MAGENT_NODE_SYNC -- may `magent serve` keep the node sync daemon alive?"""

    def test_the_default_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_magent_env(monkeypatch)
        assert MagentEnv(_env_file=None).node_sync is True

    def test_zero_turns_it_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_magent_env(monkeypatch)
        monkeypatch.setenv("MAGENT_NODE_SYNC", "0")
        assert MagentEnv(_env_file=None).node_sync is False


class TestLocalUsername:
    """The login name a node falls back to when settings.nodes.<nick>.user is
    absent. The OS sets it; nobody configures it."""

    def test_the_windows_name_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("USERNAME", "alice")
        monkeypatch.setenv("USER", "someone-else")
        assert env_module.local_username() == "alice"

    def test_the_posix_name_is_the_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("USERNAME", raising=False)
        monkeypatch.setenv("USER", "demo")
        assert env_module.local_username() == "demo"

    def test_neither_set_is_an_empty_name_not_a_guess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("USERNAME", raising=False)
        monkeypatch.delenv("USER", raising=False)
        assert env_module.local_username() == ""


class TestGitChildEnv:
    """`git_child_env` -- a local git read locates its repo by ``-C``, never by
    an inherited GIT_DIR (a git hook exports one; in a worktree it is absolute)."""

    @pytest.mark.parametrize("name", env_module.GIT_LOCAL_ENV_VARS)
    def test_every_repo_locating_var_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setenv(name, "/elsewhere/.git")
        assert name not in env_module.git_child_env()

    def test_everything_else_survives(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # GIT_CEILING_DIRECTORIES bounds a search, it does not aim one; PATH is
        # how git is found at all.
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/tmp/ceiling")
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        child = env_module.git_child_env()
        assert child["GIT_CEILING_DIRECTORIES"] == "/tmp/ceiling"
        assert child["PATH"] == os.environ["PATH"]
        assert child == {k: v for k, v in os.environ.items() if k != "GIT_DIR"}

    def test_the_list_is_the_one_git_itself_publishes(self, tmp_path: Path) -> None:
        # A newer git that adds a repo-locating variable turns this red, not a
        # silently misdirected read.
        if shutil.which("git") is None:
            pytest.skip("git is not installed")
        published = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.split()
        assert published
        assert set(published) <= set(env_module.GIT_LOCAL_ENV_VARS)
