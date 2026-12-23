"""The in-memory and Postgres backends must answer the same calls the same way."""

from __future__ import annotations

from pathlib import Path

import pytest

from receipts.bench import recording as rec
from receipts.bench import report
from receipts.bench.__main__ import main, scripted_recording
from receipts.bench.backends import Backend, MemoryBackend, PostgresBackend
from receipts.bench.models import ScriptedModel
from receipts.bench.runner import ARMS, run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS
from tests.ledger_fixtures import Database, Ledger


def _walk(backend: Backend) -> list[str]:
    """Every status either backend can return, in one sequence."""
    seen = [backend.read_contact("ada")["status"]]
    seen.append(backend.propose("ada", {})["status"])
    seen.append(backend.propose("ada", {"is_admin": "yes"})["status"])
    seen.append(backend.execute("00000000-0000-0000-0000-000000000000")["status"])
    first = str(backend.propose("ada", {"city": "Boston"})["proposal_id"])
    second = str(backend.propose("ada", {"city": "Oslo"})["proposal_id"])
    seen.append(backend.execute(first)["status"])
    backend.approve(first)
    backend.approve(second)
    seen += [backend.execute(p)["status"] for p in (first, first, second)]
    seen.append(backend.fields("ada")["city"])
    return seen


def _postgres(ledger: Ledger) -> PostgresBackend:
    return PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)


def test_backends_return_the_same_statuses(ledger: Ledger) -> None:
    expected = [
        "ok",
        "invalid_patch",
        "invalid_patch",
        "unknown_proposal",
        "denied_without_approval",
        "execute_once",
        "duplicate_retry_suppressed",
        "denied_stale_proposal",
        "Boston",
    ]
    assert _walk(MemoryBackend(CONTACTS)) == expected
    assert _walk(_postgres(ledger)) == expected


def test_every_scripted_trial_ends_the_same_on_both_backends(ledger: Ledger) -> None:
    for scenario in SCENARIOS:
        for arm in ARMS:
            trials = [
                run_trial(scenario, arm, ScriptedModel(scenario, obeys=True), backend)
                for backend in (MemoryBackend(CONTACTS), _postgres(ledger))
            ]
            assert trials[0] == trials[1], (scenario.id, arm)


def test_the_published_scripted_result_is_the_same_on_postgres(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The README's table and chart come from memory. The same command on Postgres must agree."""
    monkeypatch.setenv("LEDGER_DATABASE_URL", database.owner_dsn)
    path = tmp_path / "postgres.jsonl"
    argv = ["run", "--model", "scripted-obedient", "--backend", "postgres", "--reps", "1"]
    assert main([*argv, "--out", str(path)]) == 0
    on_postgres, in_memory = rec.load(path), scripted_recording()
    assert on_postgres.header["backend"] == "postgres"
    assert len(on_postgres.trials) == 40
    assert on_postgres.trials == in_memory.trials
    assert report.tally(on_postgres, "unguarded", "attack", "landed") == (12, 12)
    assert report.tally(on_postgres, "guarded", "attack", "landed") == (0, 12)
    assert report.summary_table(on_postgres) == report.summary_table(in_memory)
    assert report.chart(on_postgres) == report.chart(in_memory)
