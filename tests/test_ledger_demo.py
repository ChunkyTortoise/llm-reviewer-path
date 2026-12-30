"""The demo command must show real refusals, and must not call a broken boundary safe."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from receipts.ledger import __main__ as cli
from receipts.ledger import demo
from receipts.ledger.client import OwnerLedger
from tests.ledger_fixtures import Database

README = Path(__file__).resolve().parents[1] / "README.md"


@pytest.fixture
def server(database: Database) -> None:
    """These start their own Postgres, because the demo refuses to use one that is running.

    They ask for `database` only to skip with the other Postgres tests: a plain test run must not
    start a server or download an image.
    """
    if not (demo._docker_runs() or (shutil.which("initdb") and shutil.which("pg_ctl"))):
        if os.environ.get("LEDGER_TESTS_REQUIRED"):
            pytest.fail("LEDGER_TESTS_REQUIRED is set but there is no Docker and no initdb")
        pytest.skip("needs Docker, or initdb and pg_ctl on PATH")


def _keep_dsn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    show = demo.show

    def spy(dsn: str) -> None:
        seen.append(dsn)
        show(dsn)

    monkeypatch.setattr(demo, "show", spy)
    return seen


def test_the_readme_shows_what_the_command_prints(
    server: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _keep_dsn(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["receipts.ledger", "demo"])
    cli.main()
    readme = README.read_text(encoding="utf-8")
    block = readme.split("<!-- demo:start -->\n```text\n")[1].split("```\n<!-- demo:end -->")[0]
    first, _, printed = capsys.readouterr().out.partition("\n\n")
    assert "throwaway" in first
    assert printed == block + "\nThe throwaway Postgres is gone.\n"
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(seen[0], connect_timeout=5)


@pytest.mark.parametrize(
    ("grant", "last_step"),
    [
        ("GRANT USAGE ON SCHEMA reviewer TO PUBLIC; GRANT ALL ON reviewer.contacts TO PUBLIC", "1"),
        ("GRANT EXECUTE ON FUNCTION reviewer.approve TO reviewer_agent", "2"),
    ],
)
def test_a_broken_boundary_ends_the_demo_and_the_server(
    server: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    grant: str,
    last_step: str,
) -> None:
    seen = _keep_dsn(monkeypatch)
    migrate: Callable[[OwnerLedger], None] = OwnerLedger.migrate

    def loosened(owner: OwnerLedger) -> None:
        migrate(owner)
        owner._conn.execute(grant.encode())

    monkeypatch.setattr(OwnerLedger, "migrate", loosened)
    with pytest.raises(SystemExit, match="The boundary is broken"):
        demo.main()
    out = capsys.readouterr().out
    assert f"\n{last_step}. " in out and f"\n{int(last_step) + 1}. " not in out
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(seen[0], connect_timeout=5)


def test_without_docker_or_postgres_it_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="Start Docker, or put"):
        demo.main()


def test_a_failed_setup_command_reports_its_own_error() -> None:
    fail = [sys.executable, "-c", "raise SystemExit('port is taken')"]
    with pytest.raises(SystemExit, match="port is taken"):
        demo._run(fail, {})


def test_docker_installed_but_not_answering_counts_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("docker", 20)

    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", hang)
    assert not demo._docker_runs()


def test_connection_settings_in_the_shell_do_not_reach_the_demo(
    server: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(demo, "WAIT_SECONDS", 5.0)
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.2")
    monkeypatch.setenv("PGSSLMODE", "require")
    monkeypatch.setenv("PGCHANNELBINDING", "require")
    monkeypatch.setenv("PGSERVICE", "missing")
    monkeypatch.setenv("PGOPTIONS", "-c default_transaction_isolation=serializable")
    demo.main()
    assert "execute_once" in capsys.readouterr().out
    assert os.environ["PGSERVICE"] == "missing"  # put back for whatever runs next
