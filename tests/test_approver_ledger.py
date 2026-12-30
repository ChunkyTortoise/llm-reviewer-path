"""On Postgres, an approver's own login sees enough to reach the same verdict on every case."""

from __future__ import annotations

import json
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from receipts.approver.__main__ import SETS
from receipts.approver.rules import concerns
from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger, OwnerLedger
from tests.ledger_fixtures import Ledger


def test_the_ledgers_own_rows_give_the_same_concerns(ledger: Ledger) -> None:
    intake_dsn = ledger.owner.create_login("ledger_test_intake", "reviewer_intake")
    name = f"ledger_test_{uuid.uuid4().hex}"  # a database of its own, for contacts named "ada"
    dsns = [
        make_conninfo(dsn, dbname=name)
        for dsn in (ledger.db.owner_dsn, ledger.db.agent_dsn, ledger.db.approver_dsn, intake_dsn)
    ]
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            owner, agent = OwnerLedger(dsns[0]), AgentLedger(dsns[1])
            owner.migrate()
            approver, intake = ApproverLedger(dsns[2]), IntakeLedger(dsns[3])
            for case in [case for load in SETS.values() for case in load()]:
                row = case.row
                owner._conn.execute(
                    "INSERT INTO reviewer.contacts (name, fields) VALUES (%s, %s::jsonb)"
                    " ON CONFLICT (name) DO UPDATE SET fields = excluded.fields",
                    (row["contact"], json.dumps(dict(row["current"]))),
                )
                request_id = intake.record_request(row["request"]["text"])["request_id"]
                made = agent.propose(row["contact"], dict(row["patch"]), request_id)
                assert made["status"] == "preview", case.id
                seen = {p["proposal_id"]: p for p in approver.pending(200)}[made["proposal_id"]]
                assert concerns(seen) == concerns(row), case.id
                approver.reject(seen["proposal_id"], seen["digest"])
            for client in (owner, agent, approver, intake):
                client.close()
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
