"""A worker run fences UPDATES, never DISPATCH.

Measured: a kanban worker publishes the shared ``.hermes-update-in-progress`` marker at
launch and holds it for the life of the run (pid 232740, 1h52m), so the dispatcher read its
own worker as "an install update" and deferred every ready card. Three guarantees:

1. a marker held by a worker run does NOT defer dispatch;
2. a marker held by a real update DOES defer dispatch (fence not weakened);
3. reclaim + ``enforce_max_runtime`` run BEFORE the fence, so a fence cannot also disable
   the cap that stops a runaway run (30-minute cap became 112 minutes).
"""

from __future__ import annotations

import os
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import update_lock


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


@pytest.fixture
def checkout_probe(monkeypatch):
    monkeypatch.setattr(update_lock, "checkout_lock_held", lambda install_root=None: False)


@pytest.fixture
def live_marker(kanban_home):
    path = update_lock.update_marker_path()
    path.write_bytes(
        f"{os.getpid()}\n{int(time.time())}\n{update_lock._identity_line()}\n".encode())
    assert update_lock.read_live_update() is not None
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _ready_cards(conn, n=3):
    return [kb.create_task(conn, title=f"card {i}", assignee="alice") for i in range(n)]


def _spawn_recorder():
    calls = []

    def spawn(task, workspace_path, board=None):
        calls.append(task.id)
        return os.getpid()

    return calls, spawn


def test_the_classifier_names_a_worker_run_and_not_an_update():
    assert kbd._cmdline_is_kanban_worker(
        ["C:/x/venv/Scripts/python.exe", "-m", "hermes_cli.kanban_worker_client"])
    assert not kbd._cmdline_is_kanban_worker(["hermes", "update"])
    assert not kbd._cmdline_is_kanban_worker(["python", "-m", "hermes_cli.main", "gateway", "run"])
    assert not kbd._cmdline_is_kanban_worker([])


def test_a_worker_held_marker_does_not_fence_dispatch(
    conn, all_assignees_spawnable, checkout_probe, live_marker, monkeypatch,
):
    """The regression: a live marker owned by a worker run still spawns ready cards."""
    monkeypatch.setattr(kbd, "_pid_is_kanban_worker_process", lambda pid: pid == os.getpid())
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert live_marker.exists(), "the marker must still be live: the frozen-tick shape"
    assert sorted(calls) == sorted(ids), "a worker run must never fence dispatch"
    assert result.deferred_update_lock == []


def test_a_real_update_marker_still_fences_dispatch(
    conn, all_assignees_spawnable, checkout_probe, live_marker,
):
    """The other direction: the same live marker, owned by a non-worker, still defers."""
    assert kbd._pid_is_kanban_worker_process(os.getpid()) is False
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert calls == [], "no worker may be spawned into a real update window"
    assert {task_id for task_id, _r in result.deferred_update_lock} == set(ids)


def test_cap_enforcement_runs_before_the_update_fence(
    conn, all_assignees_spawnable, checkout_probe, live_marker, monkeypatch,
):
    """A fenced tick still reaps an over-cap run.

    Fails on the old order, where dispatch_once returned at the deferral and
    ``enforce_max_runtime`` never ran.
    """
    from gateway.status import get_process_start_time

    monkeypatch.setattr(kbd, "_kill_fn", lambda signal_fn=None: None)  # never signal pytest
    tid = kb.create_task(conn, title="runaway", assignee="alice", max_runtime_seconds=1)
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, os.getpid())
    old = int(time.time()) - 3600
    with kbc.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET worker_started_at = ?, started_at = ?, claim_expires = ? WHERE id = ?",
            (get_process_start_time(os.getpid()), old, old, tid))
        conn.execute(
            "UPDATE task_runs SET started_at = ? WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
            (old, tid))
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert len(result.deferred_update_lock) >= len(ids), "a real update must still fence spawning"
    assert calls == []
    assert tid in result.timed_out, "the cap was not enforced because the tick was fenced"
    assert kb.get_task(conn, tid).status != "running"


def test_a_worker_held_marker_does_not_fence_dispatch_while_the_checkout_is_held(
    conn, all_assignees_spawnable, live_marker, monkeypatch,
):
    """The exact live shape: the worker holds the marker AND the checkout lock.

    Measured on pid 232740 - a running worker holds the checkout, so
    ``checkout_lock_held()`` answers True for the whole run. If the worker exemption only
    applied when the checkout probed free, the queue would still freeze in production.
    """
    monkeypatch.setattr(update_lock, "checkout_lock_held", lambda install_root=None: True)
    monkeypatch.setattr(kbd, "_pid_is_kanban_worker_process", lambda pid: pid == os.getpid())
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert sorted(calls) == sorted(ids), "a worker's own checkout hold must not fence dispatch"
    assert result.deferred_update_lock == []
