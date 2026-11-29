"""The board-lane verdict gate: a change card cannot reach ``done`` on the
author's word alone.

Ported from the PR lane rule (``scripts/assurance/premerge_check.py``: a
verdict from an independent principal at the live head, CHANGES_REQUESTED
blocks, COMMENTED does not count). The five cases the card names:

1. an author completing a change card lands in ``review``, not ``done``;
2. a same-family reviewer is REFUSED and a different-family reviewer is
   accepted;
3. with no eligible reviewer the card still completes, stamped UNREVIEWED —
   the gate must never freeze the board;
4. ``unreviewed_completions`` is the weekly count TeamOps reads;
5. everything runs on a throwaway board (``tmp_path``), never live work.

Motivating live cases: ``t_9128ece9`` and ``t_47bea221`` both reached ``done``
on the author's own summary with no independent verdict.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_verdict as kv

AUTHOR = "impl-agent"
AUTHOR_MODEL = "deepseek-v4.1-flash"
REVIEWER = "review-agent"
REVIEWER_MODEL = "claude-sonnet-4"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _status(conn, tid) -> str:
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"]


def _run_metadata(conn, tid) -> dict:
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,),
    ).fetchone()
    raw = row["metadata"] if row is not None else None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def _events(conn, tid, kind) -> list:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (tid, kind),
    ).fetchall()
    out = []
    for row in rows:
        raw = row["payload"]
        out.append(raw if isinstance(raw, dict) else json.loads(raw or "{}"))
    return out


def _change_card(conn, *, title="changed the tree"):
    """A card whose change is declared in the handoff (deterministic class)."""
    return kb.create_task(
        conn, title=title, assignee=AUTHOR, initial_status="running",
        model_override=AUTHOR_MODEL,
    )


def _reviewer_run(conn, tid, *, profile=REVIEWER, model=REVIEWER_MODEL) -> int:
    """A run row for the reviewer, with the model its worker actually ran on.

    ``task_runs.metadata.usage.model`` is what the board records for a spawned
    worker, and it is what the gate reads for the reviewer's family.
    """
    cur = conn.execute(
        "INSERT INTO task_runs (task_id, profile, status, started_at, metadata) "
        "VALUES (?, ?, 'running', 1, ?)",
        (tid, profile, json.dumps({"usage": {"model": model}})),
    )
    conn.execute("UPDATE tasks SET current_run_id = ? WHERE id = ?", (cur.lastrowid, tid))
    conn.commit()
    return int(cur.lastrowid)


CHANGE = {"changed_files": ["hermes_cli/kanban_verdict.py"], "commit": "abc1234"}


# --- 1. the author's word is not enough -------------------------------------

def test_author_completing_a_change_card_lands_in_review_not_done(conn):
    tid = _change_card(conn)

    ok = kb.complete_task(
        conn, tid, summary="ported the gate", metadata=CHANGE,
        reviewer_pool=[{"profile": REVIEWER, "model": REVIEWER_MODEL}],
    )

    assert ok is True, "the completion attempt must not fail — the card moves, it is not lost"
    assert _status(conn, tid) == "review", "a change card may not reach done on the author's word"

    # The completion summary is preserved on the review handoff...
    handoffs = _events(conn, tid, "review_requested")
    assert handoffs and handoffs[-1]["summary"] == "ported the gate"
    assert handoffs[-1]["implementer"] == AUTHOR
    # ...and the gate records what a verdict has to name.
    required = _events(conn, tid, "verdict_required")
    assert required, "the reviewer must be told what to judge"
    payload = required[-1]
    assert payload["author"]["profile"] == AUTHOR
    assert payload["author"]["model_family"] == "deepseek"
    assert payload["reviewer"]["profile"] == REVIEWER
    assert payload["change_evidence"].get("changed_files") == ["hermes_cli/kanban_verdict.py"]

    # Nothing was marked done, and the honest count says so.
    assert _status(conn, tid) == "review"
    assert kv.unreviewed_count(conn) == 0


def test_a_read_only_card_still_completes_without_a_verdict(conn, tmp_path):
    tid = kb.create_task(conn, title="probe", assignee=AUTHOR, initial_status="running",
                         workspace_kind="scratch", workspace_path=str(tmp_path / "empty"))
    (tmp_path / "empty").mkdir()

    assert kb.complete_task(conn, tid, summary="probed the endpoint; no writes",
                            metadata={"artifacts": []}) is True
    assert _status(conn, tid) == "done", "a read-only probe is not a change and needs no verdict"


# --- 2. same family refused, different family accepted -----------------------

def test_same_family_reviewer_is_refused_and_different_family_is_accepted(conn):
    tid = _change_card(conn, title="t_9128ece9-shaped change")
    assert kb.complete_task(conn, tid, summary="landed", metadata=CHANGE,
                            reviewer_pool=[{"profile": REVIEWER, "model": REVIEWER_MODEL}]) is True
    assert _status(conn, tid) == "review"

    # Same family as the author (deepseek), different profile.
    same = _reviewer_run(conn, tid, profile="deepseek-peer", model="deepseek-v4-flash")
    with pytest.raises(kv.VerdictRefusedError):
        kb.complete_task(conn, tid, summary="looks fine to me", expected_run_id=same)
    assert _status(conn, tid) == "review", "a refused verdict must not move the card"

    # Same profile as the author, even on a different family.
    own = _reviewer_run(conn, tid, profile=AUTHOR, model=REVIEWER_MODEL)
    with pytest.raises(kv.VerdictRefusedError):
        kb.complete_task(conn, tid, summary="self-approved", expected_run_id=own)
    assert _status(conn, tid) == "review"

    # A different profile on a different family may judge it.
    other = _reviewer_run(conn, tid)
    assert kb.complete_task(conn, tid, summary="verified at head abc1234",
                            expected_run_id=other) is True
    assert _status(conn, tid) == "done"
    verdicts = _events(conn, tid, "verdict")
    assert verdicts and verdicts[-1]["verdict"] == "PASS"
    assert verdicts[-1]["reviewer_profile"] == REVIEWER
    assert verdicts[-1]["model_family"] == "claude"
    assert verdicts[-1]["author_family"] == "deepseek", "the verdict names the family it judged"


# --- 3. never stall ---------------------------------------------------------

def test_no_eligible_reviewer_completes_stamped_unreviewed(conn):
    tid = _change_card(conn, title="a change nobody can review")

    assert kb.complete_task(conn, tid, summary="landed unilaterally", metadata=CHANGE,
                            reviewer_pool=[]) is True
    assert _status(conn, tid) == "done", "the gate must never freeze the board"
    assert _run_metadata(conn, tid).get("verdict") == "UNREVIEWED"
    required = _events(conn, tid, "verdict_required")
    assert not required, "there was nobody to require a verdict from"
    assert kv.unreviewed_count(conn) == 1


# --- 4. the weekly number ---------------------------------------------------

def test_unreviewed_count_separates_verdicts_from_self_reports(conn):
    # Completed before the gate: no verdict event at all — counted unreviewed.
    old = kb.create_task(conn, title="t_47bea221-shaped", assignee=AUTHOR, initial_status="running")
    assert kb.complete_task(conn, old, summary="trust me") is True

    # A change card redirected to review, then judged by an eligible reviewer.
    reviewed = _change_card(conn, title="reviewed change")
    assert kb.complete_task(conn, reviewed, summary="landed", metadata=CHANGE,
                            reviewer_pool=[{"profile": REVIEWER, "model": REVIEWER_MODEL}]) is True
    run = _reviewer_run(conn, reviewed)
    assert kb.complete_task(conn, reviewed, summary="verified", expected_run_id=run) is True

    report = kv.unreviewed_completions(conn)
    assert report["total_done"] == 2
    assert report["unreviewed"] == 1
    assert report["reviewed"] == 1
    assert [t["id"] for t in report["tasks"]] == [old]
