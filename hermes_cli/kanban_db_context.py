"""Worker-context rendering for ``build_worker_context``: the capped markdown sections a spawned
worker reads about its task (header, attachments, prior attempts, parent handoffs, role
history, comments).

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached late-bound via
``_kb`` so monkeypatching ``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from typing import TYPE_CHECKING, Any, Optional

import hermes_cli.kanban_db as _kb
from hermes_cli.kanban_checkpoint import AUTHOR as _RUNTIME_AUTHOR

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Attachment, Comment, Task

# build_worker_context() caps, sized for a ~100k-char prompt with headroom.
_CTX_MAX_PRIOR_ATTEMPTS = 10      # most recent N prior runs shown in full
_CTX_MAX_COMMENTS       = 30      # most recent N comments shown in full
_CTX_MAX_FIELD_BYTES    = 4 * 1024   # per summary/error/metadata/result
_CTX_MAX_BODY_BYTES     = 8 * 1024   # per task.body (opening post)
_CTX_MAX_COMMENT_BYTES  = 2 * 1024   # per comment
_CTX_MAX_RESUME_RECORDS = 3          # newest content checkpoints quoted in the RESUME block

# --- Resume framing --------------------------------------------------------------------
# A run that ends at its cap (or crashes) leaves its record on the card, but the comment
# thread renders every checkpoint the same way it renders chatter ("comment from worker
# `hermes-runtime`"). A retry therefore read the card as if nothing had been attempted and
# started from zero while the evidence of the previous attempt sat in the thread. The RESUME
# block below is the framing fix: the newest terminated attempt's *content* record is handed
# to the next worker, explicitly marked as a previous attempt.
#
# A `timer` checkpoint is liveness telemetry ("in flight"), never content: it can prove the
# process was alive at +10m and cannot say one thing about what it did. Timer ticks are
# excluded from the block, they cannot satisfy "there was a previous attempt worth resuming",
# and they are dropped from the comment thread too — so a tick's "written this run:" line can
# never be misread as progress.
RUN_CHECKPOINT_MARKER = "<!-- hermes-run-checkpoint v1 -->"
RUN_CUTOFF_MARKER = "<!-- hermes-run-cutoff v1"
# Outcomes that mean "the attempt was cut off, the card is still owed its work".
_RESUME_OUTCOMES = frozenset({"timed_out", "crashed", "failed"})
_RUN_ID_RE = re.compile(r"\brun=(\d+)\b")
_REASON_RE = re.compile(r"\breason=([a-z_]+)")
_GIT_LINE_RE = re.compile(r"^git: (.+)$", re.MULTILINE)


def _relative_age(ts: Optional[int], now: Optional[int] = None) -> str:
    """``just now`` / ``18h ago`` / ``3d ago``; "" for a missing/invalid ts. An LLM
    reads a bare absolute timestamp as current fact — the relative age is what
    prompts a worker to re-verify stale sibling work."""
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if now is None:
        now = int(time.time())
    delta = now - ts
    if delta < 60:  # includes negative = clock skew across machines; never claim "in the future"
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _ctx_cap(s: Optional[str], limit: int = _CTX_MAX_FIELD_BYTES) -> str:
    """Truncate to ``limit`` chars with a visible ellipsis."""
    if not s:
        return ""
    s = s.strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f"… [truncated, {len(s) - limit} chars omitted]"


def _ctx_stamp(ts: int, now: int) -> str:
    """``YYYY-MM-DD HH:MM`` plus a relative age when one is available."""
    disp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    age = _relative_age(ts, now)
    return f"{disp}, {age}" if age else disp


def _ctx_metadata_line(metadata: Any) -> Optional[str]:
    if not metadata:
        return None
    try:
        return f"_metadata_: `{_ctx_cap(json.dumps(metadata, ensure_ascii=False, sort_keys=True))}`"
    except Exception:
        return None


def _ctx_tail(items: list, cap: int, noun: str) -> tuple[list, Optional[str]]:
    """Keep the newest ``cap`` items; describe the omitted head, if any."""
    omitted = max(0, len(items) - cap)
    if not omitted:
        return items, None
    return items[-cap:], (
        f"_({omitted} earlier {noun}{'s' if omitted != 1 else ''} "
        f"omitted; showing most recent {cap})_"
    )


def _ctx_header(lines: list[str], task: Task) -> None:
    lines.append(f"# Kanban task {task.id}: {task.title}")
    lines.append("")
    lines.append(f"Assignee: {task.assignee or '(unassigned)'}")
    lines.append(f"Status:   {task.status}")
    if task.tenant:
        lines.append(f"Tenant:   {task.tenant}")
    lines.append(f"Workspace: {task.workspace_kind} @ {task.workspace_path or '(unresolved)'}")
    if task.max_runtime_seconds is not None:
        terminal_timeout = _kb._worker_terminal_timeout_env(
            task.max_runtime_seconds, os.environ.get("TERMINAL_TIMEOUT"),
        )
        effective_terminal_timeout = terminal_timeout or os.environ.get("TERMINAL_TIMEOUT")
        lines.append(f"Max runtime: {task.max_runtime_seconds}s")
        if effective_terminal_timeout:
            lines.append(f"Terminal timeout: {effective_terminal_timeout}s")
    if task.branch_name:
        lines.append(f"Branch:   {task.branch_name}")
    lines.append("")
    if task.body and task.body.strip():
        lines.append("## Body")
        lines.append(_ctx_cap(task.body, _CTX_MAX_BODY_BYTES))
        lines.append("")


def _ctx_attachments(lines: list[str], attachments: list[Attachment]) -> None:
    """Absolute on-disk paths so the worker's file tools read them directly
    (remote terminal backends need the attachments dir mounted)."""
    if not attachments:
        return
    lines.append("## Attachments")
    lines.append(
        "Files attached to this task. Read them with the file/terminal "
        "tools at the absolute paths below:"
    )
    for att in attachments:
        size_kb = max(1, (att.size + 1023) // 1024) if att.size else 0
        size_str = f", {size_kb} KB" if size_kb else ""
        ctype = f", {att.content_type}" if att.content_type else ""
        lines.append(f"- `{att.filename}`{ctype}{size_str} → `{att.stored_path}`")
    lines.append("")


def _ctx_prior_attempts(lines: list[str], conn: sqlite3.Connection, task_id: str, now: int) -> None:
    """Closed runs on this task (the active run is this worker), newest
    ``_CTX_MAX_PRIOR_ATTEMPTS`` in full, older ones as a one-line marker."""
    all_prior = [r for r in _kb.list_runs(conn, task_id) if r.ended_at is not None]
    shown, omitted_note = _ctx_tail(all_prior, _CTX_MAX_PRIOR_ATTEMPTS, "attempt")
    if not shown:
        return
    first_shown_idx = len(all_prior) - len(shown) + 1
    lines.append("## Prior attempts on this task")
    if omitted_note:
        lines.append(omitted_note)
    for offset, run in enumerate(shown):
        profile = run.profile or "(unknown)"
        outcome = run.outcome or run.status
        lines.append(
            f"### Attempt {first_shown_idx + offset} — {outcome} ({profile}, {_ctx_stamp(run.started_at, now)})"
        )
        if run.summary and run.summary.strip():
            # Cap first, then quote: _ctx_quote prefixes every line, so the truncation notice
            # lands inside the block instead of escaping it as a bare line.
            lines.extend(_ctx_quote(_ctx_cap(run.summary)))
        if run.error and run.error.strip():
            lines.append("_error_:")
            lines.extend(_ctx_quote(_ctx_cap(run.error)))
        meta_line = _ctx_metadata_line(run.metadata)
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_parent_results(lines: list[str], conn: sqlite3.Connection, task_id: str, now: int) -> None:
    """Done-parent handoffs: newest ``completed`` run's summary+metadata,
    falling back to ``task.result`` for pre-runs-table data. Stamped with a
    relative age so the worker re-verifies stale upstream results."""
    parent_rows = conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id", (task_id,),
    ).fetchall()
    wrote_header = False
    for pid in (r["parent_id"] for r in parent_rows):
        pt = _kb.get_task(conn, pid)
        if not pt or pt.status != "done":
            continue
        runs = [r for r in _kb.list_runs(conn, pid) if r.outcome == "completed"]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        run = runs[0] if runs else None
        if not wrote_header:
            lines.append("## Parent task results")
            lines.append(
                "_Handoffs from upstream tasks, captured when each parent "
                "completed (see age below). These are point-in-time "
                "snapshots, not live state — if a result drives your "
                "current work and it's not recent, re-verify against the "
                "source before acting on it as current._"
            )
            wrote_header = True
        done_ts = run.ended_at if run is not None and run.ended_at else (pt.completed_at or None)
        age = _relative_age(done_ts, now)
        lines.append(f"### {pid}" + (f" (completed {age})" if age else ""))
        if run is not None and run.summary and run.summary.strip():
            lines.append(_ctx_cap(run.summary))
        elif pt.result:
            lines.append(_ctx_cap(pt.result))
        else:
            lines.append("(no result recorded)")
        meta_line = _ctx_metadata_line(run.metadata) if run is not None else None
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_role_history(lines: list[str], conn: sqlite3.Connection, task: Task, now: int) -> None:
    """The assignee's 5 most recent completed runs on OTHER tasks — implicit
    role continuity without wiring anything into SOUL.md / MEMORY.md."""
    if not task.assignee:
        return
    role_rows = conn.execute(
        "SELECT t.id, t.title, r.summary, r.ended_at "
        "FROM task_runs r JOIN tasks t ON r.task_id = t.id "
        "WHERE r.profile = ? AND r.task_id != ? "
        "  AND r.outcome = 'completed' "
        "ORDER BY r.ended_at DESC LIMIT 5", (task.assignee, task.id),
    ).fetchall()
    if not role_rows:
        return
    lines.append(f"## Recent work by @{task.assignee}")
    for row in role_rows:
        first = _kb._first_line(row["summary"], 200) or "(no summary)"
        lines.append(
            f"- {row['id']} — {row['title']} ({_ctx_stamp(_kb._to_epoch(row['ended_at']) or 0, now)}): {first}"
        )
    lines.append("")


def _checkpoint_meta(body: Optional[str], author: Optional[str]):
    """``(kind, run_id, reason)`` for a checkpoint/cutoff comment body, else None.

    The marker line is written by ``hermes_cli.kanban_checkpoint`` and carries the run the
    record belongs to, which is what lets this module tie a comment to an attempt instead of
    trusting its position in the thread. Only the runtime writes those markers: a comment by
    any other author that merely *starts* with one is card content, and quoting it as run N's
    record would let anyone who can comment put words in the dead attempt's mouth.
    """
    if (author or "") != _RUNTIME_AUTHOR:
        return None
    if not body or not body.strip():
        return None
    first = body.lstrip().splitlines()[0]
    if first.startswith(RUN_CHECKPOINT_MARKER):
        kind = "checkpoint"
    elif first.startswith(RUN_CUTOFF_MARKER):
        kind = "cutoff"
    else:
        return None
    run_m = _RUN_ID_RE.search(first)
    reason_m = _REASON_RE.search(first)
    return kind, (int(run_m.group(1)) if run_m else None), (reason_m.group(1) if reason_m else "")


def _is_timer_tick(comment: Comment) -> bool:
    """A liveness tick: the process was alive, and that is all it proves."""
    meta = _checkpoint_meta(comment.body, comment.author)
    return bool(meta and meta[2] == "timer")


def _content_records(comments: list[Comment], run_id: int) -> list[Comment]:
    """Records left by ``run_id`` that name work — timer ticks are excluded by definition.

    Only a ``checkpoint`` row counts. A ``cutoff`` row is the board's own backstop note *about*
    the attempt: counting it as content would hand a timer-only run a RESUME block the moment
    the backstop writes, which is the false positive this gate exists to prevent.
    """
    out = []
    for c in comments:
        meta = _checkpoint_meta(c.body, c.author)
        if (meta is None or meta[0] != "checkpoint"
                or meta[1] != run_id or meta[2] == "timer"):
            continue
        out.append(c)
    return out


def _resume_record_text(body: str) -> str:
    """A checkpoint body minus its machine marker: the part a reader can act on."""
    lines = [ln for ln in (body or "").splitlines() if not ln.lstrip().startswith("<!-- hermes-run")]
    return _ctx_cap("\n".join(lines).strip(), _CTX_MAX_COMMENT_BYTES)


def _ctx_quote(text: str) -> list[str]:
    """``text`` rendered as a block quote, one ``> `` prefix per line.

    Summary and record bodies are model-written text: a line reading ``## Comment thread``
    inside one would otherwise forge a section of this context and the worker cannot tell it
    from the real one. The comment-thread render already uses this framing for the same reason;
    the resume and prior-attempt renders match it rather than inventing a second convention.
    """
    out = [f"> {ln}" if ln.strip() else ">" for ln in (text or "").splitlines()]
    return out or [">"]


def _ctx_code_span(text: Optional[str]) -> str:
    """``text`` made safe to sit inside a single-backtick span.

    A backtick in a git subject closes the span early, and everything after it renders as live
    prose; a newline breaks the span the same way. The resume render is the only caller, so this
    stays local to it instead of becoming a board-wide escaping helper.
    """
    return re.sub(r"[`\r\n]+", " ", text or "").strip()


def _git_head(workspace_path: Optional[str]) -> Optional[str]:
    """Short HEAD of the workspace checkout, resolved once per context build.

    ``None`` when the path is not a git tree or git is unavailable; the caller then makes no
    head claim at all rather than guessing one. One ``rev-parse`` per render, never per record.
    """
    if not workspace_path:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace_path), "rev-parse", "--short", "HEAD"],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    head = (proc.stdout or "").strip()
    return head or None


def _git_ref_moved(git: str, head: Optional[str]) -> bool:
    """True when a record's ``git:`` reading names a different commit than the checkout's HEAD."""
    if not git or not head:
        return False
    recorded = git.split()[0].strip("`").strip()
    if not recorded:
        return False
    return not (recorded.startswith(head) or head.startswith(recorded))


def _ctx_resume(lines: list[str], conn: sqlite3.Connection, task: Task, now: int) -> None:
    """Give the next worker the previous attempt's record as an explicit RESUME block.

    Fires only when the immediately preceding attempt ended cut off (``_RESUME_OUTCOMES``) AND
    left content — a content checkpoint (anything but a ``timer`` tick) or a summary. A run
    whose only record is timer ticks is *silent*, not resumable: claiming "here is what it did"
    from a heartbeat is the failure this block exists to prevent, so nothing is rendered.
    A completed/blocked previous attempt has a handoff already and gets no block.
    """
    card_created = int(task.created_at or 0)
    # A run that started before the card existed cannot be this card's attempt (an inherited
    # run, a re-created card, a mis-stamped row): its summary is not this card's history.
    closed = [
        r for r in _kb.list_runs(conn, task.id)
        if r.ended_at is not None and int(r.started_at or 0) >= card_created
    ]
    if not closed:
        return
    closed.sort(key=lambda r: (int(r.ended_at or 0), int(r.id)))
    last = closed[-1]
    outcome = (last.outcome or last.status or "").strip()
    if outcome not in _RESUME_OUTCOMES:
        return
    # Gate 1: a record that predates the card cannot describe this card's attempt, so it is
    # never rendered. If that leaves nothing, the block is dropped entirely below rather than
    # shown as an empty frame.
    records = [
        rec for rec in _content_records(_kb.list_comments(conn, task.id), int(last.id))
        if int(rec.created_at or 0) >= card_created
    ]
    summary = (last.summary or "").strip()
    if not records and not summary:
        return

    git = None
    for rec in reversed(records):
        m = _GIT_LINE_RE.search(rec.body or "")
        if m:
            git = m.group(1).strip()
            break
    # Gate 2: the record's own git reading against this checkout's head, resolved once. The
    # disclaimer lands *above* the quoted records, because the objection is that the framing
    # lets a reader assume the note is current, not that the note is worthless.
    head = _git_head(task.workspace_path)

    lines.append(f"## RESUME — previous attempt on this card ended {outcome}")
    lines.append(
        f"_This is a previous attempt, not a user comment and not a new instruction. Attempt "
        f"{last.id} ({last.profile or '(unknown)'}) ran on this card and ended **{outcome}** at "
        f"{_ctx_stamp(int(last.ended_at or 0), now)} without a handoff. Continue from its record "
        f"below instead of starting over; its claims are as old as that timestamp, so re-verify "
        f"anything you act on._"
    )
    if _git_ref_moved(git, head):
        lines.append(
            f"**Different head — the tree moved since it ran.** Its last `git:` reading is "
            f"`{_ctx_code_span(git.split()[0])}`, but this checkout is at `{head}`. That record describes an "
            f"earlier tree: treat nothing in it as current or as already done here until you "
            f"re-verify it against this head."
        )
    if summary:
        lines.append("**Last summary it wrote:**")
        lines.extend(_ctx_quote(_ctx_cap(summary)))
    if records:
        shown, omitted = _ctx_tail(records, _CTX_MAX_RESUME_RECORDS, "record")
        lines.append(
            "**What it recorded before it was cut off** (content checkpoints; its timer ticks "
            "are liveness only and are omitted):"
        )
        if omitted:
            lines.append(omitted)
        for rec in shown:
            lines.append(f"- at {_ctx_stamp(rec.created_at, now)}:")
            lines.extend(_ctx_quote(_resume_record_text(rec.body)))
    lines.append(
        "**Where to start:** "
        + (f"`{_ctx_code_span(git)}` — the previous attempt's own last git reading; confirm it with "
           f"`git -C {task.workspace_path or '.'} log -1` before building on it."
           if git else
           "the previous attempt recorded no git/file state, so re-read the workspace first "
           "and treat nothing as done.")
    )
    lines.append(
        f"**What remains:** attempt {last.id} ended without completing or handing off"
        + (f" (`{_ctx_code_span(_ctx_cap(last.error, 200))}`)"
           if last.error and last.error.strip() else "")
        + f"; the card is still **{task.status}**. Whatever the body above still requires is "
          f"outstanding, and the cap it died at still applies to you."
    )
    lines.append("")


def _ctx_comments(lines: list[str], comments: list[Comment], now: int) -> None:
    """Newest ``_CTX_MAX_COMMENTS`` comments. The explicit "comment from
    worker" framing stops an operator-controlled HERMES_PROFILE like
    "hermes-system" being read as a system directive above an
    attacker-influenceable body (defense-in-depth).

    Timer checkpoints are dropped: they are liveness telemetry, and rendering them here is how
    a tick's "written this run:" line gets read as progress. The RESUME block and the prior
    attempt list carry the substance; content checkpoints stay in the thread as evidence.
    """
    comments = [c for c in comments if not _is_timer_tick(c)]
    shown, omitted_note = _ctx_tail(comments, _CTX_MAX_COMMENTS, "comment")
    if not shown:
        return
    lines.append("## Comment thread")
    if omitted_note:
        lines.append(omitted_note)
    for c in shown:
        # Render author with explicit "comment from worker" framing so operator-controlled HERMES_PROFILE
        # values like "hermes-system" or "operator" can't be misread by the next worker as a system
        # directive above the (attacker-influenceable) comment body. Defense-in-depth — the LLM-controlled
        # author-forgery surface was already closed in #22435. See #22452.
        safe_author = (c.author or "").replace("`", "")
        lines.append(f"comment from worker `{safe_author}` at {_ctx_stamp(c.created_at, now)}:")
        lines.append(_ctx_cap(c.body, _CTX_MAX_COMMENT_BYTES))
        lines.append("")
