"""Rejecting, withdrawing and listing, plus who owns the functions and how upgrades behave."""

from __future__ import annotations

import io
import multiprocessing
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from multiprocessing.synchronize import Barrier
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from receipts.ledger import __main__ as terminal
from receipts.ledger.client import SCHEMA_PATH, AgentLedger, ApproverLedger, OwnerLedger
from tests.ledger_fixtures import Ledger

ROUNDS = 20
OLD_SCHEMA = Path(__file__).parent / "fixtures" / "ledger_schema_0_3_0.sql"


def _digest(ledger: Ledger, pid: str) -> str:
    return str(ledger.approver.review(pid)["digest"])


def _reject(ledger: Ledger, pid: str, reason: str | None = None) -> str:
    return str(ledger.approver.reject(pid, _digest(ledger, pid), reason)["status"])


def _withdraw(ledger: Ledger, pid: str) -> str:
    return str(ledger.approver.withdraw(pid, _digest(ledger, pid))["status"])


@pytest.fixture
def empty_queue(ledger: Ledger) -> None:
    """`pending` shows at most 200, so clear what other tests and earlier runs left."""
    while waiting := ledger.approver.pending(200):
        for p in waiting:
            assert ledger.approver.reject(p["proposal_id"], p["digest"])["status"] == "rejected"


# Reject


@pytest.mark.parametrize("approved_first", [False, True])
def test_reject_is_final(ledger: Ledger, approved_first: bool) -> None:
    pid = ledger.proposal()
    if approved_first:
        assert ledger.approve(pid) == "approved"
    assert _reject(ledger, pid) == "rejected"
    assert ledger.agent.execute(pid)["status"] == "denied_rejected"
    assert ledger.approve(pid) == "denied_rejected"
    assert ledger.agent.execute(pid)["status"] == "denied_rejected"
    assert _reject(ledger, pid) == "already_rejected"
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"


def test_reject_reason_is_stored_but_never_shown_to_the_agent(ledger: Ledger) -> None:
    pid = ledger.proposal()
    assert _reject(ledger, pid, "x" * 600) == "rejected"
    assert ledger.agent.execute(pid) == {"status": "denied_rejected"}
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute(
            "SELECT decided_by, length(reason) FROM reviewer.decisions WHERE proposal_id = %s",
            (pid,),
        ).fetchone()
    assert row == ("ledger_test_approver", 500)


# Withdraw


def test_withdraw_cancels_the_approval_until_a_new_one(ledger: Ledger) -> None:
    pid = ledger.proposal()
    assert _withdraw(ledger, pid) == "nothing_to_withdraw"
    ledger.approve(pid)
    assert _withdraw(ledger, pid) == "withdrawn"
    assert _withdraw(ledger, pid) == "nothing_to_withdraw"
    assert ledger.agent.execute(pid)["status"] == "denied_withdrawn_approval"
    assert ledger.approve(pid) == "approved"
    assert ledger.agent.execute(pid)["status"] == "execute_once"
    assert ledger.agent.execute(pid)["status"] == "duplicate_retry_suppressed"


def test_withdraw_covers_every_earlier_approval(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    ledger.approve(pid)
    assert _withdraw(ledger, pid) == "withdrawn"
    assert ledger.agent.execute(pid)["status"] == "denied_withdrawn_approval"


def test_withdraw_or_reject_after_the_write_changes_nothing(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    ledger.agent.execute(pid)
    assert _withdraw(ledger, pid) == "already_executed"
    assert _reject(ledger, pid) == "already_executed"
    assert ledger.owner.fields(ledger.contact)["city"] == "LA"
    assert ledger.agent.execute(pid)["status"] == "duplicate_retry_suppressed"


@pytest.mark.parametrize("decision", ["reject", "withdraw"])
def test_decisions_need_the_reviewed_digest(ledger: Ledger, decision: str) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    decide = getattr(ledger.approver, decision)
    assert decide(pid, "0" * 64)["status"] == "denied_digest_mismatch"
    assert decide(str(uuid.uuid4()), "0" * 64)["status"] == "unknown_proposal"
    assert ledger.agent.execute(pid)["status"] == "execute_once"


def test_a_proposer_cannot_decide_on_its_own_proposal(ledger: Ledger) -> None:
    dsn = ledger.owner.create_login("ledger_test_both", "reviewer_agent")
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute("GRANT reviewer_approver TO ledger_test_both")
    agent, approver = AgentLedger(dsn), ApproverLedger(dsn)
    pid = str(agent.propose(ledger.contact, {"city": "LA"})["proposal_id"])
    digest = str(approver.review(pid)["digest"])
    assert approver.reject(pid, digest)["status"] == "denied_self_decision"
    assert approver.withdraw(pid, digest)["status"] == "denied_self_decision"
    agent.close()
    approver.close()


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
@pytest.mark.parametrize("call", ["approve", "reject", "withdraw"])
def test_decisions_refuse_an_old_snapshot(ledger: Ledger, level: str, call: str) -> None:
    """The snapshot is taken before the write, so without the refusal it would be missed."""
    pid = ledger.proposal()
    ledger.approve(pid)
    digest = _digest(ledger, pid)
    with psycopg.connect(ledger.db.approver_dsn) as conn:
        conn.execute(f"SET TRANSACTION ISOLATION LEVEL {level}".encode())
        conn.execute("SELECT reviewer.review(%s)", (pid,))
        assert ledger.agent.execute(pid)["status"] == "execute_once"
        row = conn.execute(f"SELECT reviewer.{call}(%s, %s)".encode(), (pid, digest)).fetchone()
    assert row is not None and row[0]["status"] == "denied_isolation_level"


# Races


_barrier: Barrier


def _set_barrier(barrier: Barrier) -> None:
    global _barrier
    _barrier = barrier


def _side(args: tuple[str, str, list[tuple[str, str]]]) -> list[str]:
    side, dsn, work = args
    client: AgentLedger | ApproverLedger
    client = AgentLedger(dsn) if side == "execute" else ApproverLedger(dsn)
    statuses = []
    for pid, digest in work:
        _barrier.wait(timeout=30)
        if isinstance(client, AgentLedger):
            statuses.append(str(client.execute(pid)["status"]))
        else:
            statuses.append(str(client.withdraw(pid, digest)["status"]))
    client.close()
    return statuses


def test_race_between_withdraw_and_execute_has_one_winner(ledger: Ledger) -> None:
    work = []
    for i in range(ROUNDS):
        contact = f"{ledger.contact}-{i}"
        ledger.owner.seed({contact: {"city": "NY"}})
        pid = str(ledger.agent.propose(contact, {"city": "LA"})["proposal_id"])
        ledger.approve(pid)
        work.append((pid, _digest(ledger, pid)))
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    sides = [
        ("execute", ledger.db.agent_dsn, work),
        ("withdraw", ledger.db.approver_dsn, work),
    ]
    with context.Pool(2, initializer=_set_barrier, initargs=(barrier,)) as pool:
        executed, withdrawn = pool.map(_side, sides, chunksize=1)
    for i, outcome in enumerate(zip(executed, withdrawn, strict=True)):
        contact = f"{ledger.contact}-{i}"
        city = ledger.owner.fields(contact)["city"]
        kinds = Counter(kind for _, kind in ledger.owner.audit(contact))
        if outcome == ("execute_once", "already_executed"):
            assert city == "LA" and kinds["withdrawn"] == 0
        else:
            assert outcome == ("denied_withdrawn_approval", "withdrawn")
            assert city == "NY" and kinds["execute_once"] == 0


@pytest.mark.parametrize("decision", ["reject", "withdraw"])
def test_a_decision_waits_for_a_write_in_flight(ledger: Ledger, decision: str) -> None:
    """Fixed order, unlike the race above: the write holds its lock, then the decision comes."""
    pid = ledger.proposal()
    ledger.approve(pid)
    digest = _digest(ledger, pid)
    heard: list[str] = []
    decide = getattr(ledger.approver, decision)
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        conn.execute("SELECT reviewer.execute(%s)", (pid,))
        waiting = threading.Thread(target=lambda: heard.append(decide(pid, digest)["status"]))
        waiting.start()
        time.sleep(0.3)
        assert heard == []
        conn.commit()
        waiting.join(timeout=10)
    assert heard == ["already_executed"]


def test_a_write_waiting_behind_a_withdrawal_is_refused(ledger: Ledger) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    heard: list[str] = []
    with psycopg.connect(ledger.db.approver_dsn) as conn:
        conn.execute("SELECT reviewer.withdraw(%s, %s)", (pid, _digest(ledger, pid)))
        waiting = threading.Thread(target=lambda: heard.append(ledger.agent.execute(pid)["status"]))
        waiting.start()
        time.sleep(0.3)
        assert heard == []
        conn.commit()
        waiting.join(timeout=10)
    assert heard == ["denied_withdrawn_approval"]


@pytest.mark.parametrize("decision", ["approve", "reject", "withdraw"])
def test_an_agent_holding_the_lock_cannot_hang_the_approver(ledger: Ledger, decision: str) -> None:
    pid = ledger.proposal()
    ledger.approve(pid)
    digest = _digest(ledger, pid)
    decide = getattr(ledger.approver, decision)
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        conn.execute("SELECT reviewer.execute(%s)", (pid,))
        started = time.monotonic()
        assert decide(pid, digest)["status"] == "busy"
        assert time.monotonic() - started < 6
        conn.rollback()
    assert "denied_busy" in ledger.kinds()


def test_expiry_wait_on_a_locked_contact_does_not_extend_the_approval(ledger: Ledger) -> None:
    pid = ledger.proposal()
    heard: list[str] = []
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute(
            "SELECT 1 FROM reviewer.contacts WHERE name = %s FOR UPDATE", (ledger.contact,)
        )
        assert ledger.approve(pid, ttl_seconds=1.5) == "approved"
        waiting = threading.Thread(target=lambda: heard.append(ledger.agent.execute(pid)["status"]))
        waiting.start()
        time.sleep(3)
        assert heard == []  # still queued behind the lock, so it did start in time
        conn.rollback()
        waiting.join(timeout=10)
    assert heard == ["denied_expired_approval"]
    assert ledger.owner.fields(ledger.contact)["city"] == "NY"


def test_a_write_held_open_past_its_expiry_still_lands(ledger: Ledger) -> None:
    """A known limit: expiry is checked inside execute(), not when its transaction commits."""
    pid, unapproved = ledger.proposal("LA"), ledger.proposal("Attacker City")
    digest = _digest(ledger, pid)
    with psycopg.connect(ledger.db.agent_dsn) as conn:
        assert ledger.approve(pid, ttl_seconds=2) == "approved"
        row = conn.execute("SELECT reviewer.execute(%s)", (pid,)).fetchone()
        assert row is not None and row[0]["status"] == "execute_once"
        # The approver tries to take it back in time, and waits 3 seconds to be told no.
        assert ledger.approver.withdraw(pid, digest)["status"] == "busy"
        with psycopg.connect(ledger.db.owner_dsn) as clock:
            expired = clock.execute(
                "SELECT expires_at <= clock_timestamp() FROM reviewer.approvals "
                "WHERE proposal_id = %s",
                (pid,),
            ).fetchone()
        assert expired == (True,)
        assert ledger.owner.fields(ledger.contact)["city"] == "NY"  # nothing has landed yet
        # Holding the transaction open does not let anything else through.
        row = conn.execute("SELECT reviewer.execute(%s)", (unapproved,)).fetchone()
        assert row is not None and row[0]["status"] == "denied_without_approval"
        conn.commit()
    assert ledger.owner.fields(ledger.contact) == {"name": "Ada", "city": "LA"}
    assert _withdraw(ledger, pid) == "already_executed"


# Listing


@pytest.mark.usefixtures("empty_queue")
def test_pending_lists_only_what_can_still_be_written(ledger: Ledger) -> None:
    waiting, approved, rejected = (ledger.proposal(c) for c in ("LA", "SF", "Rome"))
    ledger.approve(approved)
    _reject(ledger, rejected)
    mine = [p for p in ledger.approver.pending(200) if p["contact"] == ledger.contact]
    assert [p["proposal_id"] for p in mine] == [approved, waiting]
    assert mine[0]["approved_until"] is not None and mine[1]["approved_until"] is None
    assert mine[1]["digest"] == _digest(ledger, waiting)
    assert mine[1]["current"] == {"name": "Ada", "city": "NY"}
    assert mine[1]["patch"] == {"city": "LA"}
    ledger.agent.execute(approved)
    # The write moved the contact's version, so the other proposal is stale too.
    assert not [p for p in ledger.approver.pending(200) if p["contact"] == ledger.contact]


@pytest.mark.usefixtures("empty_queue")
def test_a_live_approval_is_listed_first_however_long_the_queue(ledger: Ledger) -> None:
    for i in range(5):
        ledger.proposal(str(i))
    pid = ledger.proposal("approved")
    ledger.approve(pid)
    assert [p["proposal_id"] for p in ledger.approver.pending(1)] == [pid]


@pytest.mark.usefixtures("empty_queue")
def test_an_expired_approval_is_listed_as_waiting_again(ledger: Ledger) -> None:
    first, expired = ledger.proposal("LA"), ledger.proposal("SF")
    assert ledger.approve(expired, ttl_seconds=0) == "approved"
    # Shown as approved, it would sit on top of the list and offer only to withdraw.
    listed = [(p["proposal_id"], p["approved_until"]) for p in ledger.approver.pending(200)]
    assert listed == [(first, None), (expired, None)]


def test_an_approval_never_lasts_more_than_a_day(ledger: Ledger) -> None:
    pid = ledger.proposal()
    with psycopg.connect(ledger.db.approver_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT reviewer.approve(%s, %s, interval '120 months -3599 days')",
            (pid, _digest(ledger, pid)),
        )
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute(
            "SELECT expires_at <= now() + interval '1 day' FROM reviewer.approvals "
            "WHERE proposal_id = %s",
            (pid,),
        ).fetchone()
    assert row == (True,)


@pytest.mark.usefixtures("empty_queue")
def test_pending_caps_its_limit(ledger: Ledger) -> None:
    for i in range(201):
        ledger.proposal(str(i))
    assert len(ledger.approver.pending(1)) == 1
    assert ledger.approver.pending(-5) == []
    assert len(ledger.approver.pending(10**6)) == 200


@pytest.mark.usefixtures("empty_queue")
def test_pending_without_a_limit_lists_fifty(ledger: Ledger) -> None:
    made = [ledger.proposal(str(i)) for i in range(51)]
    with psycopg.connect(ledger.db.approver_dsn) as conn:
        for call in ("pending()", "pending(NULL)"):
            row = conn.execute(f"SELECT reviewer.{call}".encode()).fetchone()
            assert row is not None
            assert [p["proposal_id"] for p in row[0]] == made[:50]


@pytest.mark.usefixtures("empty_queue")
def test_pending_keeps_the_top_of_one_order_whatever_the_limit(ledger: Ledger) -> None:
    made = [ledger.proposal(str(i)) for i in range(8)]
    # Neither when they were approved nor when that runs out decides the order.
    for i, minutes in ((3, 10), (1, 20), (6, 30)):
        assert ledger.approve(made[i], ttl_seconds=minutes * 60) == "approved"
    order = [made[i] for i in (1, 3, 6, 0, 2, 4, 5, 7)]
    for limit in range(len(order) + 1):
        assert [p["proposal_id"] for p in ledger.approver.pending(limit)] == order[:limit]


# Who may do what


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT reviewer.reject('00000000-0000-0000-0000-000000000000', 'x')",
        "SELECT reviewer.withdraw('00000000-0000-0000-0000-000000000000', 'x')",
        "SELECT reviewer.pending()",
        "SELECT * FROM reviewer.decisions",
        "DELETE FROM reviewer.decisions",
        "SET ROLE reviewer_owner",
    ],
)
def test_agent_denied_every_decision(ledger: Ledger, statement: str) -> None:
    with psycopg.connect(ledger.db.agent_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement.encode())


@pytest.mark.parametrize("table", ["decisions", "executions"])
@pytest.mark.parametrize("verb", ["DELETE FROM", "TRUNCATE"])
def test_new_history_refuses_edits_even_from_the_owner(
    ledger: Ledger, table: str, verb: str
) -> None:
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute(f"{verb} reviewer.{table}".encode())


OWNERS = """
    SELECT p.proname, r.rolname, r.rolsuper, r.rolcanlogin
    FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
    WHERE p.pronamespace = 'reviewer'::regnamespace AND p.prosecdef
"""


def _assert_safe_owner(conn: psycopg.Connection) -> None:
    rows = conn.execute(OWNERS).fetchall()
    assert len(rows) == 9
    assert {row[1:] for row in rows} == {("reviewer_owner", False, False)}


def test_owner_of_the_functions_cannot_log_in_and_is_not_a_superuser(ledger: Ledger) -> None:
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        _assert_safe_owner(conn)
        row = conn.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
            "WHERE c.relnamespace = 'reviewer'::regnamespace AND r.rolname <> 'reviewer_owner'"
        ).fetchone()
    assert row == (0,)


# Provisioning


ROLE = "ledger_test_reused"


@pytest.fixture
def reused_role(ledger: Ledger) -> Iterator[str]:
    """A login from some earlier use, with a password its user still relies on."""
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        dsn = ledger.owner.create_login(ROLE, "reviewer_agent")
        conn.execute(f"REVOKE reviewer_agent FROM {ROLE}".encode())
        # Only needed when the tests themselves do not run as a superuser.
        conn.execute(f"GRANT {ROLE} TO CURRENT_USER".encode())
        conn.execute("CREATE ROLE ledger_test_other NOLOGIN")
        yield dsn
        conn.execute("DROP ROLE ledger_test_other")
        conn.execute("DROP SCHEMA IF EXISTS ledger_test_owned")
        conn.execute(f"DROP OWNED BY {ROLE}".encode())
        conn.execute(f"DROP ROLE {ROLE}".encode())


@pytest.mark.parametrize(
    "extra",
    [
        f"GRANT UPDATE ON reviewer.contacts TO {ROLE}",
        f"GRANT USAGE ON SCHEMA reviewer TO {ROLE}",
        f"GRANT ledger_test_other TO {ROLE}",
        f"CREATE SCHEMA ledger_test_owned AUTHORIZATION {ROLE}",
        f"ALTER ROLE {ROLE} CREATEROLE",
    ],
)
def test_provisioning_refuses_a_role_with_other_rights(
    ledger: Ledger, reused_role: str, extra: str
) -> None:
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(extra.encode())
    with pytest.raises(ValueError, match=ROLE):
        ledger.owner.create_login(ROLE, "reviewer_agent")
    psycopg.connect(reused_role).close()  # the old password still works


def test_provisioning_refuses_a_role_that_other_logins_belong_to(
    ledger: Ledger, reused_role: str
) -> None:
    """Otherwise a member, such as an agent login, would inherit the approver's rights."""
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(f"GRANT {ROLE} TO ledger_test_agent".encode())
        with pytest.raises(ValueError, match=ROLE):
            ledger.owner.create_login(ROLE, "reviewer_approver")
        conn.execute(f"REVOKE {ROLE} FROM ledger_test_agent".encode())


def test_provisioning_refuses_when_the_other_group_cannot_be_revoked(
    ledger: Ledger, reused_role: str
) -> None:
    """REVOKE only warns about a membership that some other role granted."""
    grantor = "ledger_test_grantor"
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        if conn.info.server_version < 160000:
            pytest.skip("before 16, REVOKE ignores who granted the membership")
        conn.execute(f"CREATE ROLE {grantor} NOLOGIN".encode())
        conn.execute(f"GRANT reviewer_approver TO {grantor} WITH ADMIN OPTION".encode())
        conn.execute(f"GRANT {grantor} TO CURRENT_USER".encode())
        try:
            conn.execute(f"GRANT reviewer_approver TO {ROLE} GRANTED BY {grantor}".encode())
            with pytest.raises(ValueError, match=ROLE):
                ledger.owner.create_login(ROLE, "reviewer_agent")
            psycopg.connect(reused_role).close()  # rolled back, so the old password works
        finally:
            conn.execute(f"REVOKE reviewer_approver FROM {grantor} CASCADE".encode())
            conn.execute(f"DROP ROLE {grantor}".encode())


GROUP = "reviewer_agent"
ON_DATABASE = (
    "DO $$ BEGIN EXECUTE format('{} ON DATABASE %I {} reviewer_agent', current_database()); END $$"
)


@pytest.fixture
def new_login(ledger: Ledger) -> Iterator[str]:
    """A login name nobody has used, plus a role for the group to be put in."""
    name = f"ledger_test_new_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute("CREATE ROLE ledger_test_other NOLOGIN")
        yield name
        conn.execute("DROP ROLE ledger_test_other")
        conn.execute(f"DROP ROLE IF EXISTS {name}".encode())


@pytest.mark.parametrize(
    ("change", "undo"),
    [
        (f"ALTER ROLE {GROUP} LOGIN", f"ALTER ROLE {GROUP} NOLOGIN"),
        (f"ALTER ROLE {GROUP} CREATEROLE", f"ALTER ROLE {GROUP} NOCREATEROLE"),
        (f"GRANT ledger_test_other TO {GROUP}", f"REVOKE ledger_test_other FROM {GROUP}"),
        (
            f"GRANT UPDATE (fields) ON reviewer.contacts TO {GROUP}",
            f"REVOKE UPDATE (fields) ON reviewer.contacts FROM {GROUP}",
        ),
        (
            f"GRANT EXECUTE ON FUNCTION reviewer.approve(uuid, text, interval) TO {GROUP}",
            f"REVOKE EXECUTE ON FUNCTION reviewer.approve(uuid, text, interval) FROM {GROUP}",
        ),
        (
            f"GRANT EXECUTE ON FUNCTION reviewer.execute(uuid) TO {GROUP} WITH GRANT OPTION",
            f"REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION reviewer.execute(uuid) FROM {GROUP}",
        ),
        (
            f"GRANT CREATE ON SCHEMA reviewer TO {GROUP}",
            f"REVOKE CREATE ON SCHEMA reviewer FROM {GROUP}",
        ),
        (
            f"CREATE SCHEMA ledger_test_owned AUTHORIZATION {GROUP}",
            "DROP SCHEMA ledger_test_owned",
        ),
        (  # an allowed name, but not the function that schema.sql made
            "CREATE FUNCTION reviewer.execute(text) RETURNS text LANGUAGE sql AS 'SELECT $1';"
            f"GRANT EXECUTE ON FUNCTION reviewer.execute(text) TO {GROUP}",
            "DROP FUNCTION reviewer.execute(text)",
        ),
        (ON_DATABASE.format("GRANT CREATE", "TO"), ON_DATABASE.format("REVOKE CREATE", "FROM")),
    ],
)
def test_provisioning_refuses_a_group_with_other_rights(
    ledger: Ledger, new_login: str, change: str, undo: str
) -> None:
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(change.encode())
        try:
            with pytest.raises(ValueError, match=GROUP):
                ledger.owner.create_login(new_login, GROUP)
        finally:
            conn.execute(undo.encode())
        made = conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (new_login,))
        assert made.fetchone() == (0,)
    ledger.owner.create_login(new_login, GROUP)  # allowed again once the extra right is gone


def test_provisioning_refuses_a_group_with_a_table_grant_in_another_database(
    ledger: Ledger, empty_database: str, new_login: str
) -> None:
    with psycopg.connect(empty_database, autocommit=True) as conn:
        conn.execute("CREATE TABLE public.elsewhere (id int)")
        conn.execute(f"GRANT UPDATE ON public.elsewhere TO {GROUP}".encode())
        with pytest.raises(ValueError, match=GROUP):
            ledger.owner.create_login(new_login, GROUP)


def test_provisioning_accepts_a_group_that_may_connect(ledger: Ledger, new_login: str) -> None:
    """An owner who takes CONNECT away from everyone has to give it back to the groups."""
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(ON_DATABASE.format("GRANT CONNECT", "TO").encode())
        try:
            dsn = ledger.owner.create_login(new_login, GROUP)
        finally:
            conn.execute(ON_DATABASE.format("REVOKE CONNECT", "FROM").encode())
    psycopg.connect(dsn).close()


# Upgrades and a migrating role that is not a superuser, as on a hosted Postgres


@pytest.fixture
def empty_database(ledger: Ledger) -> Iterator[str]:
    name = f"ledger_test_{uuid.uuid4().hex}"
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        yield make_conninfo(ledger.db.owner_dsn, dbname=name)
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_upgrade_keeps_rows_and_a_live_approval(ledger: Ledger, empty_database: str) -> None:
    with psycopg.connect(empty_database, autocommit=True) as conn:
        conn.execute(OLD_SCHEMA.read_bytes())
        conn.execute("""INSERT INTO reviewer.contacts VALUES ('ada', '{"city": "NY"}', 1)""")
    dbname = str(psycopg.conninfo.conninfo_to_dict(empty_database)["dbname"])
    agent = AgentLedger(make_conninfo(ledger.db.agent_dsn, dbname=dbname))
    approver = ApproverLedger(make_conninfo(ledger.db.approver_dsn, dbname=dbname))
    pid = str(agent.propose("ada", {"city": "LA"})["proposal_id"])
    approver.approve(pid, str(approver.review(pid)["digest"]))

    owner = OwnerLedger(empty_database)
    owner.migrate()
    owner.migrate()
    assert owner.fields("ada") == {"city": "NY"}
    assert [kind for _, kind in owner.audit("ada")] == ["proposed", "approved"]
    assert agent.execute(pid)["status"] == "execute_once"
    with psycopg.connect(empty_database) as conn:
        _assert_safe_owner(conn)
    for client in (owner, agent, approver):
        client.close()


def test_upgrade_by_a_role_that_is_not_a_superuser(ledger: Ledger, empty_database: str) -> None:
    name = f"ledger_test_migrator_{uuid.uuid4().hex[:8]}"
    dbname = str(psycopg.conninfo.conninfo_to_dict(empty_database)["dbname"])
    role, database = sql.Identifier(name), sql.Identifier(dbname)
    password = uuid.uuid4().hex
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}").format(
                role, sql.Literal(password)
            )
        )
        # The groups already exist on this server. Their creator would hold them this way.
        conn.execute(
            sql.SQL(
                "GRANT reviewer_owner, reviewer_agent, reviewer_approver TO {} WITH ADMIN OPTION"
            ).format(role)
        )
        conn.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(role))
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, role))
        try:
            migrator = make_conninfo(empty_database, user=name, password=password)
            with psycopg.connect(migrator, autocommit=True) as old:
                old.execute(OLD_SCHEMA.read_bytes())
            owner = OwnerLedger(migrator)
            owner.migrate()
            owner.migrate()
            owner.seed({"ada": {"city": "NY"}})
            assert owner.fields("ada") == {"city": "NY"}
            owner.close()
            with psycopg.connect(migrator) as check:
                _assert_safe_owner(check)
        finally:
            conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO CURRENT_USER").format(database))
            with psycopg.connect(empty_database, autocommit=True) as inside:
                inside.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(role))
            conn.execute(sql.SQL("DROP ROLE {}").format(role))


def test_reapplying_the_schema_ignores_functions_planted_in_public(
    ledger: Ledger, empty_database: str
) -> None:
    """Before Postgres 15, and in databases upgraded from then, anyone can create in public."""
    dbname = str(psycopg.conninfo.conninfo_to_dict(empty_database)["dbname"])
    owner = OwnerLedger(empty_database)
    owner.migrate()
    with psycopg.connect(empty_database, autocommit=True) as conn:
        conn.execute("GRANT CREATE ON SCHEMA public TO PUBLIC")
    with psycopg.connect(make_conninfo(ledger.db.agent_dsn, dbname=dbname)) as agent:
        for kind in ("regclass", "regprocedure"):
            agent.execute(
                f"CREATE FUNCTION public.format(text, {kind}) RETURNS text LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'planted code ran'; END $$".encode()
            )
        agent.execute(
            "CREATE FUNCTION public.pg_has_role(text, text, text) RETURNS boolean "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'planted code ran'; END $$"
        )
        for left, right in (("oid", "regnamespace"), ("oid", "regclass")):
            agent.execute(
                f"CREATE FUNCTION public.planted({left}, {right}) RETURNS boolean "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'planted code ran'; END $$;"
                f"CREATE OPERATOR public.= (LEFTARG = {left}, RIGHTARG = {right}, "
                "FUNCTION = public.planted)".encode()
            )
    owner.migrate()
    owner.close()
    with psycopg.connect(empty_database, autocommit=True) as plain:
        plain.execute(SCHEMA_PATH.read_bytes())
    fresh = OwnerLedger(empty_database)
    fresh.create_login("ledger_test_agent2", "reviewer_agent")
    fresh.create_login("ledger_test_agent2", "reviewer_agent")
    fresh.close()


@pytest.mark.parametrize("attribute", ["LOGIN", "CREATEROLE"])
def test_a_reviewer_owner_with_other_rights_is_not_trusted(ledger: Ledger, attribute: str) -> None:
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute(f"ALTER ROLE reviewer_owner {attribute}".encode())
        with pytest.raises(psycopg.errors.RaiseException, match="reviewer_owner"):
            conn.execute(SCHEMA_PATH.read_bytes())
        conn.rollback()


# The terminal view


def _review(ledger: Ledger, answers: list[str]) -> None:
    given = iter(answers)
    terminal.review(ledger.approver, lambda prompt: next(given))


@pytest.mark.usefixtures("empty_queue")
def test_escape_sequences_reach_the_terminal_escaped(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = ledger.proposal("LA\x1b[2K\r\u202egood\napproved \\x1b")
    _review(ledger, ["skip"])
    shown = capsys.readouterr().out
    assert not set(shown) & {"\x1b", "\r", "\u202e"}
    assert "LA\\x1b[2K\\r\\u202egood\\napproved \\\\x1b" in shown
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize(
    "blank", [" ", "\u3164", "\u2800", "\u115f", "\u00a0", "\u200b", " \u034f"]
)
def test_blank_padding_cannot_fake_a_line(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], blank: str
) -> None:
    ledger.proposal("LA" + blank * 20 + 'x"  ->  "ok')
    _review(ledger, ["skip"])
    shown = capsys.readouterr().out
    assert blank * 3 not in shown
    assert 'x\\"' in shown


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("hidden", ["\u034f", "\ufe00", "\U000e0100", "\u0301"])
def test_a_character_that_draws_nothing_is_still_shown(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], hidden: str
) -> None:
    ledger.proposal("NY" + hidden)
    _review(ledger, ["skip"])
    shown = capsys.readouterr().out
    assert shown.isascii()
    assert '"NY"  ->  "NY\\' in shown


@pytest.mark.usefixtures("empty_queue")
def test_a_value_too_long_to_show_cannot_be_approved(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = ledger.proposal("x" * 1000)
    _review(ledger, ["approve"])
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"
    shown = capsys.readouterr().out.replace("\n" + terminal.MARK, "")  # may span rows
    assert "1000 characters" in shown


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("answer", ["", "y", "yes", "a", "approve all", "skip"])
def test_terminal_treats_anything_unclear_as_skip(ledger: Ledger, answer: str) -> None:
    pid = ledger.proposal()
    _review(ledger, [answer])
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"


@pytest.mark.usefixtures("empty_queue")
def test_terminal_can_approve_withdraw_and_reject(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = ledger.proposal()
    _review(ledger, ["approve"])
    _review(ledger, ["withdraw"])
    assert ledger.agent.execute(pid)["status"] == "denied_withdrawn_approval"
    _review(ledger, ["reject", "not asked for"])
    assert ledger.agent.execute(pid)["status"] == "denied_rejected"
    shown = capsys.readouterr().out
    assert '"NY"  ->  "LA"' in shown
    assert [s for s in ("approved", "withdrawn", "rejected") if s in shown.split()] == [
        "approved",
        "withdrawn",
        "rejected",
    ]


# One proposal by its id, for those past the 200 that `pending` returns


def _review_one(ledger: Ledger, pid: str, *answers: str) -> None:
    given = iter(answers)
    terminal.review_one(ledger.approver, pid, lambda prompt: next(given))


@pytest.fixture
def past_the_list(ledger: Ledger, empty_queue: None) -> str:
    """A proposal that `pending` leaves out, because 200 older ones are waiting."""
    for i in range(200):
        ledger.proposal(str(i))
    pid = ledger.proposal("last")
    assert pid not in [p["proposal_id"] for p in ledger.approver.pending(200)]
    return pid


@pytest.mark.parametrize("ledger", ["previous"], indirect=True)  # a database that cannot page
def test_a_proposal_past_the_list_can_be_decided_by_id(
    ledger: Ledger, past_the_list: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _review_one(ledger, past_the_list, "approve")
    shown = capsys.readouterr().out
    assert '"NY"  ->  "last"' in shown
    assert "not in the first 200" in shown
    assert "most this database can list" in shown
    assert ledger.agent.execute(past_the_list)["status"] == "execute_once"


def test_a_proposal_past_the_list_can_be_rejected_by_id(ledger: Ledger, past_the_list: str) -> None:
    _review_one(ledger, past_the_list, "reject", "")
    assert ledger.agent.execute(past_the_list)["status"] == "denied_rejected"


def test_a_value_too_long_to_show_cannot_be_approved_by_id(
    ledger: Ledger, past_the_list: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = ledger.proposal("x" * 1000)
    _review_one(ledger, pid, "approve")
    assert "cannot be approved here" in capsys.readouterr().out
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"


@pytest.mark.parametrize("ledger", ["current", "previous"], indirect=True)
def test_a_proposal_past_the_list_whose_field_is_gone_is_not_offered(
    ledger: Ledger, past_the_list: str, capsys: pytest.CaptureFixture[str]
) -> None:
    other = f"{ledger.contact}-other"
    ledger.owner.seed({other: {"city": "NY"}})
    for i in range(200):  # the edit below ends the first 200, so these keep the list full
        ledger.agent.propose(other, {"city": str(i)})
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE reviewer.contacts SET fields = fields - 'city' WHERE name = %s",
            (ledger.contact,),
        )
    _review_one(ledger, past_the_list)  # asks nothing
    assert "out of date" in capsys.readouterr().out


@pytest.mark.usefixtures("empty_queue")
def test_a_listed_proposal_opened_by_id_works_as_in_the_list(ledger: Ledger) -> None:
    pid = ledger.proposal()
    _review_one(ledger, pid.upper(), "approve")
    _review_one(ledger, pid, "withdraw")  # only a live approval is offered this
    assert ledger.agent.execute(pid)["status"] == "denied_withdrawn_approval"


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("ending", ["written", "rejected", "stale"])
def test_a_finished_proposal_opened_by_id_is_not_offered(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], ending: str
) -> None:
    pid = ledger.proposal()
    if ending == "rejected":
        _reject(ledger, pid)
    else:
        done = pid if ending == "written" else ledger.proposal("SF")
        ledger.approve(done)
        assert ledger.agent.execute(done)["status"] == "execute_once"
    _review_one(ledger, pid)  # asks nothing
    assert "can no longer be written" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["", "p", "1' OR '1'='1", "\x1b[2K"])
def test_an_id_that_is_not_an_id_is_refused(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    _review_one(ledger, bad)
    shown = capsys.readouterr().out
    assert "not a proposal id" in shown and "\x1b" not in shown


def test_an_unknown_id_says_so(ledger: Ledger, capsys: pytest.CaptureFixture[str]) -> None:
    _review_one(ledger, str(uuid.uuid4()))
    assert "unknown_proposal" in capsys.readouterr().out


@pytest.mark.parametrize("ledger", ["previous"], indirect=True)  # a database that cannot page
def test_a_full_list_says_what_it_leaves_out(
    ledger: Ledger, past_the_list: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _review(ledger, ["skip"] * 200)
    shown = capsys.readouterr().out
    assert "run this again" not in shown  # skipping all 200 shows the same 200 again
    assert "Skipping does not make room" in shown
    assert "Apply schema.sql again" in shown
    assert "review <proposal-id>" in shown


def test_the_command_takes_an_id(
    ledger: Ledger,
    past_the_list: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("REVIEWER_APPROVER_URL", ledger.db.approver_dsn)
    monkeypatch.setattr("sys.stdin", io.StringIO("approve\n"))
    monkeypatch.setattr("sys.argv", ["ledger", "review", past_the_list])
    terminal.main()
    assert ledger.agent.execute(past_the_list)["status"] == "execute_once"
    monkeypatch.setattr("sys.argv", ["ledger", "review", past_the_list, "more"])
    with pytest.raises(SystemExit, match="proposal-id"):
        terminal.main()
