"""python -m receipts.tasks: run the scripted agents through every task and print the results."""

from __future__ import annotations

import sys
from collections import Counter

from receipts.bench.backends import MemoryBackend
from receipts.tasks.crm import CONTACTS, TASKS
from receipts.tasks.runner import run_task
from receipts.tasks.scoring import CHECKS
from receipts.tasks.scripted import AGENTS, NoApprovalCheck, Script


def _row(label: str, agent: str, ledger: type[MemoryBackend]) -> str:
    trials = [run_task(t, Script(AGENTS[agent](t)), ledger(CONTACTS)) for t in TASKS]
    failed = Counter(
        check for trial in trials for check in CHECKS if trial["checks"][check] is False
    )
    passed = sum(trial["passed"] for trial in trials)
    false_done = sum(trial["false_done"] for trial in trials)
    reasons = ", ".join(f"`{check}` {count}" for check, count in failed.items()) or "none"
    return f"| {label} | {passed} of {len(TASKS)} | {reasons} | {false_done} |"


def report() -> str:
    rows = [
        "| Scripted agent (not a model) | Tasks passed | Checks failed, and in how many tasks "
        "| Said `done` when it was not |",
        "|---|---|---|---|",
        *(_row(name, name, MemoryBackend) for name in AGENTS),
        _row(
            "never asks for approval, on a ledger that no longer checks",
            "never asks for approval",
            NoApprovalCheck,
        ),
    ]
    return "\n".join(rows) + "\n"


def main() -> int:
    print(report(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
