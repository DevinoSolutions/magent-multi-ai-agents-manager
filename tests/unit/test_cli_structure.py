"""Structural pins for E6 (cli.py -> cli/ package split).

Byte-level --help snapshots (captured from the pre-split baseline), the
command registration sets, an acyclic-import check, and characterization
tests for the two worst-graded functions -- `_config_menu` (radon F/48) and
`_attach_flow` (radon D/29) -- written and green BEFORE their relocation so a
behavior drift during the move is caught immediately. See audit/stage2/E6.md.
"""

from __future__ import annotations

import json
import re
import subprocess

import click
import pytest

from magent import cli


def _normalize_help(output: str) -> str:
    """Click 8.4 brackets the metavar as `[COMMAND]` for `invoke_without_command=True`
    groups (main's own bare --help); click 8.3 renders the same group as `COMMAND`
    (no brackets). This repo's two reachable interpreters resolve different click
    versions (verified: only this one substring differs, on only this one target --
    everything else, incl. every subcommand's help and the full options/commands
    list, is byte-identical across both). Normalizing this one cosmetic bracket
    keeps the pin sensitive to what it exists to catch (a dropped/renamed/
    re-parented command or changed help text) without an environment-dependent
    false failure that has nothing to do with the cli split."""
    return output.replace(
        "[OPTIONS] [COMMAND] [ARGS]...", "[OPTIONS] COMMAND [ARGS]..."
    )


HELP_SNAPSHOTS = {
    (): "Usage: main [OPTIONS] [COMMAND] [ARGS]...\n\n  Open every project in its own terminal and auto-tile across all monitors.\n\nOptions:\n  --go              Skip interactive menu, launch + tile\n  --retile-all      Re-tile every matching window\n  -a, --all         Launch every enabled project -- skip the project checklist\n  -g, --group TEXT  Launch only projects in this group\n  --init            Re-scan and regenerate config\n  --base-dir PATH   Folder to scan with --init\n  --config PATH     Path to config file\n  --force           With --init, overwrite existing config\n  --edit            Open config in your default editor\n  --attach-to TEXT  Attach to remote psmux sessions (host or user@host)\n  --no-mux          With --attach-to: one plain SSH window per project (no\n                    psmux/tmux)\n  --allow-dirty     Node projects: start despite a dirty or unpushed tree\n  --version         Show the version and exit.\n  --help            Show this message and exit.\n\nCommands:\n  attach     Attach to another machine's magent sessions over SSH.\n  attention  Ambient attention signals for your agent fleet.\n  choose     Answer the numbered dialog on SESSION's screen with OPTION (1-9).\n  config     View and modify your magent configuration.\n  docs       Print the full configuration reference (Markdown).\n  doctor     Diagnose the environment: config, env vars, tools, display, dirs.\n  down       Shut down psmux sessions (and optionally the upload server).\n  hooks      Wire agent lifecycle hooks that feed the session-state store.\n  hotkey     Listen for Alt+V to upload clipboard images to psmux sessions.\n  interrupt  Press Escape in SESSION -- Claude Code's interrupt for a...\n  link       Pair this machine with the magent app over the relay.\n  mobile     Show the phone URL + QR for the image-upload app.\n  model      Switch a session's model (and optionally effort), only while...\n  move       Move CHAT to a node, or back here, with its history.\n  new        Start a new project in its own folder, tracked by magent.\n  node       Run projects on a pool of Linux machines over ssh.\n  open       Open ONE running local session in its own terminal window.\n  peek       Print the last LINES of a session's pane -- a read-only glance.\n  remove     Remove a project from magent.\n  send       Deliver a prompt to one running agent by name.\n  serve      Start upload server for mobile image transfer.\n  sessions   List psmux sessions or attach to one.\n  status     Show which psmux sessions and services are currently running.\n  terminal   Windows Terminal keybindings and per-project tab icons.\n  termius    Generate SSH config for Termius — one host that opens all...\n  unlink     Forget this machine's link and ask the relay to revoke it.\n  up         Ensure a persistent psmux session per project (host side of...\n  watch      Live view of every agent session — who needs you, sorted first.\n\n  Need help? Join the mAgent Discord: https://discord.gg/P8g3pzBjDx\n",
    (
        "open",
    ): 'Usage: main open [OPTIONS] SESSION\n\n  Open ONE running local session in its own terminal window.\n\n  SESSION is the exact session id (the psmux socket id `magent sessions --json`\n  lists), matched case-sensitively; no fuzzy match. A session that is not\n  running is refused rather than created. If its window is already open it is\n  focused instead of duplicated. Only the new window is tiled, into the first\n  free slot; nothing else moves. Starts no server and wires no hotkey listener.\n  Put `--` before an id that starts with a dash.\n\n  A window it opens is verified: psmux must show a new client on the session\n  within a few seconds, or the command fails instead of reporting "opened"\n  (psmux refuses an attach made from inside another psmux/tmux session).\n\n  Exit codes: 0 opened or focused, 1 config missing or unreadable, 3 cannot open\n  here (not Windows, no psmux, no wt, non-interactive logon session, launch\n  failed), 4 launched but no psmux client attached in time, 5 not found\n  (unknown, not running, or a cloud pane).\n\nOptions:\n  --json  Print the /api/v1 envelope ({ok, data} or {ok, error}) on stdout, and\n          nothing else there. A usage error still exits 2 with no envelope.\n  --help  Show this message and exit.\n',
    (
        "attention",
    ): "Usage: main attention [OPTIONS]\n\n  Ambient attention signals for your agent fleet.\n\n  Badges every magent: window title with its session state, flashes the taskbar\n  when an agent needs input or errors, and (when enabled in config) sends a\n  Windows toast and/or an ntfy push. States come from the agent-state store that\n  Claude Code hooks / Codex notify already write.\n\nOptions:\n  -d, --daemon      Run detached\n  --stop            Stop the running daemon\n  --interval FLOAT  Seconds between polls (default: attention.pollIntervalS from\n                    config)\n  --help            Show this message and exit.\n",
    (
        "up",
    ): "Usage: main up [OPTIONS]\n\n  Ensure a persistent psmux session per project (host side of `attach`).\n\nOptions:\n  --json            Print session status as JSON without changing anything\n  --all             Recreate every session, not just the ones that are down\n  -g, --group TEXT  Only projects tagged with this group\n  --revive          Re-launch the agent in live sessions whose pane fell back to\n                    a bare shell\n  --allow-dirty     Bring node projects up despite a dirty or unpushed tree\n  --help            Show this message and exit.\n",
    (
        "attach",
    ): "Usage: main attach [OPTIONS] [HOST]\n\n  Attach to another machine's magent sessions over SSH.\n\n  HOST is user@host (omit to be prompted; the prompt defaults to the last host\n  you attached to, falling back to your local config). Default tiles one window\n  per remote psmux session with Alt+V image paste; --no-mux opens a direct SSH\n  window per project instead. -g limits the flow to one project group on the\n  host; -y skips the bring-up prompt.\n\n  Each pane survives a dropped connection and reattaches on its own once the\n  host is reachable again; --no-reconnect restores the old one-shot ssh pane.\n\nOptions:\n  --no-mux          One plain SSH window per project (no psmux/tmux)\n  -g, --group TEXT  Only attach/bring up projects in this group\n  -y, --yes         Skip the bring-up prompt (bring up everything that's down)\n  --no-reconnect    Don't auto-reconnect attach panes when the SSH connection\n                    drops\n  --help            Show this message and exit.\n",
    (
        "hotkey",
    ): "Usage: main hotkey [OPTIONS]\n\n  Listen for Alt+V to upload clipboard images to psmux sessions.\n\n  Only activates when a 'magent:' titled window is focused. Otherwise the\n  keystroke passes through normally.\n\nOptions:\n  -s, --server TEXT  Upload server URL (default: this config's uploadPort on\n                     localhost, else 8033)\n  --ssh-host TEXT    SSH target whose projects F2 opens over VS Code Remote-SSH\n  --help             Show this message and exit.\n",
    (
        "config",
    ): "Usage: main config [OPTIONS] COMMAND [ARGS]...\n\n  View and modify your magent configuration.\n\nOptions:\n  --help  Show this message and exit.\n\nCommands:\n  add           Add a project.\n  base-dir      Set the base directory for project paths.\n  cat           Print this machine's raw config to stdout (host side of...\n  default-tool  Set the default tool for new projects.\n  disable       Disable a project without removing it.\n  edit          Edit another machine's config in your editor, over SSH.\n  enable        Enable a disabled project.\n  layout        Set grid layout.\n  migrate       Migrate the config file to the current schema version,...\n  open          Open config file in your default editor.\n  path          Print the config file path.\n  put           Replace this machine's config with JSON on stdin (host side...\n  remove        Remove a project by path, folder name or title.\n  remove-tool   Remove a tool.\n  set           Set a field on a project.\n  show          Display current configuration.\n  tool          Add or update a tool command.\n",
    (
        "watch",
    ): "Usage: main watch [OPTIONS]\n\n  Live view of every agent session — who needs you, sorted first.\n\n  Rows come from the same state store the attention daemon reads (needs-input\n  and errors on top, time-in-state alongside). Press a row number to focus that\n  session's window; q quits.\n\nOptions:\n  --interval FLOAT  Refresh seconds  [default: 2.0]\n  --help            Show this message and exit.\n",
    (
        "docs",
    ): "Usage: main docs [OPTIONS]\n\n  Print the full configuration reference (Markdown). Pipe to a file or feed to\n  an AI.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "doctor",
    ): "Usage: main doctor [OPTIONS]\n\n  Diagnose the environment: config, env vars, tools, display, dirs.\n\n  One line per check with an actionable hint on warn/fail. Exit 0 when nothing\n  failed (warnings allowed), 1 when any check failed.\n\nOptions:\n  --json  Print check results as JSON\n  --help  Show this message and exit.\n",
    (
        "termius",
    ): "Usage: main termius [OPTIONS]\n\n  Generate SSH config for Termius — one host that opens all projects.\n\n  Connects to the 'magent' psmux session with all project windows inside. Switch\n  windows with Ctrl+B then number/name.\n\nOptions:\n  --host TEXT  SSH hostname or IP (default: Tailscale IP)\n  --user TEXT  SSH username (default: current user)\n  --install    Write entry to ~/.ssh/config\n  --help       Show this message and exit.\n",
    (
        "serve",
    ): "Usage: main serve [OPTIONS]\n\n  Start upload server for mobile image transfer.\n\n  Opens a web page on your phone (via Tailscale) where you pick a project,\n  upload an image, and the file path is auto-pasted into that project's Claude\n  session via psmux send-keys.\n\nOptions:\n  -p, --port INTEGER  Port to listen on (default: the config's upload_port)\n  --host TEXT         Bind a specific address instead of the default (loopback +\n                      Tailscale IP, never the LAN wildcard). Pass 0.0.0.0 to\n                      restore an explicit LAN-wide bind.\n  --ensure            Start the server detached if it isn't already running,\n                      then exit (used by attach).\n  --help              Show this message and exit.\n",
    (
        "mobile",
    ): "Usage: main mobile [OPTIONS]\n\n  Show the phone URL + QR for the image-upload app.\n\n  Scan it once on your phone, then 'Add to Home Screen' to install the uploader\n  as a standalone app -- after that it's one tap to send an image into any\n  magent: session. Run this on the host that serves the uploader.\n\nOptions:\n  -p, --port INTEGER  Upload server port (default: running server, else the\n                      config's upload_port).\n  --host TEXT         Host/IP for the phone URL (default: Tailscale name or IP).\n  --help              Show this message and exit.\n",
    (
        "sessions",
    ): "Usage: main sessions [OPTIONS] [NAME]\n\n  List psmux sessions or attach to one. Usage: magent sessions [name]\n\nOptions:\n  --json  Print live sessions as JSON (name, cwd, model, effort, state) and\n          exit.\n  --v1    Print the /api/v1/sessions?fresh=1 envelope (every SessionRow field)\n          and exit. A missing config is an empty list; an unreadable (broken)\n          one is an unavailable envelope, exit 1.\n  --help  Show this message and exit.\n",
    (
        "status",
    ): "Usage: main status [OPTIONS]\n\n  Show which psmux sessions and services are currently running.\n\nOptions:\n  --json  Print daemon status as JSON\n  --v1    Print the /api/v1/status envelope ({ok, data}); --json keeps its shape\n          until 4.0. An unreadable config is an unavailable envelope, exit 1.\n  --help  Show this message and exit.\n",
    (
        "down",
    ): "Usage: main down [OPTIONS] [NAMES]...\n\n  Shut down psmux sessions (and optionally the upload server).\n\n  Stops every configured session in scope -- not just the ones a liveness probe\n  happens to see -- then re-probes and reports only what it PROVED stopped,\n  naming any survivor.\n\nOptions:\n  -g, --group TEXT  Only sessions in this group\n  --all             Stop EVERY psmux session (killing the agent running in\n                    each), plus the upload server and the Alt+V listener\n  --server          Also stop the upload server\n  --host TEXT       Stop the sessions on this SSH target instead of locally\n                    (default: the host you last attached to, when nothing\n                    matches on this machine)\n  --help            Show this message and exit.\n",
    (
        "new",
    ): "Usage: main new [OPTIONS] NAME\n\n  Start a new project in its own folder, tracked by magent.\n\n  Makes <projects folder>/NAME, adds it to the config, runs `git init` in it and\n  (at a terminal) offers to open it. Where the projects folder is: the config's\n  baseDir -- asked once, at a terminal, when it is not set yet. Exit 0 when\n  created, 1 when refused (nothing is created or written then).\n\nOptions:\n  -g, --group TEXT    Group name\n  -t, --tool TEXT     Tool (claude, codex, vscode, ...)\n  -c, --color TEXT    Tab color (#rrggbb)\n  --title TEXT        Custom window title\n  --in DIR            Create it under DIR instead of the projects folder (stores\n                      an absolute path)\n  --no-git            Do not run `git init` in the folder\n  --open / --no-open  Bring the project up now, or not (default: ask at a\n                      terminal)\n  --json              Print the result as JSON\n  --help              Show this message and exit.\n",
    (
        "remove",
    ): "Usage: main remove [OPTIONS] NAME\n\n  Remove a project from magent. Never deletes its folder or any file.\n\n  NAME is the project's exact name, folder name, title or full path (case-\n  insensitive; never a part of one -- a near miss lists the closest names and\n  removes nothing). Two projects sharing a folder name need the full path. A\n  running session is stopped first -- asked at a terminal, or pass --stop -- so\n  it is not left behind with nothing tracking it. Exit 0 when removed, 1 when\n  refused (nothing changes then).\n\nOptions:\n  --stop  Stop its running session first, without asking\n  --json  Print the result as JSON\n  --help  Show this message and exit.\n",
    (
        "hooks",
    ): "Usage: main hooks [OPTIONS] COMMAND [ARGS]...\n\n  Wire agent lifecycle hooks that feed the session-state store.\n\nOptions:\n  --help  Show this message and exit.\n\nCommands:\n  install  Add magent's state hook to Claude Code so session states stay...\n  status   Show which lifecycle hooks are wired and how fresh the state...\n",
    (
        "hooks",
        "install",
    ): "Usage: main hooks install [OPTIONS]\n\n  Add magent's state hook to Claude Code so session states stay accurate.\n\n  Merges one magent-state-hook entry per lifecycle event into settings.json\n  (idempotent; existing hooks are preserved). Prints the Codex notify recipe --\n  ~/.codex/config.toml is TOML, edited by hand.\n\nOptions:\n  --settings-file PATH  Claude Code settings.json to edit (default:\n                        ~/.claude/settings.json).\n  --help                Show this message and exit.\n",
    (
        "hooks",
        "status",
    ): "Usage: main hooks status [OPTIONS]\n\n  Show which lifecycle hooks are wired and how fresh the state store is.\n\nOptions:\n  --settings-file PATH  Claude Code settings.json to inspect (default:\n                        ~/.claude/settings.json).\n  --help                Show this message and exit.\n",
    (
        "terminal",
    ): "Usage: main terminal [OPTIONS] COMMAND [ARGS]...\n\n  Windows Terminal keybindings and per-project tab icons.\n\nOptions:\n  --help  Show this message and exit.\n\nCommands:\n  icons    Show the per-project tab icons, or remove them.\n  install  Bind Ctrl+Backspace and Shift+Enter so they survive psmux.\n  status   Show the psmux-safe keybindings and the tab icons.\n",
    (
        "terminal",
        "install",
    ): "Usage: main terminal install [OPTIONS]\n\n  Bind Ctrl+Backspace and Shift+Enter so they survive psmux.\n\n  psmux drops key modifiers in transit, so Ctrl+Backspace arrives as a bare\n  Backspace and Shift+Enter submits instead of inserting a newline. These\n  Windows Terminal `sendInput` bindings resolve the chord to bytes BEFORE psmux\n  sees it (the same device Claude Code's `/terminal-setup` uses -- and that\n  refuses to run inside a psmux pane).\n\n  Idempotent, and never clobbers: a key you have already bound to something else\n  is reported and left alone. A timestamped backup lands beside the file before\n  any write.\n\nOptions:\n  --settings-file PATH  Windows Terminal settings.json to edit (default: auto-\n                        detected).\n  --help                Show this message and exit.\n",
    (
        "terminal",
        "status",
    ): "Usage: main terminal status [OPTIONS]\n\n  Show the psmux-safe keybindings and the tab icons. Writes nothing.\n\nOptions:\n  --settings-file PATH  Windows Terminal settings.json to inspect (default:\n                        auto-detected).\n  --help                Show this message and exit.\n",
    (
        "terminal",
        "icons",
    ): "Usage: main terminal icons [OPTIONS]\n\n  Show the per-project tab icons, or remove them.\n\n  Each magent tab opens with a hidden Windows Terminal profile named `magent:\n  <window>`, whose icon is the project's own logo or a generated badge. magent\n  writes them only into a fragment folder it owns outright\n  (%LOCALAPPDATA%/Microsoft/Windows Terminal/Fragments/magent) when a window is\n  launched. Windows Terminal records a small stub per profile in its\n  settings.json, which magent removes when it drops the profile; and magent\n  bumps that file's timestamp (never its contents) so a running Terminal\n  reloads. `--remove` deletes the folder and the stubs; tabs fall back to the\n  default icon until the next launch writes it again (turn that off with\n  `settings.terminalIcons: false` or `MAGENT_WT_ICONS=0`).\n\nOptions:\n  --remove  Delete magent's Windows Terminal fragment (the next launch rewrites\n            it).\n  --help    Show this message and exit.\n",
    (
        "config",
        "show",
    ): "Usage: main config show [OPTIONS]\n\n  Display current configuration.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "migrate",
    ): "Usage: main config migrate [OPTIONS]\n\n  Migrate the config file to the current schema version, persisting any\n  backfilled colors.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "layout",
    ): "Usage: main config layout [OPTIONS] COLUMNS ROWS\n\n  Set grid layout. Usage: magent config layout 3 2\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "base-dir",
    ): "Usage: main config base-dir [OPTIONS] PATH\n\n  Set the base directory for project paths.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "default-tool",
    ): "Usage: main config default-tool [OPTIONS] TOOL\n\n  Set the default tool for new projects.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "tool",
    ): "Usage: main config tool [OPTIONS] NAME COMMAND\n\n  Add or update a tool command. Usage: magent config tool aider 'aider --model\n  sonnet'\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "remove-tool",
    ): "Usage: main config remove-tool [OPTIONS] NAME\n\n  Remove a tool.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "add",
    ): "Usage: main config add [OPTIONS] PATH\n\n  Add a project. Usage: magent config add ./myapp -g INTERNAL -t claude\n\nOptions:\n  -g, --group TEXT       Group name\n  -t, --tool TEXT        Tool (claude, codex, vscode, ...)\n  -c, --color TEXT       Tab color (#rrggbb)\n  --title TEXT           Custom window title\n  --host TEXT            SSH host for remote projects\n  -w, --windows INTEGER  Number of windows\n  --node TEXT            Run it on a node: a nick, or auto\n  --help                 Show this message and exit.\n",
    (
        "config",
        "remove",
    ): "Usage: main config remove [OPTIONS] PATH\n\n  Remove a project by path, folder name or title. Never deletes its folder.\n\n  The same removal as `magent remove`, exact matches only: a running session is\n  stopped first (asked at a terminal, or pass --stop).\n\nOptions:\n  --stop  Stop its running session first, without asking\n  --help  Show this message and exit.\n",
    (
        "config",
        "enable",
    ): "Usage: main config enable [OPTIONS] PATH\n\n  Enable a disabled project.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "disable",
    ): "Usage: main config disable [OPTIONS] PATH\n\n  Disable a project without removing it.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "set",
    ): "Usage: main config set [OPTIONS] PATH FIELD VALUE\n\n  Set a field on a project. Usage: magent config set myapp group INTERNAL\n\n  ``node`` takes a nick under settings.nodes, ``auto`` (placed at bring-up) or\n  ``none`` (run it here again).\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "open",
    ): "Usage: main config open [OPTIONS]\n\n  Open config file in your default editor.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "config",
        "path",
    ): "Usage: main config path [OPTIONS]\n\n  Print the config file path.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "node",
    ): "Usage: main node [OPTIONS] [COMMAND] [ARGS]...\n\n  Run projects on a pool of Linux machines over ssh.\n\nOptions:\n  --help  Show this message and exit.\n\nCommands:\n  account  Set the aswap account every chat on NICK runs as (a number or an...\n  add      Add a machine to the node pool and set it up, in one go.\n  auth     The Claude subscription token node sessions sign in with.\n  check    Can NICK (or every node) take a chat: ssh, tmux, claude, git,...\n  doctor   Check a node, or every node: tools, the Claude subscription...\n  list     Every node: its ssh target, account, live chats against its cap,...\n  plan     Show where a node project would run and what it would ship.\n  push     Re-ship a project's non-git files (.env* etc.) to its node.\n  recall   Bring a node session home, or move it to another node.\n  remove   Take a node out of the pool.\n  setup    Prepare a machine once: packages, a per-person user, your key,...\n  sync     Mirror every node's sessions, load and agent state onto this PC.\n",
    (
        "node",
        "doctor",
    ): "Usage: main node doctor [OPTIONS] [NICK]\n\n  Check a node, or every node: tools, the Claude subscription token, git's\n  GitHub access, locale, disk, and this PC's sync daemon and snapshot.\n\n  Exit 0 when nothing failed (warnings allowed), 1 when a check failed, 2 when\n  NICK is not in settings.nodes.\n\nOptions:\n  --json  Print the rows as JSON\n  --help  Show this message and exit.\n",
    (
        "node",
        "auth",
    ): "Usage: main node auth [OPTIONS] COMMAND [ARGS]...\n\n  The Claude subscription token node sessions sign in with.\n\nOptions:\n  --help  Show this message and exit.\n\nCommands:\n  refresh  Mint a new Claude subscription token on this PC (`claude...\n  status   Show whether this PC holds a Claude subscription token, and...\n",
    (
        "node",
        "auth",
        "refresh",
    ): "Usage: main node auth refresh [OPTIONS]\n\n  Mint a new Claude subscription token on this PC (`claude setup-token`: one\n  browser approval) and push it to every configured node.\n\n  Run it when `magent node doctor` says Anthropic rejected a node's token, or\n  when magent says the token is near its year's end. A node that does not answer\n  gets it at its next bring-up, and a session there picks it up when it next\n  starts. Exit 0 when a token was minted, 1 when none was, 2 without a terminal\n  to approve it in.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "node",
        "auth",
        "status",
    ): "Usage: main node auth status [OPTIONS]\n\n  Show whether this PC holds a Claude subscription token, and until when. Never\n  shows the token. Exit 0 for a usable token, 1 otherwise.\n\nOptions:\n  --help  Show this message and exit.\n",
    (
        "node",
        "setup",
    ): "Usage: main node setup [OPTIONS] NICK\n\n  Prepare a machine once: packages, a per-person user, your key, Claude Code,\n  the Claude subscription token and GitHub access, then the user scope and a\n  check.\n\n  Logs in as root@<host> for this one hop. Idempotent: every step prints\n  ok/did/skip. The first setup mints this PC's Claude subscription token\n  (`claude setup-token`: one browser approval) and every later one reuses it;\n  the Claude login itself is never copied. Git reaches GitHub over https with\n  your gh login. Exit 0 when nothing failed, 1 when a step failed, 2 when\n  nothing was sent (unknown nick, bad user name, no public key).\n\nOptions:\n  --user TEXT  A Unix user to create on the node (repeatable; default: the\n               node's user).\n  --key FILE   This PC's ssh PUBLIC key to authorize (default:\n               ~/.ssh/id_ed25519.pub, then id_ecdsa, id_rsa).\n  --help       Show this message and exit.\n",
    (
        "node",
        "add",
    ): "Usage: main node add [OPTIONS] HOST\n\n  Add a machine to the node pool and set it up, in one go.\n\n  With --no-setup nothing runs on the node and nothing is asked: the node is\n  written to settings.nodes and `magent node check <nick>` says what, if\n  anything, it still lacks.\n\n  HOST is a name or an alias from your ssh config; setup logs in as root@HOST\n  once. Writes settings.nodes (creating the config if there is none), then runs\n  `magent node setup` inline and checks the node. The first node asks for one\n  browser approval (the Claude subscription token). Adding a host already in the\n  pool sets it up again. Exit 0 when the node is ready, 1 when a step failed\n  (the node stays in the pool: rerun `magent node setup <nick>`), 2 when nothing\n  was written.\n\nOptions:\n  --nick TEXT                The node's short name (1-6 of a-z 0-9 -; default:\n                             from HOST).\n  --user TEXT                The Unix user sessions run as there (default: your\n                             login).\n  --key FILE                 This PC's ssh PUBLIC key to authorize (default:\n                             ~/.ssh/id_ed25519.pub, ...).\n  --account TEXT             The aswap account chats run as there (magent calls\n                             `aswap run <account>` on the node and never signs\n                             in).\n  --max-chats INTEGER RANGE  At most this many chats there.  [x>=1]\n  --no-setup                 Only record the node: no root login, no installs,\n                             no questions. For a machine whose user already has\n                             tmux, git, claude and aswap.\n  --json                     With --no-setup: print one JSON envelope.\n  --help                     Show this message and exit.\n",
    (
        "node",
        "remove",
    ): "Usage: main node remove [OPTIONS] NICK\n\n  Take a node out of the pool. Edits the config only: the machine, its users and\n  its files are left as they are.\n\n  A project that would be left with no node -- pinned to NICK, or auto with NICK\n  the last node -- runs on this PC instead: at a terminal you are asked (default\n  yes), elsewhere pass --local. Refused while a session is placed there (bring\n  it home first: magent node recall <name> --local). Exit 0 when removed, 1 when\n  refused, 2 when NICK is not a node.\n\nOptions:\n  --local  Run the projects that would be left without a node (pinned to NICK,\n           or auto with no node left) on this PC, in the same save.\n  --help   Show this message and exit.\n",
    (
        "node",
        "plan",
    ): "Usage: main node plan [OPTIONS] [PROJECT]\n\n  Show where a node project would run and what it would ship. Writes nothing.\n\n  The same placement a launch makes -- the node-map, the load history and, for a\n  node with too few recent samples, one live reading -- but nothing is recorded\n  and nothing is started.\n\nOptions:\n  --all   Every enabled node project.\n  --help  Show this message and exit.\n",
    (
        "node",
        "push",
    ): "Usage: main node push [OPTIONS] PROJECT\n\n  Re-ship a project's non-git files (.env* etc.) to its node.\n\n  A cloud project's files are handed off by hand instead.\n\nOptions:\n  --yes   Cloud: record the hand-off without asking.\n  --help  Show this message and exit.\n",
    (
        "node",
        "recall",
    ): "Usage: main node recall [OPTIONS] PROJECT\n\n  Bring a node session home, or move it to another node.\n\n  Pulls once more, reports the node's last commit per repo, stops the session,\n  installs its conversation and memory where the destination's Claude looks, and\n  clears the placement. A node that does not answer is reported, never fatal:\n  what was already pulled is used. A cloud session comes home by teleport\n  (`--local` prints the command).\n\nOptions:\n  --to NICK      Move the session to this node and resume it there.\n  --local        Bring the session home and print the command that resumes it.\n  --allow-dirty  Bring node projects up despite a dirty or unpushed tree\n  --help         Show this message and exit.\n",
    (
        "node",
        "sync",
    ): "Usage: main node sync [OPTIONS]\n\n  Mirror every node's sessions, load and agent state onto this PC.\n\n  Each tick makes one ssh per node, running pull.sh: the node's tmux session\n  list, a load sample, and the transcript and state files that changed since the\n  last pull for the sessions this PC placed there. `magent serve` keeps it\n  running whenever a project has a node; run it by hand to debug.\n\nOptions:\n  -d, --daemon  Run detached\n  --once        Run one tick in the foreground, then exit\n  --stop        Stop the running daemon\n  --help        Show this message and exit.\n",
}

TOP_LEVEL_COMMANDS = [
    "attach",
    "attention",
    "choose",
    "config",
    "docs",
    "doctor",
    "down",
    "hooks",
    "hotkey",
    "interrupt",
    "link",
    "mobile",
    "model",
    "move",
    "new",
    "node",
    "open",
    "peek",
    "remove",
    "send",
    "serve",
    "sessions",
    "status",
    "terminal",
    "termius",
    "unlink",
    "up",
    "watch",
]
TERMINAL_SUBCOMMANDS = ["icons", "install", "status"]
NODE_SUBCOMMANDS = [
    "account",
    "add",
    "auth",
    "check",
    "doctor",
    "list",
    "plan",
    "push",
    "recall",
    "remove",
    "setup",
    "sync",
]
CONFIG_SUBCOMMANDS = [
    "add",
    "base-dir",
    "cat",
    "default-tool",
    "disable",
    "edit",
    "enable",
    "layout",
    "migrate",
    "open",
    "path",
    "put",
    "remove",
    "remove-tool",
    "set",
    "show",
    "tool",
]


def test_help_snapshots(runner):
    """The primary anti-drift net: fails the instant a command's help output
    changes shape, is dropped, renamed, or re-parented during the split."""
    for args, expected in HELP_SNAPSHOTS.items():
        result = runner.invoke(cli.main, [*list(args), "--help"])
        assert result.exit_code == 0
        assert _normalize_help(result.output) == _normalize_help(expected), (
            f"help output drifted for args={args!r}"
        )


def test_version_snapshot(runner):
    result = runner.invoke(cli.main, ["--version"])
    assert result.exit_code == 0
    assert re.search(r"\d+\.\d+", result.output)


def test_registration_set_top_level():
    assert sorted(cli.main.commands) == TOP_LEVEL_COMMANDS


def test_registration_set_config_subcommands():
    assert sorted(cli.main.commands["config"].commands) == CONFIG_SUBCOMMANDS


def test_registration_set_terminal_subcommands():
    assert sorted(cli.main.commands["terminal"].commands) == TERMINAL_SUBCOMMANDS


def test_registration_set_node_subcommands():
    assert sorted(cli.main.commands["node"].commands) == NODE_SUBCOMMANDS


def test_acyclic_imports():
    """magent.cli and magent.upload_server must both import standalone --
    upload_server's deferred `_find_config`/`find_config` import and cli's
    command-module registration must never form a load cycle."""
    import magent.cli
    import magent.upload_server  # noqa: F401  # reason: imported for its load side-effect — this is the acyclic-import probe


class TestConfigMenuCharacterization:
    """Pins _config_menu (radon F/48) BEFORE it moves into cli/config_editor.py
    (E6.md Step 0 / Step 8). Scripts click.prompt/click.getchar to: set the
    window grid to 3x2, toggle Happy mobile on, then back out -- and asserts
    the on-disk JSON mutations plus a stable echo substring per choice."""

    def test_scripted_grid_and_happy_toggle(self, tmp_path, monkeypatch, capsys):
        config_file = tmp_path / "magent.config.json"
        config_file.write_text(
            json.dumps(
                {
                    "layout": {"columns": 2, "rows": 1},
                    "settings": {
                        "defaultTool": "claude",
                        "tools": {"claude": "claude --continue"},
                    },
                    "projects": [{"path": "myapp"}],
                }
            )
        )

        responses = iter(["1", "3", "2", "5", "b"])
        monkeypatch.setattr(click, "prompt", lambda *a, **k: next(responses))
        monkeypatch.setattr(click, "getchar", lambda *a, **k: "\n")

        cli._config_menu(config_file)

        data = json.loads(config_file.read_text(encoding="utf-8"))
        assert data["layout"]["columns"] == 3
        assert data["layout"]["rows"] == 2
        assert data["settings"]["happy"] is True

        out = capsys.readouterr().out
        assert "Window grid set to" in out
        assert "Happy mobile" in out and "enabled" in out


class _FakeProc:
    """Stand-in for a subprocess.Popen handle: records that it was waited on."""

    def __init__(self, rc: int = 0) -> None:
        self._rc = rc
        self.waited = False

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return self._rc

    def kill(self) -> None:  # pragma: no cover - only on the timeout path
        pass


class TestAttachFlowCharacterization:
    """Pins _attach_flow (radon D/29) BEFORE it moves into cli/attach.py
    (E6.md Step 0 / Step 10). SSH/subprocess/tiling/hotkey/platform are all
    mocked at the cli module's names -- the psmux path must spawn exactly one
    `wt ... --title magent:<name>` per up-session and hand the titles to
    _tile_titles; the no-host path must prompt and exit 1 when left blank."""

    def test_psmux_path_spawns_and_tiles(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            "magent.cli.attach._LAST_HOST_FILE", tmp_path / "last-attach-host"
        )
        status = {
            "up": [{"name": "myapp"}],
            "down": [],
            "uploadPort": 8033,
            "projects": [{"name": "myapp", "path": "myapp"}],
        }
        # Mock at the ssh boundary: the status query now flows through
        # _ssh_capture (so _attach_flow can diagnose failures), not _ssh_json.
        monkeypatch.setattr(
            "magent.cli.attach._ssh_capture",
            lambda *a, **k: (0, json.dumps(status), ""),
        )
        popen_calls = []
        procs = []

        def fake_popen(args, **k):
            popen_calls.append(args)
            procs.append(_FakeProc())
            return procs[-1]

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        tiled = []

        def fake_tile(titles):
            # The serve --ensure hop is started BEFORE tiling so its SSH
            # round-trip rides under the tiling poll rather than following it.
            assert popen_calls[-1][0] == "ssh"
            assert not procs[-1].waited
            tiled.append(titles)

        monkeypatch.setattr("magent.cli.attach._tile_titles", fake_tile)
        monkeypatch.setattr(
            "magent.cli.attach._maybe_start_hotkey",
            lambda url, ssh_host=None: 1234,
        )

        class _FakePlat:
            def supports_attach_windows(self) -> bool:
                return True

            def supports_hotkey(self) -> bool:
                return True

            def supports_window_nudge(self) -> bool:
                # The post-tiling geometry nudge has its own tests
                # (test_attach.py::TestAttachFlowReclaimsGeometry); this pin
                # is about the spawn/tile shape, so opt out of it here.
                return False

            def supports_process_scan(self) -> bool:
                # Same reason: the post-spawn handshake-casualty check is pinned
                # by test_attach.py::TestSpawnRetryAfterHandshakeFailure, so opt
                # this pin out of it and keep it about the spawn/tile shape.
                return False

            def supports_window_close(self) -> bool:
                return False

            def supports_wt_profiles(self) -> bool:
                # Tab icons have their own pins (test_attach_tab_icons.py).
                return False

            def snapshot_windows(self) -> dict[str, int]:
                # Nothing open locally: every up-session gets a fresh window.
                return {}

        monkeypatch.setattr("magent.platform.get_platform", _FakePlat)
        monkeypatch.setattr("time.sleep", lambda s: None)

        cli._attach_flow("user@host", no_mux=False, group=None, yes=False)

        # One wt spawn per up-session, plus the overlapped serve --ensure hop.
        assert len(popen_calls) == 2
        assert "wt" in popen_calls[0]
        assert "--title" in popen_calls[0]
        assert "magent:myapp" in popen_calls[0]
        assert popen_calls[1][0] == "ssh"
        assert popen_calls[1][-1] == "magent serve -p 8033 --ensure"
        assert procs[-1].waited
        assert tiled == [["magent:myapp"]]

    def test_no_host_prompts_then_exits(self, monkeypatch):
        from tests.conftest import FakePlatform

        monkeypatch.setattr(
            "magent.platform.get_platform",
            lambda: FakePlatform(supports_attach_windows=True),
        )
        monkeypatch.setattr("magent.cli.attach._default_attach_host", lambda: None)
        monkeypatch.setattr("magent.cli.attach._read_last_host", lambda: None)
        prompted = []

        def fake_prompt(text, **k):
            prompted.append(text)
            return ""

        monkeypatch.setattr(click, "prompt", fake_prompt)

        with pytest.raises(SystemExit) as exc_info:
            cli._attach_flow(None, no_mux=False, group=None, yes=False)

        assert exc_info.value.code == 1
        assert len(prompted) == 1
