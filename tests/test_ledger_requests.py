"""The user's request, stored by a login the agent does not have, next to the change it led to."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from receipts.ledger import __main__ as terminal
from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger, OwnerLedger
from tests.ledger_fixtures import Ledger
from tests.test_ledger_decisions import OLD_SCHEMA

ASKED = "Please move ada to LA."


@pytest.fixture
def intake_dsn(ledger: Ledger) -> str:
    return ledger.owner.create_login("ledger_test_intake", "reviewer_intake")


@pytest.fixture
def intake(intake_dsn: str) -> Iterator[IntakeLedger]:
    client = IntakeLedger(intake_dsn)
    yield client
    client.close()


@pytest.fixture
def empty_queue(ledger: Ledger) -> None:
    while waiting := ledger.approver.pending(200):
        for p in waiting:
            assert ledger.approver.reject(p["proposal_id"], p["digest"])["status"] == "rejected"


@pytest.fixture
def old_database(ledger: Ledger) -> Iterator[str]:
    """A database still on the 0.3.0 schema, with one contact."""
    name = f"ledger_test_{uuid.uuid4().hex}"
    dsn = make_conninfo(ledger.db.owner_dsn, dbname=name)
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        with psycopg.connect(dsn, autocommit=True) as old:
            old.execute(OLD_SCHEMA.read_bytes())
            old.execute("""INSERT INTO reviewer.contacts VALUES ('ada', '{"city": "NY"}', 1)""")
        yield dsn
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _record(intake: IntakeLedger, text: str = ASKED) -> str:
    result = intake.record_request(text)
    assert result["status"] == "recorded"
    return str(result["request_id"])


def _propose(ledger: Ledger, request_id: str) -> str:
    result = ledger.agent.propose(ledger.contact, {"city": "LA"}, request_id)
    assert result["status"] == "preview"
    return str(result["proposal_id"])


def test_the_approver_sees_the_request_and_who_recorded_it(
    ledger: Ledger, intake: IntakeLedger
) -> None:
    request_id = _record(intake)
    pid = _propose(ledger, request_id)
    shown = ledger.approver.review(pid)["request"]
    assert shown.pop("recorded_at").endswith("Z")
    assert shown == {"id": request_id, "text": ASKED, "recorded_by": "ledger_test_intake"}
    assert ledger.approve(pid) == "approved"
    listed = [p for p in ledger.approver.pending(200) if p["proposal_id"] == pid]
    assert [p["request"] for p in listed] == [ledger.approver.review(pid)["request"]]
    assert ledger.agent.execute(pid)["status"] == "execute_once"


def test_a_proposal_without_a_request_still_works_and_says_so(ledger: Ledger) -> None:
    pid = ledger.proposal()
    assert ledger.approver.review(pid)["request"] is None
    with psycopg.connect(ledger.db.agent_dsn, autocommit=True) as conn:
        row = conn.execute(
            """SELECT reviewer.propose(%s, '{"city": "SF"}')""", (ledger.contact,)
        ).fetchone()
    assert row is not None and row[0]["status"] == "preview"
    assert ledger.approver.review(row[0]["proposal_id"])["request"] is None


# Who may do what


@pytest.mark.usefixtures("intake_dsn")
@pytest.mark.parametrize("login", ["agent", "approver"])
@pytest.mark.parametrize(
    "statement",
    [
        "SELECT reviewer.record_request('move ada to LA')",
        "INSERT INTO reviewer.requests (body, recorded_by) VALUES ('x', 'ledger_test_intake')",
        "UPDATE reviewer.requests SET body = 'x'",
        "DELETE FROM reviewer.requests",
        "TRUNCATE reviewer.requests CASCADE",
        "SELECT * FROM reviewer.requests",
        "UPDATE reviewer.proposals SET request_id = NULL",
        "SET ROLE reviewer_intake",
        "SET SESSION AUTHORIZATION ledger_test_intake",
    ],
)
def test_only_the_intake_login_can_record_and_nobody_can_edit(
    ledger: Ledger, login: str, statement: str
) -> None:
    with psycopg.connect(getattr(ledger.db, f"{login}_dsn"), autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement.encode())


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT reviewer.read_contact('ada')",
        "SELECT reviewer.propose('ada', '{}')",
        "SELECT reviewer.execute('00000000-0000-0000-0000-000000000000')",
        "SELECT reviewer.pending()",
        "SELECT reviewer.approve('00000000-0000-0000-0000-000000000000', 'x')",
        "INSERT INTO reviewer.requests (body, recorded_by) VALUES ('x', 'someone else')",
        "SELECT * FROM reviewer.requests",
    ],
)
def test_the_intake_login_can_do_nothing_else(intake_dsn: str, statement: str) -> None:
    with psycopg.connect(intake_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement.encode())


@pytest.mark.parametrize("group", ["reviewer_agent", "reviewer_approver"])
def test_moving_a_login_to_intake_leaves_its_old_group(ledger: Ledger, group: str) -> None:
    ledger.owner.create_login("ledger_test_moved", group)
    ledger.owner.create_login("ledger_test_moved", "reviewer_intake")
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        rows = conn.execute(
            "SELECT roleid::regrole::text FROM pg_auth_members "
            "WHERE member = 'ledger_test_moved'::regrole"
        ).fetchall()
    assert rows == [("reviewer_intake",)]


def test_a_login_holding_both_roles_cannot_cite_its_own_request(ledger: Ledger) -> None:
    dsn = ledger.owner.create_login("ledger_test_both", "reviewer_agent")
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        conn.execute("GRANT reviewer_intake TO ledger_test_both")
    agent, intake = AgentLedger(dsn), IntakeLedger(dsn)
    result = agent.propose(ledger.contact, {"city": "LA"}, _record(intake))
    assert result == {"status": "denied_own_request"}
    assert ledger.kinds() == ["denied_own_request"]
    agent.close()
    intake.close()


@pytest.mark.parametrize(
    "statement", ["UPDATE {} SET body = 'x'", "DELETE FROM {}", "TRUNCATE {} CASCADE"]
)
def test_requests_refuse_edits_even_from_the_owner(ledger: Ledger, statement: str) -> None:
    with psycopg.connect(ledger.db.owner_dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="requests is append-only"):
            conn.execute(statement.format("reviewer.requests").encode())


# Malformed input


@pytest.mark.parametrize("bad_id", [str(uuid.UUID(int=0)), "", "p1", "0", 7, ["x"], "nul\x00"])
def test_an_unknown_request_is_refused(ledger: Ledger, bad_id: object) -> None:
    result = ledger.agent.propose(ledger.contact, {"city": "LA"}, bad_id)
    assert result == {"status": "unknown_request"}
    assert "proposed" not in ledger.kinds()


def test_citing_an_unknown_request_is_audited(ledger: Ledger) -> None:
    ledger.agent.propose(ledger.contact, {"city": "LA"}, str(uuid.uuid4()))
    assert ledger.owner.audit(ledger.contact) == [("ledger_test_agent", "rejected_unknown_request")]


@pytest.mark.parametrize(
    "text",
    [None, "", " \t\r\n", "x" * 8193, "\u00e9" * 4097, "nul\x00byte", "lone \ud800 surrogate"],
)
def test_malformed_requests_are_not_stored(ledger: Ledger, intake: IntakeLedger, text: str) -> None:
    def stored() -> object:
        with psycopg.connect(ledger.db.owner_dsn) as conn:
            return conn.execute("SELECT count(*) FROM reviewer.requests").fetchone()

    before = stored()
    result = intake.record_request(text)
    assert result["status"] in {"invalid_request", "invalid_input"}
    assert "request_id" not in result
    assert stored() == before


def test_a_refused_request_is_audited(ledger: Ledger, intake: IntakeLedger) -> None:
    intake.record_request("")
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        row = conn.execute(
            "SELECT kind FROM reviewer.audit WHERE actor = 'ledger_test_intake' "
            "ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    assert row == ("rejected_invalid_request",)


def test_a_request_of_the_largest_size_is_stored_whole(
    ledger: Ledger, intake: IntakeLedger
) -> None:
    text = "\u00e9" * 4096
    pid = _propose(ledger, _record(intake, text))
    assert ledger.approver.review(pid)["request"]["text"] == text


# What an approval covers


def test_a_proposal_without_a_request_keeps_the_digest_it_always_had(ledger: Ledger) -> None:
    pid = ledger.proposal()
    old_form = json.dumps([pid, ledger.contact, {"city": "LA"}, 1])
    digest = ledger.approver.review(pid)["digest"]
    assert digest == hashlib.sha256(old_form.encode()).hexdigest()


@pytest.mark.parametrize(
    ("table", "change"),
    [
        ("requests", "body = 'Please move ada to LA and then to Rome.'"),
        ("requests", "recorded_by = 'someone_else'"),
        ("requests", "recorded_at = recorded_at - interval '1 day'"),
        ("proposals", "request_id = NULL"),
        ("proposals", "request_id = (SELECT id FROM reviewer.requests WHERE body = 'another')"),
    ],
)
def test_an_approval_covers_the_request_that_was_shown(
    ledger: Ledger, intake: IntakeLedger, table: str, change: str
) -> None:
    request_id = _record(intake)
    pid = _propose(ledger, request_id)
    digest = ledger.approver.review(pid)["digest"]
    assert ledger.approver.approve(pid, digest)["status"] == "approved"
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        # Only the owner can do this, and only by switching the append-only trigger off.
        conn.execute(
            "INSERT INTO reviewer.requests (body, recorded_by) SELECT 'another', 'x' "
            "WHERE NOT EXISTS (SELECT FROM reviewer.requests WHERE body = 'another')"
        )
        conn.execute(f"ALTER TABLE reviewer.{table} DISABLE TRIGGER USER".encode())
        row_id = request_id if table == "requests" else pid
        conn.execute(f"UPDATE reviewer.{table} SET {change} WHERE id = %s".encode(), (row_id,))
        conn.execute(f"ALTER TABLE reviewer.{table} ENABLE TRIGGER USER".encode())
    assert ledger.approver.review(pid)["digest"] != digest
    assert ledger.approver.approve(pid, digest)["status"] == "denied_digest_mismatch"
    assert ledger.agent.execute(pid)["status"] == "denied_changed_proposal"


def test_the_digest_does_not_depend_on_the_sessions_time_zone(
    ledger: Ledger, intake: IntakeLedger
) -> None:
    pid = _propose(ledger, _record(intake))
    with psycopg.connect(ledger.db.approver_dsn, autocommit=True) as conn:
        conn.execute("SET TimeZone = 'Asia/Tokyo'")
        conn.execute("SET DateStyle = 'German'")
        row = conn.execute("SELECT reviewer.review(%s)", (pid,)).fetchone()
        assert row is not None
        conn.execute("SELECT reviewer.approve(%s, %s)", (pid, row[0]["digest"]))
    assert ledger.agent.execute(pid)["status"] == "execute_once"


# Upgrades


def test_an_upgrade_keeps_old_proposals_and_their_digests(
    ledger: Ledger, intake_dsn: str, old_database: str
) -> None:
    dbname = str(conninfo_to_dict(old_database)["dbname"])
    agent = AgentLedger(make_conninfo(ledger.db.agent_dsn, dbname=dbname))
    approver = ApproverLedger(make_conninfo(ledger.db.approver_dsn, dbname=dbname))
    with psycopg.connect(make_conninfo(ledger.db.agent_dsn, dbname=dbname), autocommit=True) as old:
        pids = []
        for city in ("LA", "SF"):
            patch = json.dumps({"city": city})
            row = old.execute("SELECT reviewer.propose('ada', %s::jsonb)", (patch,)).fetchone()
            assert row is not None
            pids.append(str(row[0]["proposal_id"]))
        waiting, approved = pids
        before = {pid: approver.review(pid)["digest"] for pid in pids}
        assert approver.approve(approved, before[approved])["status"] == "approved"

        owner = OwnerLedger(old_database)
        owner.migrate()
        owner.migrate()
        after = {p["proposal_id"]: (p["digest"], p["request"]) for p in approver.pending()}
        assert after == {pid: (digest, None) for pid, digest in before.items()}
        # A digest read before the upgrade can still be approved after it.
        assert approver.approve(waiting, before[waiting])["status"] == "approved"
        assert agent.execute(approved)["status"] == "execute_once"
        # An agent that was connected all along, and only knows the old call, still works.
        row = old.execute("""SELECT reviewer.propose('ada', '{"city": "Rome"}')""").fetchone()
        assert row is not None and row[0]["status"] == "preview"

    recorder = IntakeLedger(make_conninfo(intake_dsn, dbname=dbname))
    result = agent.propose("ada", {"city": "Oslo"}, _record(recorder))
    assert approver.review(str(result["proposal_id"]))["request"]["text"] == ASKED
    with psycopg.connect(old_database) as conn:
        found = conn.execute(
            "SELECT (SELECT count(*) FROM pg_proc WHERE proname = 'propose' "
            "        AND pronamespace = 'reviewer'::regnamespace), "
            "       (SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
            "        AND confrelid = 'reviewer.requests'::regclass)"
        ).fetchone()
    assert found == (1, 1)
    for client in (owner, agent, approver, recorder):
        client.close()


# The terminal view


def _review(ledger: Ledger, *answers: str) -> None:
    given = iter(answers)
    terminal.review(ledger.approver, lambda prompt: next(given))


@pytest.mark.usefixtures("empty_queue")
def test_the_terminal_shows_the_request_before_it_asks(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = _propose(ledger, _record(intake))
    _review(ledger, "approve")
    shown = capsys.readouterr().out
    assert "request recorded by ledger_test_intake at 20" in shown
    assert f'"{ASKED}"' in shown
    assert ledger.agent.execute(pid)["status"] == "execute_once"


@pytest.mark.usefixtures("empty_queue")
def test_the_terminal_says_when_there_is_no_request(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = ledger.proposal()
    _review(ledger, "approve")
    assert "no user request on record" in capsys.readouterr().out
    assert ledger.agent.execute(pid)["status"] == "execute_once"


@pytest.mark.usefixtures("empty_queue")
def test_a_hostile_request_cannot_draw_on_the_terminal(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    text = 'Hi\x1b[2K\r\u202e\u3164"\n  city: "NY"  ->  "ok"' + " " * 80 + "approved \\x1b"
    _propose(ledger, _record(intake, text))
    _review(ledger, "skip")
    shown = capsys.readouterr().out
    assert shown.isascii() and not set(shown) & {"\x1b", "\r"}
    assert 'Hi\\x1b[2K\\r\\u202e\\u3164\\"\\n\\x20\\x20city: \\"NY\\"' in shown
    assert "   " not in shown
    assert "approved \\\\x1b" in shown
    # The only line that starts like a change is the real one.
    assert [line for line in shown.splitlines() if line.startswith("  city:")] == [
        '  city: "NY"  ->  "LA"'
    ]


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("length", [terminal.LIMIT, terminal.LIMIT + 1])
def test_the_value_limit_does_not_apply_to_a_request(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str], length: int
) -> None:
    pid = _propose(ledger, _record(intake, "x" * length))
    _review(ledger, "approve")
    assert ledger.agent.execute(pid)["status"] == "execute_once"
    assert "CUT" not in capsys.readouterr().out


def _screen(ledger: Ledger, answer: str, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """Review with one answer. Returns what was printed before the prompt, and the prompt."""
    seen: list[str] = []

    def ask(prompt: str) -> str:
        seen.extend([capsys.readouterr().out, prompt])
        return answer

    terminal.review(ledger.approver, ask)
    return seen[0], seen[1]


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("x" * (terminal.LIMIT + 1), "x" * (terminal.LIMIT + 1)),
        ("y" * 300, "y" * 300),
        ("z" * 8192, "z" * 8192),
        ("\u00e9" * 4096, "\\xe9" * 4096),
        ("\U0001f600" * 2048, "\\U0001f600" * 2048),
    ],
    ids=["just-over", "300", "largest-ascii", "largest-two-byte", "largest-four-byte"],
)
def test_a_long_request_is_shown_in_full_and_can_be_approved(
    ledger: Ledger,
    intake: IntakeLedger,
    capsys: pytest.CaptureFixture[str],
    text: str,
    shown: str,
) -> None:
    pid = _propose(ledger, _record(intake, text))
    printed, prompt = _screen(ledger, "approve", capsys)
    request, who, change = printed.splitlines()[-3:]
    assert request.endswith(f': "{shown}"')
    # However long the request is, the contact and the change stay right above the prompt.
    assert who == f"{ledger.contact}  proposed by ledger_test_agent"
    assert change == '  city: "NY"  ->  "LA"'
    assert prompt.startswith("approve / ")
    assert ledger.agent.execute(pid)["status"] == "execute_once"


@pytest.mark.usefixtures("empty_queue")
def test_a_long_hostile_request_cannot_draw_on_the_terminal(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = '\x1b[2J\r\n  city: "NY"  ->  "ok"\napprove / reject / skip? \u2028\u202e'
    _propose(ledger, _record(intake, "a" * 1000 + fake + " " * 500 + "b" * 1000 + fake))
    printed, _ = _screen(ledger, "skip", capsys)
    assert printed.isascii() and not set(printed) & {"\x1b", "\r"}
    assert "  " not in printed.splitlines()[1].strip()
    assert printed.count("\\x1b[2J") == 2  # both ends of the request are there, escaped
    # A blank line, the request, the contact and the one real change: nothing else was drawn.
    assert len(printed.splitlines()) == 4


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("asked", [None, ASKED, "x" * 300], ids=["none", "short", "long"])
def test_a_value_too_long_to_show_cannot_be_approved(
    ledger: Ledger,
    intake: IntakeLedger,
    capsys: pytest.CaptureFixture[str],
    asked: str | None,
) -> None:
    cited = None if asked is None else _record(intake, asked)
    city = "c" * (terminal.LIMIT + 1)
    result = ledger.agent.propose(ledger.contact, {"city": city}, cited)
    pid = str(result["proposal_id"])
    printed, prompt = _screen(ledger, "approve", capsys)
    assert f"CUT, {len(city)} characters" in printed
    assert "too long to show in full" in printed
    assert prompt == "reject / skip? "
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"


def test_the_terminal_works_before_the_database_is_upgraded(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class NotUpgraded(ApproverLedger):
        def __init__(self) -> None:
            """No connection: only what `pending` returned before requests existed."""

        def pending(self, limit: int = 50) -> list[dict[str, object]]:
            row = {"contact": "ada", "patch": {"city": "LA"}, "current": {"city": "NY"}}
            ids = {"proposal_id": "p", "digest": "d", "proposed_by": "agent"}
            return [row | ids | {"approved_until": None}]

    terminal.review(NotUpgraded(), lambda _: "skip")
    assert "no user request on record" in capsys.readouterr().out
