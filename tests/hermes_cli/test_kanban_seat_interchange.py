"""Interchangeable seats: two profiles that are one capability in two places.

A configured pair ``kanban.interchangeable_assignees: [[a, b]]`` means the seats are
interchangeable for board work, so the board must not sit behind a busy or dying seat:

* a card that would be deferred because its seat is at the per-profile cap moves to the
  free partner in the same tick (assignee written to the card BEFORE the claim, because
  ``claim_task`` matches on ``expect_assignee``);
* a card that fails on one seat takes its next attempt on the partner, once — with the
  usual failure limit of 2 each seat gets one attempt, and a pair that both fail blocks
  the card instead of ping-ponging it.
"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest


@pytest.fixture()
def home_with_profiles(monkeypatch):
    """A fresh HERMES_HOME with a board DB and two interchangeable profiles."""
    test_home = tempfile.mkdtemp(prefix="kanban_seat_interchange_test_")
    for prof in ("alpha", "beta", "default"):
        os.makedirs(os.path.join(test_home, "profiles", prof), exist_ok=True)
        with open(os.path.join(test_home, "profiles", prof, "config.yaml"), "w") as fh:
            fh.write("{}\n")
    monkeypatch.setenv("HERMES_HOME", test_home)
    for mod in list(sys.modules.keys()):
        if mod.startswith("hermes_cli") or mod.startswith("hermes_state") or mod == "hermes_constants":
            del sys.modules[mod]
    from hermes_cli import kanban_db
    from hermes_cli import kanban_db_dispatch
    monkeypatch.setattr(kanban_db_dispatch, "_system_memory_sample", dict)
    yield kanban_db


def _fake_spawn(*args, **kwargs):
    return 12345


def _pair(monkeypatch, *seats):
    """Pin the configured pair (bypasses config.yaml, which these tests do not write)."""
    from hermes_cli import kanban_db_dispatch as kbd
    monkeypatch.setattr(kbd, "_interchange_pairs", lambda: [list(seats)])


def _hold(conn, kb, task_id):
    """Put a card in flight on its seat and make the worker look alive to reclaim."""
    kb.claim_task(conn, task_id, ttl_seconds=3600)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (os.getpid(), task_id))


def _events(kb, conn, task_id, kind):
    return [
        r[0] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (task_id, kind)
        )
    ]


def test_a_card_on_a_busy_seat_is_handed_to_its_idle_partner(home_with_profiles, monkeypatch):
    kb = home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    _pair(monkeypatch, "alpha", "beta")

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        busy = kb.create_task(conn, title="holding the seat", assignee="alpha")
        queued = kb.create_task(conn, title="waiting behind it", assignee="alpha")
        _hold(conn, kb, busy)

    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn, max_in_progress_per_profile=1)

    assert [s[0] for s in res.spawned] == [queued]
    assert res.spawned[0][1] == "beta", "the idle partner must take the card, not wait a tick"
    assert res.skipped_per_profile_capped == []
    with kbc.connect_closing() as conn:
        assignee = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (queued,)).fetchone()[0]
        assert assignee == "beta", "the handover must be written to the card, not just used locally"
        assert len(_events(kb, conn, queued, "seat_substituted")) == 1


def test_without_a_configured_pair_the_card_still_waits(home_with_profiles, monkeypatch):
    """No pair configured means no handover: the cap keeps its old meaning."""
    kb = home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    import hermes_cli.kanban_db_dispatch as _kbd
    monkeypatch.setattr(_kbd, "_interchange_pairs", lambda: [])

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        busy = kb.create_task(conn, title="holding the seat", assignee="alpha")
        queued = kb.create_task(conn, title="waiting behind it", assignee="alpha")
        _hold(conn, kb, busy)

    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn, max_in_progress_per_profile=1)
        assignee = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (queued,)).fetchone()[0]

    assert res.spawned == []
    assert [c[0] for c in res.skipped_per_profile_capped] == [queued]
    assert assignee == "alpha"


def test_a_failed_card_takes_its_next_attempt_on_the_partner(home_with_profiles, monkeypatch):
    kb = home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    _pair(monkeypatch, "alpha", "beta")

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        card = kb.create_task(conn, title="dies on its seat", assignee="alpha")
        kbd._record_task_failure(conn, card, "worker exited", outcome="crashed", failure_limit=2)
        assignee = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (card,)).fetchone()[0]
        events = _events(kb, conn, card, "seat_failed_over")

    assert assignee == "beta"
    assert len(events) == 1


def test_the_second_failure_blocks_instead_of_bouncing_back(home_with_profiles, monkeypatch):
    """Each seat gets one attempt; a pair that both fail must stop, not ping-pong."""
    kb = home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    _pair(monkeypatch, "alpha", "beta")

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        card = kb.create_task(conn, title="dies twice", assignee="alpha")
        kbd._record_task_failure(conn, card, "first", outcome="crashed", failure_limit=2)
        kbd._record_task_failure(conn, card, "second", outcome="crashed", failure_limit=2)
        row = conn.execute("SELECT assignee, status FROM tasks WHERE id = ?", (card,)).fetchone()
        swaps = _events(kb, conn, card, "seat_failed_over")

    assert row["assignee"] == "beta", "the second failure must not send it back"
    assert row["status"] == "blocked"
    assert len(swaps) == 1


def test_a_blocked_card_never_changes_hands(home_with_profiles, monkeypatch):
    """A row already out of the queue must not have its assignee rewritten."""
    kb = home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    _pair(monkeypatch, "alpha", "beta")

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        card = kb.create_task(conn, title="already parked", assignee="alpha")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (card,))
        kbd._record_task_failure(conn, card, "noise", outcome="crashed", failure_limit=2)
        row = conn.execute("SELECT assignee, status FROM tasks WHERE id = ?", (card,)).fetchone()
        swaps = _events(kb, conn, card, "seat_failed_over")

    assert row["assignee"] == "alpha", "a blocked card must keep its seat"
    assert swaps == [], "no handover event may claim a move that did not happen"


def test_the_pair_is_read_from_config_and_malformed_entries_are_ignored(monkeypatch):
    from hermes_cli import kanban_db_dispatch as kbd
    import hermes_cli.config as hcfg
    monkeypatch.setattr(hcfg, "load_config_readonly", lambda: {"kanban": {
        "interchangeable_assignees": [["claudebot", "lunabot"], ["solo"], "x", ["dup", "DUP"], [" a ", "b"]],
    }})
    assert kbd._interchange_pairs() == [["claudebot", "lunabot"], ["a", "b"]]
    assert kbd._seat_partner("LunaBot", kbd._interchange_pairs()) == "claudebot"
    assert kbd._seat_partner("claudebot", kbd._interchange_pairs()) == "lunabot"
    assert kbd._seat_partner("codingboss", kbd._interchange_pairs()) is None
