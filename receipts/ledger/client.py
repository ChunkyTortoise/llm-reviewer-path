"""Clients for the Postgres ledger in `schema.sql`, one per role.

The agent process gets a connection string that can only propose and execute; the
approver process gets one that can only review, approve, reject and withdraw. The service that
receives the user's message gets one that can only record it. The rules live in the
database, so a bug (or a compromised agent) on this side cannot skip them.

Works on any Postgres 14+; written for Neon. Calls are single statements with no session
state, so all three can use Neon's pooled host. `OwnerLedger`
creates the schema and roles and should use the direct host.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
Fields = Mapping[str, str]
NO_LIMIT = 2**31 - 1  # the highest limit on open proposals that the database can hold
SETTLE_SECONDS = 5.0  # how long a checkpoint tries to find no write open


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

    def _text_call(self, statement: sql.SQL, *args: object) -> dict[str, Any]:
        try:
            return self._call(statement, *args)
        except (psycopg.DataError, UnicodeEncodeError):
            # Text Postgres cannot store (NUL bytes, lone surrogates) never reaches a table.
            return {"status": "invalid_input"}


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


class AgentLedger(_Client):
    """What the model's tools can reach."""

    def read_contact(self, name: str) -> dict[str, Any]:
        return self._text_call(sql.SQL("SELECT reviewer.read_contact(%s)"), name)

    def propose(self, contact: str, patch: object, request_id: object = None) -> dict[str, Any]:
        """Propose a change, citing the request that `IntakeLedger` recorded for it, if any.

        `denied_too_many_open` means this login is at its limit, `max_open`, until one of its
        open proposals is written, rejected or out of date.
        """
        if request_id is None:
            # Two arguments, so this also works on a database not upgraded to requests yet.
            return self._text_call(
                sql.SQL("SELECT reviewer.propose(%s, %s::jsonb)"), contact, json.dumps(patch)
            )
        parsed = _as_uuid(request_id)
        if parsed is None:
            return {"status": "unknown_request"}
        return self._text_call(
            sql.SQL("SELECT reviewer.propose(%s, %s::jsonb, %s)"),
            contact,
            json.dumps(patch),
            parsed,
        )

    def execute(self, proposal_id: object) -> dict[str, Any]:
        parsed = _as_uuid(proposal_id)
        if parsed is None:
            return {"status": "unknown_proposal"}
        return self._call(sql.SQL("SELECT reviewer.execute(%s)"), parsed)


class IntakeLedger(_Client):
    """What the service that receives the user's message can reach. Never given to the agent."""

    def record_request(self, text: str) -> dict[str, Any]:
        """Store the user's own words. The returned `request_id` is what a proposal cites."""
        return self._text_call(sql.SQL("SELECT reviewer.record_request(%s)"), text)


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

    def reject(self, proposal_id: str, digest: str, reason: str | None = None) -> dict[str, Any]:
        """Refuse the proposal for good. The agent sees the refusal, never the reason."""
        return self._call(
            sql.SQL("SELECT reviewer.reject(%s, %s, %s)"), uuid.UUID(proposal_id), digest, reason
        )

    def withdraw(self, proposal_id: str, digest: str) -> dict[str, Any]:
        """Take back an approval that has not been used yet."""
        return self._call(
            sql.SQL("SELECT reviewer.withdraw(%s, %s)"), uuid.UUID(proposal_id), digest
        )

    def pending(self, limit: int = 50) -> list[dict[str, Any]]:
        """Proposals that could still be written: approved ones, then oldest first (at most 200)."""
        # One argument, so this also works on a database not upgraded to paging yet.
        row = self._conn.execute("SELECT reviewer.pending(%s)", (limit,)).fetchone()
        assert row is not None
        result: list[dict[str, Any]] = row[0]
        return result

    def pending_after(self, proposal_id: str | None, limit: int = 200) -> list[dict[str, Any]]:
        """The same proposals by age alone, from the one after `proposal_id` (at most 200).

        Start with None and pass the last id of each page to get the next, until one is empty.
        That lists each proposal once, whatever else is proposed or decided meanwhile.
        """
        after = uuid.UUID(proposal_id) if proposal_id is not None else uuid.UUID(int=0)
        row = self._conn.execute("SELECT reviewer.pending(%s, %s)", (limit, after)).fetchone()
        assert row is not None
        result: list[dict[str, Any]] = row[0]
        return result


# Each group, and the functions that `schema.sql` lets it call, written as Postgres prints them.
GROUPS = {
    "reviewer_agent": [
        "reviewer.read_contact(text)",
        "reviewer.propose(text,jsonb,uuid)",
        "reviewer.execute(uuid)",
    ],
    "reviewer_approver": [
        "reviewer.review(uuid)",
        "reviewer.approve(uuid,text,interval)",
        "reviewer.reject(uuid,text,text)",
        "reviewer.withdraw(uuid,text)",
        "reviewer.pending(integer,uuid)",
    ],
    "reviewer_intake": ["reviewer.record_request(text)"],
}

# Rights a login could hold besides its reviewer group: attributes, memberships, members, and
# anything it owns or was granted directly, in any database on the server.
_OTHER_RIGHTS = """
    SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
        OR EXISTS (
            SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
            WHERE m.member = r.oid
              AND g.rolname NOT IN ('reviewer_agent', 'reviewer_approver', 'reviewer_intake')
        )
        OR EXISTS (
            SELECT FROM pg_shdepend d
            WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = r.oid
        )
        -- Members inherit what this role gets. The role that created it may be one.
        OR EXISTS (
            SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.member
            WHERE m.roleid = r.oid AND g.rolname <> current_user
        )
    FROM pg_roles r WHERE r.rolname = %s
"""

# Direct rights a group holds beyond what `schema.sql` gives it. Its logins inherit its grants, and
# can `SET ROLE` to it to use its attributes. The schema keeps a group that already exists, so it
# may come with a past.
_OTHER_GROUP_RIGHTS = """
    SELECT g.rolcanlogin OR g.rolsuper OR g.rolcreaterole OR g.rolcreatedb OR g.rolreplication
        OR g.rolbypassrls
        OR EXISTS (SELECT FROM pg_auth_members m WHERE m.member = g.oid)
        -- In any database: anything owned, or a right on anything but the kinds checked below.
        OR EXISTS (
            SELECT FROM pg_shdepend d
            WHERE d.refclassid = 'pg_authid'::regclass AND d.refobjid = g.oid
              AND (d.deptype = 'o' OR d.classid NOT IN (
                  'pg_proc'::regclass, 'pg_namespace'::regclass,
                  'pg_database'::regclass, 'pg_auth_members'::regclass
              ))
        )
        -- Functions and schemas can only be read in the database this is connected to.
        OR EXISTS (
            SELECT FROM pg_proc p, aclexplode(p.proacl) a
            WHERE a.grantee = g.oid
              AND (a.is_grantable OR p.oid::regprocedure::text <> ALL (%s))
        )
        OR EXISTS (
            SELECT FROM pg_namespace n, aclexplode(n.nspacl) a
            WHERE a.grantee = g.oid
              AND (a.is_grantable OR n.nspname <> 'reviewer' OR a.privilege_type <> 'USAGE')
        )
        OR EXISTS (
            SELECT FROM pg_database b, aclexplode(b.datacl) a
            WHERE a.grantee = g.oid AND (a.is_grantable OR a.privilege_type <> 'CONNECT')
        )
    FROM pg_roles g WHERE g.rolname = %s
"""


class OwnerLedger(_Client):
    """Schema owner: provisioning and inspection. Never given to any of the others."""

    def __init__(self, dsn: str) -> None:
        super().__init__(dsn)
        # Never run something another login planted in `public` with the owner's rights.
        self._conn.execute("SET search_path = pg_catalog, pg_temp")

    def migrate(self) -> None:
        self._conn.execute(SCHEMA_PATH.read_bytes())

    def create_login(self, name: str, group: str) -> str:
        """Create (or re-password) a login in `group` only; return its connection string.

        An existing role is reused only if it has no other rights. Otherwise the "agent"
        could, for example, keep an old UPDATE grant and never need an approval. The group
        is checked for the same reason.
        """
        others = list(GROUPS)
        others.remove(group)
        extra = self._conn.execute(_OTHER_GROUP_RIGHTS, (GROUPS[group], group)).fetchone()
        if extra is not None and extra[0]:
            raise ValueError(f"group {group!r} has rights that schema.sql does not give it")
        password = secrets.token_urlsafe(24)
        exists = self._conn.execute(_OTHER_RIGHTS, (name,)).fetchone()
        if exists is not None and exists[0]:
            raise ValueError(f"role {name!r} already has other rights; use a new login name")
        verb = "ALTER ROLE {} LOGIN PASSWORD {}" if exists else "CREATE ROLE {} LOGIN PASSWORD {}"
        role = sql.Identifier(name)
        with self._conn.transaction():
            self._conn.execute(sql.SQL(verb).format(role, sql.Literal(password)))
            self._conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), role))
            for other in others:
                self._conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(other), role))
                # REVOKE only warns when some other role granted the membership.
                both = self._conn.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", (name, other))
                if both.fetchone() != (False,):
                    raise ValueError(f"role {name!r} is still in {other}; use a new login name")
        return make_conninfo(self._conn.info.dsn, user=name, password=password)

    def set_max_open(self, limit: int | None, login: str | None = None) -> None:
        """Limit how many open proposals `login` may have, or every login without its own limit.

        None removes the limit of one login, so that the default applies to it again.
        Raises ValueError for a role that does not exist or cannot log in.
        """
        if login is None:
            self._conn.execute(
                "INSERT INTO reviewer.settings (max_open) VALUES (%s) "
                "ON CONFLICT (one_row) DO UPDATE SET max_open = excluded.max_open",
                (limit,),
            )
            return
        # Proposals count against the login, so a limit on a group would limit nobody.
        found = self._conn.execute(
            "SELECT FROM pg_roles WHERE rolname = %s AND rolcanlogin", (login,)
        ).fetchone()
        if found is None:
            raise ValueError(f"no login is called {login!r}")
        if limit is None:
            self._conn.execute("DELETE FROM reviewer.limits WHERE login = %s", (login,))
            return
        self._conn.execute(
            "INSERT INTO reviewer.limits (login, max_open) VALUES (%s, %s) "
            "ON CONFLICT (login) DO UPDATE SET max_open = excluded.max_open",
            (login, limit),
        )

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

    def last_audit_row(self) -> int | None:
        """The last row number, once no open transaction can still add a lower one.

        Row numbers are given out before the commit, so a higher one can be visible first. This
        lock is only free when no write or vacuum is open. It is tried again rather than waited
        for, because new writes would wait behind it, and an approver's decision gives up after 3
        seconds.
        """
        deadline = time.monotonic() + SETTLE_SECONDS
        while True:
            try:
                with self._conn.transaction():
                    self._conn.execute("LOCK TABLE reviewer.audit IN SHARE MODE NOWAIT")
                    row = self._conn.execute("SELECT max(seq) FROM reviewer.audit").fetchone()
                return None if row is None else row[0]
            except psycopg.errors.LockNotAvailable:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(0.02)

    def audit_rows(self, last: int) -> Iterator[tuple[int | str | None, ...]]:
        """Every column of the rows up to `last`, in order, in any time zone and date style."""
        with self._conn.cursor() as cursor:
            yield from cursor.stream(
                """
                SELECT seq, extract(epoch FROM at)::text, actor, kind, proposal_id::text, target,
                    patch::text
                FROM reviewer.audit WHERE seq <= %s ORDER BY seq
                """,
                (last,),
            )
