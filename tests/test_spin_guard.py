"""Tests for scripts/spin-guard.py - the report-only spin guard.

The guard lives outside the repo (sibling of scripts/silent-worker-watchdog.py under the hermes
home), so it is loaded by path. Each test re-executes the module because its thresholds are read
from the environment at import time.

The decisive test is test_varied_actions_of_the_same_length_stay_silent: a monitor that fires on
ordinary varied work is worse than no monitor.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

GUARD_PATH = Path(os.environ.get("SPIN_GUARD_PATH") or
                  Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "scripts" / "spin-guard.py")

BOARD_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, session_id TEXT, current_run_id INT);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, profile TEXT, status TEXT,
                        started_at INT, ended_at INT, last_heartbeat_at INT, worker_started_at TEXT,
                        max_runtime_seconds INT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id INT,
                          kind TEXT, payload TEXT, created_at INT);
"""
STATE_SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL, ended_at REAL, end_reason TEXT,
                       message_count INT, tool_call_count INT, last_activity_at REAL,
                       last_activity_description TEXT);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
                       content TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL);
"""


def load_guard(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("SPIN_GUARD_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("SPIN_GUARD_PROFILES_DIR", str(tmp_path / "profiles"))
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    name = "spin_guard_under_test"
    spec = importlib.util.spec_from_file_location(name, GUARD_PATH)
    assert spec and spec.loader, f"guard not found at {GUARD_PATH}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def build_board(tmp_path, actions, progress=(), run_id=7, profile="tester",
                task_id="t_card", status="running", session_id="local-test-session"):
    """A throwaway board + profile session store shaped like the real ones."""
    profile_dir = tmp_path / "profiles" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    now = int(time.time())

    board = tmp_path / "kanban.db"
    con = sqlite3.connect(board)
    con.executescript(BOARD_SCHEMA)
    con.execute("INSERT INTO tasks VALUES (?,?,?,?,?)", (task_id, "A card under test", "running", "", run_id))
    con.execute("INSERT INTO task_runs VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, task_id, profile, status, now - 300, None, now - 5,
                 f"|{now - 300}000", 1500))
    con.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?,?,?,?,?)",
                (task_id, run_id, "owner_admitted", json.dumps({"session_id": session_id}), now - 299))
    for kind, payload in progress:
        con.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?,?,?,?,?)",
                    (task_id, run_id, kind, json.dumps(payload), now - 30))
    con.commit()
    con.close()

    scon = sqlite3.connect(profile_dir / "state.db")
    scon.executescript(STATE_SCHEMA)
    scon.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)",
                 (session_id, now - 300, None, None, len(actions), len(actions), now - 10, "tool"))
    for i, (tool, args) in enumerate(actions):
        calls = json.dumps([{"call_id": f"c{i}", "function": {"name": tool, "arguments": json.dumps(args)}}])
        scon.execute("INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp) "
                     "VALUES (?,?,?,?,?,?)", (session_id, "assistant", None, calls, None, now - 200 + i))
        scon.execute("INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp) "
                     "VALUES (?,?,?,?,?,?)", (session_id, "tool", "ok", None, tool, now - 199 + i))
    scon.commit()
    scon.close()
    return board


def run_cli(mod, monkeypatch, board, *args):
    monkeypatch.setattr(sys, "argv", ["spin-guard.py", "--db", str(board), *args])
    return mod.main()


def test_repeated_action_fires_once_naming_run_and_count(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=6)
    board = build_board(tmp_path, [("terminal", {"command": "pytest tests/x.py"})] * 6)

    assert run_cli(mod, monkeypatch, board, "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["spinning"]) == 1
    hit = out["spinning"][0]
    assert hit["run_id"] == 7
    assert hit["repeat"] == 6
    assert hit["tool"] == "terminal"
    assert out["alerting"] == [7]

    assert run_cli(mod, monkeypatch, board, "--json") == 0
    again = json.loads(capsys.readouterr().out)
    assert again["spinning"] and again["alerting"] == []


def test_below_threshold_stays_silent(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=6)
    board = build_board(tmp_path, [("terminal", {"command": "ls"})] * 5)
    assert run_cli(mod, monkeypatch, board, "--json") == 0
    assert json.loads(capsys.readouterr().out)["spinning"] == []


def test_varied_actions_of_the_same_length_stay_silent(monkeypatch, tmp_path, capsys):
    """The test that decides whether the guard is usable at all."""
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=4)
    varied = [("read_file", {"path": f"C:/repo/file_{i}.py"}) for i in range(12)]
    varied += [("terminal", {"command": f"git log -{i}"}) for i in range(1, 4)]
    board = build_board(tmp_path, varied)

    assert run_cli(mod, monkeypatch, board) == 0
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "state.json").exists()


def test_a_repeat_followed_by_other_work_is_not_spinning(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=6)
    acts = [("read_file", {"path": "C:/repo/a.py"})] * 9 + [("write_file", {"path": "C:/repo/a.py"})]
    board = build_board(tmp_path, acts)
    assert run_cli(mod, monkeypatch, board, "--json") == 0
    assert json.loads(capsys.readouterr().out)["spinning"] == []


def test_a_real_checkpoint_suppresses_the_alert(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=6)
    board = build_board(tmp_path, [("terminal", {"command": "poll"})] * 8,
                        progress=[("run_checkpoint", {"reason": "content", "content": "wrote the file"})])
    assert run_cli(mod, monkeypatch, board, "--json") == 0
    assert json.loads(capsys.readouterr().out)["spinning"] == []


def test_a_timer_checkpoint_is_liveness_not_progress(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path, SPIN_GUARD_REPEAT_N=6)
    board = build_board(tmp_path, [("terminal", {"command": "poll"})] * 8,
                        progress=[("run_checkpoint", {"reason": "timer", "seq": 2})])
    assert run_cli(mod, monkeypatch, board, "--json") == 0
    assert len(json.loads(capsys.readouterr().out)["spinning"]) == 1


def test_quiet_tick_prints_nothing_writes_nothing_exits_zero(monkeypatch, tmp_path, capsys):
    mod = load_guard(monkeypatch, tmp_path)
    board = build_board(tmp_path, [("read_file", {"path": f"C:/r/{i}.py"}) for i in range(3)],
                        status="completed")
    assert run_cli(mod, monkeypatch, board) == 0
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "state.json").exists()


def test_normal_tick_makes_no_network_call_and_reads_no_credentials(monkeypatch, tmp_path, capsys):
    """Zero cost, proved by blocking the network and auditing every env var the tick reads."""
    mod = load_guard(monkeypatch, tmp_path)
    board = build_board(tmp_path, [("read_file", {"path": f"C:/r/{i}.py"}) for i in range(3)])

    import socket
    import urllib.request

    def no_socket(*a, **k):
        raise AssertionError("spin-guard opened a socket on a normal tick")

    def no_urlopen(*a, **k):
        raise AssertionError("spin-guard made an HTTP request on a normal tick")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(urllib.request, "urlopen", no_urlopen)

    read = []
    real_env = os.environ

    class SpyEnv:
        def get(self, key, default=None):
            read.append(key)
            return real_env.get(key, default)

        def __getitem__(self, key):
            read.append(key)
            return real_env[key]

        def __getattr__(self, name):
            return getattr(real_env, name)

    monkeypatch.setattr(os, "environ", SpyEnv())
    try:
        assert run_cli(mod, monkeypatch, board, "--json") == 0
    finally:
        monkeypatch.undo()
    json.loads(capsys.readouterr().out)

    sensitive = [k for k in read
                 if not k.startswith("SPIN_GUARD_")
                 and any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "API", "PASSWORD"))]
    assert sensitive == []
