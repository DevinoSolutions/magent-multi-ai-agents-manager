"""Validated environment schema — the single module that touches process env.

App-config variables (MAGENT_*) are validated via pydantic-settings:
unknown MAGENT_ vars = hard error (closed schema). Host-infrastructure
variables (APPDATA, XDG_CONFIG_HOME, LOCALAPPDATA, EDITOR) are defaulted
reads — not validated app config; the two concerns are visibly separate.

The optional dotenv file lives at ``~/.magent/.env`` (ENV_FILE), next to
the logs and agent-state dirs — NEVER the current directory's ``.env``.
magent is a launcher run from arbitrary project directories, and with
``extra="forbid"`` a CWD read hard-fails startup on any foreign project's
perfectly innocent ``.env`` keys.

Env errors are pre-Sentry by construction: the DSN comes from env, so
a bad env can't be reported to Sentry.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

from pydantic import (
    Field,
    HttpUrl,  # reason: pydantic needs HttpUrl at runtime for model validation
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError
from pydantic_settings import BaseSettings

# magent's own dotenv file — module attribute (not baked into model_config)
# so tests can monkeypatch it and get_env() reads the patched value at call
# time. Bare MagentEnv() reads process env only.
ENV_FILE = Path.home() / ".magent" / ".env"

# The range `MAGENT_OPEN_ATTACH_TIMEOUT_S` is clamped into. The ceiling keeps
# `magent open` inside the desktop app's 30 s kill (the launch itself needs
# time before the wait starts); the floor keeps one poll possible. A non-finite
# value is rejected outright, not clamped: "inf" would make the wait unbounded.
OPEN_ATTACH_TIMEOUT_MIN_S = 0.5
OPEN_ATTACH_TIMEOUT_MAX_S = 25.0


class MagentEnv(BaseSettings):
    """Validated MAGENT_* environment variables.

    ``extra="forbid"`` means any unknown ``MAGENT_*`` var is a hard error
    (closed schema — same doctrine as the config file). pydantic-settings only
    ever reads env keys that map to a declared field, so ``extra="forbid"``
    alone never sees the rest; the ``_no_unknown_magent_vars`` validator
    below closes that hole by scanning ``os.environ`` directly. Dotenv keys
    are different: pydantic-settings loads the whole file (prefixed or not),
    so ``extra="forbid"`` rejects every unknown entry in ENV_FILE — which is
    correct there, because that file belongs to magent alone.
    """

    # utf-8-sig: Notepad and PowerShell's utf8BOM write a byte-order mark, and
    # read as plain utf-8 it became part of the first key -- a valid setting
    # refused as an unknown variable. A file without the mark reads the same.
    model_config = {
        "env_prefix": "MAGENT_",
        "extra": "forbid",
        "env_file_encoding": "utf-8-sig",
    }

    sentry_dsn: HttpUrl | None = None
    ntfy_topic: HttpUrl | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None
    # Whether `magent serve` keeps the Alt+V listener alive (see
    # upload_server._supervise_hotkey). On by default -- a serve daemon with no
    # listener means Alt+V silently does nothing, which is the failure this
    # supervision exists to end.
    #
    # The opt-out is not decoration. The listener installs a SYSTEM-WIDE
    # low-level keyboard hook, so any test that starts a real `magent serve` on
    # Windows would otherwise install one on the developer's own desktop -- the
    # e2e/soak/dist serve fixtures set this to 0 for exactly that reason (the
    # same posture as the opt-in `MDTEST_INTERACTION` tier). It doubles as the
    # escape hatch for a user who wants to own the listener's lifetime.
    hotkey_supervisor: bool = True
    # Whether `magent attention -d` keeps `magent serve` alive (see
    # launch.UploadServerSupervisor). On by default -- serve is the one
    # long-lived process nothing watched, and it died silently twice in one day
    # with the first symptom being an Alt+V press that did nothing.
    #
    # The opt-out exists for the same class of reason as hotkey_supervisor: an
    # attention daemon that quietly starts a REAL upload server is not something
    # a test (or a user who runs serve under their own supervisor -- nssm, a
    # systemd unit, a terminal they watch) can be surprised by. Every test
    # fixture that starts a real `attention -d` sets this to 0 unless the
    # supervisor itself is what is under test.
    upload_supervisor: bool = True
    # Minimum seconds between two respawn ATTEMPTS by that supervisor
    # (default: launch.UPLOAD_RESPAWN_COOLDOWN_S). The knob exists because the
    # cooldown is the only thing standing between a serve that crashes on
    # startup and a respawn loop, so its value has to be observable and
    # settable -- the e2e tier drives a real revive twice and would otherwise
    # have to sit out the production default to prove the second one.
    upload_respawn_cooldown_s: float | None = None
    # Seconds `magent open` waits for psmux to show the attach client it just
    # spawned a window for (default: open_cmd.ATTACH_VERIFY_TIMEOUT_S), clamped
    # to OPEN_ATTACH_TIMEOUT_MIN_S..MAX_S; inf/nan is a validation error. The
    # knob exists because the verdict is a deadline, not a fact: the first
    # Windows Terminal launch after boot can take longer than the default to
    # put a client on the session, and a slow box should be able to say so
    # instead of being told its window failed.
    open_attach_timeout_s: float | None = Field(default=None, allow_inf_nan=False)
    # Whether `magent serve` keeps the attention daemon alive (see
    # cli/attention_cmd.AttentionDaemonSupervisor) -- the other half of the
    # mutual supervision above. On by default: after a restart the bring-up
    # brings serve and the Alt+V listener back, and nothing else ever brought
    # the attention daemon back. It only revives a daemon that was running and
    # did not stop cleanly; a daemon never started or stopped on purpose is
    # left alone.
    #
    # The fourth member of the same test-isolation law: a test that starts a
    # real `magent serve` would otherwise start a real attention daemon behind
    # it, badging and flashing the developer's own windows. tests/conftest.py
    # pins it to 0 for every tier, and every fixture that builds a child env
    # sets it alongside upload_supervisor.
    attention_supervisor: bool = True
    # Whether magent raises every live psmux process to ABOVE_NORMAL priority
    # (see psmux.boost_priority). On by default -- psmux processes are the
    # keystroke path for every agent pane, they are I/O-bound (blocked on a
    # pipe, not competing for CPU), and they get no foreground-window boost
    # because they own no window.
    #
    # The opt-out is the third member of the same test-isolation law as
    # hotkey_supervisor and upload_supervisor, and for the sharpest reason of
    # the three: the sweep is the ONE thing in this product that reaches
    # processes it did not spawn and that no HOME redirect can contain. A test
    # that starts a real `serve` or `attention -d` on a developer's box would
    # otherwise re-prioritise that box's entire live fleet. tests/conftest.py
    # pins it to 0 for every tier, exactly as it does upload_supervisor.
    psmux_boost: bool = True
    # Should a LOCAL Alt+V press paste natively instead of uploading?
    # (default: 0 / off -- OPT-IN.) When the listener is wired to THIS machine
    # (its manifest carries no ssh host), the agent process already shares the
    # user's clipboard, so the press could just deliver one Ctrl+V (0x16) into
    # the pane and let the agent read the image itself. Off by default because
    # the flagship agent cannot hear it: Claude Code on Windows reacts only to
    # a PHYSICAL Ctrl+V and ignores the 0x16 a psmux `send-keys` writes into
    # the pane (verified live 2026-08-31 -- the same injected byte pastes in a
    # PSReadLine pane and does nothing in a Claude pane), so the default-on
    # fork made Alt+V silently dead. Set to 1 only if your pane's agent
    # demonstrably pastes on an injected 0x16. A remote-wired listener
    # (`magent attach`) is untouched by this flag either way: the viewer's
    # clipboard is not the host's, so the upload path is the only correct one
    # there, and the phone page never involved Alt+V at all.
    altv_native: bool = False
    # What a session-creating magent does when it finds itself in a
    # NON-INTERACTIVE logon session -- on Windows, the Session 0 every process
    # an sshd service spawns is born into (see procs.current_session_id).
    #
    #   handoff (default) -- re-run the same command on the logged-on desktop
    #     via Task Scheduler, relay its output, exit with its code. The sessions
    #     land where the user can see, tile and attach to them.
    #   allow -- run it right here. The honest setting for a headless Windows
    #     host that is ONLY ever reached over ssh: there is no desktop to hand
    #     off to, and Session 0 is where its fleet belongs.
    #   refuse -- do nothing and say why. For a machine where a Session-0 fleet
    #     is always a mistake and a silent hand-off would hide it.
    #
    # Not a bool because "run it anyway" and "re-run it somewhere visible" are
    # genuinely different answers, and the wrong default for either machine is
    # an invisible fleet: the incident this exists for left 82 psmux servers and
    # 42 agents alive in Session 0, unkillable from the desktop and holding
    # every session name the user's own bring-up wanted.
    session0_policy: Literal["handoff", "allow", "refuse"] = "handoff"
    # Should `magent serve` keep the node sync daemon (a detached
    # `magent node sync`) alive? (default: 1 / on.) The daemon pulls every node session's
    # transcripts and agent state home each settings.nodeSync.pullIntervalS,
    # which is what makes a session on a pool machine durable and resumable
    # anywhere; it is only ever started when some project has `node` set. Set
    # to 0 to run the daemon yourself. Like hotkey_supervisor, upload_supervisor
    # and psmux_boost, 0 is also a TEST-ISOLATION law: a test that starts a real
    # serve would otherwise start a daemon that dials real machines over ssh.
    node_sync: bool = True
    # Should magent PARK idle agents? (default: 1 / on.) When on, `magent serve`
    # runs a sweep that hard-kills the agent process tree of any local psmux
    # session whose finished agent has been idle past settings.idleReap.after-
    # Minutes, keeps the pane, and types a resume notice into it.
    #
    # The opt-out is the SHARPEST member of the test-isolation law
    # (hotkey_supervisor / upload_supervisor / psmux_boost / node_sync are the
    # others): the reaper is the ONLY code in the product that TERMINATES
    # processes it did not spawn, reaching them through psmux session names and
    # ~/.claude session files that no HOME redirect contains. tests/conftest.py pins it to 0 for
    # every tier; a test that starts a real serve/attention on a developer's box
    # with it on would kill that box's live fleet. Unlike psmux_boost, an env
    # that FAILS to validate turns reaping OFF, not on (reap.env_enabled):
    # the one supervisor whose verb is destructive fails closed.
    idle_reap: bool = True
    # Should `magent serve` run the event poller behind /api/v1/events?
    # (default: 1 / on.) The poller only works while a client listens (an SSE
    # stream, a long-poll waiter); it reads the agent-state store every second
    # and captures each live pane every fifth. Set to 0 to keep serve from
    # ever polling: the stream then carries only `hello`, heartbeats and the
    # upload/project events serve publishes itself. Like the supervisors
    # above, 0 is also a TEST-ISOLATION law -- a test that starts a real serve
    # must not have it capturing the developer's live panes -- so
    # tests/conftest.py pins it to 0 for every tier.
    events: bool = True
    # Should `magent serve` run the magent link thread? (default: 1 / on.) The
    # thread is idle until `magent link` has paired this machine with the relay
    # (~/.magent/link.json exists); then it holds one outbound SSE stream to the
    # relay and runs the encrypted, device-signed commands it receives through
    # the same api.handle the local /api/v1 uses. Set to 0 to keep a linked
    # machine offline without unlinking it.
    #
    # Another member of the test-isolation law (hotkey_supervisor /
    # upload_supervisor / attention_supervisor / psmux_boost / node_sync /
    # idle_reap / events): on a developer box that is linked, a test that
    # starts a real serve would otherwise dial the real relay with the
    # developer's own host token. tests/conftest.py pins it to 0 for every
    # tier; the link tests drive the runner in process against a fake relay.
    link: bool = True
    # Where `magent link` pairs (default: https://api.magent.now). The relay URL
    # is saved into ~/.magent/link.json at pairing time, so changing this later
    # does not move an already-linked machine; unlink and link again for that.
    # tests/conftest.py pins it to a dead loopback (http://127.0.0.1:9) so no
    # test can reach the real relay by omission.
    link_url: HttpUrl = HttpUrl("https://api.magent.now")
    # The app the pairing QR opens (default: https://app.magent.now). The QR's
    # fragment carries the pairing secret, so `magent link` refuses a relay
    # reply whose appUrl is not this origin: a relay cannot aim the QR at a
    # page of its own choosing.
    link_app_url: HttpUrl = HttpUrl("https://app.magent.now")
    # Should magent give each project's Windows Terminal tab its own icon?
    # (default: 1 / on; Windows-only.) When on, a launch writes a magent-owned
    # Windows Terminal fragment under %LOCALAPPDATA% (one hidden profile per
    # project, each pointing at an icon file beside it) and spawns the tab with
    # `-p <profile>`. ``settings.terminalIcons`` is the per-config switch; this
    # is the process-wide kill switch above it. Set to 0 to write nothing and
    # pass no `-p` anywhere.
    #
    # 0 is also a TEST-ISOLATION law, another member of the family
    # (hotkey_supervisor / upload_supervisor / attention_supervisor /
    # psmux_boost / node_sync / idle_reap / events / link): the fragment folder
    # is a real per-user directory that no HOME redirect contains (it hangs off
    # LOCALAPPDATA), and a child process cannot be reached by an in-process
    # monkeypatch of the resolver. tests/conftest.py
    # pins it to 0 for every tier; tests that are ABOUT the fragment turn it on
    # in process, with the resolver pointed at a tmp dir.
    wt_icons: bool = True

    @field_validator("open_attach_timeout_s", mode="after")
    @classmethod
    def _clamp_open_attach_timeout(cls, value: float | None) -> float | None:
        """Clamp into [OPEN_ATTACH_TIMEOUT_MIN_S, OPEN_ATTACH_TIMEOUT_MAX_S]."""
        if value is None:
            return None
        return min(max(value, OPEN_ATTACH_TIMEOUT_MIN_S), OPEN_ATTACH_TIMEOUT_MAX_S)

    @model_validator(mode="after")
    def _no_unknown_magent_vars(self) -> MagentEnv:
        """Hard-fail on any MAGENT_* env var this schema doesn't declare."""
        known = {f"MAGENT_{name.upper()}" for name in type(self).model_fields}
        unknown = sorted(
            key.upper()
            for key in os.environ
            if key.upper().startswith("MAGENT_") and key.upper() not in known
        )
        if unknown:
            raise ValueError(
                "Unknown MAGENT_* environment variable(s): " + ", ".join(unknown)
            )
        return self


_cached_env: MagentEnv | None = None


def get_env() -> MagentEnv:
    """Return the validated env singleton (instantiated on first call)."""
    global _cached_env  # noqa: PLW0603  # reason: module-level cache singleton pattern
    if _cached_env is None:
        try:
            _cached_env = MagentEnv(_env_file=ENV_FILE)
        except UnicodeDecodeError as exc:
            problem = f"is not valid UTF-8 ({type(exc).__name__}); re-save it as UTF-8"
        except OSError as exc:
            problem = (
                f"could not be read ({type(exc).__name__}); close any program "
                "holding it open and check you can read it"
            )
        else:
            return _cached_env
        # Raised here, past the except blocks, and from None: a decode error
        # carries the whole file in ``.object`` and its frames hold it as
        # locals, so chaining it -- or raising while it is still being handled,
        # which chains it as __context__ -- would hand every secret in the file
        # to Sentry's exception serializer.
        raise _env_file_unusable(problem) from None
    return _cached_env


def _env_file_unusable(problem: str) -> ValidationError:
    """ENV_FILE could not be used, as a ValidationError naming the file.

    The dotenv read raises UnicodeDecodeError for a file that is not UTF-8 and
    an OSError (PermissionError) for one it cannot read. Neither is a
    ValidationError, so each walked straight past every caller and killed the
    command with a traceback. Both ARE an invalid environment, and every
    get_env() caller already handles ValidationError: the CLI refuses in one
    line, doctor FAILs its env check, and the daemons' readers fall back to
    their defaults. A new exception type would be a new traceback at each
    caller that missed it. (A directory never gets here: pydantic-settings
    reads the file only when it ``is_file()``.)

    Our words and the exception's class only -- never the offending bytes or
    the decode position, which is why this takes the words and not the
    exception. The empty ``loc`` makes ``validation_error_items`` show the
    message as-is, and the one ``{message}`` key keeps a brace in the path
    literal.
    """
    message = f"{ENV_FILE} {problem}"
    return ValidationError.from_exception_data(
        MagentEnv.__name__,
        [
            {
                "type": PydanticCustomError(
                    "env_file_unusable", "{message}", {"message": message}
                ),
                "input": str(ENV_FILE),
            }
        ],
    )


def validation_error_items(exc: ValidationError) -> list[tuple[str, str]]:
    """(display-name, message) pairs for a MagentEnv ValidationError.

    Field errors carry a bare field name in ``loc`` and always map to a
    ``MAGENT_*`` variable, so the prefix is prepended. ``extra_forbidden``
    errors carry the raw key from ENV_FILE verbatim — any name at all — and
    must be shown as-is: rebranding ``EBAY_TOKEN`` as ``MAGENT_EBAY_TOKEN``
    sends the reader hunting for a variable that exists nowhere. The
    ``_no_unknown_magent_vars`` errors have an empty ``loc`` (name ``""``);
    their message already lists the full variable names.
    """
    items: list[tuple[str, str]] = []
    for error in exc.errors():
        name = ".".join(str(part) for part in error["loc"]).upper()
        if (
            name
            and error["type"] != "extra_forbidden"
            and not name.startswith("MAGENT_")
        ):
            name = f"MAGENT_{name}"
        items.append((name, error["msg"]))
    return items


# --- Host-infrastructure env reads -----------------------------------------
# These are NOT app-config: they are OS-convention variables with sensible
# defaults. Grouped here so TID251 can ban os.environ everywhere else.


def appdata_dir() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def localappdata_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", ""))


def editor_command() -> str:
    return os.environ.get("EDITOR", "xdg-open")


def claude_config_dir() -> Path | None:
    """Claude Code's ``CLAUDE_CONFIG_DIR``, or None when unset or empty.

    Host-infrastructure, not magent config: Claude Code reads it, and with it
    set its global config file is ``<dir>/.claude.json`` instead of
    ``~/.claude.json``. magent only ever READS that file (folder trust)."""
    value = os.environ.get("CLAUDE_CONFIG_DIR", "")
    return Path(value).expanduser() if value.strip() else None


def local_username() -> str:
    """The login name of the user running magent: USERNAME on Windows, USER on
    POSIX, "" when neither is set.

    Host-infrastructure, like ``is_ssh_login``: the OS sets it, nobody
    configures it. A node's ``user`` falls back to it at use time
    (``nodes.resolve``) and it is never written back into the config.
    """
    return os.environ.get("USERNAME") or os.environ.get("USER") or ""


# The variables OpenSSH exports into every login it serves. SSH_CONNECTION and
# SSH_CLIENT carry the socket's addresses; SSH_TTY names the pty when one was
# allocated (so a `-T`/BatchMode command run -- exactly how `magent attach`
# drives a host -- has the first two and not the third). Any one of them being
# set and non-empty is the login; all three empty is a local shell.
_SSH_LOGIN_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")


def is_ssh_login() -> bool:
    """True when this process descends from an incoming SSH login.

    Host-infrastructure, not app config: sshd sets these, nobody configures
    them. It lives here because ``env.py`` is the only module allowed to read
    ``os.environ`` at all.

    On Windows this is the second, independent signal for the same fact as
    ``procs.current_session_id() == 0``: OpenSSH is a service there, so an ssh
    login IS a Session-0 process. Two signals rather than one because the
    session id can be unknowable (the ctypes probe may fail) while the
    environment cannot, and because an ssh login with a desktop is not a case
    Windows actually produces.
    """
    return any(os.environ.get(name) for name in _SSH_LOGIN_VARS)


# The tmux-side "you are inside a session" markers, by exact name: tmux sets
# TMUX (socket,pid,session of the CLIENT) and TMUX_PANE, and those two alone are
# what its nested-session guard reads. NOT a prefix match -- see _MUX_KEEP_SUFFIX.
_MUX_NESTING_VARS = frozenset({"TMUX", "TMUX_PANE"})

# psmux's own markers (PSMUX_SESSION, PSMUX_TARGET_SESSION,
# PSMUX_CLAUDE_TEAMMATE_MODE, ...) ARE prefix-matched: that set is psmux's to
# grow, not ours, and every member so far is a session marker.
_MUX_NESTING_PREFIX = "PSMUX"

# ...with one carve-out, in both families. A ``*_TMPDIR`` variable is
# CONFIGURATION, not a nesting marker: TMUX_TMPDIR names the directory the
# server's sockets live in, so a child that loses it looks for the server in a
# different place and finds nothing at all. Every session then probes DEAD --
# the exact failure the browser-upload CI tier hit (it confines its real-tmux
# shim to a private TMUX_TMPDIR, so stripping it emptied /api/sessions), and the
# same would happen to any user who relocates their sockets.
_MUX_KEEP_SUFFIX = "_TMPDIR"


def _is_mux_nesting_marker(key: str) -> bool:
    """True for the env vars that say "this process is INSIDE a session"."""
    upper = key.upper()
    if upper.endswith(_MUX_KEEP_SUFFIX):
        return False
    return upper in _MUX_NESTING_VARS or upper.startswith(_MUX_NESTING_PREFIX)


def inherited_mux_nesting_markers() -> list[str]:
    """The NAMES (never the values) of the psmux/tmux nesting markers this
    process inherited, sorted. Empty means it was started outside a multiplexer.

    The same predicate ``spawn_child_env`` strips by, so the two can never
    disagree about what "inside a session" means. ``attach_client_env`` keeps
    these markers on purpose (attaching from inside a pane IS nesting, and
    psmux's guard is right to fire), which is why a caller that wants to
    explain such a refusal asks here."""
    return sorted(key for key in os.environ if _is_mux_nesting_marker(key))


# The AGENT-HARNESS session markers, by exact name. Same doctrine as
# _MUX_NESTING_VARS above, one level up: a magent pane hosts somebody else's
# agent, and an agent that inherits ANOTHER agent's session identity is a child
# session of a process it has never met.
#
# Measured incident (v3.12.1 era): `magent up` was run from a shell inside a
# Claude Code session, so all 45 psmux sessions were created with the launching
# session's markers. Every `claude` in them printed
#
#     Transcript saving is off -- inherited CLAUDE_CODE_CHILD_SESSION marker
#
# and STOPPED WRITING TRANSCRIPTS for a day, which silently breaks
# `claude --continue` -- the resume that magent's whole session model is built
# on. Upstream sees the same class of damage from the same block:
# anthropics/claude-code#26190 has nested `claude -p` hanging forever purely
# because CLAUDECODE/CLAUDE_CODE_ENTRYPOINT were inherited.
#
# WHY AN EXACT LIST AND NOT THE WHOLE `CLAUDE_CODE_*` NAMESPACE -- the real
# tradeoff, deliberately taken: that namespace is overwhelmingly USER
# CONFIGURATION, not session state. It holds credentials such as
# CLAUDE_CODE_OAUTH_TOKEN, provider selection such as CLAUDE_CODE_USE_BEDROCK
# and CLAUDE_CODE_USE_VERTEX, and accessibility settings such as
# CLAUDE_AX_SCREEN_READER -- machine-wide things a user sets on purpose. A
# blanket prefix strip would log the agent out, silently move it off Bedrock, or
# turn off a screen reader, which is a worse failure than the one being fixed.
# This repo has already paid for a blanket prefix strip once: _MUX_KEEP_SUFFIX
# exists because stripping every `TMUX*` took TMUX_TMPDIR with it and made every
# session probe dead. So the cost of THIS choice is named too: a future Claude
# Code release could add an identity marker that is not on this list, and it
# would leak until someone adds it here. That failure is loud (the agent itself
# prints the inherited-marker warning) and the fix is one line; logging every
# agent out is neither.
#
# The tuning vars observed alongside these in the incident
# (CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING, CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS,
# CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY, CLAUDE_CODE_NO_FLICKER) SURVIVE for
# exactly that reason: they are indistinguishable from a machine-wide user
# preference, and none of them changes who the child thinks it is.
_AGENT_SESSION_VARS = frozenset(
    {
        "CLAUDECODE",  # "1" in every subprocess Claude Code spawns
        "CLAUDE_PID",  # the LAUNCHING session's pid
        "CLAUDE_CODE_CHILD_SESSION",  # the transcript-persistence gate
        "CLAUDE_CODE_SESSION_ID",  # the launching session's uuid
        "CLAUDE_CODE_ENTRYPOINT",  # how the PARENT was started (cli/sdk/...)
    }
)
# TODO(codex): Codex CLI has no documented inherited session-identity marker --
# its shell_environment_policy sanitizes the child env from the other side, and
# CODEX_HOME/CODEX_API_KEY are configuration, not session state. Add names here
# if one is ever identified; do not guess at them.

# The PRESENTATION overrides. Not session identity -- an opinion about ONE
# process's stdout that has no business outliving the process that formed it.
#
# Second live incident, same mechanism, same day: the harness shell that ran
# `magent up` carried NO_COLOR=1, so all 35 sessions it created rendered
# monochrome ("the texts are all white" over SSH) while the 10 created from a
# normal interactive shell had color.
#
# All four go, symmetrically, and the symmetry is the point: whatever the
# launching shell decided about ITS OWN output, it is the wrong authority for an
# interactive agent pane whose rendering the terminal chain (wt / ssh / psmux /
# ConPTY) is there to negotiate. Stripping NO_COLOR while keeping FORCE_COLOR
# would just be a different shell's opinion winning. A user who genuinely wants
# colorless panes sets it in the shell profile that the pane's own shell sources
# -- which is the authority that survives this strip, and the one that should.
#
# TERM is deliberately NOT touched in either direction. Nothing here removes it,
# and nothing here invents one: psmux/tmux sets the pane's own TERM from
# `default-terminal`, and the POSIX emulators set it for the shell they spawn,
# so a launcher with no TERM at all never gets to decide the pane's.
_PRESENTATION_VARS = frozenset(
    {"NO_COLOR", "FORCE_COLOR", "CLICOLOR", "CLICOLOR_FORCE"}
)

# The one scrub list, public so tests can pin it by name rather than re-typing
# it (a test that restates the list can drift from the list).
SCRUBBED_INHERITED_VARS = _AGENT_SESSION_VARS | _PRESENTATION_VARS


def _is_inherited_marker(key: str) -> bool:
    """True for env vars that belong to the LAUNCHING process, not the child."""
    return key.upper() in SCRUBBED_INHERITED_VARS


def spawn_child_env() -> dict[str, str]:
    """The process environment with every inherited-identity marker removed.

    THE one seam for "what environment does a magent-spawned pane start with?".
    Three families go, and each has its own block comment above: the psmux/tmux
    nesting markers, the agent-harness session markers, and the presentation
    overrides. Every spawn that can end up hosting an agent routes through here
    -- psmux ``new-session`` (via ``psmux.child_env``), the launch-path terminal
    spawns, the IDE launches, and every node ssh call (``remote_mux.run``,
    whose client forwards ``NO_COLOR`` under Debian's default ``SendEnv``) --
    so the list lives in exactly one place.

    On the psmux/tmux half: magent's sessions are SIBLINGS by construction --
    one session per socket, never a session inside a session -- but a magent
    command run from inside a magent psmux window inherits that window's
    ``PSMUX_SESSION``/``TMUX``, and the psmux binary then refuses the child::

        psmux: sessions should be nested with care, unset PSMUX_SESSION to force

    (and, on psmux 3.3.6, still exits 0 while creating nothing). Stripping the
    markers is what makes a bring-up launched from inside a session behave
    exactly like one launched from a bare shell.

    Removing ``TMUX``/``TMUX_PANE`` also removes the ambient default target:
    with them unset, no control command can silently answer for "the calling
    client's own session" -- the same class of bug ``pane_cwd``'s explicit
    ``-t`` exists to close.

    What must SURVIVE, and why: ``TMUX_TMPDIR`` (and any future ``*_TMPDIR``)
    tells the binary WHERE the server sockets live -- it is how you reach a
    server, not a claim to be running inside one. A child without it falls back
    to the default socket dir, finds no server there, and reports every session
    dead. Load-bearing for anyone who relocates their sockets, and proven by
    CI: the browser-upload tier confines its real-tmux shim to a private
    ``TMUX_TMPDIR``, and a blanket ``TMUX*`` strip made the upload page render
    an empty project list.

    Used for CREATION children only. A user-facing ``attach`` client is a
    different question (attaching from inside a pane really IS nesting, and
    psmux's guard is right to fire there) -- see ``attach_client_env``, the
    narrower seam it uses instead -- and psmux's CONTROL/PROBE commands are
    measurably indifferent to all of this, so those call sites keep the
    inherited environment on purpose.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not _is_mux_nesting_marker(key) and not _is_inherited_marker(key)
    }


# Every credential that would stand in for, or outrank, a Claude SUBSCRIPTION
# login: an API key, a gateway's bearer token, and an OAuth token already in
# the environment. A node never runs on any of them but its own subscription
# token (node_auth.py), so none of them may reach the one child that mints it.
CLAUDE_CREDENTIAL_VARS = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"}
)


def claude_mint_env() -> dict[str, str]:
    """``spawn_child_env()`` minus ``CLAUDE_CREDENTIAL_VARS``: THE seam for
    ``claude setup-token`` on this PC (``node_auth.mint_token``). A key in the
    launching shell would make setup-token warn that another credential is in
    use -- and must never be what a node ends up signed in with."""
    return {
        key: value
        for key, value in spawn_child_env().items()
        if key.upper() not in CLAUDE_CREDENTIAL_VARS
    }


def _has_agent_session_marker() -> bool:
    """True when this process was spawned by an agent harness's tool shell."""
    return any(key.upper() in _AGENT_SESSION_VARS for key in os.environ)


def attach_client_env() -> dict[str, str] | None:
    """The environment for a local ATTACH window: colour leak removed, nothing else.

    THE one seam for "what environment does a user-facing attach client start
    with?" -- ``WindowsPlatform.attach_psmux`` and the two local ``wt`` spawns
    in ``cli/attach.py`` (supervised remote panes, ``--no-mux`` ssh panes).
    ``None`` means "spawn with the plain inherited environment", so a caller
    writes ``env=attach_client_env()`` unconditionally and the no-op case costs
    nothing.

    The incident (2026-09-13): ``magent --go`` run from a Claude Code tool
    shell, which sets ``NO_COLOR=1`` (and ``CLAUDECODE=1``) in every subprocess
    it spawns. The created sessions were fine -- they go through
    ``spawn_child_env`` -- but all 57 ATTACH windows inherited ``NO_COLOR`` and
    rendered monochrome around perfectly colourful agents. The psmux client
    honours ``NO_COLOR`` (the string is in the binary), and for an attach window
    the psmux client IS the renderer, so its environment decides what the human
    sees. This is the 2026-08-18 leak one layer up.

    Why this is not just ``spawn_child_env``, in two parts:

    * The presentation strip is CONDITIONAL here. For a created session the
      launching shell's ``NO_COLOR`` is always the wrong authority, because the
      pane's own shell sources the profile that should win. For an attach client
      there is no such second chance: the inherited environment is the only
      environment the renderer will ever have, so a human who deliberately
      exports ``NO_COLOR`` in their shell must keep colourless attach windows.
      An agent-harness session marker is what tells the two apart -- the harness
      set ``NO_COLOR`` for ITS OWN tool output, never for the human's windows,
      so its presence is proof the override was inherited rather than chosen.
      No marker, no strip, byte-for-byte the historical behaviour.
    * The nesting markers SURVIVE, marker or not. Attaching from inside a pane
      really is nesting and psmux's own guard is the right authority on it --
      the exception ``attach_psmux`` has always documented, unchanged.

    The harness's session markers themselves also survive: they are identity for
    a CREATED agent, and an attach client creates no agent. ``TERM`` is never
    touched, here as everywhere. And there is deliberately no knob: a
    ``MAGENT_*`` opt-out would ask the user to configure their way out of a bug
    they did not cause, when the marker already answers the only question that
    matters.
    """
    if not _has_agent_session_marker():
        return None
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _PRESENTATION_VARS
    }


# psmux's own switch for mouse reporting on its SSH input route (its
# FORCE_MOUSE_ENV, src/ssh_input.rs): "0" pins it off, "1" forces it on, unset
# keeps psmux's Windows-build check. It starts with the PSMUX nesting-marker
# prefix, so ``spawn_child_env`` strips it: an attach that ever moves onto that
# seam loses this fix silently. ``in_terminal_attach_env`` therefore builds
# from the plain environment (pinned by test_env_schema.py).
PSMUX_FORCE_MOUSE = "PSMUX_FORCE_MOUSE"


def in_terminal_attach_env() -> dict[str, str] | None:
    """The environment for a psmux attach client that runs IN this terminal.

    The session picker (``magent`` -> pick a session) hands its own terminal to
    ``psmux attach``. When that terminal is an incoming SSH login, the client
    reads its keys on psmux's SSH input route, which turns on any-motion mouse
    tracking (DECSET 1003) and then waits only 50 ms after an ``ESC`` for the
    rest of a sequence. Over a real network an SGR mouse report regularly
    arrives split across that window: psmux forwards a bare Escape (which
    interrupts a running agent turn) and types the tail -- ``5;73;39M`` -- into
    the pane as text, once per mouse movement. Measured 2026-11-28 against
    psmux 3.3.8; master keeps the same 50 ms ceiling and lowers the default.

    So an SSH login gets ``PSMUX_FORCE_MOUSE=0``: no mouse reporting over SSH,
    the keyboard untouched, and local windows (not an SSH login) unchanged.
    A value the human already exported wins, ``1`` included, so mouse over
    SSH stays one ``export`` away for whoever wants it with the risk.

    ``None`` means "spawn with the plain inherited environment", the same
    contract as ``attach_client_env``.
    """
    if not is_ssh_login() or os.environ.get(PSMUX_FORCE_MOUSE):
        return None
    return {**os.environ, PSMUX_FORCE_MOUSE: "0"}


# Git's repo-LOCATING variables: exactly what `git rev-parse --local-env-vars`
# prints (git 2.52; pinned against the installed git by test_env_schema.py).
# A git hook exports GIT_DIR -- an ABSOLUTE path inside a worktree -- and every
# git child of that hook inherits it. A local read aimed by ``-C <path>`` must
# not be silently answered by the repo the hook was fired in instead.
GIT_LOCAL_ENV_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


def git_child_env() -> dict[str, str]:
    """The process environment minus ``GIT_LOCAL_ENV_VARS``: THE seam for a
    local git child that names its repo with ``-C``.

    The incident this closes: magent's launch path (and its test suite, via
    the husky pre-push gate) can run inside a git hook or an agent's tool
    shell. With the hook's GIT_DIR inherited, ``git -C <project> status``
    reads the HOOK's repo, and a test fixture's ``git init --bare`` rewrote a
    real repo's shared config to ``core.bare=true``. Everything else --
    PATH, HOME, GIT_CEILING_DIRECTORIES, the user's config -- survives: those
    bound or configure a search, they do not aim one. (GIT_CONFIG_KEY_<n> /
    GIT_CONFIG_VALUE_<n> are inert once GIT_CONFIG_COUNT is gone.) Matched on
    the upper-cased name, as Windows env keys are case-insensitive."""
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in GIT_LOCAL_ENV_VARS
    }


def config_base() -> Path:
    """The platform-appropriate config base directory."""
    if sys.platform == "win32":
        return appdata_dir()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return xdg_config_home()


def vscode_storage_base() -> Path:
    """The platform-appropriate VS Code workspace storage parent."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", ""))
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
