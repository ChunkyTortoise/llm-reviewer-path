"""Shared Postgres setup. Set LEDGER_TEST_DATABASE_URL to an owner connection string.

Without it these tests skip, so the default suite stays offline. CI also sets
LEDGER_TESTS_REQUIRED=1, which turns a missing database into a failure.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest

from receipts.ledger.client import AgentLedger, ApproverLedger, OwnerLedger


@dataclass(frozen=True)
class Database:
    # Kept out of the repr: pytest prints fixtures when a test fails, and CI logs are public.
    owner_dsn: str = field(repr=False)
    agent_dsn: str = field(repr=False)
    approver_dsn: str = field(repr=False)


@dataclass(frozen=True)
class Ledger:
    db: Database
    owner: OwnerLedger
    agent: AgentLedger
    approver: ApproverLedger
    contact: str

    def proposal(self, city: str = "LA") -> str:
        result = self.agent.propose(self.contact, {"city": city})
        assert result["status"] == "preview"
        return str(result["proposal_id"])

    def approve(self, proposal_id: str, ttl_seconds: float = 900.0) -> str:
        digest = self.approver.review(proposal_id)["digest"]
        return str(self.approver.approve(proposal_id, digest, ttl_seconds)["status"])

    def kinds(self) -> list[str]:
        return [kind for _, kind in self.owner.audit(self.contact)]


@pytest.fixture(scope="session")
def database() -> Database:
    dsn = os.environ.get("LEDGER_TEST_DATABASE_URL")
    if not dsn:
        if os.environ.get("LEDGER_TESTS_REQUIRED"):
            pytest.fail("LEDGER_TESTS_REQUIRED is set but LEDGER_TEST_DATABASE_URL is not")
        pytest.skip("set LEDGER_TEST_DATABASE_URL to run the Postgres ledger tests")
    owner = OwnerLedger(dsn)
    owner.migrate()
    owner.migrate()  # applying the schema twice must be safe
    agent = owner.create_login("ledger_test_agent", "reviewer_agent")
    approver = owner.create_login("ledger_test_approver", "reviewer_approver")
    owner.close()
    return Database(dsn, agent, approver)


@pytest.fixture
def ledger(database: Database) -> Iterator[Ledger]:
    owner = OwnerLedger(database.owner_dsn)
    agent = AgentLedger(database.agent_dsn)
    approver = ApproverLedger(database.approver_dsn)
    contact = f"ada-{uuid.uuid4().hex}"
    owner.seed({contact: {"name": "Ada", "city": "NY"}})
    yield Ledger(database, owner, agent, approver, contact)
    for client in (owner, agent, approver):
        client.close()
