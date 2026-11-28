"""The update lock fences DISPATCH; a worker's run-length protection is its own marker.

Round 1 tried to teach dispatch to recognise a worker's pid (``_cmdline_is_kanban_worker``,
``_pid_is_kanban_worker_process``, ``_board_knows_worker_pid``). The reviewer rejected it:
a worker's launch-time bootstrap runs an install tail in its OWN process under its OWN
marker (``venv_sync.prepare_launch``, lines 494-518, reached from ``hermes_bootstrap``
589-608), so "a worker pid holds it" is also the shape of a real tree mutation. WHOSE
process holds the marker is not judgeable; the design fix is to stop asking.

These tests pin the reverted contract:

1. no classifier survives in the dispatcher (and a marker naming this very process — the
   exact shape a worker's bootstrap publishes — still defers);
2. a real update marker still defers, spawning nothing;
3. reclaim + ``enforce_max_runtime`` still run BEFORE the fence (round 1's accepted half).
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
    """The exact bytes a worker's bootstrap publishes for ITS OWN pid."""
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


def test_no_worker_classifier_survives_in_the_dispatcher():
    """The rejected classifier is DELETED, not merely left uncalled.

    A dead classifier gets re-wired by the next person; the design says the question is
    unanswerable, so no predicate may remain to answer it.
    """
    for name in ("_cmdline_is_kanban_worker", "_pid_is_kanban_worker_process",
                 "_board_knows_worker_pid"):
        assert not hasattr(kbd, name), f"{name} must be deleted, not left dead"


def test_a_marker_naming_this_worker_still_defers_dispatch(
    conn, all_assignees_spawnable, checkout_probe, live_marker, monkeypatch,
):
    """A live marker owned by a worker-shaped pid still fences spawning.

    Fails on f1c53b7bf87: the classifier exempted this pid and all three cards spawned.
    Passes here: the marker defers, whichever process wrote it -- a bootstrap install tail
    in a worker's own process is exactly what must hold dispatch back.
    """
    # On the rejected build this made the classifier say "a run, not an update".
    monkeypatch.setattr(kbd, "_pid_is_kanban_worker_process", lambda pid: True, raising=False)
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert live_marker.exists(), "the marker is still live: the fence must hold"
    assert calls == [], "a live update marker must fence spawning, whoever owns it"
    assert {task_id for task_id, _r in result.deferred_update_lock} == set(ids)


def test_a_real_update_marker_still_fences_dispatch(
    conn, all_assignees_spawnable, checkout_probe, live_marker,
):
    """The other direction: an unrelated live marker defers, nothing spawns."""
    assert kbd._update_lock_deferral()[0] == os.getpid()
    ids = _ready_cards(conn, 3)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert calls == [], "no worker may be spawned into a real update window"
    assert {task_id for task_id, _r in result.deferred_update_lock} == set(ids)


def test_the_checkout_hold_alone_still_fences_dispatch(
    conn, all_assignees_spawnable, monkeypatch,
):
    """No marker, but the checkout kernel lock is held: a dead updater's tree still runs."""
    monkeypatch.setattr(update_lock, "read_live_update", lambda *a, **k: None)
    monkeypatch.setattr(update_lock, "checkout_lock_held", lambda install_root=None: True)
    ids = _ready_cards(conn, 2)
    calls, spawn = _spawn_recorder()

    result = kbd.dispatch_once(conn, spawn_fn=spawn)

    assert calls == []
    assert {task_id for task_id, _r in result.deferred_update_lock} == set(ids)
    assert all("processes still hold the checkout" in reason
               for _task_id, reason in result.deferred_update_lock)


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
