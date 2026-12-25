# Changelog

All notable changes to magent are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.25.0] - 2026-12-25

### Added

- **`magent move <chat> --to <nick>` moves a chat to a node with its history,
  and `--to local` brings it back.** Out: the local session is stopped, the
  conversation is copied to the node and resumed there by id, the start-up
  dialogs are answered (trust this folder, auto mode, a missing MCP server,
  resume from summary), the chat is told in one message that it moved, and
  `"node"` is written to the config. A chat that exits on the node right after
  starting fails the move and leaves the config alone. Back: one last pull,
  every working tree left on the node is listed with what is uncommitted or
  not pushed (`--push` pushes), the session is stopped, the conversation is
  installed on this PC and `"node"` is removed. `--dry-run`, `--force`,
  `--no-window`, `--start`.
- **A chat with no git repo can run on a node.** A plain folder is copied as
  files (no `node_modules`, `.venv`, `.git`, key or credential files; 16 MB
  per file, 40 MB in total), and a chat known only by its conversation (a
  window command with `--resume <id>`) moves as the conversation alone. Until
  now a node refused every project without a git origin.
- **Node chats can run as an aswap account.** `settings.nodes.<nick>.account`
  and a project's `nodeAccount` make the node start the chat with
  `aswap run <account> --share-history -- ...` in place of the subscription
  token. magent never signs in: when aswap or the account is missing, the
  message names the command to run (`ssh -t <user>@<host> aswap login
  <account>`). `magent node account <nick> <account> [--restart]` changes it
  for a node and can restart the chats there.
- **`send`, `choose` and `interrupt` reach a chat on a node.** They type into
  its tmux pane over ssh; until now they refused a node session. `peek`
  already read it.
- **`magent node list` and `magent node check [<nick>]`.** `list` shows each
  node's chats against its cap, load and free memory. `check` adds the
  doctor's rows and whether the account can start, and every failing row
  names the command that fixes it.
- **`magent node add --no-setup --account A --max-chats N`** records a node
  without the root set-up, for a machine that already has its tools.
- **`settings.nodes.<nick>.maxChats`** caps the chats on a node; a bring-up or
  a move past the cap is refused and names the node.
- **`needsLocalBrowser`** on a project keeps it off nodes: the config refuses
  it together with a `node`, and `magent move` refuses it.
- **Every new command takes `--json`** (the `/api/v1` envelope) and asks no
  questions; a refusal carries the next command in `error.details.next`.
  README has a "Set up a node" section an agent can follow from start to end.

### Changed

- A node that has an `account` is no longer reported as having no Claude
  token by `magent up`'s readiness check or `magent node check`.

## [3.24.2] - 2026-12-24

### Added

- **A refused cloud send names the session.** `send`, `model`, `choose`,
  `interrupt` and the `/api/v1` routes now put the cloud session's title and id
  (and its claude.ai link) in the refusal, and `--json` `details` carry
  `cloud_session_id` and `cloud_session_title` (`null` when unknown).
- **Status remembers the created session.** Once magent has seen
  "Created cloud session", `status` keeps naming it after the line scrolls off
  (saved under `~/.magent/state/cloud-created/`, cleared by `down` and when a
  new cloud pane is created).
- **`POST /api/v1/sessions/start` returns `trust_notes`** for cloud sessions
  created in a folder Claude Code has never trusted.

### Fixed

- **The state hook no longer times out on a busy Windows PC.** It opened 36
  module files (plus the OpenSSL DLL) each time it ran; with the antivirus
  under load, hooks started together took longer than Claude Code's 10 s hook
  timeout, which held up the prompt and dropped the state update. It now loads
  none of json, re, hashlib and pathlib, gives up by itself after 5 s, and
  names any failure in `~/.magent/logs/state-hook.log`.
- **Two sessions in one folder no longer lose each other's state update.** They
  shared one temp file name; a record held open by a reader is retried too.
- **The hook reads its payload as UTF-8 on Windows.** A prompt with a curly
  closing quote made it drop the update.
- **`magent --init --base-dir` no longer crashes on a fresh machine.** It wrote
  the config without creating its folder, so `~/.config/magent/` missing gave a
  `FileNotFoundError` traceback; the folder is now created first.

### Changed

- The cloud trust note now says to choose "Yes, I trust this folder" (the
  second option; "No, exit" is preselected).
- A cloud create refused for a missing origin, a detached HEAD or no commits
  says "the cloud session clones from GitHub", not "the node".
- The README lists the cloud create preconditions; the `send` docs give the
  real refusal code (`conflict`).

## [3.24.1] - 2026-12-02

### Added

- **Find a session by what was said in it.** In `magent sessions`, typing now
  also searches your Claude Code conversations: type words you remember from a
  chat (`invoice retry`, `stripe webh`) and, once you pause, the sessions
  where they were said are listed after the ones whose names match, each with
  a one-line snippet of the message. A chat counts for a session when its agent
  runs in that session now, or when it started in the session's project folder
  and no other session shares that folder; older chats that belong to no
  listed session are not shown yet. The index (`~/.magent/search/chats.db`,
  built with Python's own SQLite, no extra install) catches up in the
  background each time the switcher opens, and magent only reads the
  transcripts. The first build can take a minute; until then the switcher
  matches names only and says so. An empty query, row numbers, `q` and piped
  input behave exactly as before.

### Fixed

- **`magent open` no longer reports "opened" for a window psmux refused.** It
  used to return 0 as soon as the terminal was spawned. Run from a shell inside
  a psmux/tmux session (a desktop app launched that way inherits the markers),
  psmux refuses the nested attach and the window closes within ~0.1 s, yet the
  command said "opened". It now snapshots psmux's own client list for the session
  before the spawn and waits up to 5 s (`MAGENT_OPEN_ATTACH_TIMEOUT_S`, clamped
  to 0.5-25 s) for a client that was not in it. If none appears it exits **4** with an `ok: false` envelope
  (`error.code` `unavailable`, `details.reason` `window_closed` when the window
  is gone or `attach_timeout` when it is still up, plus `waited_s`,
  `window_present` and `inside_multiplexer`), and when this process itself
  inherited psmux/tmux markers the message says to launch magent from outside a
  multiplexer. The attach is never retried, the already-open (focused) path is
  unchanged, and a psmux that cannot list clients at all keeps the old verdict.
  A success answers byte-for-byte as before.

## [3.24.0] - 2026-12-02

### Added

- **`magent open [--json] -- <session>` opens one running session in its own
  window.** It is what the desktop app's Attach button runs: a thin shell over
  the single-window launch `magent new --open` already uses, so the title
  grammar, tab colour and profile, window dedupe and free-slot tiling all stay
  in magent. The id is matched exactly (case-sensitive, no fuzzy match); a
  session that is not running is refused rather than created; a window that
  is already open is focused, not duplicated, in both `windowTitlePrefix`
  states. Only the new window is tiled; nothing else moves. Exit codes: 0
  opened or focused, 1 config unreadable, 3 cannot open here, 5 not found --
  never 2, which Click reserves for a usage error. `--json` prints one
  `/api/v1` envelope on stdout and sends the launch path's own text to stderr.
- **`RunOpts.services`** (default on, so every existing launch is unchanged).
  Off, the launch skips the three machine-wide side effects it runs after
  attaching -- ensuring `magent serve`, (re)aiming the system-wide Alt+V
  listener, and the psmux priority sweep. `magent open` passes it off, so one
  click can never re-aim a live keyboard hook or start a server.
- **`GET /api/v1/meta` gains `config_path`**: the config file `magent serve`
  reads, so the desktop app can hand the same file to `magent --config <p>
  open`. Returned only to a loopback caller (judged by the socket peer, as the
  write verbs are); `null` for tailnet and relay-linked callers, since a path
  can carry a user name. Additive; `docs/api/v1.schema.json` is regenerated.

### Changed

- **Error reporting runs on sentry-sdk 3.x.** The locked dependency moves from
  sentry-sdk 2.71 to 3.0.1 (the 3.x support itself shipped in 3.21.2).
  Development tooling pins (`ty`, `hatchling`) and the CI action versions are
  also bumped, and the release workflow's artifact upload and download actions
  now match (both 1.2.2); nothing user-facing changes.

## [3.23.0] - 2026-12-01

### Added

- **Every magent Windows Terminal tab can wear its own icon.** Windows Terminal
  has no per-tab icon flag; the icon is the profile's, and magent opened every
  tab with the default one. A launch (`--go`, `attach`, node windows) now
  writes a hidden `magent: <window>` profile per window into a fragment folder
  magent owns (`%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\magent\`)
  and opens the tab with `-p` -- only when that profile is really in the
  fragment, so a write failure just means the default icon. The icon is the
  project's `icon` config key, else a logo the repository ships, else a
  generated badge in the project's tab colour. magent writes only the
  fragment; Windows Terminal records a small stub per profile in your
  `settings.json`, which magent removes when it drops the profile (backup
  first; a file with comments is left alone and `magent terminal icons` lists
  the leftovers), and magent moves that file's timestamp forward -- never its
  contents -- so a Terminal that is already running reloads and sees new
  profiles. It waits up to 3 seconds for that; a tab it could not confirm
  opens on the default icon. `magent terminal icons [--remove]` inspects or
  deletes the fragment and the stubs, `magent terminal status` gains an icon
  section, and `magent doctor` a `wt-icons` row (warn at worst). Opt out with
  `settings.terminalIcons: false` or `MAGENT_WT_ICONS=0`; the latter is a
  test-isolation opt-out and is pinned to 0 for every tier. Needs Windows
  Terminal 1.24+ for relative icon paths.

- **Cloud sessions: `"node": "cloud"`.** A project pinned to the cloud opens
  as a local psmux pane running `claude --cloud "<cloudTask>"`, branded
  `@cloud`. It is created once, and only from a clean, pushed GitHub checkout.
  `magent node push` hands the project's `.env*` files off by hand (names
  masked, values in a private temp file), and the create waits until it has.
  `magent node recall --local` prints the `claude --teleport` line. Alt+V, the
  phone page, `send`, `model`, `choose`, `interrupt` and `attach --no-mux`
  refuse a cloud pane with a reason, and so do the `/api/v1` send, choose,
  interrupt, model and upload routes (`conflict`, reason `cloud`); `down`
  says the cloud session keeps running, and `doctor` has a `cloud` check. A
  project pinned to the cloud used to run as an ordinary local session; it is
  now refused until it has a `cloudTask`. The JSON additions are optional
  keys: `sessions --json` gains the value `"cloud"` for `node` and the state
  `"cloud"` (`/api/v1/sessions` rows read `node: "cloud"` and `pane_state:
  "cloud"`), `status --json` gains `node` on
  `psmux_sessions` rows and top-level `shadowed_cloud` / `shadowed_local`, and
  `up --json` gains `node` (on its up and down entries and on `projects[]`)
  and `note` (on an up entry). After a psmux crash, check claude.ai/code
  before `magent up`: magent cannot list cloud sessions, and the next create
  starts a new one.

### Fixed

- **A cloud create that waits on Claude's folder-trust prompt says so.** In a
  folder Claude Code has never trusted, `claude --cloud "<task>"` first asks
  "Is this a project you created or one you trust?" and waits, and magent
  never types into a cloud pane. `--go`, `magent up` and the menu's bring-up
  now add a note to that project's line telling you to open the pane once and
  answer the prompt, and `magent doctor`'s `cloud` row warns naming each such
  folder. magent reads Claude Code's global config (`~/.claude.json`, or
  `$CLAUDE_CONFIG_DIR/.claude.json`) and never writes it; a folder counts as
  trusted when it or a folder above it is, and an unreadable file means no
  note at all.
- **`magent status` names a cloud session it created.** A cloud pane at a bare
  shell read "cloud, start unconfirmed" even after the create worked. When
  the pane still shows `claude --cloud`'s "Created cloud session: <title>"
  line, it now reads "cloud, created: <title> (<session id>)", and
  `status --json` adds `cloud_session: {title, id}` to that row. The refusal
  `send`, `model`, `choose` and `interrupt` print for a cloud pane names the
  same id when the pane shows it; the `--json` error envelope is unchanged.
- **An unknown config key suggests the one you meant.** `Warning: unknown
  config key: projects[0].name` now ends `(did you mean "title"?)`: a short
  list of known mix-ups (`name` for a project's `title`, `title` for a
  window's `name`, `dir`/`folder` for `path`), then the closest spelling of a
  valid key at that level.

## [3.22.3] - 2026-12-01

### Added

- **`magent new <name>` and `magent remove <name>`.** `new` makes `<baseDir>/<name>`,
  adds the project to the config (same options as `config add`: `-g`, `-t`, `-c`,
  `--title`; `--in <dir>` for a different parent), `git init`s the folder
  (`--no-git` skips) and, at a terminal, offers to open just that project
  (`--open`/`--no-open`; no fleet re-tile). An unset `baseDir` is asked once at a
  terminal and saved; without one it refuses naming `--in <dir>`. Bad names,
  duplicates and non-empty folders are refused before anything is written.
  `remove` never deletes a file: it stops the project's running session first
  (asked, or `--stop`; refused with neither) so `down --all` is not left with an
  orphan, and refuses a node-placed project with a pointer to `magent down`.
  Both take `--json`, and the menu gains **New project** (`n`) and **Remove a
  project** (`r`).

### Fixed

- **An agent that works across folders is one row, not one per folder.** A
  session's agent reports whichever folder it is in, and each folder it left
  kept a record that `magent watch` and the attention daemon listed as a
  session of its own, logging `new -> working` on every move. A folder record
  carrying the id of an agent that has since written from a session is that
  session's and is no longer listed; a record newer than the session's (the
  same agent resumed outside any session) still is.

## [3.22.2] - 2026-11-30

### Fixed

- **`magent watch`, window badges and notifications follow each session, not
  its folder.** Two sessions working in the same folder used to share one
  row, one badge and one notification. Each now has its own, and a turn that
  was interrupted shows as done right away instead of "working" until it
  aged out. The API's `hook_state` gives the same answer as the status
  column.

## [3.22.1] - 2026-11-30

### Fixed

- **The status column in `magent sessions` and `magent status` says what a
  session is actually doing.** Status was recorded per folder, so sessions
  sharing a folder showed each other's state, and an agent working in a
  worktree reported somewhere nothing read. Each session now has its own
  record. A turn the user interrupted, or one that ended on an API error such
  as a rate limit, no longer reads "still going" for half an hour: the record
  is checked against Claude Code's own live status, so a busy agent stays
  "working" however long it runs, one waiting on a prompt shows "needs input",
  and an idle one shows "done". A notification that blocks nothing (a
  finished background agent, a sign-in that worked) no longer shows as "needs
  input". Run `magent hooks install` again after upgrading so API-error
  endings are recorded.
- **`magent sessions` opens faster.** The picker reuses its check of which
  sessions are running for 45 seconds instead of probing every configured
  session on each repaint, and confirms the one you pick is still running
  before attaching. With `MAGENT_SENTRY_DSN` set, every command also starts
  about 1.6 seconds sooner, because the error reporter no longer imports every
  installed framework at startup.

## [3.22.0] - 2026-11-29

### Added

- **An old-schema config is migrated automatically, with a copy of the old
  file kept.** Any magent command other than `magent config ...` now upgrades a
  config on an older schema the way `magent config migrate` does (under the
  config lock, validated, written atomically) and says so once on stderr. The
  file as it stood is kept in
  `~/.magent/backups/premigrate-<hash>-v<old>-<time>.json`, outside the
  newest-20 backup rotation, so it is never deleted by later edits. A config
  another magent is holding, or one the migration cannot make loadable, is left
  untouched with the usual warning.

### Changed

- **The session picker and the menu fit the terminal, like the `--go`
  checklist.** `magent sessions` (and every other type-to-filter list: the main
  menu and its group submenu) used to print every row, so a long session list
  ran off the top of the window. A list taller than the terminal now scrolls in
  a viewport that keeps the highlighted row on screen, with `^ N more` /
  `v N more` where rows are cut off, and it shares the checklist's scrolling
  code. PgUp/PgDn/Home/End move by page or to the ends, and Tab/Shift+Tab jump
  between sections. A list that fits paints exactly as before, and the
  line-input path (off a raw terminal) still prints every row.

## [3.21.6] - 2026-11-29

### Changed

- **The `magent --go` project checklist is searchable and fits your
  terminal.** Type to filter the list with the same fuzzy match the session
  picker uses (prefix, then word start, then substring, then subsequence);
  your checks are kept per project, so they survive changing the filter. A
  long list now scrolls inside a viewport sized to the window, with
  `^ N more` / `v N more` markers, instead of running off the screen. Keys:
  Space toggles, Enter launches the checked projects (or the highlighted one
  when nothing is checked), Ctrl+A checks or clears the visible rows,
  Tab/Shift+Tab jump between sections, PgUp/PgDn/Home/End move by page, and
  Esc clears the filter or, on an empty filter, cancels. The old single-letter
  commands are gone because letters now type into the filter, and the first
  character you type clears the default "everything checked".

### Fixed

- **Agents on a node keep their colours when you launch from a shell with
  `NO_COLOR` set.** Debian's openssh 1:10.0p1-1, which Ubuntu 26.04 and
  Debian 13 ship, forwards `COLORTERM` and `NO_COLOR` over ssh by default
  (`SendEnv`/`AcceptEnv`). magent's ssh calls to a node inherited the
  launching shell's environment, so a `NO_COLOR` there (an agent harness sets
  one) reached the node's tmux server and every agent it started rendered
  monochrome. Node ssh calls now drop the same colour overrides and agent
  harness markers that local agent windows drop; `LANG`, `LC_*` and
  `COLORTERM` still cross, and a `NO_COLOR` in the node user's own profile
  still wins.
- **`magent unlink` on Windows no longer fails with `WinError 32` while
  something else is reading the link files.** Windows refuses to delete a file
  another process has open, and `link.json` is read by the running link (when
  it reconnects or refreshes its trusted devices) and by `magent status`, so an
  unlink that landed inside one of those reads stopped with a traceback and
  left the link in place. Deleting `link.json` and `link-state.json` now waits
  out the reader (about half a second per file at most), as the atomic writes
  beside them already did.

## [3.21.5] - 2026-11-29

### Fixed

- **Moving the mouse no longer types `5;73;39M`-style junk into an agent when
  you pick a session over SSH.** In an SSH login, the session picker (`magent`,
  then a session) hands its terminal to `psmux attach`, and psmux's SSH input route
  turns on any-motion mouse reporting but waits only 50 ms after an `ESC` for
  the rest of a sequence. Over a real network a mouse report arrives split
  across that window, so psmux sent a bare Escape (interrupting the agent's
  turn) and typed the rest of the report into the pane, once per mouse
  movement. The picker now attaches with psmux's own off switch,
  `PSMUX_FORCE_MOUSE=0`, when it runs in an SSH login; local windows keep the
  mouse, and a `PSMUX_FORCE_MOUSE` you exported yourself still wins. Windows
  opened by `magent attach` from another PC are not changed yet: their direct
  `psmux attach` runs through the host's login shell, and no wrapper that sets
  the variable survived every shell; they reach this fix only when they fall
  back to the picker.

## [3.21.4] - 2026-11-27

### Fixed

- **`magent doctor` no longer says error reporting is active after the SDK
  rejected the DSN.** The `sentry` check reported "active" whenever
  `MAGENT_SENTRY_DSN` was set and sentry-sdk imported, but a DSN the SDK
  refuses (a non-numeric project, a missing project or key) turns reporting
  off at startup, so the check and the real state disagreed. `doctor` now
  reads what that startup init actually did: in that case the check is a
  warning (never a failure) naming the exception type and the SDK version,
  with a "check MAGENT_SENTRY_DSN" hint, and `doctor --json` carries the same
  state. The DSN and the SDK's exception message are never shown. (#309)

## [3.21.3] - 2026-11-27

### Fixed

- **A rejected `MAGENT_SENTRY_DSN` no longer writes part of the DSN into
  `~/.magent/logs/sentry.log`.** When the SDK refused to start, the warning
  quoted the SDK's own exception message, and that message is built from the
  DSN (a `BadDsn` echoes the project path segment, a bad port echoes the port
  text). The warning now carries the exception type, the SDK version and a
  fixed "check MAGENT_SENTRY_DSN" hint, and never the message or a traceback.
  Local log file only; nothing was ever sent. (#306)

### Changed

- **Build, release and dev-tool dependencies refreshed.** The release workflow
  now publishes through `pypa/gh-action-pypi-publish` 1.14.3 (which carries the
  certifi and sigstore security upgrade) and the newer artifact, `setup-python`
  and `setup-uv` actions, all pinned by commit; the dev tooling (type checker,
  linter, test tools) and the lockfile moved to their latest minor and patch
  releases. No change to runtime behaviour.

## [3.21.2] - 2026-11-27

### Fixed

- **Error reporting works on sentry-sdk 3.x, and the `<3` cap is lifted.**
  sentry-sdk 3.0 removed options `init_sentry` passed
  (`ThreadingIntegration(propagate_hub=)`, `send_default_pii`,
  `include_local_variables`), so with `MAGENT_SENTRY_DSN` set a fresh
  `pip install` raised `TypeError` at startup; 3.21.1 worked around it by
  capping the dependency at `sentry-sdk>=2,<3`, and that cap is gone again.
  `init_sentry` now uses `propagate_scope` and spells the privacy settings the
  way the installed SDK wants them: no PII, no frame locals, and on 3.x every
  `data_collection` category closed explicitly (it has no off switch, and an
  omitted category collects).
- **Error reports carry no breadcrumbs.** An event used to be able to carry a
  trail of what happened before the error. sentry-sdk 3.x turns INFO log lines
  into breadcrumbs by default (so project names, user paths and ssh hosts
  would have ridden along), and both majors record outgoing-http URLs with
  their query string. `max_breadcrumbs=0` on both majors, and the logging
  integration is built for ERROR events only (no breadcrumbs, no Sentry Logs).
- **A Sentry init failure can no longer break a command.** If the installed
  SDK rejects any of magent's init options (a future major renaming one),
  reporting is switched off with a warning in `~/.magent/logs/sentry.log`
  instead of a `TypeError` out of every `magent` invocation.

## [3.21.1] - 2026-11-27

### Fixed

- **A fresh install no longer pulls in a sentry-sdk that breaks error
  reporting.** sentry-sdk 3.0 removed options `init_sentry` relies on, so with
  `MAGENT_SENTRY_DSN` set a fresh `pip install` raised `TypeError` at startup.
  The dependency is now capped at `sentry-sdk>=2,<3`.
- **`magent`, `magent --go`, `-a` and `-g` now work over ssh on Windows.** They
  fell through to the psmux choke point, which could only refuse ("refusing to
  start psmux sessions from a non-interactive logon session ... would have
  created: demo", then "tiling: window not found"). The top-level launch
  path now asks the same `session0_disposition` as `magent up`: `refuse` prints
  the reason and exits 1, `handoff` re-runs the launch on the desktop (the menu
  and project checklist still run in the ssh terminal; the concrete selection
  travels as a hidden `--only`) and exits with its code. The menu's `u` hands
  off as `magent up [-g GROUP]`; status and the other read-only actions are
  untouched. With `MAGENT_SESSION0_POLICY=refuse`, a `--go` or `--retile-all`
  over ssh now exits 1 with the refusal where a retile used to find no windows
  and exit 0.
- **Hand-off children no longer run at background priority.** A Task Scheduler
  task defaults to priority 7 (BelowNormal CPU, Low I/O) and everything the
  hand-off started inherited it: a `claude --continue` read a 424 MB transcript
  at 0.4 MB/s and looked hung. The staged launcher now resets itself to Normal
  CPU and I/O priority before starting the command.

## [3.21.0] - 2026-11-09

### Added

- **`magent link` pairs this machine with the magent app over the relay.**
  It prints a QR code and an 8-character code, waits for the app to claim it
  (a typed code is confirmed with a 6-digit safety number on both screens),
  and asks whether paired devices may drive sessions: remote control, off
  unless you say yes (`--remote-control` / `--no-remote-control` change it
  later, stored as `settings.link.remoteControl` in the config file the CLI
  resolves; off whenever that file cannot be read). `--add-device` pairs
  another device, `--status [--json]` shows the link, and `magent unlink`
  revokes it. Needs the new `[link]` extra.
- **`magent serve` keeps the link open.** One outbound connection to
  `api.magent.now`, nothing listening: session rows, events, command results
  and uploaded files are end-to-end encrypted for the paired devices, and a
  device's command runs only if its signature verifies, it is under two
  minutes old and it comes from a paired device. A command the relay replays
  never runs twice, and an upload is pasted once. An answer too large to send
  comes back as `502 result_too_large`, and an upload state the relay missed
  is sent again. One serve per machine runs the link and any other stands by;
  `magent link --status`, `status` and `doctor` name it, and warn when it
  reads remote control from another config file than the CLI. Decrypted
  files a serve left behind mid-pull are removed when the next serve takes
  the link, or by `magent unlink`. `MAGENT_LINK=0` keeps a linked machine
  offline; `MAGENT_LINK_URL` points at another relay.
- **`magent status`, `magent doctor` and `status --json` report the link:**
  `unlinked`, `connecting`, `online`, `offline (retry in Ns)`, `revoked` or
  `disabled`. Error reports sent to Sentry have the link's token and keys
  stripped.
- **A versioned local API: `/api/v1`.** `magent serve` now answers
  `/api/v1/meta`, `health`, `status`, `sessions` (each row carries the hook
  state and, with `?fresh=1`, the pane state, side by side), a session's pane, `projects`, an
  SSE event stream (`/api/v1/events`, resumable with `Last-Event-ID`) and its
  long-poll twin, and uploads -- every reply one `{ok, data}` /
  `{ok, error: {code, message}}` envelope, described by
  `docs/api/v1.schema.json`. From this machine only, it also drives the
  fleet: send, choose, interrupt, model, start, stop, and project
  add / enable / disable / remove. `MAGENT_EVENTS=0` turns the event poller off.
- **`magent choose <session> <n>` and `magent interrupt <session>`.** Answer a
  numbered dialog (only while one is on screen) or press Escape mid-turn.
- **`--json` on `send`, `model`, `peek`, `choose` and `interrupt`, and `--v1` on
  `status` and `sessions`,** printing exactly what the matching `/api/v1` route
  returns. The existing `status --json` and `sessions --json` shapes are
  unchanged.

- **Where to get help is now one link away.** `magent --help` ends with the
  mAgent Discord invite, a failing `magent doctor` points there under its
  summary, the PyPI page lists it under Project links, and the README has a
  Community section. The invite lives in one leaf, `magent/community.py`.

### Changed

- **The upload server refuses cross-site and rebound requests.** A browser
  request whose Host, Origin or `Sec-Fetch-Site` does not belong to this
  server gets 403, on the legacy routes too -- a web page can no longer flash
  your status bar through `<img src=.../api/flash>` or switch the picker through
  `/focus`.
  Scripts and the Alt+V listener are unaffected, and so is the phone page when
  it uses the tailnet name or IP, this machine's hostname, or the address
  `magent serve` binds. A `magent mobile --host` name outside that list, such
  as another mDNS `.local` name, now gets 403.
- **Config edits are backed up and written atomically; add/remove/enable/disable/migrate are validated first.**
  `config add`, `remove`, `enable`, `disable` and `migrate` (and the API)
  refuse a change that would not load. Every config write keeps the previous
  file in `~/.magent/backups` (newest 20 per config file) and swaps the new one
  in with one rename.
- **Every psmux argv is now built in `psmux.py`.** The attach, new-session and
  agent-command send argvs that `platform/windows.py` and the session picker
  hand-built are named builders there, and custom lint rule MD007 fails the gate
  if a psmux argv literal reappears elsewhere in `src/`. No behaviour change.
- **`magent config remove` now shares `magent remove`'s implementation**, so it
  also stops a running session first (asked at a terminal, or `--stop`) and
  refuses to orphan one when it cannot ask. It still matches exactly, never fuzzily.
- **`magent config remove` behavior changes** with that shared code: it now
  also matches a project's title (case-insensitively, as well as its path
  and folder name); a running session now makes it refuse, without
  `--stop`, when there is no terminal to ask at (it used to remove the
  entry and orphan the session); and an unknown name prints
  `No project matching 'x' found.` followed by the closest names.

### Fixed

- **A phone or Alt+V listener hanging up mid-upload is no longer logged as a
  server crash.** A reset or aborted connection while reading the body or
  writing the reply is now one warning with the path and byte count, instead of
  an exception-level traceback that reached Sentry.
- **`up`, revive and status now start the same pane command `--go` does.** The
  command a pane runs was derived in two places and had drifted: `happy` and
  per-window `tool`/`command` overrides reached `--go` only, so a `happy`
  project came back as plain `claude` after `magent up` or a revive. One
  `sessions.pane_command` now owns it.
- **Revive no longer misses a live session on a dropped probe.** It ran its own
  single-shot `has-session` sweep instead of the shared liveness seam that
  retries misses.
- **`magent attach` exits up front off Windows.** It used to query the host and
  offer the remote bring-up before failing on its first Windows Terminal spawn.

- **`magent down` / `attention --stop` / `node` stop no longer end a process they
  cannot prove is the daemon.** The upload server's pid reader never checked
  that the pid was alive, and all four stop paths (upload server, Alt+V
  listener, attention daemon, node sync) ran a bare `taskkill /PID` on the
  number in a pid file, so after a crash and a recycled pid an unrelated process
  could be killed. They now share one `pidfile` leaf and one verified kill
  (`procs.terminate_pid`): a process that started after its pid file was written
  is a stranger and is left alone (the stale file is cleared), a pid whose start
  time cannot be read is left alone, and a dead pid is cleared without a kill.
  New lint rule MD008 keeps bare `os.kill`/`taskkill`/`TerminateProcess` inside
  `procs.py`.
- **A `serve` that outlives `pip install -U magent` no longer restarts the Alt+V
  listener every 30 seconds.** serve compared the listener's version with its own
  in-memory (old) version, but every respawn is new code, so the skew never
  cleared. It now compares with the version a respawn would actually run (read
  from the installed package), and a skew restart by the supervisor is capped
  (2 per serve lifetime, 5 minutes apart) with one warning telling you to
  restart `magent serve` when it cannot clear.
- **`magent watch` no longer crashes on a digit press when macOS cannot list
  windows.** The System Events window probes (`find_window`, `snapshot_windows`)
  let an `osascript` timeout, which an Automation (TCC) prompt nobody can answer
  produces, or a missing `osascript`, raise out of the watch loop. They now log a
  warning and answer "no windows", so the press reports `no window found` as it
  does elsewhere.
- **`magent node doctor` no longer calls an idle node sync stale.** With nothing
  placed on a node, the sync daemon idle-exits by design, and `magent status`
  already says `node_sync: off`; the doctor still warned `sync-daemon its
  heartbeat is stale -- see: magent status` and `snapshot pulled Ns ago, older
  than 2 x pullIntervalS`, and `magent doctor`'s `nodes` row warned with them.
  Both rows now follow status's one "is a sync expected" verdict: while it is
  off they read `not running -- no node sessions to sync` and an informational
  snapshot age (skip rows, no warning). While a session runs on a node the
  stale-heartbeat and stale-snapshot warnings are unchanged.

## [3.20.0] - 2026-10-01

This release rolls up 3.20.0rc1 and rc2 (nodes) and everything since 3.19.4.
Headlines: nodes (run a project's whole agent session on another machine, git as
the source of truth, now set up end to end by `magent node setup`), uploading and
pasting any file type, an idle reaper that parks finished agents to free memory,
and a set of daemon-lifecycle fixes. The rc1 and rc2 entries below carry the
detail for the nodes work.

### Added

- **An idle reaper parks finished agents to free memory (Windows).**
  `magent serve` watches the local psmux sessions and, when an agent has
  FINISHED its turn and then sat idle for `settings.idleReap.afterMinutes`
  (default 120, never below 30), ends that agent's process tree, keeps the
  pane and window, and types a resume notice so `--resume` brings the
  conversation back. Only a session whose last turn ended and that is waiting
  on nothing is a candidate; a long list of vetoes (a working or
  needs-input agent, a running subagent or shell, an unsent draft, an unknown
  signal) spares it. It is on by default; `"idleReap": false` or
  `MAGENT_IDLE_REAP=0` turns it off, and `magent doctor` has an `idle-reap`
  check that says whether it is on and why not.

- **Upload any files, not just an image.** The mobile page's picker takes any
  file type and several files at once, and Ctrl+V on the page takes every
  copied file: a single image still shows its preview, anything else stages as
  a tile naming the files. Several files go up together and are pasted into
  the session as one line. A file keeps its own name on disk; only a nameless
  clipboard blob gets a generated `paste-<time>` one. Folders are refused
  (`folders not supported - copy files`), as is a selection containing one.
- **Alt+V pastes files copied in Explorer.** Copy one or several files and
  press Alt+V: on the machine that owns the session, their original paths are
  pasted as one line (each quoted only when it needs to be) — nothing is
  copied or uploaded, and there is no size limit, because the agent can read
  them where they are. Through `magent attach` the files are uploaded to the
  host first and their saved paths pasted, again as one line. When the
  clipboard holds both files and an image, the files win. Copied folders are
  refused (`folders not supported - copy files`) and nothing is sent.
- **`magent node auth refresh`** mints a new subscription token (the
  doctor's repair when Anthropic rejects one). **`magent node auth status`**
  says whether this PC has a token and until when; it never prints the
  token.

- **`magent doctor` reports magent's own daemons stranded in Session 0
  (Windows).** This is the `daemons-session0` check. It names each upload
  server, Alt+V listener or attention daemon an ssh login left there, with
  the elevated `taskkill` and the command to restart it on the desktop.
  `magent status` prints the same line on stderr, and `status --json` gains a
  `daemons_session0` count. The check only warns and never changes the exit
  code.

- **A wedged Alt+V listener is replaced automatically.** When the listener
  process was alive but its heartbeat had stopped, `magent serve` left it in
  place, so Alt+V and F2 stayed dead until you ended the process by hand.
  `serve` now replaces it: after the heartbeat has been silent for 90 seconds,
  seen twice in a row, it ends that process and starts a fresh listener aimed
  at the same target, so a listener that `magent attach` pointed at another
  machine stays pointed there. It only ends a process it can prove is the
  listener (same image and creation time; a reused pid is never touched), and
  replaces at most one listener every 5 minutes. Each replacement is logged
  to `~/.magent/logs/hotkey.log`. `MAGENT_HOTKEY_SUPERVISOR=0` still turns
  supervision off.

- **The Alt+V repair hint no longer sends you through `magent down`.**
  `magent status` and `magent doctor` used to tell you to run `magent down
  --all`, which stops the agent in every session. The hint now says that
  `serve` restores a dead or wedged listener itself, and that the one manual
  step is starting `serve` if it is not running. `magent hotkey` no longer
  suggests `magent down --all` either.

### Changed

- **The upload limit rises from 25 MB to 100 MB** of files per send (every
  file in it together), and a bigger upload is now refused with a message
  naming the limit (`too large - 100 MB limit`) — by the page before it sends,
  by Alt+V before it reads the files, and by the server regardless. The server
  counts the files, not the request: a selection at the limit is no longer
  refused for its multipart framing.
- Alt+V uploads through `magent attach` are streamed from disk rather than
  built in memory, so a large selection over a slow link no longer times out
  as `cannot reach magent serve` while it is still moving.
- The server's paste into the session is sent literally, like the local one.
- **`magent node setup` hands a node Claude and GitHub access by itself.**
  The last manual step (`ssh <user>@<host> claude`, once per node) is gone.
  The first setup runs `claude setup-token` on this PC: one browser
  approval mints a year-long Claude SUBSCRIPTION token, kept owner-only in
  `~/.magent/claude-oauth-token` and reused for every node and later setup.
  Node sessions start with it as `CLAUDE_CODE_OAUTH_TOKEN`, and
  `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` are dropped, so a stray key can
  never bill instead. The Claude login and ccswap slots are still never
  copied, because their refresh token rotates. With the token in place, the
  node's first-run onboarding is marked done. git on the node now reaches
  GitHub over https through the shared gh login (`gh auth setup-git`, plus
  `insteadOf` rewrites for `git@github.com:` and `ssh://git@github.com/`). The
  node's GitHub ssh key becomes optional: it is added only when this PC's gh
  already has `admin:public_key`, and otherwise the step is a skip, never a
  failure or a `gh auth refresh` request.
- **`magent node doctor`** replaces `claude-login` with `claude-auth`. It
  checks that the token file is owner-only and holds a subscription token,
  that Claude Code would use it rather than an API key, and that Anthropic
  still accepts it (a `count_tokens` call, which bills nothing). It also
  replaces `github-key` with `github`: git's own github.com credential plus
  both rewrites, checked against GitHub's API. The doctor writes nothing any
  more, not even known_hosts.

### Fixed

- An upload cut short (a dropped connection, a stalled client) is refused as
  `Upload incomplete` and nothing is saved or pasted; before, a truncated file
  could be saved and announced as uploaded. A client that stalls mid-upload
  is let go after 60 s of silence instead of holding the server.
- A file containing the multipart boundary line no longer arrives truncated:
  every Alt+V upload uses a random boundary.
- Two uploads of the same name in the same second no longer overwrite each
  other, a very long file name no longer fails the save, and dotfiles keep
  their name.
- A copied file that is locked, deleted or changed during an Alt+V press is
  named as such (`could not read a copied file - is it open elsewhere?`)
  rather than reported as `cannot reach magent serve`, and a copied path
  holding a control character is refused rather than typed into the session.
- The Alt+V empty-clipboard message now reads
  `clipboard has no image or file - copy one first`. A phone upload of one
  image is still announced in the status line as `image uploaded`; anything
  else reads `file uploaded` / `N files uploaded`.

- **The attention daemon comes back by itself after a restart.** After a
  reboot, the next bring-up restarted the upload server and the Alt+V
  listener, but nothing restarted the attention daemon, so title badges,
  taskbar flashes and pushes stayed off until you ran `magent attention -d`
  again. `magent serve` now watches the daemon, just as the daemon already
  watches serve. It restarts a daemon that a restart took down at its next
  check, and one that crashed once its heartbeat has gone stale, within
  about a minute. It never starts a daemon you did not run, or one you
  stopped with `magent attention --stop` or `magent down --all`, even when
  its check lands in the middle of that `down`. It never starts a second
  daemon beside one that is still running where this desktop cannot see it
  (Session 0), and a `serve` in Session 0 never starts one at all. It also
  skips a config whose attention signals are all turned off. Set
  `MAGENT_ATTENTION_SUPERVISOR=0` to manage the daemon yourself.

- **`magent status` no longer calls a daemon that a restart stopped
  "CRASHED".** A reboot leaves behind the same heartbeat file a crash does,
  so `status` sent you to the logs for a crash that never happened. It now
  says "not running since the last restart" and exits 0, because nothing
  failed. `status --json` reports `"attention": "off-since-restart"`. A
  daemon that dies while the machine stays up is still CRASHED, with exit 3;
  when a running upload server will restart it, the line now says so.
  `magent doctor` has a new `attention` check that uses the same states and
  wording. It warns at worst.

- **Alt+V comes back after a restart even when Windows reuses the old
  listener's process id.** A reboot leaves the listener's pid file behind.
  When Windows handed that pid to an unrelated process, magent read it as a
  running listener: the upload server never started a real one, `status`
  said STALE, and `magent doctor` reported a wedged listener. The same
  leftover file for the upload server made `status` report it DEAD. magent
  now ignores a pid file written before the last boot. So `status` reads
  off, the upload server starts a fresh listener, and `magent down --all`
  never kills an unrelated process that happens to have the old pid.

- **`magent down --all` stops the attention daemon first.** It used to stop
  the upload server first, and the attention daemon, which restarts the
  upload server, could bring it back (and with it the Alt+V listener) before
  it was stopped itself. The daemon now goes first, then the upload server,
  then the listener.

- **An ssh login no longer leaves an upload server, Alt+V listener or
  attention daemon behind in Session 0 (Windows).** Only `magent up` and
  `magent serve --ensure` used to hand off to the desktop. Now
  `magent attention -d` hands off too. `--go`, the menu's `u`, a foreground
  `magent serve` and the attention daemon's watchdog refuse to start a daemon
  there, and they name the reason instead of printing an upload URL nothing
  will answer. So do the upload server's own supervisors: it neither starts
  nor replaces an Alt+V listener, nor restarts the attention daemon, from
  Session 0. A Session-0 server held the port the desktop's own Alt+V
  needed. `MAGENT_SESSION0_POLICY=allow` still runs everything in place on a
  headless host.

- **`--go` and the menu no longer start a second upload server on every
  bring-up.** They now check the port first, like every other spawner. The
  extra server could only fail with "port in use", which left a warning in
  `upload.log` each time.

- **`/health` no longer reports zero sessions on a fresh upload server.**
  `session_count` came from a cache that stayed empty until the first
  `/sessions` request. It is now `null` until the server has actually
  counted, with a new `sessions_age_s` saying how old a known count is, and
  the server counts once at startup so the unknown is brief. `/health` still
  never waits on a session sweep.

- **A psmux client that crashes while `magent up` checks for a session can no
  longer get that session killed.** The bring-up read every non-zero
  `has-session` exit code as "no such session", so a client that died
  abnormally (Windows `0xC0000142`, an access violation, a signal) looked like
  a missing session, and the bring-up cleared its socket and created it afresh.
  Only exit code 1 now means absent. Any other code is reported as "could not
  tell whether <name> is running" and the session is left alone, with the exit
  code written to `launch.log`.

## [3.20.0rc2] - 2026-09-29

### Added

- **magent places `auto` node projects by their load history, and `magent node
  plan`/`push`/`recall` manage them.** `"node": "auto"` picks the node with the
  lowest 30-minute load score (spikes and low memory count against a node, and
  a node under 10% free memory is skipped while another is above it) and keeps
  it there. `magent node` shows the pool; `node plan` shows where a project
  would go and what it would ship, changing nothing; `node push` re-ships a
  project's `.env*` files; `node recall
  --local` brings a session and its conversation home and prints the `cd` and
  the `claude --resume` to run; `node recall --to <nick>` moves it to
  another node and resumes it there. A node that does not answer
  is only a note, but a recall whose last pull did not finish stops before it
  changes anything (exit 1, or 3 while the sync daemon holds the node), so
  running it again loses no work.

### Fixed

- **Stopping the node sync daemon while it is starting stops it.** The daemon
  takes its lock and then writes its pid; a stop that landed between the two
  found no pid, killed nothing and said "Could not stop the node sync daemon".
  It now waits up to two seconds for the pid, and stops the daemon once it
  appears.

- **A node reply cut at the output cap shows the cap as its reason.** When a
  node's reply ran past magent's output cap, the bring-up, `down` or sync row
  showed the last stderr line from before the cap. That could be half a line,
  or the node's complaint at the pipe the cap closed. The row now reads `reply
  exceeded N bytes`, and the node's own words go to
  `~/.magent/logs/nodes.log`, escaped onto one line per record.

- **A node session's agent state no longer freezes on a record it cannot
  read.** A state record on the node nested too deeply for python to parse made
  the node's state hook fail on every tool call, so `magent attention` and
  `magent watch` showed that session's state unchanged until the file was
  removed. The next tool call now overwrites the record.

- **`magent node setup` refuses a dangling `id_ed25519.pub` link.** A `.pub`
  link whose target is missing read as no `.pub` at all, so setup wrote the
  public key, and ssh-keygen its own, through the link to wherever it pointed.
  Setup now stops on that key with a `fail` row and exit 1 before writing
  anything. A `.pub` link to a real file is still only read.

- **`magent node recall` reports a commit record nested too deeply instead of
  crashing.** When the node was unreachable and its saved commit record was
  nested past magent's depth limit, recall stopped with a Python traceback. It
  now prints the usual "the commit record ... is unreadable" note, as for any
  other damaged record.

### Known issues

- rc1's two known issues, the output-cap reason and `"node": "auto"` not being
  placed, are fixed in this release candidate.
- `"node": "cloud"` is reserved, and in this release it runs as an ordinary
  local session.

## [3.20.0rc1] - 2026-09-28

### Added

- **Nodes: run a project's whole agent session on another machine, with git as
  the source of truth.** List a pool machine (a *node*) once under
  `settings.nodes` -- `{"<nick>": {"host": "...", "user": "...", "root":
  "~/magent"}}`, a nick being up to six of `a-z`, `0-9` and `-` -- and pin a
  project to it with `"node": "<nick>"` (exclusive with `host`). `magent --go`
  and `magent up` then bring that project up ON the node over ssh: the node
  holds a `git clone` of it at your current branch under `root`, your folder is
  never mirrored, and work comes home the way it already does, by the agent
  committing and pushing. A bring-up refuses a repo with no `origin`, a
  detached HEAD or a branch with no commits, and a dirty or unpushed tree
  unless you pass `--allow-dirty` (the node then gets origin's copy, without
  those edits). The session runs under tmux on the node (`tmux -L magent`,
  tmux 3.2 or newer), and its window here is the same reconnecting
  `magent-attach-client` pane `magent attach` opens.

  Every bring-up ships, one way: the project's gitignored `.env*`,
  `.claude/settings.local.json`, `CLAUDE.local.md` and `.mcp.json`, its Claude
  auto-memory, anything in the project's new `push` list, and your user scope
  -- the `gh` token, Claude `settings.json` less what only works on this PC,
  the user MCP servers the node can reach or run and their OAuth entries,
  plugins and skills. The Claude login itself is never copied (its refresh
  token is single-holder): log in once per node with `ssh <user>@<host>
  claude`.

- **`magent node setup <nick>`, `magent node doctor` and `magent node sync`.**
  `node setup` prepares a machine once -- packages, a per-person Unix user
  (`--user`, repeatable), your ssh key, Claude Code and the node's own GitHub
  key, then the user scope and a check -- logging in as `root@<host>` for that
  one hop only; every step prints `ok`, `did` or `skip`, so it is safe to
  re-run. Registering the node's GitHub key needs this PC's `gh` to hold
  `admin:public_key` (`gh auth refresh -h github.com -s admin:public_key`).
  `node doctor [<nick>] [--json]` checks a node without changing it: tools, the
  Claude login, the GitHub key, locale, disk, and this PC's sync daemon (exit 0
  healthy, 1 when a check failed, 2 for a nick not in `settings.nodes`), and
  `magent doctor` gains a `nodes` row that is a warning at worst. `node sync`
  mirrors every node's session list, a load sample, and the Claude transcripts
  and agent state of the sessions this PC placed there into `~/.magent/nodes/`,
  one ssh per node every `settings.nodeSync.pullIntervalS` (30 s); `magent
  serve` keeps it running whenever a project has a node (`-d` detaches it by
  hand, `--once` runs one tick, `--stop` stops it).

- **Node sessions show up where local ones do.** `magent status` and `magent
  sessions --json` list each node session with its node, `magent attention`
  and `magent watch` read node agents' states, and a node session's status bar
  wears `magent @<nick>`. `magent down` pulls a node session one last time
  before it stops it, and `down --all` includes node sessions and stops the
  sync daemon.

- **Config schema v4**: `settings.nodes`, `settings.nodeSync`
  (`pullIntervalS`, `sampleIntervalS`, `historyH`) and a project's `node` and
  `push`. A version 3 config still loads, with the usual warning until `magent
  config migrate` stamps it.

### Fixed

- **Projects whose path has a `.` or `_` in it continue their Claude
  conversation again.** magent named the directory Claude Code files a
  project's sessions under by a rule that kept `.` and `_`; Claude replaces
  every character outside `A-Z`, `a-z` and `0-9` (the drive colon included) and
  cuts a name over 200 characters with a hash suffix. For every such project
  magent looked in the wrong directory, so the fresh-start probe dropped
  `--continue` and the agent opened a new conversation instead of continuing,
  and project discovery did not match its sessions to it. The rule is now
  Claude Code's own, checked against a real session store (295 of 297
  directories; the other two were sessions that changed directory mid-run).

- **On Windows, every ssh magent opens uses one client: Windows' own OpenSSH
  first, `ssh` on PATH only as the fallback.** That covers a `host` project's
  terminal, `magent attach`'s panes, its host status poll and bring-up hop, and
  `--no-mux` panes. Each used to run whatever `ssh` PATH offered first, so
  under Git Bash one connection could go through MSYS ssh and the next through
  Windows' OpenSSH -- which share `~/.ssh` but not the ssh agent -- and a PC
  with Windows' OpenSSH but no `ssh` on PATH was warned at launch that it had
  no ssh client. If you relied on a different ssh earlier on PATH, magent now
  uses Windows' own whenever it is installed.

- **F2 no longer opens the wrong folder for a project whose path holds a
  cmd.exe metacharacter.** On Windows `code` is `code.cmd`, which runs through
  `cmd.exe` and re-parses its command line, so a folder named with `&`, `|`,
  `<`, `>`, `^`, `%`, `"` or `!` (or a control character) could open something
  else while the status line flashed success. F2 now refuses such a folder and
  flashes `F2: folder name has a character code.cmd can't pass`. An `.exe`
  editor, or `code` off Windows, is unaffected.

- **On Linux and macOS, two `magent attention -d` daemons can no longer run at
  once.** A second daemon, refused because one was already running, deleted the
  running one's lock file on its way out, so a third could take a fresh lock
  beside it; and a lock taken on a file its holder had just deleted is now
  taken again rather than kept.

- **Sentry reports no longer carry local variables.** With
  `MAGENT_SENTRY_DSN` set, sentry-sdk 2.x attached every frame's local
  variables to an error report, scrubbing them by key name only. magent now
  turns that off (`include_local_variables=False`).

### Known issues

- A node reply cut at the output cap can show a half-written last stderr line
  as its reason, when the node-side writer dies at the closed pipe after the
  cap. Fixed in the next release candidate.
- `"node": "auto"` is accepted but not placed yet: a fresh `auto` project's
  bring-up refuses it ("needs a placement"), so pin the project to a nick in
  this release. The next release candidate places it by each node's load
  history.
- `"node": "cloud"` is reserved, and in this release it runs as an ordinary
  local session.
## [3.19.4] - 2026-09-29

### Fixed

- **A desktop hand-off from a folder whose path has non-ASCII characters
  works again (Windows).** Since 3.18.0, magent wrote the hand-off script as
  UTF-8 without a byte-order mark, so Windows PowerShell 5.1 read it in the
  legacy code page. A hand-off from such a folder therefore failed, and some
  letters, such as `Ñ` or `т`, even ended the quoted path early. The script
  is now written with a byte-order mark, so PowerShell reads it as UTF-8.
  magent also now escapes all five characters PowerShell ends a quoted
  string on: the curly quotes `‘` `’` `‚` `‛` as well as `'`.

- **A settings file magent cannot read is refused by name, never with a
  traceback and never by rewriting it.** This covers the Windows Terminal
  `settings.json` (`magent terminal`, `doctor`), Claude Code's
  `settings.json` (`magent hooks`) and `~/.magent/.env`.
  - A file nested deeper than the JSON parser allows used to crash
    `terminal`, `hooks` and `doctor`, and `doctor --json` printed nothing at
    all.
  - A `.env` that is not UTF-8, or that another program holds locked, used to
    crash every command. It now fails like any invalid environment, with one
    line naming the file and the repair. A `.env` saved with a byte-order
    mark now loads.
  - `magent hooks install` could rewrite a Claude `settings.json` whose shape
    it did not understand, replacing your values. It now refuses. `magent
    hooks status` says it cannot tell what is wired and exits 1, instead of
    crashing or listing every hook as missing.
  - When `hooks install` rewrites `settings.json`, the file keeps its
    permissions. A file that can hold API keys no longer comes back readable
    by everyone on Linux and macOS, and a read-only file is refused rather
    than silently replaced.
  - `magent terminal` gives its "comments and trailing commas" advice only
    when the file really has a JSON syntax error.
  - A Claude `settings.json` saved with a byte-order mark, as Windows
    PowerShell 5.1's `-Encoding utf8` writes it, is now read by `magent hooks
    install` and `magent hooks status` instead of being refused as invalid
    JSON. `hooks install` writes the file back without the mark.

- **A name your console cannot print no longer crashes a command (Windows).**
  When output was piped or redirected, one character outside the Windows
  code page, such as a CJK letter in a project path, ended `magent config
  show`, `magent up --json` and every other printing command with a
  `UnicodeEncodeError` traceback. For a desktop hand-off, whose output is
  always redirected, that could happen after the sessions were already up.
  Such a character now prints as a Python escape (`\u4e2d`), and everything
  else prints as before. A desktop hand-off from a folder such as `café` now
  relays its accents instead of garbling them.

- **Bringing up the fleet can no longer hang forever on one stuck psmux
  session (Windows).** `magent --go`, `magent up` (also the host side of
  `magent attach`) and the menu's `u` waited, with no limit, on every psmux
  command they ran. One session that stopped answering held the whole
  bring-up, so the command never returned. Every wait now has a deadline. A
  session magent cannot get an answer from is left alone, never killed and
  re-created, because an unresponsive session can still be a live agent in
  the middle of a turn. The rest of the fleet comes up, and each session that
  could not is listed under "failed to come up" with the reason.

- **A desktop hand-off no longer loses a fast command's exit code
  (Windows).** Since 3.18.0, a `magent up` that arrives over ssh re-runs
  itself on the host's desktop and reports that copy's exit code. Windows
  PowerShell started that copy and let go of it, so a command that finished
  quickly lost its exit code, and a bring-up that had worked came back with
  none. A small Python launcher now starts the command and keeps hold of it,
  so the exit code always comes back. A command that cannot start at all is
  now reported at once, with the reason, instead of after a wait.

## [3.19.3] - 2026-09-28

### Fixed

- **Claude sessions resume again in projects whose path contains a dot or an
  underscore.** magent finds a project's Claude Code conversations in a folder
  named after the project's path, but it spelled that name differently from
  Claude Code. It kept `.` and `_`, where Claude Code turns every character
  other than a letter or digit into `-`. For a project such as `my_repo` or
  `site.v2`, magent concluded there was nothing to resume. So since 3.11.1,
  `--go` and `up` dropped `--continue` and started the agent fresh, and
  `magent discover` and the session picker did not list those sessions.
  magent now uses Claude Code's own rule, including the shortened, hashed form
  it gives a very long path.

- **`magent send` no longer reports a prompt as sent when it could not read
  the pane back.** The fleet commands read a pane with a 3-second budget.
  When a busy multiplexer took longer, the read came back empty and was taken
  at face value:
  - `magent sessions --json` and `magent model` showed a live session as
    `nopane`;
  - `magent peek` printed nothing and exited 0;
  - `magent send` printed `OK sent` and exited 0 without having confirmed
    anything.

  A read that runs out of time is now reported as a timeout:
  - the session's state is `timeout`;
  - `send` exits 4 with `could not read X's pane within 3s; delivery
    unconfirmed`;
  - `peek` exits 3 with the reason on stderr.

  The budget is unchanged, so a multiplexer that has stopped answering still
  cannot hang these commands.

- **`magent attention -d` no longer reports a daemon that is still starting
  as failed.** The launcher gave the new daemon about 2 seconds to register.
  On a busy machine that took up to 11 seconds, so the launcher printed
  `attention daemon failed to start` and exited 1 while the daemon went on
  to run anyway. It now waits up to 20 seconds. It still returns as soon as
  the daemon registers, and it reports at once if the daemon exits. The
  Alt+V listener start had the same 2-second window and now shares this one.
  A daemon that really does not register in time is still reported as
  failed, and it is left running rather than killed.

- The upload watchdog no longer starts a second `magent serve` beside one it
  started that is still coming up. This only mattered with
  `MAGENT_UPLOAD_RESPAWN_COOLDOWN_S` set below a server's startup time; the
  default 60 seconds was not affected.

- **A second `magent serve` on a port that is already served now exits instead
  of sharing it (Windows).** The server allowed address reuse, and on Windows
  that let a second server bind a port that was already listening. Two servers
  then shared the port in silence while the pid file named only one of them, so
  the watchdog could stop or restart the wrong one. On Windows the server now
  claims its port exclusively. A second serve, whether started by hand, by
  `--ensure` or by the watchdog, exits with "port N is already in use" and
  leaves the running server and its pid file alone. Restarting serve right away
  still works on every OS. A port Windows has reserved (an excluded port range)
  is reported as reserved, with the `netsh` command that lists the ranges, not
  as in use.

- **On Linux and macOS, two `magent attention -d` daemons can no longer run at
  once.** The lock that stops a second daemon from starting could be held by
  two processes at the same time when several starts raced, in two ways:
  - a start that lost the race deleted the lock file on its way out;
  - a start could lock a file that another process had already deleted.

  The lock now has exactly one holder. Windows was not affected.

- **A Windows host brought up through `magent attach` no longer reports a
  successful desktop hand-off as failed.** Since 3.18.0, a `magent up` that
  arrives over ssh re-runs itself on the host's desktop and reports that
  copy's exit code. magent read the exit code as soon as its file appeared.
  But PowerShell creates that file before it writes to it, and refuses
  readers until it has finished. So the read often found the file empty or
  locked, and the hand-off was reported as never having run. An exit code now
  counts only once it reads as a whole number. A file that stays unreadable
  is reported as a command that finished with an unreadable exit code, with
  the reason, rather than as a command that never ran.

- **A config holding text with no UTF-8 form is refused when it loads, naming
  the field.** A JSON escape such as `"\ud83d"` (half of an emoji) used to
  load without complaint. Then:
  - `magent --go` crashed partway through its listing with a raw traceback;
  - `magent status` reported the config healthy;
  - `magent up` went on to start sessions.

  magent now refuses the config at load, once and in its own words, with
  exit code 1:

  ```
  Error: projects[1].title has text with no UTF-8 form (UnicodeEncodeError): 'api\ud83d'
  ```

  The `--json` commands put the same message in their error envelope,
  `magent doctor` reports it as an invalid config, and `magent config
  migrate` refuses before it writes. Ordinary non-ASCII text, emoji
  included, is unaffected.

- **Log records are no longer written twice, or lost.** Two separate faults:
  - Duplicates: when several threads first used a log at the same moment,
    each could attach its own file writer. That happens, for example, with
    the status-line updates that run in parallel when many sessions time out
    together. Every later record in that log was then written several times.
  - Losses: a record that could not be encoded, typically one naming a file
    whose name is not valid Unicode, was dropped, with `--- Logging error ---`
    printed to stderr.

  Each log now gets exactly one writer, and such a record is written with
  the unencodable characters escaped.

### Changed

- The release pipeline now checks that a release tag names exactly the
  version in the built package, and stops before anything is published if
  it does not. A pre-release tag such as `v3.20.0rc1` is published as a
  GitHub pre-release rather than as the latest release. Nothing in the
  installed package changes.
- The test suite's temporary home now also covers the Windows AppData folders
  and `XDG_CONFIG_HOME`. As a result, tests can no longer leave PowerShell
  cache files in a checkout, or find a developer's real config. Nothing in the
  installed package changes.

## [3.19.2] - 2026-09-27

### Fixed

- **Reviving a session no longer types into an agent that is still working.**
  `magent up` restarts the agent in any live session whose pane has fallen
  back to a bare shell: the interactive `up` always does, `up --revive` asks
  for it, and `magent attach` asks for it on the host every time it connects.
  It judged "fallen back to a shell" from the command psmux reports for the
  pane, and psmux reports whatever is running in the pane's foreground,
  however deep. While Claude Code runs a tool, that reads as `bash`, `pwsh`,
  `grep` or an MCP server, with the agent still alive underneath. On a live
  31-session fleet, 4 sessions read as idle mid-turn, and revive would have
  typed a second start command into each one's prompt. A pane now counts as
  idle only on positive proof: its own process is a shell, and nothing
  running under it is an agent or a command magent launched. Anything magent
  cannot read counts as busy, so the worst case is a dead pane left for you
  to restart. The same rule decides whether a bring-up re-sends a start
  command and what `magent status` shows in its `idle` column. The pane
  checks also share one 10-second deadline, so a multiplexer that stops
  answering no longer costs a full timeout per session. Off Windows there is
  no process snapshot to read, so nothing counts as idle and revive leaves
  every pane alone.

- **Claude agent states update again when the hooks run
  `python -m magent.state_hook`.** That module form is wired by hand,
  typically where a pip rollback deleted the `magent-state-hook` command. It
  ran, exited successfully and recorded nothing, because the module had no
  entry point, so every Claude state that `magent attention`, `magent watch`
  and `magent status` show went stale while every hook reported success. The
  module form now records states exactly as `magent-state-hook` does.
  `magent hooks status` and `magent hooks install` also recognise
  module-form entries as magent's own: `install` no longer adds a duplicate
  entry beside them, and its repair of Windows backslash paths keeps a
  module-form hook in the module form.

  The fix takes effect once this version is installed into the Python the
  hooks actually call. Until then, don't run `magent hooks install` on such
  a machine: older versions don't recognise the module form and add a
  duplicate entry.

### Changed

- Development tooling and CI were refreshed (`ty` 0.0.80 → 0.0.82, the
  locked `ruff`, `playwright` and `sentry-sdk` versions, and
  `tailscale/github-action`). Nothing in the installed package changes.

## [3.19.1] - 2026-09-23

### Fixed

- **`magent --go` no longer hangs when it is not run from a real terminal.**
  3.19.0's project checklist decided whether to ask by checking
  `isatty()` on stdin, and on Windows that answers yes for the `NUL` device
  and for a console inherited by a process whose output is being captured. So
  `magent --go < NUL`, a scheduled task, `magent --go > log.txt`, and a script
  capturing `--go` would draw the checklist where nobody could see it, then
  wait forever for a key. The checklist now appears only when stdin is a real
  console (`GetConsoleMode` on Windows) **and** stdout is a terminal.
  Everywhere else `--go` launches every enabled project, as it did before
  3.19.0.

- **`magent hotkey` sends to the configured upload port.** Run by hand without
  `--server`, it posted Alt+V uploads to `http://localhost:8033` even when the
  config's `uploadPort` said otherwise. It now defaults to this config's
  `uploadPort` (8033 only when there is no readable config); an explicit
  `--server` still wins. Listeners magent starts itself always passed
  `--server` and were never affected.

## [3.19.0] - 2026-09-22

### Added

- **`magent --go` now asks which projects to launch.** A fleet grows, and most
  launches want four of its fourteen windows; until now `--go` meant all of
  them. On a real terminal it shows a checklist first — projects grouped by
  their `group` field, ungrouped ones last under `other`, and **everything
  already checked**, so pressing Enter is byte-for-byte the old behaviour.
  Up/Down (or `j`/`k`) move, Space toggles a row, `a`/`n` check or clear
  everything, `g` toggles the whole section the cursor is in, digits 1-9 toggle
  that numbered row, Enter launches the checked set, and `q`/Esc leaves with
  `Nothing launched.` — as does Enter with nothing checked. The interactive
  menu's launch row goes through the same prompt.

  Off a terminal — a script, cron, CI, a pipe — there is no prompt and every
  enabled project launches, unchanged. `--all` (`-a`) is the same escape hatch
  on a terminal, `-g <group>` narrows the checklist to that group, and
  `--retile-all` is never asked, since it launches nothing.

- **`magent send`, `magent model`, `magent peek` and `magent sessions --json` —
  drive a running fleet from any other shell.** Until now the only way to type
  into an agent was to find its window. `magent send <session> "<text>"` names a
  session (case-insensitively, by prefix or a unique substring), pastes the text
  into it literally and presses Enter, then confirms the prompt actually left the
  input line — `--wait-idle` holds until the agent is between turns, `--compact`
  compacts first, and the exit code says which of "not found" (2), "the
  multiplexer refused" (3) and "typed but not confirmed sent" (4) happened, so a
  script can tell them apart. `magent model <session|--all> <model> [--effort]`
  switches models only while a session is idle, retrying the busy ones and
  re-reading the pane footer to verify the switch landed. `magent peek <session>`
  tails a pane read-only, and is safe to redirect to a file. `magent sessions
  --json` prints every configured session with its name, cwd, live flag and —
  for the live ones — the model, effort and state read off the pane.

  Every one of these is exercised in CI against real multiplexer sessions on
  Windows, macOS and Linux, not a mock, which is how three defects in them were
  caught and fixed before this release.

### Changed

- Development tooling and CI actions were refreshed (`ty` 0.0.74 → 0.0.80 and
  three other dev-only pins, plus `astral-sh/setup-uv`). Nothing in the installed
  package changes.

### Fixed

- **`magent sessions` and `magent status` now age agent states with the
  staleness windows you configured.** `settings.attention.stalenessWorkingS` and
  `stalenessNeedsInputS` were honoured by the attention daemon, `magent watch`
  and `status --json`'s `agents` array — and silently ignored by the session
  picker and by `status`'s psmux-session table. A single `magent status` run
  could therefore age the two halves of its own report by different rules and
  disagree with itself about the same session. There is now one translation of
  `settings.attention` into those windows, and every surface reads it.

- **`magent docs` describes the CLI that is installed.** Nine top-level commands
  (`send`, `model`, `peek`, `doctor`, `watch`, `attention`, `mobile`, `termius`,
  `hooks`) and `sessions --json` had no row at all in the generated reference,
  and fifteen of the rows that did exist were wrong or stale — `down --all` never
  mentioned that it also stops the Alt+V listener and the attention daemon, and
  `down`'s row contradicted `down`'s own docstring. Five real
  `settings.attention` fields (`pollIntervalS`, `stalenessWorkingS`,
  `stalenessNeedsInputS`, `debounceS`, `stateTtlDays`) were undocumented while
  `magent attention --help` pointed at one of them. The reference is now pinned
  to the click registry and to the settings serializer in both directions, so a
  command or setting can no longer appear, vanish or be renamed without the row
  following it.

- **The homepage and PyPI badges pointed at other people's projects.** The
  `Homepage` link on the PyPI page — the highest-authority inbound link this
  project has — sent every visitor to `magent.io`, a parked domain that is not
  ours and advertises itself as for sale; it now points at `magent.now`. The
  README's version and downloads badges read the PyPI project `magent`, an
  unrelated multi-agent-RL library, so the top of the README advertised its
  version and its download counts as ours. Both now read
  `magent-multi-ai-agents-manager`.

## [3.18.1] - 2026-09-13

### Fixed

- **Attach windows no longer come up colourless when magent is launched from
  an AI agent's terminal.** An agent harness sets `NO_COLOR=1` in every command
  it runs, so a `magent --go` typed into one handed that setting to every attach
  window it opened — the multiplexer client inside each pane is what paints it,
  and it obeys `NO_COLOR`. The result was a screen full of black-and-white
  windows wrapped around agents that were themselves in full colour. The
  override is now dropped from a local attach window, but only when the
  environment also shows that an agent harness put it there. `NO_COLOR` set in
  your own shell still does exactly what you asked, and nothing else about the
  window's environment changes.

## [3.18.0] - 2026-09-12

### Added

- **A bring-up that finds itself in a non-interactive logon session re-runs
  itself on the desktop.** On Windows, OpenSSH is a service, so the
  `magent up` that `magent attach` asks a host to run — and the upload server
  it ensures there — were born in logon Session 0, which has no desktop
  attached to any monitor. Those sessions are real, invisible and unkillable
  from the host's own desktop, and because psmux's session registry is shared
  they hold their names, so every later bring-up on the real desktop fails
  with "session never came up". Both commands now hand the work to the
  logged-on desktop through Task Scheduler (no password, no elevation, no
  task left behind), wait for it, relay its output and exit with its code.
  `MAGENT_SESSION0_POLICY` chooses: `handoff` (default), `allow` for a
  headless Windows host that is only ever reached over SSH, or `refuse`.
  With nobody logged on at the console there is nowhere to hand off to, so the
  bring-up refuses and says so instead of waiting out a task that will never
  start. Nothing changes on macOS or Linux, where an SSH login is ordinary
  work.
- `magent doctor` gains a `psmux-session0` check and `magent status` a warning
  line (plus an additive `psmux_session0` count in `--json`) counting psmux
  servers already stranded in logon Session 0 — the reason a session name can
  refuse to come up on a machine that looks idle. Both are warn-at-worst:
  magent did not start those processes and cannot stop them.

### Fixed

- **`magent attach` no longer discards what the host said about its own
  bring-up.** The remote `magent up`'s stdout was thrown away, so a laptop
  watched a bring-up "succeed" while the host printed its casualties into a
  pipe nobody read. Every non-empty line now reaches the attaching machine,
  indented.
- Session creation can no longer happen in a non-interactive logon session by
  any route. `psmux.launch_verified` — the one choke point every session magent
  creates passes through — refuses instead of spawning, and the "N session(s)
  failed to come up" report carries the reason rather than leaving it in
  `~/.magent/logs/launch.log`.

## [3.17.0] - 2026-09-04

### Changed

- **`magent --go` always ends with a full retile.** It used to tile only
  the windows it had just launched, slotting them from grid position 0
  with the rest of the fleet ignored -- so a top-up `--go` could drop a
  new window on top of an old one and needed a manual retile afterwards.
  `--go` now launches whatever is missing and then tiles every open
  magent window, pre-existing ones and attach panes included, exactly as
  `--retile-all` does. A `--go --dry-run` therefore previews the whole
  on-screen fleet, not just the new windows.

- **psmux status-bar entries show the project name alone.** The window
  entry no longer carries the `0:` index prefix, and a name longer than
  16 columns is shown truncated (`magent-multi-...`). Display only:
  session names, window titles and every probe keep the full name, so
  nothing that matches on it changes.

### Fixed

- **Projects with a space, dot or colon in their name were respawned on
  every `--go` and reported "not found" by the tile pass.** psmux cannot
  carry those characters in a session name, so the window was created
  and titled under the sanitized form (`GitHub-Advertisment`) while the
  launch path probed and tiled by the raw one (`GitHub Advertisment`).
  Both now share the sanitized key: the live session is recognized, the
  window is found, and it tiles with the rest.

## [3.16.0] - 2026-08-31

### Added

- **Clipboard captures are PNG now -- ~10-20x smaller than the BMPs they
  replace.** An Alt+V screenshot used to land as a ~1.7 MB uncompressed
  BMP under `~/.magent/uploads`; the capture now encodes the mainstream
  clipboard shapes (uncompressed 24/32bpp DIBs, standard channel masks)
  as PNG with a pure-stdlib encoder, and the upload names the file and
  its MIME type from the actual bytes. Anything the encoder does not
  positively recognize still ships as the proven BMP wrap -- a wrong
  image is worse than a big one, so unrecognized shapes are refused,
  never guessed at.

### Fixed

- **psmux window names belong to magent, not to whatever the pane is
  running.** psmux's automatic rename showed the pane's current command
  in the status line -- after a Claude Code self-update that read
  `0:claude.exe.old` instead of anything about your project. Every
  status-line decoration pass now pins the window name to the project
  name and switches automatic renaming off, so existing sessions heal on
  their next decoration tick -- the same ownership doctrine the window
  *titles* already follow.

## [3.15.1] - 2026-08-31

### Fixed

- **Alt+V went silently dead on local machines in 3.15.0 -- native local
  paste is now opt-in.** 3.15.0 made a local press deliver one injected
  Ctrl+V instead of running the capture/upload pipeline, but Claude Code
  on Windows reacts only to a *physical* Ctrl+V and ignores the injected
  key -- so the press reported success while nothing pasted. The default
  is back to the proven capture/upload path everywhere; set
  `MAGENT_ALTV_NATIVE=1` to opt in to native delivery for panes whose
  agent demonstrably pastes on an injected Ctrl+V. (psmux delivers the
  key correctly -- the same injection pastes fine in a PowerShell pane;
  the agent's input stack is the boundary.)
- **Pressing F2 no longer pops a console window full of VS Code logs.**
  The hotkey listener is a console-less process, so the `code.cmd` shim
  it spawned was allocated a brand-new visible console that streamed VS
  Code's internal logs for as long as the editor ran. The spawn is now
  windowless with detached streams -- same family as 3.14.0's
  empty-terminal-storm fix, on the one spawn it missed.

## [3.15.0] - 2026-08-31

### Changed

- **A local Alt+V press pastes natively -- the capture/upload pipeline
  is for machines apart.** The BMP capture, HTTP upload and `send-keys`
  inject exist to move an image between machines (laptop viewer to
  desktop host over attach; phone to host over the upload page). On the
  same machine they are pure overhead: the pane's agent reads the
  clipboard itself on a paste keystroke, and locally that clipboard is
  the one you copied into. A press whose listener is locally wired now
  sends exactly one Ctrl+V into the pane and the agent pastes a real
  attachment -- no capture, no upload, no file under
  `~/.magent/uploads`. Remote-attach and phone uploads are untouched,
  and `MAGENT_ALTV_NATIVE=0` restores the upload path locally for
  agents without native clipboard paste. The status line narrates the
  shorter script: `Alt+V: pasting...` then `Alt+V: pasted from
  clipboard`.

### Added

- **A real end-to-end guard against the empty-terminal storm.** A new
  cross-OS test tier drives a genuinely console-less `magent serve`
  through flash, upload-inject and session-probe traffic and asserts
  no psmux spawn ever opens a visible console window -- the regression
  behind 3.14.0's burst-of-empty-terminals fix can no longer return
  silently.

## [3.14.0] - 2026-08-31

### Added

- **Type-to-filter project picker in the interactive menu and session
  switcher.** Start typing a project name and the list narrows and
  reorders to the closest matches -- prefix beats word-boundary beats
  substring beats in-order subsequence, ties keep config order -- with
  arrow keys to move the highlight and Enter to launch the top match.
  Digit shortcuts, single-key commands (`q`, `d`, ...) and the
  bare-Enter default are byte-for-byte unchanged, and non-tty callers
  keep the line-based prompt through the same renderer. One shared
  component (`cli/picker.py`) drives the menu, the group submenu and
  the session switcher; a real-pseudo-terminal test tier pins the
  interactive path on Windows, macOS and Linux.
- **The same typeahead on the mobile upload page.** The project pills
  gain a filter box with the identical ranking rules as the CLI;
  typing narrows and reorders, arrows walk the highlight, and Enter
  and a tap share one selection path. Pinned by real-Chromium
  browser tests.
- **`magent terminal install` / `magent terminal status`.** Installs
  Windows Terminal `sendInput` keybindings that survive psmux, which
  drops key modifiers in transit: Ctrl+Backspace becomes the Ctrl+W
  word-erase byte and Shift+Enter becomes ESC CR (what Claude Code's
  `/terminal-setup` writes -- and that tool refuses to run inside a
  tmux/psmux pane, which is why magent ships this). The engine
  round-trips the whole settings file and refuses -- never rewrites --
  one the stdlib parser can't read (Windows Terminal accepts JSONC),
  writes control characters as escape text, supports both settings
  schema generations, never overrides a user's existing binding, and
  backs the file up before any write. `magent doctor` gains a
  matching `wt-keys` check, warn-at-worst.
- **The psmux fleet runs at above-normal priority, kept there by a
  sweep.** Typing into a magent window under heavy fleet CPU load
  used to lag badly: the multiplexer's client and server are
  windowless normal-priority processes Windows never boosts, so a
  saturated box starved the interactive path. Three owners now hold
  every psmux process at AboveNormal -- the launch bring-up, the
  attention daemon's poll tick, and a `magent serve` supervisor
  thread -- admin-free, idempotent, and never downgrading a process
  someone set higher. `MAGENT_PSMUX_BOOST=0` opts out. CI pins
  psmux 3.3.8, which carries the matching upstream fix.
- **`magent attention -d` now supervises the upload server.** The
  daemon probes the configured port every tick and respawns a dead
  `magent serve` (rate-limited by a 60-second cooldown), so a crashed
  server heals without anyone noticing the phone uploads went dark.
  `magent status`/`doctor` name the death instead of hiding it.
  Gated on `settings.uploadServer` and `MAGENT_UPLOAD_SUPERVISOR=0`.
- **`magent doctor` diagnoses a machine-wide psmux control-plane
  wedge** -- the state where every psmux command hangs and nothing
  else on the box says why.

### Fixed

- **Alt+V no longer spawns a burst of empty terminal windows.** On
  Windows, a console-subsystem child of a console-less parent is
  given a brand-new console, and Windows 11's default-terminal
  setting materializes each one as a real, empty Windows Terminal
  window. The background fleet (`magent serve`, `attention -d`, the
  hotkey listener) runs console-less, so every one-shot psmux client
  it launched popped a window -- one press (three narration flashes,
  the paste injection, and a discovery fan-out probing every
  configured session at once) opened dozens of empty terminals,
  froze the desktop's terminals, and only then landed the paste.
  Every psmux control/probe spawn now carries `CREATE_NO_WINDOW`,
  pinned by a contract test that fails the gate on any future spawn
  without it.
- **The picker no longer drops keys typed between keystrokes on
  macOS.** The interactive picker used to toggle the terminal into
  raw mode around every read; macOS discards input queued during
  that toggle (Linux preserves it), so a fast typist or a paste
  could lose characters. One cbreak session now spans the whole
  pick loop. The real-pty test tier also learned that a pty child
  is only as alive as its reader: waits that poll the filesystem
  now keep draining the terminal, which unblocked a deterministic
  macOS CI failure.
- **Concurrent magent processes no longer lose log records to
  rotation.** Several processes share one log name; the stdlib
  rotating handler renames the live file to rotate, which fails on
  Windows under contention and then silently drops every subsequent
  record while the file grows unbounded (measured: 272 of 800 records
  lost). The shared handler now holds no file across records and
  serializes each one under a cross-process lock. A multi-process
  end-to-end test pins every-record-present-exactly-once on all
  three OSes.
- **The phone no longer calls a slow paste a failed upload.** The
  mobile page reads all three paste states -- pasted, still pending,
  refused -- and shows a stalled-but-saved upload in the healthy
  tint with honest wording instead of a false failure.
- **`magent serve` defaults its port to the config's `uploadPort`**
  instead of a hard-coded literal.
- Three test-suite flakes burned down root-cause-first (one was a
  product bug), and the suite is now provably isolated from the
  developer's real `~/.magent` -- a leaking test once stopped a
  live machine's Alt+V listener with a green suite.

## [3.13.1] - 2026-08-18

### Fixed

- **The upload reply is no longer hostage to the paste.** Sending a
  snip used to mean waiting out the paste into the agent's pane inside
  the upload request itself: when psmux was slow to accept `send-keys`
  (measured at 74 seconds under load), the Alt+V listener's own
  20-second deadline expired first and narrated `upload failed - is
  magent serve running?` for an upload that had in fact landed on disk
  and would eventually paste. The paste now runs on its own worker with
  exactly one attempt (bounded at 60 seconds -- a retry against a
  slow-but-live psmux double-pastes), every `psmux send-keys` call is
  bounded instead of hanging forever, and the upload reply waits at
  most 3 seconds before answering with one of three honest paste
  states: pasted, still pasting, or refused. A stalled paste now
  narrates `Alt+V: image saved - psmux is slow, paste still pending`
  -- a success tint, because the image is safe on disk -- instead of a
  false failure. Measured press-to-outcome against a 30-second psmux
  stall: 3.1 seconds. A new non-mocked end-to-end test drives that
  exact stall through a real `magent serve` and pins the fast answer,
  the pending narration, the byte-identical file, and the
  single-attempt guarantee on every OS.
- **The Alt+V end-to-end tier no longer loses its own evidence on
  Windows.** The tier's recording multiplexer appended all records to
  one shared file, and Windows appends are not atomic -- concurrent
  invocations tore or dropped lines, failing roughly two of every
  three Windows CI runs with phantom "missing flash" and "missing
  paste" verdicts. The product itself never lost a flash (the flash
  pipeline is serialized end-to-end; that is now proven and pinned).
  Each recorder invocation writes its own atomically-published record
  file, a torn record is a loud failure instead of a silent skip, and
  a regression test pins zero loss under twelve concurrent spawns.

## [3.13.0] - 2026-08-18

### Added

- **Every Alt+V press narrates itself on the status line, from the chord.**
  Pressing Alt+V used to give no feedback until the whole upload finished
  -- and under load, often no feedback at all, because the status-line
  flash was killed by its own 3-second subprocess timeout before the bar
  could repaint. The press pipeline now flashes three phases into the
  project's status line: `Alt+V: capturing...` the moment the chord is
  recognized (before the clipboard is even read), `Alt+V: uploading...`
  once the image is in hand, and then the outcome -- success included.
  Failures name their cause specifically (`clipboard has no image - copy
  one first`, `cannot reach magent serve (connection refused)`,
  `serve said HTTP 400: <reason>`, `saved, but psmux would not paste it`)
  instead of a generic error. Flashes are dispatched through one FIFO
  pump, so a press never waits on its own progress report and the phases
  can never arrive out of order; the serve no longer adds a second voice
  to a press the listener already narrates. Measured press-to-bar latency:
  65-176 ms. A new non-mocked end-to-end tier drives a real press against
  a real `magent serve` and a real recorded multiplexer on every OS, so
  the phase order, the failure texts, and the latency budget are pinned
  against regression.

### Fixed

- **The reconnect status line no longer erases what you were typing.**
  When a connection dropped mid-session, the in-place "reconnecting"
  line was drawn wherever the cursor happened to sit -- which, in an
  agent session, is usually inside the prompt box, on top of the sentence
  you had typed but not yet sent. The supervisor now paints the status
  line on the terminal's bottom row with an absolute jump-and-return
  (save cursor, draw, restore), so the frozen frame -- your typed text
  included -- stays exactly where it was through the whole outage and is
  still there after the link heals. Keystrokes made during the outage are
  forwarded, not swallowed. A real-terminal test tier replays the actual
  byte stream into a screen model and asserts the grid: only the bottom
  row may change. This runs on the *attaching* machine, so the client
  side must upgrade to see it.

- **A silent or chatty child can no longer hang the end-to-end suite
  until CI cancels the job.** The pseudo-terminal test driver had two
  deadline holes (an untimed read on Windows, and a deadline check
  skipped whenever output kept arriving) that let one blocked test burn
  the whole job's time budget and take every other result with it. The
  driver now enforces a wall-clock deadline on every wait and carries the
  partial transcript in the failure, and every pty test runs under a
  whole-test time budget. Exposed along the way: driving a Windows
  pseudo-terminal *over* Windows OpenSSH nests two ConPTYs and mangles
  Enter into a raw key record the remote shell never accepts -- that leg
  is now a loud skip on Windows (it still runs for real on Linux and
  macOS) and a ledger entry.

## [3.12.3] - 2026-08-18

### Fixed

- **An outage is a status line, not a log.** During a connection drop, an
  attach pane used to print a fresh multi-line block for every redial
  attempt -- plus ssh's own raw noise (`Connection timed out`,
  `client_loop: send disconnect`) -- so a long wifi flap scrolled the pane
  full of junk that then wrapped into overlapping garbage. The reconnect
  supervisor now renders the whole outage as **one line updated in
  place**: target, attempt count, a live retry countdown, ssh's last
  complaint condensed, and the Ctrl+C hint -- clipped to the pane width so
  it can never wrap (narrow panes drop the hint first, then the target,
  never the countdown). ssh's stderr is captured off-screen during redial;
  host-key-changed warnings still pass straight through, and if the pane
  gives up, ssh's last lines are printed so the cause is never hidden.
  When the link heals, the status line is erased and the session takes
  back over cleanly, with a one-line "reconnected after N attempts"
  record kept in scrollback. Panes with redirected output keep plain
  one-line-per-attempt logging. Auth prompts are unaffected -- ssh asks
  for passwords via the terminal directly, not stderr. The reconnect
  decision logic (redial on 255, out-of-band session probe, bounded
  give-up) is byte-for-byte unchanged; this runs on the *attaching*
  machine, so the client side must upgrade to see it.

## [3.12.2] - 2026-08-18

### Fixed

- **Launching from inside an AI agent no longer poisons the spawned
  sessions.** Running `magent up` from a shell hosted by a coding agent
  (Claude Code, a CI harness) leaked that harness's environment into every
  spawned session: inherited session markers made the child agent believe
  it was a nested sub-session -- silently disabling transcript saving --
  and an inherited `NO_COLOR` rendered every pane in plain white. Every
  spawn that hosts an agent (psmux sessions, launch-path terminals, VS Code
  windows, the F2 editor) now routes through one scrubbing seam that strips
  the launcher's agent-session markers, its colour overrides
  (`NO_COLOR`/`FORCE_COLOR`/`CLICOLOR`/`CLICOLOR_FORCE`), and the
  multiplexer nesting markers. The scrub is an exact list, not a namespace
  sweep -- credentials and user configuration pass through untouched, and
  `TERM` is never modified.

- **`magent down` now stops every session it promised, verifies the kills,
  and reports only what it proved.** Three defects let sessions survive a
  `down --all` while the report claimed success: session liveness had three
  independent implementations with different retry policies, so under load
  `down` could see fewer live sessions than the picker did and silently
  skip the rest; `down --all` acted on that one unretried probe instead of
  the configured session list; and the summary counted kill *attempts*,
  never re-checking reality. Liveness is now one shared seam (probe with
  one retry), `down` targets the configured sessions themselves, kills in a
  bounded parallel fan-out (no more sequential sweep a remote 60s timeout
  could truncate to a config-order tail -- the remote budget is now 300s),
  then re-probes and re-kills survivors -- and the report names, in red,
  any session that would not stop instead of counting it as stopped.

## [3.12.1] - 2026-08-18

### Fixed

- **A flaky connection no longer closes attach panes -- they redial until
  the host answers.** The reconnect supervisor trusted the ssh exit code to
  tell a deliberate detach (exit 0, stop) from a connection failure (255,
  reconnect). But a Windows host never propagates a remote command's exit
  status over a pty: a session that *died* also handed the pane a clean 0,
  so during a wifi flap every pane closed announcing a detach the user never
  made. On any exit other than 255 the supervisor now asks the host over a
  separate non-pty connection -- where exit codes are truthful on every
  OS -- whether the session still exists: alive means a real detach (the
  pane stops as before); gone or unanswerable means the pane keeps
  redialling, bounded so a session that is genuinely never coming back
  stops with the cause named after five looks. Only a positive "the session
  is alive" answer can ever close a pane. The probe asks psmux, not magent,
  so it works against older hosts; the attach command itself is
  byte-identical, so corpse detection and `--no-reconnect` behave exactly
  as before.

- **Session creation now breaks out of the launching process's job.** psmux
  servers were started with a plain spawn, inheriting whatever Windows Job
  Object the launcher sat in -- so a session's lifetime could in principle
  be coupled to the process tree that created it (an ssh connection, a
  terminal about to close). Servers are now spawned through the same
  breakaway path the upload server already used. Hardening: CI could not
  reproduce a session dying with its connection even without this change,
  so it closes a documented gap rather than a demonstrated one.

- **`magent down --all` now says what it does.** Its help and the README
  state plainly that it stops every psmux session *and the agent running
  inside each* -- not just the background daemons.

## [3.12.0] - 2026-08-16

### Added

- **`magent serve` now owns the Alt+V listener -- and magent says when
  Alt+V is broken.** The hotkey listener used to be spawned once by whatever
  launched it and then forgotten: a reboot, a crash, or an upgrade left
  Alt+V silently dead, with `magent status` showing a healthy system. The
  upload server now supervises the listener -- it starts one if none is
  running, re-checks every 30 seconds, and restarts it if it dies -- so "the
  upload server is up" and "Alt+V works" are the same fact. A live listener
  aimed at a remote host by `magent attach` is left exactly as aimed; the
  supervisor only ever fills an empty slot. `MAGENT_HOTKEY_SUPERVISOR=0`
  opts out.

  The health is now visible instead of guessed: `magent status` reports the
  listener three-state -- `ON`, a red `DEAD (upload server is up but no
  listener -- Alt+V does nothing)` that also sets exit code 3 and prints the
  repair command, or an honest `off (starts with the upload server)`.
  `magent doctor` gained a matching `hotkey` check. Every Alt+V press now
  writes one `ALTV outcome=<x> project=<y>` line to
  `~/.magent/logs/hotkey.log`, and every failure (no image on the clipboard,
  clipboard unreadable, upload rejected, unexpected error) flashes a
  plain-words explanation into the project's psmux status line -- a press
  that does nothing now always says why.

### Fixed

- **Window titles stay magent's, even when the app inside rewrites them.**
  A terminal tab renamed by the agent running in it (or by the shell)
  dropped out of the `magent:` title grammar -- removing that window from
  tiling, attach dedupe, corpse pairing, and the Alt+V project lookup all at
  once. The attention daemon now remembers magent windows *by OS handle* and
  repairs a stomped title on its next tick, and a new lint rule (MD006)
  makes it impossible to add a Windows Terminal spawn that forgets
  `--suppressApplicationTitle`. Linux terminals that support locking the
  title get the equivalent flag at spawn time (alacritty, xterm; kitty's is
  already permanent).

- **Re-tile now tiles what is actually on screen -- attach panes included.**
  `magent --retile-all` (and menu option 2) built its window list from the
  local config's projects, so the windows `magent attach` opens -- whose
  names are the *remote* host's session names, present in no local config --
  were never re-tiled, while configured projects whose windows were closed
  were enqueued anyway and sat through a retry deadline before a red "not
  found". Retile now snapshots the screen and tiles exactly the magent-owned
  windows that are open right now: configured windows first (in config
  order), then every other window carrying a `magent:` title, badge-proof
  and deduped by name. Closed windows are skipped outright, and nothing is
  ever spawned. `magent --go --retile-all` keeps its combined meaning --
  launch whatever is missing, then tile everything, attach panes included.

## [3.11.1] - 2026-08-14

### Fixed

- **A brand-new project no longer opens a dead pane.** The default claude
  command carries `--continue`, which resumes the most recent conversation
  *for the current working directory* -- and in a directory that has never
  hosted one, claude exits with "No conversation found to continue": the
  agent never starts, and revive re-runs the same failing command forever.
  Every command-build site (fresh launch, session bring-up, revive, and the
  command list attach uses for `--no-mux` windows) now routes through one
  seam, `sessions.build_start_command`, which checks the project's stored
  sessions on the machine that will run the command and drops the implicit
  resume flag only when there is positively nothing to resume -- starting a
  fresh `claude` instead, with a `launch.log` line recording the decision.
  Deliberately narrow so real failures stay visible instead of being papered
  over: an explicit `--resume <id>`, a per-window `command` override, a
  remote project, a probe that errors, and present-but-unreadable session
  files all keep the configured command byte-for-byte -- if `--continue`
  then genuinely fails, the error stays on screen where it can be read.
  There is no shell-level `|| claude` fallback anywhere: it would fire on
  *any* nonzero exit (masking auth failures, corrupted sessions, CLI
  regressions), and magent never observes the command's exit code in a
  psmux pane in the first place. Codex needs no equivalent (its resume form
  is the explicit `codex resume <id>`, only built when an id exists), but a
  hand-configured `codex resume --last` gets the same guard.

## [3.11.0] - 2026-08-09

### Added

- **Attach windows now reconnect on their own after a connection loss.**
  Remote attach panes used to die with `client_loop: send disconnect` /
  `[process exited with code 255]` whenever the client machine slept or the
  network changed, leaving every terminal a corpse until the next
  `magent attach` closed and reopened them all. Each pane now runs a small
  supervisor (`magent-attach-client`) around the ssh client: when the
  connection drops it prints a reconnect countdown and redials on a backoff
  ladder (2s doubling, capped at 30s, reset after any connection that lasted
  at least 30s) until the host answers again -- panes heal themselves even
  when the host comes back hours later. A deliberate detach (F1 /
  clean exit) and Ctrl+C still end the pane without redialling, and a remote
  command that fails over a healthy connection stops with the cause named
  instead of hammering the host's sshd. `magent attach --no-reconnect`
  restores the previous one-shot behaviour, `--no-mux` panes are never
  supervised (redialling would start a second agent), and the spawn falls
  back to bare ssh with a warning if the supervisor script is not on PATH.
  The ssh dial also gained `-o ConnectTimeout=20` so a redial against a
  sleeping host fails fast instead of hanging for minutes.

  Platform note: Windows OpenSSH does not propagate a remote command's exit
  status over a pty, so on a Windows *host* a remote-command failure is
  indistinguishable from a clean detach -- both stop the pane; reconnect
  itself is unaffected because connection failures are reported by the local
  ssh client.

## [3.10.10] - 2026-08-08

### Fixed

- **Bringing sessions up from inside a magent window no longer creates
  nothing.** psmux (like tmux) exports `PSMUX_SESSION`,
  `PSMUX_TARGET_SESSION`, `TMUX`, `TMUX_PANE` and friends into every pane it
  owns, and magent is routinely driven from inside one of its own windows --
  the interactive menu's `u` especially. The `new-session` child then
  inherited those markers and hit the nested-session guard: `psmux: sessions
  should be nested with care, unset PSMUX_SESSION to force`, after which psmux
  3.3.6 exits 0 having created nothing at all. magent's sessions are SIBLINGS
  by construction -- one session per socket, never a session inside a session
  -- so that one child now runs with the markers stripped
  (`env.psmux_child_env`, the one module allowed to touch `os.environ`).
  Scoped to session CREATION deliberately: measured against the real binary
  from inside a live pane, control and probe commands (`has-session -t`,
  `display-message -t`, `capture-pane -t`) return the same exit code and the
  same bytes whether the markers are present or stripped -- the guard fires
  for `new-session` alone -- so they keep plain inheritance instead of a
  rebuilt environment block under every psmux round-trip. Exactly the
  in-a-session markers go: `TMUX`, `TMUX_PANE` and the `PSMUX*` family.
  `TMUX_TMPDIR` (and any future `*_TMPDIR`) is kept -- it names the directory
  the server's sockets live in, so a child that loses it looks in the default
  location, finds nothing, and reports every session dead. The user-facing
  *attach* client keeps the inherited environment on purpose: attaching from
  inside a pane really is nesting, and psmux's warning is right to fire there.
- **Liveness probes tell the truth.** `psmux -L <name> has-session` with no
  `-t` exits 0 even when no server exists on that socket (proven live:
  `psmux -L definitely-not-a-session-xyz has-session` -> rc 0; psmux also
  keeps internal `__warm__` spare servers per socket that answer it). Every
  probe in the product was therefore blind -- `magent status` reported 42 of
  42 sessions up where the truthful probe found 40 up and 2 down, the menu
  said "All N session(s) already running", the bring-up creation verify could
  never detect a casualty, and revive and the corpse sweeps had nothing to
  act on. All three probe sites (`psmux.has_session`, `psmux_status`'s
  fan-out, the picker's liveness sweep) and the launch path's dedupe check now
  pass `-t <session>`. Safe by construction: magent runs one session per
  socket and the session name is the socket name, so `-t`'s prefix matching
  has nothing else to match.
- **One session psmux refuses no longer aborts the whole bring-up with a
  traceback.** A `new-session` that exited non-zero (`psmux: failed to create
  session 'X'`) raised `CalledProcessError` out of `launch_psmux_session`, and
  `launch_verified`'s first launch call was the one call in that function not
  wrapped -- so `magent up` and the menu's `u` ended in a traceback (the
  reported "error towards the end") with every remaining session in the wave
  abandoned. A refused window is now logged and skipped, the rest of its batch
  and every later batch still run, and the creation verify -- which already
  knows how to respawn what is missing -- is what decides the outcome.
- **A bring-up no longer reports casualties as successes.** `psmux.bring_up`
  discarded the creation verify's answer and returned every name it had
  attempted, so `magent up` and the menu printed "Brought up N session(s)"
  for sessions the same run had logged as `never came up after respawn; left
  down`. It now returns `(created, failed)`, and both interactive paths (plus
  the `--go` launch path) print a red `x N session(s) failed to come up:
  <names>` line naming them. `up --json` is unchanged: it is a pure read that
  never brings anything up, so it has no casualty set to report -- a session
  that failed shows up in its existing `down` list.

## [3.10.9] - 2026-08-05

### Fixed

- **`magent attach` no longer waits minutes on a cosmetic status bar.**
  `magent up --json` (the host command attach runs over SSH for session
  status) refreshed every live session's F1/F2 status-line hints
  synchronously: five psmux control commands per session, run serially
  under a 3-second timeout each. On a busy host -- 41 agent sessions all
  working -- those commands time out rather than answer, so decorating
  cost ~15s per session and ~45s for the pass, all of it before a byte of
  JSON was printed. The attach client's 30s status timeout fired
  mid-pass, and its retry (120s) re-ran the whole host command from
  scratch, so an attach where every session was ALREADY up still took
  minutes and re-entered the revive path concurrently with itself.
  Evidence from a real run: 518 `status-line decoration failed ... timed
  out after 3 seconds` lines in 92 seconds of `launch.log`. Decoration
  has always been cosmetic and best-effort, so the status path now fires
  it and returns: all commands go out at once as detached processes
  (every stdio handle at `DEVNULL`, nothing waited on), the same shape
  the launch path already used for a fresh batch. A stamp file
  (`~/.magent/state/decor.stamp`, 60s TTL) keeps attach's repeated
  bring-up polls from piling up processes against a psmux server that is
  already struggling. Sessions created during a bring-up are unaffected:
  they are still decorated directly at birth.

### Added

- **F2 now says something in viewers that can't honour it.** The status
  bar advertises `F2 </> VS Code`, but F2 is handled by the Windows
  magent hotkey listener -- so in Termius, a phone SSH app, or a plain
  `ssh` from another machine the key fell through to the pane and did
  nothing, silently, while the hint still promised it. Sessions whose F2
  hint is advertised now also carry `bind -n F2 display-message` on their
  own psmux server, explaining that F2 opens VS Code only from a magent
  window on Windows. It cannot double-fire where the listener IS running:
  the low-level hook swallows F2 before the terminal ever sees it, so the
  message reaches exactly the viewers that were getting nothing. Hosts
  with no `code` on PATH (which never advertise the F2 half) now send
  `unbind-key -n F2` instead, so a stale binding can't outlive the hint.

## [3.10.8] - 2026-08-04

### Fixed

- **A session that never comes up during a bring-up storm is now detected
  and respawned.** A big attach (or `--go`) launching dozens of sessions
  at once can wedge an individual psmux server hard enough that its
  session never materializes -- and nothing noticed: the send-keys
  verifier (3.10.6) deliberately leaves unreadable panes alone, so a
  session that never EXISTED was invisible to it, and the project simply
  showed "down" in the picker until the next `magent attach` happened to
  recreate it. Bring-up now proves every session it launched answers
  `has-session` (bounded concurrent probe after a short settle), respawns
  the missing ones exactly once through the full original launch path --
  send-keys verification and decoration included -- and re-probes;
  still-missing sessions are named in an error log and left alone, so one
  stuck session can never cost the wave. The retry posture is
  deliberately the opposite of the send verifier's: re-typing into an
  unreadable pane could stomp a live agent, but re-running `new-session`
  is harmless, so here an unknown (including a probe timeout against a
  wedged server) counts as missing and gets the retry. Both bring-up
  entry points share the verify -- attach storms and `--go` launches.
  Greppable telemetry in `launch.log`: `session did not come up after
  bring-up; respawning: <names>` / `session never came up after respawn;
  left down: <names>`.

## [3.10.7] - 2026-08-03

### Fixed

- **`done` now means done -- not "the orchestrator stopped talking".** The
  `magent-state-hook` writer mapped Claude Code's `Stop` event straight to
  `done`, but `Stop` fires when the main agent's TURN ends -- an agent
  that just dispatched background subagents (or long background shell
  commands) ends its turn in seconds and goes quiet while that work
  grinds on, so sessions running multi-minute background jobs were badged
  `done` almost immediately. The Stop payload carries Claude Code's own
  pending-work ledger (`background_tasks`, verified against the live
  CLI); the hook now consults it -- a Stop with live entries writes
  `working`, and only a Stop with a drained ledger writes `done`. The
  harness re-invokes the session when background work completes, so the
  final drained Stop arrives on its own. Unknown ledger shapes count as
  still-running (premature `done` misleads; a late one self-corrects);
  Claude Code versions predating the ledger keep the old behavior. No
  hook re-wiring needed -- open sessions pick the fix up on upgrade.

## [3.10.6] - 2026-08-03

### Fixed

- **Agent commands can no longer be silently swallowed at bring-up.** A
  fresh psmux session is a bare shell and the agent command is TYPED into
  it via send-keys -- a channel with no delivery acknowledgment. Under a
  spawn storm a still-initializing PowerShell can flush pending console
  input and swallow the command outright: the pane then rests at an empty
  prompt forever while passing every liveness probe, and the revive net
  never sees it (it only sweeps sessions that existed before the
  bring-up). Bring-up now verifies delivery: after each batch's sends,
  every pane's current process is probed in one fan-out and any pane
  still at the bare shell gets the configured command re-typed --
  bounded at two retries, never injecting into a pane whose agent is
  already running (or whose state can't be read), with a warning per
  re-send and an error when a pane stays bare. Costs one 2s settle per
  batch of five on a healthy bring-up.

## [3.10.5] - 2026-08-02

### Changed

- **The status bar only advertises F2 where VS Code exists.** F1 (detach
  back to the picker) is a psmux binding magent installs on the session's
  own server, so it works for any viewer; F2 is handled by the magent
  hotkey listener, which shells out to VS Code's `code` launcher -- on a
  machine with no VS Code the hint advertised a key that would do nothing.
  The `F2 </> VS Code` half is now emitted only when `code` resolves on
  the machine decorating the session (probed once per batch); without it
  the bar reads `F1 Proj. Picker` alone. Both variants stay pure ASCII --
  the 3.10.4 invariant now pins each half on its own. tmux status lines
  are session-scoped, not per-client, so the hint reflects the session
  host's `code`; a per-viewer hint is outside the protocol.

## [3.10.4] - 2026-08-02

### Fixed

- **The status-bar hint no longer corrupts the bar.** The ☰ menu glyph
  shipped in 3.10.3 is U+2630, an East-Asian *ambiguous*-width codepoint:
  psmux counts it as one cell, Windows Terminal draws it as two, so every
  cell after it shifted right -- a stray highlighted cell inside the bar
  and, when the shift spilled the last column, a wrapped phantom row of
  black space under it. The hint is now pure ASCII
  (`F1 Proj. Picker   F2 </> VS Code`), pinned by a test that fails before
  any non-ASCII glyph can go back in.

## [3.10.3] - 2026-08-02

### Fixed

- **Frozen attach windows can no longer masquerade as "ready".** After a
  laptop sleep or a network change, the TCP connection under an attach
  window dies but the ssh client keeps running -- OpenSSH sends nothing on
  an idle session, so the zombie blocks forever. The dead-window scan
  judges liveness by "a live ssh/psmux process carries this session's
  attach command", and a zombie carries it -- so the window counted as
  live and "already open", the overview said `N/N ready` with no
  annotation, and no sweep would ever repair the frozen pane. Attach
  windows now spawn ssh with keepalives (`ServerAliveInterval=15`,
  `ServerAliveCountMax=4`): a dead connection makes the client exit at
  most ~60s later, the pane becomes an ordinary `[process exited]` corpse,
  and the existing sweep closes and reopens it. The host-side psmux
  session is untouched by the client dying -- no work is lost.
- **Sessions that can never come up now say why.** A project whose folder
  does not resolve on the host (or has no agent command, or no psmux
  binary) was reported down forever with zero explanation -- bring-up
  silently skipped it every time. The down entry now carries a `reason`
  and the session overview renders it next to the name, e.g.
  `eBay (folder not found)`. Probed-but-down sessions stay reason-less:
  ordinary down needs no explanation.

### Changed

- **The psmux status-bar hints are readable.** `F1 picker  F2 code` was
  four bare tokens with nothing marking which half is a key. Each key name
  is now a bold accent badge and each label says what the key does:
  `F1 ☰Proj. Picker   F2 </> VS Code`. No special fonts required, and the
  status bar sets its own width budget so a personal tmux config can no
  longer truncate the hint mid-label.

## [3.10.2] - 2026-08-02

### Fixed

- **`magent attach` now clears terminated terminals whose session is gone
  too.** The corpse repair shipped in 3.10.0/3.10.1 only examined windows
  whose session was UP on the host, so a dead pane left by a previous
  session -- host rebooted, session killed earlier, or a declined bring-up
  -- was never scanned and sat in the grid through every subsequent
  attach. The start-of-attach pass now sweeps EVERY local `magent:`
  window: a dead pane whose session is up is closed and reopened (as
  before); a dead pane whose session is not up is closed for good, and
  named in the pre-prompt annotation as a dead window from a previous
  session. A live window outside the current session list -- for example
  another group's windows under `-g` -- is left strictly alone: liveness,
  never list membership, decides.
- **Locally-launched psmux windows can no longer be mistaken for
  corpses.** The liveness marker matched the literal `psmux -L <session>
  attach`, but locally-launched windows exec the resolved absolute path to
  psmux.exe. Harmless while only remote up-sessions were examined; fixed
  now that the sweep judges every `magent:` window.

## [3.10.1] - 2026-08-02

### Fixed

- **A big `magent attach` no longer ends with dead panes from the SSH
  spawn storm.** Each window opens its own SSH connection (Windows OpenSSH
  has no connection sharing), and while the host is cold-starting dozens of
  agents its handshakes stretch past sshd's concurrent-handshake limit
  (`MaxStartups`), which then drops newcomers -- panes stuck on
  `Connection closed by <host> port 22` or `kex_exchange_identification:
  read: Connection reset`. Attach now verifies its own spawns after tiling
  settles: panes that died at the handshake are closed and respawned with a
  slower stagger, re-tiled, and checked once more. Anything still dead
  after two attempts is reported (its pane keeps the SSH error on screen)
  with a hint to re-run attach -- never a silent corpse, never an infinite
  loop.
- **The session overview no longer calls a session "ready" while its
  window here is dead.** The overview is host truth (the psmux session
  really is up); when the local pane is a corpse, attach now says so right
  under the table -- naming the sessions and noting they will be closed
  and reopened -- before the bring-up prompt, while you are still
  choosing.

## [3.10.0] - 2026-08-02

### Added

- **`magent down` acts on the attach host.** On an attach client there are
  no local psmux sessions, so `magent down --all` used to stop the local
  Alt+V listener and nothing else -- while attach's own goodbye line
  advertises that exact command. Now, when nothing matches locally and the
  machine has attached to a host before, the shutdown is forwarded over SSH
  to that host (a new `--host <target>` option overrides the choice
  explicitly), forwarding names / `-g` / `--all` / `--server` verbatim and
  carrying the remote exit code. Local attach windows are closed first --
  killing the remote sessions would otherwise strand one dead pane per
  window.

### Fixed

- **`magent attach` repairs dead attach windows instead of skipping them
  forever.** When an attach window's SSH connection dies, Windows Terminal
  keeps the pane open (`[process exited with code 255]`) with its
  `magent:<session>` title intact -- and attach's title-based dedupe then
  counted that corpse as open and never reopened the session. Attach now
  verifies each open window has a live attach client (an `ssh`/`psmux`
  process running that session's attach command); a dead pane is closed
  gracefully and the session's window respawned. Deliberately conservative:
  if the process scan itself fails, no window is touched.

## [3.9.1] - 2026-07-31

### Fixed

- **"Re-tile all open windows" no longer duplicates open windows or
  reopens closed ones.** Two defects, one report. First, for psmux
  projects the launch pipeline collected every window for create+attach
  before checking whether that window was already open -- and each attach
  spawns a brand-new terminal window with no dedupe of its own (psmux's
  `has-session` probe only dedupes sessions), so any re-run with windows
  open produced one duplicate per open session. The collection is now
  gated on the same window-open probe the plain-terminal path always
  used: an open window is left untouched, a closed window with a live
  session gets reattached, and a dead session is recreated. Second, menu
  option 2 and a bare `--retile-all` rode the full launch pipeline, so a
  window you deliberately closed came back. Both are now tile-only: they
  place what is open and launch nothing. `--go --retile-all` keeps the
  combined meaning -- launch whatever is missing, then tile everything.

## [3.9.0] - 2026-07-31

### Added

- **`magent status` shows the psmux sessions your agents live in -- and
  acts on them.** The status report now lists each live session with its
  foreground app (or `idle` when the agent fell back to a shell) and its
  agent state, read from the same store the session picker uses. From the
  interactive menu you can attach this terminal to any listed session or
  revive a stopped agent in place. `status --json` gains an additive
  `psmux_sessions` key; the envelope shape and 0/1/3 exit codes are
  unchanged. Probes fan out concurrently, so a large session table still
  costs about one psmux round-trip.
- **magent brands its own status bar.** Every magent psmux session now
  sets its status-left to ` magent ` (with the width budget it needs), so
  the branding is consistent per session and wins over whatever a personal
  `~/.tmux.conf` set. `magent up` refreshes it on already-running
  sessions, same as the F1/F2 hints.

### Changed

- **Pre-rename "md" leftovers renamed to magent.** The mobile upload page
  is now "magent upload" end to end -- page title, logotype, iOS install
  banner and Web Clip profile, the downloaded `.mobileconfig` filename,
  and the PWA's cache/storage keys (the service worker cleans up the old
  cache on upgrade; the install banner may reappear once on existing
  mobile clients). Internal `md_*` helper names followed. Test-tier
  gates (`MDTEST_*`), the CI `mdssh` alias, and the `MD001`-`MD005` lint
  rule IDs are deliberately unchanged.

## [3.8.0] - 2026-07-30

### Added

- **Focusing a window reclaims its geometry, continuously.** The hotkey
  listener now watches window focus: whenever a magent window gains focus
  it re-nudges it (debounced per project, never while a mouse button is
  down), so the window you're looking at always carries your machine's
  geometry even if another attached client resized behind your back.
  Extends v3.6.0's attach-time reclaim into standing protection; reaches
  running listeners automatically via the listener auto-restart.

## [3.7.0] - 2026-07-30

### Added

- **Edit a remote host's config over SSH.** `magent config edit` (defaults
  to the last attach host; or `magent config edit user@host`) fetches the
  host's config, opens it in your JSON editor, validates it on close, and
  pushes it back only if valid and changed. The host validates again,
  backs up the previous config, and writes atomically -- an editing
  mistake can never corrupt the remote config. Powered by two new
  host-side subcommands, `config cat` and `config put`; hosts too old to
  have them get a clear upgrade hint.

## [3.6.0] - 2026-07-29

### Added

- **Attach reclaims the session geometry for your machine.** psmux sizes a
  session to whatever client sent the last resize event and never
  recomputes (its `window-size` options are stored but unimplemented), so
  sessions viewed from another machine rendered clipped/squeezed until a
  manual zoom nudged the terminal. `magent attach` now nudges every window
  it handles past a cell boundary and restores its exact tiled rect,
  forcing the local client's size to win -- the manual Ctrl+/- trick,
  automated.

### Fixed

- **A stale hotkey listener is restarted instead of trusted.** The Alt+V /
  F2 listener now records its version, server URL and SSH host; attach and
  local launches restart it whenever any of those don't match (e.g. after
  a pip upgrade, or switching between local and remote use). Previously
  the single-instance guard kept the old process alive with the old code,
  leaving F2 silently dead after an upgrade.

## [3.5.0] - 2026-07-29

### Added

- **F2 reports its progress in the window's own status line.** Pressing F2
  now flashes what is happening -- "F2: opening VS Code...", "F2: 'code' not
  found on PATH", "F2: no folder known for <project>", "F2: VS Code ->
  <folder>" -- instead of failing silently into `hotkey.log`. The feedback
  rides the same status-line flash channel upload progress already uses, so
  it works identically over a remote attach.
- **Local launches start the hotkey listener too.** `magent --go` and the
  interactive menu now start the Alt+V / F2 listener (single-instance
  guarded, pointed at loopback), so the `F2 code` status-bar hint is live
  everywhere -- previously only `magent attach` started it.
- **Attach warns when the host runs an older magent.** `magent up --json`
  now reports the host's version and the attach client prints a loud
  warning naming both versions and the upgrade command when they differ --
  missing features now point at the real cause instead of failing silently.

### Fixed

- **Remotely-attached sessions get the F1/F2 status-line hints.** The
  `up --json` path that `magent attach` drives on the host never decorated
  pre-existing sessions; only fresh bring-ups got the hints.

## [3.4.0] - 2026-07-29

### Added

- **Window hotkeys are advertised, and F2 opens the project in VS Code.**
  Every magent session now shows `F1 picker  F2 code` in its psmux status
  line. F1 keeps its meaning (detach, back to the picker) and is now set by
  magent itself, so it works on machines without a personal tmux binding.
  Pressing F2 in a magent window opens that project's folder in VS Code --
  over Remote-SSH when you're attached to another machine, so the editor
  runs where you're sitting and the files stay where they live.

### Fixed

- **Re-attaching no longer duplicates windows.** `magent attach` now checks
  which projects already have an open window and only spawns the missing
  ones; existing windows are simply tiled into the grid with everything
  else.

## [3.3.0] - 2026-07-29

### Added

- **`magent up` and `magent attach` revive dead agents.** A session whose
  agent was Ctrl-C'ed (or whose launch keystrokes never landed) still counts
  as "up", so it used to come back as a window parked at a bare shell.
  Both commands now spot a pane resting at a shell prompt and re-type the
  agent's command into it -- for Claude that is `claude --continue`, so the
  conversation picks up right where it was killed. `up --json` stays a pure
  read unless the new `--revive` flag is passed, and attaching to a host on
  an older magent falls back cleanly.

### Fixed

- **Duplicate config entries no longer spawn twin windows.** Two entries
  pointing at the same project produced two identically-titled windows, the
  second of which could never be tiled. One session id now maps to one
  session, first entry wins.
- **Session statuses are read from the right pane.** The picker's
  working-directory probe answered for the *caller's* pane when magent was
  itself run from inside a psmux session, which could mislabel every
  session's status column.

### Changed

- **`magent sessions` paints in about a third of the time.** With 40 live
  sessions the first paint dropped from ~4.8s to a projected ~1.5s: the
  per-session working-directory probes are gone (config already knows each
  session's directory, since magent created it there), and the liveness
  sweep now launches every probe at once instead of sixteen at a time.

## [3.2.2] - 2026-07-28

### Changed

- **The attach flow sheds its remaining serial waits.** Windows spawn on a
  0.25-second stagger instead of 0.4 (the real limit is the host's SSH
  connection throttle, and this stays well under it); the upload-server
  check rides under the tiling poll instead of adding its own round-trip at
  the end; the post-bring-up poll stops the moment every expected session is
  up instead of paying ~10 seconds to prove a stable count it already has;
  and each bring-up wave on the host waits on its shells under one shared
  10-second deadline instead of 10 seconds per session. A 40-window warm
  attach lands around 12-14 seconds end to end.

## [3.2.1] - 2026-07-28

### Fixed

- **Attached windows align the moment they appear.** Tiling used to sleep a
  fixed budget scaled to the window count (40 windows meant a hard 40-second
  wait) before taking its first look at the screen -- so an attach whose
  sessions already existed sat on fully-open, untiled windows for the whole
  budget. That budget is now a deadline for latecomers only: placement polls
  from the first second, moves each window as soon as it shows up, and
  finishes immediately once everything is placed.

### Changed

- **The CLI boots faster.** The package version is now resolved lazily, so
  every command -- including `--help` and the interactive menu -- skips the
  package-metadata machinery (roughly 75ms of a ~450ms boot) unless it
  actually prints a version.

## [3.2.0] - 2026-07-28

### Added

- **`magent attach` remembers your last host.** A no-argument attach now
  defaults its host prompt to the last target that successfully answered a
  status query (persisted at `~/.magent/last-attach-host`) -- press Enter to
  reuse it. The config-derived guess remains the fallback, and a host is only
  remembered after it answers, so typos and dead hosts never become the
  default.

## [3.1.5] - 2026-07-25

### Fixed

- **Big attaches stay reliable under load.** Sessions now come up in waves of
  five (instead of cold-starting every agent at once, which starved the host),
  and each pane's shell gets a beat to be ready before the agent command is
  typed, so no session is left sitting at a bare prompt.
- **The session picker survives an overloaded host.** The liveness scan is
  concurrent with a retry (it was 40 serial probes that silently dropped live
  sessions), a direct `magent sessions <name>` resolves from config without
  the scan, and a failed attach is reported and retried instead of silently
  bouncing back to the menu.
- **Remote attach windows connect in about a second.** Each window now runs a
  direct psmux attach (with the picker as fallback) instead of booting the
  whole magent CLI first -- a 40-window attach was taking minutes on that
  alone. Tiling also honors the attaching machine's configured grid (it was
  hardcoded 2x1) and scales its settle budget with window count, so
  late-spawning windows get placed instead of being left behind.

## [3.1.4] - 2026-07-25

### Fixed

- **`magent attach` no longer gives up on a long bring-up.** Cold-starting
  many agents at once is a several-minute storm on the host; attach previously
  abandoned it after 300 seconds and opened windows from one snapshot of a
  still-growing session list, so most windows missed their session. The
  bring-up budget is now 15 minutes and the requery polls until the host's
  session count stops growing.

## [3.1.3] - 2026-07-25

### Fixed

- **Sessions brought up over SSH started without their agent.** On the host
  side of `magent attach`, sshd kills the remote command's process tree the
  moment `magent up` returns -- which silently killed the fire-and-forget
  `send-keys` processes that type each agent command into its new psmux
  session. Every session came up as a bare shell, so the attached windows
  showed an empty prompt (or fell back to the session picker) instead of the
  agent. The keystroke senders are now awaited, guaranteeing the agent command
  lands before the CLI exits.

## [3.1.2] - 2026-07-25

### Fixed

- **`magent hooks install` wired hook commands that never ran on Windows.**
  Claude Code executes hook commands through a POSIX shell, which consumed the
  backslashes in the installed path -- so the state hook silently failed on
  every lifecycle event and session states stayed stale despite a "wired"
  `hooks status`. Paths are now written in forward-slash form, and re-running
  `magent hooks install` after upgrading repairs entries wired by 3.1.0/3.1.1
  in place (foreign hooks untouched).
- **`magent attach` now says why the project-status read failed.** SSH
  timeouts, ssh/auth errors, and magent-missing-on-host previously collapsed
  into one generic "Could not read project status" line. The status query also
  retries once with a 120-second timeout when the host is slow to answer --
  a just-booted machine cold-starts far slower than the old hard 30-second
  budget allowed.

## [3.1.1] - 2026-07-25

### Fixed

- The interactive-menu ASCII banner (and the README demo) still rendered the
  project's pre-rename wordmark; it now spells **magent**.

## [3.1.0] - 2026-07-24

### Added

- **`magent hooks install`** wires the new bundled `magent-state-hook` writer
  into Claude Code's lifecycle hooks (idempotent; existing hooks are preserved)
  and prints the Codex `notify` recipe — closing the gap where no writer ever
  fed the session-state store, so the session picker, `magent watch`, and the
  attention daemon showed missing or stale `done` / `needs input` states.
  `magent hooks status` shows what is wired and how fresh the store is.
- The session picker now shows a live **`still going... <minutes>`** label
  while a turn is in flight; the hook refreshes the record on every tool call,
  so the label tracks real activity rather than just the turn's start.

## [3.0.0] - 2026-07-24

### Fixed

- `--version`, the menu banner, and `magent docs` reported a stale hardcoded
  version; the version now derives from package metadata.

### Removed

- **Pre-rename config-directory fallback dropped.** magent now reads config only
  from `~/.magent`; the read-only fallback to the old pre-rename config directory
  is gone. This is **breaking** for any install still pointing at that old
  location: move the config into `~/.magent` (or pass `--config`) before upgrading.
- **Deprecated tiling placement alias dropped.** `magent-name` is now the only
  accepted placement mode; the old pre-rename spelling is no longer recognized.
  This is **breaking** for any config or producer still using it — switch it to
  `magent-name`.
- **`sentry` compat-alias extra dropped.** `sentry-sdk` is a base dependency, so
  `pip install "magent-multi-ai-agents-manager[sentry]"` no longer resolves.
  Install the package normally; error reporting stays env-gated via
  `MAGENT_SENTRY_DSN`.

## [2.0.0] - 2026-07-24

### Added

- **`settings.windowTitlePrefix`** (default `true`) — set `false` to drop the
  `magent:` prefix and use bare project-name window titles. Launch-path tiling
  falls back to exact-title matching so windows still place; the attention
  daemon's title badges, the Alt+V hotkey, and `magent-name` title matching
  depend on the prefix and quietly no-op while it is off.

### Changed

- **Project renamed from multideck to magent.** The PyPI distribution is now
  `magent-multi-ai-agents-manager` (`pip install magent-multi-ai-agents-manager`),
  the CLI command and import package are both `magent`, and the project homepage
  is <https://magent.now>. The GitHub repository moved to
  `DevinoSolutions/magent-multi-ai-agents-manager`.
- **Environment variable prefix is now `MAGENT_*`** (for example, the Sentry DSN
  is read from `MAGENT_SENTRY_DSN`).
- **User config/data directory is now `~/.magent`** (config, logs, agent state,
  `.env` file, lockfile).
- **Window-title prefix is now `magent:`** in the title grammar.
- **Tiling placement mode is now `magent-name`.**

## [1.0.0] - 2026-07-12

Initial public release. (1.0.0 shipped under the project's original name, now
deprecated.) magent opens every project in its own terminal, launches its AI
agent, and auto-tiles every window across every monitor — one command, every
tool, every screen.

### Added

- **Launch & tile pipeline** — `magent` (interactive menu), `magent --go`
  (skip the menu), `magent -g <group>` (launch one group), and
  `magent --retile-all` open each configured project in its own terminal, start
  its agent, and tile every window into a per-screen columns×rows grid with true
  physical-pixel placement and per-monitor DPI awareness on Windows, macOS, and
  Linux.
- **Zero-config bootstrap** — first run scans your Claude, Codex, and VS Code
  history to generate a starter config; `magent --init [--base-dir <folder>]`
  regenerates it from recent sessions or a folder of git repositories.
- **Session resume for Claude Code and Codex** — deeply integrated CLI agents
  resume the most recent session per window (`claude --continue`, `codex`), and each
  additional window resumes the next-most-recent session. Cursor Agent, VS Code,
  Cursor, and arbitrary custom tools are also supported.
- **Per-window tool & command overrides** — a project's `windows` list opens the
  same project in several windows, each with optional per-window `tool`/`command`
  overrides; the legacy `int` and `["name", …]` window forms still parse and are
  normalized on migration.
- **psmux persistent sessions + SSH attach (Windows)** — with `settings.psmux`,
  each project runs in a named, detached psmux session you can reattach from
  anywhere. `magent up` ensures a session per project, `magent sessions`
  lists and attaches them, `magent attach <host>` brings a host's sessions up
  over SSH and tiles them locally, and `magent termius` emits an SSH config
  entry that opens the session picker.
- **Attention stack** — `magent attention -d` runs a daemon that badges window
  titles with each agent's state, flashes the taskbar on needs-input/error, and can
  push toast/ntfy notifications (`settings.attention`); `magent watch` shows a
  live, most-urgent-first table where a digit key focuses that window. Agent state
  is fed by Claude Code hooks and Codex notify.
- **Mobile image upload over Tailscale** — `magent serve` runs a small HTTP
  upload server bound only to loopback and your Tailscale IP (never the LAN
  wildcard; `--host` is the escape hatch), `magent mobile` prints a phone URL and
  QR code for a home-screen web app, and the Alt+V hotkey (Windows) uploads the
  clipboard image into the focused session. There is deliberately no auth token —
  the bind set is the access control.
- **Diagnostics, status & lifecycle** — `magent doctor [--json]` diagnoses the
  environment (config, env vars, agent tools on PATH, terminal, monitors, writable
  dirs, Tailscale, upload port), `magent status [--json]` reports session and
  daemon health with actionable exit codes (0 healthy, 1 config error, 3 degraded),
  and `magent down [--all] [--server]` stops sessions and, optionally, the upload
  server.
- **Config schema v3 + migration** — typed, versioned JSON config with an
  interactive editor, `magent config` (14 subcommands, including `migrate`), and
  `magent docs` (generated schema reference). `magent config migrate`
  normalizes legacy window forms, stamps the current schema version, and persists
  deterministically derived project colors; loading a config never rewrites it.
- **Packaging** — installs as the `magent` console script with a minimal core
  (`click`, `pydantic-settings`) and optional extras for Windows toast
  notifications (`toast`) and QR rendering (`qr`). Sentry error reporting is
  env-gated via `MAGENT_SENTRY_DSN`.

[3.25.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.24.2...v3.25.0
[3.24.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.24.1...v3.24.2
[3.24.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.24.0...v3.24.1
[3.24.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.23.0...v3.24.0
[3.23.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.22.3...v3.23.0
[3.22.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.22.2...v3.22.3
[3.22.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.22.1...v3.22.2
[3.22.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.22.0...v3.22.1
[3.22.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.6...v3.22.0
[3.21.6]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.5...v3.21.6
[3.21.5]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.4...v3.21.5
[3.21.4]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.3...v3.21.4
[3.21.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.2...v3.21.3
[3.21.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.1...v3.21.2
[3.21.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.21.0...v3.21.1
[3.21.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.20.0...v3.21.0
[3.20.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.4...v3.20.0
[3.20.0rc2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.20.0rc1...v3.20.0rc2
[3.20.0rc1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.2...v3.20.0rc1
[3.19.4]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.3...v3.19.4
[3.19.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.2...v3.19.3
[3.19.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.1...v3.19.2
[3.19.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.19.0...v3.19.1
[3.19.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.18.1...v3.19.0
[3.18.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.18.0...v3.18.1
[3.18.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.17.0...v3.18.0
[3.17.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.16.0...v3.17.0
[3.16.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.15.1...v3.16.0
[3.15.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.15.0...v3.15.1
[3.15.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.14.0...v3.15.0
[3.14.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.13.1...v3.14.0
[3.13.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.13.0...v3.13.1
[3.13.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.12.3...v3.13.0
[3.12.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.12.2...v3.12.3
[3.12.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.12.1...v3.12.2
[3.12.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.12.0...v3.12.1
[3.12.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.11.1...v3.12.0
[3.11.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.11.0...v3.11.1
[3.11.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.10...v3.11.0
[3.10.10]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.9...v3.10.10
[3.10.9]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.8...v3.10.9
[3.10.8]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.7...v3.10.8
[3.10.7]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.6...v3.10.7
[3.10.6]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.5...v3.10.6
[3.10.5]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.4...v3.10.5
[3.10.4]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.3...v3.10.4
[3.10.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.2...v3.10.3
[3.10.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.1...v3.10.2
[3.10.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.10.0...v3.10.1
[3.10.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.9.1...v3.10.0
[3.9.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.9.0...v3.9.1
[3.9.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.8.0...v3.9.0
[3.8.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.7.0...v3.8.0
[3.7.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.6.0...v3.7.0
[3.6.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.5.0...v3.6.0
[3.5.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.4.0...v3.5.0
[3.4.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.3.0...v3.4.0
[3.3.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.2.2...v3.3.0
[3.2.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.2.1...v3.2.2
[3.2.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.2.0...v3.2.1
[3.2.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.5...v3.2.0
[3.1.5]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.4...v3.1.5
[3.1.4]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.3...v3.1.4
[3.1.3]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.2...v3.1.3
[3.1.2]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.1...v3.1.2
[3.1.1]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.1.0...v3.1.1
[3.1.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v2.0.0...v3.0.0
[2.0.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/DevinoSolutions/magent-multi-ai-agents-manager/releases/tag/v1.0.0
