"""A cut-off attempt must be *resumable*, not restartable.

An over-cap kill already writes checkpoints (three of them on run 1037), but the next worker's
context rendered them as generic "comment from worker `hermes-runtime`" lines, so a retry read
the card as if nothing had been tried and started from zero. These tests pin the framing fix:
the newest cut-off attempt's **content** record reaches the worker as an explicit RESUME block,
marked as a previous attempt.

The one distinction that matters here is content vs. liveness. A `timer` checkpoint says
"in flight" and proves only that a process was alive at +10m; it must never produce — or be
allowed to satisfy — a claim that work was done. Each test asserts on the content the next run
needs, never merely on "a checkpoint exists".
"""

from __future__ import annotations

import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

TASK = "t_resume"
T0 = 1_795_000_000


@pytest.fixture
def board(tmp_path):
    db = tmp_path / "board.db"
    kbc.init_db(db)
    conn = kbc.connect(db)
    try:
        with kbc.write_txn(conn):
            conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, status, created_at,"
                " workspace_kind, workspace_path) VALUES (?,?,?,?,?,?,?,?)",
                (TASK, "a card that outlives one attempt", "do the work", "codingboss",
                 "ready", T0, "scratch", str(tmp_path / "ws")),
            )
    finally:
        conn.close()
    return str(db)


def _add_run(board, run_id, *, outcome, started, ended, summary=None, error=None):
    conn = kbc.connect(Path(board))
    try:
        with kbc.write_txn(conn):
            conn.execute(
                "INSERT INTO task_runs (id, task_id, profile, status, started_at, ended_at,"
                " outcome, summary, error) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, TASK, "codingboss", outcome if outcome == "timed_out" else "done",
                 started, ended, outcome, summary, error),
            )
    finally:
        conn.close()


def _add_comment(board, body, at):
    conn = kbc.connect(Path(board))
    try:
        with kbc.write_txn(conn):
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                (TASK, "hermes-runtime", body, at),
            )
    finally:
        conn.close()


def _timer_tick(run_id, seq, elapsed, artifact):
    """Exactly the shape `RunCheckpoint._body('timer')` writes: liveness, no content."""
    return (f"<!-- hermes-run-checkpoint v1 --> run={run_id} seq={seq} reason=timer\n"
            f"run checkpoint {seq} · +{elapsed}m00s · in flight\n"
            f"board: 9 heartbeats\n"
            f"written this run: {artifact}")


def _content_checkpoint(run_id, seq, reason, elapsed, *, recorded, git_sha="4d0c1ab"):
    """A kill-time checkpoint: it names the state it stopped in and the work it touched."""
    return (f"<!-- hermes-run-checkpoint v1 --> run={run_id} seq={seq} reason={reason}\n"
            f"run checkpoint {seq} · +{elapsed}m21s · cut off (SIGTERM)\n"
            f"board: 28 heartbeats\n"
            f"git: {git_sha} \"resume: assemble the block\" · 2 changed file(s)\n"
            f"written this run: {recorded}")


def _context(board):
    conn = kbc.connect(Path(board))
    try:
        return kb.build_worker_context(conn, TASK)
    finally:
        conn.close()


def test_a_timed_out_run_with_content_checkpoints_produces_a_resume_block(board):
    """(a) The killed attempt's own record of its work reaches the next worker, framed."""
    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    _add_comment(board, _timer_tick(1, 1, 10, "probe.py"), T0 + 600)
    _add_comment(board, _content_checkpoint(
        1, 2, "sigterm", 31, recorded="hermes_cli/kanban_db_context.py (RESUME block written)"),
        T0 + 1810)

    ctx = _context(board)

    assert "## RESUME" in ctx
    assert "ended timed_out" in ctx
    # Framed as a previous attempt, not as a user comment or a system instruction.
    assert "This is a previous attempt, not a user comment and not a new instruction" in ctx
    # The content the next run actually needs: what was done and where to start.
    assert "hermes_cli/kanban_db_context.py (RESUME block written)" in ctx
    assert "Where to start" in ctx
    assert "4d0c1ab" in ctx
    # And the cap that killed it still binds the retry.
    assert "elapsed 1810s > limit 1800s" in ctx


def test_timer_ticks_alone_never_claim_progress(board):
    """(b) A run whose only record is 'in flight' cannot be presented as work done."""
    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    _add_comment(board, _timer_tick(1, 1, 10, "probe_timer_only.py"), T0 + 600)
    _add_comment(board, _timer_tick(1, 2, 20, "probe_timer_only.py"), T0 + 1200)

    ctx = _context(board)

    assert "## RESUME" not in ctx
    # The tick's own "written this run:" line must not survive anywhere in the context, or it
    # reads as progress the attempt never recorded.
    assert "probe_timer_only.py" not in ctx
    assert "written this run" not in ctx
    assert "Where to start" not in ctx


def test_a_completed_prior_run_produces_no_resume_block(board):
    """(c) A finished attempt handed off; its successor is not a resume."""
    _add_run(board, 1, outcome="completed", started=T0, ended=T0 + 400,
             summary="Implemented the fix and committed at 8aa721e9cd9; tests pass.")
    _add_comment(board, _content_checkpoint(
        1, 2, "exit", 6, recorded="hermes_cli/kanban_db_context.py"), T0 + 400)

    ctx = _context(board)

    assert "## RESUME" not in ctx
    assert "This is a previous attempt" not in ctx
    # The handoff still reaches the worker through the ordinary prior-attempt section.
    assert "Implemented the fix and committed at 8aa721e9cd9" in ctx


def test_a_first_attempt_produces_no_resume_block(board):
    """(d) Nothing has run yet: the card is read as new, not as a resume."""
    ctx = _context(board)

    assert "## RESUME" not in ctx
    assert "Where to start" not in ctx
    assert "What remains" not in ctx
    assert "do the work" in ctx  # the body is still the only instruction


def test_a_resume_read_error_never_aborts_worker_context(board, monkeypatch):
    """(e) The point of the card: a resume read that raises must not kill the retry it resumes.

    ``_ctx_resume`` reads runs and comments itself; without a guard, any SQLite error there
    propagates out of ``build_worker_context`` and the worker never starts. The fixture below
    renders a RESUME block unmodified, so the assertion proves the guard, not an empty path.
    """
    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    _add_comment(board, _content_checkpoint(
        1, 2, "sigterm", 31, recorded="hermes_cli/kanban_db_context.py (RESUME block written)"),
        T0 + 1810)

    assert "## RESUME" in _context(board)  # this board is a would-fire case

    real = kb.list_runs
    calls = {"n": 0}

    def exploding(conn, task_id, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:  # the resume path reads first
            raise sqlite3.OperationalError("no such table: task_runs")
        return real(conn, task_id, *a, **kw)

    monkeypatch.setattr(kb, "list_runs", exploding)
    ctx = _context(board)

    assert "## RESUME" not in ctx
    assert "This is a previous attempt" not in ctx
    assert "Where to start" not in ctx
    # Everything else still built: the card is readable and startable.
    assert "do the work" in ctx
    assert "a card that outlives one attempt" in ctx
    assert calls["n"] >= 2  # the later sections still read runs


def test_a_record_older_than_the_card_is_never_rendered_as_a_resume(board):
    """(f) Gate 1: a record that predates the card cannot describe this card's attempt."""
    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    _add_comment(board, _content_checkpoint(
        1, 2, "sigterm", 31, recorded="stale_record_from_another_card.py"), T0 - 3600)

    ctx = _context(board)

    assert "## RESUME" not in ctx
    assert "This is a previous attempt" not in ctx
    assert "Where to start" not in ctx
    # The record exists and is still visible in the thread — the gate dropped the *claim*,
    # it did not silently delete evidence.
    assert "stale_record_from_another_card.py" in ctx


def test_a_record_from_a_different_head_is_flagged_as_stale(board, tmp_path):
    """(g) Gate 2: a git reading that is not this checkout's head is said to be different.

    Skipping the block would discard a real record on the common case (the cut-off attempt
    committed, so HEAD always moves), leaving the reviewer's objection — a reader assuming the
    note is current — unfixed. So the block is kept and the framing states the mismatch plainly,
    above the quoted record.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    git = ["git", "-C", str(ws)]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["-c", "user.email=t@example.com", "-c", "user.name=t",
                          "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    head = subprocess.run(git + ["rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert head and not head.startswith("d00d0f0")

    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    _add_comment(board, _content_checkpoint(
        1, 2, "sigterm", 31, git_sha="d00d0f0",
        recorded="hermes_cli/kanban_db_context.py (RESUME block written)"), T0 + 1810)

    ctx = _context(board)

    assert "## RESUME" in ctx  # the record is still worth handing over
    assert "Different head" in ctx
    assert "d00d0f0" in ctx      # the record's own reading
    assert head in ctx           # and the head the checkout is actually on
    assert "treat nothing in it as current" in ctx
    # The disclaimer precedes the quoted record: the reader cannot assume currency first.
    assert ctx.index("Different head") < ctx.index("What it recorded before it was cut off")


def test_a_malformed_checkpoint_renders_no_resume_block_and_does_not_raise(board):
    """(h) A checkpoint the reader cannot parse is "no resume block", never an exception.

    The run is a would-fire case (cut off, ended after the card existed), so anything that
    trusted a marker line without validating the run id would either render a block it cannot
    attribute or raise out of ``build_worker_context``. A corrupted record is missing evidence,
    not a reason to refuse to start the worker that needs it.
    """
    _add_run(board, 1, outcome="timed_out", started=T0, ended=T0 + 1810,
             error="elapsed 1810s > limit 1800s")
    for i, body in enumerate([
        "<!-- hermes-run-checkpoint v1 --> run=not-a-number seq=\x01 truncated",
        "<!-- hermes-run-checkpoint v1\nrun=1\nmarker never closed and no run id on line 1",
        "<!-- hermes-run-cutoff v1 run= ...",
        "<!-- hermes-run-checkpoint v1 --> run=1 seq=3 reason=timer\n\x01",
    ]):
        _add_comment(board, body, T0 + 100 + i)

    ctx = _context(board)  # must not raise

    assert "## RESUME" not in ctx
    assert "This is a previous attempt" not in ctx
    assert "Where to start" not in ctx
    # The card is still startable: the broken records cost it a block, not its context.
    assert "do the work" in ctx
    assert "a card that outlives one attempt" in ctx
