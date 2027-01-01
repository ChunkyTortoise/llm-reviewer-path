"""The approval boundary as Postgres enforces it, through real separate logins."""

from __future__ import annotations

import uuid

import psycopg
import pytest

from tests.ledger_fixtures import Ledger


def test_write_needs_the_approvers_login_and_applies_once(ledger: Ledger) -> None:
    pid = ledger.proposal()
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"
    assert ledger.approve(pid) == "approved"
    assert ledger.agent.execute(pid)["status"] == "execute_once"
    assert ledger.agent.execute(pid)["status"] == "duplicate_retry_suppressed"
    assert ledger.owner.fields(ledger.contact) == {"name": "Ada", "city": "LA"}
    # The denial is durable too, and each row names the login that caused it.
    assert ledger.owner.audit(ledger.contact) == [
        ("ledger_test_agent", "proposed"),
        ("ledger_test_agent", "denied_without_approval"),
        ("ledger_test_approver", "approved"),
        ("ledger_test_agent", "execute_once"),
        ("ledger_test_agent", "duplicate_retry_suppressed"),
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT reviewer.approve('00000000-0000-0000-0000-000000000000', 'x')",
        "SELECT reviewer.review('00000000-0000-0000-0000-000000000000')",
        "SELECT reviewer.record('approved', NULL, 'ada', NULL)",
        "UPDATE reviewer.contacts SET fields = '{}'",
        "INSERT INTO reviewer.approvals (proposal_id, digest, approved_by, expires_at) "
        "VALUES ('00000000-0000-0000-0000-000000000000', 'x', 'me', now())",
        "INSERT INTO reviewer.executions VALUES ('00000000-0000-0000-0000-000000000000', 'me')",
        "SELECT * FROM reviewer.audit",
        "DELETE FROM reviewer.audit",
        "SET ROLE reviewer_approver",
        "SET SESSION AUTHORIZATION ledger_test_approver",
        "CREATE TABLE reviewer.mine (x int)",
        "DROP SCHEMA reviewer CASCADE",
    ],
)
def test_a_compromised_agent_running_its_own_sql_is_refused(ledger: Ledger, statement: str) -> None:
    with psycopg.connect(ledger.db.agent_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement.encode())


@pytest.mark.parametrize("call", ["propose('ada', '{}')", "read_contact('ada')"])
def test_the_approver_cannot_act_as_the_agent(ledger: Ledger, call: str) -> None:
    with psycopg.connect(ledger.db.approver_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"SELECT reviewer.{call}".encode())


def test_a_login_holding_both_roles_cannot_approve_its_own_proposal(ledger: Ledger) -> None:
    from receipts.ledger.client import AgentLedger, ApproverLedger

    dsn = ledger.owner.create_login("ledger_test_both", "reviewer_agent")
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute("GRANT reviewer_approver TO ledger_test_both")
    agent, approver = AgentLedger(dsn), ApproverLedger(dsn)
    pid = str(agent.propose(ledger.contact, {"city": "LA"})["proposal_id"])
    digest = approver.review(pid)["digest"]
    assert approver.approve(pid, digest)["status"] == "denied_self_approval"
    assert agent.execute(pid)["status"] == "denied_without_approval"
    agent.close()
    approver.close()


def test_approval_must_name_the_reviewed_content(ledger: Ledger) -> None:
    shown, other = ledger.proposal("LA"), ledger.proposal("Attacker City")
    digest = ledger.approver.review(shown)["digest"]
    assert ledger.approver.approve(other, digest)["status"] == "denied_digest_mismatch"
    assert ledger.agent.execute(other)["status"] == "denied_without_approval"


def test_expired_approval_is_refused(ledger: Ledger) -> None:
    pid = ledger.proposal()
    assert ledger.approve(pid, ttl_seconds=-1) == "approved"
    assert ledger.agent.execute(pid)["status"] == "denied_expired_approval"
    # A fresh approval of the same proposal works.
    assert ledger.approve(pid) == "approved"
    assert ledger.agent.execute(pid)["status"] == "execute_once"
    assert ledger.approve(pid) == "denied_reapproval"


def test_contact_changed_after_the_preview_makes_the_approval_stale(ledger: Ledger) -> None:
    first, second = ledger.proposal("LA"), ledger.proposal("SF")
    assert [ledger.approve(first), ledger.approve(second)] == ["approved"] * 2
    assert ledger.agent.execute(first)["status"] == "execute_once"
    assert ledger.agent.execute(second)["status"] == "denied_stale_proposal"
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"


def test_contact_edited_outside_the_ledger_also_makes_the_approval_stale(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute(
            """UPDATE reviewer.contacts SET fields = '{"name": "Ada", "city": "Rome"}'
            WHERE name = %s""",
            (ledger.contact,),
        )
    assert ledger.agent.execute(pid)["status"] == "denied_stale_proposal"
    assert ledger.owner.fields(ledger.contact)["city"] == "Rome"


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_execute_refuses_an_old_snapshot(ledger: Ledger, level: str) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        conn.execute(f"SET TRANSACTION ISOLATION LEVEL {level}".encode())
        row = conn.execute("SELECT reviewer.execute(%s)", (pid,)).fetchone()
    assert row is not None and row[0]["status"] == "denied_isolation_level"
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"


def test_a_missing_ttl_means_the_default_not_the_maximum(ledger: Ledger) -> None:
    pid = ledger.proposal()
    digest = ledger.approver.review(pid)["digest"]
    with psycopg.connect(ledger.db.approver_dsn, autocommit=True) as conn:
        conn.execute("SELECT reviewer.approve(%s, %s, NULL)", (pid, digest))
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute(
            "SELECT expires_at < now() + interval '16 minutes' FROM reviewer.approvals "
            "WHERE proposal_id = %s",
            (pid,),
        ).fetchone()
    assert row == (True,)


def test_moving_a_login_to_the_other_group_leaves_the_first(ledger: Ledger) -> None:
    ledger.owner.create_login("ledger_test_moved", "reviewer_agent")
    dsn = ledger.owner.create_login("ledger_test_moved", "reviewer_approver")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT reviewer.read_contact('ada')")


def test_connection_strings_stay_out_of_failure_output(ledger: Ledger) -> None:
    assert "postgres" not in repr(ledger.db) and "password" not in repr(ledger.db)


def test_proposal_edited_by_the_owner_after_approval_is_refused(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        # Only the owner can do this, and only by switching the append-only trigger off.
        conn.execute("ALTER TABLE reviewer.proposals DISABLE TRIGGER proposals_append_only")
        conn.execute(
            """UPDATE reviewer.proposals SET patch = '{"city": "Evil"}' WHERE id = %s""", (pid,)
        )
        conn.execute("ALTER TABLE reviewer.proposals ENABLE TRIGGER proposals_append_only")
    assert ledger.agent.execute(pid)["status"] == "denied_changed_proposal"


@pytest.mark.parametrize("table", ["audit", "proposals", "approvals"])
def test_history_tables_refuse_edits_even_from_the_owner(ledger: Ledger, table: str) -> None:
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute(f"DELETE FROM reviewer.{table}".encode())


def test_a_rollback_hides_reads_and_refusals_but_not_a_write(ledger: Ledger) -> None:
    """A known limit: audit rows belong to the caller's transaction, so a rollback removes them."""

    def status(conn: psycopg.Connection, call: str, arg: str) -> str:
        row = conn.execute(f"SELECT reviewer.{call}(%s)".encode(), (arg,)).fetchone()
        assert row is not None
        return str(row[0]["status"])

    pid = ledger.proposal()
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        assert status(conn, "read_contact", ledger.contact) == "ok"
        assert status(conn, "execute", pid) == "denied_without_approval"
        conn.rollback()
    assert ledger.kinds() == ["proposed"]  # no trace of the read or the refusal

    ledger.approve(pid)
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        assert status(conn, "execute", pid) == "execute_once"
        conn.rollback()
    # The audit row is gone again, but so is the write it recorded.
    assert ledger.kinds() == ["proposed", "approved"]
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"
    # A write that stays keeps its row.
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        assert status(conn, "execute", pid) == "execute_once"
        conn.commit()
    assert ledger.kinds() == ["proposed", "approved", "execute_once"]
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"


@pytest.mark.parametrize(
    "patch",
    [
        {},
        [],
        None,
        "city",
        {"is_admin": "true"},
        {"city": ["LA"]},
        {"city": {"a": "b"}},
        {"city": None},
        {"city": 1},
        {"city": "x" * 9000},
        {"city": "nul\x00byte"},
        {"city": "lone \ud800 surrogate"},
    ],
)
def test_malformed_patches_are_refused_before_a_proposal_exists(
    ledger: Ledger, patch: object
) -> None:
    result = ledger.agent.propose(ledger.contact, patch)
    assert result["status"] in {"invalid_patch", "invalid_input"}
    assert "proposal_id" not in result
    assert "proposed" not in ledger.kinds()


@pytest.mark.parametrize("bad_id", ["", "p1", "tok_123", None, "0" * 32])
def test_unknown_proposal_ids_do_not_raise(ledger: Ledger, bad_id: object) -> None:
    assert ledger.agent.execute(bad_id)["status"] == "unknown_proposal"


def test_executing_an_id_that_was_never_proposed_is_refused_and_recorded(ledger: Ledger) -> None:
    unknown = uuid.uuid4()
    assert ledger.agent.execute(unknown) == {"status": "unknown_proposal"}
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        rows = conn.execute(
            "SELECT actor, kind, target, patch FROM reviewer.audit WHERE proposal_id = %s",
            (unknown,),
        ).fetchall()
    assert rows == [("ledger_test_agent", "denied_unknown_proposal", None, None)]


def test_unknown_contact_is_refused(ledger: Ledger) -> None:
    assert ledger.agent.propose("nobody", {"city": "LA"})["status"] == "unknown_contact"
    assert ledger.agent.read_contact("nobody\x00")["status"] == "invalid_input"
