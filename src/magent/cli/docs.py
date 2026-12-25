"""The `magent docs` command: a pure-string Markdown generator for the full
config reference. No I/O beyond stdout via click.echo.

Three hand-written tables (`_PROJECT_FIELD_DOCS`, `_SETTINGS_FIELD_DOCS`,
`_CLI_COMMAND_DOCS`) supply the prose; `_generate_docs` only lays it out.
"""

from __future__ import annotations

import click

from magent.cli.app import main
from magent.config import LayoutConfig, Settings

_PROJECT_FIELD_DOCS: list[tuple[str, str, str, str]] = [
    ("path", "string", "*(required)*", "Absolute, or relative to `baseDir`."),
    ("group", "string", "none", "Tag for group launches (`-g`)."),
    (
        "tool",
        "string",
        "`defaultTool`",
        "`claude`, `codex`, `cursor-agent`, `agy`, `vscode`, `cursor`, or any custom tool.",
    ),
    ("color", "string", "derived", "Terminal tab color (`#rrggbb`)."),
    ("title", "string", "folder name", "Window title for matching."),
    ("enabled", "boolean", "`true`", "Set `false` to skip without deleting."),
    ("happy", "boolean", "inherit", "Override global Happy setting for this project."),
    ("host", "string", "none", "SSH target for remote projects."),
    ("remotePath", "string", "`path`", "Remote directory when different from `path`."),
    (
        "windows",
        "list",
        "none",
        'List of window objects `{"name", "tool", "command"}` with per-window tool/command overrides. Legacy `int` / `["name1", "name2"]` forms still parse (normalized by `magent config migrate`).',
    ),
    (
        "node",
        "string",
        "none",
        (
            "Run this project's session on a pool machine: a nick from "
            "`settings.nodes`. A node holds a git clone at your current branch. "
            'Exclusive with `host`. `"auto"` lets magent choose: the node with '
            "the lowest load score over the sync daemon's last 30 minutes of "
            "samples (a node under 10% free memory is skipped while another is "
            "above it), and the project stays there until that node leaves "
            '`settings.nodes`; `magent node plan` shows the choice. `"cloud"` runs '
            "the project as a Claude cloud session (`claude --cloud`) hosted in a "
            "local pane; see `cloudTask`."
        ),
    ),
    (
        "push",
        "list",
        "none",
        (
            "Extra files (relative to the project) shipped to the node at bring-up, "
            "on top of the auto-detected gitignored `.env*`, "
            "`.claude/settings.local.json`, `CLAUDE.local.md` and `.mcp.json`. A "
            "missing file is a warning, not an error."
        ),
    ),
    (
        "icon",
        "string",
        "auto",
        (
            "Image shown on this project's Windows Terminal tab: a PNG or ICO "
            "(at most 1 MB), relative to the project or absolute. Without it "
            "magent uses a logo the repo already ships (a favicon or app icon) "
            "and otherwise draws a badge in the project's tab color. An "
            "unreadable file is skipped with a warning. Windows Terminal 1.24+."
        ),
    ),
    (
        "cloudTask",
        "string",
        "none",
        (
            'The task a `"node": "cloud"` project\'s Claude cloud session starts '
            "on (1-200 chars; letters, digits, spaces, `, . _ / : -`). A cloud "
            "project runs the `claude` tool; with another tool, or without a "
            "task, it loads but its cloud session is never created."
        ),
    ),
    (
        "nodeAccount",
        "string",
        "the node's `account`",
        (
            "The aswap account (a slot number or an email) this chat runs as on "
            "its node, over the node's own `account`. magent never signs in: it "
            "runs `aswap run <account>` there, and `magent node check` names the "
            "`aswap login` to run when the account is not on the node."
        ),
    ),
    (
        "needsLocalBrowser",
        "bool",
        "`false`",
        (
            "This chat drives a browser on this PC, so it cannot run on a node. "
            "`magent move` refuses it and a config that also sets `node` does "
            "not load."
        ),
    ),
]


_SETTINGS_FIELD_DOCS: list[tuple[str, str, str, str]] = [
    (
        "defaultTool",
        "string",
        '`"claude"`',
        "AI tool launched in each project unless overridden.",
    ),
    (
        "settleSeconds",
        "int",
        "`3`",
        "Seconds to wait for windows to appear before tiling.",
    ),
    ("launchDelayMs", "int", "`400`", "Delay between launching each terminal (ms)."),
    (
        "happy",
        "boolean",
        "`false`",
        "Enable [Happy](https://github.com/slopus/happy) to access sessions from mobile/web.",
    ),
    (
        "psmux",
        "boolean",
        "`false`",
        "Run CLI agents in psmux sessions (Windows). Attach from SSH with `psmux attach -t <name>`.",
    ),
    (
        "uploadServer",
        "boolean",
        "`false`",
        "Auto-start upload server for mobile image transfer when psmux launches.",
    ),
    ("uploadPort", "int", "`8033`", "Port for the upload server."),
    (
        "windowTitlePrefix",
        "boolean",
        "`true`",
        (
            "Prefix every window title with `magent:` so the attention daemon's "
            "badges, the Alt+V hotkey, and `magent-name` tiling can recognize magent "
            "windows. Set `false` for bare project-name titles — then title badges, "
            "the Alt+V hotkey, and `project_from_title` no-op, and launch-path tiling "
            "falls back to exact-title matching. `magent attach` windows always keep "
            "the prefix: there the title carries the psmux session id (P3-01), so it "
            "is load-bearing, not cosmetic."
        ),
    ),
    (
        "terminalIcons",
        "boolean",
        "`true`",
        (
            "Give every magent tab a real image icon (Windows Terminal 1.24+): "
            "magent keeps a hidden profile per project in its own settings "
            "fragment and opens the tab with it. Set `false` to remove the "
            "fragment and get Windows Terminal's default icon back. "
            "`magent terminal status` shows what is installed."
        ),
    ),
    (
        "tools",
        "object",
        '`{"claude": ..., "codex": ..., "cursor-agent": ..., "agy": ...}`',
        "Map of tool names to shell commands. Add custom tools here.",
    ),
    ("ssh.shell", "string", '`"bash -lc"`', "Shell wrapper for remote SSH commands."),
    (
        "attention.badge",
        "boolean",
        "`true`",
        "Attention daemon rewrites window titles with a state badge (`magent:[!] name`).",
    ),
    (
        "attention.flash",
        "boolean",
        "`true`",
        "Flash the taskbar button when a session needs input or errors.",
    ),
    (
        "attention.toast",
        "boolean",
        "`false`",
        "Windows toast on needs-input/error (requires the optional `winotify` extra).",
    ),
    (
        "attention.ntfy",
        "boolean",
        "`false`",
        "Push needs-input/error to an ntfy topic (set `MAGENT_NTFY_TOPIC`).",
    ),
    (
        "attention.notifyOnDone",
        "boolean",
        "`false`",
        (
            "Also push toast/ntfy when an agent finishes (enters `done`). Opt-in; "
            "does nothing unless `toast` or `ntfy` is on."
        ),
    ),
    (
        "attention.pollIntervalS",
        "number",
        "`2`",
        (
            "Seconds between daemon polls. Every tick also sweeps the psmux "
            "fleet's process priority and, when `uploadServer` is on, probes the "
            "upload server -- so a shorter interval multiplies real work, not "
            "just repaints. `magent attention --interval` overrides it for one run."
        ),
    ),
    (
        "attention.stalenessWorkingS",
        "number",
        "`1800`",
        (
            "Seconds after which a `working` record stops counting as working. "
            "This is what keeps a session killed mid-turn from showing "
            "'still going...' forever."
        ),
    ),
    (
        "attention.stalenessNeedsInputS",
        "number",
        "`3600`",
        "The same window for `needs-input`.",
    ),
    (
        "attention.debounceS",
        "number",
        "`300`",
        (
            "Minimum seconds between pushes for the same session in the same "
            "state. Gates `toast`/`ntfy` only -- title badges and the taskbar "
            "flash are never debounced."
        ),
    ),
    (
        "attention.stateTtlDays",
        "int",
        "`14`",
        (
            "Days a session's state record survives in `~/.magent/state/` before "
            "the sweep deletes it."
        ),
    ),
    (
        "nodes",
        "object",
        "`{}`",
        (
            'Pool machines a project can run on, keyed by nick: `{"second": {"host": '
            '"build-box", "user": "alice", "root": "~/magent"}}`. A nick is 1-6 '
            "characters of `a-z`, `0-9` and `-` (it is drawn in the status bar); "
            "`auto` and `cloud` are not nicks: they are a project's `node` "
            "placements. `user` defaults to your local username at use time; "
            "`root` is where project clones live on the node. Optional: `account`, "
            "the aswap account (slot number or email) every chat there runs as "
            "(`aswap run <account>`; without it a session uses the node's Claude "
            "subscription token), and `maxChats`, the most sessions magent starts "
            "on that node."
        ),
    ),
    (
        "nodeSync.pullIntervalS",
        "int",
        "`30`",
        (
            "Seconds between the sync daemon's pulls of node transcripts and agent "
            "state. Every pull is one ssh connection per node, so a shorter interval "
            "costs connections, not just freshness."
        ),
    ),
    (
        "nodeSync.sampleIntervalS",
        "int",
        "`60`",
        'Seconds between node load samples; `"node": "auto"` placement reads this history.',
    ),
    (
        "nodeSync.historyH",
        "int",
        "`24`",
        "Hours of load history kept per node for placement.",
    ),
    (
        "idleReap.enabled",
        "boolean",
        "`true`",
        (
            "Let `magent serve` park a FINISHED agent that has been idle past "
            "`afterMinutes`: hard-kill its process tree, keep the pane and "
            "window, and type a resume notice. Windows only. Set `false` to "
            'disable (`"idleReap": false` is shorthand for the same); any '
            "other non-boolean is a config error, never read as on. "
            "`MAGENT_IDLE_REAP=0` overrides this at runtime."
        ),
    ),
    (
        "idleReap.afterMinutes",
        "int",
        "`120`",
        (
            "Minutes a finished agent must sit idle before it is parked. Values "
            "below 30 are raised to 30 (the floor)."
        ),
    ),
    (
        "link.remoteControl",
        "boolean",
        "`false`",
        (
            "Let devices paired with `magent link` send text, choose, interrupt, "
            "change model, start/stop sessions and edit projects. Off, they can "
            "only watch and upload. Set by `magent link --remote-control` / "
            "`--no-remote-control`; any non-boolean is a config error, never "
            "read as on."
        ),
    ),
]


# The CLI-commands table: (invocation, what it does). Hand-written on purpose
# -- these descriptions say what a command is FOR and what is surprising about
# it, which a generator reading click's one-line help could not. The price of
# hand-writing is drift, and it was paid: nine commands once shipped with no
# row at all. `tests/unit/test_docs.py` walks the real click registry and fails
# until every registered command has a row here, in both directions.
_CLI_COMMAND_DOCS: list[tuple[str, str]] = [
    ("magent", "Interactive menu."),
    (
        "magent --go",
        (
            "Launch + tile, skip menu. On a terminal it first shows a project "
            "checklist (everything checked, grouped by `group`) so you can "
            "launch a subset; off a terminal there is no prompt and every "
            "enabled project launches."
        ),
    ),
    (
        "magent --go --all",
        (
            "Launch + tile every enabled project with no checklist. `-a` is the "
            "short form; it is what a script or CI already gets for free."
        ),
    ),
    ("magent --retile-all", "Re-tile every matching window."),
    ("magent -g <name>", "Launch only projects in a group."),
    (
        "magent --init",
        (
            "Re-scan sessions and regenerate config. Refuses with exit 1 if a "
            "config already exists; `--force` overwrites it."
        ),
    ),
    ("magent --init --base-dir <dir>", "Generate config from a folder of repos."),
    ("magent --edit", "Open config in your default editor."),
    ("magent docs", "Print this reference (pipe to file for AI context)."),
    (
        "magent up",
        (
            "(Host side) ensure a persistent psmux session per project, and start "
            "the upload server when `settings.uploadServer` is on. On Windows an "
            "SSH login lands in logon Session 0, which has no desktop -- there this "
            "re-runs itself on yours instead, per `MAGENT_SESSION0_POLICY`."
        ),
    ),
    (
        "magent up --json",
        (
            "Print session status (up/down/projects) as JSON. Creates nothing -- "
            "this is the read `magent attach` polls over SSH -- though it does "
            "refresh each live session's psmux status line."
        ),
    ),
    ("magent up -g <group>", "Bring up sessions for only one project group."),
    (
        "magent attach [host]",
        (
            "From another PC: bring host sessions up over SSH, tile locally, Alt+V "
            "hotkey. Each psmux pane is supervised and reattaches itself once the "
            "host is reachable again -- except with `--no-reconnect` (a plain "
            "one-shot ssh pane), with `--no-mux` (its direct-ssh windows are never "
            "supervised), or when `magent-attach-client` is not on PATH (every pane "
            "degrades to bare ssh, with one warning)."
        ),
    ),
    (
        "magent attach <host> -g <group>",
        "Attach to only one project group on the host.",
    ),
    (
        "magent attach <host> --no-mux",
        "Attach with a direct SSH window per project (no psmux/tmux).",
    ),
    ("magent --attach-to <host>", "(deprecated alias for `magent attach <host>`)."),
    (
        "magent status",
        (
            "Show which psmux sessions, the upload server, the Alt+V listener and "
            "the attention daemon are running, plus a count of agents waiting on "
            "you. Exit 0 healthy, 1 no readable config, 3 degraded (a dead upload "
            "server, a stale or dead listener, or a stale/crashed attention daemon)."
        ),
    ),
    (
        "magent doctor",
        (
            "Check the environment one line at a time -- config, env vars, tools, "
            "monitors, Alt+V, psmux -- most with a repair hint when they warn or "
            "fail. Exits 1 only if a check FAILED; warnings still pass. "
            "`--json` for the same as data, including monitor topology."
        ),
    ),
    (
        "magent watch",
        (
            "Live table of every session in the agent-state store, whoever needs you "
            "first -- so a fleet with no lifecycle hooks wired shows nothing (see "
            "`magent hooks install`). Keys 1-9 focus that window, `q` quits; on "
            "POSIX the key needs Enter after it."
        ),
    ),
    (
        "magent attention",
        (
            "Ambient signals for the whole fleet: badge each `magent:` title with "
            "its session state, flash the taskbar on needs-input/error, and (per "
            "`settings.attention`) toast or ntfy. Every poll also sweeps the psmux "
            "fleet back to above-normal priority, and revives `magent serve` when "
            "`settings.uploadServer` is on and `MAGENT_UPLOAD_SUPERVISOR` has not "
            "turned the supervisor off."
        ),
    ),
    (
        "magent attention -d",
        (
            "The same, detached, one per machine. Its heartbeat shows in `magent "
            "status`; `--stop` ends it, and so does `down --all`. A running "
            "`magent serve` restarts one that crashed or that a reboot took down "
            "(never one you stopped); `MAGENT_ATTENTION_SUPERVISOR=0` opts out."
        ),
    ),
    (
        "magent hooks install",
        (
            "Wire magent's state hook into Claude Code's lifecycle events, so "
            "session states are reported by the agent rather than scraped off a "
            "screen. Idempotent; prints the Codex `notify` recipe to paste "
            "yourself."
        ),
    ),
    (
        "magent hooks status",
        "Show which lifecycle events are wired and how fresh the state store is.",
    ),
    (
        "magent down",
        (
            "Shut down every psmux session this config lists in scope -- "
            "deliberately not just the ones a liveness probe happens to see -- then "
            "re-probe and report only what it PROVED stopped, naming any survivor. "
            "Falls back to the host you last attached to when none are local."
        ),
    ),
    ("magent down -g <group>", "Shut down only one group's sessions."),
    ("magent down <name> [<name>...]", "Shut down specific sessions by name."),
    (
        "magent down --all",
        (
            "Stop every session, the upload server, the Alt+V listener and the "
            "attention daemon. The broadest shutdown there is -- a plain `down` "
            "leaves all three of those daemons running."
        ),
    ),
    (
        "magent down --host <user@host>",
        (
            "Run the same shutdown on that machine over SSH, closing the local "
            "attach windows first."
        ),
    ),
    (
        "magent serve",
        (
            "Start the upload server for mobile image transfer. Binds loopback plus "
            "this machine's Tailscale IP, and never the LAN wildcard: there is no "
            "auth token, so that bind IS the access control. Phone upload stays "
            "dark until Tailscale is up."
        ),
    ),
    (
        "magent serve -p 9090",
        "Use a custom port (default: this config's `uploadPort`, else 8033).",
    ),
    (
        "magent serve --host 0.0.0.0",
        (
            "Deliberately bind LAN-wide instead. The escape hatch, not a default -- "
            "see the bind note above before using it."
        ),
    ),
    (
        "magent link",
        (
            "Pair this machine with the magent app through the relay "
            "(api.magent.now): prints a QR code and an 8-character code, waits "
            "for the app to claim it, then asks whether paired devices may "
            "drive sessions (remote control, off by default). `--add-device` "
            "pairs one more device; `--no-qr` prints the link instead; "
            "`--remote-control` / `--no-remote-control` on a linked machine "
            "only flips that setting. Needs the `[link]` extra. Everything the "
            "relay carries is end-to-end encrypted; `magent serve` holds the "
            "connection (one serve per machine runs it)."
        ),
    ),
    (
        "magent link --status",
        (
            "Show the link's state, relay, host id, paired devices and remote "
            "control, which serve runs the link, and a warning when that serve "
            "reads remote control from another config file (`--json` for scripts)."
        ),
    ),
    (
        "magent unlink",
        (
            "Forget the link: asks the relay to revoke this machine (best "
            "effort) and deletes `~/.magent/link.json`."
        ),
    ),
    (
        "magent mobile",
        (
            "Print the uploader's phone URL and a QR for it, so you can scan once "
            "and Add to Home Screen. Run it on the machine that serves the uploader."
        ),
    ),
    (
        "magent termius",
        (
            "Print an SSH config block for a single `magent` host that opens the "
            "session picker on connect. `--install` writes it into `~/.ssh/config` "
            "between markers, replacing its own previous block."
        ),
    ),
    ("magent hotkey", "Listen for Alt+V to upload clipboard images (standalone)."),
    (
        "magent terminal install",
        "Bind Ctrl+Backspace / Shift+Enter in Windows Terminal so they survive psmux.",
    ),
    (
        "magent terminal status",
        (
            "Report whether those keybindings are installed, conflicting or "
            "missing, then list the tab-icon profiles in magent's fragment."
        ),
    ),
    (
        "magent terminal icons",
        (
            "Show the per-project Windows Terminal tab icons magent writes "
            "(each profile and whether its icon is the config's, the repo's own "
            "logo or a generated badge). `--remove` deletes the fragment; the "
            "next launch writes it again unless `settings.terminalIcons` is off."
        ),
    ),
    ("magent sessions", "List active psmux sessions, pick one to attach."),
    ("magent sessions <name>", "Attach directly to a psmux session by name."),
    (
        "magent sessions --json",
        (
            "Print every configured session as JSON -- `name`, `cwd`, `live`, "
            "`state`, `model`, `effort`, `account` -- and exit. The read surface "
            "for scripts; `account` is null when a session is unrouted."
        ),
    ),
    (
        "magent sessions --v1",
        (
            "Print the `/api/v1/sessions?fresh=1` envelope and exit: every "
            "SessionRow field, hook state and pane state both, the same JSON the "
            "HTTP route answers. A missing config is an empty list; an "
            "unreadable (broken) one is an `unavailable` error envelope, exit 1."
        ),
    ),
    (
        "magent status --v1",
        (
            "Print the `/api/v1/status` envelope (`status --json`'s payload under "
            "`data`) and exit; `--json` keeps its legacy shape until 4.0. Exit "
            "codes as `status`: an unreadable config is an `unavailable` error "
            "envelope, exit 1."
        ),
    ),
    (
        "magent new <name> [--in DIR] [-g GROUP] [-t TOOL] [--no-git] [--open|--no-open] [--json]",
        (
            "Create `<baseDir>/<name>`, add it to the config and `git init` it (no "
            "commit, no remote) -- one folder per agent chat, tracked by magent. "
            "`baseDir` unset: asked once at a terminal and saved; elsewhere it "
            "refuses naming `--in DIR`. An existing EMPTY folder is fine, a "
            "non-empty one or a duplicate name is refused before anything is "
            "written. At a terminal it then asks to open just that project (no "
            "fleet re-tile); `--open`/`--no-open` skip the question."
        ),
    ),
    (
        "magent remove <name> [--stop] [--json]",
        (
            "Take a project out of the config. NEVER deletes its folder or any "
            "file. A running session is stopped first (asked at a terminal, or "
            "`--stop`; refused otherwise) so it is not orphaned -- `down --all` "
            "only acts on configured sessions. NAME is matched exactly, case-insensitively "
            "(name, folder name, title or full path; never a part of one -- a near "
            "miss lists the closest names, two folders sharing a name need the "
            "full path). A project placed on a node is refused with a pointer to `magent down <name>`."
        ),
    ),
    (
        "magent send <session> <text>",
        (
            "Paste a prompt into one running agent and press Enter, then confirm it "
            "left the input line. SESSION matches case-insensitively (exact, then a "
            "unique prefix/substring). Newlines are collapsed to spaces -- `--file` "
            "bodies included -- because a lone Enter would submit the prompt early, "
            "one line at a time. `--wait-idle` holds until the agent is between "
            "turns and `--compact` runs `/compact` first, both bounded by "
            "`--timeout` (180s). A session placed on a node is typed into over ssh, "
            "in its tmux pane there, when the last pull saw it live (else exit 2). "
            "Exit 2 no such live session, 3 psmux (or node) error, 4 the "
            "send went unconfirmed or the session never went idle. `--json` prints "
            "the `/api/v1` envelope `POST /sessions/<s>/send` answers, same exit codes."
        ),
    ),
    (
        "magent model <session> <model>",
        (
            "Switch a session's model, only while it is idle -- never mid-turn -- "
            "then re-read the pane footer to verify the switch took. `--effort` "
            "sets reasoning effort too; `--all` does every live session. A busy "
            "session is retried until `--max-minutes` runs out, and abandoned after "
            "3 failed attempts. Exit 4 if any session's switch went unconfirmed. "
            "`--json` (one session) prints the last attempt's `/api/v1` result, or "
            "its refusal when no attempt produced one."
        ),
    ),
    (
        "magent open [--json] -- <session>",
        (
            "Open ONE running local session in its own terminal window -- what "
            "the desktop app's Attach button runs. The id is matched exactly "
            "(case-sensitive, no fuzzy match); a session that is not running is "
            "refused, never created; a window that is already open is focused "
            "instead of duplicated. Only the new window is tiled, into the "
            "first free slot. Starts no server, wires no Alt+V listener, "
            "sweeps no priorities. A window it opens is verified: psmux must "
            "show a new client on the session within 5 s "
            "(`MAGENT_OPEN_ATTACH_TIMEOUT_S`), or the command fails instead of "
            "reporting opened, and never retries the attach. Exit codes: 0 "
            "opened or focused, 1 config unreadable, 3 cannot open here, 4 "
            "launched but no client attached in time (`details.reason` "
            "`window_closed` / `attach_timeout`), 5 not found; never 2. `--json` "
            "prints one `/api/v1` envelope on stdout."
        ),
    ),
    (
        "magent peek <session>",
        (
            "Print the last lines of a session's pane, a read-only glance (`-n` for "
            "how many). Safe to redirect: glyphs this console cannot encode become "
            "`?` rather than crashing. `--json` prints the `/api/v1` pane envelope "
            "(`text`, `timed_out`, `captured_at`) instead."
        ),
    ),
    (
        "magent choose <session> <n>",
        (
            "Answer the numbered dialog on a session's screen (a permission prompt, "
            "a menu) with option N, 1-9. The digit is pressed alone, without Enter, "
            "and only while the pane reads as a dialog, so a digit can never land "
            "in a half-typed prompt. Exit 2 when no dialog is showing, 4 when the "
            "dialog is still up afterwards. A session placed on a node is answered "
            "over ssh, in its tmux pane there. `--json` prints the `/api/v1` "
            "envelope `POST /sessions/<s>/choose` answers."
        ),
    ),
    (
        "magent interrupt <session>",
        (
            "Press Escape in a session: Claude Code's interrupt for a running turn. "
            "The same keystroke as the desktop app's stop button; nothing is typed. "
            "A session placed on a node is interrupted over ssh, in its tmux pane "
            "there. `--json` prints the `/api/v1` envelope `POST /sessions/<s>/interrupt` "
            "answers."
        ),
    ),
    (
        "magent node sync -d [--once] [--stop]",
        (
            "The daemon that pulls transcripts and agent states home and samples "
            "each node's load. `magent serve` starts it while a session is placed "
            "on a node; it stops by itself 10 minutes after the last one goes, or "
            "once the config file it reads is gone. `MAGENT_NODE_SYNC=0` stops "
            "serve from starting it (a sync run by hand still runs)."
        ),
    ),
    (
        (
            "magent node add <host> [--nick N] [--user U] [--key F] "
            "[--account A] [--max-chats N] [--no-setup [--json]]"
        ),
        (
            "THE way a machine joins the pool: writes `settings.nodes` (creating "
            "the config when there is none), then runs `node setup` inline and "
            "ends on one verdict. HOST may be an ssh-config alias; it is kept as "
            "written, and the real host it resolves to is shown. The nick comes "
            "from the host (`gpu-server` -> `server`) unless given. A failed "
            "step leaves the node in the pool: rerun `magent node setup <nick>`. "
            "`--no-setup` only records the node (no root login, no installs, no "
            "questions) and names `magent node check <nick>` as the next step; "
            "`--account` and `--max-chats` set the node's aswap account and its "
            "chat cap."
        ),
    ),
    (
        "magent node list [--json]",
        (
            "Every node with its ssh target, account, the chats running there "
            "against its cap, and its load and free memory right now (one ssh "
            "call per node)."
        ),
    ),
    (
        "magent node check [<nick>] [--json]",
        (
            "Can a node take a chat: `node doctor`'s rows, then the aswap "
            "account (can `aswap run <account>` start claude there), load, "
            "memory and the chat cap. Read-only. Every failing row names the "
            "command that fixes it (`next`). Exit 1 when a row failed."
        ),
    ),
    (
        "magent node account <nick> [<account> | --clear] [--restart] [--json]",
        (
            "Print or set the aswap account every chat on a node runs as. "
            "magent never signs in: it checks the node can start that account, "
            "and when it cannot it prints the `aswap login` command and writes "
            "nothing. `--restart` restarts the chats running there so each "
            "resumes as the new account."
        ),
    ),
    (
        (
            "magent move <chat> --to <nick> [--account A] [--allow-dirty] [--force] "
            "[--dry-run] [--no-window] [--json]"
        ),
        (
            "Move a chat from this PC to a node with its history: stop it here, "
            "copy the conversation and resume it there by id, answer the "
            "start-up dialogs, tell the chat it moved, and write `node` to the "
            "config. Refused with nothing changed (exit 2) for "
            "`needsLocalBrowser`, a node at `maxChats`, a busy node or a chat "
            "mid-turn (unless `--force`), or an account the node cannot start."
        ),
    ),
    (
        "magent move <chat> --to local [--push] [--start] [--force] [--json]",
        (
            "Bring a chat home: one last pull, every working tree left on the "
            "node listed with what is uncommitted or not pushed (`--push` "
            "pushes), the session stopped, the conversation installed where "
            "Claude Code reads it here, and `node` removed. `--start` starts "
            "it here after."
        ),
    ),
    (
        "magent node remove <nick> [--local]",
        (
            "Take a node out of the pool. Edits the config only -- the machine, "
            "its user and its files stay as they are. A project left with no "
            "node (pinned to it, or auto with no node left) runs on this PC "
            "instead: asked at a terminal, --local elsewhere. Refused while a "
            "session is placed there, naming the recall that brings it home."
        ),
    ),
    (
        "magent node setup <nick> [--user U]... [--key F]",
        (
            "Prepare a machine once: root is used for this one hop only, to install "
            "packages, create a per-person user and authorize your key. Then, as "
            "that user: your gh login, with git reaching GitHub over https through "
            "it (a GitHub ssh key is optional, added only when gh already may), "
            "and your Claude SUBSCRIPTION token -- minted on this PC by `claude "
            "setup-token` the first time (one browser approval), reused after. "
            "Node sessions start with it as CLAUDE_CODE_OAUTH_TOKEN and never with "
            "an API key. Idempotent -- every step prints ok/did/skip."
        ),
    ),
    (
        "magent node doctor [<nick>]",
        (
            "Check a node: tmux/git/claude/gh on PATH, the Claude subscription "
            "token (owner-only, the credential Claude Code would use, and a "
            "non-billing check that Anthropic accepts it), git's GitHub login, "
            "locale, free disk, and the sync daemon's heartbeat and snapshot age."
        ),
    ),
    (
        "magent node auth refresh | status",
        (
            "`refresh` mints a new Claude subscription token on this PC (one "
            "browser approval) -- the repair when the doctor says Anthropic "
            "rejected it, or inside its last 30 days -- and pushes it to every "
            "node that answers (the rest get it at their next bring-up). "
            "`status` says whether there is one and until when, never the token."
        ),
    ),
    (
        "magent node plan <project|--all>",
        (
            "Show where a project would be placed (the load-history score per "
            "node for `auto`) and which non-git files would be shipped. Writes "
            "nothing."
        ),
    ),
    (
        "magent node push <project>",
        (
            "Re-ship a project's non-git files (`.env*` etc.) to its running node "
            "session. A cloud project: hand the push set off by hand."
        ),
    ),
    (
        "magent node recall <project> (--to <nick> | --local)",
        (
            "Bring a node session home (`--local` prints the `claude --resume` "
            "to run after a `git pull`) or move it to another node and resume it "
            "there. Pulls once more first; a node that does not answer is "
            "reported, not fatal. A cloud session comes home by teleport "
            "(`--local`)."
        ),
    ),
    ("magent config show", "Display current config."),
    ("magent config layout <cols> <rows>", "Set window grid."),
    ("magent config base-dir <path>", "Set projects folder."),
    ("magent config default-tool <tool>", "Set default AI tool."),
    ("magent config tool <name> <cmd>", "Add/update a tool command."),
    ("magent config remove-tool <name>", "Remove a tool."),
    (
        "magent config add <path> [-g GROUP] [-t TOOL] [--node NICK|auto]",
        "Add a project (`--node` runs it on a pool node).",
    ),
    (
        "magent config remove <path> [--stop]",
        (
            "Remove a project (exact path, folder name or title, like `magent "
            "remove`). Never deletes the folder; a running session is "
            "stopped first (asked at a terminal, or `--stop`)."
        ),
    ),
    ("magent config enable <path>", "Enable a project."),
    ("magent config disable <path>", "Disable a project."),
    (
        "magent config set <path> <field> <value>",
        "Set a project field (`node <nick|auto|none>` pins or unpins it).",
    ),
    ("magent config open", "Open config in editor."),
    ("magent config path", "Print config file path."),
    (
        "magent config migrate",
        "Stamp the schema version and backfill project colors.",
    ),
    (
        "magent config edit [host]",
        (
            "Edit ANOTHER machine's config in your editor over SSH (omit the host "
            "to reuse your last attach target)."
        ),
    ),
    (
        "magent config cat",
        "Print this machine's raw config to stdout (host side of `config edit`).",
    ),
    (
        "magent config put",
        (
            "Replace this machine's config from stdin, validated, with a backup "
            "(host side of `config edit`)."
        ),
    ),
]


def _generate_docs() -> str:
    # deferred: resolving __version__ costs an importlib.metadata import, and
    # only this generator needs it -- every other command shouldn't pay it.
    from magent import __version__

    defaults_layout = LayoutConfig()
    defaults_settings = Settings()

    config_locations = {
        "Windows": r"`%APPDATA%\magent\config.json`",
        "macOS": "`~/Library/Application Support/magent/config.json`",
        "Linux": "`~/.config/magent/config.json`",
    }

    lines: list[str] = []
    w = lines.append

    w("# magent Configuration Reference")
    w("")
    w(f"*Generated from magent v{__version__} schema.*")
    w("")

    w("## Config file location")
    w("")
    for platform, loc in config_locations.items():
        w(f"- **{platform}:** {loc}")
    w("")
    w("Or place `magent.config.json` in your working directory (takes priority).")
    w("")

    w("## Top-level fields")
    w("")
    w("| Field | Type | Default | Description |")
    w("| --- | --- | --- | --- |")
    w(
        "| `baseDir` | string | none | Root folder. Project paths are relative to this. |"
    )
    w(
        f"| `layout.columns` | int | `{defaults_layout.columns}` | Windows side by side per screen. |"
    )
    w(
        f"| `layout.rows` | int | `{defaults_layout.rows}` | Windows stacked per screen. |"
    )
    w("| `projects` | array | *(required)* | List of project entries (see below). |")
    w("| `settings` | object | see below | Global settings. |")
    w("")

    w("## Settings")
    w("")
    w('All fields under `"settings"` in config.json:')
    w("")
    w("| Field | Type | Default | Description |")
    w("| --- | --- | --- | --- |")
    for name, type_, default, desc in _SETTINGS_FIELD_DOCS:
        w(f"| `{name}` | {type_} | {default} | {desc} |")
    w("")

    w("## Project fields")
    w("")
    w('Each entry in the `"projects"` array:')
    w("")
    w("| Field | Type | Default | Description |")
    w("| --- | --- | --- | --- |")
    for name, type_, default, desc in _PROJECT_FIELD_DOCS:
        w(f"| `{name}` | {type_} | {default} | {desc} |")
    w("")

    w("## Example config")
    w("")
    w("```json")
    w("{")
    w('  "baseDir": "C:/Users/you/projects",')
    w('  "layout": { "columns": 2, "rows": 1 },')
    w('  "settings": {')
    w(f'    "defaultTool": "{defaults_settings.default_tool}",')
    w(f'    "settleSeconds": {defaults_settings.settle_seconds},')
    w(f'    "launchDelayMs": {defaults_settings.launch_delay_ms},')
    # Derive the tools block straight from the factory defaults so the example
    # can never drift from DEFAULT_TOOLS (NF-S3-003 -- no fabricated tools).
    w('    "tools": {')
    tool_items = list(defaults_settings.tools.items())
    for i, (name, cmd) in enumerate(tool_items):
        trailing = "," if i < len(tool_items) - 1 else ""
        w(f'      "{name}": "{cmd}"{trailing}')
    w("    }")
    w("  },")
    w('  "projects": [')
    w('    { "path": "api", "group": "INTERNAL", "color": "#3b82f6" },')
    w('    { "path": "web", "group": "INTERNAL", "tool": "codex" },')
    w('    { "path": "docs", "tool": "vscode" }')
    w("  ]")
    w("}")
    w("```")
    w("")

    w("## Multi-window sessions")
    w("")
    w(
        "Open the same project in multiple windows. `windows` is a list of window "
        "objects, each with optional per-window `tool`/`command` overrides:"
    )
    w("")
    w("```json")
    w("{")
    w('  "path": "api",')
    w('  "windows": [')
    w('    { "name": "api" },')
    w('    { "name": "api-2" },')
    w('    { "name": "api-codex", "tool": "codex" }')
    w("  ]")
    w("}")
    w("```")
    w("")
    w(
        "`name` sets the window title; `tool`/`command` override the project's "
        "defaults for that window only. Windows without an override each resume "
        "the Nth most recent session for the project's tool."
    )
    w("")
    w(
        'The legacy `"windows": 3` and `"windows": ["api", "api-2"]` forms still '
        "parse and are normalized to window objects by `magent config migrate`."
    )
    w("")

    w("## Remote projects (SSH)")
    w("")
    w("```json")
    w('{ "host": "deploy@server", "path": "/srv/api", "tool": "claude" }')
    w("```")
    w("")
    w("CLI agents run over SSH. VS Code projects open via Remote-SSH.")
    w("")

    w("## Happy (mobile/web access)")
    w("")
    w(
        "Enable [Happy](https://github.com/slopus/happy) to monitor and control your AI sessions"
    )
    w(
        "from your phone or any browser. Happy wraps supported agents (claude, codex) and relays"
    )
    w("encrypted session data to the Happy mobile/web app.")
    w("")
    w("```json")
    w('"settings": {')
    w('  "happy": true')
    w("}")
    w("```")
    w("")
    w("Requires `npm install -g happy`. Per-project override:")
    w("")
    w("```json")
    w('{ "path": "api", "happy": true }')
    w('{ "path": "docs", "tool": "vscode", "happy": false }')
    w("```")
    w("")

    w("## Custom tools")
    w("")
    w("Add any command under `settings.tools`:")
    w("")
    w("```json")
    w('"tools": {')
    w('  "claude": "claude --continue",')
    w('  "codex": "codex",')
    w('  "cursor-agent": "cursor-agent",')
    w('  "agy": "agy",')
    w('  "aider": "aider --model sonnet",')
    w('  "shell": "bash"')
    w("}")
    w("```")
    w("")
    w('Then use `"tool": "aider"` on any project, or set it as `defaultTool`.')
    w("")

    w("## CLI commands")
    w("")
    w("| Command | Description |")
    w("| --- | --- |")
    for command, desc in _CLI_COMMAND_DOCS:
        w(f"| `{command}` | {desc} |")
    w("")

    return "\n".join(lines)


@main.command("docs")
def docs_cmd() -> None:
    """Print the full configuration reference (Markdown). Pipe to a file or feed to an AI."""
    click.echo(_generate_docs())
