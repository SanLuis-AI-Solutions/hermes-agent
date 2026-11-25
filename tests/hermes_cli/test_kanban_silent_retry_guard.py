"""A worker with two silent failures must not be dispatched identically a third time."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _failed_runs(conn, task_id: str, outcomes=("timed_out", "timed_out")) -> None:
    now = int(time.time())
    for index, outcome in enumerate(outcomes):
        started = now - (10 - index)
        cur = conn.execute(
            "INSERT INTO task_runs (task_id, status, outcome, started_at, ended_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, outcome, outcome, started, started + 1),
        )
        conn.execute("UPDATE tasks SET consecutive_failures=? WHERE id=?", (index + 1, task_id))
    conn.commit()


def _dispatch(conn, monkeypatch, spawn_calls):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda _name: True)
    return kbd.dispatch_once(
        conn, spawn_fn=lambda *_args, **_kwargs: (spawn_calls.append(True) or 12345),
        max_spawn=1, reconcile_orphans=False,
    )


@pytest.mark.parametrize(
    "card_id, run_count",
    [("t_fde95611", 6), ("t_9f2487ef", 5), ("t_f271ebfa", 5)],
)
def test_silent_repeat_shapes_refuse_the_third_attempt(kanban_home, monkeypatch, card_id, run_count):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title=f"repeat shape {card_id}", assignee="worker")
        _failed_runs(conn, tid, outcomes=("timed_out",) * run_count)
        calls = []
        _dispatch(conn, monkeypatch, calls)
        assert calls == []
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        event = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
        ).fetchone()
        assert event["kind"] == "blocked"
        assert kb._json_dict(event["payload"])["reason"] == "retry_without_new_state"


def test_new_comment_after_second_failure_allows_third_attempt(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="commented timeout card", assignee="worker")
        _failed_runs(conn, tid)
        kb.add_comment(conn, tid, "human", "Use a smaller batch next attempt")
        calls = []
        _dispatch(conn, monkeypatch, calls)
        assert calls == [True]
        assert kb.get_task(conn, tid).status == "running"


def test_explicit_human_unblock_allows_dispatch(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="human unblocked", assignee="worker")
        _failed_runs(conn, tid)
        kb.block_task(conn, tid, kind="needs_input", reason="operator hold")
        assert kb.unblock_task(conn, tid)
        calls = []
        _dispatch(conn, monkeypatch, calls)
        assert calls == [True]


def test_spawn_failure_does_not_trigger_silent_retry_guard(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="spawn failed", assignee="worker")
        _failed_runs(conn, tid, outcomes=("timed_out", "spawn_failed"))
        calls = []
        _dispatch(conn, monkeypatch, calls)
        assert calls == [True]
