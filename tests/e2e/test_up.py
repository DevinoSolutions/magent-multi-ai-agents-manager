import json
import os
import subprocess
import sys

import pytest

from magent.sessions.claude import encode_claude_project_path

pytestmark = pytest.mark.e2e


@pytest.fixture
def home(tmp_path):
    """A redirected home for every magent child this module spawns."""
    h = tmp_path / "home"
    h.mkdir()
    return h


def _write_cfg(tmp_path, projects, settings=None):
    cfg = tmp_path / "magent.config.json"
    data = {"projects": projects}
    if settings:
        data["settings"] = settings
    cfg.write_text(json.dumps(data))
    return cfg


def _child_env(home):
    env = dict(os.environ)
    # `up` can start a detached upload server, which supervises an Alt+V
    # listener into existence -- and that listener installs a SYSTEM-WIDE
    # keyboard hook, which no HOME redirect can contain.
    env["MAGENT_HOTKEY_SUPERVISOR"] = "0"
    # ...and `attention -d` now supervises `magent serve` the same way, so a
    # test daemon would otherwise start a REAL upload server on this machine.
    env["MAGENT_UPLOAD_SUPERVISOR"] = "0"
    env["MAGENT_ATTENTION_SUPERVISOR"] = "0"
    # ...and the psmux priority sweep reaches processes by IMAGE NAME, which
    # no HOME redirect contains: a test-spawned serve/daemon must never
    # re-prioritise the developer's real psmux fleet.
    env["MAGENT_PSMUX_BOOST"] = "0"
    env["MAGENT_NODE_SYNC"] = "0"
    env["MAGENT_IDLE_REAP"] = "0"
    # ...and the relay link, whose reach is the internet.
    env["MAGENT_LINK"] = "0"
    env["MAGENT_EVENTS"] = "0"
    env["MAGENT_LINK_URL"] = "http://127.0.0.1:9"
    env["MAGENT_WT_ICONS"] = "0"
    # ...and the Session-0 hand-off must never fire from a test: a runner
    # (or an ssh-driven leg) is legitimately non-interactive, and the
    # default policy would create a REAL scheduled task on somebody's
    # desktop. "allow" is today's behaviour, everywhere.
    env["MAGENT_SESSION0_POLICY"] = "allow"
    # Redirect the child's home so every ~/.magent artifact it writes -- and the
    # ~/.claude session store it probes -- is a fixture. USERPROFILE (plus the
    # HOMEDRIVE/HOMEPATH fallback) is what Path.home() actually reads on
    # Windows; HOME alone would leave the child pointed at the real home.
    home.mkdir(parents=True, exist_ok=True)
    home_s = str(home)
    drive, tail = os.path.splitdrive(home_s)
    env["HOME"] = home_s
    env["USERPROFILE"] = home_s
    env["HOMEDRIVE"] = drive
    env["HOMEPATH"] = tail or "\\"
    return env


def _run(cfg, *args, home):
    """Drive a real `magent` child. `home` is MANDATORY, and deliberately has
    no default: `down` stops sessions, stops the upload server, kills the Alt+V
    listener and forwards the shutdown over ssh to whatever host is recorded in
    ``~/.magent/last-attach-host``. A run of this helper that inherited the
    developer's home did all four -- and hung 124s on the ssh forward -- because
    `home` used to default to None and TestStatusDown never passed one."""
    return subprocess.run(
        [sys.executable, "-m", "magent", "--config", str(cfg), *args],
        capture_output=True,
        text=True,
        env=_child_env(home),
    )


class TestUpJson:
    def test_lists_eligible_only(self, tmp_path, home):
        for name in ("api", "web", "docs"):
            (tmp_path / name).mkdir()
        cfg = _write_cfg(
            tmp_path,
            [
                {"path": str(tmp_path / "api"), "tool": "claude"},
                {"path": str(tmp_path / "web"), "tool": "codex"},
                {"path": str(tmp_path / "docs"), "tool": "vscode"},  # IDE -> excluded
                {
                    "path": str(tmp_path / "api"),
                    "tool": "claude",
                    "host": "u@box",
                },  # remote -> excluded
            ],
            settings={"uploadPort": 9091},
        )
        r = _run(cfg, "up", "--json", home=home)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout.strip().splitlines()[-1])
        # P3-04: ok-envelope; P3-03: snake_case keys (upload_server/upload_port).
        assert data["ok"] is True
        assert "upload_server" in data
        assert data["upload_port"] == 9091
        assert sorted(p["name"] for p in data["projects"]) == ["api", "web"]
        assert data["up"] == []
        assert sorted(d["name"] for d in data["down"]) == ["api", "web"]
        # P3-01: every eligible entry carries both name (display) and session.
        assert all("session" in p for p in data["projects"])
        # eligible entries carry the launch command used to create the session.
        # These tmp project dirs have no stored claude conversation, so the
        # command comes back fresh-start (--continue dropped); both branches of
        # that decision are pinned in TestUpJsonFreshStart below.
        api = next(p for p in data["projects"] if p["name"] == "api")
        assert api["cmd"] == "claude"

    def test_name_display_vs_session_split(self, tmp_path, home):
        # P3-01: a dotted title surfaces as `name` verbatim but `session`
        # (the psmux socket id) is sanitized -- so a consumer can correlate by
        # display name across up/status while the wire keeps the safe id.
        (tmp_path / "svc").mkdir()
        cfg = _write_cfg(
            tmp_path,
            [{"path": str(tmp_path / "svc"), "tool": "claude", "title": "my.api"}],
        )
        r = _run(cfg, "up", "--json", home=home)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout.strip().splitlines()[-1])
        proj = data["projects"][0]
        assert proj["name"] == "my.api"
        assert proj["session"] == "my-api"
        assert data["down"][0]["name"] == "my.api"
        assert data["down"][0]["session"] == "my-api"

    def test_an_emoji_name_is_still_json_on_a_legacy_code_page_pipe(
        self, tmp_path, home
    ):
        # stdout escapes what it cannot encode, and Python's escape for a
        # character past U+FFFF is \U0001f600 -- not a JSON escape. Today's
        # --json emitters keep json.dumps's ensure_ascii default, so the
        # output is ASCII and never reaches the escape; one that passed
        # ensure_ascii=False would fail this parse (or, unescaped, crash).
        # PYTHONIOENCODING forces the Windows pipe's code page on every OS.
        # The folder does not exist, so no multiplexer is ever asked.
        cfg = _write_cfg(
            tmp_path, [{"path": str(tmp_path / "\U0001f600"), "tool": "claude"}]
        )
        r = subprocess.run(
            [sys.executable, "-m", "magent", "--config", str(cfg), "up", "--json"],
            capture_output=True,
            env={**_child_env(home), "PYTHONIOENCODING": "cp1252"},
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert [p["name"] for p in data["projects"]] == ["\U0001f600"]

    def test_bad_config_errors_as_json(self, tmp_path, home):
        cfg = tmp_path / "bad.json"
        cfg.write_text("not json{")
        r = _run(cfg, "up", "--json", home=home)
        assert r.returncode != 0
        assert "error" in r.stdout.lower()

    def test_group_filter(self, tmp_path, home):
        for name in ("a", "b", "c"):
            (tmp_path / name).mkdir()
        cfg = _write_cfg(
            tmp_path,
            [
                {"path": str(tmp_path / "a"), "tool": "claude", "group": "X"},
                {"path": str(tmp_path / "b"), "tool": "claude", "group": "Y"},
                {"path": str(tmp_path / "c"), "tool": "claude", "group": "X"},
            ],
        )
        r = _run(cfg, "up", "--json", "-g", "X", home=home)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout.strip().splitlines()[-1])
        assert sorted(p["name"] for p in data["projects"]) == ["a", "c"]
        assert all(p["group"] == "X" for p in data["projects"])


class TestAttachHelp:
    def test_attach_registered(self):
        r = subprocess.run(
            [sys.executable, "-m", "magent", "attach", "--help"],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0
        assert "--no-mux" in r.stdout


class TestServeEnsure:
    def test_ensure_flag_registered(self):
        r = subprocess.run(
            [sys.executable, "-m", "magent", "serve", "--help"],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0
        assert "--ensure" in r.stdout

    def test_ensure_returns_immediately_when_already_listening(self, home):
        import socket

        # Hold a port so the ensure probe finds it listening and spawns nothing.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            # Must NOT block on a foreground server -- a short timeout proves it.
            # The redirected env matters even though the probe short-circuits:
            # the day `--ensure` stops short-circuiting, an un-redirected child
            # is a REAL detached server plus a system-wide keyboard hook on the
            # machine running the suite.
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "magent",
                    "serve",
                    "-p",
                    str(port),
                    "--ensure",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                env=_child_env(home),
            )
            assert r.returncode == 0, r.stderr
            assert "ensured" in r.stdout.lower()
        finally:
            srv.close()


class TestUpJsonFreshStart:
    """`projects[].cmd` is the command bring_up creates sessions with AND the
    one the attach client spawns no-mux SSH windows with -- and it is computed
    on the machine that will run it. A project directory with no stored
    conversation must not get `claude --continue` there: claude exits with "no
    conversation found", leaving a dead shell that revive re-kills forever.

    Real CLI, real config, real (redirected) session store on both sides of
    the decision."""

    def _api_cmd(self, tmp_path, home):
        project = tmp_path / "api"
        project.mkdir(exist_ok=True)
        cfg = _write_cfg(tmp_path, [{"path": str(project), "tool": "claude"}])
        r = _run(cfg, "up", "--json", home=home)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout.strip().splitlines()[-1])
        return next(p for p in data["projects"] if p["name"] == "api")["cmd"]

    def test_a_brand_new_project_directory_starts_fresh(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        assert self._api_cmd(tmp_path, home) == "claude"

    def test_a_directory_with_a_conversation_still_continues_it(self, tmp_path):
        home = tmp_path / "home"
        encoded = encode_claude_project_path(str(tmp_path / "api"))
        sess_dir = home / ".claude" / "projects" / encoded
        sess_dir.mkdir(parents=True)
        (sess_dir / "11111111-2222-3333-4444-555555555555.jsonl").write_text(
            '{"type":"message"}\n', encoding="utf-8"
        )
        assert self._api_cmd(tmp_path, home) == "claude --continue"


class TestStatusDown:
    def test_status_runs(self, tmp_path, home):
        (tmp_path / "api").mkdir()
        cfg = _write_cfg(tmp_path, [{"path": str(tmp_path / "api"), "tool": "claude"}])
        r = _run(cfg, "status", home=home)
        assert r.returncode == 0, r.stderr
        assert "Status" in r.stdout
        assert "running" in r.stdout

    def test_down_all_no_sessions(self, tmp_path, home):
        (tmp_path / "api").mkdir()
        cfg = _write_cfg(tmp_path, [{"path": str(tmp_path / "api"), "tool": "claude"}])
        r = _run(cfg, "down", "--all", home=home)
        assert r.returncode == 0, r.stderr
        # nothing was running, so nothing to stop -- but it must exit cleanly
        assert "session" in r.stdout.lower() or "server" in r.stdout.lower()

    def test_down_named_no_session(self, tmp_path, home):
        (tmp_path / "api").mkdir()
        cfg = _write_cfg(tmp_path, [{"path": str(tmp_path / "api"), "tool": "claude"}])
        r = _run(cfg, "down", "nonexistent", home=home)
        assert r.returncode == 0, r.stderr
