"""A dispatched worker's run is visible to the updater.

A worker writes one small file next to the update lock under the git dir when its
run starts, and removes it in ``finally`` when the run ends — success, failure or
exception. The update admission gate refuses while a file names a pid that is
still alive: an install under a running worker replaces files that process is
executing.

A file whose pid is gone is STALE, and so is a file whose recorded creation time does
not match the process now holding that pid: a killed run cannot clean up and pids are
reused, so liveness judges *identity*, never a bare pid. A stale file must never block an
update forever: :func:`read_live` drops it and reports nothing. Writes are atomic (tmp
sibling + ``os.replace``) so a reader never sees a half-written file and mistakes a live
run for a stale one.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

LIVENESS_PREFIX = "hermes-worker-live-"
LIVENESS_SUFFIX = ".json"
SCHEMA = 2


def _install_root() -> Path:
    """The tree this process runs from: the updater's own notion of the checkout."""
    from hermes_cli.update_lock import _default_install_root

    return _default_install_root()


def liveness_dir(install_root: Path | str | None = None) -> Path:
    """Directory the file lives in: the git dir holding the update lock, else the root."""
    from hermes_cli.update_lock import _git_common_dir

    root = Path(install_root) if install_root is not None else _install_root()
    common = _git_common_dir(root)
    return common if common is not None else root


def liveness_path(pid: int, *, install_root: Path | str | None = None) -> Path:
    return liveness_dir(install_root=install_root) / f"{LIVENESS_PREFIX}{int(pid)}{LIVENESS_SUFFIX}"


def _pid_alive(pid: int) -> bool:
    from hermes_cli.update_lock import _pid_alive as alive

    return bool(alive(pid))


def _create_time(pid: int) -> Optional[float]:
    from hermes_cli.update_lock import process_create_time

    return process_create_time(pid)


def _identity_matches(pid: int, recorded) -> bool:
    """True only when ``recorded`` names the incarnation that holds ``pid`` now.

    A reused pid passes ``_pid_alive`` but fails this, so a killed run's leftover file cannot
    fence updates until an unrelated long-lived process exits.
    """
    from hermes_cli.update_lock import CREATE_TIME_TOLERANCE_SECONDS, _as_ct

    claimed = _as_ct(recorded)
    if claimed is None:
        return False
    actual = _create_time(pid)
    return actual is not None and abs(actual - claimed) <= CREATE_TIME_TOLERANCE_SECONDS


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def start(
    *,
    install_root: Path | str | None = None,
    task_id: Optional[str] = None,
    run_id=None,
) -> Optional[Path]:
    """Publish this process's liveness file. Returns its path, or None if it could not write.

    Never raises: a worker must not die because the marker could not be written.
    """
    pid = os.getpid()
    try:
        path = liveness_path(pid, install_root=install_root)
        record = {
            "schema": SCHEMA,
            "pid": pid,
            "task": task_id if task_id is not None else os.environ.get("HERMES_KANBAN_TASK"),
            "run_id": run_id if run_id is not None else os.environ.get("HERMES_KANBAN_RUN_ID"),
            "started": time.time(),
            # Identity, not just a number: read_live() requires this to match the process
            # that currently holds pid, so a reused pid is stale rather than live.
            "create_time": _create_time(pid),
        }
        tmp = path.with_name(f"{path.name}.tmp-{pid}")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except Exception:  # health: allow BLE001 -- a marker write must never fail a run
        return None


def publish_before_launch(install_root: Path | str | None = None) -> Optional[Path]:
    """Publish this process's file before a launch whose tail releases the update marker.

    ``hermes_bootstrap`` calls this ahead of ``prepare_launch``: that call releases the marker
    before the relaunched child reaches ``main()``, and the child only publishes liveness
    there. Without this, a live worker holds neither marker nor file in between.
    """
    return start(install_root=install_root)


def clear(path: Optional[Path]) -> None:
    """Remove the file if this run published one. Never raises."""
    if path is not None:
        _unlink(Path(path))


def _read(path: Path) -> Optional[dict]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def read_live(install_root: Path | str | None = None) -> list[dict]:
    """Records of workers still running against this tree; stale files are removed.

    Unreadable files count as stale: an unjudgeable marker must not fence anything
    forever, and the live worker rewrites its own file only once at run start.
    """
    found: list[dict] = []
    try:
        directory = liveness_dir(install_root=install_root)
        if not directory.is_dir():
            return found
        candidates = sorted(directory.glob(f"{LIVENESS_PREFIX}*{LIVENESS_SUFFIX}"))
    except OSError:
        return found
    for path in candidates:
        record = _read(path)
        if record is None:
            _unlink(path)
            continue
        try:
            pid = int(record.get("pid"))
        except (TypeError, ValueError):
            _unlink(path)
            continue
        if _pid_alive(pid) and _identity_matches(pid, record.get("create_time")):
            record["path"] = str(path)
            found.append(record)
        else:
            _unlink(path)
    return found


def _describe(record: dict) -> str:
    task = record.get("task") or "unknown task"
    run = record.get("run_id")
    detail = f"worker pid {record.get('pid')} (task {task}"
    if run is not None:
        detail += f", run {run}"
    started = record.get("started")
    if isinstance(started, (int, float)) and started > 0:
        detail += f", started {time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(started))}"
    return detail + ")"


def refusal_message(records: list[dict]) -> str:
    """The refusal an update prints while a worker run is live."""
    holders = "\n".join(f"  {_describe(record)}" for record in records)
    return (
        "✗ An update cannot run while a Kanban worker is using this checkout:\n"
        f"{holders}\n"
        "  Installing would replace files that running worker executes. Wait for that run "
        "to finish, then update again."
    )
