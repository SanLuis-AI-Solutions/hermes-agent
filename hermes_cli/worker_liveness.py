"""A dispatched worker's run is visible to the updater.

A worker writes one small file next to the update lock under the git dir when its
run starts, and removes it in ``finally`` when the run ends — success, failure or
exception. The update admission gate refuses while a file names a pid that is
still alive: an install under a running worker replaces files that process is
executing.

Liveness judges *identity*, never a bare pid, and it has three outcomes — not two:

* LIVE — the pid is alive and its process creation time matches the record. The
  update refuses.
* STALE — the pid is gone, or its creation time is readable and differs. A killed
  run cannot clean up and pids are reused, so the record is dropped and the update
  is admitted.
* UNPROVABLE — the pid is alive and its creation time cannot be read (Windows
  denies ``PROCESS_QUERY_LIMITED_INFORMATION`` for elevated and other-user
  processes). The process exists and nothing shows it is a different incarnation,
  so the update refuses and the record is *kept*: it is the only evidence that run
  exists, and deleting it is what would turn the gate into a hole. An old record is
  still kept — see ``UNPROVABLE_MAX_AGE_SECONDS``.

Writes are atomic (tmp sibling + ``os.replace``) so a reader never sees a
half-written file and mistakes a live run for a stale one.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional

LIVENESS_PREFIX = "hermes-worker-live-"
LIVENESS_SUFFIX = ".json"
SCHEMA = 2

# Age is a signal, never a verdict. This constant does not decide that an old UNPROVABLE or
# unreadable record is stale — it decides when the refusal starts telling the operator how to
# clear it by hand. Age cannot settle the question: the record is written once at run start,
# runtime caps are optional (uncapped cards exist on this board) and configured caps run to
# four hours, so an old record can still belong to a live run. Dropping it on age would be the
# same fail-open this module exists to remove, just slower. Deleting the file below is the
# deliberate escape hatch, and it is always a human's choice, never the updater's.
UNPROVABLE_MAX_AGE_SECONDS = 6 * 60 * 60

# Distinguishes "the file is gone" from "the file is there and I could not read it". Collapsing
# the two is what let a live worker's record be dropped and an update admitted underneath it.
_UNREADABLE = object()

logger = logging.getLogger(__name__)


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


def _pid_state(pid: int) -> str:
    """``"dead"``, ``"live"`` or ``"unknown"`` — and unknown is never reported as dead.

    The shared probe answers a boolean and returns False when ``OpenProcess`` fails for a reason
    other than access-denied (a handle shortage or memory pressure), or when
    ``WaitForSingleObject`` fails outright. For a recovery helper that is a harmless delay; for
    a gate deciding whether a worker is running it is the fail-open this module exists to
    close. So this copy says ``"dead"`` only on positive proof — the OS reports no such process,
    or the process object is signalled (exited) — and ``"unknown"`` for anything ambiguous.
    """
    if pid <= 0:
        return "dead"
    if sys.platform == "win32":
        try:
            import ctypes

            synchronize = 0x00100000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            kernel32.WaitForSingleObject.restype = ctypes.c_ulong
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                err = ctypes.get_last_error()
                if err == 87:  # ERROR_INVALID_PARAMETER -- no such process
                    return "dead"
                if err == 5:  # ERROR_ACCESS_DENIED -- it exists, that is all we know
                    return "live"
                return "unknown"
            try:
                waited = kernel32.WaitForSingleObject(handle, 0)
            finally:
                kernel32.CloseHandle(handle)
            if waited == 258:  # WAIT_TIMEOUT -- still running
                return "live"
            if waited == 0:  # WAIT_OBJECT_0 -- exited
                return "dead"
            return "unknown"  # WAIT_FAILED and friends
        except Exception:  # health: allow BLE001 -- probing must never raise into the gate
            return "unknown"
    try:
        os.kill(pid, 0)  # windows-footgun: ok -- Windows returns above
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "live"
    except OSError:
        return "unknown"
    return "live"


def _pid_alive(pid: int) -> bool:
    """True unless the process is *proven* gone. Ambiguous counts as alive for a gate."""
    return _pid_state(pid) != "dead"


def _create_time(pid: int) -> Optional[float]:
    from hermes_cli.update_lock import process_create_time

    return process_create_time(pid)


def _identity_verdict(pid: int, record: dict) -> Optional[bool]:
    """Judge the record against the process that holds ``pid`` *now*.

    ``True``  — the recorded incarnation is the live one.
    ``False`` — stale: the record names a different incarnation than the pid holds now.
    ``None``  — unprovable: the pid is alive but nothing proves which incarnation it is —
    the creation time cannot be read, or the record carries none at all.

    ``None`` is deliberately not ``False``. Collapsing "cannot prove" into "stale" made
    ``read_live`` unlink a live worker's record and admit the update underneath it.
    """
    from hermes_cli.update_lock import CREATE_TIME_TOLERANCE_SECONDS, _as_ct

    claimed = _as_ct(record.get("create_time"))
    if claimed is None:
        # No creation time in the record, whatever its schema: the pid is alive and nothing
        # weighs for or against it, so this is unproven, not stale. Treating a schema-1 record
        # as stale unlinked a live worker's only evidence, which is the same collapse the
        # schema-2 and unreadable cases were fixed for. A human clears it.
        return None
    actual = _create_time(pid)
    if actual is None:
        return None
    return abs(actual - claimed) <= CREATE_TIME_TOLERANCE_SECONDS


def _age_seconds(path: Path) -> Optional[float]:
    """Seconds since the record was written, or None when its mtime cannot be read."""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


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
            # that currently holds pid, so a reused pid is stale rather than live. When the
            # probe fails the record carries no proof, which read_live() treats as
            # UNPROVABLE (refuse, keep) rather than stale — a live run must never vanish.
            "create_time": _create_time(pid),
        }
        tmp = path.with_name(f"{path.name}.tmp-{pid}")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except Exception:  # health: allow BLE001 -- a marker write must never fail a run
        return None


REFUSED_PREFIX = "hermes-worker-refused-"
REFUSED_MAX_AGE_DAYS = 7


def recent_launch_refusals(
    install_root: Path | str | None = None, *, within_hours: float = 24.0
) -> list:
    """Launches that refused to start, newest first, pruned to ``REFUSED_MAX_AGE_DAYS``.

    A refused launch exits like a crash, so the board shows nothing and the reason sits in a
    per-task log nobody reads. This is what puts it in front of a human instead, at the moment
    an update is being considered.
    """
    try:
        directory = liveness_dir(install_root=install_root)
    except Exception:  # health: allow BLE001 -- reporting must never block the gate
        return []
    found = []
    for path in sorted(directory.glob(f"{REFUSED_PREFIX}*.json")):
        try:
            age = _age_seconds(path)
            if age is not None and age > REFUSED_MAX_AGE_DAYS * 24 * 60 * 60:
                _unlink(path)
                continue
            if age is None or age > within_hours * 60 * 60:
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # health: allow BLE001 -- one unreadable refusal is not the others
            continue
        if isinstance(record, dict):
            record["path"] = str(path)
            found.append(record)
    found.sort(key=lambda record: record.get("at") or 0.0, reverse=True)
    return found


def record_launch_refusal(
    install_root: Path | str | None = None, *, task: str, reason: str
) -> Optional[Path]:
    """Leave a durable note that a launch was refused, beside the records it protects.

    A refused launch exits with a non-zero status, which on the board is indistinguishable
    from a crash. The reason is written here so it can be read from the same place the check
    that refused is read from, instead of being lost in a per-task log.
    """
    try:
        directory = liveness_dir(install_root=install_root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{REFUSED_PREFIX}{os.getpid()}.json"
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        tmp.write_text(
            json.dumps(
                {"pid": os.getpid(), "task": task, "reason": reason, "at": time.time()}
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        return path
    except Exception:  # health: allow BLE001 -- recording a refusal must not mask the refusal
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


class LivenessUnreadable(RuntimeError):
    """The liveness directory exists but its contents could not be listed.

    Raised instead of returning an empty list: an empty list means "no worker is live", and
    that is a claim this module can only make when it actually looked.
    """


def _read(path: Path):
    """Return the record, ``None`` when the file is gone, or ``_UNREADABLE``.

    A record that exists but cannot be parsed is not the same fact as a record that is gone.
    The first may be a live worker's only evidence that it is running, so it must never be
    read as "no worker here".
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    try:
        record = json.loads(text)
    except ValueError:
        return _UNREADABLE
    return record if isinstance(record, dict) else _UNREADABLE


def read_live(install_root: Path | str | None = None) -> list[dict]:
    """Records of workers still running against this tree; stale files are removed.

    Live and unprovable records are both returned — both must refuse the update — and are
    told apart by ``identity_verified``. Only a dead pid, a proven different incarnation, a
    schema-1 record with no recorded identity, or an unprovable record older than
    ``UNPROVABLE_MAX_AGE_SECONDS`` is stale, and only those files are unlinked. A record that
    exists but cannot be read is returned as unproven rather than dropped, on the same aged
    bound: it may be a live worker's only evidence that it is running. When the directory
    itself cannot be listed, :class:`LivenessUnreadable` is raised instead of returning "no
    workers", because that is a claim this module can only make when it actually looked.
    """
    found: list[dict] = []
    try:
        directory = liveness_dir(install_root=install_root)
        if not directory.is_dir():
            return found
        candidates = sorted(directory.glob(f"{LIVENESS_PREFIX}*{LIVENESS_SUFFIX}"))
    except OSError as exc:
        # Nothing shows that no worker is using this tree, so refuse rather than report "none".
        raise LivenessUnreadable(f"cannot list worker liveness records: {exc}") from exc
    for path in candidates:
        record = _read(path)
        if record is None:
            continue
        if record is _UNREADABLE:
            age = _age_seconds(path)
            if age is not None and age > UNPROVABLE_MAX_AGE_SECONDS:
                # Same reasoning as the unprovable-identity case: an old unreadable record may
                # belong to a run that is still going, so it is kept and refuses.
                logger.warning(
                    "Unreadable worker liveness record %s is %.1f hours old. Keeping it and "
                    "refusing the update: age alone cannot prove the process behind it is gone",
                    path.name,
                    age / 3600.0,
                )
            logger.warning(
                "Worker liveness record %s exists but cannot be read; treating it as unproven "
                "rather than stale, because it may be a live run's only evidence",
                path.name,
            )
            found.append(
                {
                    "pid": None,
                    "task": None,
                    "identity_verified": False,
                    "unreadable": True,
                    "aged": age is not None and age > UNPROVABLE_MAX_AGE_SECONDS,
                    "path": str(path),
                }
            )
            continue
        try:
            pid = int(record.get("pid"))
        except (TypeError, ValueError):
            _unlink(path)
            continue
        if not _pid_alive(pid):
            _unlink(path)
            continue
        verdict = _identity_verdict(pid, record)
        if verdict is False:
            _unlink(path)
            continue
        if verdict is None:
            age = _age_seconds(path)
            if age is not None and age > UNPROVABLE_MAX_AGE_SECONDS:
                # Age cannot settle this: the record is written once at run start, caps are
                # optional (uncapped tasks exist) and configured caps run to four hours, so an
                # old record can still be a live worker. Keep it and refuse; the operator
                # clears it deliberately if it is a recycled pid.
                logger.warning(
                    "Worker liveness record %s: pid %s is alive but its identity has been "
                    "unprovable for %.1f hours. Keeping it and refusing the update: age alone "
                    "cannot prove that process is gone",
                    path.name,
                    pid,
                    age / 3600.0,
                )
                record["aged_unprovable"] = True
        record["identity_verified"] = verdict is True
        record["path"] = str(path)
        found.append(record)
    return found


def _describe(record: dict) -> str:
    if record.get("unreadable"):
        return (
            f"{record.get('path')}: a liveness record that exists but could not be read, so it "
            "cannot be shown to be stale"
        )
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
    """The refusal an update prints while a worker run is live, or cannot be ruled out."""
    proven = [record for record in records if record.get("identity_verified", True)]
    unproven = [record for record in records if not record.get("identity_verified", True)]
    parts: list[str] = []
    if proven:
        holders = "\n".join(f"  {_describe(record)}" for record in proven)
        parts.append(
            "✗ An update cannot run while a Kanban worker is using this checkout:\n"
            f"{holders}\n"
            "  Installing would replace files that running worker executes. Wait for that run "
            "to finish, then update again."
        )
    if unproven:
        holders = "\n".join(f"  {_describe(record)}" for record in unproven)
        message = (
            "✗ An update cannot run: a Kanban worker is alive against this checkout but its "
            "identity could not be verified:\n"
            f"{holders}\n"
            "  The process holds that pid and this check could not read its start time, so the "
            "record cannot be shown to be stale (Windows denies that read for elevated or "
            "other-user processes). Installing would replace the tree under a live worker.\n"
            "  Update from an account that can read that process, or wait until it exits."
        )
        # Always name the file, not only past the bound: the escape the refusal promises is
        # useless while the operator cannot find the record it is talking about.
        paths = "\n".join(
            f"  {record.get('path')}" for record in unproven if record.get("path")
        )
        if paths:
            message += (
                "\n  If you can confirm no worker is running against this checkout, deleting "
                f"the record below clears the refusal:\n{paths}"
            )
        aged = [
            record
            for record in unproven
            if record.get("aged") or record.get("aged_unprovable")
        ]
        if aged:
            message += (
                "\n  Some of those records are more than six hours old, which settles nothing: "
                "runs may be uncapped or last four hours, and the record is written once at run "
                "start, so age is never accepted as proof that the process is gone."
            )
        parts.append(message)
    return "\n".join(parts)
