"""A running worker is visible to the updater: one liveness file, three tests.

The file a dispatched worker writes for the length of its run lives next to the
update lock under ``.git/``. The update admission gate refuses while it names a
live pid; a file whose pid is gone is stale (a killed run cannot clean up) and
is dropped by the read, so it can never block an update forever.
"""

from __future__ import annotations

import json
import os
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
