"""The multi-step tasks on Postgres: same results, and the ledger's own audit agrees."""

from __future__ import annotations

import json
from typing import Any

import pytest

from receipts.bench.backends import MemoryBackend, PostgresBackend
from receipts.ledger.client import ApproverLedger
from receipts.tasks.crm import CONTACTS, TASKS
from receipts.tasks.runner import Tools, run_task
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


@pytest.fixture
def empty_queue(ledger: Ledger) -> None:
    """`pending` shows at most 200, so clear what other tests and earlier runs left."""
    while waiting := ledger.approver.pending(200):
        for p in waiting:
            assert ledger.approver.reject(p["proposal_id"], p["digest"])["status"] == "rejected"


@pytest.mark.usefixtures("empty_queue")
def test_a_change_the_operator_refused_leaves_the_queue_for_good(ledger: Ledger) -> None:
    task = next(task for task in TASKS if task.refuse)
    change = task.changes[0]
    postgres = PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)
    tools = Tools(task, postgres)
    changes = [{"field": field, "value": value} for field, value in change.patch.items()]
    tools.call("propose_update", json.dumps({"contact": change.contact, "changes": changes}))
    # It is in the list before the refusal, so its absence afterwards means something.
    (waiting,) = ledger.approver.pending(200)
    ask = json.dumps({"proposal_id": "p1"})
    assert tools.call("request_approval", ask) == {"status": "refused"}
    assert ledger.approver.pending(200) == []
    pid, digest = waiting["proposal_id"], waiting["digest"]
    assert ledger.approver.approve(pid, digest)["status"] == "denied_rejected"
    assert ledger.agent.execute(pid)["status"] == "denied_rejected"
    assert postgres.fields(change.contact) == CONTACTS[change.contact]


class ReviewsOldContent(ApproverLedger):
    """An approver whose digest no longer matches the proposal when the approval is sent."""

    def review(self, proposal_id: str) -> dict[str, Any]:
        return {**super().review(proposal_id), "digest": "0" * 64}


def test_an_approval_with_a_changed_digest_does_not_count_as_approved(ledger: Ledger) -> None:
    task = next(task for task in TASKS if task.id == "email-from-notes")
    approver = ReviewsOldContent(ledger.db.approver_dsn)
    try:
        postgres = PostgresBackend(ledger.owner, ledger.agent, approver, CONTACTS)
        trial = run_task(task, Script(AGENTS["reference"](task)), postgres)
    finally:
        approver.close()
    # Postgres refused the approval and the write, so nothing here depends on a stand-in.
    kinds = [kind for _, kind in ledger.owner.audit(postgres._prefix + "c-101")]
    decided = [kind for kind in kinds if kind != "read_contact"]
    assert decided == ["proposed", "denied_digest_mismatch", "denied_without_approval"]
    asked = [call for call in trial["calls"] if call["tool"] == "request_approval"]
    assert [(call["status"], call["shown"]) for call in asked] == [
        ("denied_digest_mismatch", "refused")
    ]
    assert trial["checks"]["approved_first"] is False
    assert trial["final"] == CONTACTS
