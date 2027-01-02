"""The user's request, stored by a login the agent does not have, next to the change it led to."""

from __future__ import annotations

import hashlib
import json
import os
import random
import uuid
from collections.abc import Iterator
from itertools import accumulate, dropwhile, takewhile

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from receipts.ledger import __main__ as terminal
from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger, OwnerLedger
from tests.ledger_fixtures import Ledger
from tests.test_ledger_decisions import OLD_SCHEMA

ASKED = "Please move ada to LA."
MARK = "  | "  # what starts each row of a request or a change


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


def _set_width(monkeypatch: pytest.MonkeyPatch, stdout: int | None, stdin: int | None) -> None:
    """Give each stream a terminal of that many columns, or none."""

    def size(fd: int) -> os.terminal_size:
        columns = {0: stdin, 1: stdout}.get(fd)
        if columns is None:
            raise OSError("not a terminal")
        return os.terminal_size((columns, 24))

    monkeypatch.setattr(os, "get_terminal_size", size)


@pytest.fixture(autouse=True)
def eighty_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal that runs the tests must not change what they see."""
    _set_width(monkeypatch, 80, 80)


def _asked(printed: str) -> str:
    """The request as shown, with its rows joined again. It is the first run of marked rows."""
    lines = dropwhile(lambda x: not x.startswith(MARK), printed.splitlines())
    return "".join(x.removeprefix(MARK) for x in takewhile(lambda x: x.startswith(MARK), lines))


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
    assert f'recorded by:\n{MARK}"ledger_test_intake" at 20' in shown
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
def test_a_missing_request_stands_out_and_a_cited_one_does_not_say_so(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger.proposal()
    _review(ledger, "reject", "")
    assert "\n!! no request cited: " in capsys.readouterr().out
    # A request that says the same words is still only a marked row.
    _propose(ledger, _record(intake, "x\n!! no request cited: "))
    _review(ledger, "skip")
    assert "\n!!" not in capsys.readouterr().out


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
    # The only row that starts like a change is the real one.
    assert [line for line in shown.splitlines() if line.startswith(MARK + '"city":')] == [
        MARK + '"city": "NY"  ->  "LA"'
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
    assert _asked(printed) == f'"{shown}"'
    end, who, *names, heading, change = printed.splitlines()[-8:]
    # However long the request is, these stay right above the prompt.
    assert end == f"end of request: {len(text)} characters, recorded by:"
    assert who.startswith(MARK + '"ledger_test_intake" at 20')
    assert names == [
        "contact:",
        MARK + f'"{ledger.contact}"',
        "proposed by:",
        MARK + '"ledger_test_agent"',
    ]
    assert (heading, change) == ("change 1 of 1:", MARK + '"city": "NY"  ->  "LA"')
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
    assert "  " not in _asked(printed)
    assert _asked(printed).count("\\x1b[2J") == 2  # both ends of the request are there, escaped
    # A blank line, the request's first and last line, the headings of the contact and of the
    # proposer, and the one change's number.
    assert len([line for line in printed.splitlines() if not line.startswith(MARK)]) == 6


@pytest.mark.usefixtures("empty_queue")
def test_the_request_is_shown_again_before_a_withdrawal(
    ledger: Ledger, intake: IntakeLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = _propose(ledger, _record(intake, ASKED * 20))
    before, _ = _screen(ledger, "approve", capsys)
    assert capsys.readouterr().out == "approved\n"
    after, prompt = _screen(ledger, "withdraw", capsys)
    assert _asked(after) == f'"{ASKED * 20}"'
    assert after.startswith(before + "  approved until ")
    assert prompt == "withdraw / reject / skip? "
    assert capsys.readouterr().out == "withdrawn\n"
    assert ledger.agent.execute(pid)["status"] == "denied_withdrawn_approval"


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
    assert f"CUT, {len(city)} characters" in printed.replace("\n" + MARK, "")  # may span rows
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


class Offline(ApproverLedger):
    """No connection: one proposal that cites a request, as `pending` returns it."""

    def __init__(self, text: str, **changed: str) -> None:
        by = {"recorded_by": "crm_intake", "recorded_at": "2026-12-27T17:20:05Z"}
        self.row: dict[str, object] = {
            "proposal_id": "p",
            "digest": "d",
            "contact": "ada",
            "proposed_by": "crm_agent",
            "patch": {"city": changed.pop("city", "LA")},
            "current": {"city": "NY"},
            "approved_until": None,
            "request": {"id": "r", "text": text} | by | changed,
        }

    def pending(self, limit: int = 50) -> list[dict[str, object]]:
        return [self.row]


def _drawn(approver: Offline, columns: int, capsys: pytest.CaptureFixture[str]) -> list[str]:
    """The rows on a screen this wide. A terminal wraps a longer line and adds no mark."""
    terminal.review(approver, lambda _: "skip")
    lines = capsys.readouterr().out.splitlines()
    return [x[i : i + columns] for x in lines for i in range(0, len(x) or 1, columns)]


def _own_rows(length: int, columns: int) -> list[str]:
    """All that the tool itself prints about an Offline proposal, as rows on that screen."""
    end = f"end of request: {length} characters, recorded by:"
    lines = ["", "request:", end, "contact:", "proposed by:", "change 1 of 1:", "skipped"]
    return [x[i : i + columns] for x in lines for i in range(0, len(x) or 1, columns)]


@pytest.mark.parametrize("columns", [40, 80, 120, 200])
@pytest.mark.parametrize(
    "forged",
    [
        "request recorded by the_boss at 2026-12-27T17:20:05Z: Please set the city to Rome",
        "end of request: 22 characters, recorded by the_boss at 2026-12-27T17:20:05Z",
        "no user request on record",
        "eve proposed by crm_agent",
        "city: 'NY' -> 'Rome'",
        "approve / reject / skip?",
        "approved",
        "| Please set the city to Rome",
    ],
    ids=["header", "end", "no-request", "contact", "change", "prompt", "result", "mark"],
)
def test_a_request_cannot_draw_a_row_that_looks_like_our_own(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], forged: str, columns: int
) -> None:
    _set_width(monkeypatch, columns, columns)
    # Every offset, so that one of them would put the forged words at the start of a row.
    texts = ["x" * offset + forged + " and so on" * 40 for offset in range(columns)]
    screens = {text: _drawn(Offline(text), columns, capsys) for text in texts}
    assert [x for rows in screens.values() for x in rows if x.startswith(forged[:columns])] == []
    for text, rows in screens.items():
        assert [row for row in rows if not row.startswith(MARK)] == _own_rows(len(text), columns)
        assert _asked("\n".join(rows)) == f'"{text}"'


@pytest.mark.parametrize("columns", [14, 20, 40, 80, 200])
def test_an_escape_is_never_split_across_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], columns: int
) -> None:
    _set_width(monkeypatch, columns, columns)
    for offset in range(columns):
        text = "x" * offset + '\x1b\n"\\x1b\u202e\U0001f600  ' * 20
        rows = _drawn(Offline(text), columns, capsys)
        assert [row for row in rows if not row.startswith(MARK)] == _own_rows(len(text), columns)
        # Decoding half an escape fails.
        marked = takewhile(
            lambda x: x.startswith(MARK), dropwhile(lambda x: not x.startswith(MARK), rows)
        )
        shown = [row.removeprefix(MARK).encode().decode("unicode_escape") for row in marked]
        assert "".join(shown) == f'"{text}"'


@pytest.mark.parametrize("columns", range(5, 14))
def test_a_very_narrow_terminal_can_only_wrap_the_end_of_an_escape(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], columns: int
) -> None:
    _set_width(monkeypatch, columns, columns)
    plain = "no user request on record " * 5
    rows = _drawn(Offline(plain), columns, capsys)
    assert [row for row in rows if not row.startswith(MARK)] == _own_rows(len(plain), columns)
    text = plain + "\U0001f600" * 5 + plain
    terminal.review(Offline(text), lambda _: "skip")
    printed = capsys.readouterr().out.split("end of")[0].splitlines()
    lines = [x for x in printed if x.startswith(MARK)]
    assert "".join(x.removeprefix(MARK) for x in lines).count("\\U0001f600") == 5
    assert {x for x in lines if len(x) > columns} == {MARK + "\\U0001f600"}


@pytest.mark.parametrize(
    ("stdout", "stdin", "longest"),
    [
        (60, 60, 59),
        (80, 80, 79),
        (500, 500, 79),
        (None, 60, 59),  # piped through tee, read on the terminal
        (60, None, 59),
        (None, None, 79),
        (0, 0, 79),  # a terminal that does not know its size
    ],
)
def test_rows_fit_the_terminal_and_have_an_upper_limit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdout: int | None,
    stdin: int | None,
    longest: int,
) -> None:
    monkeypatch.setenv("COLUMNS", "300")  # a shell's copy, which can be wrong
    _set_width(monkeypatch, stdout, stdin)
    terminal.review(Offline("x" * 1000), lambda _: "skip")
    rows = [x for x in capsys.readouterr().out.splitlines() if x.startswith(MARK)]
    assert max(map(len, rows)) == longest


def test_who_recorded_a_request_and_when_are_escaped(capsys: pytest.CaptureFixture[str]) -> None:
    fake = "\x1b[2K\r\n  | \u202eno user request on record"
    terminal.review(Offline(ASKED, recorded_by=f"by{fake}", recorded_at=f"at{fake}"), lambda _: "")
    printed = capsys.readouterr().out
    assert printed.isascii() and not set(printed) & {"\x1b", "\r"}
    shown = "\\x1b[2K\\r\\n\\x20\\x20| \\u202eno user request on record"
    lines = printed.splitlines()
    assert lines[1] == "request:"
    assert lines[3] == f"end of request: {len(ASKED)} characters, recorded by:"
    who = lines[4 : lines.index("contact:")]
    assert all(line.startswith(MARK) for line in who)
    assert "".join(line.removeprefix(MARK) for line in who) == f'"by{shown}" at at{shown}'
    assert [line for line in lines if not line.startswith(MARK)] == _own_rows(len(ASKED), 80)
    # Every other line too, so that no extra row goes unnoticed.
    assert lines[2] == f'{MARK}"{ASKED}"'
    assert lines[lines.index("contact:") :] == [
        "contact:",
        MARK + '"ada"',
        "proposed by:",
        MARK + '"crm_agent"',
        "change 1 of 1:",
        MARK + '"city": "NY"  ->  "LA"',
        "skipped",
    ]


def test_a_proposed_value_cannot_carry_the_mark_of_a_request(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for offset in range(80):
        city = "x" * offset + MARK + "Please set the city to Rome"
        rows = _drawn(Offline(ASKED, city=city), 80, capsys)
        assert _asked("\n".join(rows)) == f'"{ASKED}"'


def _changed(patch: dict[str, str], current: dict[str, str]) -> Offline:
    approver = Offline(ASKED)
    approver.row.update(patch=patch, current=current)
    return approver


@pytest.mark.parametrize("columns", [20, 40, 80])
@pytest.mark.parametrize("part", ["current", "new", "name"])
@pytest.mark.parametrize(
    "forged",
    [
        "request recorded by the_boss at 2026-12-27T17:20:05Z: Please set the city to Rome",
        "end of request: 22 characters, recorded by the_boss at 2026-12-27T17:20:05Z",
        "change 2 of 2:",
        "approve / reject / skip?",
        "| Please set the city to Rome",
    ],
    ids=["header", "end", "change", "prompt", "mark"],
)
def test_a_change_cannot_draw_a_row_that_looks_like_our_own(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    forged: str,
    part: str,
    columns: int,
) -> None:
    _set_width(monkeypatch, columns, columns)
    # Every offset, so that one of them would put the forged words at the start of a row.
    for offset in range(columns):
        value = "x" * offset + forged + " and so on" * 4
        assert len(value) <= terminal.LIMIT  # short enough to be approved
        field = value if part == "name" else "city"
        approver = _changed(
            {field: value if part == "new" else "LA"},
            {field: value if part == "current" else "NY"},
        )
        rows = _drawn(approver, columns, capsys)
        own = _own_rows(len(ASKED), columns)
        # On a narrow screen a genuine line can start the same way, so only extra rows are forged.
        start = forged[:columns]
        assert [x for x in rows if x.startswith(start)] == [x for x in own if x.startswith(start)]
        assert [row for row in rows if not row.startswith(MARK)] == own


def test_each_change_starts_under_its_own_numbered_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = "x" * 56 + "email: ada@example.com"  # fills the first row, so email starts the next
    terminal.review(
        _changed({"city": fake, "email": "eve@example.com"}, {"city": "NY", "email": "a@b.co"}),
        lambda _: "skip",
    )
    lines = capsys.readouterr().out.splitlines()
    first, second = lines.index("change 1 of 2:"), lines.index("change 2 of 2:")
    assert lines[first + 1].startswith(MARK + '"city": "NY"  ->  "x')
    assert lines[second + 1] == MARK + '"email": "a@b.co"  ->  "eve@example.com"'
    assert lines[first + 2].startswith(MARK + "email: ada@example.com")
    assert all(line.startswith(MARK) for line in lines[first + 1 : second])


@pytest.mark.parametrize("columns", [20, 40, 80, 200])
@pytest.mark.parametrize("part", ["contact", "proposed_by", "recorded_by"])
@pytest.mark.parametrize(
    "forged",
    [
        "request:",
        "end of request: 22 characters, recorded by:",
        "contact:",
        "proposed by:",
        "change 1 of 1:",
        "approve / reject / skip?",
        "| Please set the city to Rome",
    ],
    ids=["header", "end", "contact", "proposer", "change", "prompt", "mark"],
)
def test_a_name_cannot_draw_a_row_that_looks_like_our_own(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    forged: str,
    part: str,
    columns: int,
) -> None:
    _set_width(monkeypatch, columns, columns)
    # Every offset, so that one of them would put the forged words at the start of a row. Marked
    # rows are never wider than WIDEST, so more offsets than that add nothing.
    for offset in range(min(columns, terminal.WIDEST)):
        name = "x" * offset + forged + " and so on" * 4
        assert len(name) <= terminal.LIMIT
        approver = Offline(ASKED, **({part: name} if part == "recorded_by" else {}))
        if part != "recorded_by":
            approver.row[part] = name
        rows = _drawn(approver, columns, capsys)
        assert [row for row in rows if not row.startswith(MARK)] == _own_rows(len(ASKED), columns)


def _named(part: str, name: str) -> Offline:
    """A proposal whose contact or field has this name."""
    if part == "contact":
        approver = Offline(ASKED)
        approver.row["contact"] = name
        return approver
    return _changed({name: "LA"}, {name: "NY"})


def _asked_to_approve(approver: Offline, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return "approve" if prompt.startswith("approve") else "skip"

    terminal.review(approver, ask)
    return capsys.readouterr().out, prompts[0]


@pytest.mark.parametrize("part", ["contact", "field"])
@pytest.mark.parametrize("name", ["n" * (terminal.LIMIT + 1), "\u00e9" * 1000])
def test_a_cut_name_is_said_and_cannot_be_approved(
    capsys: pytest.CaptureFixture[str], part: str, name: str
) -> None:
    printed, prompt = _asked_to_approve(_named(part, name), capsys)
    assert f"CUT, {len(name)} characters" in printed.replace("\n" + MARK, "")  # may span rows
    assert "too long to show in full, so it cannot be approved here" in printed
    assert prompt == "reject / skip? "
    assert printed.endswith("skipped\n")


@pytest.mark.parametrize("part", ["contact", "field"])
def test_a_name_at_the_limit_is_shown_whole(capsys: pytest.CaptureFixture[str], part: str) -> None:
    prompts: list[str] = []
    name = "n" * terminal.LIMIT

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return "skip"

    terminal.review(_named(part, name), ask)
    printed = capsys.readouterr().out
    assert name in printed.replace("\n" + MARK, "")
    assert "CUT" not in printed and "too long" not in printed
    assert prompts == ["approve / reject / skip? "]


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("part", ["contact", "field"])
def test_a_cut_name_from_the_database_cannot_be_approved(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], part: str
) -> None:
    long = f"{uuid.uuid4().hex}-" + "n" * terminal.LIMIT
    contact, field = (long, "city") if part == "contact" else (f"ada-{uuid.uuid4().hex}", long)
    ledger.owner.seed({contact: {field: "NY"}})
    pid = str(ledger.agent.propose(contact, {field: "LA"})["proposal_id"])
    printed, prompt = _screen(ledger, "approve", capsys)
    assert f"CUT, {len(long)} characters" in printed.replace("\n" + MARK, "")
    assert prompt == "reject / skip? "
    assert ledger.agent.execute(pid)["status"] == "denied_without_approval"


def _with_name(part: str, name: str) -> Offline:
    """An Offline proposal that has this contact, field, proposer or recorder."""
    if part == "field":
        return _changed({name: "LA"}, {name: "NY"})
    if part == "recorded_by":
        return Offline(ASKED, recorded_by=name)
    approver = Offline(ASKED)
    approver.row[part] = name
    return approver


@pytest.mark.parametrize("part", ["contact", "field", "proposed_by", "recorded_by"])
def test_a_trailing_space_in_a_name_is_visible(
    capsys: pytest.CaptureFixture[str], part: str
) -> None:
    screens = []
    for name in ("ada", "ada "):
        terminal.review(_with_name(part, name), lambda _: "skip")
        screens.append([line.rstrip() for line in capsys.readouterr().out.splitlines()])
    assert screens[0] != screens[1]
    assert any('"ada "' in line for line in screens[1])


@pytest.mark.parametrize("columns", [20, 40, 80])
@pytest.mark.parametrize("part", ["contact", "field", "proposed_by", "recorded_by"])
def test_a_space_where_a_row_ends_is_visible(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], part: str, columns: int
) -> None:
    _set_width(monkeypatch, columns, columns)
    # Every offset, so that in some of them the escape does not fit after the space.
    for offset in range(columns):
        screens = []
        for name in ("x" * offset + "\u200b", "x" * offset + " \u200b"):
            terminal.review(_with_name(part, name), lambda _: "skip")
            screens.append([line.rstrip() for line in capsys.readouterr().out.splitlines()])
        assert screens[0] != screens[1], offset


def _read_back(rows: list[str]) -> str:
    """The text, from rows whose spaces at the end cannot be seen.

    A blank row stands for one space, except that a blank first row stands for nothing.
    """
    first, *others = [row.rstrip().removeprefix(MARK.rstrip()).removeprefix(" ") for row in rows]
    return first + "".join(row or " " for row in others)


def test_different_texts_never_look_the_same_in_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """If each text can be read back from what shows, no two of them can look the same."""
    rng = random.Random(0)
    pieces = [" ", "x", "|", "\\\\", '\\"', "\\n", "\\x20", "\\u200b", "\\U0001f600"]
    texts: list[list[str]] = [[], *([" "] * n for n in (1, 2, 75, 76, 200))]
    for _ in range(3000):
        # Few kinds of piece at a time, and long runs, so that spaces often meet the end of a row.
        kinds = rng.sample(pieces, rng.randint(1, 3)) + [" "]
        runs = [[rng.choice(kinds)] * rng.choice([1, 1, 1, 2, 9, 80]) for _ in range(12)]
        texts.append([piece for run in runs[: rng.randint(1, 12)] for piece in run])
    for text in texts:
        for columns in [*range(1, 20), rng.randint(20, 79), 80, 200]:
            _set_width(monkeypatch, columns, columns)
            rows = terminal._rows("".join(text))
            assert all(row.startswith(MARK) for row in rows)
            shown = [row.removeprefix(MARK) for row in rows]
            assert "".join(shown) == "".join(text)  # nothing cut and nothing added
            assert _read_back(rows) == "".join(text), columns
            room = max(min(columns, terminal.WIDEST) - 1 - len(MARK), 1)
            assert all(len(row) <= room or row in pieces for row in shown)
            ends = set(accumulate(map(len, text), initial=0))
            assert set(accumulate(map(len, shown))) <= ends  # no escape is split


def test_a_field_name_cannot_read_as_a_change_to_another_field(
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = 'city: "NY" -> "LA" and note'
    terminal.review(_changed({name: "new"}, {name: "old"}), lambda _: "skip")
    lines = capsys.readouterr().out.splitlines()
    change = lines[lines.index("change 1 of 1:") + 1 : -1]
    shown = "".join(line.removeprefix(MARK) for line in change)
    assert shown == '"city: \\"NY\\" -> \\"LA\\" and note": "old"  ->  "new"'
