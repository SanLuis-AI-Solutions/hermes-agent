# t_9128ece9 probe findings (checkpoint — no source change yet)

## 1. The fence fired on the MARKER, not the checkout-lock-only branch

`logs/agent.log` every deferred tick, 11:28:33 -> 13:17:41 (24 ticks):

    kanban dispatch: install update in progress (marker owner pid 232740);
    deferred 2|3 card(s) to a later tick and spawned none

`_update_lock_deferral()` (`hermes_cli/kanban_db_dispatch.py:2403`) emits two reason shapes:
`install update in progress (pid N)` when `read_live_update()` returned a LIVE holder, and
`install update in progress (its processes still hold the checkout)` when the holder is None and
`checkout_lock_held()` alone fired. The log carries `marker owner pid 232740`, so the MARKER
predicate fired. Deferring on `checkout_lock_held()` alone would not have fixed this freeze.

## 2. pid 232740 was a KANBAN WORKER

    logs/gateway.log:6252  2026-11-28 13:20:16,653 INFO gateway.run:
      kanban dispatcher: reaped 1 zombie worker(s), pids=[232740]

Live 11:27:24 -> ~13:20:16 (1h52m). Every dispatch tick in that window deferred the board.

## 3. The same pid wrote the checkout lock and never released it

    .git/hermes-update.lock  (mtime 11:27:26, unchanged for the whole run)
    232740
    1795886846
    ct:1795886844.882

Line 1 pid, line 2 acquire epoch (11:27:26), line 3 `ct:` = the pid's creation time (11:27:24.882),
i.e. `_identity_line()`. That is `UpdateLock`'s publication shape (`update_lock.py:_claim_marker`
for the marker, `acquire_checkout` for this file). A worker that takes the update fence at launch
publishes exactly these bytes, and nothing rewrote or released them until the process died.

## 4. After the death, the lingering file is FREE and the marker was reclaimed on read

`probe_lock.py` at 13:43 (pinned venv interpreter), after the 13:20 reap:

    body                    : ['232740', '1795886846', 'ct:1795886844.882']
    checkout_lock_held(root): False      <- kernel byte probe: nobody holds it
    marker exists           : False      <- the read reclaimed the dead marker
    read_live_update        : None
    _update_lock_deferral() : None
    pid alive               : False (tasklist: no such task)

So: (a) `checkout_lock_held()` is a byte probe, not a file test (`update_lock.py:1409`,
`_try_shared_lock:1052`) — a lingering lock file with a dead pid is FREE, so the file alone did not
freeze the board; (b) while the worker was alive the marker was CORRECTLY live
(`_incarnation:317` answers False only for `not world.alive(pid)`), so this is not a dead-marker
misread either.

## Conclusion so far

The freeze is a live worker holding the shared UPDATE marker (and the checkout lock) for the life of
its run, with the dispatcher unable to distinguish "a run I launched" from "an install update".
Both signals are worker-held; the marker is the one that fired. Fix shape (a) of the card is right,
but it must disambiguate the MARKER, not only the checkout lock.

## Open — resume here

1. Pin the exact launch-path writer whose hold lasts the run: `venv_sync.py:494/514/557`
   (`UpdateLock(install_root=root, checkout_first=False)` + `acquire_checkout`, released in
   `finally`), `source_completion.py:75` (`UpdateLock(install_root=root)`), and
   `_early_recovery.py:1024/1028` (`_acquire_checkout`; `_checkout_custody` releases in `finally`).
   The bytes in §3 prove which pid held it and for how long; the `finally` that never ran (or the
   deliberate hold) is not yet named.
2. Choose the minimal disambiguation; do not weaken the update fence and do not touch
   `max_in_progress`.
3. Regression test both directions (worker-held => spawn; live update marker => defer).
4. Live demo: two cards at `max_in_progress: 2`, both runs on the board.

Not done: no source change landed (the writer line is not pinned, and the card forbids guessing).
