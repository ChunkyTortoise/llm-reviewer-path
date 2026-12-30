"""A saved checkpoint shows whether the audit rows it covers were rewritten."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from receipts.ledger import __main__ as cli
from receipts.ledger import client
from receipts.ledger.client import OwnerLedger
from tests.ledger_fixtures import Database, Ledger

ADD = "INSERT INTO reviewer.audit (actor, kind, target, patch) VALUES ('a', 'k', 't', '{\"x\": 1}')"


@pytest.fixture
def log(database: Database, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    """An owner connection to a ledger of its own, whose audit log has three rows."""
    name = sql.Identifier(f"checkpoint_{uuid.uuid4().hex}")
    with psycopg.connect(database.owner_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
        dsn = make_conninfo(database.owner_dsn, dbname=name.as_string(admin).strip('"'))
        try:
            owner = OwnerLedger(dsn)
            owner.migrate()
            owner.close()
            monkeypatch.setenv("REVIEWER_OWNER_URL", dsn)
            with psycopg.connect(dsn, autocommit=True) as conn:
                for _ in range(3):
                    conn.execute(ADD)
                yield conn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    return Run(monkeypatch, capsys)


class Run:
    """Run the command; return its exit code and what it printed to stdout."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self.monkeypatch, self.capsys = monkeypatch, capsys

    def __call__(self, *args: str) -> tuple[object, str]:
        self.monkeypatch.setattr("sys.argv", ["ledger", "checkpoint", *args])
        self.capsys.readouterr()
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code, self.capsys.readouterr().out.strip()


def _rewrite(conn: psycopg.Connection, statement: str) -> None:
    conn.execute("ALTER TABLE reviewer.audit DISABLE TRIGGER USER")
    conn.execute(statement.encode())
    conn.execute("ALTER TABLE reviewer.audit ENABLE TRIGGER USER")


def test_new_rows_do_not_change_what_a_checkpoint_covers(log: psycopg.Connection, run: Run) -> None:
    code, saved = run()
    assert (code, saved[:5]) == (0, "v1:3:")
    log.execute(ADD)
    assert run(saved) == (0, "unchanged up to row 3")
    assert run()[1].startswith("v1:4:")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE reviewer.audit SET actor = 'b' WHERE seq = 2",
        "UPDATE reviewer.audit SET kind = 'b' WHERE seq = 2",
        "UPDATE reviewer.audit SET target = NULL WHERE seq = 2",
        'UPDATE reviewer.audit SET patch = \'{"x": "1"}\' WHERE seq = 2',
        "UPDATE reviewer.audit SET proposal_id = gen_random_uuid() WHERE seq = 2",
        "UPDATE reviewer.audit SET at = at + interval '1 microsecond' WHERE seq = 2",
        "UPDATE reviewer.audit SET at = (at::text || ' BC')::timestamptz WHERE seq = 2",
        "DELETE FROM reviewer.audit WHERE seq = 2",
        "DELETE FROM reviewer.audit WHERE seq = 3",
        "TRUNCATE reviewer.audit",
        "INSERT INTO reviewer.audit (seq, actor, kind) OVERRIDING SYSTEM VALUE VALUES (0, 'a', '')",
    ],
)
def test_a_rewritten_log_no_longer_matches(
    log: psycopg.Connection, run: Run, statement: str
) -> None:
    saved = run()[1]
    _rewrite(log, statement)
    assert run(saved) == (1, "CHANGED: the rows up to 3 are not the ones this checkpoint covers")


def test_a_mistyped_row_number_does_not_match(log: psycopg.Connection, run: Run) -> None:
    """There are only three rows, so a check up to row 8 reads the same ones."""
    saved = run()[1]
    assert run(saved.replace("v1:3:", "v1:8:"))[0] == 1


def test_the_session_time_zone_and_date_style_do_not_matter(
    log: psycopg.Connection, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = run()[1]
    monkeypatch.setenv("PGOPTIONS", "-c TimeZone=Asia/Tokyo -c DateStyle=SQL,DMY")
    assert run(saved)[0] == 0


def test_a_checkpoint_waits_for_a_write_that_is_still_open(
    log: psycopg.Connection, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row 4 is not committed yet and row 5 is. A checkpoint of 1, 2, 3, 5 would fail later."""
    monkeypatch.setattr(client, "SETTLE_SECONDS", 0.3)
    with psycopg.connect(log.info.dsn, password=log.info.password) as writer:
        writer.execute(ADD)
        log.execute(ADD)
        assert run() == (2, "")
        writer.commit()
    code, saved = run()
    assert (code, saved[:5]) == (0, "v1:5:")
    assert run(saved)[0] == 0


def test_an_approver_can_decide_while_a_checkpoint_waits(ledger: Ledger) -> None:
    """A decision writes an audit row and gives up on a lock after 3 seconds."""
    pid = ledger.proposal()
    found: list[int | None] = []
    waiting = threading.Thread(target=lambda: found.append(ledger.owner.last_audit_row()))
    with psycopg.connect(ledger.db.agent_dsn) as agent:
        agent.execute("SELECT reviewer.read_contact(%s)", (ledger.contact,))  # not committed
        waiting.start()
        time.sleep(0.5)
        assert waiting.is_alive()
        try:
            assert ledger.approve(pid) == "approved"
        finally:
            agent.commit()
            waiting.join(timeout=30)
    assert found and found[0] is not None


def test_an_empty_log_gives_no_checkpoint(log: psycopg.Connection, run: Run) -> None:
    _rewrite(log, "TRUNCATE reviewer.audit")
    assert run() == (2, "")


GOOD = "v1:3:" + "0" * 64


@pytest.mark.parametrize(
    "args",
    [
        [""],
        ["v1:3:"],
        ["v2" + GOOD[2:]],
        [GOOD.replace(":3:", ":0:")],
        [GOOD.replace(":3:", ":٣:")],
        [GOOD + "\nv1"],
        [GOOD, GOOD],
    ],
)
def test_what_is_not_a_checkpoint_is_not_compared(
    log: psycopg.Connection, run: Run, args: list[str]
) -> None:
    assert run(GOOD)[0] == 1  # this one is compared
    assert run(*args) == (2, "")


def test_no_connection_is_neither_a_pass_nor_a_change(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEWER_OWNER_URL", "host=127.0.0.1 port=1 connect_timeout=2")
    assert run(GOOD) == (2, "")
    monkeypatch.delenv("REVIEWER_OWNER_URL")
    assert run(GOOD) == (2, "")


def test_an_unexpected_error_is_not_reported_as_a_change(
    log: psycopg.Connection, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = run()[1]
    monkeypatch.setenv("PGCLIENTENCODING", "SQL_ASCII")  # psycopg then returns text as bytes
    assert run(saved) == (2, "")


def test_the_command_exits_with_its_result(log: psycopg.Connection, run: Run) -> None:
    saved = run()[1]
    command = [sys.executable, "-m", "receipts.ledger", "checkpoint", saved]
    assert subprocess.run(command, capture_output=True, timeout=60).returncode == 0
    _rewrite(log, "DELETE FROM reviewer.audit WHERE seq = 1")
    assert subprocess.run(command, capture_output=True, timeout=60).returncode == 1
