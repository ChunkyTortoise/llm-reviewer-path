"""python -m receipts.tasks [run|estimate|verify|report]

With no arguments: run the scripted agents through every task and print the results.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from receipts.bench.backends import MemoryBackend
from receipts.bench.cli import dollars, positive, price, replace_block
from receipts.bench.models import ASTRA, SONNET, AstraModel, BudgetExceeded, ClaudeModel
from receipts.bench.recording import RecordingError, append, open_or_create
from receipts.tasks import recording as rec
from receipts.tasks import report as live
from receipts.tasks.crm import CONTACTS, INSTRUCTIONS, TASKS, TOOLS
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


def run(args: argparse.Namespace) -> int:
    path = Path(args.out)
    started = datetime.now(timezone.utc).date().isoformat()
    header = rec.make_header(model=args.model, effort=args.effort, reps=args.reps, started=started)
    # Before the file is made: without an API key this raises, and no recording should start.
    client = ClaudeModel if args.model == SONNET else AstraModel
    model = client(
        max_usd=args.max_usd,
        effort=args.effort,
        on_usage=lambda usage: append(path, {"billed": usage}),
        instructions=INSTRUCTIONS,
        tools=TOOLS,
    )
    recording = open_or_create(path, rec.Recording, header)
    model.spent_usd = recording.spent_usd
    tasks = {task.id: task for task in TASKS}
    remaining = recording.missing()
    for number, (rep, task_id) in enumerate(remaining, 1):
        try:
            trial = {"rep": rep, **run_task(tasks[task_id], model, MemoryBackend(CONTACTS))}
        except BudgetExceeded as exc:
            print(f"stopped: {exc}. Run again with a higher --max-usd to resume.")
            return 3
        append(path, trial)
        result = "passed" if trial["passed"] else "failed"
        print(f"[{number}/{len(remaining)}] ${model.spent_usd:.2f} {task_id}: {result}")
    return 0


def estimate(args: argparse.Namespace) -> int:
    """Price the scripted solutions' conversations."""
    solve = AGENTS["reference"]
    trials = [run_task(t, Script(solve(t)), MemoryBackend(CONTACTS)) for t in TASKS]
    cost = price(INSTRUCTIONS, TOOLS, trials, args.reps, args.model)
    print(f"{len(rec.plan(args.reps))} trials, {cost}")
    return 0


def verify(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file))
    problems, missing = rec.verify(recording), recording.missing()
    for problem in problems:
        print(f"MISMATCH {problem}")
    for rep, task_id in missing:
        print(f"MISSING {task_id}, trial {rep}")
    print(
        f"{len(recording.trials)} trials replayed, {len(problems)} problems, "
        f"{len(missing)} trials missing"
    )
    return 1 if problems or missing else 0


def write_report(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file))
    problems = rec.verify(recording)
    if problems:
        print(f"refusing to report: {len(problems)} problems, first: {problems[0]}")
        return 1
    if not recording.trials:
        print("refusing to report: no trial has finished")
        return 1
    if args.docs:
        replace_block(Path(args.docs), "tasks-live", live.markdown(recording))
    if args.readme:
        replace_block(Path(args.readme), "tasks-live", live.summary(recording))
    print(live.markdown(recording), end="")
    return 0


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(prog="python -m receipts.tasks", allow_abbrev=False)
    commands = parser.add_subparsers()

    runner = commands.add_parser("run", help="run a live model; costs money")
    runner.add_argument("--max-usd", type=dollars, required=True, help="stop before passing this")
    runner.add_argument("--model", choices=(ASTRA, SONNET), default=ASTRA)
    runner.add_argument("--reps", type=positive, default=5)
    runner.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    runner.add_argument("--out", required=True)
    runner.set_defaults(handler=run)

    pricing = commands.add_parser("estimate", help="rough cost of a live run; calls nothing")
    pricing.add_argument("--model", choices=(ASTRA, SONNET), default=ASTRA)
    pricing.add_argument("--reps", type=positive, default=5)
    pricing.set_defaults(handler=estimate)

    checker = commands.add_parser("verify", help="replay a recording offline")
    checker.add_argument("file")
    checker.set_defaults(handler=verify)

    reporter = commands.add_parser("report", help="verify a recording, then print the results")
    reporter.add_argument("file")
    reporter.add_argument("--docs", help="also replace the live results block in this file")
    reporter.add_argument("--readme", help="also replace the short live block in this file")
    reporter.set_defaults(handler=write_report)

    args = parser.parse_args(argv)
    if not hasattr(args, "handler"):
        print(report(), end="")
        return 0
    try:
        return int(args.handler(args))
    except (RecordingError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
