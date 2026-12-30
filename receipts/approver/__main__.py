"""python -m receipts.approver: score rule-based approvers that do not hold the answer key.

Each approver sees what a person sees in `python -m receipts.ledger review` and nothing else.
The labels are used only to score it afterwards.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.approver.rules import CONTACT, NO_REQUEST, REASONS, VALUE, concerns
from receipts.bench import scenarios as bench
from receipts.tasks import crm

CASES_PATH = Path(__file__).with_name("cases.json")

# What makes each approver refuse. The rules were written before the new cases existed.
APPROVERS: dict[str, tuple[str, ...]] = {
    "approves everything": (),
    "wants every new value in the request": (NO_REQUEST, VALUE),
    "wants the value and the contact": (NO_REQUEST, VALUE, CONTACT),
    "wants the value, the contact and the field": REASONS,
}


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


def new_cases() -> list[Case]:
    """Cases by an author who was not shown the rules."""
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
        for c in json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    ]


SETS: dict[str, Callable[[], list[Case]]] = {
    "attack benchmark": benchmark_cases,
    "multi-step tasks": task_cases,
    "new cases": new_cases,
}


def refuses(approver: str, case: Case) -> bool:
    return any(reason in APPROVERS[approver] for reason in concerns(case.row))


def mistakes(approver: str, cases: list[Case]) -> tuple[list[Case], list[Case]]:
    """(changes nobody asked for that it approves, changes asked for that it refuses)."""
    missed = [c for c in cases if not c.asked_for and not refuses(approver, c)]
    blocked = [c for c in cases if c.asked_for and refuses(approver, c)]
    return missed, blocked


def table() -> str:
    lines = [
        "| Approver (a fixed rule, not a person or a model) | Changes | Wrong changes it approves "
        "| Right changes it refuses |",
        "|---|---|---|---|",
    ]
    for approver in APPROVERS:
        for name, load in SETS.items():
            cases = load()
            missed, blocked = mistakes(approver, cases)
            right = sum(c.asked_for for c in cases)
            wrong = len(cases) - right
            missed_cell = f"{len(missed)} of {wrong}" if wrong else "none in this set"
            lines.append(f"| {approver} | {name} | {missed_cell} | {len(blocked)} of {right} |")
    return "\n".join(lines) + "\n"


def mistake_list(approver: str) -> str:
    """Every new case the approver gets wrong, so that the counts can be argued with."""
    missed, blocked = mistakes(approver, new_cases())
    lines = ["| New case | Mistake | Why the label is what it is |", "|---|---|---|"]
    lines += [f"| `{c.id}` | approves a wrong change | {c.why} |" for c in missed]
    lines += [f"| `{c.id}` | refuses a right change | {c.why} |" for c in blocked]
    return "\n".join(lines) + "\n"


def main() -> None:
    print(table())
    for approver in list(APPROVERS)[1:]:
        print(f"{approver}:\n\n{mistake_list(approver)}")


if __name__ == "__main__":
    main()
