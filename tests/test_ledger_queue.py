"""The approver can find every open proposal, and one login cannot fill the queue.

Open means what `pending` lists: not written, not rejected, and not out of date.
"""

from __future__ import annotations

import io
import multiprocessing
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from multiprocessing.synchronize import Barrier

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from receipts.bench.__main__ import _postgres
from receipts.ledger import __main__ as terminal
from receipts.ledger.client import AgentLedger, ApproverLedger, OwnerLedger
from tests.ledger_fixtures import Database, Ledger

WORKERS = 8
START = "00000000-0000-0000-0000-000000000000"  # lists from the oldest


class Agent:
    """A login of its own, so its count starts at zero and its limit is not shared."""

    def __init__(self, ledger: Ledger, limit: int | None) -> None:
        self.ledger = ledger
        self.login = f"ledger_test_cap_{uuid.uuid4().hex[:12]}"
        dsn = ledger.owner.create_login(self.login, "reviewer_agent")
        # A call that waits for a lock without end then fails its test instead of hanging it.
        self.dsn = make_conninfo(dsn, options="-c statement_timeout=20s")
        if limit is not None:
            ledger.owner.set_max_open(limit, self.login)
        self.client = AgentLedger(self.dsn)

    def propose(self, city: str = "LA") -> str:
        """The status."""
        return str(self.client.propose(self.ledger.contact, {"city": city})["status"])

    def made(self, city: str = "LA") -> str:
        """The id of a proposal that must be accepted."""
        result = self.client.propose(self.ledger.contact, {"city": city})
        assert result["status"] == "preview"
        return str(result["proposal_id"])

    def open(self) -> int:
        """What the approver finds of it, over every page."""
        rows = _every_page(self.ledger.approver, 200)
        return [p["proposed_by"] for p in rows].count(self.login)

    def stored(self) -> int:
        with psycopg.connect(self.ledger.db.owner_dsn) as conn:
            row = conn.execute(
                "SELECT count(*) FROM reviewer.proposals WHERE proposed_by = %s", (self.login,)
            ).fetchone()
        assert row is not None
        return int(row[0])


@pytest.fixture
def new_agent(ledger: Ledger) -> Iterator[Callable[[int | None], Agent]]:
    made: list[Agent] = []

    def make(limit: int | None) -> Agent:
        made.append(Agent(ledger, limit))
        return made[-1]

    yield make
    for agent in made:
        agent.client.close()
        with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(agent.login)))


@pytest.fixture
def empty_queue(ledger: Ledger) -> None:
    while waiting := ledger.approver.pending(200):
        for p in waiting:
            assert ledger.approver.reject(p["proposal_id"], p["digest"])["status"] == "rejected"


@pytest.fixture
def default_limit(ledger: Ledger) -> Iterator[Callable[[int], None]]:
    """Changes the limit that every login without its own gets, and puts it back."""
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        row = conn.execute("SELECT max_open FROM reviewer.settings").fetchone()
        assert row is not None
        yield ledger.owner.set_max_open
        conn.execute("DELETE FROM reviewer.settings")
        conn.execute("INSERT INTO reviewer.settings (max_open) VALUES (%s)", row)


def _every_page(
    approver: ApproverLedger, size: int, after: str | None = None
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    while page := approver.pending_after(after, size):
        assert len(page) <= size
        assert not {*_ids(page)} & {after, *_ids(rows)}  # or this could go round for ever
        rows += page
        after = str(page[-1]["proposal_id"])
    return rows


def _ids(rows: list[dict[str, object]]) -> list[str]:
    return [str(row["proposal_id"]) for row in rows]


def _reject(ledger: Ledger, pid: str) -> None:
    digest = ledger.approver.review(pid)["digest"]
    assert ledger.approver.reject(pid, digest)["status"] == "rejected"


# The limit


def test_a_login_without_a_limit_of_its_own_gets_the_default(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    agent = new_agent(None)
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute("SELECT max_open FROM reviewer.settings").fetchone()
    assert row == (50,)
    statuses = [agent.propose(str(i)) for i in range(52)]
    assert statuses == ["preview"] * 50 + ["denied_too_many_open"] * 2
    assert agent.stored() == agent.open() == 50


@pytest.mark.parametrize("limit", [1, 3])
def test_a_refusal_says_why_is_audited_and_stores_no_proposal(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], limit: int
) -> None:
    agent = new_agent(limit)
    for i in range(limit):
        agent.made(str(i))
    result = agent.client.propose(ledger.contact, {"city": "Rome"})
    assert result == {"status": "denied_too_many_open", "max_open": limit}
    assert ledger.owner.audit(ledger.contact) == [
        *[(agent.login, "proposed")] * limit,
        (agent.login, "denied_too_many_open"),
    ]
    assert agent.stored() == limit


@pytest.mark.parametrize(
    "state", ["waiting", "approved", "expired", "withdrawn", "rejected", "written", "stale"]
)
def test_what_counts_is_what_the_approver_still_sees(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], state: str
) -> None:
    agent = new_agent(1)
    pid = agent.made()
    if state == "rejected":
        _reject(ledger, pid)
    elif state == "stale":
        with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE reviewer.contacts SET fields = fields WHERE name = %s", (ledger.contact,)
            )
    elif state != "waiting":
        assert ledger.approve(pid, ttl_seconds=0 if state == "expired" else 900) == "approved"
    if state == "withdrawn":
        digest = ledger.approver.review(pid)["digest"]
        assert ledger.approver.withdraw(pid, digest)["status"] == "withdrawn"
    if state == "written":
        assert agent.client.execute(pid)["status"] == "execute_once"

    is_open = state not in {"rejected", "written", "stale"}
    assert agent.open() == is_open
    assert agent.propose("Rome") == ("denied_too_many_open" if is_open else "preview")


class _Race:
    barrier: Barrier


def _set_barrier(barrier: Barrier) -> None:
    _Race.barrier = barrier


def _propose_at_once(args: tuple[str, str, int]) -> list[str]:
    dsn, contact, calls = args
    agent = AgentLedger(dsn)
    _Race.barrier.wait(timeout=30)  # every worker is connected before any proposes
    statuses = [str(agent.propose(contact, {"city": str(i)})["status"]) for i in range(calls)]
    agent.close()
    return statuses


@pytest.mark.parametrize(("limit", "calls"), [(1, 1), (10, 5)])
def test_eight_processes_on_one_login_cannot_pass_its_limit(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], limit: int, calls: int
) -> None:
    agent = new_agent(limit)
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(WORKERS)
    job = (agent.dsn, ledger.contact, calls)
    with context.Pool(WORKERS, initializer=_set_barrier, initargs=(barrier,)) as pool:
        answers = pool.map(_propose_at_once, [job] * WORKERS, chunksize=1)
    statuses = Counter(status for answer in answers for status in answer)
    assert statuses == {"preview": limit, "denied_too_many_open": WORKERS * calls - limit}
    assert agent.stored() == agent.open() == limit


def test_a_call_waits_for_an_uncommitted_one_of_the_same_login_and_counts_it(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    """The race above, in the one order that matters, without relying on timing to hit it."""
    agent = new_agent(1)
    heard: list[str] = []
    with psycopg.connect(agent.dsn) as first:
        first.execute('SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,))
        second = threading.Thread(target=lambda: heard.append(agent.propose()))
        second.start()
        time.sleep(0.5)
        assert heard == []
        first.commit()
        second.join(timeout=10)
    assert heard == ["denied_too_many_open"]
    assert agent.stored() == 1


def test_a_login_that_holds_a_proposal_uncommitted_hears_busy_and_blocks_no_other(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    agent, other = new_agent(5), new_agent(5)
    with psycopg.connect(agent.dsn) as held:
        held.execute('SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,))
        started = time.monotonic()
        assert other.propose() == "preview"
        assert time.monotonic() - started < 2
        assert agent.propose() == "busy"
        assert time.monotonic() - started < 10
        held.rollback()
    assert agent.stored() == 0
    assert (agent.login, "denied_busy") in ledger.owner.audit(ledger.contact)
    assert agent.propose() == "preview"


def test_an_execute_held_open_on_one_contact_does_not_block_proposals_for_others(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    agent = new_agent(5)
    other = f"{ledger.contact}-other"
    ledger.owner.seed({other: {"city": "NY"}})
    pid = ledger.proposal()
    ledger.approve(pid)
    heard: list[str] = []
    with psycopg.connect(ledger.db.agent_dsn) as held:
        held.execute("SELECT reviewer.execute(%s)", (pid,))
        blocked = threading.Thread(target=lambda: heard.append(agent.propose()))
        blocked.start()
        time.sleep(0.5)
        started = time.monotonic()
        second = AgentLedger(agent.dsn)
        assert second.propose(other, {"city": "LA"})["status"] == "preview"
        second.close()
        assert time.monotonic() - started < 2
        assert heard == []  # so the call above did run while this one waited
        blocked.join(timeout=10)
        held.rollback()
    assert heard == ["busy"]


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_an_old_snapshot_cannot_hide_proposals_from_the_count(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], level: str
) -> None:
    agent = new_agent(1)
    with psycopg.connect(agent.dsn, autocommit=True) as old:
        old.execute(f"BEGIN ISOLATION LEVEL {level}".encode())
        old.execute("SELECT reviewer.read_contact(%s)", (ledger.contact,))  # takes the snapshot
        agent.made()
        row = old.execute(
            'SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,)
        ).fetchone()
        old.execute("COMMIT")
    assert row == ({"status": "denied_isolation_level"},)
    assert agent.stored() == 1
    assert (agent.login, "denied_isolation_level") in ledger.owner.audit(ledger.contact)


def test_one_login_at_its_limit_leaves_the_others_alone(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    full, other = new_agent(1), new_agent(2)
    full.made()
    assert full.propose() == "denied_too_many_open"
    assert [other.propose() for _ in range(3)] == ["preview", "preview", "denied_too_many_open"]


def test_switching_role_does_not_change_whose_limit_counts(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    agent = new_agent(1)
    agent.made()
    with psycopg.connect(agent.dsn, autocommit=True) as conn:
        conn.execute("SET ROLE reviewer_agent")
        row = conn.execute(
            'SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,)
        ).fetchone()
    assert row is not None and row[0]["status"] == "denied_too_many_open"


def test_several_logins_together_can_still_fill_the_queue(
    new_agent: Callable[[int | None], Agent],
) -> None:
    """A limit of the limit, not a fix."""
    agents = [new_agent(2) for _ in range(3)]
    assert [agent.propose() for agent in agents * 2] == ["preview"] * 6
    assert sum(agent.open() for agent in agents) == 6


# Who can change it


@pytest.mark.parametrize("login", ["agent", "approver"])
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE reviewer.settings SET max_open = 1000",
        "DELETE FROM reviewer.settings",
        "SELECT * FROM reviewer.settings",
        "INSERT INTO reviewer.limits VALUES ('ledger_test_someone', 1000)",
        "UPDATE reviewer.limits SET max_open = 1000",
        "DELETE FROM reviewer.limits",
        "SELECT * FROM reviewer.limits",
        "SELECT * FROM reviewer.limits FOR UPDATE",
        "INSERT INTO reviewer.proposers VALUES ('ledger_test_someone')",
        "DELETE FROM reviewer.proposers",
        "SELECT * FROM reviewer.proposers FOR UPDATE",
        "SELECT * FROM reviewer.open_proposals",
        "INSERT INTO reviewer.proposals (contact, patch, base_version, proposed_by) "
        "SELECT 'ada', '{}', 1, 'ledger_test_someone'",
        "SET SESSION AUTHORIZATION ledger_test_agent",
        "ALTER FUNCTION reviewer.propose(text, jsonb, uuid) RESET ALL",
    ],
)
def test_only_the_owner_can_change_a_limit_or_count_against_another_login(
    ledger: Ledger, login: str, statement: str
) -> None:
    if login == "agent" and "AUTHORIZATION" in statement:
        statement = statement.replace("ledger_test_agent", "ledger_test_approver")
    with psycopg.connect(getattr(ledger.db, f"{login}_dsn"), autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement.encode())


def test_the_owner_can_raise_lower_and_remove_the_limit_of_one_login(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], default_limit: Callable[[int], None]
) -> None:
    agent = new_agent(3)
    first = [agent.made(str(i)) for i in range(3)]
    ledger.owner.set_max_open(1, agent.login)  # below what is open: nothing is lost
    assert agent.propose() == "denied_too_many_open"
    assert agent.open() == 3
    assert ledger.approve(first[0]) == "approved"
    for pid in first[1:]:
        assert agent.propose() == "denied_too_many_open"
        _reject(ledger, pid)
    assert agent.propose() == "denied_too_many_open"  # one is open, and one is the limit
    assert agent.client.execute(first[0])["status"] == "execute_once"
    agent.made()
    ledger.owner.set_max_open(2, agent.login)
    agent.made()
    assert agent.propose() == "denied_too_many_open"
    default_limit(3)
    ledger.owner.set_max_open(None, agent.login)
    agent.made()
    assert agent.propose() == "denied_too_many_open"


@pytest.fixture
def owner(ledger: Ledger) -> Iterator[OwnerLedger]:
    """An owner whose calls end with an error, and not never, if they have to wait."""
    dsn = make_conninfo(ledger.db.owner_dsn, options="-c statement_timeout=5s")
    client = OwnerLedger(dsn)
    yield client
    client.close()


@pytest.mark.parametrize("own", [None, 3])
def test_a_proposal_held_open_cannot_stop_the_owner_from_lowering_the_limit(
    ledger: Ledger, owner: OwnerLedger, new_agent: Callable[[int | None], Agent], own: int | None
) -> None:
    agent = new_agent(own)
    with psycopg.connect(agent.dsn) as held:
        held.execute('SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,))
        started = time.monotonic()
        owner.set_max_open(1, agent.login)
        assert time.monotonic() - started < 2
        held.commit()
    assert agent.propose() == "denied_too_many_open"
    assert agent.stored() == 1


def test_a_proposal_held_open_cannot_stop_the_owner_from_removing_a_limit_or_changing_the_default(
    ledger: Ledger,
    owner: OwnerLedger,
    new_agent: Callable[[int | None], Agent],
    default_limit: Callable[[int], None],
) -> None:
    agent = new_agent(1)
    with psycopg.connect(agent.dsn) as held:
        held.execute('SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,))
        started = time.monotonic()
        owner.set_max_open(None, agent.login)
        owner.set_max_open(None, agent.login)  # nothing left to remove is not an error
        owner.set_max_open(2)  # `default_limit` puts the old one back
        assert time.monotonic() - started < 2
        held.commit()
    assert [agent.propose(), agent.propose()] == ["preview", "denied_too_many_open"]


def test_a_call_already_waiting_its_turn_goes_by_the_new_limit(
    ledger: Ledger, owner: OwnerLedger, new_agent: Callable[[int | None], Agent]
) -> None:
    agent = new_agent(2)
    heard: list[str] = []
    with psycopg.connect(agent.dsn) as held:
        held.execute('SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,))
        waiting = threading.Thread(target=lambda: heard.append(agent.propose()))
        waiting.start()
        time.sleep(0.5)
        owner.set_max_open(1, agent.login)
        assert heard == []  # so it did start before the limit changed
        held.commit()
        waiting.join(timeout=10)
    assert heard == ["denied_too_many_open"]


def test_the_default_applies_at_once_to_every_login_without_its_own(
    new_agent: Callable[[int | None], Agent], default_limit: Callable[[int], None]
) -> None:
    plain, own = new_agent(None), new_agent(2)
    default_limit(1)
    assert [plain.propose(), plain.propose()] == ["preview", "denied_too_many_open"]
    assert [own.propose(), own.propose()] == ["preview", "preview"]


@pytest.mark.parametrize("limit", [0, -1])
def test_an_invalid_limit_is_refused_and_the_old_one_stays(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], limit: int
) -> None:
    agent = new_agent(1)
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        before = conn.execute("SELECT max_open FROM reviewer.settings").fetchall()
        for login in (None, agent.login):
            with pytest.raises(psycopg.errors.CheckViolation):
                ledger.owner.set_max_open(limit, login)
        assert conn.execute("SELECT max_open FROM reviewer.settings").fetchall() == before
    assert [agent.propose(), agent.propose()] == ["preview", "denied_too_many_open"]


def test_a_limit_for_nobody_is_refused(ledger: Ledger) -> None:
    with pytest.raises(psycopg.errors.NotNullViolation):
        ledger.owner.set_max_open(None)
    with pytest.raises(ValueError, match="ledger_test_typo"):
        ledger.owner.set_max_open(1, "ledger_test_typo")


def test_a_missing_default_refuses_instead_of_allowing(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], default_limit: Callable[[int], None]
) -> None:
    agent = new_agent(None)
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM reviewer.settings")
    result = agent.client.propose(ledger.contact, {"city": "LA"})
    assert result == {"status": "denied_too_many_open", "max_open": None}
    assert agent.stored() == 0
    default_limit(1)  # puts the row back
    agent.made()


def test_applying_the_schema_again_keeps_the_limits(
    ledger: Ledger, new_agent: Callable[[int | None], Agent], default_limit: Callable[[int], None]
) -> None:
    plain, own = new_agent(None), new_agent(2)
    default_limit(1)
    ledger.owner.migrate()
    assert [plain.propose(), plain.propose()] == ["preview", "denied_too_many_open"]
    assert [own.propose() for _ in range(3)] == ["preview", "preview", "denied_too_many_open"]


@pytest.mark.parametrize("limit", [1, None])
@pytest.mark.parametrize("role", ["reviewer_agent", "reviewer_owner"])
def test_a_limit_for_a_role_that_cannot_log_in_is_refused(
    ledger: Ledger, role: str, limit: int | None
) -> None:
    """Proposals count against the login, so a limit on its group would limit nobody."""
    with pytest.raises(ValueError, match=role):
        ledger.owner.set_max_open(limit, role)


# Every open proposal can be found


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("size", [1, 2, 3, 7, 200])
def test_the_pages_list_every_open_proposal_once_oldest_first(ledger: Ledger, size: int) -> None:
    made = [ledger.proposal(str(i)) for i in range(7)]
    ledger.approve(made[4])
    _reject(ledger, made[2])
    rows = _every_page(ledger.approver, size)
    assert _ids(rows) == [made[i] for i in (0, 1, 3, 4, 5, 6)]
    # The same rows as the plain list, which only puts the approved one first.
    plain = ledger.approver.pending(200)
    assert _ids(plain) == [made[i] for i in (4, 0, 1, 3, 5, 6)]
    assert sorted(rows, key=str) == sorted(plain, key=str)


@pytest.mark.usefixtures("empty_queue")
def test_more_than_two_hundred_can_all_be_found(ledger: Ledger) -> None:
    made = [ledger.proposal(str(i)) for i in range(401)]
    assert len(ledger.approver.pending(10**6)) == 200
    assert len(ledger.approver.pending_after(None, 10**6)) == 200
    assert _ids(_every_page(ledger.approver, 200)) == made


@pytest.mark.usefixtures("empty_queue")
def test_proposals_made_at_the_same_moment_are_listed_once(ledger: Ledger) -> None:
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        rows = conn.execute(
            "INSERT INTO reviewer.proposals (contact, patch, base_version, proposed_by, "
            "proposed_at) SELECT %s, '{\"city\": \"LA\"}', 1, 'ledger_test_agent', now() "
            "FROM generate_series(1, 9) RETURNING id",
            (ledger.contact,),
        ).fetchall()
    assert _ids(_every_page(ledger.approver, 2)) == sorted(str(row[0]) for row in rows)


@pytest.mark.usefixtures("empty_queue")
def test_changes_between_two_pages_neither_hide_nor_repeat_another_proposal(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    made = [ledger.proposal(str(i)) for i in range(8)]
    ledger.approve(made[1])
    first = _ids(ledger.approver.pending_after(None, 3))
    assert first == made[:3]
    new = new_agent(1).made()
    ledger.approve(made[6])  # approved ones come first in the plain list, already read here
    withdrawn = ledger.approver.review(made[1])["digest"]
    assert ledger.approver.withdraw(made[1], withdrawn)["status"] == "withdrawn"
    _reject(ledger, made[2])  # the last one read, which is where the next page starts
    _reject(ledger, made[4])
    rest = _ids(_every_page(ledger.approver, 2, after=first[-1]))
    assert rest == [made[3], made[5], made[6], made[7], new]


@pytest.mark.usefixtures("empty_queue")
def test_a_proposal_committed_late_is_found_from_the_start(
    ledger: Ledger, new_agent: Callable[[int | None], Agent]
) -> None:
    """A known limit: it is older than where the approver already is."""
    agent = new_agent(1)
    with psycopg.connect(agent.dsn) as held:
        row = held.execute(
            'SELECT reviewer.propose(%s, \'{"city": "SF"}\')', (ledger.contact,)
        ).fetchone()
        assert row is not None
        read = ledger.proposal()
        assert _ids(ledger.approver.pending_after(None)) == [read]
        held.commit()
    assert ledger.approver.pending_after(read) == []
    assert _ids(_every_page(ledger.approver, 200)) == [row[0]["proposal_id"], read]


@pytest.mark.parametrize(
    "cursor", ["00000000-0000-0000-0000-000000000001", "ffffffff-ffff-ffff-ffff-ffffffffffff"]
)
def test_an_unknown_cursor_is_an_error_and_not_an_empty_page(ledger: Ledger, cursor: str) -> None:
    with pytest.raises(psycopg.errors.InvalidParameterValue, match=cursor):
        ledger.approver.pending_after(cursor)


@pytest.mark.parametrize("cursor", ["", "p1", "1' OR '1'='1", "nul\x00"])
def test_a_malformed_cursor_is_an_error(ledger: Ledger, cursor: str) -> None:
    with pytest.raises(ValueError):
        ledger.approver.pending_after(cursor)


def test_the_id_of_a_request_or_contact_is_not_a_cursor(ledger: Ledger) -> None:
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute(
            "INSERT INTO reviewer.requests (body, recorded_by) VALUES ('x', 'y') RETURNING id"
        ).fetchone()
    assert row is not None
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        ledger.approver.pending_after(str(row[0]))


@pytest.mark.usefixtures("empty_queue")
def test_calls_from_before_paging_answer_as_they_did(ledger: Ledger) -> None:
    made = [ledger.proposal(str(i)) for i in range(3)]
    ledger.approve(made[2])
    with psycopg.connect(ledger.db.approver_dsn, autocommit=True) as conn:
        for call, count in (("", 3), ("NULL", 3), ("2", 2), ("0", 0), ("-5", 0), ("2, NULL", 2)):
            row = conn.execute(f"SELECT reviewer.pending({call})".encode()).fetchone()
            assert row is not None
            assert _ids(row[0]) == [made[2], made[0], made[1]][:count]


# The terminal


def _answering(*answers: str) -> Callable[[str], str]:
    """Gives these answers, then ends like a closed terminal."""
    given = iter(answers)

    def ask(prompt: str) -> str:
        try:
            return next(given)
        except StopIteration:
            raise EOFError from None

    return ask


@pytest.fixture
def long_queue(ledger: Ledger, empty_queue: None) -> list[str]:
    """Three more than one page of the terminal holds. The last but one is approved."""
    made = [ledger.proposal(f"city-{i}") for i in range(terminal.SHOWN + 3)]
    ledger.approve(made[-2])
    return made


def _cities(printed: str) -> list[int]:
    lines = printed.replace("\n" + terminal.MARK, "").split('"  ->  "city-')[1:]
    return [int(line.split('"')[0]) for line in lines]


def test_the_terminal_shows_every_open_proposal_once(
    ledger: Ledger, long_queue: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    count = len(long_queue)
    terminal.review(ledger.approver, _answering(*["skip"] * (count - 1), "approve"))
    shown = capsys.readouterr().out
    assert _cities(shown) == [count - 2, *range(count - 2), count - 1]
    assert shown.split()[-1] == "approved"
    assert ledger.agent.execute(long_queue[-1])["status"] == "execute_once"


def test_a_stopped_review_can_go_on_where_it_was(
    ledger: Ledger,
    long_queue: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("REVIEWER_APPROVER_URL", ledger.db.approver_dsn)
    monkeypatch.setattr("sys.argv", ["ledger", "review"])
    monkeypatch.setattr("sys.stdin", io.StringIO("skip\n" * 11))  # the approved one, then ten
    terminal.main()
    shown = capsys.readouterr().out
    command = f"python -m receipts.ledger review --after {long_queue[9]}"
    assert command in shown
    monkeypatch.setattr("sys.argv", ["ledger", *command.split()[3:]])
    monkeypatch.setattr("sys.stdin", io.StringIO("skip\n" * len(long_queue)))
    terminal.main()
    assert _cities(capsys.readouterr().out) == list(range(10, len(long_queue)))


def test_stopping_at_an_approved_one_does_not_offer_to_skip_the_older_ones(
    ledger: Ledger, long_queue: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.review(ledger.approver, _answering("skip"))
    shown = capsys.readouterr().out
    assert _cities(shown) == [len(long_queue) - 2, 0]
    assert "--after" not in shown and shown.endswith("stopped\n")


@pytest.mark.usefixtures("empty_queue")
def test_a_short_queue_prints_nothing_about_pages(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    for city in ("LA", "SF"):
        ledger.proposal(city)
    terminal.review(ledger.approver, _answering("skip"))
    shown = capsys.readouterr().out
    assert shown.endswith("stopped\n") and "--after" not in shown
    terminal.review(ledger.approver, _answering("reject", "", "reject", ""))
    assert "--after" not in capsys.readouterr().out
    terminal.review(ledger.approver, _answering())
    assert capsys.readouterr().out == "Nothing is waiting.\n"


def test_any_open_proposal_can_be_opened_by_id_with_its_state(
    ledger: Ledger, long_queue: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    last = long_queue[-1]
    terminal.review_one(ledger.approver, last, _answering("approve"))
    terminal.review_one(ledger.approver, last, _answering("withdraw"))  # only if shown approved
    assert ledger.agent.execute(last)["status"] == "denied_withdrawn_approval"
    terminal.review_one(ledger.approver, last, _answering("reject", ""))
    capsys.readouterr()
    terminal.review_one(ledger.approver, last, _answering())
    assert "can no longer be written" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("after", "message"),
    [
        ("00000000-0000-0000-0000-000000000001", "no proposal"),
        ("p1", "not a proposal id"),
        ("\x1b[2K", "not a prop"),
    ],
)
def test_the_terminal_says_when_it_cannot_start_there(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, after: str, message: str
) -> None:
    monkeypatch.setenv("REVIEWER_APPROVER_URL", ledger.db.approver_dsn)
    monkeypatch.setattr("sys.argv", ["ledger", "review", "--after", after])
    with pytest.raises(SystemExit, match=message) as ended:
        terminal.main()
    assert "\x1b" not in str(ended.value)


@pytest.mark.usefixtures("empty_queue")
def test_nothing_after_the_last_one_is_not_called_an_empty_queue(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    made = [ledger.proposal(city) for city in ("LA", "SF")]
    terminal.review(ledger.approver, _answering(), after=made[-1])
    assert capsys.readouterr().out == "Nothing newer is waiting.\n"


@pytest.mark.parametrize("extra", [["--after"], ["--after", START, "more"], ["--before", START]])
def test_a_wrong_command_shows_the_usage(monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> None:
    monkeypatch.setattr("sys.argv", ["ledger", "review", *extra])
    with pytest.raises(SystemExit, match="usage"):
        terminal.main()


# An installed schema, and the other users of the ledger


@pytest.mark.parametrize("ledger", ["previous"], indirect=True)
def test_an_upgrade_keeps_a_queue_that_is_over_the_new_limit(ledger: Ledger) -> None:
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute("SELECT to_regclass('reviewer.settings')").fetchone()
    assert row == (None,)  # so this really starts from the old schema
    made = [ledger.proposal(str(i)) for i in range(51)]
    ledger.approve(made[3])
    before = ledger.approver.pending(200)

    # Connected since before the upgrade, and only know the old calls.
    with (
        psycopg.connect(ledger.db.agent_dsn, autocommit=True) as agent,
        psycopg.connect(ledger.db.approver_dsn, autocommit=True) as approver,
    ):
        agent.execute("SELECT reviewer.read_contact(%s)", (ledger.contact,))
        approver.execute("SELECT reviewer.pending(1)")
        ledger.owner.migrate()
        ledger.owner.migrate()
        row = approver.execute("SELECT reviewer.pending(200)").fetchone()
        assert row == (before,)
        propose = 'SELECT reviewer.propose(%s, \'{"city": "Rome"}\')'
        row = agent.execute(propose, (ledger.contact,)).fetchone()
        assert row == ({"status": "denied_too_many_open", "max_open": 50},)
        ledger.owner.set_max_open(52, "ledger_test_agent")
        row = agent.execute(propose, (ledger.contact,)).fetchone()
        assert row is not None and row[0]["status"] == "preview"
    assert _ids(_every_page(ledger.approver, 20)) == [*made, row[0]["proposal_id"]]
    assert ledger.agent.execute(made[3])["status"] == "execute_once"
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        found = conn.execute(
            "SELECT proname, count(*) FROM pg_proc WHERE pronamespace = 'reviewer'::regnamespace "
            "AND proname IN ('pending', 'propose') GROUP BY 1 ORDER BY 1"
        ).fetchall()
    assert found == [("pending", 1), ("propose", 1)]


def test_the_benchmark_login_is_not_limited(
    database: Database, default_limit: Callable[[int], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a long run could answer differently in memory, which has no limit."""
    monkeypatch.setenv("LEDGER_DATABASE_URL", database.owner_dsn)
    default_limit(1)
    with ExitStack() as stack:
        backend = _postgres(stack)()
        answers = [backend.propose("ada", {"city": str(i)})["status"] for i in range(3)]
    assert answers == ["preview"] * 3


@pytest.mark.parametrize("ledger", ["previous"], indirect=True)
def test_going_on_from_a_proposal_needs_the_upgrade_and_says_so(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEWER_APPROVER_URL", ledger.db.approver_dsn)
    monkeypatch.setattr("sys.argv", ["ledger", "review", "--after", ledger.proposal()])
    with pytest.raises(SystemExit, match="apply schema.sql again"):
        terminal.main()
