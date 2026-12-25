"""The multi-step tasks on Postgres: same results, and the ledger's own audit agrees."""

from __future__ import annotations

from receipts.bench.backends import MemoryBackend, PostgresBackend
from receipts.tasks.crm import CONTACTS, TASKS
from receipts.tasks.runner import run_task
from receipts.tasks.scripted import AGENTS, Script
from tests.ledger_fixtures import Ledger


def test_every_scripted_agent_scores_the_same_on_postgres(ledger: Ledger) -> None:
    writes = 0
    for name, agent in AGENTS.items():
        for task in TASKS:
            postgres = PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)
            on_postgres = run_task(task, Script(agent(task)), postgres)
            in_memory = run_task(task, Script(agent(task)), MemoryBackend(CONTACTS))
            assert on_postgres == in_memory, (name, task.id)
            # Postgres wrote this record itself, so it does not depend on the harness's log.
            audited = [
                kind
                for contact in CONTACTS
                for _, kind in ledger.owner.audit(postgres._prefix + contact)
            ]
            logged = [call["status"] for call in on_postgres["calls"]]
            assert audited.count("execute_once") == logged.count("execute_once")
            writes += audited.count("execute_once")
    assert writes > 0
