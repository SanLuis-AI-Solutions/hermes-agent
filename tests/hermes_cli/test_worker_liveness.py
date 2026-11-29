"""A running worker is visible to the updater: one liveness file, three tests.

The file a dispatched worker writes for the length of its run lives next to the
update lock under ``.git/``. The update admission gate refuses while it names a
live pid; a file whose pid is gone is stale (a killed run cannot clean up) and
is dropped by the read, so it can never block an update forever.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import subprocess
import sys
import time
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


def test_a_file_without_a_creation_time_is_unproven_not_stale(tmp_path, monkeypatch):
    """A schema-1 record carries no proof, so it keeps its file and refuses.

    It used to be treated as stale and unlinked, which dropped a live process out of the set —
    the same collapse fixed for the schema-2 and unreadable cases.
    """
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({"pid": os.getpid(), "task": "t_old_schema", "started": 0.0}),
        encoding="utf-8",
    )

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "no proof is not the same fact as proof against"
    assert path.exists(), "the record is the only evidence the process had a run at all"
    assert "could not be verified" in refusal.message, refusal.message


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


def test_an_unprovable_identity_refuses_the_update_and_keeps_the_file(tmp_path, monkeypatch):
    """Alive but unreadable is not dead: keep the record and refuse, never unlink.

    Windows denies ``PROCESS_QUERY_LIMITED_INFORMATION`` for elevated and other-user pids, so
    ``_create_time`` returns None for a process the aliveness probe counts as live. Dropping
    the record there turned the gate into a hole: the worker kept running, unseen.
    """
    root = _checkout(tmp_path, monkeypatch)
    from hermes_cli.update_lock import process_create_time

    owned = process_create_time(os.getpid())
    assert owned is not None, "this process must have a creation time to record"
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({
            "schema": 2, "pid": os.getpid(), "task": "t_unprovable", "run_id": 5,
            "started": 0.0, "create_time": owned,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_liveness, "_create_time", lambda pid: None)

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "an unprovable live worker must still refuse the update"
    assert "identity could not be verified" in refusal.message, refusal.message
    assert str(os.getpid()) in refusal.message, refusal.message
    assert path.exists(), "the record is the only evidence of that run; it must survive"


def test_a_schema2_record_published_without_a_creation_time_still_refuses(tmp_path, monkeypatch):
    """``start()`` writes ``create_time: None`` when its probe fails — that is unproven, not stale."""
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({
            "schema": 2, "pid": os.getpid(), "task": "t_probe_failed", "run_id": 6,
            "started": 0.0, "create_time": None,
        }),
        encoding="utf-8",
    )

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "a schema-2 record with no identity is unproven, not stale"
    assert "identity could not be verified" in refusal.message, refusal.message
    assert path.exists(), "a live run must never become invisible because its probe failed"


def test_an_unprovable_record_is_never_dropped_on_age_alone(tmp_path, monkeypatch, caplog):
    """Age cannot settle identity.

    A record is written once at run start, caps are optional and configured caps run to four
    hours, so an old record can still belong to a live run. Dropping it on age reopens the
    hole this module exists to close, just later. Past the bound it keeps refusing and tells
    the operator how to clear it by hand.
    """
    root = _checkout(tmp_path, monkeypatch)
    from hermes_cli.update_lock import process_create_time

    owned = process_create_time(os.getpid())
    assert owned is not None
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text(
        json.dumps({
            "schema": 2, "pid": os.getpid(), "task": "t_ancient", "run_id": 7,
            "started": 0.0, "create_time": owned,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_liveness, "_create_time", lambda pid: None)

    five_hours = time.time() - 5 * 60 * 60
    os.utime(path, (five_hours, five_hours))
    assert evaluate_update_admission(root) is not None, (
        "five hours is inside the bound: an unprovable record must still refuse"
    )
    assert path.exists(), "a refused unprovable record keeps its file"

    seven_hours = time.time() - 7 * 60 * 60
    os.utime(path, (seven_hours, seven_hours))
    with caplog.at_level("WARNING", logger=worker_liveness.logger.name):
        refusal = evaluate_update_admission(root)
    assert refusal is not None, (
        "age alone must never admit an update under a process that is still alive"
    )
    assert path.exists(), "the record is only cleared by a human, never by the updater"
    assert str(path) in refusal.message, (
        "past the bound the refusal must name the record to delete"
    )
    assert any(str(os.getpid()) in record.getMessage() for record in caplog.records), (
        "an aged unprovable record must say so, naming the pid"
    )


def _bootstrap_function(name: str):
    """Compile one top-level function out of ``hermes_bootstrap`` without running its import."""
    source = (pathlib.Path(__file__).resolve().parents[2] / "hermes_bootstrap.py").read_text(
        encoding="utf-8"
    )
    func = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    namespace: dict = {"os": os, "sys": sys}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<hermes_bootstrap>", "exec"), namespace)
    return namespace[name]


def test_a_failed_publish_is_reported_and_returns_none(tmp_path, monkeypatch, capsys):
    """A worker that could not publish must not look like one that did."""
    publish = _bootstrap_function("_publish_worker_liveness")

    def _boom(install_root=None):
        raise OSError("git dir is read-only")

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_publish_fail")
    monkeypatch.setattr(worker_liveness, "publish_before_launch", _boom)

    assert publish(tmp_path) is None
    err = capsys.readouterr().err
    assert "could not be published" in err, err
    assert str(os.getpid()) in err, err
    assert "t_publish_fail" in err, err


def test_the_bootstrap_refuses_the_launch_when_the_publish_failed():
    """The guard sits between the publish and the release: no silent fall-through."""
    source = (pathlib.Path(__file__).resolve().parents[2] / "hermes_bootstrap.py").read_text(
        encoding="utf-8"
    )
    published = source.index("_published = _publish_worker_liveness(_root)")
    guard = source.index("if _published is None")
    launch = source.index("prepare_launch(_root, sys.argv[1:]")
    assert published < guard < launch, (
        "a failed publish must refuse the launch before prepare_launch releases the marker"
    )


def test_a_record_that_cannot_be_read_refuses_the_update_and_is_kept(tmp_path, monkeypatch):
    """Exists-but-unreadable is not the same fact as gone, and must not be reported as none."""
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text("{this is not json", encoding="utf-8")

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "a record that exists but cannot be read must refuse the update"
    assert "could not be read" in refusal.message, refusal.message
    assert path.exists(), "an unreadable record may be a live run's only evidence; keep it"


def test_a_record_that_cannot_be_read_is_kept_even_when_it_is_old(tmp_path, monkeypatch):
    """Same rule for unreadable records: old is a signal, never a verdict."""
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    path.write_text("{still not json", encoding="utf-8")
    old = time.time() - (worker_liveness.UNPROVABLE_MAX_AGE_SECONDS + 3600)
    os.utime(path, (old, old))

    refusal = evaluate_update_admission(root)

    assert refusal is not None, "an old unreadable record must still refuse the update"
    assert path.exists(), "only a human clears an unreadable record"
    assert str(path) in refusal.message, "the refusal must name the file to delete"


def test_a_refused_launch_leaves_a_reason_on_disk(tmp_path, monkeypatch):
    """A refusal that only exits non-zero looks exactly like a crash on the board."""
    root = _checkout(tmp_path, monkeypatch)

    path = worker_liveness.record_launch_refusal(
        root, task="t_refused", reason="liveness could not be published"
    )

    assert path is not None and path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["task"] == "t_refused"
    assert "could not be published" in payload["reason"]
    assert payload["pid"] == os.getpid()


def test_a_directory_that_cannot_be_listed_raises_instead_of_reporting_no_workers(
    tmp_path, monkeypatch
):
    """A directory that cannot be read is not a directory with no workers in it."""
    root = _checkout(tmp_path, monkeypatch)

    def _denied(self, pattern):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(type(root / ".git"), "glob", _denied)

    with pytest.raises(worker_liveness.LivenessUnreadable):
        worker_liveness.read_live(root)


def test_an_ambiguous_probe_is_never_reported_as_dead():
    """The gate must only say 'dead' when the OS says so.

    The shared probe answers False for an OpenProcess failure that is not access-denied and
    for a failed wait, both of which happen to a live process under handle or memory pressure.
    """
    assert worker_liveness._pid_state(os.getpid()) == "live"
    assert worker_liveness._pid_alive(os.getpid()) is True

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = proc.pid
    proc.wait(timeout=30)
    deadline = time.time() + 15
    while time.time() < deadline and worker_liveness._pid_state(pid) != "dead":
        time.sleep(0.2)
    assert worker_liveness._pid_state(pid) == "dead", (
        "a process that has exited and been reaped must read as dead"
    )


def test_refusals_are_visible_to_the_updater_and_pruned(tmp_path, monkeypatch):
    root = _checkout(tmp_path, monkeypatch)
    fresh = worker_liveness.record_launch_refusal(
        root, task="t_never_started", reason="liveness could not be published"
    )
    assert fresh is not None

    listed = worker_liveness.recent_launch_refusals(root)
    assert [record["task"] for record in listed] == ["t_never_started"]

    stale = worker_liveness.liveness_dir(install_root=root) / "hermes-worker-refused-1234.json"
    stale.write_text(json.dumps({"pid": 1234, "task": "t_ancient", "reason": "x"}), encoding="utf-8")
    dead_age = time.time() - (worker_liveness.REFUSED_MAX_AGE_DAYS + 1) * 24 * 60 * 60
    os.utime(stale, (dead_age, dead_age))

    listed = worker_liveness.recent_launch_refusals(root)

    assert [record["task"] for record in listed] == ["t_never_started"]
    assert not stale.exists(), "refusal files are pruned rather than accumulating forever"


def test_a_refused_launch_is_named_in_the_update_refusal(tmp_path, monkeypatch):
    """A worker that never started must not look like an idle card at update time."""
    root = _checkout(tmp_path, monkeypatch)
    path = worker_liveness.liveness_path(os.getpid(), install_root=root)
    worker_liveness.start(install_root=root, task_id="t_live")
    assert path.exists()
    worker_liveness.record_launch_refusal(root, task="t_never_started", reason="no liveness")

    refusal = evaluate_update_admission(root)

    assert refusal is not None
    assert "t_never_started" in refusal.message
    assert "no liveness" in refusal.message
