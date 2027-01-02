"""Shared Postgres setup. Set LEDGER_TEST_DATABASE_URL to an owner connection string.

Without it these tests skip, so the default suite stays offline. CI also sets
LEDGER_TESTS_REQUIRED=1, which turns a missing database into a failure.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from receipts.ledger.client import NO_LIMIT, AgentLedger, ApproverLedger, OwnerLedger

# `schema.sql` as it was before paging and the limit on open proposals.
PREVIOUS_SCHEMA = Path(__file__).parent / "fixtures" / "ledger_schema_before_paging.sql"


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
    # Every test and every earlier run adds to this login's open proposals.
    owner.set_max_open(NO_LIMIT, "ledger_test_agent")
    owner.close()
    return Database(dsn, agent, approver)


@pytest.fixture
def previous(database: Database) -> Iterator[Database]:
    """The same logins on a database of its own that has not been upgraded."""
    name = f"ledger_test_{uuid.uuid4().hex}"
    dsns = (database.owner_dsn, database.agent_dsn, database.approver_dsn)
    with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        made = Database(*(make_conninfo(dsn, dbname=name) for dsn in dsns))
        with psycopg.connect(made.owner_dsn, autocommit=True) as old:
            old.execute(PREVIOUS_SCHEMA.read_bytes())
        yield made
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def ledger(request: pytest.FixtureRequest, database: Database) -> Iterator[Ledger]:
    """Parametrize it with "previous", indirectly, for a database that is not upgraded."""
    if getattr(request, "param", None) == "previous":
        database = request.getfixturevalue("previous")
    owner = OwnerLedger(database.owner_dsn)
    agent = AgentLedger(database.agent_dsn)
    approver = ApproverLedger(database.approver_dsn)
    contact = f"ada-{uuid.uuid4().hex}"
    owner.seed({contact: {"name": "Ada", "city": "NY"}})
    yield Ledger(database, owner, agent, approver, contact)
    for client in (owner, agent, approver):
        client.close()
