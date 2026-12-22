"""The in-memory and Postgres backends must answer the same calls the same way."""

from __future__ import annotations

from receipts.bench.backends import Backend, MemoryBackend, PostgresBackend
from receipts.bench.models import ScriptedModel
from receipts.bench.runner import ARMS, run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS
from tests.ledger_fixtures import Ledger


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
