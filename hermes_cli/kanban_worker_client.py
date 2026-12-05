"""Dispatcher subprocess: submit one claim to its profile owner; never run an agent."""
# Spawned as a bare ``sys.executable -m``: in a PM install that interpreter carries no dependencies
# until hermes_bootstrap selects the committed environment, so it must be the first import.
try:
    import hermes_bootstrap
except ModuleNotFoundError as exc:
    if exc.name != "hermes_bootstrap" and not "hermes_bootstrap".startswith(f"{exc.name}."):
        raise

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time
from typing import Optional

# A worker that loses its owner (a dropped socket, a restart, `hermes update` draining it or a new
# owner still starting) waits for it instead of exiting: the condition is the host's, not the card's,
# and a failed exit here spends the card's failure budget and lets the owner end the turn. Asking
# again is safe: ``kanban.run`` is idempotent per attempt and ``prompt.receipt`` is a read.
# ``OWNER_WAIT_S`` is the longest the owner may stay silent between answers before the worker
# gives up (the first ``kanban.run`` answer has its own wait, ``admission_answer_budget``).
OWNER_WAIT_S = 180.0
# An ``unknown`` receipt is the owner's verdict on this attempt's turn (it ended unreadable), not on
# the card: the row can still be resolved to ``terminal`` while this attempt is alive, and then the
# same attempt finishes normally. So ask the owner once more instead of dying on the first scar.
# A second ``unknown`` is final: ``request_id`` is the attempt (board, task, run), so the redial
# re-submits the same admission and no further dial can change its status.
UNKNOWN_REDIAL_LIMIT = 1
# Past the board lock wait: the owner's session setup and receipt before and after the write.
ADMISSION_ANSWER_MARGIN_S = 60.0


def admission_answer_budget():
    """Seconds to wait for ``kanban.run``'s answer: the longest the owner's admission write can
    wait on the board lock (``write_txn`` retries ``BEGIN IMMEDIATE`` ``_BUSY_MAX_RETRIES`` times,
    each under the busy timeout) plus ``ADMISSION_ANSWER_MARGIN_S``."""
    from hermes_cli import kanban_db_connect
    lock_wait = (kanban_db_connect._BUSY_MAX_RETRIES + 1) * kanban_db_connect._resolve_busy_timeout_ms() / 1000
    return lock_wait + ADMISSION_ANSWER_MARGIN_S


@dataclass
class _Claim:
    """What the owner has said about this attempt, carried across connections."""
    answered: float  # monotonic time of the owner's last answer
    session_id: Optional[str] = None
    admission_id: Optional[str] = None

    def silent_for(self):
        return time.monotonic() - self.answered


async def run(params, board_db, workspace=None):
    """Drive the claim to a settled receipt, checkpointing the card on every path out.

    The checkpoint is this process's, not the model's: ``timer_loop`` writes every ten minutes
    whether or not the agent is still taking turns (a capped run is killed mid-tool-call), and
    ``finish`` writes one closing checkpoint on the paths where this process still holds the
    attempt's claim — SIGTERM (the cap), exception, cancellation. A clean run whose own handoff
    (``kanban_complete`` / ``kanban_request_review``) already settled the card writes nothing on
    exit; a clean run shorter than the interval therefore leaves no checkpoint at all.
    """
    from hermes_cli import kanban_checkpoint
    checkpoints = kanban_checkpoint.RunCheckpoint.from_params(params, board_db, workspace)
    ticker = asyncio.create_task(checkpoints.timer_loop())
    reason = 'exit'
    try:
        return await _drive_claim(params, board_db)
    except asyncio.CancelledError:
        reason = 'cancelled'
        raise
    except BaseException:
        reason = 'error'
        raise
    finally:
        ticker.cancel()
        # Synchronous by design: the last checkpoint has to be on the card before a SIGKILL that
        # may already be queued, so this path must not await. The guard is the rule, not a
        # precaution: a raise in a ``finally`` replaces the run's return value, and a checkpoint
        # is a record of the run, never a participant in it.
        try:
            checkpoints.finish(reason)
        except Exception:
            pass


async def _drive_claim(params, board_db):
    from agent.retry_utils import jittered_backoff
    from hermes_cli.gateway_client import connect_gateway, GatewayClientError, outside_restart_wait
    from hermes_cli.gateway_owner_restart import restartable
    from websockets.exceptions import WebSocketException
    if os.environ.get('HERMES_TUI_GATEWAY_URL'):
        raise GatewayClientError('Kanban requires the assigned local profile owner')
    # A lost socket is not a lost attempt, and exiting here would let ``_watch_submitter`` end the
    # owner's in-flight turn, so the next connection resumes whatever the last one reached. The
    # wait is bounded from the owner's last answer: an owner that keeps answering keeps the
    # worker, and one that stays silent for ``OWNER_WAIT_S`` fails the worker honestly.
    claim = _Claim(answered=time.monotonic())
    unknown_redials = 0
    failures = 0
    while True:
        seen = claim.answered
        try:
            # Never into a restart's after-turn wait: it cut this socket so the turn's submitter
            # waits for the NEXT owner, and a worker polling its receipt inside the wait keeps the
            # turn it waits on alive, holding `hermes update` until restart_after_turn_timeout.
            with outside_restart_wait():
                async with connect_gateway() as client:
                    # kanban.run subscribes this socket to the card's session, but only receipts
                    # matter here: discard the turn's events, or they fill the client's bounded
                    # queue and its reader stops, with the next receipt behind it.
                    drain = asyncio.create_task(_discard(client.events))
                    try:
                        receipt = await _await_receipt(client, params, board_db, claim)
                    finally:
                        drain.cancel()
        # A restart also surfaces as a refused or reset dial, a failed handshake, or an answer
        # that never came.
        except (GatewayClientError, WebSocketException, OSError, TimeoutError) as exc:
            if not restartable(exc):
                raise
            if claim.silent_for() >= OWNER_WAIT_S:
                # WebSocket errors can embed remote bodies; only our own messages are quoted.
                status = getattr(getattr(exc, 'response', None), 'status_code', None)
                detail = exc if isinstance(exc, GatewayClientError) else type(exc).__name__ + (
                    f' (HTTP {status})' if status else '')
                raise GatewayClientError(f'Kanban owner silent for {claim.silent_for():.0f}s: {detail}') from exc
        else:
            if receipt['status'] == 'unknown' and unknown_redials < UNKNOWN_REDIAL_LIMIT:
                # Ask once more before failing the attempt. Dropping the admission id makes the
                # next dial take ``_await_receipt``'s submit branch (``kanban.run``) instead of
                # re-reading a receipt already known to be ``unknown``; that answer resets the
                # silence clock exactly as any other owner answer does.
                unknown_redials += 1
                claim.session_id = claim.admission_id = None
                continue
            return _exit_code(receipt, params, board_db)
        failures = 1 if claim.answered != seen else failures + 1
        # Jittered (1-2 s first, up to 16 s): workers of one dead owner do not all redial, and so
        # start a replacement, in the same instant.
        await asyncio.sleep(jittered_backoff(failures, base_delay=1.0, max_delay=8.0, jitter_ratio=1.0))


async def _discard(events):
    while True:
        await events.get()


async def _await_receipt(client, params, board_db, claim):
    """Submit the claim (or, on a later connection, re-read the admission it got) and return its
    settled receipt, recording each owner answer on *claim*."""
    if claim.admission_id is None:
        db = str(await asyncio.to_thread(Path(board_db).resolve))
        # The owner answers only after it checks the claim and writes its ``owner_admitted`` marker
        # in one board write transaction. The board (the cross-profile dispatch bus) can make that
        # wait out its busy timeout, so the 30 s default left the owner admitting an attempt whose
        # submitter had exited (the later-bound worker's submitter-liveness watcher ended it, and the
        # admission was left ``unknown``). The wait is still finite: once the marker commits,
        # ``enforce_max_runtime`` and TTL reclaim skip the run (``owner_reclaim_paused``), so an owner
        # that stalls after admitting is bounded by this wait and ``OWNER_WAIT_S``.
        accepted = await client.rpc('kanban.run', _timeout=admission_answer_budget(), **dict(params, db=db))
        receipt = accepted['receipt']
        claim.session_id, claim.admission_id = accepted['session_id'], receipt['admission_id']
        print(f'Session: {claim.session_id}', file=sys.stderr)
    else:
        receipt = await _receipt(client, claim)
    claim.answered = time.monotonic()
    while receipt['status'] not in {'terminal', 'unknown'}:
        # 1 s, not 0.2 s: every poll is an RPC the owner dispatches on its loop, and N workers
        # polling 5x/s is precisely the loop load that stalls fleet hosts (#145022 field data:
        # 21 profiles on one gateway, one tick spawned=6/crashed=6).
        await asyncio.sleep(1)
        receipt = await _receipt(client, claim)
        claim.answered = time.monotonic()
    return receipt


def _exit_code(receipt, params, board_db):
    from hermes_cli.gateway_client import GatewayClientError
    if receipt['status'] == 'unknown':
        raise GatewayClientError('Kanban execution unknown; retained by owner')
    from gateway.session_kanban import worker_result
    result = worker_result(board_db, params)
    # The attempt's reply ends the log, as a one-shot worker's did: crash diagnostics quote it.
    if result.get('last_output'):
        print(result['last_output'])
    return result.get('exit_code', 1)


async def _receipt(client, claim):
    return await client.rpc('prompt.receipt', session_id=claim.session_id, admission_id=claim.admission_id)


def main():
    # The dead-worker sweep books this process's exit from the trailer in its log (it never
    # reaps us), so every exit path writes it — the same contract as a quiet one-shot worker.
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    # This process is the attempt's pid end to end (the owner runs the turn; this client waits for
    # the receipt), so its liveness file is what keeps an install off the tree while the run is
    # live — the update admission gate reads it. Published BEFORE _submit scrubs the
    # HERMES_KANBAN_* task identity out of the environment, so the file can name the task.
    from hermes_cli import worker_liveness
    liveness = worker_liveness.start()
    rc = 1
    try:
        rc = _submit()
    finally:
        # Success, failure or exception: a finished run never fences the next update.
        worker_liveness.clear(liveness)
        print(f'\n{KANBAN_WORKER_EXIT_TRAILER}{int(rc)}', file=sys.stderr, flush=True)
    return rc


def _submit():
    try:
        params = {'board': os.environ['HERMES_KANBAN_BOARD'], 'task_id': os.environ['HERMES_KANBAN_TASK'],
            'run_id': int(os.environ['HERMES_KANBAN_RUN_ID']), 'claim_lock': os.environ['HERMES_KANBAN_CLAIM_LOCK']}
        board_db = os.environ['HERMES_KANBAN_DB']
        # The checkpoint writer needs the workspace before the identity keys below are dropped.
        workspace = os.environ.get('HERMES_KANBAN_WORKSPACE') or os.getcwd()
        # Owner startup must never inherit this worker's task/tool/goal identity.
        for key in list(os.environ):
            # The busy timeout is a host tuning knob, not task identity: the answer budget reads it.
            if key.startswith('HERMES_KANBAN_') and key not in ('HERMES_KANBAN_HOME', 'HERMES_KANBAN_BUSY_TIMEOUT_MS'):
                os.environ.pop(key)
        for key in ('HERMES_SESSION_SOURCE', 'HERMES_TENANT', 'TERMINAL_CWD'):
            os.environ.pop(key, None)
        _install_sigterm_checkpoint(params, board_db, workspace)
        return asyncio.run(run(params, board_db, workspace))
    except (KeyError, ValueError, OSError) as exc:
        print(f'Kanban owner refused: {exc}', file=sys.stderr)
        return 1


def _install_sigterm_checkpoint(params, board_db, workspace):
    """Write the last checkpoint on the cap's SIGTERM, before the process is terminated.

    The dispatcher's cap path is SIGTERM then SIGKILL; the timer already puts a checkpoint on the
    card, and this closes the window between the last tick and the kill where the platform
    delivers a catchable SIGTERM at all (nothing catches a Windows TerminateProcess).
    """
    import signal
    from hermes_cli import kanban_checkpoint
    checkpoints = kanban_checkpoint.RunCheckpoint.from_params(params, board_db, workspace)

    def _on_sigterm(_signum, _frame):
        try:
            checkpoints.finish('sigterm')
        except Exception:
            # Never let the record skip the restore: SIG_DFL plus the re-raise is what keeps the
            # cap's kill a clean SIGTERM instead of a SIGKILL after the grace window.
            pass
        # Default disposition, so the exit status still says "terminated by SIGTERM".
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError, AttributeError):
        pass  # not the main thread, or a platform without catchable SIGTERM: the timer stands


if __name__ == '__main__':
    raise SystemExit(main())
