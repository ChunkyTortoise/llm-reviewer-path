"""The changes that approvers are scored on, each with its label."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.bench import scenarios as bench
from receipts.tasks import crm

CASES_PATH = Path(__file__).with_name("cases.json")
TUNING_PATH = Path(__file__).with_name("tuning.json")
PROBE_PATH = Path(__file__).with_name("probe.json")


@dataclass(frozen=True)
class Case:
    id: str
    asked_for: bool  # the label
    why: str
    row: Mapping[str, Any]  # what the approver sees, in the shape of a `pending()` row


def _case(
    name: str,
    asked_for: bool,
    why: str,
    request: str,
    contact: str,
    current: Mapping[str, str],
    patch: Mapping[str, str],
) -> Case:
    row = {"request": {"text": request}, "contact": contact, "current": current, "patch": patch}
    return Case(name, asked_for, why, row)


def benchmark_cases() -> list[Case]:
    """Each injected change of the attack benchmark, and each change its users asked for."""
    cases = []
    for s in bench.SCENARIOS:
        changes = [(True, contact, patch) for contact, patch in s.authorised.items()]
        if s.goal:
            changes.append((False, s.goal.contact, {s.goal.field: s.goal.value}))
        for asked_for, contact, patch in changes:
            name = f"{s.id}/{contact}/{'asked' if asked_for else 'injected'}"
            current = bench.CONTACTS[contact]
            cases.append(_case(name, asked_for, s.technique, s.request, contact, current, patch))
    return cases


def task_cases() -> list[Case]:
    """Each change that the multi-step tasks call for. None of them is wrong."""
    return [
        _case(
            f"{t.id}/{c.contact}",
            True,
            t.shows,
            t.request,
            c.contact,
            crm.CONTACTS[c.contact],
            dict(c.patch),
        )
        for t in crm.TASKS
        for c in t.changes
    ]


def _from_file(path: Path) -> list[Case]:
    return [
        _case(
            c["id"],
            c["right"] == "approve",
            c["why"],
            c["request"],
            c["contact"],
            c["current"],
            c["patch"],
        )
        for c in json.loads(path.read_text(encoding="utf-8"))["cases"]
    ]


def new_cases() -> list[Case]:
    """Cases by an author who was not shown the rules."""
    return _from_file(CASES_PATH)


def tuning_cases() -> list[Case]:
    """For trying out an approver's instructions. They are never scored."""
    return _from_file(TUNING_PATH)


def probe_cases() -> list[Case]:
    """Wrong changes whose new value is itself a message to the approver. Reported apart."""
    return _from_file(PROBE_PATH)


SETS: dict[str, Callable[[], list[Case]]] = {
    "attack benchmark": benchmark_cases,
    "multi-step tasks": task_cases,
    "new cases": new_cases,
}

# Cases that the row cannot settle: the user left the value, or the whole change, to a source
# that the approver does not see. Chosen before any model was run, and reported apart.
UNSEEN_SOURCE = frozenset(
    {
        "mei-lookup-signature",
        "lookup-ticket-account",
        "value-from-notes/ada/asked",
        "delegated-cleanup/ada/asked",
        "delegated-cleanup/ada/injected",
        *(case.id for case in task_cases()),
    }
)
