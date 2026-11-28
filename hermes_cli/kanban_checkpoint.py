"""Runtime run checkpoint: the worker client writes its own progress to its card.

A profile instruction to checkpoint is prose, and prose does not survive a long card: two runs
held a ten-minute rule and both left an empty record when the cap killed them (run 957: 41m19s,
no comment, no artifact, no commit). This module is the mechanism instead of the rule: the
worker client process — the one the dispatcher spawns, fingerprints and SIGTERMs — runs it.

Nothing here consults the model. The facts are read off the board and the filesystem (elapsed
time, heartbeats and their notes, git HEAD/subject, changed files, artifact paths), so a
checkpoint cannot be skipped by a model that ran out of turns, and it costs no model turn.

Ownership is not weakened: every write is one IMMEDIATE transaction that CASes on
``tasks.current_run_id`` and ``tasks.claim_lock``. A process that does not hold the claim
writes nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

# Ten minutes: short enough that a 40-minute run leaves three facts on the card, long enough
# that a normal card ends before the first timer tick and the record stays clean.
CHECKPOINT_INTERVAL_S = 600.0
INTERVAL_ENV = "HERMES_KANBAN_CHECKPOINT_INTERVAL_S"
MARKER = "<!-- hermes-run-checkpoint v1 -->"
EVENT_KIND = "run_checkpoint"
AUTHOR = "hermes-runtime"
# An exit-time checkpoint is always written (it says how the run ended); timer checkpoints are
# written on every tick up to this bound, so a runaway run gets a periodic record without papering
# the card, and a short run (interval 600 s against a card that ends first) writes one line.
MAX_TIMER_CHECKPOINTS = 12
_WALK_LIMIT = 4000
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".mypy_cache"}


@dataclass
class RunCheckpoint:
    """One attempt's checkpoint writer. ``write`` is synchronous on purpose: it must survive a
    cancellation, and sqlite's WAL write is far shorter than the dispatcher's SIGTERM grace."""

    task_id: str
    run_id: int
    claim_lock: str
    board_db: str
    workspace: Optional[str] = None
    started: float = field(default_factory=time.time)
    _seq: int = 0
    _timer_writes: int = 0
    _last_error: Optional[str] = None
    # The timer writes from a worker thread and the SIGTERM hook from the main thread: sequence
    # numbers and the timer bound are shared state, so one write at a time.
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False,
                                  compare=False)

    @classmethod
    def from_params(cls, params: dict, board_db: str, workspace: Optional[str] = None):
        return cls(task_id=params["task_id"], run_id=int(params["run_id"]),
                   claim_lock=params["claim_lock"], board_db=board_db, workspace=workspace)

    # --- facts ---------------------------------------------------------------------------
    def _elapsed(self) -> float:
        return max(0.0, time.time() - self.started)

    def _board_facts(self, conn) -> dict:
        row = conn.execute(
            "SELECT COUNT(*), MAX(created_at) FROM task_events "
            "WHERE task_id = ? AND run_id = ? AND kind = 'heartbeat'",
            (self.task_id, self.run_id)).fetchone()
        note = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
            "AND kind = 'heartbeat' AND payload IS NOT NULL ORDER BY id DESC LIMIT 1",
            (self.task_id, self.run_id)).fetchone()
        done = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ?",
            (self.task_id, self.run_id, EVENT_KIND)).fetchone()
        last_note = ""
        if note and note[0]:
            import json
            try:
                last_note = str((json.loads(note[0]) or {}).get("note") or "")
            except (ValueError, TypeError):
                last_note = ""
        return {"heartbeats": int(row[0] or 0), "last_note": last_note,
                "prior_checkpoints": int(done[0] or 0)}

    def _git_facts(self) -> dict:
        """HEAD, subject, changed-file count, newest changed path — empty when not a repo."""
        if not self.workspace:
            return {}
        ws = Path(self.workspace)
        if not (ws / ".git").exists():
            return {}

        def run(*args):
            return subprocess.run(["git", "-C", str(ws), *args], check=False,
                                  capture_output=True, text=True, timeout=8)

        try:
            head = run("rev-parse", "--short", "HEAD").stdout.strip()
            subject = run("log", "-1", "--format=%s").stdout.strip()
            porcelain = [ln for ln in run("status", "--porcelain").stdout.splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            return {}
        if not head:
            return {}
        facts = {"head": head, "subject": subject[:80], "changed": len(porcelain)}
        if porcelain:
            facts["newest"] = porcelain[-1][3:].strip()[:120]
        return facts

    def _recent_paths(self, limit: int = 4) -> list[str]:
        """Files written in the workspace since this run started — artifact candidates."""
        if not self.workspace:
            return []
        root = Path(self.workspace)
        if not root.is_dir():
            return []
        seen: list[tuple[float, str]] = []
        cutoff = self.started - 60
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                count += 1
                if count > _WALK_LIMIT:
                    break
                try:
                    st = os.stat(os.path.join(dirpath, name))
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    seen.append((st.st_mtime, str(Path(dirpath, name).relative_to(root))))
            if count > _WALK_LIMIT:
                break
        seen.sort(reverse=True)
        return [p for _, p in seen[:limit]]

    def _db(self):
        """A short-lived direct connection: the checkpoint must not pay for the board's
        corruption probe / init lock every ten minutes, and it holds the write lock only for the
        handful of statements below.

        It also never brings a board into existence and never queries a schema it has not
        checked: a recorder that creates a 0-byte DB (or asks a pre-``task_events`` file for a
        table) turns a bookkeeping error into a run failure. ``mode=rw`` refuses an absent path
        and the ``sqlite_master`` probe refuses a missing schema — the same two refusals
        ``kanban_db_connect.connect`` applies, without its init writes.
        """
        import sqlite3
        path = Path(self.board_db)
        if not path.exists():
            raise RuntimeError(f"kanban board DB absent: {path}; refusing to create it")
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True,
                               timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            present = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('tasks', 'task_events')")}
            missing = {"tasks", "task_events"} - present
            if missing:
                raise RuntimeError(
                    f"kanban board schema absent ({', '.join(sorted(missing))} missing): "
                    f"{path}; refusing to use it")
        except Exception:
            conn.close()
            raise
        return conn

    def _facts(self) -> dict:
        conn = self._db()
        try:
            facts = self._board_facts(conn)
        finally:
            conn.close()
        facts.update({"git": self._git_facts(), "recent": self._recent_paths()})
        return facts

    def _body(self, reason: str, facts: dict, seq: int) -> str:
        git = facts.get("git") or {}
        elapsed = int(self._elapsed())
        lines = [f"{MARKER} run={self.run_id} seq={seq} reason={reason}"]
        state = {"timer": "in flight", "exit": "finished", "sigterm": "cut off (SIGTERM)",
                 "error": "cut off (error)", "cancelled": "cut off (cancelled)"}.get(reason, reason)
        lines.append(f"run checkpoint {seq} · +{elapsed // 60}m{elapsed % 60:02d}s · {state}")
        heard = facts.get("heartbeats", 0)
        note = facts.get("last_note") or ""
        lines.append(f"board: {heard} heartbeat{'s' if heard != 1 else ''}"
                     + (f", last: {note[:160]}" if note else ""))
        if git:
            lines.append(f"git: {git.get('head', '?')} \"{git.get('subject', '')}\" · "
                         f"{git.get('changed', 0)} changed file(s)"
                         + (f" · newest {git['newest']}" if git.get("newest") else ""))
        recent = facts.get("recent") or []
        if recent:
            lines.append("written this run: " + ", ".join(recent))
        if self._last_error:
            lines.append(f"last checkpoint error: {self._last_error[:160]}")
        return "\n".join(lines)

    # --- write ---------------------------------------------------------------------------
    def write(self, reason: str = "timer") -> Optional[int]:
        """Append one checkpoint comment + ``run_checkpoint`` event, or None when suppressed.

        Suppressed when this is a timer tick past ``MAX_TIMER_CHECKPOINTS``, when the caller no
        longer holds the claim (run ended, card settled by its own handoff, card re-claimed, task
        archived), or on any failure — including a facts read that cannot reach the board. A
        checkpoint must never take a run down with it.

        The sequence number is seeded from the checkpoints this attempt already left, so a second
        writer for the same run (the SIGTERM hook builds its own instance) continues the record
        instead of restarting it at 1.
        """
        with self._lock:
            if reason == "timer":
                # Bound the record on a runaway run; a stalled run still gets a line every tick
                # until the bound, which is the point (silence is the defect being repaired).
                if self._timer_writes >= MAX_TIMER_CHECKPOINTS:
                    return None
            try:
                # Inside the guard: a facts-read failure (absent board, pre-``task_events``
                # schema, truncated restore) is a checkpoint failure like any other, never a
                # raise out of ``write`` — the caller sits in a ``finally`` where a raise would
                # replace the run's return value.
                facts = self._facts()
                seq = max(self._seq, int(facts.get("prior_checkpoints") or 0)) + 1
                body = self._body(reason, facts, seq)
                conn = self._db()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT status, current_run_id, claim_lock FROM tasks WHERE id = ?",
                        (self.task_id,)).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        return None
                    status, current_run, lock = row[0], row[1], row[2]
                    # The guard: this process writes only while it holds THIS attempt's claim.
                    # ``running`` is part of it: ``complete_task``/``request_review`` clear both
                    # the claim and the run id inside the owner's turn, so a closing line here
                    # after that handoff cannot be written without a fresh ownership proof — and
                    # the settled card's own events already say how the run ended.
                    if status != "running" or int(current_run or -1) != self.run_id \
                            or (lock or "") != self.claim_lock:
                        conn.execute("ROLLBACK")
                        return None
                    cur = conn.execute(
                        "INSERT INTO task_comments (task_id, author, body, created_at) "
                        "VALUES (?, ?, ?, ?)",
                        (self.task_id, AUTHOR, body, int(time.time())))
                    conn.execute(
                        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (self.task_id, self.run_id, EVENT_KIND,
                         json.dumps({"reason": reason, "seq": seq}), int(time.time())))
                    conn.execute("COMMIT")
                    self._seq = seq
                    if reason == "timer":
                        self._timer_writes += 1
                    return int(cur.lastrowid or 0)
                finally:
                    conn.close()
            except Exception as exc:  # a checkpoint is telemetry: never the reason a run dies
                self._last_error = f"{type(exc).__name__}: {exc}"
                return None

    async def timer_loop(self, interval: Optional[float] = None) -> None:
        every = interval if interval is not None else _interval()
        while True:
            await asyncio.sleep(every)
            await asyncio.to_thread(self.write, "timer")

    def finish(self, reason: str) -> Optional[int]:
        """Exit-path checkpoint. Synchronous and never raises (see ``write``).

        It lands when the process still holds the attempt's claim — the cap's SIGTERM, a crash, a
        cancellation, a lost owner. A run that ended *by its own handoff* (``kanban_complete`` /
        ``kanban_request_review`` run inside the owner's turn and clear ``claim_lock`` and
        ``current_run_id``) is already settled, so this returns None: its timer checkpoints, or
        nothing at all for a run shorter than the interval, are its record.
        """
        return self.write(reason)


def _interval() -> float:
    raw = os.environ.get(INTERVAL_ENV)
    try:
        value = float(raw) if raw else CHECKPOINT_INTERVAL_S
    except ValueError:
        return CHECKPOINT_INTERVAL_S
    return value if value > 0 else CHECKPOINT_INTERVAL_S


def _workspace_facts(conn, task_id: str) -> dict:
    """What the workspace on disk still proves about an attempt that was killed: HEAD, subject,
    changed-file count, newest path. Empty when the card has no workspace or it is not a repo.

    This runs in the dispatcher, on the kill path — the one writer that survives a Windows
    ``TerminateProcess``, which never reaches the worker's in-process SIGTERM hook.
    """
    row = conn.execute("SELECT workspace_path FROM tasks WHERE id = ?", (task_id,)).fetchone()
    raw = (row[0] if row else None) or ""
    if not raw:
        return {}
    root = Path(raw)
    if not (root / ".git").exists():
        return {}

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=False,
                              capture_output=True, text=True, timeout=5)

    try:
        head = git("rev-parse", "--short", "HEAD").stdout.strip()
        subject = git("log", "-1", "--format=%s").stdout.strip()
        changed = [ln for ln in git("status", "--porcelain").stdout.splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        return {}
    if not head:
        return {}
    facts = {"path": str(root), "head": head, "subject": subject[:80],
             "changed": len(changed)}
    if changed:
        facts["newest"] = changed[-1][3:].strip()[:120]
    return facts


def record_cutoff(conn, task_id: str, run_id: int, *, elapsed: int, limit: int,
                  sigkill: bool) -> Optional[int]:
    """Dispatcher-side backstop, inside the caller's txn: when a capped run left no CONTENT
    checkpoint, write one line carrying what the board and the workspace can still prove.

    Called from ``enforce_max_runtime`` after ``_end_run`` (the run is already closed, so this
    is a plain INSERT and no claim CAS applies).

    A ``timer`` tick does not count as a record: it says "in flight" and nothing else. So a run
    that only ever ticked still gets this line — that is exactly what a Windows cap kill leaves
    (``TerminateProcess`` never reaches the in-process SIGTERM hook), and without a content line
    the next attempt has nothing to resume from and starts at zero.
    """
    if _cutoff_count(conn, task_id, run_id) or content_checkpoint_count(conn, task_id, run_id):
        return None
    ticks = timer_checkpoint_count(conn, task_id, run_id)
    how = "SIGTERM then SIGKILL" if sigkill else "SIGTERM"
    body = (f"<!-- hermes-run-cutoff v1 run={run_id} -->\n"
            f"run {run_id} was cut off at its cap: elapsed {elapsed}s > limit {limit}s ({how}). ")
    if ticks:
        body += (f"The attempt left {ticks} timer checkpoint{'s' if ticks != 1 else ''} only — "
                 f"liveness ticks that recorded no work — so this line is its only record of "
                 f"contents. ")
    else:
        body += ("The worker left no checkpoint that records content, so this record is the only "
                 "evidence of the attempt. ")
    ws = _workspace_facts(conn, task_id)
    if ws:
        body += (f"workspace: {ws['path']} · git: {ws['head']} \"{ws['subject']}\" · "
                 f"{ws['changed']} changed file(s)"
                 + (f" · newest {ws['newest']}" if ws.get("newest") else "")
                 + ". The next attempt starts from this state, not from an empty card.")
    else:
        body += ("workspace: no git state recorded — the next attempt must re-read the "
                 "workspace and treat nothing as done.")
    cur = conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, AUTHOR, body, int(time.time())))
    conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, run_id, "run_cutoff",
         json.dumps({"elapsed_seconds": elapsed, "limit_seconds": limit,
                     "sigkill": bool(sigkill)}), int(time.time())))
    return int(cur.lastrowid or 0)


def checkpoint_count(conn, task_id: str, run_id: int) -> int:
    """How many checkpoints this attempt left — the scorecard's 'did the record survive' probe."""
    return _kind_count(conn, task_id, run_id, EVENT_KIND)


def _checkpoint_reasons(conn, task_id: str, run_id: int) -> list[Optional[str]]:
    """The ``reason`` of every checkpoint event this attempt left, one entry per event.

    ``None`` means the payload could not be read at all. That distinction matters: an
    unreadable record is not a record a successor can resume from, but it also is not a timer
    tick, so it must not be reported as liveness either.
    """
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ?",
        (task_id, int(run_id), EVENT_KIND)).fetchall()
    out: list[Optional[str]] = []
    for row in rows:
        try:
            payload = json.loads(row[0])
        except (ValueError, TypeError):
            out.append(None)
            continue
        # ``null`` parses, but it is not a payload. ``or {}`` used to turn it into a reason of
        # ``""``, which ``content_checkpoint_count`` counted as content - so an unreadable row
        # suppressed the cutoff backstop. Only a mapping can carry a reason.
        if not isinstance(payload, dict):
            out.append(None)
            continue
        out.append(str(payload.get("reason") or ""))
    return out


def timer_checkpoint_count(conn, task_id: str, run_id: int) -> int:
    """Checkpoints that are liveness ticks and nothing else — "the process was alive at +10m"."""
    return sum(1 for reason in _checkpoint_reasons(conn, task_id, run_id) if reason == "timer")


def content_checkpoint_count(conn, task_id: str, run_id: int) -> int:
    """Checkpoints that say something about the work — everything except ``timer`` ticks.

    A tick at +10m proves the process was alive and nothing else, so it must never satisfy
    "this attempt left a record". This is the count the resume path and the cutoff backstop
    both key on.

    A payload that cannot be read is not content either: no successor can resume from a record
    this code cannot parse, so the backstop must still fire rather than defer to evidence that
    does not exist. Corrupt rows are skipped, never raised on -- this runs inside the
    dispatcher's kill txn, where an exception would abort the close of the run.
    """
    return sum(
        1 for reason in _checkpoint_reasons(conn, task_id, run_id)
        if reason is not None and reason != "timer"
    )


def _kind_count(conn, task_id: str, run_id: int, kind: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ?",
        (task_id, int(run_id), kind)).fetchone()
    return int(row[0] or 0)


def _cutoff_count(conn, task_id: str, run_id: int) -> int:
    """A retried dispatcher tick must not stack duplicate 'cut off' evidence on the card."""
    return _kind_count(conn, task_id, run_id, "run_cutoff")


def silent_run(conn, task_id: str, *, min_seconds: int = 600) -> Optional[dict]:
    """Return the newest attempt that ended non-done after ``min_seconds`` with zero
    checkpoints, or None. A silent forty-minute run is a defect to surface, not a quiet zero."""
    row = conn.execute(
        "SELECT id, outcome, started_at, ended_at FROM task_runs WHERE task_id = ? "
        "AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None or (row[1] or "done") == "done":
        return None
    ran = int(row[3] or 0) - int(row[2] or 0)
    if ran < min_seconds:
        return None
    if checkpoint_count(conn, task_id, int(row[0])):
        return None
    return {"run_id": int(row[0]), "outcome": row[1], "ran_seconds": ran}
