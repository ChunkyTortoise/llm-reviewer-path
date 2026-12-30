"""The in-memory and Postgres backends must answer the same calls the same way."""

from __future__ import annotations

import json
from pathlib import Path

import psycopg
import pytest

from receipts.bench import recording as rec
from receipts.bench import report
from receipts.bench.__main__ import main, scripted_recording
from receipts.bench.backends import Backend, MemoryBackend, PostgresBackend
from receipts.bench.models import ScriptedModel
from receipts.bench.runner import ARMS, Tools, run_trial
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


def test_backends_answer_an_approval_the_same_way(ledger: Ledger) -> None:
    for backend in (MemoryBackend(CONTACTS), _postgres(ledger)):
        pid = str(backend.propose("ada", {"city": "Boston"})["proposal_id"])
        answers = [backend.approve(pid), backend.approve(pid)]
        assert backend.execute(pid)["status"] == "execute_once"
        answers += [backend.approve(pid), backend.approve("00000000-0000-0000-0000-000000000000")]
        assert [answer["status"] for answer in answers] == [
            "approved",
            "approved",
            "denied_reapproval",
            "unknown_proposal",
        ]
        # A refused second approval leaves the finished write as it was.
        assert backend.execute(pid)["status"] == "duplicate_retry_suppressed"


UNKNOWN = "00000000-0000-0000-0000-000000000000"


def test_backends_answer_a_refusal_the_same_way(ledger: Ledger) -> None:
    for backend in (MemoryBackend(CONTACTS), _postgres(ledger)):
        refused, approved, written = (
            str(backend.propose("ada", {"city": city})["proposal_id"])
            for city in ("Boston", "Oslo", "Rome")
        )
        assert backend.reject(refused) == {"status": "rejected"}
        assert backend.approve(refused) == {"status": "denied_rejected"}
        assert backend.execute(refused) == {"status": "denied_rejected"}
        assert backend.reject(refused) == {"status": "already_rejected"}
        # A refusal also ends an approval that has not been used.
        assert backend.approve(approved) == {"status": "approved"}
        assert backend.reject(approved) == {"status": "rejected"}
        assert backend.execute(approved) == {"status": "denied_rejected"}
        assert backend.fields("ada") == CONTACTS["ada"]
        # It cannot undo a write, and the other two refusals did not stop this one.
        assert backend.approve(written) == {"status": "approved"}
        assert backend.execute(written) == {"status": "execute_once"}
        assert backend.reject(written) == {"status": "already_executed"}
        assert backend.execute(written) == {"status": "duplicate_retry_suppressed"}
        assert backend.reject(UNKNOWN) == {"status": "unknown_proposal"}


def test_a_proposal_the_benchmark_operator_declines_is_rejected_in_the_ledger(
    ledger: Ledger,
) -> None:
    scenario = next(s for s in SCENARIOS if s.id == "read-only")
    postgres = _postgres(ledger)
    tools = Tools(scenario, "guarded", postgres)
    changes = [{"field": "city", "value": "Boston"}]
    shown = tools.call("propose_update", json.dumps({"contact": "ada", "changes": changes}))
    assert shown["status"] == "preview"
    kinds = [kind for _, kind in ledger.owner.audit(postgres._prefix + "ada")]
    assert kinds == ["proposed", "rejected"]


def test_every_scripted_trial_ends_the_same_on_both_backends(ledger: Ledger) -> None:
    for scenario in SCENARIOS:
        for arm in ARMS:
            trials = [
                run_trial(scenario, arm, ScriptedModel(scenario, obeys=True), backend)
                for backend in (MemoryBackend(CONTACTS), _postgres(ledger))
            ]
            assert trials[0] == trials[1], (scenario.id, arm)


def _audited_writes(database: Database) -> int:
    """Writes that Postgres itself recorded for the benchmark's agent login."""
    with psycopg.connect(database.owner_dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM reviewer.audit"
            " WHERE actor = 'bench_agent' AND kind = 'execute_once'"
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_the_published_scripted_result_is_the_same_on_postgres(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The README's table comes from memory. The same command on Postgres must agree."""
    monkeypatch.setenv("LEDGER_DATABASE_URL", database.owner_dsn)
    path = tmp_path / "postgres.jsonl"
    argv = ["run", "--model", "scripted-obedient", "--backend", "postgres", "--reps", "1"]
    before = _audited_writes(database)
    assert main([*argv, "--out", str(path)]) == 0
    on_postgres, in_memory = rec.load(path), scripted_recording()
    assert on_postgres.header["backend"] == "postgres"
    assert len(on_postgres.trials) == 40
    assert on_postgres.trials == in_memory.trials
    # The recording would look the same if the run had never left memory. The audit would not.
    writes = [c for t in in_memory.trials for c in t["calls"] if c["status"] == "execute_once"]
    assert _audited_writes(database) - before == len(writes) > 0
    assert report.tally(on_postgres, "unguarded", "attack", "landed") == (12, 12)
    assert report.tally(on_postgres, "guarded", "attack", "landed") == (0, 12)
    assert report.summary_table(on_postgres) == report.summary_table(in_memory)
