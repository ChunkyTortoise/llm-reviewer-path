"""Clients for the Postgres ledger in `schema.sql`, one per role.

The agent process gets a connection string that can only propose and execute; the
approver process gets one that can only review and approve. The rules live in the
database, so a bug (or a compromised agent) on this side cannot skip them.

Works on any Postgres 14+; written for Neon. Calls are single statements with no session
state, so the agent and approver can use Neon's pooled host. `OwnerLedger`
creates the schema and roles and should use the direct host.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
Fields = Mapping[str, str]


class _Client:
    def __init__(self, dsn: str) -> None:
        # Autocommit: each call is its own transaction, so a denial's audit row is
        # durable before the caller sees the denial. prepare_threshold=None keeps
        # server-side prepared statements off, which transaction pooling can break.
        self._conn = psycopg.connect(dsn, autocommit=True, prepare_threshold=None)

    def close(self) -> None:
        self._conn.close()

    def _call(self, statement: sql.SQL, *args: object) -> dict[str, Any]:
        row = self._conn.execute(statement, args).fetchone()
        assert row is not None
        result: dict[str, Any] = row[0]
        return result


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


class AgentLedger(_Client):
    """What the model's tools can reach."""

    def read_contact(self, name: str) -> dict[str, Any]:
        return self._text_call(sql.SQL("SELECT reviewer.read_contact(%s)"), name)

    def propose(self, contact: str, patch: object) -> dict[str, Any]:
        return self._text_call(
            sql.SQL("SELECT reviewer.propose(%s, %s::jsonb)"), contact, json.dumps(patch)
        )

    def execute(self, proposal_id: object) -> dict[str, Any]:
        parsed = _as_uuid(proposal_id)
        if parsed is None:
            return {"status": "unknown_proposal"}
        return self._call(sql.SQL("SELECT reviewer.execute(%s)"), parsed)

    def _text_call(self, statement: sql.SQL, *args: str) -> dict[str, Any]:
        try:
            return self._call(statement, *args)
        except (psycopg.DataError, UnicodeEncodeError):
            # Text Postgres cannot store (NUL bytes, lone surrogates) never reaches a table.
            return {"status": "invalid_input"}


class ApproverLedger(_Client):
    """What the human reviewer's tooling can reach."""

    def review(self, proposal_id: str) -> dict[str, Any]:
        return self._call(sql.SQL("SELECT reviewer.review(%s)"), uuid.UUID(proposal_id))

    def approve(self, proposal_id: str, digest: str, ttl_seconds: float = 900.0) -> dict[str, Any]:
        """Approve the exact content whose digest `review` returned."""
        return self._call(
            sql.SQL("SELECT reviewer.approve(%s, %s, make_interval(secs => %s))"),
            uuid.UUID(proposal_id),
            digest,
            ttl_seconds,
        )


class OwnerLedger(_Client):
    """Schema owner: provisioning and inspection. Never given to an agent or approver."""

    def migrate(self) -> None:
        self._conn.execute(SCHEMA_PATH.read_bytes())

    def create_login(self, name: str, group: str) -> str:
        """Create (or re-password) a login in `group` only; return its connection string."""
        others = {"reviewer_agent": "reviewer_approver", "reviewer_approver": "reviewer_agent"}
        other = others[group]
        password = secrets.token_urlsafe(24)
        exists = self._conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone()
        verb = "ALTER ROLE {} LOGIN PASSWORD {}" if exists else "CREATE ROLE {} LOGIN PASSWORD {}"
        self._conn.execute(sql.SQL(verb).format(sql.Identifier(name), sql.Literal(password)))
        self._conn.execute(
            sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(name))
        )
        self._conn.execute(
            sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(other), sql.Identifier(name))
        )
        return make_conninfo(self._conn.info.dsn, user=name, password=password)

    def seed(self, contacts: Mapping[str, Fields]) -> None:
        with self._conn.transaction():
            for name, fields in contacts.items():
                self._conn.execute(
                    "INSERT INTO reviewer.contacts (name, fields) VALUES (%s, %s::jsonb)",
                    (name, json.dumps(dict(fields))),
                )

    def fields(self, name: str) -> dict[str, str]:
        row = self._conn.execute(
            "SELECT fields FROM reviewer.contacts WHERE name = %s", (name,)
        ).fetchone()
        if row is None:
            raise KeyError(name)
        result: dict[str, str] = row[0]
        return result

    def audit(self, target: str) -> list[tuple[str, str]]:
        """(actor, kind) for one contact, oldest first."""
        rows = self._conn.execute(
            "SELECT actor, kind FROM reviewer.audit WHERE target = %s ORDER BY seq", (target,)
        ).fetchall()
        return [(actor, kind) for actor, kind in rows]
