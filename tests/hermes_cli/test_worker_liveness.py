"""A running worker is visible to the updater: one liveness file, three tests.

The file a dispatched worker writes for the length of its run lives next to the
update lock under ``.git/``. The update admission gate refuses while it names a
live pid; a file whose pid is gone is stale (a killed run cannot clean up) and
is dropped by the read, so it can never block an update forever.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import types
from pathlib import Path

import pytest

from hermes_cli import worker_liveness
from hermes_cli.update_contract import evaluate_update_admission


def _checkout(tmp_path: Path, monkeypatch) -> Path:
    """A tmp tree with a ``.git`` dir, and liveness resolved inside it."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        worker_liveness, "liveness_dir", lambda install_root=None: tmp_path / ".git"
    )
    return tmp_path


def test_a_live_worker_run_refuses_the_update_and_names_its_pid(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.start(install_root=root, task_id="t_abc123", run_id=7)
    assert path is not None and path.exists()

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "a live worker run must refuse the update"
    assert str(os.getpid()) in refusal.message, refusal.message
    assert "t_abc123" in refusal.message, refusal.message


def test_a_stale_liveness_file_never_blocks_the_update(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    path = worker_liveness.liveness_path(dead.pid, install_root=root)
    path.write_text(
        json.dumps({"pid": dead.pid, "task": "t_gone", "run_id": 3, "started": 0.0}),
        encoding="utf-8",
    )

    assert evaluate_update_admission(root) is None
    assert not path.exists(), "a dead pid's file is stale and must be dropped"


def test_a_run_that_raises_still_removes_the_liveness_file(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_boom")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "9")
    trailer = types.ModuleType("hermes_cli.quiet_single_query")
    trailer.KANBAN_WORKER_EXIT_TRAILER = "KANBAN_WORKER_EXIT="
    monkeypatch.setitem(sys.modules, "hermes_cli.quiet_single_query", trailer)
    # The client's first import; its real bootstrap probes the live tree for an
    # interrupted pull, which the home-io guard rightly refuses inside a test.
    monkeypatch.setitem(sys.modules, "hermes_bootstrap", types.ModuleType("hermes_bootstrap"))
    from hermes_cli import kanban_worker_client

    seen: list[str] = []

    def _raise_mid_run():
        seen.extend(p.name for p in (root / ".git").glob("hermes-worker-live-*"))
        raise RuntimeError("worker died mid-run")

    monkeypatch.setattr(kanban_worker_client, "_submit", _raise_mid_run)

    with pytest.raises(RuntimeError):
        kanban_worker_client.main()

    assert seen, "the run holds a liveness file while it is live"
    assert list((root / ".git").glob("hermes-worker-live-*")) == []


def test_a_live_pid_with_a_wrong_creation_time_is_stale(tmp_path, monkeypatch):
    """A reused pid is not this run: the pid is live, the incarnation is not."""
    root = _checkout(tmp_path, monkeypatch)
    from hermes_cli.update_lock import process_create_time

    owned = process_create_time(os.getpid())
    assert owned is not None, "this process must have a creation time to contradict"
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({
            "schema": 2, "pid": os.getpid(), "task": "t_reused", "run_id": 1,
            "started": 0.0, "create_time": owned - 3600.0,
        }),
        encoding="utf-8",
    )

    assert evaluate_update_admission(root) is None, (
        "a live pid whose creation time does not match must not refuse the update"
    )
    assert not path.exists(), "a mismatched incarnation is stale and must be dropped"


def test_a_file_without_a_creation_time_is_stale(tmp_path, monkeypatch):
    """Identity cannot be judged from a pid alone, so an unjudgeable file does not fence."""
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({"pid": os.getpid(), "task": "t_old_schema", "started": 0.0}),
        encoding="utf-8",
    )

    assert evaluate_update_admission(root) is None
    assert not path.exists()


def test_an_uncheckable_gate_refuses_the_update_and_says_why(tmp_path, monkeypatch):
    """A gate that opens when it breaks is not a gate."""
    root = _checkout(tmp_path, monkeypatch)

    def _boom(install_root=None):
        raise RuntimeError("liveness store unreadable")

    monkeypatch.setattr(worker_liveness, "read_live", _boom)

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "a liveness check that raises must refuse the update"
    assert "liveness check failed" in refusal.message, refusal.message
    assert "liveness store unreadable" in refusal.message, refusal.message


def test_liveness_is_published_before_the_launch_releases_its_marker(tmp_path, monkeypatch):
    """No moment may exist where the worker is live and nothing says so.

    ``prepare_launch`` releases the marker in its tail and the child only publishes liveness
    in ``main()``; the bootstrap publishes first, so the file is already there at release.
    """
    root = _checkout(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_gap")
    from hermes_cli.update_lock import UpdateLock

    at_release: list[list] = []
    real_release = UpdateLock.release

    def _probe_release(self):
        at_release.append(worker_liveness.read_live(root))
        return real_release(self)

    monkeypatch.setattr(UpdateLock, "release", _probe_release)
    lock = UpdateLock(install_root=root, checkout_first=False)
    assert lock.acquire(), "the marker is free in a fresh tmp tree"

    # Exactly what hermes_bootstrap._publish_worker_liveness does before prepare_launch.
    assert worker_liveness.publish_before_launch(root) is not None
    lock.release()

    assert at_release, "the release path must have run"
    assert at_release[0] and at_release[0][0]["pid"] == os.getpid(), (
        "at the instant the marker is released a liveness file must already name this live worker"
    )


def test_the_bootstrap_publishes_before_it_calls_prepare_launch():
    """The one-line call site, pinned: publishing after prepare_launch reopens the window."""
    source = (pathlib.Path(__file__).resolve().parents[2] / "hermes_bootstrap.py").read_text(
        encoding="utf-8"
    )
    publish = source.index("_publish_worker_liveness(_root)")
    launch = source.index("prepare_launch(_root, sys.argv[1:])")
    assert publish < launch, "the liveness file must exist before prepare_launch can release the marker"
