"""magent-state-hook tests -- the in-repo lifecycle writer (closes F-NC-001's
"no live writer" gap): Claude Code event mapping, the PostToolUse refresh
throttle, the idle-nag Notification filter, the ``background_tasks`` guard on
Stop, Codex notify, and the never-fail-the-turn contract of ``main``.
"""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys

import pytest

from magent import agent_state, json_depth, state_hook


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_state, "STATE_DIR", tmp_path)
    monkeypatch.setattr(agent_state, "_swept_this_process", False)
    monkeypatch.setattr(agent_state, "_warned_files", set())


def _claude_event(event: str, cwd: str = "/projects/foo", **extra: object) -> dict:
    return {"hook_event_name": event, "cwd": cwd, "session_id": "sid-1", **extra}


def _task(kind: str = "subagent", status: object = "running", **extra: object) -> dict:
    """One ``background_tasks`` entry shaped like the real Claude Code payload."""
    task: dict[str, object] = {
        "id": "a10ca6de",
        "type": kind,
        "description": "run lighthouse CI",
        **extra,
    }
    if status is not None:
        task["status"] = status
    return task


def _stored_state(cwd: str = "/projects/foo") -> str | None:
    rec = agent_state.state_for(cwd)
    state = rec.get("state") if rec else None
    return state if isinstance(state, str) else None


class TestClaudeMapping:
    @pytest.mark.parametrize(
        ("event", "expected"),
        [
            ("UserPromptSubmit", agent_state.WORKING),
            ("Stop", agent_state.DONE),
            ("SessionStart", agent_state.IDLE),
        ],
    )
    def test_event_writes_state(self, event, expected):
        state_hook.handle_claude(_claude_event(event))
        assert _stored_state() == expected

    def test_notification_blocker_writes_needs_input(self):
        state_hook.handle_claude(
            _claude_event(
                "Notification", message="Claude needs your permission to use Bash"
            )
        )
        assert _stored_state() == agent_state.NEEDS_INPUT

    def test_notification_idle_nag_is_ignored(self):
        """The ~60s "waiting for your input" nag fires after a turn ends --
        mapping it would repaint a finished (done) session red."""
        state_hook.handle_claude(_claude_event("Stop"))
        state_hook.handle_claude(
            _claude_event("Notification", message="Claude is waiting for your input")
        )
        assert _stored_state() == agent_state.DONE

    def test_session_end_clears(self):
        state_hook.handle_claude(_claude_event("Stop"))
        state_hook.handle_claude(_claude_event("SessionEnd"))
        assert agent_state.state_for("/projects/foo") is None

    def test_unknown_event_and_missing_cwd_are_noops(self):
        state_hook.handle_claude(_claude_event("SubagentStop"))
        state_hook.handle_claude({"hook_event_name": "Stop", "cwd": ""})
        state_hook.handle_claude({"hook_event_name": "Stop"})
        assert agent_state.all_states() == []

    def test_session_id_recorded(self):
        state_hook.handle_claude(_claude_event("Stop"))
        rec = agent_state.state_for("/projects/foo")
        assert rec is not None and rec["session_id"] == "sid-1"


class TestStopBackgroundTasks:
    """``Stop`` means "the main agent's turn ended", not "the work finished".

    A turn that has just spawned background subagents / background shells ends
    immediately, so an unconditional done would paint a session green while
    lighthouse-CI subagents grind on for minutes. The harness's own pending-work
    ledger (``background_tasks``) is the arbiter: any still-running entry keeps
    the record working; the final Stop with a drained ledger writes done.
    """

    @pytest.mark.parametrize("kind", ["subagent", "shell"])
    def test_running_task_keeps_working(self, kind):
        state_hook.handle_claude(
            _claude_event("Stop", background_tasks=[_task(kind=kind)])
        )
        assert _stored_state() == agent_state.WORKING

    @pytest.mark.parametrize(
        "tasks",
        [
            pytest.param([], id="empty-list"),
            pytest.param([_task(status="completed")], id="completed-only"),
            pytest.param(
                [_task(status="completed"), _task(status="failed")], id="all-settled"
            ),
        ],
    )
    def test_drained_ledger_writes_done(self, tasks):
        state_hook.handle_claude(_claude_event("Stop", background_tasks=tasks))
        assert _stored_state() == agent_state.DONE

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("running", id="string"),
            pytest.param(3, id="int"),
            pytest.param({"id": "x", "status": "running"}, id="bare-dict"),
            pytest.param(None, id="null"),
        ],
    )
    def test_non_list_field_writes_done(self, value):
        """Old Claude Code versions have no ledger at all -- a non-list value
        must not be read as pending work."""
        state_hook.handle_claude(_claude_event("Stop", background_tasks=value))
        assert _stored_state() == agent_state.DONE

    def test_absent_field_writes_done(self):
        state_hook.handle_claude(_claude_event("Stop"))
        assert _stored_state() == agent_state.DONE

    def test_non_dict_entry_does_not_mask_a_running_one(self):
        state_hook.handle_claude(
            _claude_event("Stop", background_tasks=["junk", None, _task()])
        )
        assert _stored_state() == agent_state.WORKING

    @pytest.mark.parametrize(
        "status",
        [pytest.param(None, id="missing"), pytest.param(7, id="non-string")],
    )
    def test_unknown_status_shape_counts_as_running(self, status):
        """Unknown shapes fail toward "still running" -- a premature done is the
        expensive error; a late done self-corrects on the next Stop."""
        state_hook.handle_claude(
            _claude_event("Stop", background_tasks=[_task(status=status)])
        )
        assert _stored_state() == agent_state.WORKING

    def test_session_id_propagated_on_suppressed_done(self):
        state_hook.handle_claude(_claude_event("Stop", background_tasks=[_task()]))
        rec = agent_state.state_for("/projects/foo")
        assert rec is not None
        assert rec["state"] == agent_state.WORKING
        assert rec["session_id"] == "sid-1"


class TestPostToolUseThrottle:
    def test_first_post_tool_use_writes_working(self):
        state_hook.handle_claude(_claude_event("PostToolUse"))
        assert _stored_state() == agent_state.WORKING

    def test_fresh_working_record_is_not_rewritten(self, monkeypatch):
        state_hook.handle_claude(_claude_event("UserPromptSubmit"))
        first = agent_state.state_for("/projects/foo")
        assert first is not None
        state_hook.handle_claude(_claude_event("PostToolUse"))
        again = agent_state.state_for("/projects/foo")
        assert again is not None and again["ts"] == first["ts"]

    def test_stale_working_record_is_refreshed(self, monkeypatch):
        state_hook.handle_claude(_claude_event("UserPromptSubmit"))
        rec = agent_state.state_for("/projects/foo")
        assert rec is not None
        aged = dict(rec)
        ts = rec["ts"]
        assert isinstance(ts, float)
        aged["ts"] = ts - (state_hook.REFRESH_S + 1)
        agent_state._path_for("/projects/foo").write_text(
            json.dumps(aged), encoding="utf-8"
        )
        state_hook.handle_claude(_claude_event("PostToolUse"))
        refreshed = agent_state.state_for("/projects/foo")
        assert refreshed is not None
        new_ts = refreshed["ts"]
        assert isinstance(new_ts, float) and new_ts > aged["ts"]

    def test_needs_input_flips_back_to_working(self):
        """After a permission approval no dedicated event fires -- the next
        PostToolUse is the signal the turn resumed."""
        state_hook.handle_claude(
            _claude_event("Notification", message="Claude needs your permission")
        )
        state_hook.handle_claude(_claude_event("PostToolUse"))
        assert _stored_state() == agent_state.WORKING


class TestCodex:
    def test_turn_complete_writes_done(self):
        state_hook.handle_codex(
            json.dumps(
                {
                    "type": "agent-turn-complete",
                    "cwd": "/projects/foo",
                    "turn-id": "t-1",
                }
            )
        )
        rec = agent_state.state_for("/projects/foo")
        assert rec is not None
        assert rec["state"] == agent_state.DONE
        assert rec["session_id"] == "t-1"

    def test_missing_cwd_falls_back_to_process_cwd(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        state_hook.handle_codex(json.dumps({"type": "agent-turn-complete"}))
        assert agent_state.state_for(str(tmp_path)) is not None

    def test_other_types_and_bad_json_are_noops(self):
        state_hook.handle_codex(json.dumps({"type": "something-else"}))
        state_hook.handle_codex("not json {")
        state_hook.handle_codex(json.dumps(["a", "list"]))
        assert agent_state.all_states() == []


class TestStateHookNeverWritesParked:
    def test_the_event_table_never_maps_to_parked(self):
        assert agent_state.PARKED not in state_hook._CLAUDE_EVENT_STATES.values()

    def test_no_claude_event_produces_parked(self):
        from magent.cli import hooks_cmd

        # Every event install wires AND every event the table knows, so a new
        # table entry is driven here without anyone editing this list.
        events = sorted(set(hooks_cmd._EVENTS) | set(state_hook._CLAUDE_EVENT_STATES))
        for event in events:
            state_hook.handle_claude(_claude_event(event))
            rec = agent_state.state_for("/projects/foo")
            assert rec is None or rec["state"] != agent_state.PARKED, event

    def test_codex_notify_never_produces_parked(self):
        state_hook.handle_codex(
            json.dumps(
                {"type": "agent-turn-complete", "cwd": "/projects/foo", "turn-id": "t1"}
            )
        )
        rec = agent_state.state_for("/projects/foo")
        assert rec is not None and rec["state"] != "parked"


class TestMain:
    def test_claude_source_reads_stdin(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_claude_event("Stop"))))
        assert state_hook.main(["--source", "claude"]) == 0
        assert _stored_state() == agent_state.DONE

    def test_codex_source_reads_argv(self):
        payload = json.dumps({"type": "agent-turn-complete", "cwd": "/projects/foo"})
        assert state_hook.main(["--source", "codex", payload]) == 0
        assert _stored_state() == agent_state.DONE

    def test_garbage_stdin_still_exits_zero(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("garbage"))
        assert state_hook.main([]) == 0

    def test_writer_exception_still_exits_zero(self, monkeypatch):
        def _boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(agent_state, "write_state", _boom)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_claude_event("Stop"))))
        assert state_hook.main([]) == 0


class TestModuleForm:
    """``python -m magent.state_hook`` must RUN the hook, not merely import it.

    The module form is how a settings.json gets wired when the console script
    can't be trusted to exist -- a pip rollback deleted a real machine's
    ``magent-state-hook.exe``, so its hooks were rewired to ``py -3.14 -m
    magent.state_hook --source claude``. Without an entry block that command
    imports the module and exits 0 having written nothing: every hook
    "succeeds" and the store silently goes stale. Only a real interpreter can
    see that -- ``main()`` called in-process never exercises the entry block.
    """

    def test_module_form_writes_a_record(self, tmp_path, monkeypatch):
        # The child computes its own STATE_DIR from Path.home() at import, so
        # the whole HOME family points it at tmp, plus the isolation pins every
        # explicit child env= carries.
        home = tmp_path / "home"
        home.mkdir()
        drive, tail = os.path.splitdrive(str(home))
        child_env = {
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HOMEDRIVE": drive,
            "HOMEPATH": tail or os.sep,
            "MAGENT_HOTKEY_SUPERVISOR": "0",
            "MAGENT_UPLOAD_SUPERVISOR": "0",
            "MAGENT_ATTENTION_SUPERVISOR": "0",
            "MAGENT_PSMUX_BOOST": "0",
            "MAGENT_NODE_SYNC": "0",
            "MAGENT_IDLE_REAP": "0",
            "MAGENT_WT_ICONS": "0",
            "MAGENT_SESSION0_POLICY": "allow",
        }
        cwd = str(tmp_path / "proj")
        payload = _claude_event(
            "UserPromptSubmit",
            cwd=cwd,
            transcript_path=str(tmp_path / "sid-1.jsonl"),
            permission_mode="default",
            prompt="fix the failing build",
        )

        result = subprocess.run(
            [sys.executable, "-m", "magent.state_hook", "--source", "claude"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=60,
            env=child_env,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        monkeypatch.setattr(agent_state, "STATE_DIR", home / ".magent" / "state")
        rec = agent_state.state_for(cwd)
        assert rec is not None, "module form exited 0 but wrote no record"
        assert rec["state"] == agent_state.WORKING
        assert rec["session_id"] == "sid-1"


def _hook_env(home):
    drive, tail = os.path.splitdrive(str(home))
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "HOMEDRIVE": drive,
        "HOMEPATH": tail or os.sep,
    }
    env.pop("PSMUX_SESSION", None)
    return env


class TestColdStart:
    """Every module file a hook opens can stall on a busy Windows PC, and a
    hook starts on every prompt and tool call: 36 of them put concurrent hooks
    past Claude Code's 10 s timeout (2026-12-21)."""

    # What the write path must never load: each is a file (hashlib: also the
    # OpenSSL DLL) the interpreter has not already read by itself.
    HEAVY = frozenset(
        {
            "__future__",
            "contextlib",
            "hashlib",
            "json",
            "magent.json_depth",
            "pathlib",
            "re",
            "typing",
        }
    )

    @pytest.mark.parametrize(
        "event", ["UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"]
    )
    def test_an_event_loads_no_heavy_module(self, event, tmp_path):
        code = (
            "import sys; before = set(sys.modules); from magent import state_hook; "
            "state_hook.main(['--source', 'claude']); "
            "state_hook.main(['--source', 'claude']); "
            "print(sorted(set(sys.modules) - before))"
        )
        # Twice, so PostToolUse also reads a record back; stdin is empty the
        # second time, which must stay a quiet no-op.
        home = tmp_path / "home"
        home.mkdir()
        store = home / ".magent" / "state"
        store.mkdir(parents=True)
        key = agent_state._key("/projects/foo")
        (store / f"{key}.json").write_text(
            json.dumps({"state": "working", "ts": 1.5, "cwd": "/projects/foo"}),
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(_claude_event(event)),
            capture_output=True,
            text=True,
            timeout=60,
            env=_hook_env(home),
        )
        assert result.returncode == 0, result.stderr
        loaded = set(ast.literal_eval(result.stdout))
        assert not loaded & self.HEAVY
        assert not (home / ".magent" / "logs").exists(), "the hook logged a failure"


class TestCheapJson:
    """The hook's own JSON reader and writer answer exactly as json does."""

    @pytest.mark.parametrize(
        "text",
        [
            "{}",
            ' \n{"a": [1, 2.5, -3e2, true, false, null, "\\u00e9\\n"]}\r\n',
            '{"cwd": "C:\\\\Users\\\\x", "n": {"m": [[]]}}',
            "[]",
        ],
    )
    def test_reads_what_json_reads(self, text):
        assert agent_state.loads(text) == json.loads(text)

    @pytest.mark.parametrize("text", ["", "garbage", "{} x", '{"a": }', '"\n"'])
    def test_refuses_what_json_refuses(self, text):
        with pytest.raises(json.JSONDecodeError):
            agent_state.loads(text)

    @pytest.mark.parametrize(
        "payload",
        [
            {"state": "done", "ts": 1766371200.123456, "session_id": None},
            {"cwd": 'c:/caf\u00e9/"q"/\U0001f600\t'},
            {"ts": float("inf"), "n": 3, "b": True},
        ],
    )
    def test_writes_what_json_writes(self, payload):
        assert agent_state._dumps(payload) == json.dumps(payload)

    def test_the_bracket_shortcut_is_json_depths_bound(self):
        assert json_depth.MAX_JSON_DEPTH == agent_state._MAX_CHEAP_BRACKETS
        assert not agent_state._too_deep("[" * 64 + "]" * 64)
        assert agent_state._too_deep("[" * 65 + "]" * 65)
        assert not agent_state._too_deep("[]" * 65)


class TestSharedFolder:
    """Several sessions in one folder write the same record at once."""

    def test_concurrent_hooks_all_record_and_leave_nothing_behind(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "magent.state_hook", "--source", "claude"],
                stdin=subprocess.PIPE,
                env={**_hook_env(home), "PSMUX_SESSION": f"chat-{i}"},
            )
            for i in range(8)
        ]
        for i, proc in enumerate(procs):
            event = _claude_event("UserPromptSubmit", session_id=f"sid-{i}")
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(event).encode())
            proc.stdin.close()
        assert [proc.wait(60) for proc in procs] == [0] * 8

        state = home / ".magent" / "state"
        assert len(list((state / "sessions").glob("*.json"))) == 8
        assert len(list(state.glob("*.json"))) == 1
        assert list(state.rglob("*.tmp")) == []
        assert not (home / ".magent" / "logs").exists(), "a hook lost its update"

    def test_a_held_record_is_retried(self, monkeypatch):
        real, calls = os.replace, []

        def _held_twice(src, dst):
            calls.append(dst)
            if len(calls) <= 2:
                raise PermissionError(13, "held")
            real(src, dst)

        monkeypatch.setattr(agent_state.os, "replace", _held_twice)
        monkeypatch.setattr(agent_state, "_REPLACE_SLEEP_S", 0)
        state_hook.handle_claude(_claude_event("Stop"))
        assert len(calls) == 3
        assert _stored_state() == agent_state.DONE

    def test_a_record_held_for_good_leaves_no_temp_file(self, monkeypatch):
        def _held(src, dst):
            raise PermissionError(13, "held")

        monkeypatch.setattr(agent_state.os, "replace", _held)
        monkeypatch.setattr(agent_state, "_REPLACE_SLEEP_S", 0)
        with pytest.raises(PermissionError):
            agent_state.write_state("/projects/foo", agent_state.DONE)
        assert list(agent_state.STATE_DIR.rglob("*.tmp")) == []


class TestTrouble:
    """Trouble never reaches the agent, and never vanishes either."""

    @pytest.fixture
    def log(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        return tmp_path / ".magent" / "logs" / "state-hook.log"

    def test_a_failure_is_logged_without_the_payload(self, log, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("{secret prompt"))
        assert state_hook.main(["--source", "claude"]) == 0
        text = log.read_text(encoding="utf-8")
        assert "JSONDecodeError" in text
        assert "secret" not in text

    def test_the_log_is_bounded(self, log):
        log.parent.mkdir(parents=True)
        log.write_bytes(b"x" * (state_hook._LOG_MAX_BYTES + 1))
        state_hook._log_failure("boom")
        assert log.stat().st_size < 200
        assert log.with_name("state-hook.log.1").exists()

    def test_utf8_the_ansi_code_page_refuses_is_read(self, monkeypatch):
        cwd = "/projects/caf\u00e9 \u201cx\u201d"
        body = json.dumps(_claude_event("Stop", cwd=cwd), ensure_ascii=False)
        pipe = io.TextIOWrapper(io.BytesIO(body.encode("utf-8")), encoding="cp1252")
        monkeypatch.setattr("sys.stdin", pipe)
        assert state_hook.main(["--source", "claude"]) == 0
        assert _stored_state(cwd) == agent_state.DONE

    def test_the_hook_process_skips_interpreter_shutdown(self, tmp_path):
        # The deadline thread is still alive when the work is done. On Python
        # 3.10, an interpreter shutting down around it can crash the process
        # (0xC0000005 on Windows), so the hook must end without shutting down.
        home = tmp_path / "home"
        home.mkdir()
        code = (
            "import atexit; atexit.register(print, 'shut down', flush=True); "
            "from magent import state_hook; state_hook.main()"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(_claude_event("Stop")),
            capture_output=True,
            text=True,
            timeout=60,
            env=_hook_env(home),
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert list((home / ".magent" / "state").glob("*.json"))

    def test_no_thread_for_the_deadline_still_records(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        code = (
            "import _thread\n"
            "def _refuse(*_a): raise RuntimeError('cannot start new thread')\n"
            "_thread.start_new_thread = _refuse\n"
            "from magent import state_hook; state_hook.main()"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(_claude_event("Stop")),
            capture_output=True,
            text=True,
            timeout=60,
            env=_hook_env(home),
        )
        assert result.returncode == 0, result.stderr
        assert list((home / ".magent" / "state").glob("*.json"))
        log = home / ".magent" / "logs" / "state-hook.log"
        assert "cannot start new thread" in log.read_text(encoding="utf-8")

    def test_a_stuck_hook_gives_up_with_status_zero(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        # stdin is never closed, so reading the payload never returns.
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from magent import state_hook as h; h.DEADLINE_S = 0.2; h.main()",
            ],
            stdin=subprocess.PIPE,
            env=_hook_env(home),
        )
        try:
            assert proc.wait(60) == 0
        finally:
            proc.kill()
            proc.communicate()
        log = home / ".magent" / "logs" / "state-hook.log"
        assert "gave up after 0.2s" in log.read_text(encoding="utf-8")
