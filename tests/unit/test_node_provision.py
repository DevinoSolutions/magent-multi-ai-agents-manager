"""Provisioning a node: the user scope this PC ships (nodes.user_scope), the
payload that carries it (remote_mux.build_payload / provision), and the node
scripts that apply it (provision.sh / setup.sh / doctor.sh -- run under real
bash on POSIX; the pool is Linux)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from magent import cli, nodes, remote_mux
from magent.cli import hooks_cmd
from magent.nodes import UserScope

if TYPE_CHECKING:
    from pathlib import Path


class TestTheNodeStateHookIsWiredLikeThisPcs:
    def test_it_is_wired_into_the_same_events(self):
        assert remote_mux.HOOK_EVENTS == hooks_cmd._EVENTS

    def test_each_entry_has_the_shape_hooks_install_writes(self, runner, tmp_path):
        settings = tmp_path / "settings.json"
        runner.invoke(cli.main, ["hooks", "install", "--settings-file", str(settings)])
        written = json.loads(settings.read_text(encoding="utf-8"))["hooks"]
        command = hooks_cmd._hook_command()
        assert {
            event: entries[0] for event, entries in written.items()
        } == remote_mux.state_hook_entries(command)

    def test_the_node_command_runs_the_installed_script_from_home(self):
        (hook,) = remote_mux.state_hook_entries()["Stop"]["hooks"]
        assert hook["command"] == '"$HOME/.magent/bin/state-hook.sh" --source claude'


CLAUDE_OAUTH_DECOY = {
    "accessToken": "sk-ant-oat01-DECOY-ACCESS",
    "refreshToken": "sk-ant-ort01-DECOY-REFRESH",
    "expiresAt": 1893456000000,
    "scopes": ["user:inference"],
    "subscriptionType": "max",
}


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _pc_home(
    tmp_path: Path,
    *,
    settings: object = None,
    claude_json: object = None,
    credentials: object = None,
    known_marketplaces: object = None,
) -> Path:
    """A PC home under tmp_path holding only the files a test names."""
    home = tmp_path / "pc"
    home.mkdir(parents=True, exist_ok=True)
    if settings is not None:
        _write_json(home / ".claude" / "settings.json", settings)
    if claude_json is not None:
        _write_json(home / ".claude.json", claude_json)
    if credentials is not None:
        _write_json(home / ".claude" / ".credentials.json", credentials)
    if known_marketplaces is not None:
        _write_json(
            home / ".claude" / "plugins" / "known_marketplaces.json", known_marketplaces
        )
    return home


def _scope(**overrides: object) -> UserScope:
    fields: dict[str, object] = {
        "settings": {},
        "mcp_servers": {},
        "mcp_oauth": {},
        "plugins": (),
        "marketplaces": {},
        "skills": (),
        "notes": (),
    }
    fields.update(overrides)
    return UserScope(**fields)


class TestUserScopeSettingsAndMcp:
    def test_an_empty_home_ships_nothing(self, tmp_path):
        assert nodes.user_scope(_pc_home(tmp_path)) == _scope()

    def test_settings_ship_whole_minus_what_never_ships(self, tmp_path):
        home = _pc_home(
            tmp_path,
            settings={
                "model": "opus",
                "apiKeyHelper": "~/bin/key.sh",
                "env": {
                    "FOO": "1",
                    "ANTHROPIC_API_KEY": "sk-ant-api03-DECOY",
                    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-DECOY",
                },
            },
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {"model": "opus", "env": {"FOO": "1"}}
        assert scope.notes == (
            "settings.apiKeyHelper: never shipped",
            "settings.env.ANTHROPIC_API_KEY: never shipped",
            "settings.env.CLAUDE_CODE_OAUTH_TOKEN: never shipped",
        )

    def test_this_pcs_own_state_hook_is_left_behind(self, tmp_path):
        home = _pc_home(
            tmp_path,
            settings={
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "C:/x/magent-state-hook.EXE --source claude",
                                },
                                {"type": "command", "command": "node notify.mjs"},
                            ]
                        }
                    ],
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python -m magent.state_hook --source claude",
                                }
                            ]
                        }
                    ],
                }
            },
        )
        assert nodes.user_scope(home).settings == {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "node notify.mjs"}]}]
            }
        }

    def test_a_broken_settings_file_is_a_note_not_a_crash(self, tmp_path):
        home = _pc_home(tmp_path)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text("{nope", encoding="utf-8")
        scope = nodes.user_scope(home)
        assert scope.settings == {}
        assert scope.notes == ("settings.json: not valid JSON, skipped",)

    def test_user_mcp_servers_come_from_claude_json_alone(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://docs.example/mcp"},
                    "bad": "not-an-object",
                },
                "oauthAccount": {"emailAddress": "decoy@example.com"},
                "projects": {
                    "C:/x": {"mcpServers": {"proj": {"type": "stdio", "command": "x"}}}
                },
            },
        )
        assert nodes.user_scope(home).mcp_servers == {
            "docs": {"type": "http", "url": "https://docs.example/mcp"}
        }

    def test_a_stdio_server_on_a_pc_path_stays_behind_and_so_does_its_env(
        self, tmp_path
    ):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "github": {
                        "type": "stdio",
                        "command": "C:\\Users\\x\\.local\\bin\\github-mcp.exe",
                        "args": [],
                        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_DECOY"},
                    }
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_servers == {}
        assert scope.notes == (
            "mcp github: not shipped -- its command is a path on this PC",
        )
        assert "ghp_DECOY" not in repr(scope)

    def test_a_portable_stdio_server_is_a_candidate_the_node_decides(self, tmp_path):
        # Kept in the scope: provision asks the node `command -v npx` first and
        # drops it (env and all) before the payload is built if the node lacks it.
        spec = {
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "x"],
            "env": {"K": "v"},
        }
        home = _pc_home(tmp_path, claude_json={"mcpServers": {"x": spec}})
        scope = nodes.user_scope(home)
        assert scope.mcp_servers == {"x": spec}
        assert nodes.stdio_programs(scope) == {"x": "npx"}

    def test_a_loopback_server_stays_behind_without_echoing_its_url(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "local": {
                        "type": "http",
                        "url": "http://127.0.0.1:9000/mcp?key=SECRET",
                    }
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_servers == {}
        assert scope.notes == (
            "mcp local: not shipped -- PC-local: its url is a loopback or link-local address",
        )
        assert "SECRET" not in repr(scope)

    def test_mcp_oauth_ships_only_for_shipped_servers(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://docs.example/mcp"}
                }
            },
            credentials={
                "claudeAiOauth": CLAUDE_OAUTH_DECOY,
                "mcpOAuth": {
                    "docs|0123456789abcdef": {
                        "serverName": "docs",
                        "accessToken": "mcp-docs-token",
                    },
                    "gone|fedcba9876543210": {
                        "serverName": "gone",
                        "accessToken": "mcp-gone-token",
                    },
                },
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_oauth == {
            "docs|0123456789abcdef": {
                "serverName": "docs",
                "accessToken": "mcp-docs-token",
            }
        }
        assert scope.notes == ("mcpOAuth: 1 entry for servers not shipped left out",)

    def test_the_claude_login_never_enters_the_scope(self, tmp_path):
        home = _pc_home(
            tmp_path,
            credentials={"claudeAiOauth": CLAUDE_OAUTH_DECOY, "mcpOAuth": {}},
        )
        assert "DECOY" not in repr(nodes.user_scope(home))


LOCAL = "PC-local: its url is a loopback or link-local address"
PC_PATH = "its command is a path on this PC"
NOT_A_NAME = "its command is not a plain program name"


def _fullwidth(text: str) -> str:
    """``text`` in full-width forms (U+FF01..U+FF5E): a spelling NFKC folds
    back to ASCII. Built, not typed, so no ambiguous literal sits in source."""
    return "".join(chr(ord(c) + 0xFEE0) for c in text)


# Invisible characters IDNA maps to nothing (nameprep table B.1).
SHY = chr(0xAD)  # soft hyphen
ZWSP = chr(0x200B)  # zero-width space


class TestHowEachServerIsClassified:
    """DECISION-12 + the transport rule: a remote http/sse server ships; an
    http server on loopback/link-local is PC-local; a stdio server whose
    command or args name a Windows path is PC-bound (never guessed down to a
    basename); any other stdio server is a CANDIDATE -- None here -- that
    provision ships only if the node resolves its program (`command -v`)."""

    @pytest.mark.parametrize(
        ("spec", "reason"),
        [
            ({"type": "http", "url": "https://mcp.example.com/mcp"}, None),
            ({"type": "sse", "url": "https://mcp.example.com/sse"}, None),
            ({"url": "https://mcp.example.com/mcp"}, None),
            ({"command": "npx", "args": ["x"]}, None),
            ({"type": "stdio", "command": "npx"}, None),
            (
                {
                    "type": "stdio",
                    "command": "C:\\nvm4w\\nodejs\\node",
                    "args": ["s.js"],
                },
                PC_PATH,
            ),
            ({"type": "stdio", "command": "C:/x/stealthy.exe"}, PC_PATH),
            (
                {
                    "type": "stdio",
                    "command": "uv",
                    "args": ["run", "--script", "C:\\x\\s.py"],
                },
                PC_PATH,
            ),
            ({"type": "stdio", "command": "\\\\server\\share\\x.exe"}, PC_PATH),
            ({"type": "stdio"}, "a stdio server with no command"),
            ({"type": "http", "url": "http://localhost:3000/mcp"}, LOCAL),
            ({"type": "http", "url": "http://api.localhost/mcp"}, LOCAL),
            ({"type": "http", "url": "http://127.0.0.1:9100/mcp"}, LOCAL),
            ({"type": "http", "url": "http://127.8.0.1/mcp"}, LOCAL),
            ({"type": "http", "url": "http://[::1]:3000/mcp"}, LOCAL),
            ({"type": "http", "url": "http://0.0.0.0:3000/mcp"}, LOCAL),
            ({"type": "http", "url": "http://169.254.10.1/mcp"}, LOCAL),
            ({"type": "http", "url": "http://[fe80::1]/mcp"}, LOCAL),
            ({"type": "http"}, "an http server with no url"),
            ({"type": "http", "url": "not a url"}, "its url has no host"),
            ("npx", "not an object"),
            # Loopback spelled the ways a resolver still accepts (inet_aton
            # forms, a root-dot FQDN, an IPv4-mapped IPv6 address).
            ({"type": "http", "url": "http://localhost./mcp"}, LOCAL),
            ({"type": "http", "url": "http://127.1:9100/mcp"}, LOCAL),
            ({"type": "http", "url": "http://0x7f000001/mcp"}, LOCAL),
            ({"type": "http", "url": "http://2130706433/mcp"}, LOCAL),
            ({"type": "http", "url": "http://0/mcp"}, LOCAL),
            ({"type": "http", "url": "http://[::ffff:127.0.0.1]/mcp"}, LOCAL),
            ({"type": "http", "url": "https://dead.beef.example/mcp"}, None),
            # A PC path anywhere in a word, in cwd, or behind whitespace/quotes.
            (
                {
                    "type": "stdio",
                    "command": "node",
                    "args": ["--require=C:\\x\\h.js", "s.js"],
                },
                PC_PATH,
            ),
            (
                {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "x"],
                    "cwd": "C:\\Users\\me\\proj",
                },
                PC_PATH,
            ),
            ({"type": "stdio", "command": "node", "args": [" C:\\x.js"]}, PC_PATH),
            ({"type": "stdio", "command": '"C:/Program Files/x.exe"'}, PC_PATH),
            (
                {"type": "stdio", "command": "npx", "args": ["https://x.example/a"]},
                None,
            ),
            # The node's `command -v` gets the first word: it must be a name.
            ({"type": "stdio", "command": "npx;id"}, NOT_A_NAME),
            ({"type": "stdio", "command": "$(id)"}, NOT_A_NAME),
            # Option syntax, a relative path (resolved against the wrong cwd on
            # the node) and a bare dot (a shell builtin to `command -v`).
            ({"type": "stdio", "command": "--help"}, NOT_A_NAME),
            ({"type": "stdio", "command": "./run.sh"}, NOT_A_NAME),
            ({"type": "stdio", "command": "bin/tool"}, NOT_A_NAME),
            ({"type": "stdio", "command": "."}, NOT_A_NAME),
            # An absolute POSIX path is the node's to resolve (command -v).
            ({"type": "stdio", "command": "/usr/bin/node"}, None),
            # Loopback behind percent-encoding or full-width characters.
            ({"type": "http", "url": "http://%31%32%37.0.0.1:3456/mcp"}, LOCAL),
            (
                {"type": "http", "url": f"http://{_fullwidth('localhost')}/mcp"},
                LOCAL,
            ),
            (
                {"type": "http", "url": f"http://{_fullwidth('127')}.0.0.1/mcp"},
                LOCAL,
            ),
            # The ideographic full stop, which IDNA reads as a dot.
            (
                {"type": "http", "url": "http://127" + chr(0x3002) + "0.0.1/mcp"},
                LOCAL,
            ),
            # WHATWG (Node) reads "\" as "/" in a special-scheme url: this host
            # is 127.0.0.1 to the client, remote.example to a naive urlsplit.
            ({"type": "http", "url": r"http://127.0.0.1\@remote.example/mcp"}, LOCAL),
            # Characters IDNA maps to nothing: a soft hyphen, a zero-width space.
            ({"type": "http", "url": f"http://loc{SHY}alhost/mcp"}, LOCAL),
            ({"type": "http", "url": f"http://lo{ZWSP}calhost/mcp"}, LOCAL),
            ({"type": "http", "url": f"http://127.0.0.1{SHY}/mcp"}, LOCAL),
            ({"type": "http", "url": "http://localhost../mcp"}, LOCAL),
            ({"type": "http", "url": f"http://loc{SHY}alhost../mcp"}, LOCAL),
            # A mapped-to-nothing character hiding a trailing dot from rstrip.
            ({"type": "http", "url": f"http://localhost.{SHY}:1/"}, LOCAL),
            ({"type": "http", "url": f"http://127.0.0.1.{ZWSP}:1/"}, LOCAL),
        ],
    )
    def test_the_reason_a_server_stays_behind(self, spec, reason):
        assert nodes.mcp_skip_reason(spec) == reason

    @pytest.mark.parametrize(
        ("command", "program"),
        [("npx", "npx"), ("  uvx  ", "uvx"), ("node --experimental x", "node")],
    )
    def test_a_candidates_program_is_the_first_token_of_its_command(
        self, command, program
    ):
        scope = _scope(mcp_servers={"s": {"type": "stdio", "command": command}})
        assert nodes.stdio_programs(scope) == {"s": program}

    def test_an_http_server_has_no_program(self):
        scope = _scope(mcp_servers={"d": {"type": "http", "url": "https://d.example"}})
        assert nodes.stdio_programs(scope) == {}


class TestDroppingWhatTheNodeLacks:
    def test_a_candidate_whose_program_the_node_lacks_goes_with_its_env_and_oauth(self):
        scope = _scope(
            mcp_servers={
                "x": {"type": "stdio", "command": "npx", "env": {"K": "SECRET"}},
                "docs": {"type": "http", "url": "https://d.example"},
            },
            mcp_oauth={"x|0": {"serverName": "x"}, "docs|0": {"serverName": "docs"}},
        )
        kept = nodes.without_missing_programs(scope, found=frozenset())
        assert kept.mcp_servers == {
            "docs": {"type": "http", "url": "https://d.example"}
        }
        assert kept.mcp_oauth == {"docs|0": {"serverName": "docs"}}
        assert kept.notes == (
            "mcp x: not shipped -- `npx` is not on the node (command -v)",
        )
        assert "SECRET" not in repr(kept)

    def test_a_candidate_the_node_resolves_is_kept(self):
        scope = _scope(mcp_servers={"x": {"type": "stdio", "command": "npx"}})
        assert nodes.without_missing_programs(scope, found=frozenset({"npx"})) == scope

    def test_a_command_that_is_not_a_program_name_is_never_probed_and_never_ships(
        self,
    ):
        # A scope a wrapper (plan K) built without user_scope's filter.
        scope = _scope(
            mcp_servers={"x": {"type": "stdio", "command": "npx;id", "env": {"K": "S"}}}
        )
        assert nodes.stdio_programs(scope) == {}
        kept = nodes.without_missing_programs(scope, found=frozenset({"npx;id"}))
        assert kept.mcp_servers == {}
        assert kept.notes == (f"mcp x: not shipped -- {NOT_A_NAME}",)


# One decoy per credential shape the Claude login can take (D5): an API key, an
# OAuth access token, an OAuth refresh token. Every test below plants them
# under names the key-based rules do not know and asserts none survives.
API_DECOY = "sk-ant-api03-DECOY-API"
OAT_DECOY = "sk-ant-oat01-DECOY-OAT"
ORT_DECOY = "sk-ant-ort01-DECOY-ORT"
# Every settings.env / MCP env name that never ships: the Anthropic credential
# variables, plus the switches and tokens of a non-Anthropic backend.
BACKEND_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_VERTEX",
)


class TestTheClaudeLoginNeverShipsUnderAnyName:
    """The key-name rule (NEVER_SHIPPED_ENV: exact names) cannot see a Claude
    credential pasted under another name, so it is also matched by VALUE
    wherever it sits. Every other ANTHROPIC_* / CLAUDE_* env entry is user
    configuration and ships by name."""

    def test_only_the_named_credential_env_entries_stay_behind(self, tmp_path):
        home = _pc_home(
            tmp_path,
            settings={
                "env": {
                    "ANTHROPIC_BASE_URL": "https://gateway.example",
                    "ANTHROPIC_MODEL": "opus",
                    "CLAUDE_CODE_OAUTH_TOKEN": "t",
                    "ANTHROPIC_CUSTOM_HEADERS": "Authorization: Bearer x",
                    "KEEP": "1",
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {
            "env": {
                "ANTHROPIC_BASE_URL": "https://gateway.example",
                "ANTHROPIC_MODEL": "opus",
                "KEEP": "1",
            }
        }
        assert scope.notes == (
            "settings.env.ANTHROPIC_CUSTOM_HEADERS: never shipped",
            "settings.env.CLAUDE_CODE_OAUTH_TOKEN: never shipped",
        )

    def test_the_deny_lists_are_exactly_these(self):
        assert frozenset(BACKEND_ENV) == nodes.NEVER_SHIPPED_ENV
        assert nodes.NEVER_SHIPPED_SETTINGS == (
            "apiKeyHelper",
            "awsAuthRefresh",
            "awsCredentialExport",
        )

    def test_a_non_anthropic_backend_never_overrides_the_nodes_login(self, tmp_path):
        # Bedrock/Vertex/Foundry switches and their tokens hold no sk-ant value,
        # so only the name rule can keep them here (spec §7, D5).
        home = _pc_home(
            tmp_path,
            settings={
                "awsAuthRefresh": "aws sso login",
                "awsCredentialExport": "~/bin/creds.sh",
                "env": dict.fromkeys(BACKEND_ENV, "x") | {"KEEP": "1"},
            },
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {"env": {"KEEP": "1"}}
        assert scope.notes == (
            "settings.awsAuthRefresh: never shipped",
            "settings.awsCredentialExport: never shipped",
            *(f"settings.env.{name}: never shipped" for name in sorted(BACKEND_ENV)),
        )

    @pytest.mark.parametrize("name", BACKEND_ENV)
    def test_an_mcp_server_carrying_a_named_credential_in_its_env_stays_behind(
        self, name
    ):
        spec = {"type": "stdio", "command": "npx", "env": {name: "gateway-token"}}
        assert nodes.mcp_skip_reason(spec) == "it holds a Claude credential"

    def test_a_named_credential_in_a_pc_bound_servers_env_keeps_the_transport_reason(
        self,
    ):
        spec = {
            "type": "stdio",
            "command": "C:\\x\\srv.exe",
            "env": {"ANTHROPIC_AUTH_TOKEN": "gateway-token"},
        }
        assert nodes.mcp_skip_reason(spec) == PC_PATH

    def test_an_env_name_holding_the_marker_is_never_echoed(self, tmp_path):
        # A decoy NAME with a benign value: the value rule reads keys too, so
        # the entry stays behind -- and no note ever spells the name out.
        home = _pc_home(
            tmp_path, settings={"env": {"ANTHROPIC_sk-ant-abc": "1", "KEEP": "1"}}
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {"env": {"KEEP": "1"}}
        assert scope.notes == (
            "settings.env.(a name holding one): holds a Claude credential, never shipped",
        )
        assert "sk-ant-" not in "\n".join(scope.notes)

    def test_a_credential_value_in_settings_goes_wherever_it_sits(self, tmp_path):
        home = _pc_home(
            tmp_path,
            settings={
                "model": "opus",
                "env": {"MY_KEY": API_DECOY, "KEEP": "1"},
                "statusLine": {"type": "command", "command": f"x --t {ORT_DECOY}"},
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": f"T={OAT_DECOY} run"},
                                {"type": "command", "command": "node notify.mjs"},
                            ]
                        }
                    ],
                    "SessionEnd": [
                        {"hooks": [{"type": "command", "command": f"y {API_DECOY}"}]}
                    ],
                },
            },
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {
            "model": "opus",
            "env": {"KEEP": "1"},
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "node notify.mjs"}]}]
            },
        }
        assert scope.notes == (
            "settings.env.MY_KEY: holds a Claude credential, never shipped",
            "settings.hooks.Stop: a hook holding a Claude credential, never shipped",
            "settings.hooks.SessionEnd: a hook holding a Claude credential, never shipped",
            "settings.statusLine: holds a Claude credential, never shipped",
        )
        assert "DECOY" not in repr(scope)

    @pytest.mark.parametrize(
        "spec",
        [
            {
                "type": "http",
                "url": "https://m.example",
                "headers": {"x-api-key": API_DECOY},
            },
            {
                "type": "stdio",
                "command": "npx",
                "env": {"ANTHROPIC_API_KEY": API_DECOY},
            },
            {"type": "stdio", "command": "npx", "args": ["--token", OAT_DECOY]},
            {"type": "sse", "url": f"https://m.example/sse?t={ORT_DECOY}"},
        ],
    )
    def test_an_mcp_server_holding_one_stays_behind(self, spec):
        assert nodes.mcp_skip_reason(spec) == "it holds a Claude credential"

    @pytest.mark.parametrize(
        ("spec", "reason"),
        [
            (
                {
                    "type": "http",
                    "url": "http://127.0.0.1:9100/mcp",
                    "headers": {"x-api-key": API_DECOY},
                },
                LOCAL,
            ),
            (
                {
                    "type": "stdio",
                    "command": "C:\\x\\srv.exe",
                    "env": {"ANTHROPIC_API_KEY": API_DECOY},
                },
                PC_PATH,
            ),
        ],
    )
    def test_the_transport_reason_wins_over_the_credential_one(self, spec, reason):
        # The credential check runs LAST: plan K's relay keys on the loopback
        # reason, and the server stays on this PC either way.
        assert nodes.mcp_skip_reason(spec) == reason

    def test_that_server_and_its_oauth_never_enter_the_scope(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "llm": {
                        "type": "stdio",
                        "command": "npx",
                        "env": {"ANTHROPIC_API_KEY": API_DECOY},
                    },
                    "docs": {"type": "http", "url": "https://docs.example/mcp"},
                }
            },
            credentials={
                "claudeAiOauth": CLAUDE_OAUTH_DECOY,
                "mcpOAuth": {
                    "llm|0": {"serverName": "llm", "accessToken": "mcp-llm"},
                    "docs|0": {"serverName": "docs", "accessToken": "mcp-docs"},
                },
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_servers == {
            "docs": {"type": "http", "url": "https://docs.example/mcp"}
        }
        assert scope.mcp_oauth == {
            "docs|0": {"serverName": "docs", "accessToken": "mcp-docs"}
        }
        assert scope.notes == (
            "mcp llm: not shipped -- it holds a Claude credential",
            "mcpOAuth: 1 entry for servers not shipped left out",
        )
        assert "DECOY" not in repr(scope)

    def test_an_oauth_entry_holding_one_stays_behind(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://docs.example/mcp"}
                }
            },
            credentials={
                "mcpOAuth": {
                    "docs|0": {"serverName": "docs", "refreshToken": ORT_DECOY},
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_oauth == {}
        assert scope.notes == (
            "mcpOAuth docs: holds a Claude credential, never shipped",
        )
        assert "DECOY" not in repr(scope)

    def test_no_decoy_survives_a_home_that_plants_them_everywhere(self, tmp_path):
        home = _pc_home(
            tmp_path,
            settings={
                "apiKeyHelper": f"echo {API_DECOY}",
                "env": {
                    "ANTHROPIC_API_KEY": API_DECOY,
                    "ANTHROPIC_AUTH_TOKEN": OAT_DECOY,
                    "CLAUDE_CODE_OAUTH_TOKEN": OAT_DECOY,
                    "OTHER": ORT_DECOY,
                },
                "permissions": {"allow": [f"Bash(curl -H {API_DECOY})"]},
                "statusLine": {"type": "command", "command": f"s {ORT_DECOY}"},
                "hooks": {
                    "Stop": [
                        {"hooks": [{"type": "command", "command": f"h {OAT_DECOY}"}]}
                    ],
                    f"Ev{API_DECOY}": [
                        {"hooks": [{"type": "command", "command": "x"}]}
                    ],
                },
            },
            claude_json={
                "oauthAccount": {"accessToken": OAT_DECOY},
                "primaryApiKey": API_DECOY,
                "customApiKeyResponses": {"approved": [API_DECOY[-20:]]},
                "mcpServers": {
                    "a": {
                        "type": "http",
                        "url": "https://a.example",
                        "headers": {"k": OAT_DECOY},
                    },
                    "b": {"type": "stdio", "command": "uvx", "env": {"T": ORT_DECOY}},
                    "c": {"type": "http", "url": f"https://c.example/?k={API_DECOY}"},
                    "d": {"type": "stdio", "command": "npx", "args": [OAT_DECOY]},
                    f"srv-{ORT_DECOY}": {"type": "http", "url": "https://n.example"},
                    "clean": {"type": "http", "url": "https://clean.example"},
                },
                "projects": {"C:/x": {"mcpServers": {"p": {"env": {"K": API_DECOY}}}}},
            },
            credentials={
                "claudeAiOauth": CLAUDE_OAUTH_DECOY,
                "mcpOAuth": {
                    "a|0": {"serverName": "a", "accessToken": OAT_DECOY},
                    f"clean|{OAT_DECOY}": {"serverName": "clean", "accessToken": "ok"},
                },
            },
        )
        scope = nodes.user_scope(home)
        # Not vacuous: the one clean server still ships.
        assert scope.mcp_servers == {
            "clean": {"type": "http", "url": "https://clean.example"}
        }
        assert scope.mcp_oauth == {}
        assert "DECOY" not in repr(scope)
        assert "sk-ant-" not in repr(scope)
        assert "sk-ant-" not in "\n".join(scope.notes)
        assert (
            "mcp (a name holding one): not shipped -- it holds a Claude credential"
            in (scope.notes)
        )
        assert "mcpOAuth clean: holds a Claude credential, never shipped" in (
            scope.notes
        )

    def test_an_oauth_entry_for_another_url_stays_behind(self, tmp_path):
        # Same server name, a different issuer's url: a stale token, never shipped.
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://docs.example/mcp"}
                }
            },
            credentials={
                "mcpOAuth": {
                    "docs|0": {
                        "serverName": "docs",
                        "serverUrl": "https://old.example/mcp",
                    },
                    "docs|1": {
                        "serverName": "docs",
                        "serverUrl": "https://docs.example/mcp",
                    },
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_oauth == {
            "docs|1": {"serverName": "docs", "serverUrl": "https://docs.example/mcp"}
        }
        assert scope.notes == ("mcpOAuth docs: issued for another url, left out",)

    def test_several_stale_entries_for_one_server_are_one_note(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://docs.example/mcp"}
                }
            },
            credentials={
                "mcpOAuth": {
                    f"docs|{i}": {
                        "serverName": "docs",
                        "serverUrl": f"https://old{i}.example/mcp",
                    }
                    for i in range(2)
                }
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_oauth == {}
        assert scope.notes == (
            "mcpOAuth docs: issued for another url, left out (2 entries)",
        )


# settings.env entries naming an endpoint: shipped as configured when remote,
# held back when they point at this PC (on the node, 127.0.0.1 is the NODE --
# claude would send the node user's own bearer to whoever binds that port).
ENDPOINT_ENV = (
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
)


class TestAnEndpointThatPointsAtThisPcNeverShips:
    def test_the_endpoint_names_are_exactly_these(self):
        assert frozenset(ENDPOINT_ENV) == nodes.PC_ENDPOINT_ENV

    @pytest.mark.parametrize("name", ENDPOINT_ENV)
    @pytest.mark.parametrize(
        "value",
        [
            "http://127.0.0.1:3456",
            "http://localhost.:3456",
            "http://127.1:3456",
            "http://%31%32%37.0.0.1:3456",
            f"http://{_fullwidth('localhost')}:3456",
            "127.0.0.1:8080",
            "  127.0.0.1:3456",
            "http://localhost..:3456",
            r"http://127.0.0.1\@remote.example",
            r"127.0.0.1\@remote.example:3128",
            f"https://loc{SHY}alhost:3456",
            r"ws://127.0.0.1\@remote.example",
            r"wss://127.0.0.1\@remote.example",
            # Not a special scheme: "\" is no separator, so the host is what
            # follows the "@" -- here this PC.
            r"socks5://remote.example\@127.0.0.1",
        ],
    )
    def test_a_local_endpoint_stays_behind_with_a_note(self, tmp_path, name, value):
        home = _pc_home(tmp_path, settings={"env": {name: value, "KEEP": "1"}})
        scope = nodes.user_scope(home)
        assert scope.settings == {"env": {"KEEP": "1"}}
        assert scope.notes == (
            f"settings.env.{name}: points at this PC, never shipped",
        )

    @pytest.mark.parametrize(
        "value",
        [
            "https://gateway.example/v1",
            "http://10.0.0.5:4000",
            "proxy.corp.example:3128",
            # Not a special scheme: the "\" stays in the userinfo, and the
            # host is remote.example.
            r"socks5://127.0.0.1\@remote.example",
        ],
    )
    def test_a_remote_endpoint_ships(self, tmp_path, value):
        home = _pc_home(tmp_path, settings={"env": {"ANTHROPIC_BASE_URL": value}})
        scope = nodes.user_scope(home)
        assert scope.settings == {"env": {"ANTHROPIC_BASE_URL": value}}
        assert scope.notes == ()

    @pytest.mark.parametrize("value", ["http://[::1", "http://", "", 3456, None])
    def test_an_endpoint_that_names_no_host_stays_behind(self, tmp_path, value):
        home = _pc_home(tmp_path, settings={"env": {"HTTPS_PROXY": value}})
        scope = nodes.user_scope(home)
        assert scope.settings == {"env": {}}
        assert scope.notes == (
            "settings.env.HTTPS_PROXY: not a url with a host, never shipped",
        )

    def test_an_unrelated_local_url_is_the_users_own_business(self, tmp_path):
        # Only the endpoint names are checked; any other env entry ships.
        env = {"MY_APP_URL": "http://127.0.0.1:8000"}
        home = _pc_home(tmp_path, settings={"env": env})
        assert nodes.user_scope(home).settings == {"env": env}


class TestAMalformedPcFileIsANoteNotACrash:
    def test_a_settings_file_that_is_not_utf8(self, tmp_path):
        home = _pc_home(tmp_path)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_bytes(b'{"model": "\xff"}')
        scope = nodes.user_scope(home)
        assert scope.settings == {}
        assert scope.notes == ("settings.json: not valid UTF-8, skipped",)

    def test_a_url_that_does_not_parse(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {"v6": {"type": "http", "url": "http://[::1/mcp"}}
            },
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_servers == {}
        assert scope.notes == ("mcp v6: not shipped -- its url does not parse",)

    def test_an_oauth_entry_whose_server_name_is_not_a_string(self, tmp_path):
        home = _pc_home(
            tmp_path,
            claude_json={
                "mcpServers": {"docs": {"type": "http", "url": "https://docs.example"}}
            },
            credentials={"mcpOAuth": {"odd|0": {"serverName": ["docs"]}}},
        )
        scope = nodes.user_scope(home)
        assert scope.mcp_oauth == {}
        assert scope.notes == ("mcpOAuth: 1 entry for servers not shipped left out",)

    def test_a_bom_written_by_a_windows_tool_is_read_through(self, tmp_path):
        home = _pc_home(tmp_path)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_bytes(
            b'\xef\xbb\xbf{"model": "opus"}'
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {"model": "opus"}
        assert scope.notes == ()

    @pytest.mark.parametrize("depth", [65, 500, 100_000])
    def test_a_file_nested_too_deep_is_refused_before_it_is_walked(
        self, tmp_path, depth
    ):
        home = _pc_home(tmp_path)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(
            '{"a":' * depth + "1" + "}" * depth, encoding="utf-8"
        )
        scope = nodes.user_scope(home)
        assert scope.settings == {}
        assert scope.notes == ("settings.json: nested deeper than 64 levels, skipped",)

    def test_nesting_at_the_limit_still_ships(self, tmp_path):
        home = _pc_home(tmp_path)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(
            '{"a":' * 63 + "[1]" + "}" * 63, encoding="utf-8"
        )
        scope = nodes.user_scope(home)
        assert scope.notes == ()
        assert "a" in scope.settings

    def test_an_unreadable_file_without_an_os_message(self, tmp_path, monkeypatch):
        home = _pc_home(tmp_path, settings={"model": "opus"})
        real = type(home).read_text

        def read_text(self: Path, *args: object, **kwargs: object) -> str:
            if self.name == "settings.json":
                raise OSError
            return real(self, *args, **kwargs)

        monkeypatch.setattr(type(home), "read_text", read_text)
        scope = nodes.user_scope(home)
        assert scope.settings == {}
        assert scope.notes == ("settings.json: unreadable (OSError), skipped",)
