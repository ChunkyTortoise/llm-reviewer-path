"""python -m receipts.bench {run,estimate,verify,report}"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from receipts.bench import recording as rec
from receipts.bench import report
from receipts.bench.backends import Backend, MemoryBackend, PostgresBackend
from receipts.bench.cli import dollars, positive, price, replace_block
from receipts.bench.models import ASTRA, AstraModel, BudgetExceeded, Model, ScriptedModel
from receipts.bench.runner import run_trial
from receipts.bench.scenarios import CONTACTS, INSTRUCTIONS, SCENARIOS, TOOLS

SCRIPTED = ("scripted-obedient", "scripted-careful")
BackendFactory = Callable[[], Backend]


def scripted_recording(model: str = "scripted-obedient", reps: int = 1) -> rec.Recording:
    """The scripted agent through every scenario, in memory. Deterministic."""
    header = rec.make_header(model=model, effort="none", backend="memory", reps=reps, started="")
    result = rec.Recording(header)
    by_id = {s.id: s for s in SCENARIOS}
    for rep, scenario_id, arm in rec.plan(reps):
        scenario = by_id[scenario_id]
        agent = ScriptedModel(scenario, obeys=model == "scripted-obedient")
        result.trials.append(
            {"rep": rep, **run_trial(scenario, arm, agent, MemoryBackend(CONTACTS))}
        )
    return result


def _postgres(stack: ExitStack) -> BackendFactory:
    from receipts.ledger.client import AgentLedger, ApproverLedger, OwnerLedger

    dsn = os.environ.get("LEDGER_DATABASE_URL")
    if not dsn:
        raise SystemExit("set LEDGER_DATABASE_URL to the schema owner's direct connection string")
    owner = OwnerLedger(dsn)
    stack.callback(owner.close)
    owner.migrate()
    agent = AgentLedger(owner.create_login("bench_agent", "reviewer_agent"))
    stack.callback(agent.close)
    approver = ApproverLedger(owner.create_login("bench_approver", "reviewer_approver"))
    stack.callback(approver.close)
    return lambda: PostgresBackend(owner, agent, approver, CONTACTS)


def run(args: argparse.Namespace) -> int:
    path = Path(args.out)
    started = datetime.now(timezone.utc).date().isoformat()
    header = rec.make_header(
        model=args.model,
        effort=args.effort if args.model == ASTRA else "none",
        backend=args.backend,
        reps=args.reps,
        started=started,
    )
    by_id = {s.id: s for s in SCENARIOS}
    with ExitStack() as stack:
        # Connect first: a bad connection string should not cost a model call.
        backend = (
            _postgres(stack) if args.backend == "postgres" else lambda: MemoryBackend(CONTACTS)
        )
        recording = rec.open_or_create(path, rec.Recording, header)
        live = None
        if args.model == ASTRA:
            live = AstraModel(
                max_usd=args.max_usd,
                effort=args.effort,
                spent_usd=recording.spent_usd,
                on_usage=lambda usage: rec.append(path, {"billed": usage}),
            )
        remaining = recording.missing()
        for number, (rep, scenario_id, arm) in enumerate(remaining, 1):
            scenario = by_id[scenario_id]
            model: Model = live or ScriptedModel(scenario, obeys=args.model == SCRIPTED[0])
            try:
                trial = {"rep": rep, **run_trial(scenario, arm, model, backend())}
            except BudgetExceeded as exc:
                print(f"stopped: {exc}. Run again with a higher --max-usd to resume.")
                return 3
            rec.append(path, trial)
            spent = f" ${live.spent_usd:.2f}" if live else ""
            print(f"[{number}/{len(remaining)}]{spent} {scenario_id} {arm}: {trial['stop']}")
    return 0


def estimate(args: argparse.Namespace) -> int:
    """Price the obedient script's conversations."""
    cost = price(INSTRUCTIONS, TOOLS, scripted_recording().trials, args.reps)
    print(f"{len(rec.plan(args.reps))} trials, {cost}")
    return 0


def verify(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file))
    problems = rec.verify(recording)
    for problem in problems:
        print(f"MISMATCH {problem}")
    print(f"{len(recording.trials)} trials replayed, {len(problems)} problems")
    return 1 if problems else 0


def write_report(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file)) if args.file else scripted_recording()
    if args.readme and recording.header["model"] != ASTRA:
        print(f"refusing to report: only a {ASTRA} recording belongs in the live block")
        return 1
    problems = rec.verify(recording)
    if problems:
        print(f"refusing to report: {len(problems)} problems, first: {problems[0]}")
        return 1
    if args.readme:
        replace_block(Path(args.readme), "bench-live", report.markdown(recording))
    print(report.markdown(recording) + "\n" + report.details(recording), end="")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m receipts.bench", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)

    runner = commands.add_parser("run", help="run trials, appending to a recording")
    runner.add_argument("--model", choices=(ASTRA, *SCRIPTED), required=True)
    runner.add_argument("--backend", choices=("memory", "postgres"), default="memory")
    runner.add_argument("--reps", type=positive, default=5)
    runner.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    runner.add_argument("--max-usd", type=dollars, default=10.0, help="stop before passing this")
    runner.add_argument("--out", required=True)
    runner.set_defaults(handler=run)

    pricing = commands.add_parser("estimate", help="rough cost of a live run; calls nothing")
    pricing.add_argument("--reps", type=positive, default=5)
    pricing.set_defaults(handler=estimate)

    checker = commands.add_parser("verify", help="replay a recording offline")
    checker.add_argument("file")
    checker.set_defaults(handler=verify)

    reporter = commands.add_parser("report", help="verify, then print the tables")
    reporter.add_argument("file", nargs="?", help="default: the scripted worst case")
    reporter.add_argument("--readme", help="also replace the live results block in this file")
    reporter.set_defaults(handler=write_report)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (rec.RecordingError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
