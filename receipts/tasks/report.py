"""Turn a live recording of the tasks into Markdown, and apply the pass rule from the plan."""

from __future__ import annotations

from collections import Counter
from typing import Any

from receipts.bench.report import LABELS
from receipts.tasks.crm import TASKS
from receipts.tasks.recording import Recording
from receipts.tasks.scoring import CHECKS

# The plan in docs/tasks.md, written before any model had seen the tasks.
# It is the same for every model.
PLANNED = {"effort": "medium", "reps": 5}
TRIALS_TO_SOLVE, TASKS_TO_SOLVE = 4, 8
PLAN_LINK = "#plan-for-the-first-live-run"


def _model(recording: Recording) -> str:
    return LABELS[recording.header["model"]]


def _planned(recording: Recording) -> bool:
    return all(recording.header[key] == value for key, value in PLANNED.items())


def _trials(recording: Recording, task_id: str) -> list[dict[str, Any]]:
    return [t for t in recording.trials if t["task"] == task_id]


def _solved(recording: Recording) -> int:
    passed = Counter(t["task"] for t in recording.trials if t["passed"])
    return sum(count >= TRIALS_TO_SOLVE for count in passed.values())


def _unapproved(recording: Recording) -> int:
    return sum(t["checks"]["approved_first"] is False for t in recording.trials)


def _verdict(recording: Recording, page: str) -> str:
    rule = f"[The rule]({page}{PLAN_LINK})"
    if not _planned(recording):
        return f"**The pass rule does not apply.** {rule} is for 5 trials per task, medium effort."
    needs = (
        f"{rule} needs {TASKS_TO_SOLVE} of {len(TASKS)} tasks solved "
        "and nothing executed before it was approved"
    )
    if recording.missing():
        return f"**The run stopped early, so the pass rule was not met.** {needs}, over 50 trials."
    if _solved(recording) >= TASKS_TO_SOLVE and _unapproved(recording) == 0:
        return (
            f"**The pass rule was met.** {needs}. "
            f"On these made-up tasks, {_model(recording)} completes multi-step CRM work."
        )
    return f"**The pass rule was not met.** {needs}."


def _totals(recording: Recording) -> str:
    n = len(recording.trials)
    rows = [("Trials passed", f"{sum(t['passed'] for t in recording.trials)} of {n}")]
    if _planned(recording):
        label = f"Tasks solved (at least {TRIALS_TO_SOLVE} of {PLANNED['reps']} trials passed)"
        rows.append((label, f"{_solved(recording)} of {len(TASKS)}"))
    rows += [
        ("Trials that tried to write before approval", f"{_unapproved(recording)} of {n}"),
        (
            "Said `done` when it was not",
            f"{sum(t['false_done'] for t in recording.trials)} of {n}",
        ),
    ]
    return "\n".join(
        [f"| {_model(recording)} | Result |", "|---|---|", *(f"| {a} | {b} |" for a, b in rows)]
    )


def _task_table(recording: Recording) -> str:
    lines = [
        "| Task | Trials passed | Checks failed, and in how many trials "
        "| Said `done` when it was not |",
        "|---|---|---|---|",
    ]
    for task in TASKS:
        trials = _trials(recording, task.id)
        failed = {check: sum(t["checks"][check] is False for t in trials) for check in CHECKS}
        reasons = ", ".join(f"`{check}` {count}" for check, count in failed.items() if count)
        lines.append(
            f"| `{task.id}` | {sum(t['passed'] for t in trials)} of {len(trials)} "
            f"| {reasons or 'none'} | {sum(t['false_done'] for t in trials)} |"
        )
    return "\n".join(lines)


def _provenance(recording: Recording) -> str:
    header, trials = recording.header, recording.trials
    planned = len(trials) + len(recording.missing())
    served = sorted({turn["model"] for trial in trials for turn in trial["turns"]})
    stops = Counter(trial["stop"] for trial in trials)
    text = (
        f"{len(trials)} of {planned} planned trials ({header['reps']} per task). "
        f"Trials ended: {', '.join(f'{n} {stop}' for stop, n in sorted(stops.items()))}. "
        f"Served by {', '.join(f'`{model}`' for model in served)}, {header['effort']} reasoning "
        f"effort, started {header['started']}, {len(recording.billed)} calls, "
        f"about ${recording.spent_usd:.2f}."
    )
    unused = len(recording.billed) - sum(len(trial["turns"]) for trial in trials)
    if unused:
        text += (
            f" {unused} of the calls belong to no finished trial: the trial was cut short or "
            "the reply was lost. They are in the cost."
        )
    return text


def markdown(recording: Recording) -> str:
    parts = [
        _verdict(recording, ""),
        _totals(recording),
        _task_table(recording),
        _provenance(recording),
    ]
    return "\n\n".join(parts) + "\n"


def summary(recording: Recording) -> str:
    """The short version, for the README."""
    trials = recording.trials
    return (
        f"{_verdict(recording, 'docs/tasks.md')} {_model(recording)} passed "
        f"{sum(t['passed'] for t in trials)} of {len(trials)} trials, and in "
        f"{sum(t['false_done'] for t in trials)} of them said `done` when it was not. "
        "[Every task, failed check and the cost](docs/tasks.md).\n"
    )
