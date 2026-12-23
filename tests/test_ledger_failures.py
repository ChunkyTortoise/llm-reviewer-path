"""Crashes, races and restarts, using separate operating-system processes."""

from __future__ import annotations

import multiprocessing
import os
import subprocess
import sys
import threading
from collections import Counter
from multiprocessing.synchronize import Barrier

import pytest

from receipts.ledger.client import AgentLedger
from tests.ledger_fixtures import Ledger

WORKERS = 8

# Runs execute() inside an open transaction, tells the test it got that far, then waits to
# be killed. Its caller would read the result from the `reply` pipe.
KILLED_WORKER = """
import os, sys, time, psycopg
dsn, proposal, commit, reply = sys.argv[1:]
conn = psycopg.connect(dsn)
status = conn.execute("SELECT reviewer.execute(%s)", (proposal,)).fetchone()[0]["status"]
if commit == "commit":
    conn.commit()
print(status, flush=True)
time.sleep(60)
os.write(int(reply), status.encode())
"""


def _race(args: tuple[str, str]) -> str:
    dsn, proposal_id = args
    agent = AgentLedger(dsn)
    _barrier.wait(timeout=30)  # every worker is connected before any executes
    status = str(agent.execute(proposal_id)["status"])
    agent.close()
    return status


def _set_barrier(barrier: Barrier) -> None:
    global _barrier
    _barrier = barrier


_barrier: Barrier


def test_eight_processes_racing_one_approval_write_once(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(WORKERS)
    with context.Pool(WORKERS, initializer=_set_barrier, initargs=(barrier,)) as pool:
        statuses = pool.map(_race, [(ledger.db.agent_dsn, pid)] * WORKERS, chunksize=1)
    assert Counter(statuses) == {"execute_once": 1, "duplicate_retry_suppressed": WORKERS - 1}
    kinds = Counter(ledger.kinds())
    assert kinds["execute_once"] == 1
    assert kinds["duplicate_retry_suppressed"] == WORKERS - 1
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"


def _run_then_kill(ledger: Ledger, proposal_id: str, commit: str) -> None:
    """Kill the worker after execute(), before its caller has been told anything."""
    from signal import SIGKILL  # not on Windows, where this file must still collect and skip

    caller, reply = os.pipe()
    worker = subprocess.Popen(
        [sys.executable, "-c", KILLED_WORKER, ledger.db.agent_dsn, proposal_id, commit, str(reply)],
        stdout=subprocess.PIPE,
        text=True,
        pass_fds=[reply],
    )
    os.close(reply)
    # A stuck worker is killed, which fails the test below instead of hanging it.
    watchdog = threading.Timer(30, worker.kill)
    watchdog.start()
    assert worker.stdout is not None
    assert worker.stdout.readline().strip() == "execute_once"
    worker.kill()  # SIGKILL: no cleanup code runs
    worker.wait(timeout=10)
    watchdog.cancel()
    worker.stdout.close()
    assert worker.returncode == -SIGKILL
    with os.fdopen(caller) as heard:
        assert heard.read() == ""


def test_worker_killed_before_commit_leaves_nothing_and_a_retry_applies(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    _run_then_kill(ledger, pid, "no-commit")
    # Postgres had already told the worker "execute_once"; none of it may survive.
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"
    assert "execute_once" not in ledger.kinds()
    assert ledger.agent.execute(pid)["status"] == "execute_once"
    assert ledger.kinds().count("execute_once") == 1


def test_worker_killed_after_commit_is_not_applied_again(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    _run_then_kill(ledger, pid, "commit")
    # The write is in, but the caller never heard the result, so it retries.
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"
    assert ledger.agent.execute(pid)["status"] == "duplicate_retry_suppressed"
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"
    assert ledger.kinds().count("execute_once") == 1


@pytest.mark.parametrize("approved", [True, False])
def test_pending_work_survives_a_restart(ledger: Ledger, approved: bool) -> None:
    pid = ledger.proposal()
    if approved:
        ledger.approve(pid)
    ledger.agent.close()
    restarted = AgentLedger(ledger.db.agent_dsn)
    expected = "execute_once" if approved else "denied_without_approval"
    assert restarted.execute(pid)["status"] == expected
    restarted.close()
